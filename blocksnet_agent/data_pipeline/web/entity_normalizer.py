"""Entity normalization (RU + EN OSM names) and geo-anchored query generation."""
from __future__ import annotations

from dataclasses import dataclass
import re
import unicodedata

# English OSM naming patterns observed in Russian OSM exports.
_EN_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsecondary\s+school\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Школа № \1"),
    (re.compile(r"\bhigh\s+school\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Школа № \1"),
    (re.compile(r"\bschool\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Школа № \1"),
    (re.compile(r"\bgymnasium\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Гимназия № \1"),
    (re.compile(r"\blyceum\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Лицей № \1"),
    (re.compile(r"\bkindergarten\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Детский сад № \1"),
    (re.compile(r"\bchildren'?s?\s+polyclinic\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Детская поликлиника № \1"),
    (re.compile(r"\bpolyclinic\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Поликлиника № \1"),
    (re.compile(r"\bclinic\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Поликлиника № \1"),
    (re.compile(r"\bcity\s+hospital\s*(?:no\.?|#)?\s*(\d+)\b", re.I), r"Городская больница № \1"),
    (re.compile(r"\brzd\s+hospital\b", re.I), "Больница РЖД-Медицина"),
)

_PRIVATE_HINTS = re.compile(
    r"\b(частн\w*|ооо|зао|ао|ип|коммерч\w*|медицинск\w+\s+центр|медцентр|клиника\s+эстетич|"
    r"стоматолог\w*|инвитро|хеликс|гемотест|см-клиника|медси|скандинавия|частный\s+детский\s+сад)\b",
    re.I,
)
_SPECIALIZED_SCHOOL_HINTS = re.compile(
    r"\b(интернат|школ\w*[\s-]интернат|коррекционн\w*|воскресн\w*|школ\w*\s+искусств|дши|"
    r"музыкальн\w*\s+школ|художественн\w*\s+школ|спортивн\w*\s+школ|сшор|дюсш)\b",
    re.I,
)
_CHILDREN_HINTS = re.compile(
    r"\b(детск\w*|дгп|дгб|гбдоу|мбдоу|мадоу|мдоу|мкдоу|ясли|педиатр\w*|children)\b",
    re.I,
)
_BRANCH_HINTS = re.compile(r"\b(филиал|корпус|площадк\w*|отделени\w*|дошкольн\w*\s+отделени)\b", re.I)

_NUMBER_RE = re.compile(r"(?:№|no\.?|#)\s*(\d+(?:[/\-]\d+)?)", re.I)
_IMPLICIT_NUMBER_RE = re.compile(
    r"\b(?:сош|ош|школ\w*|гимназ\w*|лице\w*|сад|д/с|доу|поликлиник\w*|больниц\w*|колледж\w*)\s+(\d+(?:[/\-]\d+)?)\b",
    re.I,
)

# Universal Russian public institution prefixes across all RF regions.
RF_ORG_PREFIXES: dict[str, tuple[str, ...]] = {
    "school": ("МБОУ", "МАОУ", "МОУ", "МКОУ", "ГБОУ", "ГАОУ"),
    "kindergarten": ("МБДОУ", "МАДОУ", "МДОУ", "МКДОУ", "ГБДОУ"),
    "polyclinic": ("ГБУЗ", "КГБУЗ", "ОГБУЗ", "ГАУЗ", "БУЗ", "ГУЗ"),
    "hospital": ("ГБУЗ", "КГБУЗ", "ОГБУЗ", "ГАУЗ", "БУЗ", "ГУЗ"),
    "college": ("ГБПОУ", "ГАПОУ", "ОГБПОУ", "КГБПОУ", "БПОУ"),
    "university": ("ФГБОУ ВО", "ФГАОУ ВО"),
}

_ALL_RF_ORG_PREFIXES: tuple[str, ...] = tuple(
    sorted(
        {p for prefixes in RF_ORG_PREFIXES.values() for p in prefixes} | {"ФГБУ", "ГБУ", "МБУ", "МАУ"},
        key=len,
        reverse=True,
    )
)
_RF_ORG_PREFIX_RE = re.compile(
    r"\b(" + "|".join(re.escape(p) for p in _ALL_RF_ORG_PREFIXES) + r")\b",
    re.I,
)


def detect_org_prefix(text: str | None) -> str | None:
    """Detect a universal Russian institution prefix (e.g. МБОУ, ГБУЗ, ФГБОУ ВО) if present."""
    cleaned = clean_text(text)
    if not cleaned:
        return None
    match = _RF_ORG_PREFIX_RE.search(cleaned)
    if not match:
        return None
    return match.group(1).upper()


_SERVICE_TYPE_RU: dict[str, str] = {
    "school": "школа",
    "kindergarten": "детский сад",
    "polyclinic": "поликлиника",
    "hospital": "больница",
    "college": "колледж",
    "university": "университет",
    "stadium": "стадион",
    "parking": "парковка",
}

# Generic institutional/administrative stems that must NOT be treated as distinctive entity names.
_GENERIC_ENTITY_STEMS: tuple[str, ...] = (
    "государств",
    "муниципал",
    "федерал",
    "бюджет",
    "автоном",
    "казен",
    "казён",
    "общеобразов",
    "дошкол",
    "образоват",
    "профессионал",
    "учрежден",
    "организац",
    "институт",
    "университ",
    "колледж",
    "академ",
    "школ",
    "гимназ",
    "лице",
    "детск",
    "сад",
    "поликлиник",
    "больниц",
    "клиник",
    "городск",
    "област",
    "краев",
    "республикан",
    "район",
    "филиал",
    "отделен",
    "корпус",
    "площадк",
    "центр",
    "высш",
    "средн",
    "основн",
    "начальн",
    "дополнит",
    "имен",
    "стадион",
    "парков",
    "росси",
)

_GENERIC_EXACT_TOKENS: frozenset[str] = frozenset(
    {
        "при",
        "для",
        "под",
        "над",
        "или",
        "им",
        "гор",
        "город",
        "города",
        "гбоу",
        "мбоу",
        "маоу",
        "моу",
        "мкоу",
        "гаоу",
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
        "гбу",
        "мбу",
        "мау",
        "сош",
        "ош",
        "доу",
        "дгп",
        "дгб",
        "дпо",
        "ооо",
        "зао",
        "ано",
        "чоу",
        "school",
        "secondary",
        "high",
        "kindergarten",
        "polyclinic",
        "clinic",
        "hospital",
        "city",
        "state",
        "college",
        "university",
        "institute",
        "academy",
        "saint",
        "the",
        "and",
        "for",
    }
)

_WORD_RE = re.compile(r"[a-zа-яё]{3,}", re.I)


def token_stem(word: str) -> str:
    """Lightweight Russian/Latin stem for cross-form matching (e.g. вагановой -> вагано)."""
    w = word.casefold().replace("ё", "е")
    if len(w) >= 8:
        return w[:6]
    if len(w) >= 6:
        return w[:5]
    return w


def _geo_stems(text: str | None) -> tuple[str, ...]:
    if not text:
        return ()
    stems: list[str] = []
    for tok in _WORD_RE.findall(text.casefold().replace("ё", "е")):
        if len(tok) >= 4:
            stems.append(token_stem(tok))
    return tuple(dict.fromkeys(stems))


def distinctive_name_tokens(entity: NormalizedEntity) -> tuple[str, ...]:
    """Return distinctive (non-generic, non-city/district) name tokens for an entity."""
    geo = _geo_stems(f"{entity.city} {entity.district}")
    sources = [entity.canonical_name]
    if entity.raw_name and entity.raw_name.casefold() != entity.canonical_name.casefold():
        sources.append(entity.raw_name)

    tokens: list[str] = []
    seen: set[str] = set()
    for src in sources:
        for raw_tok in _WORD_RE.findall(src.casefold()):
            norm_tok = raw_tok.replace("ё", "е")
            if norm_tok in _GENERIC_EXACT_TOKENS:
                continue
            if any(norm_tok.startswith(stem) for stem in _GENERIC_ENTITY_STEMS):
                continue
            if any(norm_tok.startswith(g) or g.startswith(norm_tok) for g in geo):
                continue
            if norm_tok not in seen:
                seen.add(norm_tok)
                tokens.append(raw_tok)
    return tuple(tokens)


def build_address_queries(
    address: str | None,
    service_type: str,
    city: str,
) -> tuple[str, ...]:
    """Generate clean unquoted address-based second-pass queries for any RF city."""
    addr_c = clean_text(address)
    city_c = clean_text(city)
    if not addr_c or not city_c:
        return ()
    type_ru = _SERVICE_TYPE_RU.get(service_type, "")
    base = " ".join(p for p in (addr_c, city_c, type_ru) if p).strip()
    return (
        f"{base} официальный сайт",
        f"{base} вместимость мощность",
    )


@dataclass(frozen=True)
class NormalizedEntity:
    raw_name: str
    canonical_name: str
    service_type: str
    city: str
    district: str
    municipality: str | None
    address: str | None
    number: str | None
    is_english_source: bool
    likely_private: bool
    likely_specialized_school: bool
    likely_children: bool
    likely_branch: bool
    queries: tuple[str, ...]
    org_prefix: str | None = None
    address_queries: tuple[str, ...] = ()


def clean_text(text: str | None) -> str:
    if not text:
        return ""
    # Use NFC (not NFKC) so Russian '№' is preserved instead of turning into 'No'.
    norm = unicodedata.normalize("NFC", str(text)).replace("\u00a0", " ").strip()
    return " ".join(norm.split())


def translate_en_name(name: str) -> tuple[str, bool]:
    """Translate common English OSM institution names into canonical Russian."""
    cleaned = clean_text(name)
    if not cleaned:
        return "", False
    # Quick ASCII/Latin ratio check.
    latin = sum(1 for ch in cleaned if "a" <= ch.lower() <= "z")
    cyr = sum(1 for ch in cleaned if "а" <= ch.lower() <= "я" or ch.lower() == "ё")
    if latin <= cyr:
        return cleaned, False
    for pattern, repl in _EN_PATTERNS:
        if pattern.search(cleaned):
            return pattern.sub(repl, cleaned).strip(), True
    phrased = _translate_en_phrases(cleaned)
    return (phrased or cleaned), True


# Lightweight EN->RU phrase dictionary for OSM college / university / hospital names.
_EN_PHRASES: tuple[tuple[re.Pattern[str], str], ...] = tuple(
    (re.compile(p, re.I), r)
    for p, r in (
        (r"\bsaint[\s-]+petersburg\b|\bst\.?\s*petersburg\b", "Санкт-Петербургский"),
        (r"\bstate\s+university\b", "государственный университет"),
        (r"\btechnical\s+university\b", "технический университет"),
        (r"\bmedical\s+university\b", "медицинский университет"),
        (r"\bpedagogical\s+university\b", "педагогический университет"),
        (r"\buniversity\b", "университет"),
        (r"\binstitute\b", "институт"),
        (r"\bacademy\b", "академия"),
        (r"\btechnical\s+college\b", "технический колледж"),
        (r"\bmedical\s+college\b", "медицинский колледж"),
        (r"\bcollege\b", "колледж"),
        (r"\btechnical\b", "технический"),
        (r"\bmedico[\s-]+social\b", "медико-социальный"),
        (r"\bmedical\b", "медицинский"),
        (r"\bpedagogical\b", "педагогический"),
        (r"\beconomic[s]?\b", "экономический"),
        (r"\bhospital\b", "больница"),
        (r"\bmaternity\s+hospital\b", "роддом"),
        (r"\bstadium\b", "стадион"),
    )
)


def _translate_en_phrases(text: str) -> str | None:
    out = text
    hit = False
    for pattern, repl in _EN_PHRASES:
        new = pattern.sub(repl, out)
        if new != out:
            hit = True
            out = new
    return clean_text(out) if hit else None


def normalize_entity(
    name: str | None,
    service_type: str,
    city: str,
    district: str | None = None,
    municipality: str | None = None,
    address: str | None = None,
) -> NormalizedEntity:
    """Normalize service identity and generate RF-universal geo-anchored web queries."""
    city_c = clean_text(city)
    district_c = clean_text(district)
    if not city_c:
        raise ValueError("city is a mandatory geographic anchor")

    raw_c = clean_text(name)
    canonical, is_en = translate_en_name(raw_c)
    addr_c = clean_text(address) or None
    mo_c = clean_text(municipality) or None

    num_match = (
        _NUMBER_RE.search(canonical)
        or _NUMBER_RE.search(raw_c)
        or _IMPLICIT_NUMBER_RE.search(canonical)
        or _IMPLICIT_NUMBER_RE.search(raw_c)
    )
    number = num_match.group(1) if num_match else None
    org_prefix = detect_org_prefix(canonical) or detect_org_prefix(raw_c)

    combined = f"{raw_c} {canonical}"
    likely_private = bool(_PRIVATE_HINTS.search(combined))
    likely_specialized = service_type == "school" and bool(_SPECIALIZED_SCHOOL_HINTS.search(combined))
    likely_children = bool(_CHILDREN_HINTS.search(combined))
    likely_branch = bool(_BRANCH_HINTS.search(combined))

    queries = build_queries(
        canonical_name=canonical or raw_c,
        service_type=service_type,
        city=city_c,
        district=district_c or None,
        address=addr_c,
        number=number,
    )
    if is_en and raw_c and raw_c != canonical:
        # Dual-language fallback: keep the original English OSM name as the last query.
        queries = tuple(dict.fromkeys(queries + (" ".join(p for p in (raw_c, district_c, city_c, "официальный сайт") if p),)))
    address_queries = build_address_queries(addr_c, service_type, city_c)
    return NormalizedEntity(
        raw_name=raw_c,
        canonical_name=canonical or raw_c,
        service_type=service_type,
        city=city_c,
        district=district_c,
        municipality=mo_c,
        address=addr_c,
        number=number,
        is_english_source=is_en,
        likely_private=likely_private,
        likely_specialized_school=likely_specialized,
        likely_children=likely_children,
        likely_branch=likely_branch,
        queries=queries,
        org_prefix=org_prefix,
        address_queries=address_queries,
    )


def build_queries(
    canonical_name: str,
    service_type: str,
    city: str,
    district: str | None = None,
    address: str | None = None,
    number: str | None = None,
) -> tuple[str, ...]:
    """Generate ordered RF-universal, unquoted queries anchored to city + optional district/address."""
    city_c = clean_text(city)
    district_c = clean_text(district)
    addr_c = clean_text(address)
    name_c = clean_text(canonical_name)

    geo_parts = [p for p in (district_c, city_c) if p]
    geo = " ".join(geo_parts)

    if not name_c:
        if not addr_c:
            return ()
        base = " ".join(p for p in (addr_c, geo) if p).strip()
        return (
            f"{base} официальный сайт",
            f"{base} вместимость проектная мощность",
        )

    low_name = name_c.casefold()
    base_parts = [name_c]
    if district_c and district_c.casefold() not in low_name:
        base_parts.append(district_c)
    if city_c and city_c.casefold() not in low_name:
        base_parts.append(city_c)
    short_base = " ".join(base_parts).strip()
    base = (
        f"{short_base} {addr_c}".strip()
        if addr_c and addr_c.casefold() not in short_base.casefold()
        else short_base
    )

    queries: list[str] = []
    if service_type in ("school", "kindergarten"):
        queries.append(f"{short_base} официальный сайт sveden")
        queries.append(f"{base} проектная мощность вместимость мест")
        queries.append(f"{short_base} отчет о самообследовании численность")
        queries.append(f"{short_base} site:bus.gov.ru")
    elif service_type == "polyclinic":
        queries.append(f"{short_base} о поликлинике официальный сайт")
        queries.append(f"{base} мощность посещений в смену")
        queries.append(f"{short_base} site:bus.gov.ru")
    elif service_type == "hospital":
        queries.append(f"{short_base} официальный сайт количество коек")
        queries.append(f"{base} коечный фонд коек стационар")
        queries.append(f"{short_base} site:bus.gov.ru")
    elif service_type in ("college", "university"):
        queries.append(f"{short_base} sveden education численность обучающихся")
        queries.append(f"{base} численность обучающихся контингент")
        queries.append(f"{short_base} отчет о самообследовании основные сведения")
        queries.append(f"{short_base} monitoring.miccedu.ru")
        queries.append(f"{short_base} site:bus.gov.ru")
    elif service_type == "stadium":
        queries.append(f"{base} вместимость зрителей мест")
        queries.append(f"{short_base} стадион вместимость трибун")
    else:
        queries.append(f"{base} вместимость машиномест")
        queries.append(f"{short_base} официальный сайт вместимость")

    # Deduplicate preserving order.
    deduped = list(dict.fromkeys(q.strip() for q in queries if q.strip()))
    return tuple(deduped)
