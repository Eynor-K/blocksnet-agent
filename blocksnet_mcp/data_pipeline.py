"""Session-scoped MCP entry points for deterministic service preparation."""
from __future__ import annotations

from functools import wraps
import re
from threading import RLock
from typing import Any

from blocksnet_mcp.envelope import build_envelope, ERROR_CODE_SESSION_NOT_FOUND
from blocksnet_mcp.session import get_session_store


def register_data_pipeline_tools(mcp):
    def guarded(fn):
        @wraps(fn)
        def call(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                return build_envelope(fn.__name__, kwargs.get("session_id", "default"), "",
                                      error_code=(ERROR_CODE_SESSION_NOT_FOUND if str(exc) == ERROR_CODE_SESSION_NOT_FOUND
                                                  else "SERVICE_PREPARATION_ERROR"), error=str(exc))
        return call

    def session_for(session_id):
        session = get_session_store().get(session_id)
        if session is None:
            raise ValueError(ERROR_CODE_SESSION_NOT_FOUND)
        return session

    def summary(report):
        return {k: v for k, v in report.items() if k not in ("events", "sources", "lineage", "assignments", "collection")}

    @guarded
    def get_service_registry(profile: str = "core") -> dict[str, Any]:
        """List core (22) or extended (37) service candidate filters, geometry and capacity units.

        Filters identify candidates. Ownership and normative eligibility still
        need evidence; the returned rules do not certify an institution.
        """
        from blocksnet_agent.data_pipeline.registry import registry_payload
        return {"status": "ok", **registry_payload(profile)}

    @guarded
    def import_service_layer(geojson: dict, session_id: str = "default",
                             source_key: str = "raw_services") -> dict[str, Any]:
        """Import a WGS84 GeoJSON FeatureCollection into an existing session.

        Up to 20000 features. Source is retained without normalization. Keys
        must start with raw_services; existing results cannot be overwritten.
        Alternatively load_city_layer('services') provides OSM source data.
        """
        import geopandas as gpd
        import numpy as np
        import shapely
        from blocksnet_agent.data_pipeline.preparation import MAX_FEATURES
        session = session_for(session_id)
        if not re.fullmatch(r"raw_services(?:_[a-zA-Z0-9]+)*", source_key):
            raise ValueError("source_key must be raw_services or raw_services_<suffix>")
        if geojson.get("type") != "FeatureCollection" or "crs" in geojson:
            raise ValueError("expected RFC 7946 WGS84 FeatureCollection without a crs member")
        features = geojson.get("features")
        if not isinstance(features, list) or len(features) > MAX_FEATURES:
            raise ValueError(f"features must be a list with at most {MAX_FEATURES} entries")
        for feature in features:
            if feature.get("type") != "Feature" or not isinstance(feature.get("properties"), (dict, type(None))):
                raise ValueError("each entry must be a GeoJSON Feature")
        frame = (gpd.GeoDataFrame.from_features(features, crs=4326) if features
                 else gpd.GeoDataFrame(geometry=[], crs=4326))
        # from_features drops the top-level Feature ID; keep it in raw data.
        frame["_source_feature_id"] = [feature.get("id") for feature in features]
        coordinates = shapely.get_coordinates(frame.geometry.array)
        if (not np.isfinite(coordinates).all() or (len(coordinates) and
                ((abs(coordinates[:, 0]) > 180).any() or (abs(coordinates[:, 1]) > 90).any()))):
            raise ValueError("coordinates must be finite WGS84 longitude/latitude")
        with session.state.setdefault("_service_preparation_lock", RLock()):
            if source_key in session.state:
                raise ValueError("source_key already exists; choose a new key")
            session.state[source_key] = frame
        return {"status": "ok", "session_id": session_id, "result_key": source_key, "features": len(frame)}

    @guarded
    def inspect_service_layer(source_key: str = "services", profile: str = "core",
                              service_type: str | None = None, session_id: str = "default") -> dict[str, Any]:
        """Inspect every source feature for geometry, categories, duplicates and attributes.

        Does not mutate the source or publish a model. Returns aggregate counts;
        prepare_service_layer additionally retains a paginated detailed report.
        service_type explicitly classifies a single-category input layer.
        """
        from blocksnet_agent.data_pipeline.preparation import prepare_services
        session = session_for(session_id)
        with session.state.setdefault("_service_preparation_lock", RLock()):
            if source_key not in session.state or source_key.startswith("_"):
                raise ValueError("source layer is unavailable in this session")
            _, report = prepare_services(session.state[source_key], profile, service_type)
        return {"session_id": session_id, "source_key": source_key, **summary(report)}

    @guarded
    def prepare_service_layer(source_key: str = "services", profile: str = "core",
                              service_type: str | None = None, repair_invalid: bool = False,
                              result_key: str = "prepared_services", session_id: str = "default") -> dict[str, Any]:
        """Normalize service candidates and reconcile intersecting points before polygon conversion.

        Preserves source, writes a clean subject layer and separate audit in the
        current session. Ambiguous matches are reported; no capacity is guessed.
        Use get_result_page/export_session_result for the result and
        get_service_preparation_report for audit. This is not model publication.
        """
        from blocksnet_agent.data_pipeline.preparation import prepare_services
        session = session_for(session_id)
        if not re.fullmatch(r"prepared_services(?:_[a-zA-Z0-9]+)*", result_key):
            raise ValueError("result_key must be prepared_services or prepared_services_<suffix>")
        with session.state.setdefault("_service_preparation_lock", RLock()):
            if source_key not in session.state or source_key.startswith("_"):
                raise ValueError("source layer is unavailable in this session")
            if result_key in session.state or result_key == source_key:
                raise ValueError("result_key already exists; choose a new key")
            frame, report = prepare_services(session.state[source_key], profile, service_type, repair_invalid)
            session.state[result_key] = frame
            session.state.setdefault("_service_preparation_reports", {})[result_key] = report
        return {"session_id": session_id, "result_key": result_key, **summary(report)}

    @guarded
    def get_service_preparation_report(result_key: str = "prepared_services", section: str = "events",
                                       offset: int = 0, limit: int = 100, session_id: str = "default") -> dict[str, Any]:
        """Read a bounded audit page: events, sources or lineage, separate from the subject layer.

        Sources include original attributes and geometry. Follow next_offset to
        inspect every record; the report belongs only to the current session.
        """
        session = session_for(session_id)
        if offset < 0 or not 1 <= limit <= 1000:
            raise ValueError("offset must be non-negative; limit must be between 1 and 1000")
        if section not in ("events", "sources", "lineage", "assignments", "collection"):
            raise ValueError("section must be events, sources, lineage, assignments or collection")
        with session.state.setdefault("_service_preparation_lock", RLock()):
            report = session.state.get("_service_preparation_reports", {}).get(result_key)
            if report is None:
                raise ValueError("report is unavailable in this session")
            entries = ([{"record_id": key, **value} for key, value in sorted(report[section].items())]
                       if section == "sources" else report.get("collection", {}).get("queries", [])
                       if section == "collection" else report.get(section, []))
            return {"status": "ok", "session_id": session_id, "result_key": result_key,
                    "summary": summary(report), "section": section, "items": entries[offset:offset + limit],
                    "total": len(entries), "offset": offset,
                    "next_offset": offset + limit if offset + limit < len(entries) else None}

    for fn in (get_service_registry, import_service_layer, inspect_service_layer,
               prepare_service_layer, get_service_preparation_report):
        mcp.add_tool(fn)
