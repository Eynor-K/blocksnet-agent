"""Unit tests for Track B: building matcher, leakage-free LOO features, quantile models, and calibration."""
from __future__ import annotations

import geopandas as gpd
import numpy as np
from shapely.geometry import Point, Polygon

from blocksnet_agent.data_pipeline.imputation.building_matcher import match_services_to_buildings
from blocksnet_agent.data_pipeline.imputation.calibration import calibrate_district_capacities
from blocksnet_agent.data_pipeline.imputation.features import build_feature_matrix
from blocksnet_agent.data_pipeline.imputation.models import CategoryCapacityModel


def _square(cx: float, cy: float, half: float) -> Polygon:
    return Polygon([
        (cx - half, cy - half),
        (cx + half, cy - half),
        (cx + half, cy + half),
        (cx - half, cy + half),
    ])


def test_embedded_in_living_protection_and_standalone_matching():
    buildings = gpd.GeoDataFrame(
        [
            {"storeys_count": 3, "is_living": False, "building_area": None, "living_area": None},
            {"storeys_count": 25, "is_living": True, "building_area": 15000.0, "living_area": 14100.0},
        ],
        geometry=[_square(0, 0, 20), _square(100, 0, 20)],  # both 40x40 = 1600 m2 footprint
        crs="EPSG:32636",
    )
    services = gpd.GeoDataFrame(
        [
            {"service_id": "s_school", "service_type": "school"},
            {"service_id": "s_kg_embedded", "service_type": "kindergarten"},
            {"service_id": "s_unmatched", "service_type": "kindergarten"},
        ],
        geometry=[Point(0, 0), Point(100, 0), Point(500, 500)],
        crs="EPSG:32636",
    )
    matched = match_services_to_buildings(services, buildings, snap_radius_m=25.0).set_index("service_id")

    # Standalone 3-storey 1600 m2 -> 4800 m2 effective area
    assert matched.loc["s_school", "placement_type"] == "standalone"
    assert abs(matched.loc["s_school", "effective_service_area"] - 4800.0) < 1e-3

    # Embedded in 25-storey living MКД -> NEVER 25*1600=40000! Uses building_area - living_area = 900 m2!
    assert matched.loc["s_kg_embedded", "placement_type"] == "embedded_in_living"
    assert abs(matched.loc["s_kg_embedded", "effective_service_area"] - 900.0) < 1e-3

    assert matched.loc["s_unmatched", "placement_type"] == "unmatched"


def test_loo_features_have_zero_target_leakage():
    buildings = gpd.GeoDataFrame(
        [{"storeys_count": 2, "is_living": False} for _ in range(4)],
        geometry=[_square(i * 100, 0, 15) for i in range(4)],
        crs="EPSG:32636",
    )
    services = gpd.GeoDataFrame(
        [
            {"service_id": f"kg_{i}", "service_type": "kindergarten", "capacity": cap, "district": "D1", "mo_name": "MO1", "name": f"Д/с {i}"}
            for i, cap in enumerate([100, 150, 200, 250])
        ],
        geometry=[Point(i * 100, 0) for i in range(4)],
        crs="EPSG:32636",
    )
    matched = match_services_to_buildings(services, buildings)
    f1 = build_feature_matrix(services, matched, services, matched, leave_one_out=True).set_index("service_id")

    # Mutate kg_0's capacity drastically -> kg_0's OWN LOO features must remain 100% identical!
    services_mut = services.copy()
    services_mut.loc[services_mut["service_id"] == "kg_0", "capacity"] = 9999
    f2 = build_feature_matrix(services_mut, matched, services_mut, matched, leave_one_out=True).set_index("service_id")

    for col in ("idw_log_cap_k5", "district_eb_log_cap", "mo_eb_log_cap", "local_cap_per_m2"):
        assert np.isclose(f1.loc["kg_0", col], f2.loc["kg_0", col])


def test_quantile_model_monotonicity_and_cascade_levels():
    rng = np.random.default_rng(42)
    n = 40
    buildings = gpd.GeoDataFrame(
        [{"storeys_count": int(rng.integers(2, 5)), "is_living": False} for _ in range(n)],
        geometry=[_square(i * 50, 0, float(rng.uniform(12, 28))) for i in range(n)],
        crs="EPSG:32636",
    )
    areas = buildings.geometry.area.to_numpy() * buildings["storeys_count"].to_numpy()
    caps = np.maximum(50, np.round(areas / 12.0 + rng.normal(0, 20, size=n))).astype(int)
    services = gpd.GeoDataFrame(
        [
            {"service_id": f"sch_{i}", "service_type": "school", "capacity": int(caps[i]), "district": "D1", "mo_name": "MO1", "name": f"Школа {i}"}
            for i in range(n)
        ],
        geometry=[Point(i * 50, 0) for i in range(n)],
        crs="EPSG:32636",
    )
    matched = match_services_to_buildings(services, buildings)
    feats = build_feature_matrix(services, matched, services, matched, leave_one_out=True)

    model = CategoryCapacityModel("school").fit(feats, caps)
    assert model.model_kind in ("hgbr_quantile", "ridge_loglinear")

    # Modify 3 test rows to trigger L1, L3, and L4 cascade levels.
    test_f = feats.iloc[:3].copy().reset_index(drop=True)
    test_f.loc[1, ["has_building", "has_storeys", "log_footprint_area", "log_effective_area"]] = [0.0, 0.0, np.nan, np.nan]
    test_f.loc[2, ["has_building", "has_storeys", "idw_log_cap_k5", "district_eb_log_cap"]] = [0.0, 0.0, np.nan, np.nan]

    preds = model.predict_frame(test_f)
    assert [p.cascade_level for p in preds] == ["L1", "L3", "L4"]
    for p in preds:
        assert 1 <= p.q10 <= p.q50 <= p.q90


def test_bounded_macro_calibration_invariants_and_anomaly_detection():
    fixed = {"src_1": 800, "src_2": 700}  # fixed_sum = 1500
    imputed = {
        "imp_1": (400, 550, 750),
        "imp_2": (300, 450, 650),
        "imp_3": (200, 300, 450),
    }  # feasible imputed sum: [900, 1850], midpoint sum = 1300

    # Feasible official total = 1500 + 1425 = 2925
    rep = calibrate_district_capacities(2925, fixed, imputed)
    assert rep.status == "calibrated"
    assert rep.applied is True
    assert rep.fixed_total + rep.post_calibration_imputed_sum == 2925
    for sid, (lo, _, hi) in imputed.items():
        assert lo <= rep.calibrated_values[sid] <= hi

    # Official total too high -> missing_objects_anomaly (do NOT distort!)
    rep_miss = calibrate_district_capacities(5000, fixed, imputed)
    assert rep_miss.status == "missing_objects_anomaly"
    assert rep_miss.applied is False
    assert rep_miss.calibrated_values == {"imp_1": 550, "imp_2": 450, "imp_3": 300}

    # Official total too low -> surplus_anomaly
    rep_surp = calibrate_district_capacities(2000, fixed, imputed)
    assert rep_surp.status == "surplus_anomaly"
    assert rep_surp.applied is False
