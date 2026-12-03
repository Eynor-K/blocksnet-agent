"""Versioned model assembly tools; never replace a session's source model."""
from functools import wraps
from hashlib import sha256
import json
from pathlib import Path
import re
from threading import RLock
from typing import Any
import uuid
import zipfile

from .envelope import build_envelope
from .session import get_session_store


def register_service_model_tools(mcp):
    def guarded(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                return build_envelope(fn.__name__, kwargs.get("session_id", "default"), "",
                                      error_code="SERVICE_MODEL_ERROR", error=str(exc))
        return call

    def session_for(sid):
        session = get_session_store().get(sid)
        if session is None:
            raise ValueError("session not found")
        return session

    def lock(session):
        return session.state.setdefault("_service_preparation_lock", RLock())

    @guarded
    def build_service_model(source_key: str = "enriched_services", blocks_key: str = "blocks",
                            result_key: str = "service_model", coverage_confirmed: bool = False,
                            session_id: str = "default") -> dict[str, Any]:
        """Assemble clean blocks and eligible services, with separate audit and readiness.

        coverage_confirmed explicitly asserts coverage of the whole block territory
        for every category in the profile; it does not override geometry errors,
        review decisions, missing population/capacity or accessibility checks.
        Evidence is rechecked as of today. Existing source results stay unchanged.
        """
        import geopandas as gpd
        import pandas as pd
        from blocksnet_agent.data_pipeline.model import assemble_model
        session = session_for(session_id)
        with lock(session):
            if not re.fullmatch(r"service_model(?:_[a-zA-Z0-9]+)*", result_key):
                raise ValueError("choose service_model or service_model_<suffix>")
            if any(key in session.state for key in (result_key, result_key + "_services")):
                raise ValueError("result key already exists")
            enrichment = session.state.get("_service_enrichment_reports", {}).get(source_key)
            if enrichment is None or source_key not in session.state or blocks_key.startswith("_"):
                raise ValueError("an enriched source with audit and a public blocks key are required")
            blocks = session.state.get(blocks_key)
            if blocks is None and blocks_key == "blocks":
                path = session.state.get("_prepared_blocks_path", Path(session.data_dir) / "blocks_with_services.gpkg")
                blocks = gpd.read_file(path)
            if blocks is None:
                raise ValueError("blocks layer is unavailable")
            matrix = session.state.get("acc_mx")
            if matrix is None:
                path = Path(session.state.get("_prepared_acc_mx_path", Path(session.data_dir) / "acc_mx.pickle"))
                if path.is_file():
                    matrix = pd.read_pickle(path)
            assembled, services, report = assemble_model(blocks, session.state[source_key], enrichment, matrix,
                                                          coverage_confirmed=coverage_confirmed)
            session.state[result_key] = assembled
            session.state[result_key + "_services"] = services
            assembled.attrs["service_model_readiness"] = report["services"]
            assembled.attrs["service_model_valid_until"] = report["valid_until"]
            session.state.setdefault("_service_models", {})[result_key] = {
                "report": report, "matrix": matrix.copy() if matrix is not None else None,
                "blocks": assembled.copy(), "services": services.copy()}
        return {"status": report["status"], "result_key": result_key, "services_key": result_key + "_services",
                "model_version": report["model_version"], "blocks": len(assembled), "services": len(services),
                "readiness": report["services"]}

    @guarded
    def get_service_model_report(result_key: str = "service_model", section: str = "readiness",
                                 offset: int = 0, limit: int = 100, session_id: str = "default") -> dict[str, Any]:
        """Page readiness, assignments or unassigned IDs, without technical fields in subject layers."""
        session = session_for(session_id)
        with lock(session):
            report = session.state.get("_service_models", {}).get(result_key, {}).get("report")
            if report is None:
                raise ValueError("model report unavailable")
            if section not in ("readiness", "assignments", "unassigned_service_ids") or offset < 0 or not 1 <= limit <= 100:
                raise ValueError("invalid section or page")
            items = ([{"service_type": key, **value} for key, value in report["services"].items()]
                     if section == "readiness" else report[section])
            return {"status": report["status"], "model_version": report["model_version"],
                    "items": items[offset:offset + limit], "total": len(items),
                    "next_offset": offset + limit if offset + limit < len(items) else None}

    @guarded
    def publish_service_model(result_key: str = "service_model", session_id: str = "default") -> dict[str, Any]:
        """Persist an immutable version and downloadable ZIP with audit and file hashes.

        Partial models may be published for review; their calculation blockers are
        retained. Does not replace the scenario default. Open the returned version
        in a separate analysis session with open_service_model.
        """
        from blocksnet_agent.data_pipeline.model import publish_model
        session = session_for(session_id)
        with lock(session):
            entry = session.state.get("_service_models", {}).get(result_key)
            if entry is None:
                raise ValueError("build a model first")
            if "path" not in entry:
                root = Path(session.output_dir) / ".service-models"
                path = publish_model(root, entry["blocks"], entry["services"],
                                     entry["report"], entry["matrix"])
                entry["path"] = str(path)
            path = Path(entry["path"])
            token = uuid.uuid4().hex
            artifacts = Path(session.output_dir) / ".mcp-artifacts"
            artifacts.mkdir(parents=True, exist_ok=True)
            archive_path = artifacts / (token + ".zip")
            with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                for file in path.rglob("*"):
                    if file.is_file():
                        archive.write(file, str(file.relative_to(path)))
            session.state.setdefault("_mcp_artifacts", {})[token] = str(archive_path)
        return {"status": entry["report"]["status"], "model_version": entry["report"]["model_version"],
                "artifact_id": token, "size_bytes": archive_path.stat().st_size,
                "sha256": sha256(archive_path.read_bytes()).hexdigest(), "filename": archive_path.name}

    @guarded
    def open_service_model(result_key: str = "service_model", session_id: str = "default") -> dict[str, Any]:
        """Open this session's published version in a fresh, isolated analysis session."""
        session = session_for(session_id)
        with lock(session):
            entry = session.state.get("_service_models", {}).get(result_key, {})
            if "path" not in entry:
                raise ValueError("publish this model first")
            path = Path(entry["path"])
            metadata = json.loads((path / "metadata.json").read_text(encoding="utf-8"))
            for relative, expected in metadata["files"].items():
                file = (path / relative).resolve()
                if not file.is_relative_to(path.resolve()) or sha256(file.read_bytes()).hexdigest() != expected:
                    raise ValueError("published model checksum mismatch")
            child = get_session_store().get_or_create("model-" + uuid.uuid4().hex,
                        scenario_id=session.meta.get("scenario_id"), project_id=session.meta.get("project_id"),
                        data_dir=path / "data", output_dir=session.output_dir)
        return {"status": "ok", "session_id": child.session_id, "model_version": metadata["model_version"],
                "readiness": metadata["services"]}

    for fn in (build_service_model, get_service_model_report, publish_service_model, open_service_model):
        mcp.add_tool(fn)
