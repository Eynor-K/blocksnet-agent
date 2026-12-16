"""Track B1: Spatial matching of services to buildings and placement classification."""
from __future__ import annotations

import math
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd


def _is_living_flag(val: Any) -> bool | None:
    if val is None or (isinstance(val, float) and np.isnan(val)) or pd.isna(val):
        return None
    if isinstance(val, (bool, np.bool_)):
        return bool(val)
    s = str(val).strip().casefold()
    if s in ("true", "1", "yes"):
        return True
    if s in ("false", "0", "no"):
        return False
    return None


def _float_or_none(val: Any) -> float | None:
    if val is None or pd.isna(val):
        return None
    try:
        f = float(val)
        return f if math.isfinite(f) and f > 0 else None
    except (TypeError, ValueError):
        return None


def match_services_to_buildings(
    services: gpd.GeoDataFrame,
    buildings: gpd.GeoDataFrame,
    snap_radius_m: float = 25.0,
) -> pd.DataFrame:
    """Match each service to its intersecting (or nearest within buffer) building.

    Computes SAMIS-style geometry descriptors (area, perimeter, compactness
    ``geom_coef``), classifies ``placement_type``, and calculates
    ``effective_service_area`` with explicit protection against multi-storey
    residential buildings (``embedded_in_living``).
    """
    if services.empty:
        return pd.DataFrame(
            columns=[
                "service_id",
                "building_idx",
                "match_distance_m",
                "building_match_ambiguous",
                "placement_type",
                "geom_area",
                "geom_perimeter",
                "geom_coef",
                "storeys_count",
                "is_living",
                "co_located_services_count",
                "effective_service_area",
            ]
        )

    svc = services.copy()
    if svc.crs is None or not svc.crs.is_projected:
        target_crs = svc.estimate_utm_crs()
        svc = svc.to_crs(target_crs)
    else:
        target_crs = svc.crs

    bld = buildings.to_crs(target_crs).reset_index(drop=True) if not buildings.empty else gpd.GeoDataFrame(geometry=[], crs=target_crs)
    sindex = bld.sindex if not bld.empty else None

    raw_matches: list[dict[str, Any]] = []
    building_hit_counts: dict[int, int] = {}

    for _, row in svc.iterrows():
        sid = str(row["service_id"])
        stype = str(row["service_type"])
        geom = row.geometry

        # Outdoor polygon services (parking, open stadium) use their own polygon geometry.
        if stype in ("parking", "stadium") and geom.geom_type in ("Polygon", "MultiPolygon"):
            area = float(geom.area)
            perim = float(geom.length)
            coef = float(4.0 * math.pi * area / (perim * perim)) if perim > 0 else 0.0
            raw_matches.append({
                "service_id": sid,
                "service_type": stype,
                "building_idx": None,
                "match_distance_m": 0.0,
                "building_match_ambiguous": False,
                "placement_type": "outdoor_polygon",
                "geom_area": area,
                "geom_perimeter": perim,
                "geom_coef": coef,
                "storeys_count": None,
                "is_living": False,
                "building_area_attr": None,
                "living_area_attr": None,
            })
            continue

        b_idx: int | None = None
        dist_m: float | None = None
        ambiguous = False

        if sindex is not None and geom is not None and not geom.is_empty:
            pt = geom if geom.geom_type == "Point" else geom.representative_point()
            exact = list(sindex.query(pt, predicate="intersects"))
            if exact:
                # Prefer non-living building if point intersects overlapping footprints, else largest area.
                exact_sorted = sorted(
                    exact,
                    key=lambda i: (
                        1 if _is_living_flag(bld.iloc[i].get("is_living")) is True else 0,
                        -float(bld.geometry.iloc[i].area),
                    ),
                )
                b_idx = int(exact_sorted[0])
                dist_m = 0.0
                ambiguous = len(exact) > 1
            else:
                buf = pt.buffer(snap_radius_m)
                nearby = list(sindex.query(buf, predicate="intersects"))
                if nearby:
                    scored = sorted(
                        ((float(bld.geometry.iloc[int(i)].distance(pt)), int(i)) for i in nearby),
                        key=lambda t: t[0],
                    )
                    if scored[0][0] <= snap_radius_m:
                        dist_m, b_idx = scored[0]
                        if len(scored) > 1 and (scored[1][0] - scored[0][0]) < 3.0:
                            ambiguous = True

        if b_idx is not None:
            building_hit_counts[b_idx] = building_hit_counts.get(b_idx, 0) + 1
            brow = bld.iloc[b_idx]
            bgeom = brow.geometry
            area = float(bgeom.area)
            perim = float(bgeom.length)
            coef = float(4.0 * math.pi * area / (perim * perim)) if perim > 0 else 0.0
            storeys = _float_or_none(brow.get("storeys_count")) or _float_or_none(brow.get("building:levels"))
            is_liv = _is_living_flag(brow.get("is_living"))
            b_area_attr = _float_or_none(brow.get("building_area"))
            l_area_attr = _float_or_none(brow.get("living_area"))
        else:
            area = perim = coef = storeys = b_area_attr = l_area_attr = None
            is_liv = None

        raw_matches.append({
            "service_id": sid,
            "service_type": stype,
            "building_idx": b_idx,
            "match_distance_m": dist_m,
            "building_match_ambiguous": ambiguous,
            "placement_type": "unmatched" if b_idx is None else "pending",
            "geom_area": area,
            "geom_perimeter": perim,
            "geom_coef": coef,
            "storeys_count": storeys,
            "is_living": is_liv,
            "building_area_attr": b_area_attr,
            "living_area_attr": l_area_attr,
        })

    # Second pass: finalize placement_type and effective_service_area using co-location count.
    records: list[dict[str, Any]] = []
    for item in raw_matches:
        b_idx = item["building_idx"]
        co_loc = building_hit_counts.get(b_idx, 1) if b_idx is not None else 0
        placement = item["placement_type"]
        area = item["geom_area"]
        storeys = item["storeys_count"]
        is_liv = item["is_living"]

        if placement == "outdoor_polygon":
            eff_area = area
        elif b_idx is None or area is None:
            placement = "unmatched"
            eff_area = None
        elif is_liv is True:
            placement = "embedded_in_living"
            # CRITICAL: Never multiply full residential storeys by footprint for an embedded facility!
            b_attr = item["building_area_attr"]
            l_attr = item["living_area_attr"]
            if b_attr is not None and l_attr is not None and b_attr > l_attr:
                eff_area = min(b_attr - l_attr, 2.0 * area)
            else:
                eff_area = 0.75 * area
            if co_loc > 1:
                eff_area = eff_area / float(co_loc)
        else:
            placement = "shared_nonliving" if co_loc > 1 else "standalone"
            eff_storeys = storeys if storeys is not None else 2.0
            eff_area = (area * eff_storeys) / float(max(1, co_loc))

        records.append({
            "service_id": item["service_id"],
            "building_idx": b_idx,
            "match_distance_m": item["match_distance_m"],
            "building_match_ambiguous": item["building_match_ambiguous"],
            "placement_type": placement,
            "geom_area": area,
            "geom_perimeter": item["geom_perimeter"],
            "geom_coef": item["geom_coef"],
            "storeys_count": storeys,
            "is_living": is_liv,
            "co_located_services_count": co_loc,
            "effective_service_area": eff_area,
        })

    return pd.DataFrame(records)
