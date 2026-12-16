"""Track B4: Train and validate SPb capacity imputation models (5-Fold CV + LODO + Ablation)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import geopandas as gpd
import numpy as np
import pandas as pd
from sklearn.model_selection import KFold

from blocksnet_agent.data_pipeline.imputation.building_matcher import match_services_to_buildings
from blocksnet_agent.data_pipeline.imputation.calibration import calibrate_district_capacities
from blocksnet_agent.data_pipeline.imputation.features import FEATURE_COLUMNS, build_feature_matrix
from blocksnet_agent.data_pipeline.imputation.models import CategoryCapacityModel


def _metrics(y_true: np.ndarray, q10: np.ndarray, q50: np.ndarray, q90: np.ndarray) -> dict[str, float]:
    ape = np.abs(y_true - q50) / np.maximum(1.0, y_true)
    wape = float(np.sum(np.abs(y_true - q50)) / np.maximum(1.0, np.sum(y_true)))
    cov80 = float(np.mean((y_true >= q10) & (y_true <= q90)))
    return {
        "n": int(len(y_true)),
        "mdape": round(float(np.median(ape)), 4),
        "mape": round(float(np.mean(ape)), 4),
        "wape": round(wape, 4),
        "coverage80": round(cov80, 4),
    }


def evaluate_category(
    services: gpd.GeoDataFrame,
    matched: pd.DataFrame,
    service_type: str,
    ablation_mode: str = "full",
    cv_mode: str = "kfold",
) -> dict[str, float] | None:
    sub = services[
        (services["service_type"] == service_type)
        & services["capacity"].notna()
        & services["anomaly_flag"].isna()
    ].reset_index(drop=True)
    if len(sub) < 8:
        return None

    m_sub = matched[matched["service_id"].isin(set(sub["service_id"]))].copy()

    if cv_mode == "lodo":
        groups = sub["district"].astype(str).to_numpy()
        unique_groups = sorted(set(groups))
        if len(unique_groups) < 2:
            return None
        splits = [(np.where(groups != g)[0], np.where(groups == g)[0]) for g in unique_groups]
    else:
        kf = KFold(n_splits=min(5, len(sub)), shuffle=True, random_state=42)
        splits = list(kf.split(sub))

    y_true_all, q10_all, q50_all, q90_all = [], [], [], []
    for tr_idx, va_idx in splits:
        tr_s = sub.iloc[tr_idx].reset_index(drop=True)
        va_s = sub.iloc[va_idx].reset_index(drop=True)
        tr_m = m_sub[m_sub["service_id"].isin(set(tr_s["service_id"]))]
        va_m = m_sub[m_sub["service_id"].isin(set(va_s["service_id"]))]

        # Strictly leakage-free: reference pool is ONLY tr_s!
        X_tr = build_feature_matrix(tr_s, tr_m, tr_s, tr_m, leave_one_out=True)
        X_va = build_feature_matrix(va_s, va_m, tr_s, tr_m, leave_one_out=False)

        if ablation_mode == "median_only":
            med = int(round(float(np.median(tr_s["capacity"].astype(float)))))
            lo = int(round(float(np.quantile(tr_s["capacity"].astype(float), 0.10))))
            hi = int(round(float(np.quantile(tr_s["capacity"].astype(float), 0.90))))
            y_true_all.extend(va_s["capacity"].astype(float).tolist())
            q10_all.extend([lo] * len(va_s))
            q50_all.extend([med] * len(va_s))
            q90_all.extend([hi] * len(va_s))
            continue

        if ablation_mode == "no_building":
            for col in ("log_footprint_area", "log_effective_area", "storeys_count", "is_living_num", "is_embedded", "geom_coef", "has_building", "has_storeys"):
                X_tr[col] = np.nan
                X_va[col] = np.nan
        elif ablation_mode == "building_only":
            for col in ("idw_log_cap_k5", "idw_log_cap_k10", "nn_median_log_cap_2km", "local_cap_per_m2", "peer_density_2km", "district_eb_log_cap", "mo_eb_log_cap"):
                X_tr[col] = np.nan
                X_va[col] = np.nan

        model = CategoryCapacityModel(service_type).fit(X_tr, tr_s["capacity"].astype(float).to_numpy())
        preds = model.predict_frame(X_va)

        y_true_all.extend(va_s["capacity"].astype(float).tolist())
        q10_all.extend([p.q10 for p in preds])
        q50_all.extend([p.q50 for p in preds])
        q90_all.extend([p.q90 for p in preds])

    return _metrics(
        np.array(y_true_all, dtype=float),
        np.array(q10_all, dtype=float),
        np.array(q50_all, dtype=float),
        np.array(q90_all, dtype=float),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Validate Track B imputation on SPb benchmark.")
    parser.add_argument("--benchmark-dir", type=Path, default=Path("outputs/benchmarks/spb_v1"))
    parser.add_argument("--output-dir", type=Path, default=Path("outputs/eval_track_b_spb"))
    args = parser.parse_args()

    gt = gpd.read_file(args.benchmark_dir / "ground_truth.gpkg")
    buildings = gpd.read_file(args.benchmark_dir / "buildings.gpkg")
    matched = match_services_to_buildings(gt, buildings, snap_radius_m=25.0)

    placement_stats = (
        gt[["service_id", "service_type"]]
        .merge(matched[["service_id", "placement_type"]], on="service_id", how="left")
        .groupby(["service_type", "placement_type"])
        .size()
        .unstack(fill_value=0)
        .to_dict(orient="index")
    )

    results: dict[str, dict] = {}
    for stype in ("kindergarten", "school", "polyclinic", "college", "parking"):
        res_type = {}
        for cv_mode in ("kfold", "lodo"):
            res_cv = {}
            for abl in ("median_only", "no_building", "building_only", "full"):
                m = evaluate_category(gt, matched, stype, ablation_mode=abl, cv_mode=cv_mode)
                if m is not None:
                    res_cv[abl] = m
            if res_cv:
                res_type[cv_mode] = res_cv
        if res_type:
            results[stype] = res_type

    # Simulate SAMIS Step 5 macro-calibration on kindergarten (70% verified, 30% imputed per district).
    cal_demo = {}
    kg = gt[(gt["service_type"] == "kindergarten") & gt["capacity"].notna() & gt["anomaly_flag"].isna()].reset_index(drop=True)
    kg_m = matched[matched["service_id"].isin(set(kg["service_id"]))]
    rng = np.random.default_rng(42)
    mask_imp = rng.random(len(kg)) < 0.30
    tr_s, va_s = kg[~mask_imp].reset_index(drop=True), kg[mask_imp].reset_index(drop=True)
    tr_m = kg_m[kg_m["service_id"].isin(set(tr_s["service_id"]))]
    va_m = kg_m[kg_m["service_id"].isin(set(va_s["service_id"]))]
    X_tr = build_feature_matrix(tr_s, tr_m, tr_s, tr_m, leave_one_out=True)
    X_va = build_feature_matrix(va_s, va_m, tr_s, tr_m, leave_one_out=False)
    preds = CategoryCapacityModel("kindergarten").fit(X_tr, tr_s["capacity"].astype(float).to_numpy()).predict_frame(X_va)
    pred_map = {p.service_id: (p.q10, p.q50, p.q90) for p in preds}

    for dist, grp in kg.groupby("district"):
        official_tot = int(grp["capacity"].sum())
        fixed_d = {r["service_id"]: int(r["capacity"]) for _, r in tr_s[tr_s["district"] == dist].iterrows()}
        imp_d = {r["service_id"]: pred_map[r["service_id"]] for _, r in va_s[va_s["district"] == dist].iterrows() if r["service_id"] in pred_map}
        if imp_d:
            rep = calibrate_district_capacities(official_tot, fixed_d, imp_d)
            cal_demo[str(dist)] = {
                "status": rep.status,
                "official_total": rep.official_total,
                "pre_total": rep.fixed_total + rep.pre_calibration_imputed_sum,
                "post_total": rep.fixed_total + rep.post_calibration_imputed_sum,
                "applied": rep.applied,
            }

    args.output_dir.mkdir(parents=True, exist_ok=True)
    report = {
        "placement_stats": placement_stats,
        "validation_metrics": results,
        "calibration_simulation_kindergarten": cal_demo,
    }
    (args.output_dir / "track_b_report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
