"""Track B1: Leakage-free feature engineering (building + LOO spatial peers + district EB)."""
from __future__ import annotations

import math
import re
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd

_LYCEUM_GYMN_RE = re.compile(r"\b(лицей|гимназ|lyceum|gymnasium|центр\s+образования)\b", re.I)
_BRANCH_RE = re.compile(r"\b(филиал|корпус|отделени|площадк)\b", re.I)

FEATURE_COLUMNS: tuple[str, ...] = (
    # Block 1: Building geometry
    "log_footprint_area",
    "log_effective_area",
    "storeys_count",
    "is_living_num",
    "is_embedded",
    "geom_coef",
    "co_located_services_count",
    "has_building",
    "has_storeys",
    # Block 2: Spatial peer neighborhood (strictly LOO)
    "idw_log_cap_k5",
    "idw_log_cap_k10",
    "nn_median_log_cap_2km",
    "local_cap_per_m2",
    "peer_density_2km",
    # Block 3: District / MO hierarchical Empirical Bayes
    "district_eb_log_cap",
    "mo_eb_log_cap",
    # Block 4: Metadata & name semantics
    "is_children_num",
    "name_is_lyceum_gymn",
    "name_is_branch",
)


def _coords_xy(gdf: gpd.GeoDataFrame) -> np.ndarray:
    pts = gdf.geometry.apply(lambda g: g if g.geom_type == "Point" else g.representative_point())
    return np.column_stack([pts.x.to_numpy(dtype=float), pts.y.to_numpy(dtype=float)])


def build_feature_matrix(
    target_services: gpd.GeoDataFrame,
    target_matched: pd.DataFrame,
    reference_services: gpd.GeoDataFrame,
    reference_matched: pd.DataFrame,
    leave_one_out: bool = False,
    m_district: float = 5.0,
    m_mo: float = 3.0,
) -> pd.DataFrame:
    """Build leakage-free ML feature matrix for ``target_services``.

    Parameters
    ----------
    target_services:
        Services to generate features for (in metric CRS).
    target_matched:
        Output of ``match_services_to_buildings`` aligned with ``target_services``.
    reference_services:
        Verified services with known positive ``capacity`` (must be training fold only!).
    reference_matched:
        Output of ``match_services_to_buildings`` aligned with ``reference_services``.
    leave_one_out:
        Must be ``True`` when ``target_services`` overlaps ``reference_services`` (training);
        excludes self (and same ``organization_id`` if present) from all spatial/district stats.
    """
    tgt = target_services.reset_index(drop=True)
    t_match = target_matched.set_index("service_id")

    ref = reference_services.reset_index(drop=True)
    ref = ref[ref["capacity"].notna() & (ref["capacity"].astype(float) > 0)].reset_index(drop=True)
    r_match = reference_matched.set_index("service_id") if not reference_matched.empty else pd.DataFrame()

    if tgt.crs is None or not tgt.crs.is_projected:
        crs = tgt.estimate_utm_crs()
        tgt = tgt.to_crs(crs)
        if not ref.empty:
            ref = ref.to_crs(crs)
    elif not ref.empty and ref.crs != tgt.crs:
        ref = ref.to_crs(tgt.crs)

    tgt_xy = _coords_xy(tgt) if not tgt.empty else np.zeros((0, 2))
    ref_xy = _coords_xy(ref) if not ref.empty else np.zeros((0, 2))
    ref_sids = ref["service_id"].astype(str).to_numpy() if not ref.empty else np.array([])
    ref_types = ref["service_type"].astype(str).to_numpy() if not ref.empty else np.array([])
    ref_orgs = (
        ref["organization_id"].fillna("").astype(str).to_numpy()
        if ("organization_id" in ref.columns and not ref.empty)
        else np.array([""] * len(ref))
    )
    ref_log_caps = np.log1p(ref["capacity"].astype(float).to_numpy()) if not ref.empty else np.array([])
    ref_districts = (
        ref["district"].fillna("").astype(str).to_numpy()
        if ("district" in ref.columns and not ref.empty)
        else np.array([""] * len(ref))
    )
    ref_mos = (
        ref["mo_name"].fillna("").astype(str).to_numpy()
        if ("mo_name" in ref.columns and not ref.empty)
        else np.array([""] * len(ref))
    )
    ref_eff_areas = np.array(
        [
            float(r_match.loc[sid, "effective_service_area"])
            if (sid in r_match.index and pd.notna(r_match.loc[sid, "effective_service_area"]))
            else np.nan
            for sid in ref_sids
        ],
        dtype=float,
    )

    rows: list[dict[str, Any]] = []
    for i, row in tgt.iterrows():
        sid = str(row["service_id"])
        stype = str(row["service_type"])
        org_id = str(row.get("organization_id") or "") if pd.notna(row.get("organization_id")) else ""
        district = str(row.get("district") or "") if pd.notna(row.get("district")) else ""
        mo_name = str(row.get("mo_name") or "") if pd.notna(row.get("mo_name")) else ""
        name = str(row.get("name") or "") if pd.notna(row.get("name")) else ""

        m = t_match.loc[sid] if sid in t_match.index else {}
        g_area = m.get("geom_area") if isinstance(m, pd.Series) else None
        eff_area = m.get("effective_service_area") if isinstance(m, pd.Series) else None
        storeys = m.get("storeys_count") if isinstance(m, pd.Series) else None
        is_liv = m.get("is_living") if isinstance(m, pd.Series) else None
        placement = m.get("placement_type") if isinstance(m, pd.Series) else "unmatched"
        g_coef = m.get("geom_coef") if isinstance(m, pd.Series) else None
        co_loc = m.get("co_located_services_count") if isinstance(m, pd.Series) else 0

        # Eligible reference mask (same service_type; strictly exclude self/same-org in LOO mode).
        mask = ref_types == stype
        if leave_one_out and len(ref_sids):
            mask = mask & (ref_sids != sid)
            if org_id:
                mask = mask & (ref_orgs != org_id)

        idw5 = idw10 = med_2km = local_cpm2 = np.nan
        peer_dens = 0.0
        dist_eb = mo_eb = np.nan

        if np.any(mask):
            idx_pool = np.where(mask)[0]
            pool_y = ref_log_caps[idx_pool]
            city_mean = float(np.mean(pool_y))

            # Hierarchical Empirical Bayes: MO -> District -> City.
            d_mask = ref_districts[idx_pool] == district if district else np.zeros(len(idx_pool), dtype=bool)
            n_d = int(np.sum(d_mask))
            dist_eb = (n_d * float(np.mean(pool_y[d_mask])) + m_district * city_mean) / (n_d + m_district) if n_d > 0 else city_mean

            mo_mask = ref_mos[idx_pool] == mo_name if mo_name else np.zeros(len(idx_pool), dtype=bool)
            n_mo = int(np.sum(mo_mask))
            mo_eb = (n_mo * float(np.mean(pool_y[mo_mask])) + m_mo * dist_eb) / (n_mo + m_mo) if n_mo > 0 else dist_eb

            # Spatial peer features (Euclidean distance in metric CRS).
            diffs = ref_xy[idx_pool] - tgt_xy[i]
            dists = np.hypot(diffs[:, 0], diffs[:, 1])
            order = np.argsort(dists)
            sorted_d = dists[order]
            sorted_y = pool_y[order]
            sorted_areas = ref_eff_areas[idx_pool][order]

            k5 = min(5, len(order))
            w5 = 1.0 / (sorted_d[:k5] + 300.0)
            idw5 = float(np.sum(w5 * sorted_y[:k5]) / np.sum(w5))

            k10 = min(10, len(order))
            w10 = 1.0 / (sorted_d[:k10] + 300.0)
            idw10 = float(np.sum(w10 * sorted_y[:k10]) / np.sum(w10))

            within_2km = sorted_d <= 2000.0
            peer_dens = float(np.sum(within_2km))
            if np.any(within_2km):
                med_2km = float(np.median(sorted_y[within_2km]))

            # Local capacity-per-m2 among nearest verified peers with valid effective area.
            valid_a = np.isfinite(sorted_areas) & (sorted_areas > 10.0)
            if np.any(valid_a):
                near_caps = np.expm1(sorted_y[valid_a][:5])
                near_areas = sorted_areas[valid_a][:5]
                local_cpm2 = float(np.median(near_caps / near_areas))

        is_ch = row.get("is_children")
        is_ch_num = 1.0 if is_ch is True else (0.0 if is_ch is False else np.nan)

        rows.append({
            "service_id": sid,
            "service_type": stype,
            "placement_type": placement,
            "log_footprint_area": math.log1p(g_area) if g_area is not None and pd.notna(g_area) and g_area > 0 else np.nan,
            "log_effective_area": math.log1p(eff_area) if eff_area is not None and pd.notna(eff_area) and eff_area > 0 else np.nan,
            "storeys_count": float(storeys) if storeys is not None and pd.notna(storeys) else np.nan,
            "is_living_num": 1.0 if is_liv is True else (0.0 if is_liv is False else np.nan),
            "is_embedded": 1.0 if placement == "embedded_in_living" else 0.0,
            "geom_coef": float(g_coef) if g_coef is not None and pd.notna(g_coef) else np.nan,
            "co_located_services_count": float(co_loc) if pd.notna(co_loc) else 0.0,
            "has_building": 1.0 if placement != "unmatched" else 0.0,
            "has_storeys": 1.0 if (storeys is not None and pd.notna(storeys)) else 0.0,
            "idw_log_cap_k5": idw5,
            "idw_log_cap_k10": idw10,
            "nn_median_log_cap_2km": med_2km,
            "local_cap_per_m2": local_cpm2,
            "peer_density_2km": peer_dens,
            "district_eb_log_cap": dist_eb,
            "mo_eb_log_cap": mo_eb,
            "is_children_num": is_ch_num,
            "name_is_lyceum_gymn": 1.0 if _LYCEUM_GYMN_RE.search(name) else 0.0,
            "name_is_branch": 1.0 if _BRANCH_RE.search(name) else 0.0,
        })

    return pd.DataFrame(rows)
