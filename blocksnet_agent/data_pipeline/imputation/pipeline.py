"""Track B orchestrator: end-to-end ML imputation + optional bounded macro-calibration."""
from __future__ import annotations

from typing import Any

import geopandas as gpd
import pandas as pd

from ..registry import service_registry
from ..schemas import missing
from .building_matcher import match_services_to_buildings
from .calibration import calibrate_district_capacities
from .features import build_feature_matrix
from .models import CategoryCapacityModel


def impute_missing_capacities(
    services: gpd.GeoDataFrame,
    buildings: gpd.GeoDataFrame,
    reference_verified: gpd.GeoDataFrame | None = None,
    reference_buildings: gpd.GeoDataFrame | None = None,
    profile: str = "extended",
    policy: str = "hybrid_calibrated",
    district_col: str = "district",
    district_aggregates: dict[tuple[str, str], int] | None = None,
    snap_radius_m: float = 25.0,
) -> tuple[gpd.GeoDataFrame, dict[str, Any]]:
    """Impute missing capacities for required services using Track B models + optional calibration.

    Policies
    --------
    - ``strict``: compute predictions/calibration in audit only; do NOT modify ``services["capacity"]``.
    - ``hybrid_median``: fill missing capacities with ``q50`` median predictions.
    - ``hybrid_calibrated``: fill missing capacities with bounded macro-calibrated values where
      ``district_aggregates[(district, service_type)]`` is supplied, else ``q50``.
    """
    if policy not in ("strict", "hybrid_median", "hybrid_calibrated"):
        raise ValueError("policy must be strict, hybrid_median, or hybrid_calibrated")

    registry = service_registry(profile)
    out = services.copy()
    if "capacity" not in out.columns:
        out["capacity"] = pd.Series([pd.NA] * len(out), dtype="Int64")
    if "capacity_unit" not in out.columns:
        out["capacity_unit"] = pd.Series([pd.NA] * len(out), dtype="string")

    matched = match_services_to_buildings(out, buildings, snap_radius_m=snap_radius_m)

    # Build reference pool from already-verified rows in `out` + optional external verified pool.
    own_verified = out[out["capacity"].notna() & (out["capacity"].astype(float) > 0)].copy()
    if reference_verified is not None and not reference_verified.empty:
        ref_pool = pd.concat([own_verified, reference_verified], ignore_index=True)
        ref_pool = gpd.GeoDataFrame(ref_pool, geometry="geometry", crs=out.crs).drop_duplicates(subset=["service_id"])
        ref_b = reference_buildings if reference_buildings is not None else buildings
        ref_matched = match_services_to_buildings(ref_pool, ref_b, snap_radius_m=snap_radius_m)
    else:
        ref_pool = own_verified
        ref_matched = matched[matched["service_id"].isin(set(own_verified["service_id"]))].copy()

    imputation_records: list[dict[str, Any]] = []
    calibration_reports: list[dict[str, Any]] = []
    pred_lookup: dict[str, dict[str, Any]] = {}

    for stype, spec in registry.items():
        if spec.capacity_requirement == "none":
            continue
        type_rows = out[out["service_type"] == stype]
        missing_rows = type_rows[type_rows["capacity"].isna()].reset_index(drop=True)
        if missing_rows.empty:
            continue

        ref_type = ref_pool[ref_pool["service_type"] == stype].reset_index(drop=True)
        ref_type_m = ref_matched[ref_matched["service_id"].isin(set(ref_type["service_id"]))]
        miss_m = matched[matched["service_id"].isin(set(missing_rows["service_id"]))]

        X_tr = build_feature_matrix(ref_type, ref_type_m, ref_type, ref_type_m, leave_one_out=True) if not ref_type.empty else pd.DataFrame()
        X_va = build_feature_matrix(missing_rows, miss_m, ref_type, ref_type_m, leave_one_out=False)

        model = CategoryCapacityModel(stype)
        if not ref_type.empty:
            model.fit(X_tr, ref_type["capacity"].astype(float).to_numpy())
        preds = model.predict_frame(X_va)

        for p in preds:
            rec = p.to_dict()
            rec["model_kind"] = model.model_kind
            rec["train_size"] = model.train_size
            rec["method"] = "ml_imputed"
            rec["final_value"] = p.q50
            pred_lookup[p.service_id] = rec

        # Optional SAMIS Step 5 bounded macro-calibration per district.
        if district_aggregates and district_col in out.columns:
            for dist, grp in type_rows.groupby(district_col):
                key = (str(dist), stype)
                if key not in district_aggregates:
                    continue
                fixed_d = {
                    str(r["service_id"]): int(r["capacity"])
                    for _, r in grp.iterrows()
                    if not missing(r.get("capacity"))
                }
                imp_d = {
                    str(r["service_id"]): (
                        pred_lookup[str(r["service_id"])]["q10"],
                        pred_lookup[str(r["service_id"])]["q50"],
                        pred_lookup[str(r["service_id"])]["q90"],
                    )
                    for _, r in grp.iterrows()
                    if missing(r.get("capacity")) and str(r["service_id"]) in pred_lookup
                }
                rep = calibrate_district_capacities(district_aggregates[key], fixed_d, imp_d)
                rep_dict = {"district": str(dist), "service_type": stype, **rep.to_dict()}
                calibration_reports.append(rep_dict)
                if policy == "hybrid_calibrated" and rep.applied:
                    for sid, cal_val in rep.calibrated_values.items():
                        pred_lookup[sid]["method"] = "calibrated_imputed"
                        pred_lookup[sid]["final_value"] = int(cal_val)

    # Apply to subject layer only if policy allows imputation.
    if policy in ("hybrid_median", "hybrid_calibrated"):
        for idx, row in out.iterrows():
            sid = str(row["service_id"])
            if sid in pred_lookup and missing(row.get("capacity")):
                rec = pred_lookup[sid]
                out.loc[idx, "capacity"] = int(rec["final_value"])
                out.loc[idx, "capacity_unit"] = registry[str(row["service_type"])].capacity_unit

    imputation_records = list(pred_lookup.values())

    # Compute transparent coverage breakdown per required category.
    breakdown: dict[str, dict[str, Any]] = {}
    for stype, spec in registry.items():
        if spec.capacity_requirement == "none":
            continue
        sub = out[out["service_type"] == stype]
        if sub.empty:
            continue
        total = len(sub)
        n_ml = sum(1 for sid in sub["service_id"] if str(sid) in pred_lookup and pred_lookup[str(sid)]["method"] == "ml_imputed")
        n_cal = sum(1 for sid in sub["service_id"] if str(sid) in pred_lookup and pred_lookup[str(sid)]["method"] == "calibrated_imputed")
        n_missing = int(sub["capacity"].isna().sum())
        n_verified = total - n_ml - n_cal - n_missing if policy != "strict" else total - n_missing
        breakdown[stype] = {
            "total": total,
            "verified_count": max(0, n_verified),
            "ml_imputed_count": n_ml if policy != "strict" else 0,
            "calibrated_imputed_count": n_cal if policy != "strict" else 0,
            "missing_count": n_missing,
            "verified_share": round(max(0, n_verified) / total, 4),
            "provision_ready_strict": n_missing == 0 and (n_ml + n_cal == 0 or policy == "strict"),
            "provision_ready_hybrid": n_missing == 0 and (max(0, n_verified) / total >= 0.50),
        }

    report = {
        "policy": policy,
        "imputed_count": len(imputation_records),
        "imputations": imputation_records,
        "calibrations": calibration_reports,
        "capacity_breakdown": breakdown,
    }
    return out, report
