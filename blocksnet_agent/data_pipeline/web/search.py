"""Free & open-source web search providers with domain trust ranking and caching."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import os
import re
import time
from typing import Protocol
from urllib.parse import urlsplit

import requests

from .cache import WebCache
from .entity_normalizer import NormalizedEntity, distinctive_name_tokens, token_stem

# Host port 8888 (8080 is used by the A2A agent in docker-compose.yml).
DEFAULT_SEARXNG_URL = "http://localhost:8888"

# Verified RuNet-strongest pure-Python ddgs backends (avoids brave's broken /go/v1/ relative URLs).
DEFAULT_RUNET_BACKENDS: tuple[str, ...] = ("yandex", "google", "bing")

# High-trust official Russian federal / regional government, education, and healthcare domains.
TIER1_DOMAIN_SUFFIXES: tuple[str, ...] = (
    ".gov.ru",
    ".edu.ru",
    "gosuslugi.ru",
    "bus.gov.ru",
    "zakupki.gov.ru",
    "miccedu.ru",
    ".obr.ru",
    ".minzdrav.ru",
    "nubex.ru",
    "edusite.ru",
    "caduk.ru",
)

# RF-universal regional official portal patterns (e.g. *.gov.<region>.ru, edu.<region>.ru, minzdrav.<region>.ru).
_TIER1_REGIONAL_HOST_RE = re.compile(
    r"(?:^|\.)(?:gov|edu|obr|minzdrav|zdrav)\.[a-z0-9-]+\.ru$",
    re.I,
)

# Low-trust aggregators / review directories / social networks (never authoritative for capacity).
BLOCKED_DOMAIN_SUFFIXES: tuple[str, ...] = (
    "2gis.ru",
    "zoon.ru",
    "yell.ru",
    "flamp.ru",
    "otzovik.com",
    "irecommend.ru",
    "spr.ru",
    "orgpage.ru",
    "cataloxy.ru",
    "gmstar.ru",
    "prodoctorov.ru",
    "docdoc.ru",
    "doctu.ru",
    "schoolotzyv.ru",
    "napopravku.ru",
    "sberhealth.ru",
    "yandex.ru/maps",
    "yandex.com/maps",
    "maps.google.com",
    "google.com/maps",
    "vk.com",
    "vk.ru",
    "vkvideo.ru",
    "salda.ws",
    "ok.ru",
    "t.me",
    "dzen.ru",
    "rutube.ru",
    "avito.ru",
    "instagram.com",
    "facebook.com",
    "youtube.com",
)


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str
    provider: str
    trust_tier: int  # 1 = official registry/gov, 2 = institution/general, 9 = blocked/untrusted

    def to_dict(self) -> dict:
        return asdict(self)


def classify_domain_trust(url: str) -> int:
    """Return 1 for official gov/edu/registry, 2 for general/institution, 9 for blocked."""
    parsed = urlsplit(url)
    host = (parsed.hostname or "").lower()
    host_path = f"{host}{parsed.path}".lower()
    if not host:
        return 9
    for blocked in BLOCKED_DOMAIN_SUFFIXES:
        if "/" in blocked:
            if blocked in host_path:
                return 9
        elif host == blocked or host.endswith("." + blocked):
            return 9
    for official in TIER1_DOMAIN_SUFFIXES:
        if official.startswith("."):
            if host.endswith(official):
                return 1
        elif host == official or host.endswith("." + official):
            return 1
    if _TIER1_REGIONAL_HOST_RE.search(host):
        return 1
    return 2


_INSTITUTION_NUM_RE = re.compile(
    r"(?:№\s*|no\.?\s*|#|\b(?:школ\w*|сош|гимназ\w*|лице\w*|сад\w*|доу|гбдоу|мбдоу|мадоу|"
    r"поликлиник\w*|больниц\w*|дгп|гп|дгб|sc|sch|school|ds|dou|gp|dgp|gorpol|pol|gb)[-_\s]?)"
    r"(\d{1,4})\b",
    re.I,
)


def _score_search_result(result: SearchResult, entity: NormalizedEntity) -> float:
    """Compute entity-relevance-first score so unrelated Tier-1 pages never crowd out exact matches."""
    if result.trust_tier >= 9:
        return -100.0

    url_low = result.url.casefold().replace("ё", "е")
    title_low = result.title.casefold().replace("ё", "е")
    snip_low = result.snippet.casefold().replace("ё", "е")
    title_url = f"{title_low} {url_low}"

    score = 0.0

    # 1. Exact vs mismatched institution number (strongest signal for numbered institutions).
    if entity.number:
        num = entity.number
        num_pat = re.compile(rf"(?<!\d){re.escape(num)}(?!\d)")
        if num_pat.search(title_url):
            score += 6.0
        else:
            other_nums = {m.group(1) for m in _INSTITUTION_NUM_RE.finditer(title_url)}
            other_nums.discard(num)
            if other_nums:
                score -= 5.0
            elif num_pat.search(snip_low):
                score += 1.5

    # 2. Distinctive (non-generic, non-city) name token overlap.
    dist_tokens = distinctive_name_tokens(entity)
    if dist_tokens:
        tok_bonus = 0.0
        for tok in dist_tokens:
            stem = token_stem(tok)
            if len(tok) <= 4:
                pat = re.compile(rf"(?<![a-zа-яё]){re.escape(stem)}(?![a-zа-яё])", re.I)
                in_tu = bool(pat.search(title_url))
                in_sn = bool(pat.search(snip_low))
            else:
                in_tu = stem in title_url
                in_sn = stem in snip_low
            if in_tu:
                tok_bonus += 3.0
            elif in_sn:
                tok_bonus += 1.0
        score += min(tok_bonus, 9.0)

    # 3. High-value official structure hints (/sveden/, about/clinic pages).
    if "/sveden" in url_low or "sveden" in url_low:
        score += 2.5
    elif any(h in url_low for h in ("/about", "/o-nas", "о-нас", "o-poliklinike", "ob-uchrezhdenii", "о-поликлинике")):
        score += 1.0

    # 4. Geographic anchor match.
    if entity.city:
        city_stem = token_stem(entity.city.split("-")[0].split()[0])
        if city_stem and (city_stem in title_url or city_stem in snip_low):
            score += 1.0
    if entity.district:
        dist_stem = token_stem(entity.district.split()[0])
        if dist_stem and (dist_stem in title_url or dist_stem in snip_low):
            score += 0.5

    # 5. Moderate trust-tier tie-breaker (never overrides exact number or distinctive name).
    if result.trust_tier == 1:
        score += 1.0

    return score


def rank_search_results(results: list[SearchResult], entity: NormalizedEntity) -> list[SearchResult]:
    """Rank search results by entity relevance first, using domain trust tier as a moderate bonus."""
    return sorted(results, key=lambda r: _score_search_result(r, entity), reverse=True)


class SearchProvider(Protocol):
    name: str

    def search(self, query: str, max_results: int = 8) -> list[SearchResult]: ...


class DuckDuckGoProvider:
    """Zero-infrastructure free search using the open-source ``ddgs`` package."""

    name = "ddgs"

    def __init__(
        self,
        region: str = "ru-ru",
        min_interval_sec: float = 1.2,
        max_retries: int = 2,
        backoff_sec: float = 1.5,
    ):
        self.region = region
        self.min_interval_sec = min_interval_sec
        self.max_retries = max_retries
        self.backoff_sec = backoff_sec
        self._last_call = 0.0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_call = time.monotonic()

    @staticmethod
    def _simplify_query(query: str) -> str | None:
        """Build a cleaner fallback query when the primary query yields no hits."""
        cleaned = re.sub(r"\bsite:\S+", "", query, flags=re.I)
        cleaned = cleaned.replace('"', "").strip()
        tokens = cleaned.split()
        if not tokens:
            return None
        if len(tokens) > 6:
            cleaned = " ".join(tokens[:6])
        else:
            cleaned = " ".join(tokens)
        return cleaned if cleaned and cleaned != query.strip() else None

    def _execute_text(self, query: str, max_results: int) -> list[dict]:
        try:
            from ddgs import DDGS
        except ImportError as exc:
            raise RuntimeError("ddgs is required for DuckDuckGoProvider; install [enrichment-web]") from exc

        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                return list(DDGS().text(query, region=self.region, max_results=max_results) or [])
            except Exception:
                if attempt >= self.max_retries:
                    return []
                time.sleep(self.backoff_sec * (attempt + 1))
        return []

    def _parse_items(self, raw_items: list[dict]) -> list[SearchResult]:
        results: list[SearchResult] = []
        for item in raw_items:
            url = str(item.get("href") or item.get("url") or "").strip()
            if not url or not url.startswith(("http://", "https://")):
                continue
            results.append(
                SearchResult(
                    title=str(item.get("title") or "").strip(),
                    url=url,
                    snippet=str(item.get("body") or item.get("snippet") or "").strip(),
                    provider=self.name,
                    trust_tier=classify_domain_trust(url),
                )
            )
        return results

    def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        raw_items = self._execute_text(query, max_results=max_results)
        if not raw_items:
            fallback = self._simplify_query(query)
            if fallback:
                raw_items = self._execute_text(fallback, max_results=max_results)
        return self._parse_items(raw_items)


class MultiBackendSearchProvider:
    """Pure-Python multi-backend RuNet search via ``ddgs`` (yandex -> google -> bing).

    Queries RuNet-strong backends explicitly, skips broken non-HTTP redirect URLs,
    fails fast per backend on CAPTCHA/rate-limits, deduplicates URLs, and ranks
    Tier-1 official domains first.
    """

    name = "ddgs_runet"

    def __init__(
        self,
        backends: tuple[str, ...] | list[str] = DEFAULT_RUNET_BACKENDS,
        region: str = "ru-ru",
        timeout: float = 10.0,
        min_interval_sec: float = 0.4,
        max_backend_failures: int = 5,
        min_backends_per_query: int = 2,
    ):
        self.backends = tuple(backends)
        self.region = region
        self.timeout = timeout
        self.min_interval_sec = min_interval_sec
        self.max_backend_failures = max_backend_failures
        self.min_backends_per_query = max(1, min(min_backends_per_query, len(self.backends) or 1))
        self._last_call = 0.0
        self._backend_failures: dict[str, int] = {b: 0 for b in self.backends}

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_call = time.monotonic()

    def _query_backend(self, backend: str, query: str, max_results: int) -> list[SearchResult]:
        try:
            from ddgs import DDGS
        except ImportError as exc:
            raise RuntimeError("ddgs is required for MultiBackendSearchProvider; install [enrichment-web]") from exc

        self._throttle()
        try:
            raw_items = list(
                DDGS(timeout=self.timeout).text(
                    query,
                    region=self.region,
                    max_results=max_results,
                    backend=backend,
                )
                or []
            )
            self._backend_failures[backend] = 0
        except Exception:
            self._backend_failures[backend] = self._backend_failures.get(backend, 0) + 1
            return []

        results: list[SearchResult] = []
        for item in raw_items:
            url = str(item.get("href") or item.get("url") or "").strip()
            if not url or not url.startswith(("http://", "https://")):
                continue
            results.append(
                SearchResult(
                    title=str(item.get("title") or "").strip(),
                    url=url,
                    snippet=str(item.get("body") or item.get("snippet") or "").strip(),
                    provider=f"{self.name}:{backend}",
                    trust_tier=classify_domain_trust(url),
                )
            )
        return results

    def _run_across_backends(self, query: str, max_results: int) -> list[SearchResult]:
        merged: list[SearchResult] = []
        seen_urls: set[str] = set()
        queried_ok = 0
        non_blocked = 0

        for backend in self.backends:
            if (
                self.max_backend_failures > 0
                and self._backend_failures.get(backend, 0) >= self.max_backend_failures
            ):
                continue
            hits = self._query_backend(backend, query, max_results=max_results)
            if hits:
                queried_ok += 1
            for hit in hits:
                if hit.url in seen_urls:
                    continue
                seen_urls.add(hit.url)
                merged.append(hit)
                if hit.trust_tier < 9:
                    non_blocked += 1
            if non_blocked >= max_results:
                break
            if queried_ok >= self.min_backends_per_query and non_blocked >= 3:
                break

        merged.sort(key=lambda r: r.trust_tier)
        return merged[:max_results]

    def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        results = self._run_across_backends(query, max_results=max_results)
        if not any(r.trust_tier < 9 for r in results):
            fallback = DuckDuckGoProvider._simplify_query(query)
            if fallback:
                fb_results = self._run_across_backends(fallback, max_results=max_results)
                if fb_results:
                    seen = {r.url for r in results}
                    for hit in fb_results:
                        if hit.url not in seen:
                            seen.add(hit.url)
                            results.append(hit)
                    results.sort(key=lambda r: r.trust_tier)
                    results = results[:max_results]
        return results


class SearXNGProvider:
    """Self-hosted free meta-search client (JSON API) with retry/backoff and health probe."""

    name = "searxng"

    def __init__(
        self,
        base_url: str = DEFAULT_SEARXNG_URL,
        timeout: float = 15.0,
        min_interval_sec: float = 0.3,
        engines: str | list[str] | tuple[str, ...] | None = None,
        language: str = "ru-RU",
        max_retries: int = 2,
        backoff_sec: float = 1.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self.min_interval_sec = min_interval_sec
        self.engines = ",".join(engines) if isinstance(engines, (list, tuple)) else engines
        self.language = language
        self.max_retries = max_retries
        self.backoff_sec = backoff_sec
        self._last_call = 0.0

    def _throttle(self) -> None:
        elapsed = time.monotonic() - self._last_call
        if elapsed < self.min_interval_sec:
            time.sleep(self.min_interval_sec - elapsed)
        self._last_call = time.monotonic()

    def is_available(self, timeout: float = 2.0) -> bool:
        """Probe JSON support without waiting for upstream engines to search.

        SearXNG checks output permissions before rejecting the empty query.
        """
        try:
            resp = requests.get(
                f"{self.base_url}/search",
                params={"q": "", "format": "json", "language": self.language},
                timeout=timeout,
                headers={"User-Agent": "BlocksNetEnricher/0.2"},
            )
            if resp.status_code == 400:
                return resp.json() == {"error": "No query"}
            if resp.status_code != 200:
                return False
            payload = resp.json()
            return isinstance(payload, dict) and isinstance(payload.get("results"), list)
        except Exception:
            return False

    def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        params: dict[str, str] = {"q": query, "format": "json", "language": self.language}
        if self.engines:
            params["engines"] = self.engines
        payload: dict = {}
        for attempt in range(self.max_retries + 1):
            self._throttle()
            try:
                resp = requests.get(
                    f"{self.base_url}/search",
                    params=params,
                    timeout=self.timeout,
                    headers={"User-Agent": "BlocksNetEnricher/0.2"},
                )
                resp.raise_for_status()
                payload = resp.json()
                if payload.get("results") or attempt >= self.max_retries:
                    break
            except Exception:
                if attempt >= self.max_retries:
                    return []
            time.sleep(self.backoff_sec * (attempt + 1))
        results: list[SearchResult] = []
        for item in (payload.get("results") or [])[:max_results]:
            url = str(item.get("url") or "").strip()
            if not url:
                continue
            results.append(
                SearchResult(
                    title=str(item.get("title") or "").strip(),
                    url=url,
                    snippet=str(item.get("content") or "").strip(),
                    provider=self.name,
                    trust_tier=classify_domain_trust(url),
                )
            )
        return results


def build_default_providers(searxng_url: str | None = None) -> list[SearchProvider]:
    """SearXNG first when reachable (arg or env SEARXNG_URL), MultiBackendSearchProvider always appended."""
    url = searxng_url or os.environ.get("SEARXNG_URL") or DEFAULT_SEARXNG_URL
    providers: list[SearchProvider] = []
    searx = SearXNGProvider(base_url=url)
    if searx.is_available():
        providers.append(searx)
    providers.append(MultiBackendSearchProvider())
    return providers


class CachedSearchClient:
    """Wraps one or more SearchProviders with persistent SQLite caching and trust filtering."""

    def __init__(
        self,
        providers: list[SearchProvider],
        cache: WebCache | None = None,
        offline_only: bool = False,
        include_blocked: bool = False,
    ):
        self.providers = providers
        self.cache = cache
        self.offline_only = offline_only
        self.include_blocked = include_blocked

    def search(self, query: str, max_results: int = 8) -> list[SearchResult]:
        collected: list[SearchResult] = []
        seen_urls: set[str] = set()

        for provider in self.providers:
            cached = self.cache.get_search(provider.name, query) if self.cache else None
            if cached is not None:
                items = [SearchResult(**row) for row in cached]
            elif self.offline_only:
                items = []
            else:
                try:
                    items = provider.search(query, max_results=max_results)
                    if self.cache is not None and items:
                        self.cache.set_search(provider.name, query, [r.to_dict() for r in items])
                except Exception:
                    items = []

            for item in items:
                if not self.include_blocked and item.trust_tier >= 9:
                    continue
                if item.url in seen_urls:
                    continue
                seen_urls.add(item.url)
                collected.append(item)
            if len(collected) >= max_results:
                break

        # Sort by trust tier (Tier 1 official domains first), preserving search order within tier.
        collected.sort(key=lambda r: r.trust_tier)
        return collected[:max_results]
