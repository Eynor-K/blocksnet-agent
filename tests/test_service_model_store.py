import asyncio
from hashlib import sha256
import json
import subprocess
import sys

import geopandas as gpd
from mcp.server.fastmcp import FastMCP
import pytest

from blocksnet_agent.data_pipeline.model import publish_model
from blocksnet_agent.data_pipeline.model_store import (catalog_scope, register_model, resolve_model,
                                                       list_models, effective_readiness)
from blocksnet_mcp.service_model import register_service_model_tools
from blocksnet_mcp.session import get_session_store, reset_session_store
from test_service_model import fixture, assemble


@pytest.fixture(autouse=True)
def sessions():
    reset_session_store()
    yield
    reset_session_store()


def server():
    mcp = FastMCP("durable-test")
    register_service_model_tools(mcp)
    return mcp


def call(mcp, name, sid="source", **kwargs):
    return asyncio.run(mcp.call_tool(name, {"session_id": sid, **kwargs}))[1]


def published(tmp_path):
    mcp = server()
    session = get_session_store().get_or_create("source", data_dir=tmp_path / "source", output_dir=tmp_path)
    blocks, services, report, matrix = fixture()
    session.state.update(blocks=blocks, enriched_services=services, acc_mx=matrix,
                         _service_enrichment_reports={"enriched_services": report})
    assert call(mcp, "build_service_model", coverage_confirmed=True)["status"] == "ok"
    result = call(mcp, "publish_service_model")
    assert result["status"] == "ok"
    return mcp, session, result["model_version"]


def test_restart_recovers_reports_input_documents_reexport_and_rebuild(tmp_path):
    mcp, session, version = published(tmp_path)
    reset_session_store()
    get_session_store().get_or_create("fresh", data_dir=tmp_path / "source", output_dir=tmp_path)
    catalog = call(mcp, "list_service_models", "fresh")
    assert catalog["total"] == 1 and catalog["items"][0]["model_version"] == version
    opened = call(mcp, "open_service_model", "fresh", model_version=version)
    sid = opened["session_id"]
    assert opened["model_version"] == version
    child = get_session_store().get(sid)
    assert child.state["_service_documents"]
    assert child.state["service_model"].attrs["service_model_valid_until"]
    assert child.state["enriched_services_restored"].crs.to_epsg() == 32636
    assert call(mcp, "get_service_model_report", sid)["model_version"] == version
    assert call(mcp, "list_service_models", sid)["total"] == 1
    # Re-export uses the original immutable bundle, including the matrix.
    exported = call(mcp, "publish_service_model", sid)
    assert exported["status"] == "ok" and exported["model_version"] == version
    rebuilt = call(mcp, "build_service_model", sid, source_key="enriched_services_restored",
                   result_key="service_model_rebuilt", coverage_confirmed=True)
    assert rebuilt["status"] == "ok" and rebuilt["model_version"] != version
    assert rebuilt["readiness"]["school"]["provision_ready"]


@pytest.mark.parametrize("context", ["data", "scenario", "project"])
def test_catalog_is_scoped_to_data_scenario_project(tmp_path, context):
    mcp, _, version = published(tmp_path)
    other = get_session_store().get_or_create("other", data_dir=tmp_path / ("other" if context == "data" else "source"),
                       output_dir=tmp_path, scenario_id="other" if context == "scenario" else None,
                       project_id="other" if context == "project" else None)
    assert call(mcp, "list_service_models", other.session_id)["total"] == 0
    assert call(mcp, "open_service_model", other.session_id, model_version=version)["status"] == "failed"


@pytest.mark.parametrize("filename", ["metadata.json", "audit.json", "data/services.gpkg", "data/acc_mx.pickle"])
def test_corruption_is_rejected_before_open(tmp_path, filename):
    mcp, _, version = published(tmp_path)
    path = tmp_path / ".service-models" / version / filename
    path.write_bytes(path.read_bytes() + b"corrupt")
    assert call(mcp, "open_service_model", model_version=version)["status"] == "failed"
    if filename == "metadata.json":
        assert call(mcp, "list_service_models")["items"][0]["status"] == "corrupt"


@pytest.mark.parametrize("version", ["../outside", "A" * 32, "abc", "/tmp/model"])
def test_bad_version_id_rejected(tmp_path, version):
    mcp, _, _ = published(tmp_path)
    assert call(mcp, "open_service_model", model_version=version)["status"] == "failed"


def test_missing_required_hash_cannot_open(tmp_path):
    mcp, _, version = published(tmp_path)
    root = tmp_path / ".service-models"
    path = root / version / "metadata.json"
    metadata = json.loads(path.read_text())
    metadata["files"].pop("data/services.gpkg")
    path.write_text(json.dumps(metadata))
    scope = catalog_scope(tmp_path / "source")
    record_path = root / "catalog" / scope / (version + ".json")
    record = json.loads(record_path.read_text())
    record["metadata_sha256"] = sha256(path.read_bytes()).hexdigest()
    record_path.write_text(json.dumps(record))
    assert call(mcp, "open_service_model", model_version=version)["status"] == "failed"


def test_real_new_process_can_find_and_verify_published_version(tmp_path):
    _, _, version = published(tmp_path)
    code = '''
from pathlib import Path
import sys
import asyncio
from mcp.server.fastmcp import FastMCP
from blocksnet_mcp.service_model import register_service_model_tools
from blocksnet_mcp.session import get_session_store
root = Path(sys.argv[1])
server = FastMCP('new-process')
register_service_model_tools(server)
get_session_store().get_or_create('new', data_dir=root / 'source', output_dir=root)
def call(name, **args):
    return asyncio.run(server.call_tool(name, args))[1]
assert call('list_service_models', session_id='new')['total'] == 1
opened = call('open_service_model', session_id='new', model_version=sys.argv[2])
assert opened['status'] == 'ok' and opened['model_version'] == sys.argv[2]
assert call('get_service_model_report', session_id=opened['session_id'])['total'] == 22
print('restored in independent process')
'''
    result = subprocess.run([sys.executable, "-c", code, str(tmp_path), version], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "independent process" in result.stdout


def test_incomplete_publication_not_listed_until_catalog_commit(tmp_path):
    blocks, services, report, matrix = fixture()
    result, included, audit = assemble(blocks, services, report, matrix)
    path = publish_model(tmp_path, result, included, audit, matrix)
    scope = catalog_scope(tmp_path)
    assert list_models(tmp_path, scope)["total"] == 0
    register_model(tmp_path, scope, path.name)
    assert list_models(tmp_path, scope)["total"] == 1
    assert register_model(tmp_path, scope, path.name)["model_version"] == path.name
    with pytest.raises(ValueError):
        list_models(tmp_path, scope, limit=101)


def test_expired_readiness_and_review_input_preserved(tmp_path):
    blocks, services, report, matrix = fixture(capacity=False, positions=(2, 3))
    report["verified_attributes"][services.iloc[0].service_id].pop("is_active")
    result, included, audit = assemble(blocks, services, report, matrix)
    root = tmp_path / ".service-models"
    path = publish_model(root, result, included, audit, matrix)
    scope = catalog_scope(tmp_path / "source")
    metadata = register_model(root, scope, path.name)
    metadata["valid_until"] = "2020-01-01"
    assert not effective_readiness(metadata)["school"]["provision_ready"]
    assert "evidence_expired" in effective_readiness(metadata)["school"]["reasons"]
    get_session_store().get_or_create("source", data_dir=tmp_path / "source", output_dir=tmp_path)
    opened = call(server(), "open_service_model", model_version=path.name)
    child = get_session_store().get(opened["session_id"])
    assert len(child.state["enriched_services_restored"]) == 2
    assert len(child.state["service_model_services"]) == 1
