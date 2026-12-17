"""Deterministic evidence extractor for Track A (0-LLM primary layer).

Extracts typed attributes (ownership, normative_scope, is_children, INN) and
exact capacity or indirect formula inputs from parsed HTML/PDF documents,
preserving verbatim excerpts, page numbers, scope (object vs organization),
and strict unit disambiguation.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
import re
from typing import Any

from ..enrichment import normal
from ..registry import service_registry
from .entity_normalizer import NormalizedEntity

# Reject ranges or approximate bounds for exact source capacities.
_APPROX_PREFIX_RE = re.compile(r"(?:[<>≤≥~≈]|около|более|свыше|до|от|примерно|порядка)\s*$", re.I)
_RANGE_SUFFIX_RE = re.compile(r"^\s*[-–—]\s*\d")
_YEAR_RE = re.compile(r"\b(202[0-6]|201[89])\b")
_INN_RE = re.compile(r"(?:ИНН|инн)\s*[:№]?\s*(\d{10})\b")

# Disqualifying context phrases (e.g., annual visits or attached population in polyclinics).
_POLYCLINIC_WRONG_UNIT_RE = re.compile(
    r"(?:в\s+год|ежегодно|прикрепленн\w+|обслуживаем\w+\s+населен|численность\s+населения)",
    re.I,
)

# Category-specific regex patterns returning (metric, unit, regex, priority).
_CAPACITY_PATTERNS: dict[str, list[tuple[str, str, re.Pattern[str], int]]] = {
    "school": [
        (
            "design_capacity",
            "places",
            re.compile(
                r"(?:проектн\w+\s+(?:мощность|вместимость|наполняемость)|предельн\w+\s+(?:численность|наполняемость)|"
                r"вместимость(?:\s+здания)?|мощность\s+(?:здания|школы|учреждения))"
                r"[^.\n\r]{0,80}?(\d{2,4})\s*(?:мест|учащихся|учеников|обучающихся|человек|чел\.?)",
                re.I,
            ),
            1,
        ),
        (
            "design_capacity",
            "places",
            re.compile(
                r"(?:проектн\w+\s+(?:мощность|вместимость|наполняемость)|предельн\w+\s+(?:численность|наполняемость))"
                r"(?:\s+(?:здания|школы|учреждения|обучающихся|учащихся))?(?:\s*\([^)\n\r]{1,25}\))?"
                r"\s*(?:\||:|—|–|-|составляет)\s*(\d{2,4})(?!\s*(?:год|г\.|учебн|%))\b",
                re.I,
            ),
            1,
        ),
        (
            "design_capacity",
            "places",
            re.compile(r"рассчитан\w*\s+на\s+(\d{2,4})\s*(?:мест|учащихся|учеников|обучающихся)", re.I),
            2,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:численность\s+(?:обучающихся|учащихся)|обучается|количество\s+(?:обучающихся|учащихся|детей)|"
                r"контингент(?:\s+(?:обучающихся|учащихся))?)"
                r"[^.\n\r]{0,60}?(\d{2,4})\s*(?:человек|чел\.?|обучающихся|учащихся|учеников|детей)",
                re.I,
            ),
            3,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:(?:общ\w+\s+)?численность\s+(?:обучающихся|учащихся)|"
                r"(?:общее\s+)?количество\s+(?:обучающихся|учащихся|детей)|"
                r"контингент(?:\s+(?:обучающихся|учащихся))?)"
                r"(?:[^|\n\r.]{0,40}?\bсоставляет\s+|\s*(?:\([^)\n\r]{1,25}\))?\s*(?:\||:|—|–)\s*)"
                r"(\d{2,4})(?!\s*(?:год|г\.|учебн|%))\b",
                re.I,
            ),
            3,
        ),
    ],
    "kindergarten": [
        (
            "design_capacity",
            "places",
            re.compile(
                r"(?:проектн\w+\s+(?:мощность|вместимость|наполняемость)|предельн\w+\s+(?:численность|наполняемость)|"
                r"вместимость(?:\s+здания)?|мощность\s+(?:здания|доу|детского\s+сада|учреждения))"
                r"[^.\n\r]{0,80}?(\d{2,3})\s*(?:мест|детей|воспитанников|человек|чел\.?)",
                re.I,
            ),
            1,
        ),
        (
            "design_capacity",
            "places",
            re.compile(
                r"(?:проектн\w+\s+(?:мощность|вместимость|наполняемость)|предельн\w+\s+(?:численность|наполняемость))"
                r"(?:\s+(?:здания|доу|детского\s+сада|учреждения|воспитанников|детей))?(?:\s*\([^)\n\r]{1,25}\))?"
                r"\s*(?:\||:|—|–|-|составляет)\s*(\d{2,3})(?!\s*(?:год|г\.|учебн|%))\b",
                re.I,
            ),
            1,
        ),
        (
            "design_capacity",
            "places",
            re.compile(r"рассчитан\w*\s+на\s+(\d{2,3})\s*(?:мест|детей|воспитанников)", re.I),
            2,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:численность\s+(?:воспитанников|обучающихся|детей)|посещает|воспитывается|"
                r"количество\s+(?:воспитанников|детей|обучающихся))"
                r"[^.\n\r]{0,60}?(\d{2,3})\s*(?:воспитанников|детей|человек|чел\.?|обучающихся)",
                re.I,
            ),
            3,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:(?:общ\w+\s+)?численность\s+(?:воспитанников|обучающихся|детей)|"
                r"(?:общее\s+)?количество\s+(?:воспитанников|детей|обучающихся))"
                r"(?:[^|\n\r.]{0,40}?\bсоставляет\s+|\s*(?:\([^)\n\r]{1,25}\))?\s*(?:\||:|—|–)\s*)"
                r"(\d{2,3})(?!\s*(?:год|г\.|учебн|%))\b",
                re.I,
            ),
            3,
        ),
    ],
    "polyclinic": [
        (
            "capacity",
            "visits_per_shift",
            re.compile(
                r"(?:^|\n)\s*(?:(?:планов\w+|расч[её]тн\w+|проектн\w+)\s+)?мощность"
                r"(?:\s+(?:поликлиники|учреждения|амбулаторн\w+(?:\s+\w+)?))?"
                r"(?:\s*\([^)\n\r]{1,30}\))?\s*(?:\||:|—|–)\s*(?<!\d)(\d{2,4})(?!\d)(?![ \u00a0]\d)"
                r"(?!\s*(?:в\s+(?:год|сутки)|%|коек|ежегодно))",
                re.I,
            ),
            1,
        ),
        (
            "capacity",
            "visits_per_shift",
            re.compile(
                r"(?:мощность|рассчитан\w*\s+на)[^.\n\r]{0,60}?(?<!\d)(\d{2,4})\s*посещ\w*(?!\s*(?:в\s+(?:год|сутки|месяц)|ежегодно))",
                re.I,
            ),
            1,
        ),
        (
            "capacity",
            "visits_per_shift",
            re.compile(
                r"(?:(?:планов\w+|проектн\w+|расч[её]тн\w+)\s+мощность|мощность|рассчитан\w*)"
                r"[^.\n\r]{0,80}?(\d{2,4})\s*(?:посещений\s+в\s+смену|посещ\.?\s*(?:в|/)\s*смен\w*|пос\.?\s*в\s*смену|п/см|посещений/смену)",
                re.I,
            ),
            1,
        ),
        (
            "capacity",
            "visits_per_shift",
            re.compile(
                r"(?:(?:планов\w+|проектн\w+|расч[её]тн\w+)\s+)?мощность[^|\n\r]{0,40}?"
                r"(?:посещений\s+в\s+смену|посещ\.?\s*(?:в|/)\s*смен\w*|пос\.?\s*в\s*смену|п/см)"
                r"[^|\n\r]{0,15}?(?:\||:|—|–)\s*(\d{2,4})\b",
                re.I,
            ),
            1,
        ),
        (
            "capacity",
            "visits_per_shift",
            re.compile(r"(\d{2,4})\s*(?:посещений\s+в\s+смену|посещ\.?\s*(?:в|/)\s*смен\w*|пос\.?\s*в\s*смену|п/см|посещений/смену)", re.I),
            2,
        ),
    ],
    "hospital": [
        (
            "capacity",
            "beds",
            re.compile(r"(?:^|\n)\s*(?:Коек|Количество\s+коек|Число\s+коек)\s*(?:\||:|—|–)\s*(\d{2,4})\b(?!\s*(?:дневного|%))", re.I),
            1,
        ),
        (
            "capacity",
            "beds",
            re.compile(r"коечн\w+\s+фонд[^.\n\r]{0,50}?(?<!\d)(\d{2,4})\b(?!\s*(?:год|г\.|%))", re.I),
            2,
        ),
        (
            "capacity",
            "beds",
            re.compile(
                r"(?:коечн\w+\s+фонд|мощность\s+стационара|разв[её]рнут\w*|рассчитан\w*|количество\s+коек|число\s+коек)"
                r"[^.\n\r]{0,80}?(\d{2,4})\s*(?:коек|койки|койко-?мест)(?!\s+дневного)",
                re.I,
            ),
            1,
        ),
        (
            "capacity",
            "beds",
            re.compile(
                r"(?:коечн\w+\s+фонд|мощность\s+стационара|количество\s+коек|общее\s+число\s+коек)"
                r"(?:\s*\([^)\n\r]{1,25}\))?\s*(?:\||:|—|–|составляет)\s*(\d{2,4})(?!\s*(?:год|г\.|дневного|%))\b",
                re.I,
            ),
            1,
        ),
        (
            "capacity",
            "beds",
            re.compile(r"(\d{2,4})\s*(?:коек|койко-?мест)(?!\s+дневного)", re.I),
            2,
        ),
    ],
    "college": [
        (
            "actual_headcount",
            "people",
            re.compile(r"(?:^|\n)\s*(?:Студентов|Студенты|Обучающихся|Обучающиеся)\s*(?:\||:|—|–)\s*(\d{1,2}[\s\u00a0]\d{3}|\d{2,5})\b(?!\s*(?:год|г\.|%))", re.I),
            2,
        ),
        (
            "design_capacity",
            "places",
            re.compile(r"(?:проектн\w+\s+(?:мощность|вместимость)|вместимость)[^.\n\r]{0,60}?(\d{2,4})\s*мест", re.I),
            1,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:численность\s+(?:обучающихся|студентов)|обучается|контингент(?:\s+(?:обучающихся|студентов))?|"
                r"количество\s+(?:обучающихся|студентов))"
                r"[^.\n\r]{0,60}?(\d{1,2}[\s\u00a0]\d{3}|\d{2,5})\s*(?:студентов|обучающихся|человек|чел\.?)",
                re.I,
            ),
            2,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:(?:общ\w+\s+)?численность\s+(?:обучающихся|студентов)|контингент(?:\s+(?:обучающихся|студентов))?)"
                r"(?:[^|\n\r.]{0,40}?\bсоставляет\s+|\s*(?:\([^)\n\r]{1,25}\))?\s*(?:\||:|—|–)\s*)"
                r"(\d{1,2}[\s\u00a0]\d{3}|\d{2,5})(?!\s*(?:год|г\.|учебн|%))\b",
                re.I,
            ),
            2,
        ),
    ],
    "university": [
        (
            "actual_headcount",
            "people",
            re.compile(r"(?:^|\n)\s*(?:Студентов|Студенты|Обучающихся|Обучающиеся)\s*(?:\||:|—|–)\s*(\d{1,2}[\s\u00a0]\d{3}|\d{3,6})\b(?!\s*(?:год|г\.|%))", re.I),
            1,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:численность\s+(?:обучающихся|студентов)|обучается|контингент(?:\s+(?:обучающихся|студентов))?|"
                r"количество\s+(?:обучающихся|студентов))"
                r"[^.\n\r]{0,60}?(\d{1,2}[\s\u00a0]\d{3}|\d{3,6})\s*(?:студентов|обучающихся|человек|чел\.?)",
                re.I,
            ),
            1,
        ),
        (
            "actual_headcount",
            "people",
            re.compile(
                r"(?:(?:общ\w+\s+)?численность\s+(?:обучающихся|студентов)|контингент(?:\s+(?:обучающихся|студентов))?)"
                r"(?:[^|\n\r.]{0,40}?\bсоставляет\s+|\s*(?:\([^)\n\r]{1,25}\))?\s*(?:\||:|—|–)\s*)"
                r"(\d{1,2}[\s\u00a0]\d{3}|\d{3,6})(?!\s*(?:год|г\.|учебн|%))\b",
                re.I,
            ),
            1,
        ),
    ],
    "stadium": [
        (
            "capacity",
            "spectator_seats",
            re.compile(
                r"(?:вместимость|трибун\w*)[^.\n\r]{0,50}?(\d{1,2}[\s\u00a0]\d{3}|\d{3,6})\s*(?:зрителей|зрительских\s+мест|мест)",
                re.I,
            ),
            1,
        ),
    ],
    "parking": [
        (
            "capacity",
            "parking_spaces",
            re.compile(r"(\d{2,4})\s*(?:машино-?мест|парковочных\s+мест)", re.I),
            1,
        ),
    ],
}

# Indirect formula patterns: (formula_name, input_key, regex, priority, max_count).
_INDIRECT_PATTERNS: dict[str, list[tuple[str, str, re.Pattern[str], int, int]]] = {
    "school": [
        (
            "school_total_classes",
            "total_classes",
            re.compile(
                r"(?:общее\s+)?количество\s+классов(?:-комплектов)?(?:\s*\([^)\n\r]{1,20}\))?"
                r"\s*(?:\||:|—|–|-|составляет)\s*(\d{1,3})\b",
                re.I,
            ),
            48,
            150,
        ),
        (
            "school_total_classes",
            "total_classes",
            re.compile(
                r"(?:функционирует|открыто|работает|всего|сформировано)\s+(\d{1,3})\s*класс(?:а|ов|-комплект\w*)?\b",
                re.I,
            ),
            48,
            150,
        ),
        (
            "school_classes",
            "classes",
            re.compile(r"(?:первых\s+классов|1-?х\s+классов)[^.\n\r]{0,30}?(\d{1,2})\b", re.I),
            50,
            15,
        ),
        (
            "school_teachers",
            "teachers",
            re.compile(
                r"(?:(?:общ\w+\s+)?(?:численность|количество)\s+(?:педагогических\s+работников|учителей|педагогов)|"
                r"педагогических\s+работников)(?:\s*\([^)\n\r]{1,25}\))?\s*(?:\||:|—|–|-|составляет)\s*(\d{1,3})\b",
                re.I,
            ),
            52,
            300,
        ),
        (
            "school_teachers",
            "teachers",
            re.compile(
                r"(?:работает|трудятся|в\s+школе)\s+(\d{1,3})\s*(?:педагогических\s+работников|учителей|педагогов)\b",
                re.I,
            ),
            52,
            300,
        ),
    ],
    "kindergarten": [
        (
            "kindergarten_groups",
            "groups",
            re.compile(
                r"(?:функционирует|открыто|работает|всего|сформировано)\s+(\d{1,2})\s*(?:возрастных\s+|дошкольных\s+)?групп",
                re.I,
            ),
            50,
            60,
        ),
        (
            "kindergarten_groups",
            "groups",
            re.compile(
                r"(?:общее\s+)?количество\s+(?:возрастных\s+|дошкольных\s+)?групп(?:\s*\([^)\n\r]{1,20}\))?"
                r"\s*(?:\||:|—|–|-|составляет)\s*(\d{1,2})\b",
                re.I,
            ),
            50,
            60,
        ),
    ],
    "polyclinic": [
        (
            "clinic_doctors",
            "doctors",
            re.compile(r"(?:работает|численность\s+врачей|врачей)[^.\n\r]{0,30}?(\d{1,3})\s*врач", re.I),
            50,
            500,
        ),
    ],
}

_OWNERSHIP_PUBLIC_RE = re.compile(
    r"\b(мбоу|маоу|моу|гбоу|мбдоу|мадоу|мдоу|гбдоу|гбуз|кгбуз|огбуз|гауз|мбуз|"
    r"гбпоу|гапоу|фгбоу|фгаоу|фгбу|фкуз|государственн\w+\s+(?:бюджетн|автономн|каз[её]нн)\w*|"
    r"муниципальн\w+\s+(?:бюджетн|автономн|каз[её]нн)\w*)\b",
    re.I,
)
_OWNERSHIP_PRIVATE_RE = re.compile(r"\b(частн\w+\s+(?:учрежден|клиник|школ|детск)|ооо\s+«|общество\s+с\s+ограниченной)\b", re.I)
_SPECIALIZED_RE = re.compile(r"\b(школ\w*[\s-]интернат|коррекционн\w+|школ\w*\s+искусств|воскресн\w+\s+школ)\b", re.I)
_MULTI_CAMPUS_RE = re.compile(r"\b(корпус\s*(?:№\s*)?[2-9]|площадк\w+\s*(?:№\s*)?[2-9]|филиал|здание\s*2)\b", re.I)
_DISTRICT_MENTION_RE = re.compile(r"\b([а-яa-z0-9]{4,})\s+(?:район\w*|р-на|р-не)\b", re.I)


@dataclass(frozen=True)
class ExtractedCandidate:
    document_id: str
    source_url: str
    metric: str  # design_capacity | actual_headcount | capacity | formula
    unit: str
    method: str  # source | formula_estimate
    value: int | None
    formula: str | None
    inputs: dict[str, int]
    scope: str  # object | organization
    excerpt: str
    page: int | None
    observed_on: str
    ownership: str | None
    normative_scope: str | None
    is_children: bool | None
    organization_id: str | None
    multi_campus_detected: bool
    priority: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _ru_stem(word: str) -> str:
    """Lightweight Russian adjectival/noun stemmer for district/city anchor matching."""
    w = normal(word)
    if len(w) <= 3:
        return w
    stemmed = re.sub(
        r"(?:ого|его|ому|ему|ыми|ими|ской|ский|ская|ское|ские|ских|"
        r"ий|ый|ой|ая|яя|ое|ее|ые|ие|ом|ем|ах|ях|ам|ям|ов|ев)$",
        "",
        w,
    )
    if len(stemmed) >= 4 and stemmed != w:
        return stemmed
    if len(w) >= 5 and w[-1] in "аяеиоуыьй":
        return w[:-1]
    return w


def _city_matches_doc(norm_doc: str, city: str) -> bool:
    """RF-universal city matcher using Russian stems (works for any Russian city)."""
    norm_city = normal(city)
    if not norm_city:
        return True
    padded_doc = f" {norm_doc} "
    if f" {norm_city}" in padded_doc:
        return True

    tokens = [t for t in norm_city.split() if len(t) >= 3 and t not in ("город", "гор", "пос", "дер", "село", "на")]
    if not tokens:
        return norm_city in norm_doc

    primary = max(tokens, key=len)
    if len(primary) == 3 and primary[-1] in "аяь":
        return bool(re.search(rf"\b{re.escape(primary[:-1])}(?:[аыеуюи]|ой|имск\w*)\b", norm_doc))
    if len(primary) == 4 and primary[-1] in "аяь":
        return bool(re.search(rf"\b{re.escape(primary[:-1])}(?:[аыеуюиь]|ой|ск\w*)\b", norm_doc))

    stem = _ru_stem(primary)
    return bool(stem) and f" {stem}" in padded_doc


_GENERIC_INSTITUTION_STEMS: frozenset[str] = frozenset(
    {
        "государственн",
        "бюджетн",
        "автономн",
        "казенн",
        "муниципальн",
        "федеральн",
        "образовательн",
        "общеобразовательн",
        "дошкольн",
        "профессиональн",
        "учрежден",
        "организац",
        "институт",
        "университет",
        "колледж",
        "техникум",
        "академ",
        "школ",
        "лице",
        "гимназ",
        "детск",
        "поликлиник",
        "больниц",
        "городск",
        "областн",
        "краев",
        "республиканск",
        "районн",
        "район",
        "филиал",
        "отделен",
        "корпус",
        "центр",
        "имен",
        "высш",
        "средн",
        "образован",
        "росси",
        "российск",
        "state",
        "university",
        "college",
        "institute",
        "school",
        "hospital",
        "polyclinic",
        "kindergarten",
    }
)


def _distinctive_stems(entity: NormalizedEntity) -> list[str]:
    """Return distinctive proper-noun/acronym stems for entity identity matching."""
    raw_tokens: tuple[str, ...] | list[str]
    try:
        from .entity_normalizer import distinctive_name_tokens

        raw_tokens = distinctive_name_tokens(entity)
    except ImportError:
        city_stems = {_ru_stem(w) for w in normal(entity.city).split() if len(w) >= 3}
        district_stems = {_ru_stem(w) for w in normal(entity.district).split() if len(w) >= 3}
        raw_tokens = []
        for tok in normal(entity.canonical_name).split():
            if len(tok) < 3 or tok.isdigit():
                continue
            st = _ru_stem(tok)
            if st in city_stems or st in district_stems:
                continue
            if any(st.startswith(g) or g.startswith(st) for g in _GENERIC_INSTITUTION_STEMS if len(st) >= 4):
                continue
            raw_tokens.append(tok)

    stems: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        st = _ru_stem(tok) if len(tok) >= 4 else normal(tok)
        if st and len(st) >= 3 and st not in seen:
            seen.add(st)
            stems.append(st)
    return stems


def _document_matches_entity(text: str, entity: NormalizedEntity, source_url: str = "") -> bool:
    """Verify the document refers to this RF city, compatible district, and entity number or name."""
    norm_doc = normal(text)
    if not _city_matches_doc(norm_doc, entity.city):
        return False

    padded_doc = f" {norm_doc} "
    is_wikipedia = "wikipedia.org" in (source_url or "").lower()
    padded_lead = f" {normal(text[:300])} " if is_wikipedia else ""

    strong_number_match = False
    if entity.number:
        num_re = re.compile(
            rf"(?:№|no\.?|#|номер|школ\w*|сош|сад\w*|доу|гбдоу|мбдоу|мадоу|мдоу|"
            rf"гбоу|мбоу|маоу|моу|поликлиник\w*|больниц\w*|гбуз|кгбуз|огбуз|гауз|"
            rf"гп|дгп|гб|дгб|лице\w*|гимнази\w*|колледж\w*|техникум\w*)"
            rf"\s*(?:№\s*)?{re.escape(entity.number)}\b",
            re.I,
        )
        if not num_re.search(text):
            return False
        if is_wikipedia and not num_re.search(text[:300]):
            return False
        strong_number_match = True
    else:
        distinctive = _distinctive_stems(entity)
        if distinctive:
            hits = sum(1 for st in distinctive if f" {st}" in padded_doc)
            required = len(distinctive) if len(distinctive) <= 2 else max(2, (len(distinctive) + 1) // 2)
            # Allow 1/2 when the first distinctive token is a strong acronym or proper name in the lead.
            if hits < required:
                if not (len(distinctive) == 2 and hits == 1 and any(f" {st}" in f" {normal(text[:300])} " for st in distinctive)):
                    return False
            if is_wikipedia and not any(f" {st}" in padded_lead for st in distinctive):
                return False
        else:
            tokens = [_ru_stem(t) for t in normal(entity.canonical_name).split() if len(t) >= 4]
            if tokens and sum(1 for t in tokens if f" {t}" in padded_doc) < max(1, len(tokens) // 2):
                return False
            if is_wikipedia and tokens and not any(f" {t}" in padded_lead for t in tokens):
                return False

    district_words = [
        w
        for w in normal(entity.district).split()
        if w not in ("район", "района", "району", "районе", "округ", "округа", "мо", "муниципальный", "городской")
    ]
    if district_words:
        district_stem = _ru_stem(district_words[0])
        if district_stem and f" {district_stem}" not in padded_doc:
            if entity.service_type not in ("university", "hospital", "stadium", "college"):
                mentioned_districts = [
                    _ru_stem(m.group(1))
                    for m in _DISTRICT_MENTION_RE.finditer(norm_doc)
                    if m.group(1)
                    not in ("городской", "муниципальный", "внутригородской", "административный", "нашего", "этого", "данного")
                ]
                if mentioned_districts:
                    if all(md != district_stem for md in mentioned_districts):
                        return False
                elif not strong_number_match:
                    return False
    return True


def _extract_observed_date(text: str, fallback: date | None = None) -> str:
    years = [int(y) for y in _YEAR_RE.findall(text[:4000])]
    if years:
        best = max(years)
        today = fallback or date.today()
        if best == today.year:
            return today.isoformat()
        return date(best, 12, 31).isoformat()
    return (fallback or date.today()).isoformat()


def _infer_attributes(text: str, entity: NormalizedEntity) -> tuple[str | None, str | None, bool | None, str | None]:
    ownership = None
    if _OWNERSHIP_PUBLIC_RE.search(text):
        ownership = "public"
    elif _OWNERSHIP_PRIVATE_RE.search(text):
        ownership = "private"

    normative_scope = None
    if entity.service_type == "school" and _SPECIALIZED_RE.search(text[:3000]):
        normative_scope = "specialized"
    elif ownership == "public":
        normative_scope = "citywide_federal" if entity.service_type in ("university", "hospital", "stadium") else "local_normative"
    elif ownership == "private":
        normative_scope = "commercial"

    is_children = None
    if entity.service_type in ("polyclinic", "hospital"):
        if re.search(r"\b(детск\w+\s+(?:поликлиник|больниц|поликлиническ)|дгп|дгб)\b", text[:3000], re.I):
            is_children = True
        elif entity.likely_children:
            is_children = True
        else:
            is_children = False

    inn_match = _INN_RE.search(text[:8000])
    org_id = f"inn_{inn_match.group(1)}" if inn_match else None
    return ownership, normative_scope, is_children, org_id


def _snippet_around(page_text: str, start: int, end: int, radius: int = 160) -> str:
    left = max(0, start - radius)
    right = min(len(page_text), end + radius)
    snippet = " ".join(page_text[left:right].split())
    return snippet[:600]


def _same_sentence_clause(page_text: str, start: int, end: int, radius: int = 35) -> str:
    left = max(0, start - radius)
    right = min(len(page_text), end + radius)
    prefix = page_text[left:start]
    suffix = page_text[end:right]
    for sep in (".", ";", "\n", "\r"):
        idx = prefix.rfind(sep)
        if idx != -1:
            prefix = prefix[idx + 1 :]
        idx2 = suffix.find(sep)
        if idx2 != -1:
            suffix = suffix[:idx2]
    return prefix + page_text[start:end] + suffix


_CAMPUS_NUMBER = re.compile(r"\b(?:корпус|площадка|здание)\s*(?:№\s*)?(\d+)\b", re.I)


def confirms_one_campus(
    excerpt: str, address: str | None, known_addresses: frozenset[str] = frozenset(),
) -> bool:
    """An address list beside one headcount cannot identify an individual campus."""
    target = normal(address) if address else ""
    text = f" {normal(excerpt)} "
    if not target or f" {target} " not in text:
        return False
    if len(set(_CAMPUS_NUMBER.findall(excerpt))) > 1:
        return False
    return not any(other != target and f" {other} " in text for other in known_addresses)


def extract_candidates_from_document(
    document: dict[str, Any],
    entity: NormalizedEntity,
    as_of: date | None = None,
    known_addresses: frozenset[str] = frozenset(),
) -> list[ExtractedCandidate]:
    """Deterministically extract ranked capacity evidence candidates from a fetched document."""
    text = document.get("text") or ""
    if not text or document.get("needs_ocr") or document.get("needs_rendering"):
        return []
    if not _document_matches_entity(text, entity, source_url=str(document.get("url") or "")):
        return []

    ownership, normative_scope, is_children, org_id = _infer_attributes(text, entity)
    observed_on = _extract_observed_date(text, fallback=as_of)
    multi_campus = bool(_MULTI_CAMPUS_RE.search(text))

    pages = text.split("\f") if document.get("content_type") == "application/pdf" else [text]
    candidates: list[ExtractedCandidate] = []
    seen_direct: set[tuple[str, int, int | None, str]] = set()
    addr_norm = normal(entity.address) if entity.address else ""

    for page_idx, page_text in enumerate(pages, start=1):
        page_num = page_idx if document.get("content_type") == "application/pdf" else None

        for metric, unit, pattern, priority in _CAPACITY_PATTERNS.get(entity.service_type, []):
            for match in pattern.finditer(page_text):
                raw_num = match.group(1)
                prefix = page_text[max(0, match.start(1) - 18) : match.start(1)]
                suffix = page_text[match.end(1) : min(len(page_text), match.end(1) + 12)]
                if _APPROX_PREFIX_RE.search(prefix) or _RANGE_SUFFIX_RE.search(suffix):
                    continue
                if prefix and prefix[-1].isdigit():
                    continue  # tail of a longer number (e.g. 12500 matched as 2500)
                excerpt = _snippet_around(page_text, match.start(), match.end())
                local_clause = _same_sentence_clause(page_text, match.start(), match.end())
                if entity.service_type == "polyclinic" and _POLYCLINIC_WRONG_UNIT_RE.search(local_clause):
                    continue
                value = int(re.sub(r"[\s\u00a0]+", "", raw_num))
                # Determine whether excerpt specifically identifies this physical address.
                if entity.service_type in ("university", "college") and metric == "actual_headcount":
                    scope = "object" if confirms_one_campus(excerpt, entity.address, known_addresses) else "organization"
                elif addr_norm and f" {addr_norm} " in f" {normal(excerpt)} ":
                    scope = "object"
                elif multi_campus:
                    scope = "organization"
                else:
                    scope = "object"

                dedup_key = (metric, value, page_num, scope)
                if dedup_key in seen_direct:
                    continue
                seen_direct.add(dedup_key)

                candidates.append(
                    ExtractedCandidate(
                        document_id=document["document_id"],
                        source_url=document["url"],
                        metric=metric,
                        unit=unit,
                        method="source",
                        value=value,
                        formula=None,
                        inputs={},
                        scope=scope,
                        excerpt=excerpt,
                        page=page_num,
                        observed_on=observed_on,
                        ownership=ownership,
                        normative_scope=normative_scope,
                        is_children=is_children,
                        organization_id=org_id,
                        multi_campus_detected=multi_campus,
                        priority=priority + (0 if scope == "object" else 10),
                    )
                )

        # Indirect formula fallback (only if direct patterns didn't match on this page).
        if not candidates and entity.service_type in _INDIRECT_PATTERNS:
            spec = service_registry("extended")[entity.service_type]
            for formula_name, input_key, pattern, indirect_priority, max_count in _INDIRECT_PATTERNS[entity.service_type]:
                match = pattern.search(page_text)
                if not match:
                    continue
                prefix = page_text[max(0, match.start(1) - 18) : match.start(1)]
                suffix = page_text[match.end(1) : min(len(page_text), match.end(1) + 12)]
                if _APPROX_PREFIX_RE.search(prefix) or _RANGE_SUFFIX_RE.search(suffix):
                    continue
                count = int(match.group(1))
                if 1 <= count <= max_count:
                    excerpt = _snippet_around(page_text, match.start(), match.end())
                    candidates.append(
                        ExtractedCandidate(
                            document_id=document["document_id"],
                            source_url=document["url"],
                            metric="capacity",
                            unit=spec.capacity_unit or "places",
                            method="formula_estimate",
                            value=None,
                            formula=formula_name,
                            inputs={input_key: count},
                            scope="organization" if multi_campus else "object",
                            excerpt=excerpt,
                            page=page_num,
                            observed_on=observed_on,
                            ownership=ownership,
                            normative_scope=normative_scope,
                            is_children=is_children,
                            organization_id=org_id,
                            multi_campus_detected=multi_campus,
                            priority=indirect_priority,
                        )
                    )
                    break

    candidates.sort(key=lambda c: (c.priority, -(c.value or 0)))
    return candidates
