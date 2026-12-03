"""Recorded Overpass responses exercise collection and the full MCP city path."""
import asyncio
import json
from types import SimpleNamespace

import geopandas as gpd
import pytest
import requests
from shapely.geometry import Point, LineString, box

from blocksnet_agent.data_pipeline import osm
from blocksnet_agent.data_pipeline.schemas import SERVICE_FIELDS
from blocksnet_mcp import cities, server
from blocksnet_mcp.session import reset_session_store
from test_city_preparation import wait


def node(osmid, tags, lon=30.002, lat=60.002):
    return {"type": "node", "id": osmid, "lon": lon, "lat": lat, "tags": tags}


def polygon_response():
    coords = [(30.001, 60.001), (30.004, 60.001), (30.004, 60.004), (30.001, 60.004)]
    return [node(i + 10, {}, *xy) for i, xy in enumerate(coords)] + [
        {"type": "way", "id": 100, "nodes": [10, 11, 12, 13, 10], "tags": {"amenity": "school", "name": "School"}},
        node(1, {"amenity": "school", "name": "School", "addr:street": "Test street", "addr:housenumber": "1"}),
    ]


def test_fetch_preserves_ids_and_reuses_verified_cache(tmp_path, monkeypatch):
    calls = []
    def request(*args):
        calls.append(args[0])
        return {"elements": [node(7, {"amenity": "pharmacy"})]}
    monkeypatch.setattr(osm, "_request", request)
    boundary = box(30, 60, 30.01, 60.01)
    first, info = osm.fetch_osm_features(boundary, {"amenity": ["pharmacy"]}, lambda: None, tmp_path)
    assert first.iloc[0]["element_type"] == "node" and first.iloc[0]["osmid"] == 7
    second, reused = osm.fetch_osm_features(boundary, {"amenity": ["pharmacy"]}, lambda: None, tmp_path)
    assert len(calls) == 1 and reused["cached"] and info["fetched_at"] == reused["fetched_at"]
    assert list(second.amenity) == ["pharmacy"]
    osm.fetch_osm_features(boundary, {"amenity": ["pharmacy"]}, lambda: None, tmp_path, refresh=True)
    assert len(calls) == 2
    cached_file = next(tmp_path.glob('*.json'))
    contents = json.loads(cached_file.read_text())
    contents["responses"][0]["elements"] = []
    cached_file.write_text(json.dumps(contents))
    with pytest.raises(osm.OSMCollectionError, match="cache"):
        osm.fetch_osm_features(boundary, {"amenity": ["pharmacy"]}, lambda: None, tmp_path)


def test_successful_empty_is_cached_and_not_a_failure(tmp_path, monkeypatch):
    monkeypatch.setattr(osm, "_request", lambda *args: {"elements": []})
    frame, info = osm.fetch_osm_features(box(30, 60, 30.01, 60.01), {"leisure": ["park"]}, lambda: None, tmp_path)
    assert frame.empty and info["status"] == "empty"


def test_overpass_partial_response_is_retried_and_never_becomes_empty(monkeypatch):
    calls = []
    def post(*args, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(raise_for_status=lambda: None,
                               json=lambda: {"elements": [node(1, {})], "remark": "runtime error: Query timed out"})
    monkeypatch.setattr(requests, "post", post)
    with pytest.raises(osm.OSMCollectionError, match="2 attempts"):
        osm._request("query", "https://example.test/api", 10, lambda: None)
    assert len(calls) == 2


def test_cancel_before_request_propagates_without_network(monkeypatch):
    monkeypatch.setattr(requests, "post", lambda *a, **kw: pytest.fail("network after cancellation"))
    def cancel():
        raise InterruptedError("cancelled")
    with pytest.raises(InterruptedError):
        osm._request("query", "https://example.test/api", 10, cancel)


def test_html_database_error_is_reported_instead_of_successful_empty(monkeypatch):
    def decode():
        raise ValueError("not JSON")
    response = SimpleNamespace(raise_for_status=lambda: None, json=decode, status_code=200,
                               text="<html><p>Error: database unavailable</p></html>")
    monkeypatch.setattr(requests, "post", lambda *a, **kw: response)
    with pytest.raises(osm.OSMCollectionError, match="database unavailable"):
        osm._request("query", "https://example.test/api", 10, lambda: None)


def test_resume_collection_reuses_completed_queries(tmp_path, monkeypatch):
    queries = [{"amenity": ["pharmacy"]}, {"leisure": ["park"]}]
    monkeypatch.setattr(osm, "collection_queries", lambda profile: queries)
    calls, failed = [], [True]
    def request(query, *args):
        calls.append(query)
        if '["leisure"=' in query and failed[0]:
            raise osm.OSMCollectionError("temporary source failure")
        return {"elements": [node(1, {"amenity": "pharmacy"})] if '["amenity"=' in query else []}
    monkeypatch.setattr(osm, "_request", request)
    boundary = box(30, 60, 30.01, 60.01)
    with pytest.raises(osm.OSMCollectionError):
        osm.collect_services(boundary, "core", lambda stage: None, tmp_path)
    failed[0] = False
    result, report = osm.collect_services(boundary, "core", lambda stage: None, tmp_path)
    assert len(result) == 1
    assert report["queries"][0]["cached"]
    assert sum('["amenity"=' in q for q in calls) == 1


def test_exact_and_rules_and_cross_query_element_deduplication(monkeypatch):
    frames = {
        "railway": gpd.GeoDataFrame([
            {"element_type": "node", "osmid": 1, "railway": "station", "station": "subway", "geometry": Point(30.002, 60.002)},
            {"element_type": "node", "osmid": 2, "railway": "station", "geometry": Point(30.003, 60.003)}], crs=4326),
        "station": gpd.GeoDataFrame([{"element_type": "node", "osmid": 1, "railway": "station", "station": "subway", "geometry": Point(30.002, 60.002)}], crs=4326),
    }
    def fetch(polygon, tags, *args):
        return frames.get(next(iter(tags)), gpd.GeoDataFrame(geometry=[], crs=4326)), {"tags": tags, "status": "complete"}
    monkeypatch.setattr(osm, "fetch_osm_features", fetch)
    result, report = osm.collect_services(box(30, 60, 30.01, 60.01), "core", lambda stage: None)
    assert len(result) == 2 and report["duplicates_removed"] == 1
    assert osm.classify(result.iloc[0].where(result.iloc[0].notna(), None).to_dict(), "core") == ["subway"]
    assert any("leisure" in tags for tags in osm.collection_queries())
    assert any("tourism" in tags for tags in osm.collection_queries())


def test_conflicting_snapshots_fail_instead_of_choosing_first(monkeypatch):
    def fetch(polygon, tags, *args):
        frame = gpd.GeoDataFrame([{"element_type": "node", "osmid": 1, "amenity": "pharmacy",
                                   "name": next(iter(tags)), "geometry": Point(30.002, 60.002)}], crs=4326)
        return frame, {"status": "complete"}
    monkeypatch.setattr(osm, "fetch_osm_features", fetch)
    with pytest.raises(osm.OSMCollectionError, match="conflicting OSM snapshots"):
        osm.collect_services(box(30, 60, 30.01, 60.01), "core", lambda stage: None)


def test_mcp_city_collection_preparation_audit_and_reuse(tmp_path, monkeypatch):
    import osmnx as ox
    boundary = gpd.GeoDataFrame(geometry=[box(30, 60, 30.01, 60.01)], crs=4326)
    roads = gpd.GeoDataFrame(geometry=[LineString([(30.005, 60), (30.005, 60.01)])], crs=4326)
    calls = []
    def request(query, *args):
        calls.append(query)
        return {"elements": polygon_response() if '["amenity"=' in query else []}
    monkeypatch.setattr(osm, "_request", request)
    monkeypatch.setattr(ox, "geocode_to_gdf", lambda *a, **kw: boundary)
    monkeypatch.setattr(ox, "graph_from_polygon", lambda *a, **kw: object())
    monkeypatch.setattr(ox, "graph_to_gdfs", lambda graph: (None, roads))
    monkeypatch.setattr(ox, "save_graphml", lambda graph, path: path.write_text('<graphml/>'))
    data, output = tmp_path / "data", tmp_path / "out"
    instance = server.get_mcp()
    monkeypatch.setattr(server, "get_mcp_settings", lambda: SimpleNamespace(data_dir=data, output_dir=output))
    reset_session_store()

    async def call(name, **args):
        _, response = await instance.call_tool(name, args)
        return response

    def invoke(name, **args):
        return asyncio.run(call(name, **args))

    try:
        queued = invoke("prepare_city", scenario_id="pilot", osm_relation_id=42, service_profile="core")
        job = wait(output, queued["job_id"])
        assert job["status"] == "completed", job
        assert job["model"]["metadata"]["prepared_service_count"] == 1
        model = data / "pilot" / "osm_model"
        assert (model / "audit/service_preparation.json").is_file()
        persisted = json.loads((model / "audit/service_preparation.json").read_text())
        assert persisted["event_counts"]["point_absorbed"] == 1
        assert persisted["status"] == "partial" and not persisted["provision_ready"]
        assert len(persisted["assignments"]) == 1
        blocks = gpd.read_file(model / "data/blocks_with_services.gpkg")
        assert blocks.count_school.sum() == 1
        assert not any(c.startswith("capacity_") for c in blocks)
        opened = invoke("open_session", session_id="pilot-session", scenario_id="pilot")
        assert opened["data_dir"].endswith('osm_model/data')
        layers = invoke("list_city_layers", session_id="pilot-session")
        assert {"services", "prepared_services", "raw_services"} <= set(layers["layers"])
        loaded = invoke("load_city_layer", layer="prepared_services", session_id="pilot-session")
        assert loaded["stage"] == "prepared" and loaded["report_available"]
        assert invoke("load_city_layer", layer="services", session_id="pilot-session")["stage"] == "prepared"
        report = invoke("get_service_preparation_report", session_id="pilot-session")
        assert report["total"] >= 1
        sources = invoke("get_service_preparation_report", section="sources", session_id="pilot-session")
        assert {s["source_key"] for s in sources["items"]} == {"node/1", "way/100"}
        clean = invoke("get_result_page", result_key="prepared_services", session_id="pilot-session")
        assert set(clean["data"]["features"][0]["properties"]) == set(SERVICE_FIELDS) - {"geometry"}
        assert invoke("load_city_layer", layer="raw_services", session_id="pilot-session")["features"] == 2
        before = len(calls)
        assert invoke("prepare_city", scenario_id="pilot", osm_relation_id=42)["reused"]
        assert len(calls) == before
        mismatch = invoke("prepare_city", scenario_id="pilot", osm_relation_id=42, service_profile="extended")
        assert mismatch["status"] == "failed" and "profile" in mismatch["error"]
        reset_session_store()
        invoke("open_session", session_id="reopened", scenario_id="pilot")
        loaded = invoke("load_city_layer", layer="prepared_services", session_id="reopened")
        assert loaded["report_available"]
        assert invoke("get_service_preparation_report", section="sources", session_id="reopened")["total"] == 2
    finally:
        reset_session_store()


def test_failed_collection_never_publishes_a_city(tmp_path, monkeypatch):
    import osmnx as ox
    boundary = gpd.GeoDataFrame(geometry=[box(30, 60, 30.01, 60.01)], crs=4326)
    roads = gpd.GeoDataFrame(geometry=[LineString([(30.005, 60), (30.005, 60.01)])], crs=4326)
    monkeypatch.setattr(ox, "geocode_to_gdf", lambda *a, **kw: boundary)
    monkeypatch.setattr(ox, "graph_from_polygon", lambda *a, **kw: object())
    monkeypatch.setattr(ox, "graph_to_gdfs", lambda graph: (None, roads))
    def fail(*args):
        raise osm.OSMCollectionError("timeout")
    monkeypatch.setattr(osm, "_request", fail)
    data, output = tmp_path / "data", tmp_path / "out"
    queued = cities.start_city_job(data, output, "failed", 42)
    result = wait(output, queued["job_id"])
    assert result["status"] == "failed" and "timeout" in result["error"]
    assert not (data / "failed/osm_model").exists()


def test_unresolved_duplicates_make_category_counts_unknown(tmp_path, monkeypatch):
    import osmnx as ox
    import pandas as pd
    boundary = gpd.GeoDataFrame(geometry=[box(30, 60, 30.01, 60.01)], crs=4326)
    roads = gpd.GeoDataFrame(geometry=[LineString([(30.005, 60), (30.005, 60.01)])], crs=4326)
    monkeypatch.setattr(ox, "geocode_to_gdf", lambda *a, **kw: boundary)
    monkeypatch.setattr(ox, "graph_from_polygon", lambda *a, **kw: object())
    monkeypatch.setattr(ox, "graph_to_gdfs", lambda graph: (None, roads))
    monkeypatch.setattr(ox, "save_graphml", lambda graph, path: path.write_text('<graphml/>'))
    response = polygon_response()
    response[-1]["tags"].pop("name")
    monkeypatch.setattr(osm, "_request", lambda query, *args: {"elements": response if '["amenity"=' in query else []})
    metadata = cities._download_and_build(42, tmp_path / "model", lambda stage: None)
    blocks = gpd.read_file(tmp_path / "model/data/blocks_with_services.gpkg")
    assert blocks.count_school.isna().all()
    assert "school" in metadata["service_preparation"]["incomplete_count_categories"]
    assert blocks.count_pharmacy.sum() == 0


def test_model_info_checks_all_rows_and_unique_block_ids(tmp_path):
    data = tmp_path / "city/model/data"
    data.mkdir(parents=True)
    path = data / "blocks_with_services.gpkg"
    frame = gpd.GeoDataFrame({"block_id": [1, 2]}, geometry=[box(0, 0, 1, 1), None], crs=32636)
    frame.to_file(path, driver="GPKG", index=False)
    with pytest.raises(ValueError, match="valid blocks"):
        cities.model_info(tmp_path, "city")
    frame["geometry"] = [box(0, 0, 1, 1), box(1, 0, 2, 1)]
    frame["block_id"] = [1, 1]
    frame.to_file(path, driver="GPKG", index=False)
    with pytest.raises(ValueError, match="block_id"):
        cities.model_info(tmp_path, "city")
