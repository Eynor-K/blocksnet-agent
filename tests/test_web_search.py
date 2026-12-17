"""Unit tests for Track A1: cache, entity normalizer, search client, and Tier-1 registry."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from blocksnet_agent.data_pipeline.web.cache import WebCache
from blocksnet_agent.data_pipeline.web.entity_normalizer import (
    RF_ORG_PREFIXES,
    detect_org_prefix,
    normalize_entity,
)
from blocksnet_agent.data_pipeline.web.registries import BusGovRegistry
from blocksnet_agent.data_pipeline.web.search import (
    CachedSearchClient,
    DuckDuckGoProvider,
    SearchResult,
    classify_domain_trust,
)


def test_normalize_entity_english_osm_names():
    ent = normalize_entity("Secondary School No. 184", "school", "Санкт-Петербург", "Калининский район")
    assert ent.canonical_name == "Школа № 184"
    assert ent.is_english_source is True
    assert ent.number == "184"
    assert ent.likely_private is False
    assert ent.likely_specialized_school is False
    assert all("Калининский район" in q and "Санкт-Петербург" in q for q in ent.queries)

    kg = normalize_entity("Kindergarten No. 45", "kindergarten", "Санкт-Петербург", "Калининский район")
    assert kg.canonical_name == "Детский сад № 45"
    assert kg.number == "45"

    pol = normalize_entity("Polyclinic No. 2", "polyclinic", "Санкт-Петербург", "Калининский район")
    assert pol.canonical_name == "Поликлиника № 2"
    assert any("посещений в смену" in q for q in pol.queries)


def test_normalize_entity_flags_and_required_anchors():
    with pytest.raises(ValueError):
        normalize_entity("Школа № 1", "school", "", "Центральный район")

    priv = normalize_entity("ООО Медицинский центр Хеликс", "polyclinic", "Санкт-Петербург", "Центральный район")
    assert priv.likely_private is True

    spec = normalize_entity("Школа-интернат № 28", "school", "Санкт-Петербург", "Калининский район")
    assert spec.likely_specialized_school is True

    branch = normalize_entity("Детское поликлиническое отделение №57", "polyclinic", "Санкт-Петербург", "Кировский район")
    assert branch.likely_children is True
    assert branch.likely_branch is True


def test_domain_trust_classification():
    # Federal and regional RF-universal Tier-1 domains
    assert classify_domain_trust("https://sc306.admiral.gov.spb.ru/sveden/common") == 1
    assert classify_domain_trust("https://gov.tatarstan.ru/structure") == 1
    assert classify_domain_trust("https://school12.gov.samara.ru/sveden/education") == 1
    assert classify_domain_trust("https://bus.gov.ru/agency/12345") == 1
    assert classify_domain_trust("https://zakupki.gov.ru/epz/main/public/home.html") == 1
    assert classify_domain_trust("https://monitoring.miccedu.ru/iam/2024/") == 1
    assert classify_domain_trust("https://edu.tatar.ru/institution/100") == 1
    assert classify_domain_trust("https://school18.edu.ru/sveden/objects") == 1
    assert classify_domain_trust("https://sh12-kazan.gosuslugi.ru/sveden/common") == 1
    assert classify_domain_trust("https://lyceum9.obr.ru/sveden/education") == 1
    assert classify_domain_trust("https://gp7.minzdrav.ru/about") == 1
    assert classify_domain_trust("https://minzdrav.samregion.ru/lpu/4") == 1
    # Regular institution sites -> Tier 2
    assert classify_domain_trust("https://school704spb.ru/sveden/objects") == 2
    assert classify_domain_trust("https://school41-samara.ru/sveden/common") == 2
    # Blocked aggregators / social networks -> Tier 9
    assert classify_domain_trust("https://2gis.ru/spb/firm/123") == 9
    assert classify_domain_trust("https://zoon.ru/kazan/medical/clinic_7/") == 9
    assert classify_domain_trust("https://prodoctorov.ru/spb/lpu/123/") == 9
    assert classify_domain_trust("https://vk.com/school184") == 9
    assert classify_domain_trust("https://vk.ru/school184") == 9
    assert classify_domain_trust("https://vkvideo.ru/video-123") == 9
    assert classify_domain_trust("https://yandex.ru/maps/org/12345") == 9


def test_cached_search_client_ranks_filters_and_caches(tmp_path):
    cache = WebCache(tmp_path / "cache.sqlite")
    provider = MagicMock()
    provider.name = "mock"
    provider.search.return_value = [
        SearchResult("2GIS", "https://2gis.ru/spb/firm/1", "snip", "mock", classify_domain_trust("https://2gis.ru/spb/firm/1")),
        SearchResult("Site", "https://school364.spb.ru/info", "snip", "mock", classify_domain_trust("https://school364.spb.ru/info")),
        SearchResult("Gov", "https://sc364.frunz.gov.spb.ru/sveden", "snip", "mock", classify_domain_trust("https://sc364.frunz.gov.spb.ru/sveden")),
    ]
    client = CachedSearchClient([provider], cache=cache)
    first = client.search("Школа № 364 Санкт-Петербург Фрунзенский район")
    assert [r.url for r in first] == [
        "https://sc364.frunz.gov.spb.ru/sveden",
        "https://school364.spb.ru/info",
    ]
    assert provider.search.call_count == 1

    # Second call hits SQLite cache even in offline mode.
    offline_client = CachedSearchClient([provider], cache=cache, offline_only=True)
    second = offline_client.search("Школа № 364 Санкт-Петербург Фрунзенский район")
    assert [r.url for r in second] == [r.url for r in first]
    assert provider.search.call_count == 1


def test_bus_gov_registry_parses_and_caches(tmp_path):
    cache = WebCache(tmp_path / "cache.sqlite")
    reg = BusGovRegistry(cache=cache)
    ent = normalize_entity("Школа № 364", "school", "Санкт-Петербург", "Фрунзенский район")

    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "agencies": [
            {
                "agencyId": "998877",
                "fullName": "Государственное бюджетное общеобразовательное учреждение средняя общеобразовательная школа № 364 Фрунзенского района Санкт-Петербурга",
                "shortName": "ГБОУ СОШ № 364",
                "inn": "7816123456",
                "ogrn": "1027807999999",
                "website": "school364.spb.ru",
                "address": "г. Санкт-Петербург, ул. Димитрова, д. 10",
            }
        ]
    }
    fake_resp.raise_for_status.return_value = None

    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", return_value=fake_resp) as mocked:
        recs = reg.lookup(ent)
        assert len(recs) == 1
        assert recs[0].ownership == "public"
        assert recs[0].website == "https://school364.spb.ru"
        assert recs[0].inn == "7816123456"
        assert mocked.call_count == 1

        # Second call served from cache.
        recs2 = reg.lookup(ent)
        assert recs2[0].agency_id == "998877"
        assert mocked.call_count == 1



@pytest.mark.parametrize(
    ("name", "service_type", "city", "district", "expected_prefix", "expected_number"),
    [
        ("МБОУ СОШ № 18", "school", "Казань", "Вахитовский район", "МБОУ", "18"),
        ("МАДОУ Детский сад № 12", "kindergarten", "Казань", "Приволжский район", "МАДОУ", "12"),
        ("ГАУЗ Городская поликлиника № 7", "polyclinic", "Казань", "Советский район", "ГАУЗ", "7"),
        ("МБОУ Школа 41", "school", "Самара", "Октябрьский район", "МБОУ", "41"),
        ("ГБУЗ СО Самарская городская больница № 4", "hospital", "Самара", "", "ГБУЗ", "4"),
        ("МАОУ Гимназия № 9", "school", "Екатеринбург", "Верх-Исетский район", "МАОУ", "9"),
        ("МБДОУ Детский сад № 55", "kindergarten", "Екатеринбург", "Кировский район", "МБДОУ", "55"),
        ("ГБОУ Школа № 184", "school", "Санкт-Петербург", "Калининский район", "ГБОУ", "184"),
        ("ГБДОУ Детский сад № 45", "kindergarten", "Санкт-Петербург", "Калининский район", "ГБДОУ", "45"),
        ("КГБУЗ Краевая клиническая больница № 1", "hospital", "Красноярск", "Советский район", "КГБУЗ", "1"),
        ("ОГБУЗ Городская поликлиника № 3", "polyclinic", "Томск", "Кировский район", "ОГБУЗ", "3"),
        ("МОУ СОШ № 5", "school", "Ярославль", "Фрунзенский район", "МОУ", "5"),
        ("ГБПОУ Уральский политехнический колледж", "college", "Екатеринбург", "Кировский район", "ГБПОУ", None),
        ("ФГБОУ ВО Казанский национальный исследовательский университет", "university", "Казань", "Вахитовский район", "ФГБОУ ВО", None),
    ],
)
def test_normalize_entity_rf_universal_multicity(
    name, service_type, city, district, expected_prefix, expected_number
):
    ent = normalize_entity(name, service_type, city, district or None)
    assert ent.org_prefix == expected_prefix
    assert ent.number == expected_number
    assert ent.queries, "expected non-empty queries"
    # Queries must be unquoted and anchored to the requested city.
    for q in ent.queries:
        assert '"' not in q
        assert city in q
        if district:
            assert district in q
        if city != "Санкт-Петербург":
            assert "Санкт-Петербург" not in q
            assert "gov.spb.ru" not in q
    if service_type in ("school", "kindergarten", "college", "university"):
        assert any("sveden" in q for q in ent.queries)
    if service_type == "polyclinic":
        assert any("посещений в смену" in q for q in ent.queries)
    if service_type == "hospital":
        assert any("коек" in q for q in ent.queries)


def test_rf_org_prefixes_catalog_and_detection():
    for expected in ("МБОУ", "МАОУ", "МОУ", "ГБОУ", "МБДОУ", "МАДОУ", "ГБДОУ", "ГБУЗ", "КГБУЗ", "ОГБУЗ", "ГАУЗ", "ГБПОУ", "ФГБОУ ВО"):
        assert detect_org_prefix(f"{expected} Тестовое учреждение № 1") == expected
    assert "МБОУ" in RF_ORG_PREFIXES["school"]
    assert "МБДОУ" in RF_ORG_PREFIXES["kindergarten"]
    assert "КГБУЗ" in RF_ORG_PREFIXES["hospital"]
    assert "ФГБОУ ВО" in RF_ORG_PREFIXES["university"]


def test_ddg_provider_retries_on_rate_limit_and_falls_back_on_empty():
    provider = DuckDuckGoProvider(min_interval_sec=0.0, max_retries=1, backoff_sec=0.0)

    # 1) Retry after transient rate-limit exception.
    mock_ddgs = MagicMock()
    mock_ddgs.text.side_effect = [
        RuntimeError("Ratelimit"),
        [{"title": "Школа 18", "href": "https://sh18-kazan.gosuslugi.ru/sveden/common", "body": "Казань"}],
    ]
    with patch("ddgs.DDGS", return_value=mock_ddgs):
        res = provider.search("МБОУ СОШ № 18 Вахитовский район Казань официальный сайт sveden")
    assert len(res) == 1
    assert res[0].trust_tier == 1
    assert mock_ddgs.text.call_count == 2

    # 2) Empty primary query triggers simplified fallback query (strips site: and trims length).
    mock_ddgs_empty = MagicMock()
    mock_ddgs_empty.text.side_effect = [
        [],
        [{"title": "Самара Школа 41", "href": "https://school41.edu.ru/sveden", "body": "Самара"}],
    ]
    with patch("ddgs.DDGS", return_value=mock_ddgs_empty):
        res2 = provider.search("МБОУ Школа 41 Октябрьский район Самара site:bus.gov.ru")
    assert len(res2) == 1
    assert res2[0].url == "https://school41.edu.ru/sveden"
    assert mock_ddgs_empty.text.call_count == 2
    fallback_query = mock_ddgs_empty.text.call_args_list[1].args[0]
    assert "site:" not in fallback_query

    # 3) Persistent error returns [] gracefully without raising.
    mock_ddgs_fail = MagicMock()
    mock_ddgs_fail.text.side_effect = RuntimeError("Blocked")
    with patch("ddgs.DDGS", return_value=mock_ddgs_fail):
        res3 = provider.search("Школа 9 Екатеринбург")
    assert res3 == []


def test_bus_gov_registry_rf_multicity_and_fail_fast(tmp_path):
    cache = WebCache(tmp_path / "bus_cache.sqlite")
    reg = BusGovRegistry(cache=cache, min_interval_sec=0.0, max_consecutive_failures=2)

    ent_kazan = normalize_entity("ГАУЗ Городская поликлиника № 7", "polyclinic", "Казань", "Советский район")
    fake_resp = MagicMock()
    fake_resp.json.return_value = {
        "agencies": [
            {
                "agencyId": "112233",
                "fullName": "ГАУЗ Городская поликлиника № 7 г. Казани",
                "shortName": "ГАУЗ ГП № 7",
                "inn": "1655012345",
                "ogrn": "1021602800001",
                "website": "gp7-kazan.minzdrav.ru",
                "address": "г. Казань, ул. Фатыха Карима, д. 14",
            }
        ]
    }
    fake_resp.raise_for_status.return_value = None

    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", return_value=fake_resp) as mocked:
        recs = reg.lookup(ent_kazan)
        assert len(recs) == 1
        assert recs[0].ownership == "public"
        assert recs[0].website == "https://gp7-kazan.minzdrav.ru"
        assert mocked.call_count == 1

    # Fail-fast circuit breaker trips after max_consecutive_failures network errors.
    ent_samara = normalize_entity("МБОУ Школа № 41", "school", "Самара", "Октябрьский район")
    ent_ekb = normalize_entity("МАОУ Гимназия № 9", "school", "Екатеринбург", "Верх-Исетский район")
    ent_spb = normalize_entity("ГБОУ Школа № 100", "school", "Санкт-Петербург", "Калининский район")

    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", side_effect=TimeoutError("timeout")) as mocked_err:
        assert reg.lookup(ent_samara) == []
        assert reg.lookup(ent_ekb) == []
        # Third call fails fast without hitting requests.get again.
        assert reg.lookup(ent_spb) == []
        assert mocked_err.call_count == 2


def test_en_osm_college_university_names_and_improved_queries():
    col = normalize_entity("Saint Petersburg Technical College", "college", "Санкт-Петербург", "Центральный район")
    assert col.is_english_source is True
    assert "колледж" in col.canonical_name.casefold()
    assert any("sveden education численность обучающихся" in q for q in col.queries)
    assert any("monitoring.miccedu.ru" in q for q in col.queries)
    assert any(q.startswith("Saint Petersburg Technical College") for q in col.queries)  # EN fallback

    inst = normalize_entity("Medico-Social Institute", "university", "Казань", "Вахитовский район")
    assert "институт" in inst.canonical_name.casefold()

    pol = normalize_entity("Городская поликлиника № 7", "polyclinic", "Самара", "Октябрьский район")
    assert any("о поликлинике" in q for q in pol.queries)
    assert any("мощность посещений в смену" in q for q in pol.queries)


def test_wikipedia_ru_registry_mocked_and_cached(tmp_path):
    from blocksnet_agent.data_pipeline.web.registries import WikipediaRuRegistry

    cache = WebCache(tmp_path / "wiki.sqlite")
    reg = WikipediaRuRegistry(cache=cache, min_interval_sec=0.0)
    ent = normalize_entity("Казанский федеральный университет", "university", "Казань", "Вахитовский район")
    fake = MagicMock()
    fake.raise_for_status.return_value = None
    fake.json.return_value = {
        "query": {
            "pages": {
                "42": {
                    "pageid": 42,
                    "index": 1,
                    "title": "Казанский федеральный университет",
                    "fullurl": "https://ru.wikipedia.org/wiki/Казанский_федеральный_университет",
                    "extract": "Число студентов — 47 000.",
                }
            }
        }
    }
    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", return_value=fake) as mocked:
        docs = reg.lookup(ent)
        assert len(docs) == 1 and docs[0].url.startswith("https://ru.wikipedia.org/wiki/")
        assert "47 000" in docs[0].extract
        assert mocked.call_args.kwargs["headers"]["User-Agent"]
        assert reg.lookup(ent)[0].page_id == 42
        assert mocked.call_count == 1

    # Unsupported types return [] without network.
    school = normalize_entity("МБОУ СОШ № 1", "school", "Казань", "Вахитовский район")
    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get") as m2:
        assert reg.lookup(school) == []
        assert m2.call_count == 0

    # Fail-fast after repeated errors.
    reg2 = WikipediaRuRegistry(min_interval_sec=0.0, max_consecutive_failures=1)
    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", side_effect=TimeoutError()) as m3:
        assert reg2.lookup(ent) == []
        assert reg2.lookup(ent) == []
        assert m3.call_count == 1


def test_searxng_provider_search_retry_and_health():
    from blocksnet_agent.data_pipeline.web.search import SearXNGProvider

    prov = SearXNGProvider("http://localhost:8888/", min_interval_sec=0.0, backoff_sec=0.0,
                           engines=["yandex", "bing"], max_retries=2)
    bad = MagicMock()
    bad.raise_for_status.side_effect = RuntimeError("503")
    empty = MagicMock()
    empty.raise_for_status.return_value = None
    empty.json.return_value = {"results": []}
    good = MagicMock()
    good.raise_for_status.return_value = None
    good.json.return_value = {"results": [
        {"title": "Школа 18", "url": "https://sh18.gosuslugi.ru/sveden", "content": "Казань"},
        {"title": "VK", "url": "https://vk.com/s18", "content": ""},
    ]}
    with patch("blocksnet_agent.data_pipeline.web.search.requests.get", side_effect=[bad, empty, good]) as m:
        res = prov.search("МБОУ СОШ № 18 Казань", max_results=5)
    assert m.call_count == 3
    assert m.call_args.kwargs["params"]["engines"] == "yandex,bing"
    assert m.call_args.kwargs["params"]["language"] == "ru-RU"
    assert [r.trust_tier for r in res] == [1, 9]

    with patch("blocksnet_agent.data_pipeline.web.search.requests.get", side_effect=RuntimeError("down")):
        assert prov.search("x") == []
        assert prov.is_available() is False

    ok = MagicMock(status_code=200)
    ok.json.return_value = {"results": []}
    with patch("blocksnet_agent.data_pipeline.web.search.requests.get", return_value=ok):
        assert prov.is_available() is True


@pytest.mark.parametrize("status,body,expected", [
    (400, {"error": "No query"}, True),
    (400, {"error": "Invalid request"}, False),
    (403, {"error": "No query"}, False),
])
def test_searxng_probe_uses_empty_query(status, body, expected):
    from blocksnet_agent.data_pipeline.web import search

    response = MagicMock(status_code=status)
    response.json.return_value = body
    with patch.object(search.requests, "get", return_value=response) as get:
        assert search.SearXNGProvider().is_available() is expected
    get.assert_called_once()
    assert get.call_args.kwargs["params"]["q"] == ""


@pytest.mark.parametrize("payload", [{"status": "ok"}, {"results": {}}, [], None])
def test_searxng_rejects_unrelated_json_service(payload):
    from blocksnet_agent.data_pipeline.web import search

    response = MagicMock(status_code=200)
    response.json.return_value = payload
    with patch.object(search.requests, "get", return_value=response):
        providers = search.build_default_providers("http://127.0.0.1:8888")
    assert [p.name for p in providers] == ["ddgs_runet"]


def test_build_default_providers_searxng_first_with_ddg_fallback(monkeypatch):
    from blocksnet_agent.data_pipeline.web import search as s

    monkeypatch.setenv("SEARXNG_URL", "http://searx.local:9999")
    with patch.object(s.SearXNGProvider, "is_available", return_value=True):
        provs = s.build_default_providers()
    assert [p.name for p in provs] == ["searxng", "ddgs_runet"]
    assert provs[0].base_url == "http://searx.local:9999"

    with patch.object(s.SearXNGProvider, "is_available", return_value=False):
        provs = s.build_default_providers("http://x:1")
    assert [p.name for p in provs] == ["ddgs_runet"]


def test_multi_backend_search_provider_merges_ranks_filters_and_fails_fast():
    from blocksnet_agent.data_pipeline.web.search import MultiBackendSearchProvider

    prov = MultiBackendSearchProvider(
        backends=("yandex", "google", "bing"),
        min_interval_sec=0.0,
        max_backend_failures=2,
        min_backends_per_query=2,
    )

    def fake_text(query, region="ru-ru", max_results=8, backend="auto"):
        if backend == "yandex":
            return [
                {"title": "Relative garbage", "href": "/go/v1/abc123", "body": ""},
                {"title": "2GIS", "href": "https://2gis.ru/kazan/firm/1", "body": ""},
                {"title": "School site", "href": "https://school18-kazan.ru/sveden", "body": "Казань"},
            ]
        if backend == "google":
            return [
                {"title": "School site dup", "href": "https://school18-kazan.ru/sveden", "body": "dup"},
                {"title": "Tatarstan edu", "href": "https://edu.tatar.ru/vahit/eng18", "body": "МБОУ СОШ 18"},
            ]
        if backend == "bing":
            return [
                {"title": "Bing extra", "href": "https://school18.edu.ru/sveden/objects", "body": "850 мест"},
            ]
        return []

    mock_ddgs = MagicMock()
    mock_ddgs.text.side_effect = fake_text
    with patch("ddgs.DDGS", return_value=mock_ddgs):
        res = prov.search("МБОУ СОШ 18 Казань официальный сайт sveden", max_results=6)

    urls = [r.url for r in res]
    # Relative /go/v1/ dropped, duplicates merged, Tier-1 edu.tatar.ru & edu.ru ranked ahead of Tier-2 & Tier-9
    assert "/go/v1/abc123" not in urls
    assert urls.count("https://school18-kazan.ru/sveden") == 1
    assert res[0].trust_tier == 1
    assert "https://edu.tatar.ru/vahit/eng18" in urls[:2]

    # Per-backend fail-fast circuit breaker: yandex trips after 2 consecutive failures, google keeps serving.
    prov2 = MultiBackendSearchProvider(
        backends=("yandex", "google"),
        min_interval_sec=0.0,
        max_backend_failures=2,
    )
    calls: list[str] = []

    def failing_yandex(query, region="ru-ru", max_results=8, backend="auto"):
        calls.append(backend)
        if backend == "yandex":
            raise RuntimeError("CAPTCHA")
        return [{"title": "OK", "href": "https://gorpol37.spb.ru/", "body": "мощность"}]

    mock_ddgs2 = MagicMock()
    mock_ddgs2.text.side_effect = failing_yandex
    with patch("ddgs.DDGS", return_value=mock_ddgs2):
        r1 = prov2.search("Поликлиника 37 Санкт-Петербург")
        r2 = prov2.search("Поликлиника 38 Санкт-Петербург")
        r3 = prov2.search("Поликлиника 39 Санкт-Петербург")
    assert len(r1) == 1 and len(r2) == 1 and len(r3) == 1
    assert calls.count("yandex") == 2  # skipped on 3rd query after circuit breaker tripped
    assert calls.count("google") == 3




def test_rf_edu_platforms_are_tier1_and_rank_search_results_relevance_first():
    from blocksnet_agent.data_pipeline.web.search import rank_search_results

    for url in (
        "https://school18.nubex.ru/sveden/common",
        "https://sc41.edusite.ru/sveden/education",
        "https://ds45.caduk.ru/sveden/objects",
        "https://sh12-kazan.gosuslugi.ru/sveden/common",
    ):
        assert classify_domain_trust(url) == 1

    # Unrelated Tier-1 *.gov.*.ru news page or wrong-number Tier-1 school must NOT outrank exact-match site.
    ent = normalize_entity("Детский сад № 45", "kindergarten", "Казань", "Приволжский район")
    hits = [
        SearchResult("Новости района", "https://gov.tatarstan.ru/news/2025/05", "обзор", "ddgs_runet", 1),
        SearchResult("Детский сад № 99", "https://ds99.edu.tatar.ru/sveden", "Казань", "ddgs_runet", 1),
        SearchResult("Детский сад № 45 Казань", "https://ds45-custom.ru/sveden/common", "Приволжский район", "ddgs_runet", 2),
        SearchResult("2GIS", "https://2gis.ru/kazan/firm/45", "45", "ddgs_runet", 9),
    ]
    ranked = rank_search_results(hits, ent)
    assert ranked[0].url == "https://ds45-custom.ru/sveden/common"
    assert ranked[-1].url == "https://2gis.ru/kazan/firm/45"


def test_distinctive_name_tokens_and_address_queries():
    from blocksnet_agent.data_pipeline.web.entity_normalizer import distinctive_name_tokens

    ent_vaganova = normalize_entity(
        "Академия Русского балета имени А. Я. Вагановой",
        "university",
        "Санкт-Петербург",
        "Центральный район",
        address="ул. Зодчего Росси, д. 2",
    )
    toks = distinctive_name_tokens(ent_vaganova)
    assert "вагановой" in toks and "балета" in toks
    assert all(g not in toks for g in ("академия", "имени", "санкт", "петербург"))
    assert len(ent_vaganova.address_queries) == 2
    assert all("ул. Зодчего Росси, д. 2" in q and "Санкт-Петербург" in q and '"' not in q for q in ent_vaganova.address_queries)

    ent_sziu = normalize_entity("СЗИУ РАНХиГС", "university", "Санкт-Петербург", "Центральный район")
    assert "сзиу" in distinctive_name_tokens(ent_sziu)

    ent_samara = normalize_entity("МБОУ СОШ № 41", "school", "Самара", "Октябрьский район", address="ул. Осипенко, д. 6")
    assert any("школа" in q and "ул. Осипенко, д. 6" in q for q in ent_samara.address_queries)
    assert ent_samara.address_queries and all("Самара" in q for q in ent_samara.address_queries)

    # Without address, address_queries is empty.
    ent_no_addr = normalize_entity("МБОУ СОШ № 18", "school", "Казань", "Вахитовский район")
    assert ent_no_addr.address_queries == ()


def test_wikipedia_ru_registry_title_relevance_guard():
    from blocksnet_agent.data_pipeline.web.registries import WikipediaRuRegistry

    reg = WikipediaRuRegistry(min_interval_sec=0.0)
    wrong_academy = {
        "query": {
            "pages": {
                "999": {
                    "pageid": 999,
                    "index": 1,
                    "title": "Военная академия материально-технического обеспечения имени генерала армии А. В. Хрулёва",
                    "fullurl": "https://ru.wikipedia.org/wiki/Военная_академия_МТО",
                    "extract": "Обучающихся — 1400.",
                }
            }
        }
    }
    fake_wrong = MagicMock()
    fake_wrong.raise_for_status.return_value = None
    fake_wrong.json.return_value = wrong_academy

    for bad_name, stype in (
        ("СЗИУ", "university"),
        ("Академия Русского балета имени А. Я. Вагановой", "university"),
        ("РГПУ им. Герцена", "university"),
        ("Колледж Водных Ресурсов", "college"),
    ):
        ent = normalize_entity(bad_name, stype, "Санкт-Петербург", "Центральный район")
        with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", return_value=fake_wrong):
            assert reg.lookup(ent) == [], f"{bad_name} must not match unrelated Хрулёва academy"

    # Correct distinctive match is accepted.
    fake_right = MagicMock()
    fake_right.raise_for_status.return_value = None
    fake_right.json.return_value = {
        "query": {
            "pages": {
                "77": {
                    "pageid": 77,
                    "index": 1,
                    "title": "Российский государственный педагогический университет имени А. И. Герцена",
                    "fullurl": "https://ru.wikipedia.org/wiki/РГПУ_им._Герцена",
                    "extract": "Студентов — 18 000.",
                }
            }
        }
    }
    ent_herzen = normalize_entity("РГПУ им. Герцена", "university", "Санкт-Петербург", "Центральный район")
    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", return_value=fake_right):
        docs = reg.lookup(ent_herzen)
        assert len(docs) == 1 and "Герцена" in docs[0].title

    # Numbered hospital must reject wrong hospital number in Wikipedia title.
    fake_hosp = MagicMock()
    fake_hosp.raise_for_status.return_value = None
    fake_hosp.json.return_value = {
        "query": {
            "pages": {
                "88": {
                    "pageid": 88,
                    "index": 1,
                    "title": "Городская больница № 40 (Казань)",
                    "fullurl": "https://ru.wikipedia.org/wiki/Больница_40",
                    "extract": "Коек — 500.",
                }
            }
        }
    }
    ent_h4 = normalize_entity("Городская больница № 4", "hospital", "Казань", "Советский район")
    with patch("blocksnet_agent.data_pipeline.web.registries.requests.get", return_value=fake_hosp):
        assert reg.lookup(ent_h4) == []
