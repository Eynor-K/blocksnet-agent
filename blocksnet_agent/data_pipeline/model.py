"""Assemble immutable subject layers; keep decisions and assignments in audit."""
from __future__ import annotations

from datetime import date, timedelta
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import uuid

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

from . import SCHEMA_VERSION
from .enrichment import apply_evidence
from .registry import REGISTRY_VERSION, service_registry
from .schemas import SERVICE_FIELDS, integer_value, missing, text_value

BLOCK_FIELDS = ("block_id", "geometry", "site_area", "land_use", "population")


def validate_blocks(blocks):
    if blocks.empty or blocks.crs is None or not blocks.crs.is_projected:
        raise ValueError("non-empty blocks with a projected CRS are required")
    if any(abs(axis.unit_conversion_factor - 1) > 1e-9 for axis in blocks.crs.axis_info[:2]):
        raise ValueError("blocks CRS must use metres")
    if "block_id" not in blocks or blocks.block_id.isna().any() or not blocks.block_id.is_unique:
        raise ValueError("block_id must be unique and non-null")
    if not all(integer_value(v) == v for v in blocks.block_id):
        raise ValueError("block_id must be non-negative integer")
    geom = blocks.geometry
    if (geom.isna().any() or geom.is_empty.any() or not geom.is_valid.all()
            or not geom.geom_type.isin(["Polygon", "MultiPolygon"]).all()
            or not np.isfinite(shapely.get_coordinates(geom.array)).all()):
        raise ValueError("blocks must have valid finite non-empty polygon geometries")
    left, right = blocks.sindex.query(geom, predicate="intersects")
    for i, j in zip(left, right):
        if i < j and geom.iloc[i].intersection(geom.iloc[j]).area > 1e-6:
            raise ValueError("block interiors overlap")


def validate_matrix(matrix, block_ids):
    if matrix is None:
        return False
    if (not isinstance(matrix, pd.DataFrame) or not matrix.index.is_unique or not matrix.columns.is_unique
            or set(matrix.index) != set(block_ids) or set(matrix.columns) != set(block_ids)):
        raise ValueError("accessibility matrix IDs must match all block IDs exactly")
    values = matrix.to_numpy(dtype=float)
    if np.isnan(values).any() or (values < 0).any() or not np.isfinite(np.diag(matrix.loc[list(block_ids), list(block_ids)])).all():
        raise ValueError("matrix needs non-negative times, finite diagonal and no NaN")
    # +inf explicitly represents unreachable pairs.
    return True


def assemble_model(blocks, services, enrichment, matrix=None, coverage_confirmed=False, as_of=None):
    """Recheck evidence freshness, include eligible objects, aggregate once per block.

    coverage_confirmed is a research-client assertion about source coverage, not
    a conclusion derived from the mere presence of a count/capacity column.
    """
    if not isinstance(coverage_confirmed, bool):
        raise ValueError("coverage_confirmed must be a boolean")
    validate_blocks(blocks)
    matrix_ready = validate_matrix(matrix, blocks.block_id)
    services, checked = apply_evidence(
        services, [], enrichment.get("documents", {}), enrichment["city"], enrichment["district"],
        profile=enrichment["profile"], policy=enrichment["policy"], ruleset=enrichment["ruleset"],
        previous=enrichment, as_of=as_of, max_age_days=enrichment["max_age_days"])
    if (services.geometry.isna().any() or services.geometry.is_empty.any()
            or not services.geometry.is_valid.all()
            or not np.isfinite(shapely.get_coordinates(services.geometry.array)).all()):
        raise ValueError("services contain invalid, empty or non-finite geometry")
    registry = service_registry(checked["profile"])
    for row in services.to_dict("records"):
        expected = registry[row["service_type"]]
        allowed = ["Point"] if expected.geometry == "Point" else ["Polygon", "MultiPolygon"]
        if row["geometry"].geom_type not in allowed:
            raise ValueError("service geometry does not match registry")
        for key in ("capacity", "design_capacity", "actual_headcount"):
            integer_value(row[key])
        if not missing(row["capacity"]) and (missing(row["capacity_unit"]) or row["capacity_unit"] != expected.capacity_unit):
            raise ValueError("capacity unit differs from registry")
    decisions = {d["service_id"]: d["decision"] for d in checked["decisions"]}
    included = services[services.service_id.map(decisions) == "include"].copy().to_crs(blocks.crs)
    for idx, row in included.iterrows():
        sid = row.service_id
        for field in ("capacity", "design_capacity", "actual_headcount"):
            verified = checked["verified_attributes"].get(sid, {}).get(field)
            origin = checked["field_provenance"].get(sid, {}).get(field, {})
            if (missing(row[field]) or missing(verified) or row[field] != verified
                    or not origin.get("observed_on")):
                included.loc[idx, field] = pd.NA
    result = blocks[["block_id", "geometry"]].copy().reset_index(drop=True)
    result["block_id"] = result.block_id.astype("int64")
    result["site_area"] = result.geometry.area
    result["land_use"] = pd.array([text_value(getattr(v, "value", v)) for v in blocks.get("land_use", [None] * len(blocks))], dtype="string")
    result["population"] = pd.array([integer_value(v) for v in blocks.get("population", [None] * len(blocks))], dtype="Int64")
    assignments, unassigned = [], []
    for row in included.to_dict("records"):
        point = row["geometry"].representative_point()
        candidates = sorted(int(result.iloc[i].block_id) for i in result.sindex.query(point, predicate="intersects"))
        if candidates:
            assignments.append({"service_id": row["service_id"], "block_id": candidates[0],
                                "boundary_candidates": candidates if len(candidates) > 1 else []})
        else:
            unassigned.append(row["service_id"])
    assigned = {a["service_id"]: a["block_id"] for a in assignments}
    prep = checked.get("preparation") or {}
    benign = {"point_absorbed", "duplicate_removed", "geometry_repaired", "block_boundary_assignment"}
    unresolved = [e for e in prep.get("events", []) if e["code"] not in benign]
    # Rejected/unclassified geometry may have no service ID: it can hide a whole category.
    source_complete = (coverage_confirmed and bool(prep) and not unresolved
                       and prep.get("collection", {}).get("status", "complete") == "complete")
    population_ready = result.population.notna().all()
    readiness = {}
    for kind, spec in registry.items():
        rows = included[included.service_type == kind]
        review = services[(services.service_type == kind) & (services.service_id.map(decisions) == "review")]
        complete = bool(source_complete and review.empty and not any(sid in unassigned for sid in rows.service_id))
        counts = {bid: 0 for bid in result.block_id}
        capacities = {bid: 0 for bid in result.block_id}
        unknown = []
        estimated = []
        breakdown = {
            "source": 0,
            "allocation": 0,
            "estimate": 0,
            "ml_imputed": 0,
            "calibrated_imputed": 0,
            "missing": 0,
        }
        for row in rows.to_dict("records"):
            sid = row["service_id"]
            if sid not in assigned:
                continue
            bid = assigned[sid]
            counts[bid] += 1
            origin = checked["field_provenance"].get(sid, {}).get("capacity", {})
            verified = checked["verified_attributes"].get(sid, {})
            if missing(row["capacity"]) or "capacity" not in verified or not origin:
                capacities[bid] = None
                unknown.append(sid)
                breakdown["missing"] += 1
            else:
                if capacities[bid] is not None:
                    capacities[bid] += int(row["capacity"])
                method = origin.get("method", "source")
                if method in breakdown:
                    breakdown[method] += 1
                else:
                    breakdown["estimate"] += 1
            if origin.get("method") != "source" and origin:
                estimated.append(sid)
        total_assigned = sum(breakdown.values())
        breakdown["verified_share"] = round(breakdown["source"] / total_assigned, 4) if total_assigned else 0.0
        result[f"count_{kind}"] = pd.array([counts[bid] if complete else None for bid in result.block_id], dtype="Int64")
        if spec.capacity_unit:
            result[f"capacity_{kind}"] = pd.array([capacities[bid] if complete else None for bid in result.block_id], dtype="Int64")
        reasons = []
        if not complete:
            reasons.append("source_coverage_or_classification_incomplete")
        if unknown:
            reasons.append("capacity_unknown_or_unverified")
        if estimated:
            reasons.append("capacity_estimated")
        if not spec.capacity_unit:
            reasons.append("capacity_metric_not_defined")
        if not population_ready:
            reasons.append("population_incomplete")
        if not matrix_ready:
            reasons.append("accessibility_unavailable")
        strict_ready = not reasons
        hybrid_ready = bool(complete and not unknown and spec.capacity_unit and population_ready and matrix_ready)
        readiness[kind] = {
            "provision_ready": strict_ready,
            "provision_ready_strict": strict_ready,
            "provision_ready_hybrid": hybrid_ready,
            "reasons": reasons,
            "unknown_capacity": unknown,
            "estimated_capacity": estimated,
            "capacity_breakdown": breakdown,
            "unit": spec.capacity_unit,
            "counts_complete": complete,
        }
    deadlines = [date.fromisoformat(origin["observed_on"]) + timedelta(days=checked["max_age_days"])
                 for sid in included.service_id for field, origin in checked["field_provenance"].get(sid, {}).items()
                 if origin.get("observed_on") and field in checked["verified_attributes"].get(sid, {})]
    report = {"schema_version": SCHEMA_VERSION, "registry_version": REGISTRY_VERSION,
              "model_version": uuid.uuid4().hex, "as_of": as_of or date.today().isoformat(),
              "valid_until": min(deadlines, default=date.today()).isoformat(),
              "profile": checked["profile"], "source": "service_pipeline", "coverage_confirmed": coverage_confirmed,
              "population_ready": bool(population_ready), "accessibility_ready": matrix_ready,
              "services": readiness, "assignments": assignments, "unassigned_service_ids": unassigned,
              "enrichment": checked, "input_services": json.loads(services.to_json()),
              "input_services_crs": services.crs.to_string(),
              "limitations": checked["limitations"],
              "status": "ok" if all(r["counts_complete"] for r in readiness.values()) and not unassigned else "partial"}
    return result, included, report


def publish_model(root, blocks, services, report, matrix=None):
    """Write and verify a new immutable bundle, then atomically rename it."""
    allowed = set(BLOCK_FIELDS) | {f"count_{k}" for k in service_registry(report["profile"])} | {
        f"capacity_{k}" for k, spec in service_registry(report["profile"]).items() if spec.capacity_unit}
    if set(blocks.columns) != allowed or set(services.columns) != set(SERVICE_FIELDS):
        raise ValueError("publication requires exact clean subject schemas")
    validate_blocks(blocks)
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    target = root / report["model_version"]
    if target.exists():
        raise ValueError("model version already published")
    with tempfile.TemporaryDirectory(prefix=".model-", dir=root) as temp:
        staging = Path(temp)
        data = staging / "data"
        data.mkdir()
        blocks.to_file(data / "blocks_with_services.gpkg", index=False, driver="GPKG")
        services.to_file(data / "services.gpkg", index=False, driver="GPKG")
        persisted = gpd.read_file(data / "blocks_with_services.gpkg")
        validate_blocks(persisted)
        for col in blocks.columns.difference(["geometry"]):
            if list(blocks[col].isna()) != list(persisted[col].isna()) or not blocks[col].dropna().reset_index(drop=True).eq(persisted[col].dropna().reset_index(drop=True)).all():
                raise ValueError(f"GeoPackage roundtrip changed {col}")
        restored = gpd.read_file(data / "services.gpkg")
        if set(restored.columns) != set(SERVICE_FIELDS) or set(restored.service_id) != set(services.service_id):
            raise ValueError("service schema changed during publication")
        for col in services.columns.difference(["geometry"]):
            if list(services[col].isna()) != list(restored[col].isna()) or not services[col].dropna().reset_index(drop=True).eq(restored[col].dropna().reset_index(drop=True)).all():
                raise ValueError(f"GeoPackage roundtrip changed service {col}")
        if matrix is not None:
            validate_matrix(matrix, blocks.block_id)
            matrix.to_pickle(data / "acc_mx.pickle")
        (staging / "audit.json").write_text(json.dumps(report, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        metadata = {k: v for k, v in report.items() if k not in ("enrichment", "input_services", "input_services_crs", "assignments")}
        metadata["files"] = {path.relative_to(staging).as_posix(): sha256(path.read_bytes()).hexdigest()
                             for path in staging.rglob("*") if path.is_file()}
        (staging / "metadata.json").write_text(json.dumps(metadata, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        staging.rename(target)
    return target


def calculation_frame(blocks, service_type, population=True):
    """Guard both published model readiness and legacy missing/nonnumeric values."""
    readiness = blocks.attrs.get("service_model_readiness")
    if readiness is not None:
        valid_until = blocks.attrs.get("service_model_valid_until")
        if not valid_until or date.today() > date.fromisoformat(valid_until):
            raise ValueError("evidence expired; rebuild the model")
        item = readiness.get(service_type, {})
        if not item.get("provision_ready"):
            raise ValueError(", ".join(item.get("reasons", ["service_not_validated"])))
    cap = f"capacity_{service_type}"
    columns = (["population"] if population else []) + [cap]
    if any(col not in blocks for col in columns):
        raise ValueError("required population/capacity column is missing")
    result = blocks[columns].copy().rename(columns={cap: "capacity"})
    for col in result:
        if result[col].isna().any():
            raise ValueError(f"{col} contains unknown values")
        result[col] = pd.array([integer_value(v) for v in result[col]], dtype="Int64")
        if result[col].isna().any():
            raise ValueError(f"{col} contains placeholders")
        result[col] = result[col].astype("int64")
    return result
