"""Meaningful geometric, subject-schema and transport regression cases."""
import asyncio
import base64
import json
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point, Polygon, LineString, box, mapping

from blocksnet_agent.data_pipeline.preparation import prepare_services
from blocksnet_agent.data_pipeline.registry import classify, service_registry
from blocksnet_agent.data_pipeline.schemas import SERVICE_FIELDS, integer_value
from blocksnet_mcp.server import get_mcp
from blocksnet_mcp.session import get_session_store, reset_session_store


def layer(rows):
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=32636)


def test_profiles_and_subway_classification():
    assert len(service_registry()) == 22
    assert len(service_registry("extended")) == 37
    assert {k for k, v in service_registry("extended").items() if v.capacity_requirement == "required"} == {
        "hospital", "kindergarten", "polyclinic", "college", "university", "school", "stadium"}
    assert classify({"railway": "station", "station": "subway"}, "core") == ["subway"]
    with pytest.raises(ValueError):
        service_registry("typo")


def test_registry_matches_extracted_source_requirements():
    snapshot = json.loads((Path(__file__).resolve().parents[1] / "docs/data-pipeline/input-manifest.json").read_text())
    registry = service_registry("extended")
    assert list(registry) == [row["name"] for row in snapshot["services"]]
    for row in snapshot["services"]:
        requirement = {"Да": "required", "Нет": "none", "По возможности - да": "optional"}[row["capacity_requirement"].strip()]
        assert registry[row["name"]].capacity_requirement == requirement


def test_merge_before_conversion_preserves_attributes_and_source():
    src = layer([
        {"name": "Школа 1", "amenity": "school", "geometry": box(0, 0, 10, 10), "operator": "A"},
        {"name": "Школа 1", "amenity": "school", "address": "Улица, 1", "capacity": "150",
         "capacity_unit": "places", "geometry": Point(5, 5)},
    ])
    original = src.copy()
    result, report = prepare_services(src)
    assert len(result) == 1
    assert result.iloc[0]["address"] == "Улица, 1"
    assert result.iloc[0]["capacity"] == 150
    assert result.geometry.iloc[0].geom_type == "Point"
    assert report["event_counts"]["point_absorbed"] == 1
    assert len(report["lineage"][0]["record_ids"]) == 2
    assert set(result) == set(SERVICE_FIELDS)
    assert any(s["properties"].get("operator") == "A" for s in report["sources"].values())
    pd.testing.assert_frame_equal(src, original)
    reversed_result, _ = prepare_services(src.iloc[::-1])
    pd.testing.assert_frame_equal(result, reversed_result)


def test_conflicting_capacity_not_selected_by_maximum():
    src = layer([{"name": "School", "amenity": "school", "capacity": cap, "capacity_unit": "places", "geometry": geom}
                 for cap, geom in [(100, box(0, 0, 10, 10)), (200, Point(5, 5))]])
    result, report = prepare_services(src)
    assert len(result) == 2
    assert report["status"] == "partial"
    assert report["event_counts"]["attribute_conflict"] == 1


def test_multiple_campuses_are_ambiguous_and_different_facilities_survive():
    src = layer([{"name": name, "amenity": "school", "geometry": geom} for name, geom in [
        ("School", box(0, 0, 10, 10)), ("School", Point(2, 2)), ("School", Point(8, 8)), ("Other", Point(5, 5))]])
    result, report = prepare_services(src)
    assert len(result) == 4
    assert report["event_counts"]["ambiguous_intersection"] == 2


def test_empty_invalid_and_unsupported_geometries_are_reported():
    src = layer([{"amenity": "school", "geometry": geom} for geom in [
        None, Point(), Polygon([(0, 0), (2, 2), (0, 2), (2, 0), (0, 0)]), LineString([(0, 0), (1, 1)])]])
    result, report = prepare_services(src)
    assert result.empty
    assert set(report["event_counts"]) == {"missing_geometry", "empty_geometry", "invalid_geometry", "unsupported_geometry"}
    assert report["status"] == "partial"


def test_polygon_categories_remain_polygonal_and_points_are_not_fabricated():
    result, report = prepare_services(layer([
        {"leisure": "park", "name": "Park", "geometry": box(0, 0, 10, 10)},
        {"amenity": "parking", "geometry": Point(20, 20)}]))
    assert list(result.geometry.geom_type) == ["Polygon"]
    assert report["event_counts"]["polygon_required"] == 1


def test_exact_duplicates_removed_and_element_types_do_not_collide():
    rows = [{"amenity": "pharmacy", "geometry": Point(i, 0), "element_type": typ, "osmid": 1}
            for i, typ in enumerate(["node", "way"])]
    result, report = prepare_services(layer([*rows, rows[0]]))
    assert len(result) == 2
    assert report["event_counts"]["duplicate_removed"] == 1
    assert result.service_id.is_unique


def test_unknown_capacity_remains_nullable_and_units_are_required():
    result, report = prepare_services(layer([{"amenity": "school", "geometry": Point(0, 0)}]))
    assert pd.isna(result.capacity.iloc[0])
    assert str(result.capacity.dtype) == "Int64"
    assert report["missing_required_capacity"] == 1
    assert not report["provision_ready"]
    invalid, report = prepare_services(layer([{"amenity": "school", "capacity": 10, "geometry": Point(0, 0)}]))
    assert invalid.empty
    assert report["event_counts"]["capacity_unit_requires_review"] == 1


@pytest.mark.parametrize("value", [True, -1, float("inf"), "80-110", ">7000", "1.5"])
def test_no_technical_or_range_capacity(value):
    with pytest.raises(ValueError):
        integer_value(value)


def test_missing_crs_does_not_get_assumed():
    src = layer([{"amenity": "pharmacy", "geometry": Point(0, 0)}]).set_crs(None, allow_override=True)
    with pytest.raises(ValueError, match="CRS"):
        prepare_services(src)


def test_concave_polygon_point_stays_inside_and_repeat_is_stable():
    poly = Polygon([(0, 0), (10, 0), (10, 1), (1, 1), (1, 10), (0, 10), (0, 0)])
    result, _ = prepare_services(layer([{"amenity": "pharmacy", "geometry": poly}]))
    assert poly.covers(result.geometry.iloc[0])
    again, _ = prepare_services(result)
    pd.testing.assert_frame_equal(result, again)


def test_boundary_point_merges_but_unknown_identity_requires_review():
    src = layer([{"amenity": "pharmacy", "name": "A", "geometry": g}
                 for g in [box(0, 0, 10, 10), Point(0, 5)]])
    result, report = prepare_services(src)
    assert len(result) == 1
    assert report["event_counts"]["point_absorbed"] == 1
    src.loc[1, "name"] = None
    result, report = prepare_services(src)
    assert len(result) == 2
    assert report["event_counts"]["unresolved_identity"] == 1
    assert report["status"] == "partial"


def test_shared_source_identifier_conflicts_do_not_produce_duplicate_ids():
    result, report = prepare_services(layer([
        {"osmid": 1, "element_type": "node", "amenity": "pharmacy", "name": name, "geometry": Point(0, 0)}
        for name in ["A", "B"]]))
    assert result.empty
    assert report["event_counts"]["conflicting_identifier"] == 2


def test_empty_wgs84_layer_and_null_geometry():
    result, report = prepare_services(gpd.GeoDataFrame(geometry=[], crs=4326))
    assert result.empty and report["input_features"] == 0
    src = gpd.GeoDataFrame([{"amenity": "pharmacy", "geometry": None},
                            {"amenity": "pharmacy", "geometry": Point(30, 60)}], crs=4326)
    result, report = prepare_services(src)
    assert len(result) == 1
    assert report["event_counts"]["missing_geometry"] == 1
    result, report = prepare_services(src.iloc[:1])
    assert result.empty
    assert report["event_counts"]["missing_geometry"] == 1


def test_subject_identity_ignores_technical_columns_and_capacity_updates():
    src = layer([{"amenity": "school", "name": "A", "geometry": Point(0, 0)}])
    result, _ = prepare_services(src)
    src["index_right"] = 42
    src["capacity"] = 100
    src["capacity_unit"] = "places"
    changed, _ = prepare_services(src)
    assert changed.service_id.iloc[0] == result.service_id.iloc[0]


def test_mcp_preparation_report_and_clean_download(tmp_path):
    reset_session_store()
    session = get_session_store().get_or_create("pipeline-one", output_dir=tmp_path)
    get_session_store().get_or_create("pipeline-two")
    features = {"type": "FeatureCollection", "features": [{"type": "Feature", "id": "node/1",
        "geometry": mapping(Point(30, 60)), "properties": {"amenity": "pharmacy", "name": "Аптека", "index_right": 9}}]}

    async def call(name, **arguments):
        _, response = await get_mcp().call_tool(name, arguments)
        return response

    def invoke(name, **args):
        return asyncio.run(call(name, **args))

    try:
        names = {t.name for t in asyncio.run(get_mcp().list_tools())}
        assert {"get_service_registry", "import_service_layer", "inspect_service_layer",
                "prepare_service_layer", "get_service_preparation_report"} <= names
        assert invoke("get_service_registry")["status"] == "ok"
        assert invoke("import_service_layer", geojson=features, session_id="pipeline-one")["status"] == "ok"
        assert invoke("prepare_service_layer", source_key="raw_services", session_id="pipeline-two")["status"] == "failed"
        prepared = invoke("prepare_service_layer", source_key="raw_services", session_id="pipeline-one")
        assert prepared["status"] == "ok", prepared
        assert prepared["output_features"] == 1
        report = invoke("get_service_preparation_report", section="sources", limit=1, session_id="pipeline-one")
        assert report["items"][0]["source_key"] == "node/1"
        assert report["items"][0]["properties"]["index_right"] == 9
        page = invoke("get_result_page", result_key="prepared_services", session_id="pipeline-one")
        assert "index_right" not in page["data"]["features"][0]["properties"]
        artifact = invoke("export_session_result", result_key="prepared_services", session_id="pipeline-one")
        assert artifact["status"] == "ok", artifact
        chunk = invoke("get_artifact_chunk", artifact_id=artifact["artifact_id"], session_id="pipeline-one")
        path = tmp_path / "download.gpkg"
        path.write_bytes(base64.b64decode(chunk["data_base64"]))
        downloaded = gpd.read_file(path)
        assert set(downloaded) == set(SERVICE_FIELDS)
        assert "block_id" not in downloaded
        assert invoke("get_service_preparation_report", session_id="pipeline-two")["status"] == "failed"
        assert invoke("prepare_service_layer", source_key="raw_services", session_id="pipeline-one")["status"] == "failed"
        assert "raw_services" in session.state
        assert invoke("import_service_layer", geojson=features, source_key="blocks", session_id="pipeline-one")["status"] == "failed"
        assert invoke("inspect_service_layer", session_id="no-such-session")["error_code"] == "SESSION_NOT_FOUND"
        assert invoke("get_service_preparation_report", limit=0, session_id="pipeline-one")["status"] == "failed"
    finally:
        reset_session_store()
