import asyncio
import json
from pathlib import Path

import geopandas as gpd
import pandas as pd
import pytest
from shapely.geometry import Point, box

from blocksnet_agent.data_pipeline.documents import register_text
from blocksnet_agent.data_pipeline.enrichment import apply_evidence
from blocksnet_agent.data_pipeline.model import (assemble_model, publish_model, calculation_frame,
                                                validate_blocks, validate_matrix)
from blocksnet_agent.data_pipeline.preparation import prepare_services
from blocksnet_agent.data_pipeline.schemas import SERVICE_FIELDS


def fixture(capacity=True, positions=(2,), population=(100, 200)):
    blocks = gpd.GeoDataFrame({"block_id": [20, 10], "population": population,
                              "index_right": [4, 5], "capacity_school": [999, 999],
                              "geometry": [box(0, 0, 10, 10), box(10, 0, 20, 10)]}, crs=32636)
    source = gpd.GeoDataFrame([{"service_type": "school", "name": f"Школа {i}", "address": f"Улица {i}",
                                "geometry": Point(x, 2)} for i, x in enumerate(positions)], crs=32636)
    clean, prep = prepare_services(source)
    text = "Санкт-Петербург, Центральный район. " + " ".join(
        f"Школа {i}, Улица {i}: проектная вместимость 150 мест." for i in range(len(positions)))
    doc = register_text("https://school.example/info", text)
    claims = []
    for row in clean.to_dict("records"):
        item = {"service_id": row["service_id"], "document_id": doc["document_id"], "identity_name": row["name"],
                "identity_address": row["address"], "city": "Санкт-Петербург", "district": "Центральный район",
                "geometry_identity_confirmed": True, "observed_on": "2026-12-01",
                "excerpt": f'{row["name"]}, {row["address"]}: проектная вместимость 150 мест.',
                "attributes": {"is_active": True, "ownership": "public", "normative_scope": "local_normative"}}
        if capacity:
            item["capacity"] = {"metric": "design_capacity", "value": 150, "unit": "places"}
        claims.append(item)
    enriched, report = apply_evidence(clean, claims, {doc["document_id"]: doc}, "Санкт-Петербург", "Центральный район",
                                      as_of="2026-12-03", preparation=prep)
    matrix = pd.DataFrame([[0, 5], [7, 0]], index=[10, 20], columns=[10, 20])
    return blocks, enriched, report, matrix


def assemble(*args, **kwargs):
    return assemble_model(*args, as_of="2026-12-03", **kwargs)


def test_aggregation_boundary_once_and_clean_schema():
    blocks, services, report, matrix = fixture(positions=(10,))
    result, included, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    assert result.set_index("block_id").capacity_school.to_dict() == {20: 0, 10: 150}
    assert result.count_school.sum() == 1
    assert audit["assignments"][0]["boundary_candidates"] == [10, 20]
    assert audit["services"]["school"]["provision_ready"]
    assert "index_right" not in result
    assert set(included.columns) == set(SERVICE_FIELDS)
    assert blocks.capacity_school.tolist() == [999, 999]
    assert result.capacity_school.sum() == included.capacity.sum()
    assert "capacity_bus_stop" not in result


def test_unknown_capacity_is_not_zero():
    blocks, services, report, matrix = fixture(capacity=False, positions=(2, 3))
    result, _, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    assert pd.isna(result.iloc[0].capacity_school)
    assert result.iloc[1].capacity_school == 0
    assert result.iloc[0].count_school == 2
    assert "capacity_unknown_or_unverified" in audit["services"]["school"]["reasons"]
    with pytest.raises(ValueError, match="unknown"):
        calculation_frame(result, "school")


@pytest.mark.parametrize("issue", ["coverage", "population", "matrix", "review", "outside", "source_error", "expired"])
def test_readiness_gates(issue):
    blocks, services, report, matrix = fixture(positions=(30,) if issue == "outside" else (2,))
    if issue == "population":
        blocks.loc[0, "population"] = None
    if issue == "matrix":
        matrix = None
    if issue == "review":
        report["verified_attributes"][services.iloc[0].service_id].pop("is_active")
    if issue == "source_error":
        report["preparation"]["events"].append({"code": "empty_geometry", "record_ids": ["lost"]})
    if issue == "expired":
        for fields in report["field_provenance"].values():
            for origin in fields.values():
                origin["observed_on"] = "2020-01-01"
    result, _, audit = assemble(blocks, services, report, matrix, coverage_confirmed=issue != "coverage")
    assert not audit["services"]["school"]["provision_ready"]
    if issue in ("coverage", "review", "source_error", "expired"):
        assert result.count_school.isna().all()


def test_matrix_ids_and_block_overlap_rejected():
    blocks, services, report, matrix = fixture()
    with pytest.raises(ValueError, match="IDs"):
        assemble(blocks, services, report, matrix.rename(index={10: 99}))
    blocks.loc[1, "geometry"] = box(9, 0, 20, 10)
    with pytest.raises(ValueError, match="overlap"):
        validate_blocks(blocks)
    with pytest.raises(ValueError, match="NaN"):
        validate_matrix(pd.DataFrame([[0, None], [1, 0]], index=[10, 20], columns=[10, 20]), [10, 20])


def test_publish_null_roundtrip_and_immutability(tmp_path):
    blocks, services, report, matrix = fixture(capacity=False)
    result, included, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    path = publish_model(tmp_path, result, included, audit, matrix)
    restored = gpd.read_file(path / "data/blocks_with_services.gpkg")
    assert pd.isna(restored.iloc[0].capacity_school)
    metadata = json.loads((path / "metadata.json").read_text())
    assert "assignments" not in metadata and "audit.json" in metadata["files"]
    assert not metadata["services"]["school"]["provision_ready"]
    with pytest.raises(ValueError, match="already published"):
        publish_model(tmp_path, result, included, audit, matrix)


def test_guard_rejects_legacy_placeholders_and_readiness():
    blocks = pd.DataFrame({"population": [100], "capacity_school": [-1]})
    with pytest.raises(ValueError):
        calculation_frame(blocks, "school")
    blocks["capacity_school"] = 150
    blocks.attrs["service_model_readiness"] = {"school": {"provision_ready": False, "reasons": ["review"]}}
    blocks.attrs["service_model_valid_until"] = "2027-01-01"
    with pytest.raises(ValueError, match="review"):
        calculation_frame(blocks, "school")
    blocks.attrs["service_model_valid_until"] = "2020-01-01"
    with pytest.raises(ValueError, match="expired"):
        calculation_frame(blocks, "school")


def test_full_mcp_build_publish_open_and_session_isolation(tmp_path):
    from blocksnet_mcp.server import get_mcp
    from blocksnet_mcp.session import get_session_store, reset_session_store
    reset_session_store()
    session = get_session_store().get_or_create("builder", data_dir=tmp_path, output_dir=tmp_path)
    blocks, services, report, matrix = fixture()
    session.state.update(blocks=blocks, enriched_services=services, acc_mx=matrix,
                         _service_enrichment_reports={"enriched_services": report})

    def call(name, **kwargs):
        return asyncio.run(get_mcp().call_tool(name, {"session_id": "builder", **kwargs}))[1]

    result = call("build_service_model", coverage_confirmed=True)
    assert result["status"] == "ok"
    assert call("get_service_model_report", limit=1)["next_offset"] == 1
    published = call("publish_service_model")
    assert published["artifact_id"] in session.state["_mcp_artifacts"]
    opened = call("open_service_model")
    child = get_session_store().get(opened["session_id"])
    assert child.data_dir != session.data_dir
    assert child.state["enriched_services_restored"].service_id.tolist() == services.service_id.tolist()
    assert session.state["blocks"].capacity_school.tolist() == [999, 999]
    foreign = get_session_store().get_or_create("foreign", data_dir=tmp_path, output_dir=tmp_path)
    denied = asyncio.run(get_mcp().call_tool("open_service_model", {"session_id": foreign.session_id}))[1]
    assert denied["status"] == "failed"
    # Tampering is detected before reading a pickle or opening an analysis session.
    (child.data_dir / "acc_mx.pickle").write_bytes(b"broken")
    assert call("open_service_model")["status"] == "failed"
    reset_session_store()


def test_wrong_units_and_invalid_service_geometry_rejected():
    blocks, services, report, matrix = fixture()
    services.loc[services.index[0], "capacity_unit"] = "beds"
    with pytest.raises(ValueError, match="unit"):
        assemble(blocks, services, report, matrix)
    services.loc[services.index[0], "capacity_unit"] = "places"
    services.loc[services.index[0], "geometry"] = Point()
    with pytest.raises(ValueError, match="geometry"):
        assemble(blocks, services, report, matrix)


def test_unverified_numbers_removed_and_empty_included_layer_publishes(tmp_path):
    blocks, services, report, matrix = fixture(capacity=False)
    services["capacity"] = 999
    services["capacity_unit"] = "places"
    result, included, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    assert included.capacity.isna().all()
    assert pd.isna(result.iloc[0].capacity_school)
    report["verified_attributes"][services.iloc[0].service_id]["is_active"] = False
    result, included, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    assert included.empty and result.capacity_school.eq(0).all()
    path = publish_model(tmp_path, result, included, audit, matrix)
    assert gpd.read_file(path / "data/services.gpkg").empty


def test_published_model_loaded_with_readiness_and_block_ids(tmp_path):
    from blocksnet_agent.tools.data import ensure_blocks
    from blocksnet_agent.tools.provision import _service_df
    blocks, services, report, matrix = fixture(capacity=False)
    result, included, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    path = publish_model(tmp_path, result, included, audit, matrix)
    state = {}
    loaded = ensure_blocks(state, path / "data")
    assert loaded.index.tolist() == [20, 10]
    assert not loaded.attrs["service_model_readiness"]["school"]["provision_ready"]
    assert "не готова" in _service_df(state, path / "data", "school")
    assert "_lp_count" not in state


def test_published_model_ready_frame_and_geojson_null(tmp_path):
    from blocksnet_agent.tools.provision import _service_df
    blocks, services, report, matrix = fixture()
    result, included, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    path = publish_model(tmp_path, result, included, audit, matrix)
    frame = _service_df({}, path / "data", "school")
    assert isinstance(frame, pd.DataFrame)
    assert frame.capacity.tolist() == [150, 0]
    # No client coverage confirmation: even an absent category stays unknown.
    partial, _, _ = assemble(blocks, services, report, matrix)
    geojson = json.loads(partial.to_crs(4326).to_json())
    assert all(f["properties"]["capacity_school"] is None for f in geojson["features"])



def test_dual_readiness_strict_vs_hybrid_and_capacity_breakdown():
    blocks, services, report, matrix = fixture(positions=(2, 12))
    # First school is source-backed (150), second school is ml_imputed (300) under hybrid_median policy.
    sid0, sid1 = services.iloc[0].service_id, services.iloc[1].service_id
    services.loc[services.service_id == sid1, "capacity"] = 300
    report["policy"] = "hybrid_median"
    report["verified_attributes"][sid1]["capacity"] = 300
    report["field_provenance"][sid1]["capacity"] = {"method": "ml_imputed", "observed_on": "2026-12-01"}

    result, _, audit = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    school_r = audit["services"]["school"]

    # Backward-compatible strict readiness is False because of ml_imputed; hybrid readiness is True!
    assert school_r["provision_ready"] is False
    assert school_r["provision_ready_strict"] is False
    assert school_r["provision_ready_hybrid"] is True
    assert "capacity_estimated" in school_r["reasons"]
    assert school_r["capacity_breakdown"] == {
        "source": 1,
        "allocation": 0,
        "estimate": 0,
        "ml_imputed": 1,
        "calibrated_imputed": 0,
        "missing": 0,
        "verified_share": 0.5,
    }
    assert result.set_index("block_id").capacity_school.to_dict() == {20: 150, 10: 300}

    # If calibrated_imputed is used, it's counted separately and hybrid readiness remains True.
    report["policy"] = "hybrid_calibrated"
    report["field_provenance"][sid1]["capacity"]["method"] = "calibrated_imputed"
    _, _, audit_cal = assemble(blocks, services, report, matrix, coverage_confirmed=True)
    cal_r = audit_cal["services"]["school"]
    assert cal_r["provision_ready_strict"] is False
    assert cal_r["provision_ready_hybrid"] is True
    assert cal_r["capacity_breakdown"]["calibrated_imputed"] == 1
    assert cal_r["capacity_breakdown"]["verified_share"] == 0.5

    # If capacity is missing/unknown, BOTH strict and hybrid readiness must be False.
    blocks_m, services_m, report_m, matrix_m = fixture(capacity=False, positions=(2,))
    _, _, audit_m = assemble(blocks_m, services_m, report_m, matrix_m, coverage_confirmed=True)
    m_r = audit_m["services"]["school"]
    assert m_r["provision_ready"] is False
    assert m_r["provision_ready_strict"] is False
    assert m_r["provision_ready_hybrid"] is False
    assert m_r["capacity_breakdown"]["missing"] == 1
    assert m_r["capacity_breakdown"]["verified_share"] == 0.0
