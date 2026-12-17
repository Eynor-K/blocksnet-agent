"""Unit tests for Track A4 runner (mocked search + document fetch + checkpoint resume)."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import geopandas as gpd
from shapely.geometry import Point

from blocksnet_agent.data_pipeline.documents import register_text
from blocksnet_agent.data_pipeline.web.runner import TrackAConfig, run_web_enrichment
from blocksnet_agent.data_pipeline.web.search import SearchResult


def test_run_web_enrichment_end_to_end_and_checkpoint(tmp_path):
    layer = gpd.GeoDataFrame(
        [
            {"service_id": "svc_1", "service_type": "school", "name": "Школа № 364", "address": "ул. Димитрова, д. 10", "district": "Фрунзенский район"},
            {"service_id": "svc_2", "service_type": "polyclinic", "name": "Поликлиника № 37", "address": None, "district": "Центральный район"},
        ],
        geometry=[Point(30.38, 59.84), Point(30.34, 59.93)],
        crs="EPSG:4326",
    )

    provider = MagicMock()
    provider.name = "mock"
    provider.search.side_effect = [
        [SearchResult("Школа 364", "https://sc364.frunz.gov.spb.ru/", "snip", "mock", 1)],
        [SearchResult("ГП 37", "https://gp37.centr.gov.spb.ru/about", "snip", "mock", 1)],
    ]

    docs = {
        "https://sc364.frunz.gov.spb.ru/": {
            **register_text("https://sc364.frunz.gov.spb.ru/", "ГБОУ СОШ № 364 Фрунзенского района Санкт-Петербурга.", "fetched", "text/html"),
            "discovered_links": ["https://sc364.frunz.gov.spb.ru/sveden/common"],
        },
        "https://sc364.frunz.gov.spb.ru/sveden/common": {
            **register_text(
                "https://sc364.frunz.gov.spb.ru/sveden/common",
                "ГБОУ СОШ № 364 Фрунзенского района Санкт-Петербурга. ул. Димитрова, д. 10. Проектная мощность здания 825 мест.",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
        "https://gp37.centr.gov.spb.ru/about": {
            **register_text(
                "https://gp37.centr.gov.spb.ru/about",
                "СПб ГБУЗ Поликлиника № 37 Центрального района Санкт-Петербурга. Плановая мощность 450 посещений в смену.",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
    }

    ckpt = tmp_path / "ckpt.jsonl"
    cfg = TrackAConfig(max_queries_per_service=1, use_bus_gov=False, checkpoint_path=ckpt)

    with patch("blocksnet_agent.data_pipeline.web.runner.fetch_rich_document", side_effect=lambda url, **kw: docs[url]):
        enriched, report = run_web_enrichment(
            layer,
            city="Санкт-Петербург",
            district_col="district",
            cache_path=tmp_path / "cache.sqlite",
            providers=[provider],
            config=cfg,
            building_areas={"svc_1": (9500.0, "standalone"), "svc_2": (4500.0, "standalone")},
        )

    assert report["found_count"] == 2
    assert report["coverage"] == 1.0
    caps = dict(zip(enriched["service_id"], enriched["capacity"]))
    assert caps["svc_1"] == 825
    assert caps["svc_2"] == 450
    assert ckpt.exists()

    # Second run resumes purely from checkpoint with zero provider/fetch calls!
    provider2 = MagicMock()
    provider2.name = "mock"
    enriched2, report2 = run_web_enrichment(
        layer,
        city="Санкт-Петербург",
        district_col="district",
        cache_path=tmp_path / "cache.sqlite",
        providers=[provider2],
        config=cfg,
    )
    assert report2["found_count"] == 2
    assert provider2.search.call_count == 0


def test_run_web_enrichment_samara_follows_3_sveden_subpages_and_sanity_checks_area(tmp_path):
    layer = gpd.GeoDataFrame(
        [
            {"service_id": "sam_1", "service_type": "school", "name": "Школа № 42", "address": None, "district": "Октябрьский район"},
            {"service_id": "sam_2", "service_type": "school", "name": "Школа № 18", "address": None, "district": "Ленинский район"},
        ],
        geometry=[Point(50.19, 53.21), Point(50.11, 53.20)],
        crs="EPSG:4326",
    )

    provider = MagicMock()
    provider.name = "mock"
    provider.search.side_effect = [
        [SearchResult("Школа 42 Самара", "https://school42.samara.edu.ru/", "snip", "mock", 1)],
        [SearchResult("Школа 18 Самара", "https://school18.samara.edu.ru/", "snip", "mock", 1)],
    ]

    docs = {
        "https://school42.samara.edu.ru/": {
            **register_text("https://school42.samara.edu.ru/", "МБОУ Школа № 42 г.о. Самара.", "fetched", "text/html"),
            "discovered_links": [
                "https://school42.samara.edu.ru/sveden/struct",
                "https://school42.samara.edu.ru/sveden/document",
                "https://school42.samara.edu.ru/sveden/objects",
            ],
        },
        "https://school42.samara.edu.ru/sveden/struct": {
            **register_text("https://school42.samara.edu.ru/sveden/struct", "МБОУ Школа № 42 г.о. Самара. Структура.", "fetched", "text/html"),
            "discovered_links": [],
        },
        "https://school42.samara.edu.ru/sveden/document": {
            **register_text("https://school42.samara.edu.ru/sveden/document", "МБОУ Школа № 42 г.о. Самара. Устав.", "fetched", "text/html"),
            "discovered_links": [],
        },
        "https://school42.samara.edu.ru/sveden/objects": {
            **register_text(
                "https://school42.samara.edu.ru/sveden/objects",
                "МБОУ Школа № 42 г.о. Самара. Количество классов | 33.",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
        "https://school18.samara.edu.ru/": {
            **register_text(
                "https://school18.samara.edu.ru/",
                "МБОУ Школа № 18 г.о. Самара. Проектная мощность | 200.",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
    }

    cfg = TrackAConfig(max_queries_per_service=1, use_bus_gov=False)
    assert cfg.max_subpages_per_domain == 3

    with patch("blocksnet_agent.data_pipeline.web.runner.fetch_rich_document", side_effect=lambda url, **kw: docs[url]):
        enriched, report = run_web_enrichment(
            layer,
            city="Самара",
            district_col="district",
            cache_path=tmp_path / "cache_samara.sqlite",
            providers=[provider],
            config=cfg,
            # sam_1: 33 * 25 = 825 in 9500 m2 -> OK; sam_2: 200 in 15000 m2 -> sanity_conflict!
            building_areas={"sam_1": (9500.0, "standalone"), "sam_2": (15000.0, "standalone")},
        )

    assert report["found_count"] == 1
    assert report["sanity_conflict_count"] == 1
    caps = dict(zip(enriched["service_id"], enriched["capacity"]))
    assert caps["sam_1"] == 825
    rec_by_id = {r["service_id"]: r for r in report["records"]}
    assert rec_by_id["sam_1"]["method"] == "formula_estimate"
    assert rec_by_id["sam_2"]["status"] == "sanity_conflict"
    assert rec_by_id["sam_2"]["sanity"]["reason"] == "area_per_unit_too_large"


def test_runner_pdf_fallback_wikipedia_and_storeys_tuple(tmp_path):
    layer = gpd.GeoDataFrame(
        [
            {"service_id": "k1", "service_type": "school", "name": "Школа № 7", "address": None, "district": "Кировский район"},
            {"service_id": "u1", "service_type": "university", "name": "Казанский федеральный университет", "address": None, "district": "Вахитовский район"},
        ],
        geometry=[Point(49.1, 55.8), Point(49.12, 55.79)],
        crs="EPSG:4326",
    )
    provider = MagicMock()
    provider.name = "mock"
    provider.search.side_effect = [
        [SearchResult("Школа 7", "https://school7.edu.ru/", "s", "mock", 1)],
        [],
    ]
    wiki_doc = MagicMock(url="https://ru.wikipedia.org/wiki/KFU")
    wiki = MagicMock()
    wiki.supports.side_effect = lambda t: t == "university"
    wiki.lookup.return_value = [wiki_doc]
    pdf = "https://school7.edu.ru/files/samoobsledovanie_2025.pdf"
    docs = {
        "https://school7.edu.ru/": {
            **register_text("https://school7.edu.ru/", "МБОУ Школа № 7 г. Казань.", "fetched", "text/html"),
            "discovered_links": [pdf],
        },
        pdf: {
            **register_text(pdf, "МБОУ Школа № 7 г. Казань. Проектная мощность 538 мест.", "fetched", "application/pdf"),
            "discovered_links": [],
        },
        "https://ru.wikipedia.org/wiki/KFU": {
            **register_text("https://ru.wikipedia.org/wiki/KFU", "Казанский федеральный университет, г. Казань.\nСтуденты | 40 000", "fetched", "text/html"),
            "discovered_links": [],
        },
    }
    cfg = TrackAConfig(max_queries_per_service=1, use_bus_gov=False)
    with patch("blocksnet_agent.data_pipeline.web.runner.fetch_rich_document", side_effect=lambda url, **kw: docs[url]), \
         patch("blocksnet_agent.data_pipeline.web.runner.WikipediaRuRegistry", return_value=wiki):
        enriched, report = run_web_enrichment(
            layer,
            city="Казань",
            district_col="district",
            cache_path=tmp_path / "c.sqlite",
            providers=[provider],
            config=cfg,
            # 3-tuple with storeys_known=False: 1800 m2 / 538 would be rejected if strict.
            building_areas={"k1": (1800.0, "standalone", False)},
        )
    recs = {r["service_id"]: r for r in report["records"]}
    assert recs["k1"]["status"] == "found" and recs["k1"]["capacity"] == 538
    assert pdf in recs["k1"]["urls_tried"]
    assert recs["u1"]["status"] == "organization_only"
    assert recs["u1"]["candidate"]["value"] == 40000
    assert recs["u1"]["capacity"] is None
    assert enriched.loc[enriched.service_id == "u1", "capacity"].isna().all()


def test_runner_v3_teachers_address_fallback_and_multi_campus_allocation(tmp_path):
    layer = gpd.GeoDataFrame(
        [
            {"service_id": "sc_a", "service_type": "school", "name": "Школа № 704", "address": "ул. Звёздная, д. 5", "district": "Московский район"},
            {"service_id": "sc_b", "service_type": "school", "name": "Школа № 704", "address": "ул. Звёздная, д. 11", "district": "Московский район"},
            {"service_id": "sc_t", "service_type": "school", "name": "Школа № 56", "address": "ул. Ленина, д. 10", "district": "Ленинский район"},
        ],
        geometry=[Point(50.1, 53.2), Point(50.11, 53.21), Point(50.12, 53.22)],
        crs="EPSG:4326",
    )

    # sc_a & sc_b: name search finds org-wide total 1650 (multi-campus).
    # sc_t: name search returns empty -> triggers second-pass address query -> finds 45 teachers -> 45*11 = 495.
    def fake_search(query, max_results=6):
        if "704" in query:
            return [SearchResult("Школа 704 Самара", "https://sc704.samara.edu.ru/sveden/common", "s", "mock", 1)]
        if "Ленина" in query:
            return [SearchResult("Школа 56 Самара", "https://sc56.samara.edu.ru/sveden/employees", "s", "mock", 1)]
        return []

    provider = MagicMock()
    provider.name = "mock"
    provider.search.side_effect = fake_search

    docs = {
        "https://sc704.samara.edu.ru/sveden/common": {
            **register_text(
                "https://sc704.samara.edu.ru/sveden/common",
                "МБОУ Школа № 704 Московского района г. Самара. Корпус 1 и Корпус 2. Проектная мощность здания 1650 мест.",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
        "https://sc56.samara.edu.ru/sveden/employees": {
            **register_text(
                "https://sc56.samara.edu.ru/sveden/employees",
                "МБОУ Школа № 56 Ленинского района г. Самара.\nПедагогических работников | 45",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
    }

    cfg = TrackAConfig(max_queries_per_service=1, use_bus_gov=False, use_wikipedia=False)
    assert cfg.max_urls_per_service == 5
    assert cfg.use_ocr is True

    with patch("blocksnet_agent.data_pipeline.web.runner.fetch_rich_document", side_effect=lambda url, **kw: docs[url]):
        enriched, report = run_web_enrichment(
            layer,
            city="Самара",
            district_col="district",
            cache_path=tmp_path / "v3.sqlite",
            providers=[provider],
            config=cfg,
            # sc_a (9000 m2) and sc_b (4500 m2) -> 2:1 split of 1650 = 1100 and 550!
            building_areas={
                "sc_a": (9000.0, "standalone", True),
                "sc_b": (4500.0, "standalone", True),
                "sc_t": (6000.0, "standalone", True),
            },
        )

    assert report["found_count"] == 3
    recs = {r["service_id"]: r for r in report["records"]}
    assert recs["sc_a"]["method"] == "allocation"
    assert recs["sc_b"]["method"] == "allocation"
    assert recs["sc_a"]["capacity"] == 1100
    assert recs["sc_b"]["capacity"] == 550
    assert recs["sc_a"]["capacity"] + recs["sc_b"]["capacity"] == 1650
    assert recs["sc_t"]["capacity"] == 495
    assert recs["sc_t"]["estimate_bounds"] == [450, 540]
    caps = dict(zip(enriched["service_id"], enriched["capacity"]))
    assert caps == {"sc_a": 1100, "sc_b": 550, "sc_t": 495}
