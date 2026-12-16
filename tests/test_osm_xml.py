from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import geopandas as gpd
import pytest
from shapely.geometry import box

from blocksnet_agent.data_pipeline.osm_xml import download_map, read_map
from blocksnet_agent.data_pipeline.model import assemble_model
from test_service_model import fixture

XML = b'''<?xml version="1.0" encoding="UTF-8"?>
<osm version="0.6" generator="test">
<node id="1" lat="59.9161" lon="30.3261"><tag k="amenity" v="school"/><tag k="name" v="School"/></node>
<node id="2" lat="59.916" lon="30.326"/>
<node id="3" lat="59.916" lon="30.327"/>
<node id="4" lat="59.917" lon="30.327"/>
<node id="5" lat="59.917" lon="30.326"/>
<way id="10"><nd ref="2"/><nd ref="3"/><nd ref="4"/><nd ref="5"/><nd ref="2"/><tag k="highway" v="residential"/></way>
<relation id="20"><member type="way" ref="999" role="outer"/><tag k="type" v="multipolygon"/><tag k="amenity" v="school"/></relation>
</osm>'''
BBOX = [30.326, 59.916, 30.327, 59.917]


def test_read_xml_preserves_element_ids_and_records_incomplete_relations(tmp_path):
    path = tmp_path / "map.osm"
    path.write_bytes(XML)
    services, roads, source = read_map(path, box(*BBOX))
    assert services.osmid.tolist() == [1] and services.element_type.tolist() == ["node"]
    assert roads.osmid.tolist() == [10]
    assert source["status"] == "partial" and source["incomplete_relation_ids"] == ["20"]
    assert source["sha256"] == sha256(XML).hexdigest()


@pytest.mark.parametrize("payload", [b'<!DOCTYPE osm [<!ENTITY x "test">]><osm/>',
                                     XML.replace(b'<nd ref="2"/>', b'<nd ref="999"/>'), b'<html/>'])
def test_malformed_or_incomplete_way_snapshots_rejected(tmp_path, payload):
    path = tmp_path / "map.osm"
    path.write_bytes(payload)
    with pytest.raises(ValueError):
        read_map(path, box(*BBOX))


def test_provenance_checksum_required_if_present(tmp_path):
    path = tmp_path / "map.osm"
    path.write_bytes(XML)
    path.with_suffix(".source.json").write_text(json.dumps({"sha256": "wrong"}))
    with pytest.raises(ValueError, match="checksum"):
        read_map(path, box(*BBOX))


def test_incomplete_nested_relations_propagate_to_parents(tmp_path):
    path = tmp_path / "map.osm"
    path.write_bytes(XML.replace(b'</osm>', b'<relation id="21"><member type="relation" ref="20" role=""/></relation></osm>'))
    _, _, source = read_map(path, box(*BBOX))
    assert source["incomplete_relation_ids"] == ["20", "21"]


def test_download_bounded_snapshot_and_provenance(tmp_path, monkeypatch):
    from blocksnet_agent.data_pipeline import osm_xml
    class Response:
        def __enter__(self): return self
        def __exit__(self, *args): pass
        def raise_for_status(self): pass
        def iter_content(self, *args): yield XML
    calls = []
    def get(*args, **kwargs):
        calls.append((args, kwargs))
        return Response()
    monkeypatch.setattr(osm_xml.requests, "get", get)
    path = tmp_path / "map.osm"
    metadata = download_map(BBOX, path)
    assert metadata["live_network"] and metadata["sha256"] == sha256(XML).hexdigest()
    assert calls[0][0][0] == "https://api.openstreetmap.org/api/0.6/map"
    assert read_map(path, box(*BBOX))[2]["provenance"]["fetched_at"] == metadata["fetched_at"]
    with pytest.raises(ValueError, match="already exists"):
        download_map(BBOX, path)
    with pytest.raises(ValueError, match="limited"):
        download_map([0, 0, 1, 1], tmp_path / "large.osm")
    assert len(calls) == 1
    monkeypatch.setattr(osm_xml, "MAX_BYTES", 1)
    with pytest.raises(ValueError, match="size/time"):
        download_map(BBOX, tmp_path / "overflow.osm")
    assert not (tmp_path / "overflow.osm").exists()


def test_partial_source_cannot_be_overridden_by_coverage_assertion():
    blocks, services, report, matrix = fixture()
    report["preparation"]["collection"] = {"status": "partial"}
    result, _, audit = assemble_model(blocks, services, report, matrix, coverage_confirmed=True, as_of="2026-12-03")
    assert result.count_school.isna().all()
    assert not audit["services"]["school"]["provision_ready"]


def test_full_pilot_mcp_and_disk_recovery_on_recorded_xml(tmp_path):
    from blocksnet_mcp.session import reset_session_store
    path = tmp_path / "map.osm"
    path.write_bytes(XML)
    services, roads, collection = read_map(path, box(*BBOX))
    boundary = gpd.GeoDataFrame(geometry=[box(*BBOX)], crs=4326)
    pilot_path = Path(__file__).resolve().parents[1] / "scripts/pilot_service_pipeline.py"
    spec = importlib.util.spec_from_file_location("bounded_pilot", pilot_path)
    pilot = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(pilot)
    args = SimpleNamespace(output=tmp_path, refresh=False, city="Санкт-Петербург", district="Центральный район")
    try:
        result = pilot.full_model_pilot(boundary, services, args, lambda stage: None, roads, collection)
        assert result["model_version"] == result["restored"]
        assert result["catalog_total"] == 1
        assert result["enrichment"]["review"] == 1
        assert result["status"] == "partial"
        assert all(not item["provision_ready"] for item in result["readiness"]["items"])
    finally:
        reset_session_store()
