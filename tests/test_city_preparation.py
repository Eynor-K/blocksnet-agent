import hashlib
import json
import time
import zipfile

import geopandas as gpd
import networkx as nx
import pytest
from shapely.geometry import LineString, Point, Polygon

from blocksnet_agent.context import resolve_context
from blocksnet_mcp import cities
from blocksnet_mcp.results import artifact_chunk, export_result


def blocks(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    gpd.GeoDataFrame({"block_id": [4]}, geometry=[Point(0, 0).buffer(.001)], crs=4326).to_file(path, driver="GPKG")


def wait(output, job):
    for _ in range(500):
        result = cities.city_job(output, job)
        if result["status"] in ("completed", "failed", "cancelled"):
            return result
        time.sleep(.01)
    pytest.fail("city job did not finish")


def test_existing_model_is_reused_and_opened_without_osm(tmp_path, monkeypatch):
    data, output = tmp_path / "data", tmp_path / "out"
    blocks(data / "testcity" / "model" / "data" / "blocks_with_services.gpkg")
    monkeypatch.setattr(cities, "_download_and_build", lambda *a: pytest.fail("unexpected OSM download"))
    result = cities.start_city_job(data, output, "testcity", 42)
    assert result["reused"] and result["status"] == "completed"
    ctx = resolve_context(scenario_id="testcity", project_id=None, data_dir=data, output_dir=output)
    assert ctx.data_dir == (data / "testcity" / "model" / "data").resolve()


def test_restore_archive_before_osm(tmp_path, monkeypatch):
    data, output = tmp_path / "data", tmp_path / "out"
    data.mkdir()
    source = tmp_path / "source.gpkg"
    blocks(source)
    archive = data / "_releases" / "city.zip"
    archive.parent.mkdir()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.write(source, "city/data/blocks_with_services.gpkg")
    entry = {"archive": archive.name, "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}
    (data / "manifest.json").write_text(json.dumps({"scenarios": {"city": entry}}))
    monkeypatch.setattr(cities, "_download_and_build", lambda *a: pytest.fail("unexpected OSM download"))
    queued = cities.start_city_job(data, output, "city", 42)
    result = wait(output, queued["job_id"])
    assert result["status"] == "completed", result
    assert result["reused"] and result["model"]["capabilities"]["blocks"]


def test_bad_registered_archive_never_falls_back_to_osm(tmp_path, monkeypatch):
    data, output = tmp_path / "data", tmp_path / "out"
    (data / "_releases").mkdir(parents=True)
    (data / "_releases" / "city.zip").write_bytes(b"corrupt")
    (data / "manifest.json").write_text(json.dumps({"scenarios": {"city": {"archive": "city.zip", "sha256": "wrong"}}}))
    monkeypatch.setattr(cities, "_download_and_build", lambda *a: pytest.fail("unexpected OSM download"))
    job = cities.start_city_job(data, output, "city", 42)
    result = wait(output, job["job_id"])
    assert result["status"] == "failed" and "SHA256" in result["error"]
    assert not (data / "city" / "osm_model").exists()


def test_osm_builder_and_reuse(tmp_path, monkeypatch):
    import osmnx as ox
    boundary = gpd.GeoDataFrame(geometry=[Polygon([(30, 60), (30.01, 60), (30.01, 60.01), (30, 60.01)])], crs=4326)
    road = gpd.GeoDataFrame(geometry=[LineString([(30.005, 60), (30.005, 60.01)])], crs=4326)
    amenities = gpd.GeoDataFrame({"amenity": ["school"], "element_type": ["node"], "osmid": [1]}, geometry=[Point(30.002, 60.002)], crs=4326)
    monkeypatch.setattr(ox, "geocode_to_gdf", lambda *a, **kw: boundary)
    monkeypatch.setattr(ox, "graph_from_polygon", lambda *a, **kw: object())
    monkeypatch.setattr(ox, "graph_to_gdfs", lambda g: (None, road))
    monkeypatch.setattr(ox, "save_graphml", lambda graph, path: path.write_text("<graphml/>") )
    from blocksnet_agent.data_pipeline import osm
    def fetch(polygon, tags, *args):
        frame = amenities if "amenity" in tags else road.iloc[0:0]
        return frame, {"tags": tags, "status": "empty" if frame.empty else "complete", "cached": False}
    monkeypatch.setattr(osm, "fetch_osm_features", fetch)
    data, output = tmp_path / "data", tmp_path / "out"
    queued = cities.start_city_job(data, output, "newcity", 42)
    result = wait(output, queued["job_id"])
    assert result["status"] == "completed", result
    assert not result["reused"]
    assert result["model"]["capabilities"] == {"blocks": True, "accessibility": False, "population": False, "service_capacity": False}
    assert cities.start_city_job(data, output, "newcity", 42)["reused"]
    with pytest.raises(ValueError, match="different OSM relation"):
        cities.start_city_job(data, output, "newcity", 43)


def test_export_download_is_session_scoped(tmp_path):
    state = {"graph": nx.MultiDiGraph()}
    state["graph"].add_edge(1, 2, key="edge", value=4)
    descriptor = export_result(state, "graph", tmp_path)
    part = artifact_chunk(state, descriptor["artifact_id"], 0, 100)
    assert part["data_base64"] and part["next_offset"] == 100
    with pytest.raises(ValueError, match="not found"):
        artifact_chunk({}, descriptor["artifact_id"], 0, 100)


def test_export_geopackage_roundtrip(tmp_path):
    import base64
    from blocksnet_mcp.results import export_result, artifact_chunk
    state = {"blocks": gpd.GeoDataFrame({"block_id": [9], "population": [100]}, geometry=[Point(0, 0)], crs=4326)}
    descriptor = export_result(state, "blocks", tmp_path)
    payload, offset = bytearray(), 0
    while offset is not None:
        chunk = artifact_chunk(state, descriptor["artifact_id"], offset, 4096)
        payload.extend(base64.b64decode(chunk["data_base64"]))
        offset = chunk["next_offset"]
    assert hashlib.sha256(payload).hexdigest() == descriptor["sha256"]
    restored = tmp_path / "restored.gpkg"
    restored.write_bytes(payload)
    assert int(gpd.read_file(restored)["block_id"].iloc[0]) == 9


def test_optional_walking_matrix_and_no_fabricated_population(tmp_path, monkeypatch):
    import osmnx as ox
    import pandas as pd
    boundary = gpd.GeoDataFrame(geometry=[Polygon([(30, 60), (30.01, 60), (30.01, 60.01), (30, 60.01)])], crs=4326)
    road = gpd.GeoDataFrame(geometry=[LineString([(30, 60.005), (30.01, 60.005)])], crs=4326)
    graph = nx.MultiDiGraph()
    graph.add_edge(1, 2, length=160)
    graph.add_edge(2, 1, length=160)
    monkeypatch.setattr(ox, "geocode_to_gdf", lambda *a, **kw: boundary)
    monkeypatch.setattr(ox, "graph_from_polygon", lambda *a, **kw: graph.copy())
    monkeypatch.setattr(ox, "graph_to_gdfs", lambda g: (None, road))
    monkeypatch.setattr(ox, "project_graph", lambda g, **kw: g)
    monkeypatch.setattr(ox.distance, "nearest_nodes", lambda g, x, y: [1] * len(x))
    monkeypatch.setattr(ox, "save_graphml", lambda g, path: path.write_text("<graphml/>") )
    from blocksnet_agent.data_pipeline import osm
    monkeypatch.setattr(osm, "fetch_osm_features", lambda *a, **kw: (road.iloc[0:0], {"status": "empty"}))
    target = tmp_path / "model"
    metadata = cities._download_and_build(42, target, lambda stage: None, True)
    matrix = pd.read_pickle(target / "data" / "acc_mx.pickle")
    assert matrix.shape == (len(matrix), len(matrix)) and (matrix.to_numpy().diagonal() == 0).all()
    assert "population" not in gpd.read_file(target / "data" / "blocks_with_services.gpkg")
    assert "4.8 km/h" in metadata["accessibility_method"]


def test_mcp_reuse_open_and_read_layer(tmp_path, monkeypatch):
    import asyncio
    from types import SimpleNamespace
    import blocksnet_mcp.server as server
    from blocksnet_mcp.session import reset_session_store

    data, output = tmp_path / "data", tmp_path / "out"
    blocks(data / "city" / "model" / "data" / "blocks_with_services.gpkg")
    instance = server.get_mcp()
    monkeypatch.setattr(server, "get_mcp_settings", lambda: SimpleNamespace(data_dir=data, output_dir=output))
    reset_session_store()

    async def scenario():
        async def call(name, args):
            _, structured = await instance.call_tool(name, args)
            return structured
        reused = await call("prepare_city", {"scenario_id": "city", "osm_relation_id": 42})
        assert reused["status"] == "completed" and reused["reused"]
        opened = await call("open_session", {"session_id": "geo-test", "scenario_id": "city"})
        assert opened["data_dir"].endswith("city/model/data")
        loaded = await call("load_city_layer", {"session_id": "geo-test", "layer": "blocks"})
        assert loaded["status"] == "ok"
        page = await call("get_result_page", {"session_id": "geo-test", "result_key": "blocks"})
        assert page["data"]["features"][0]["properties"]["block_id"] == 4

    try:
        asyncio.run(scenario())
    finally:
        reset_session_store()
