"""Tier-1 direct official registry adapters (federal bus.gov.ru GMU registry)."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import re
import time
from typing import Any

import requests

from .cache import WebCache
from .entity_normalizer import NormalizedEntity, clean_text, distinctive_name_tokens, token_stem

_PUBLIC_OWNERSHIP_TOKENS: tuple[str, ...] = (
    "государственн",
    "муниципальн",
    "гбоу",
    "гаоу",
    "мбоу",
    "маоу",
    "моу",
    "мкоу",
    "гбдоу",
    "мбдоу",
    "мадоу",
    "мдоу",
    "мкдоу",
    "гбуз",
    "кгбуз",
    "огбуз",
    "гауз",
    "буз",
    "гуз",
    "гбпоу",
    "гапоу",
    "огбпоу",
    "кгбпоу",
    "фгбоу",
    "фгаоу",
    "фгбу",
    "фкуз",
    "гбу",
    "мбу",
    "мау",
)

_PRIVATE_OWNERSHIP_TOKENS: tuple[str, ...] = (
    "частн",
    "ооо ",
    "ао ",
    "зао ",
    "ано ",
    "чоу ",
)


@dataclass(frozen=True)
class RegistryRecord:
    registry: str
    agency_id: str | None
    full_name: str
    short_name: str | None
    inn: str | None
    ogrn: str | None
    ownership: str | None  # "public" | "private" | "other"
    website: str | None
    addresses: tuple[str, ...]
    source_url: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class WikiDocument:
    title: str
    url: str
    extract: str
    page_id: int | None = None
    source: str = "ru.wikipedia.org"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class WikipediaRuRegistry:
    """Free zero-key Russian Wikipedia lookup (MediaWiki API) for universities, hospitals, stadiums, colleges."""

    API_URL = "https://ru.wikipedia.org/w/api.php"
    SUPPORTED_TYPES = ("university", "hospital", "stadium", "college")
    _TYPE_HINT = {
        "university": "университет",
        "college": "колледж",
        "hospital": "больница",
        "stadium": "стадион",
    }
    _USER_AGENT = "BlocksNetEnricher/0.2 (https://github.com/; research; ru-wiki-lookup)"

    def __init__(
        self,
        cache: WebCache | None = None,
        offline_only: bool = False,
        timeout: float | tuple[float, float] = (4.0, 8.0),
        min_interval_sec: float = 0.3,
        max_consecutive_failures: int = 3,
    ):
        self.cache = cache
        self.offline_only = offline_only
        self.timeout = timeout
        self.min_interval_sec = min_interval_sec
        self.max_consecutive_failures = max_consecutive_failures
        self._last_call = 0.0
        self._consecutive_failures = 0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_call = time.monotonic()

    @classmethod
    def supports(cls, service_type: str) -> bool:
        return service_type in cls.SUPPORTED_TYPES

    @staticmethod
    def _build_query(entity: NormalizedEntity) -> str:
        parts = [entity.canonical_name]
        if entity.city and entity.city.casefold() not in entity.canonical_name.casefold():
            parts.append(entity.city)
        return " ".join(p for p in parts if p).strip()

    @staticmethod
    def _title_matches_entity(title: str, entity: NormalizedEntity) -> bool:
        """Guard against wrong Wikipedia articles that match only generic city/type words."""
        title_norm = clean_text(title).casefold().replace("ё", "е")
        if not title_norm:
            return False

        # Numbered entities must not match a different institution number in the Wikipedia title.
        if entity.number:
            num = entity.number
            has_exact = bool(re.search(rf"(?<!\d){re.escape(num)}(?!\d)", title_norm))
            other_nums = [
                m.group(1)
                for m in re.finditer(r"(?<!\d)(\d{1,4})(?!\d)", title_norm)
                if not (1700 <= int(m.group(1)) <= 2099)
            ]
            if other_nums and not has_exact:
                return False

        dist_tokens = distinctive_name_tokens(entity)
        if dist_tokens:
            for tok in dist_tokens:
                stem = token_stem(tok)
                if len(tok) <= 4:
                    if re.search(rf"(?<![a-zа-яё]){re.escape(stem)}(?![a-zа-яё])", title_norm):
                        return True
                elif stem in title_norm:
                    return True
            return False

        # Fallback when entity name consists solely of city + generic institution words (e.g. КФУ).
        if entity.city:
            city_words = [w for w in re.findall(r"[a-zа-яё]{4,}", entity.city.casefold().replace("ё", "е"))]
            if city_words and not any(token_stem(w) in title_norm for w in city_words):
                return False
        if entity.number:
            return bool(re.search(rf"(?<!\d){re.escape(entity.number)}(?!\d)", title_norm))
        return True

    def lookup(self, entity: NormalizedEntity, max_results: int = 3) -> list[WikiDocument]:
        """Return Wikipedia articles (title, url, plain-text extract) for the entity; [] if unsupported/failed."""
        if not entity.canonical_name or not self.supports(entity.service_type):
            return []
        query = self._build_query(entity)
        cached = self.cache.get_search("wikipedia_ru", query) if self.cache else None
        if cached is not None:
            docs_cached = [WikiDocument(**row) for row in cached]
            return [d for d in docs_cached if self._title_matches_entity(d.title, entity)][:max_results]
        if self.offline_only:
            return []
        if self.max_consecutive_failures > 0 and self._consecutive_failures >= self.max_consecutive_failures:
            return []

        self._throttle()
        try:
            resp = requests.get(
                self.API_URL,
                params={
                    "action": "query",
                    "format": "json",
                    "generator": "search",
                    "gsrsearch": query,
                    "gsrlimit": max_results,
                    "prop": "extracts|info",
                    "explaintext": 1,
                    "exlimit": "max",
                    "exchars": 1200,
                    "inprop": "url",
                    "redirects": 1,
                },
                timeout=self.timeout,
                headers={"User-Agent": self._USER_AGENT, "Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            self._consecutive_failures = 0
        except Exception:
            self._consecutive_failures += 1
            return []

        pages = list(((data.get("query") or {}).get("pages") or {}).values())
        pages.sort(key=lambda p: p.get("index", 0))
        docs: list[WikiDocument] = []
        for page in pages[:max_results]:
            title = clean_text(page.get("title"))
            url = str(page.get("fullurl") or "").strip()
            if not url and title:
                url = "https://ru.wikipedia.org/wiki/" + title.replace(" ", "_")
            if not title or not url:
                continue
            if not self._title_matches_entity(title, entity):
                continue
            docs.append(
                WikiDocument(
                    title=title,
                    url=url,
                    extract=clean_text(page.get("extract")),
                    page_id=page.get("pageid"),
                )
            )
        if self.cache is not None:
            self.cache.set_search("wikipedia_ru", query, [d.to_dict() for d in docs])
        return docs


class BusGovRegistry:
    """RF-universal public search client for the Russian GMU registry (bus.gov.ru)."""

    SEARCH_URL = "https://bus.gov.ru/public-rest/api/epbs/agency/search"
    CARD_URL = "https://bus.gov.ru/agency/{agency_id}"

    def __init__(
        self,
        cache: WebCache | None = None,
        offline_only: bool = False,
        timeout: float | tuple[float, float] = (4.0, 6.0),
        min_interval_sec: float = 0.5,
        max_consecutive_failures: int = 3,
    ):
        self.cache = cache
        self.offline_only = offline_only
        self.timeout = timeout
        self.min_interval_sec = min_interval_sec
        self.max_consecutive_failures = max_consecutive_failures
        self._last_call = 0.0
        self._consecutive_failures = 0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_call = time.monotonic()

    @staticmethod
    def _infer_ownership(full_name: str, org_type: str | None = None) -> str:
        low = f"{full_name} {org_type or ''}".casefold()
        if any(tok in low for tok in _PUBLIC_OWNERSHIP_TOKENS):
            return "public"
        if any(tok in low for tok in _PRIVATE_OWNERSHIP_TOKENS):
            return "private"
        return "other"

    @staticmethod
    def _build_query(entity: NormalizedEntity) -> str:
        parts: list[str] = [entity.canonical_name]
        low_name = entity.canonical_name.casefold()
        if entity.city and entity.city.casefold() not in low_name:
            parts.append(entity.city)
        if entity.district and entity.district.casefold() not in low_name:
            parts.append(entity.district)
        return " ".join(p for p in parts if p).strip()

    def lookup(self, entity: NormalizedEntity, max_results: int = 5) -> list[RegistryRecord]:
        if not entity.canonical_name:
            return []
        query = self._build_query(entity)
        cached = self.cache.get_search("bus_gov", query) if self.cache else None
        if cached is not None:
            return [RegistryRecord(**{**row, "addresses": tuple(row.get("addresses", ()))}) for row in cached]
        if self.offline_only:
            return []
        if self.max_consecutive_failures > 0 and self._consecutive_failures >= self.max_consecutive_failures:
            return []

        self._throttle()
        try:
            resp = requests.get(
                self.SEARCH_URL,
                params={"searchString": query, "pageSize": max_results, "pageNumber": 1},
                timeout=self.timeout,
                headers={"User-Agent": "BlocksNetEnricher/0.2", "Accept": "application/json"},
            )
            resp.raise_for_status()
            data = resp.json()
            self._consecutive_failures = 0
        except Exception:
            self._consecutive_failures += 1
            return []

        items = data.get("agencies") or data.get("content") or data.get("items") or []
        records: list[RegistryRecord] = []
        for item in items[:max_results]:
            agency_id = str(item.get("agencyId") or item.get("id") or "").strip() or None
            full_name = clean_text(item.get("fullName") or item.get("name"))
            if not full_name:
                continue
            short_name = clean_text(item.get("shortName")) or None
            inn = clean_text(item.get("inn")) or None
            ogrn = clean_text(item.get("ogrn")) or None
            website = clean_text(item.get("website") or item.get("www")) or None
            if website and not website.startswith(("http://", "https://")):
                website = "https://" + website
            addr = clean_text(item.get("address") or item.get("actualAddress"))
            addresses = (addr,) if addr else ()
            records.append(
                RegistryRecord(
                    registry="bus.gov.ru",
                    agency_id=agency_id,
                    full_name=full_name,
                    short_name=short_name,
                    inn=inn,
                    ogrn=ogrn,
                    ownership=self._infer_ownership(full_name, item.get("orgType")),
                    website=website,
                    addresses=addresses,
                    source_url=self.CARD_URL.format(agency_id=agency_id) if agency_id else "https://bus.gov.ru/",
                )
            )
        if self.cache is not None:
            self.cache.set_search("bus_gov", query, [r.to_dict() for r in records])
        return records
