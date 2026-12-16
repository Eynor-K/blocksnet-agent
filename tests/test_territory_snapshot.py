"""Storage integrity: nullable fields, source preservation and failed exports."""
import json
import sqlite3

import geopandas as gpd
import pytest
from shapely.geometry import Point, box

from blocksnet_agent.data_pipeline.schemas import typed_frame, SERVICE_FIELDS
from blocksnet_agent.data_pipeline.territory_snapshot import _hash, standardize_snapshot


def snapshot(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    services = typed_frame([{"service_id": "school-1", "service_type": "school",
                             "is_children": True, "geometry": Point(5, 5)}], 32636)
    services.to_file(source / "piskarevka.gpkg", layer="services", driver="GPKG", index=False)
    gpd.GeoDataFrame({"name": ["Territory"]}, geometry=[box(0, 0, 10, 10)], crs=32636).to_file(
        source / "piskarevka.gpkg", layer="boundary", driver="GPKG", index=False)
    for name in ("buildings", "roads", "railways", "water"):
        gpd.GeoDataFrame({"object_id": ["way/1"]}, geometry=[box(1, 1, 2, 2)], crs=32636).to_file(
            source / "base_layers.gpkg", layer=name, driver="GPKG", index=False)
    (source / "raw").mkdir()
    (source / "raw/tile.osm").write_bytes(b"<osm/>\n")
    (source / "preparation_audit.json").write_text('{"technical": "retained"}')
    manifest = {"dataset_id": "test-v1", "scope": "Test", "profile": "core",
                "schema_version": 1, "registry_version": 1, "reference_used": False,
                "files": {str(p.relative_to(source)): _hash(p) for p in source.rglob("*") if p.is_file()}}
    (source / "manifest.json").write_text(json.dumps(manifest))
    return source


def test_collection_roundtrip_preserves_nulls_sources_and_readiness(tmp_path):
    source = snapshot(tmp_path)
    baseline = {p: _hash(p) for p in source.rglob("*") if p.is_file()}
    destination = tmp_path / "territory"
    result = standardize_snapshot(source, destination)
    assert result["status"] == "partial" and not result["capabilities"]["provision"]
    assert not list((destination / "model/data").iterdir())
    assert len(list((destination / "build/services").glob("*.gpkg"))) == 22
    assert (destination / "raw/osm/tile.osm").read_bytes() == b"<osm/>\n"
    with sqlite3.connect(destination / "build/services/school.gpkg") as db:
        assert db.execute('SELECT capacity, is_children FROM school').fetchone() == (None, 1)
        types = {row[1]: row[2] for row in db.execute('PRAGMA table_info(school)')}
        assert types["capacity"] == "INTEGER" and types["is_children"] == "BOOLEAN"
        assert set(types) - {"fid", "geom"} == set(SERVICE_FIELDS) - {"geometry"}
    empty = gpd.read_file(destination / "build/services/hospital.gpkg")
    assert empty.empty and set(empty) == set(SERVICE_FIELDS)
    assert {p: _hash(p) for p in baseline} == baseline
    output_manifest = json.loads((destination / "manifest.json").read_text())
    assert all(_hash(destination / relative) == expected
               for relative, expected in output_manifest["files"].items())
    with pytest.raises(FileExistsError):
        standardize_snapshot(source, destination)


def test_modified_source_is_rejected_before_destination_is_created(tmp_path):
    source = snapshot(tmp_path)
    (source / "raw/tile.osm").write_bytes(b"modified")
    with pytest.raises(ValueError, match="checksum mismatch"):
        standardize_snapshot(source, tmp_path / "territory")
    assert not (tmp_path / "territory").exists()


def test_failed_geometry_validation_leaves_no_partial_territory(tmp_path):
    source = snapshot(tmp_path)
    manifest_path = source / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    frame = gpd.read_file(source / "base_layers.gpkg", layer="water")
    frame.geometry = [None]
    frame.to_file(source / "base_layers.gpkg", layer="water", driver="GPKG", index=False)
    manifest["files"]["base_layers.gpkg"] = _hash(source / "base_layers.gpkg")
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(ValueError, match="invalid or empty"):
        standardize_snapshot(source, tmp_path / "territory")
    assert not (tmp_path / "territory").exists()
    assert not list(tmp_path.glob(".territory-*"))
