"""End-to-end tests for Track A & Track B MCP tools in blocksnet_mcp/service_enrichment.py."""
from __future__ import annotations

import asyncio
import json
import sys
from unittest.mock import patch
import zipfile

import geopandas as gpd
import pytest
from shapely.geometry import Point, box

import blocksnet_mcp.server as server_module
from blocksnet_agent.data_pipeline.documents import register_text
from blocksnet_agent.data_pipeline.schemas import SERVICE_FIELDS, typed_frame
from blocksnet_agent.data_pipeline.web.search import SearchResult
from blocksnet_mcp.session import get_session_store, reset_session_store


async def _call(name: str, arguments: dict):
    result = await server_module.get_mcp().call_tool(name, arguments)
    if isinstance(result, tuple) and len(result) == 2:
        content_list, structured = result
        if structured:
            return structured
        for item in content_list:
            text = getattr(item, "text", None)
            if text:
                return json.loads(text)
    return result


@pytest.fixture(autouse=True)
def _clean_sessions():
    reset_session_store()
    yield
    reset_session_store()


def _sample_services_and_buildings():
    services = typed_frame(
        [
            {
                "service_id": "s_1",
                "service_type": "school",
                "name": "Школа № 42",
                "address": "ул. Ленина, д. 1",
                "organization_id": None,
                "object_role": "standalone",
                "ownership": "public",
                "normative_scope": "local_normative",
                "capacity_unit": None,
                "is_children": None,
                "capacity": None,
                "design_capacity": None,
                "actual_headcount": None,
                "geometry": Point(50.10, 53.20),
            },
            {
                "service_id": "s_2",
                "service_type": "school",
                "name": "Школа № 18",
                "address": "ул. Ленина, д. 2",
                "organization_id": None,
                "object_role": "standalone",
                "ownership": "public",
                "normative_scope": "local_normative",
                "capacity_unit": None,
                "is_children": None,
                "capacity": None,
                "design_capacity": None,
                "actual_headcount": None,
                "geometry": Point(50.11, 53.20),
            },
            {
                "service_id": "s_3",
                "service_type": "kindergarten",
                "name": "Детский сад № 7",
                "address": "ул. Мира, д. 5",
                "organization_id": None,
                "object_role": "standalone",
                "ownership": "public",
                "normative_scope": "local_normative",
                "capacity_unit": None,
                "is_children": None,
                "capacity": None,
                "design_capacity": None,
                "actual_headcount": None,
                "geometry": Point(50.12, 53.20),
            },
        ],
        crs="EPSG:4326",
    )
    buildings = gpd.GeoDataFrame(
        [
            # ~3000 m2 footprint * 3 storeys = ~9000 m2 (~11 m2/place for 825-place school -> sanity OK)
            {"building_id": "b1", "storeys_count": 3, "is_living": False, "geometry": box(50.09955, 53.19978, 50.10045, 53.20022)},
            # ~3000 m2 footprint * 4 storeys = ~12000 m2 (~218 m2/place for 55-place school -> sanity conflict!)
            {"building_id": "b2", "storeys_count": 4, "is_living": False, "geometry": box(50.10955, 53.19978, 50.11045, 53.20022)},
            # ~1200 m2 footprint * 2 storeys = ~2400 m2 for kindergarten
            {"building_id": "b3", "storeys_count": 2, "is_living": False, "geometry": box(50.1197, 53.19985, 50.1203, 53.20015)},
        ],
        crs="EPSG:4326",
    )
    return services, buildings


def test_new_mcp_tools_registered_and_llm_free():
    tools = asyncio.run(server_module.get_mcp().list_tools())
    names = {t.name for t in tools}
    assert "run_service_web_enrichment" in names
    assert "impute_missing_service_capacity" in names
    assert "langchain" not in sys.modules
    assert "langgraph" not in sys.modules


def test_mcp_web_enrichment_then_imputation_and_clean_gpkg_export(tmp_path):
    sid = "mcp-hybrid-e2e"
    asyncio.run(_call("open_session", {"session_id": sid}))
    session = get_session_store().get(sid)
    assert session is not None
    session.output_dir = tmp_path

    services, buildings = _sample_services_and_buildings()
    session.state["prepared_services"] = services
    session.state["buildings"] = buildings

    # Mock search + document fetch: s_1 finds 825 (passes sanity), s_2 finds 50 (fails sanity: too small for large building), s_3 not found.
    class FakeProvider:
        name = "fake"

        def search(self, query: str, max_results: int = 6):
            if "42" in query:
                return [SearchResult("Школа 42 Самара", "https://sc42.samara.edu.ru/sveden/common", "s", "fake", 1)]
            if "18" in query:
                return [SearchResult("Школа 18 Самара", "https://sc18.samara.edu.ru/sveden/common", "s", "fake", 1)]
            return []

    docs = {
        "https://sc42.samara.edu.ru/sveden/common": {
            **register_text(
                "https://sc42.samara.edu.ru/sveden/common",
                "МБОУ Школа № 42 Ленинского района г. Самара. Проектная мощность здания 825 мест.",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
        "https://sc18.samara.edu.ru/sveden/common": {
            **register_text(
                "https://sc18.samara.edu.ru/sveden/common",
                "МБОУ Школа № 18 Ленинского района г. Самара. Проектная мощность здания 55 мест.",
                "fetched",
                "text/html",
            ),
            "discovered_links": [],
        },
    }

    with (
        patch("blocksnet_agent.data_pipeline.web.search.build_default_providers", return_value=[FakeProvider()]),
        patch("blocksnet_agent.data_pipeline.web.registries.BusGovRegistry.lookup", return_value=[]),
        patch("blocksnet_agent.data_pipeline.web.runner.fetch_rich_document", side_effect=lambda url, **kw: docs[url]),
    ):
        web_res = asyncio.run(
            _call(
                "run_service_web_enrichment",
                {
                    "source_key": "prepared_services",
                    "result_key": "enriched_services",
                    "city": "Самара",
                    "district": "Ленинский район",
                    "buildings_key": "buildings",
                    "profile": "core",
                    "use_wikipedia": False,
                    "session_id": sid,
                },
            )
        )

    assert web_res["status"] == "ok"
    assert web_res["total_processed"] == 3
    assert web_res["found_count"] == 1
    assert web_res["sanity_conflict_count"] == 1
    assert web_res["not_found_count"] == 1

    # Verify strict SERVICE_FIELDS schema in session state.
    enriched_gdf = session.state["enriched_services"]
    assert set(enriched_gdf.columns) == set(SERVICE_FIELDS)

    # Check new sanity_conflicts report section.
    conflicts_page = asyncio.run(
        _call(
            "get_service_enrichment_report",
            {"result_key": "enriched_services", "section": "sanity_conflicts", "session_id": sid},
        )
    )
    assert conflicts_page["status"] == "ok"
    assert conflicts_page["total"] == 1
    assert conflicts_page["items"][0]["service_id"] == "s_2"

    # Run Track B imputation on the enriched layer (s_2 and s_3 are still missing capacity!).
    imp_res = asyncio.run(
        _call(
            "impute_missing_service_capacity",
            {
                "source_key": "enriched_services",
                "buildings_key": "buildings",
                "result_key": "imputed_services",
                "profile": "core",
                "policy": "hybrid_median",
                "session_id": sid,
            },
        )
    )
    assert imp_res["status"] == "ok"
    assert imp_res["imputed_count"] == 2
    imputed_gdf = session.state["imputed_services"]
    assert set(imputed_gdf.columns) == set(SERVICE_FIELDS)
    assert imputed_gdf["capacity"].notna().all()

    # Check imputations section via get_service_enrichment_report.
    imp_page = asyncio.run(
        _call(
            "get_service_enrichment_report",
            {"result_key": "imputed_services", "section": "imputations", "session_id": sid},
        )
    )
    assert imp_page["status"] == "ok"
    assert imp_page["total"] == 2

    # Export imputed_services ZIP and verify clean GPKG schema + audit.json.
    exp = asyncio.run(_call("export_service_enrichment", {"result_key": "imputed_services", "session_id": sid}))
    assert exp["status"] == "ok"
    zip_path = session.state["_mcp_artifacts"][exp["artifact_id"]]
    with zipfile.ZipFile(zip_path) as zf:
        assert set(zf.namelist()) == {"services.gpkg", "audit.json"}
        audit = json.loads(zf.read("audit.json").decode("utf-8"))
        assert len(audit["imputations"]) == 2
        gpkg_out = tmp_path / "extracted.gpkg"
        gpkg_out.write_bytes(zf.read("services.gpkg"))
        exported_gdf = gpd.read_file(gpkg_out, layer="services")
        assert set(exported_gdf.columns) == set(SERVICE_FIELDS)


def test_mcp_imputation_gracefully_handles_missing_buildings_key(tmp_path):
    sid = "mcp-no-buildings"
    asyncio.run(_call("open_session", {"session_id": sid}))
    session = get_session_store().get(sid)
    assert session is not None
    session.output_dir = tmp_path

    services, _ = _sample_services_and_buildings()
    session.state["enriched_services"] = services

    # buildings_key="buildings" does NOT exist in session -> should gracefully fall back to L3/L4 cascade!
    imp_res = asyncio.run(
        _call(
            "impute_missing_service_capacity",
            {
                "source_key": "enriched_services",
                "buildings_key": "buildings",
                "result_key": "imputed_services",
                "profile": "core",
                "policy": "hybrid_median",
                "session_id": sid,
            },
        )
    )
    assert imp_res["status"] == "ok"
    assert imp_res["imputed_count"] == 3
    imputed_gdf = session.state["imputed_services"]
    assert set(imputed_gdf.columns) == set(SERVICE_FIELDS)
    assert imputed_gdf["capacity"].notna().all()
