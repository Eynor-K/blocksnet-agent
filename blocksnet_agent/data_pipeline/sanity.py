"""Physical plausibility and cross-source Sanity-Check (SAMIS Step 3 adaptation).

Uses intersecting building effective floor area (or polygon area for outdoor
services) as an immutable physical anchor to detect unit confusions (e.g.,
annual visits vs visits-per-shift), multi-campus totals pasted into one small
branch, or order-of-magnitude extraction errors.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

# Hard absolute bounds per category (in canonical registry units).
ABSOLUTE_BOUNDS: dict[str, tuple[int, int]] = {
    "kindergarten": (15, 900),
    "school": (50, 3500),
    "polyclinic": (20, 3500),
    "hospital": (20, 4000),
    "college": (50, 10000),
    "university": (100, 60000),
    "stadium": (500, 90000),
    "parking": (5, 5000),
}

# Physical area per capacity unit [min_m2, max_m2] by (service_type, placement_type).
AREA_PER_UNIT_CORRIDORS: dict[tuple[str, str], tuple[float, float]] = {
    ("school", "standalone"): (5.0, 40.0),
    ("school", "campus_building"): (5.0, 45.0),
    ("school", "embedded_in_living"): (4.0, 40.0),
    ("kindergarten", "standalone"): (4.5, 35.0),
    ("kindergarten", "campus_building"): (4.5, 40.0),
    ("kindergarten", "embedded_in_living"): (4.0, 35.0),
    ("polyclinic", "standalone"): (3.5, 45.0),
    ("polyclinic", "embedded_in_living"): (3.0, 45.0),
    ("hospital", "standalone"): (15.0, 200.0),
    ("hospital", "campus_building"): (15.0, 220.0),
    ("college", "standalone"): (3.0, 60.0),
    ("university", "standalone"): (2.5, 65.0),
    ("parking", "outdoor_polygon"): (15.0, 65.0),
}

DEFAULT_CORRIDOR_BY_TYPE: dict[str, tuple[float, float]] = {
    "school": (5.0, 45.0),
    "kindergarten": (4.0, 40.0),
    "polyclinic": (3.0, 50.0),
    "hospital": (15.0, 220.0),
    "college": (3.0, 65.0),
    "university": (2.5, 70.0),
    "parking": (15.0, 65.0),
}


@dataclass(frozen=True)
class SanityResult:
    ok: bool
    reason: str
    ratio_m2_per_unit: float | None = None
    expected_range: tuple[float, float] | None = None
    suggested_action: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def check_capacity_sanity(
    service_type: str,
    capacity: int,
    effective_area_m2: float | None = None,
    placement_type: str = "standalone",
    storeys_known: bool = True,
    organization_level: bool = False,
) -> SanityResult:
    """Validate a candidate capacity against hard bounds and building geometry."""
    if capacity <= 0:
        return SanityResult(False, "non_positive_capacity", suggested_action="reject")

    bounds = ABSOLUTE_BOUNDS.get(service_type)
    if bounds is not None:
        lo, hi = bounds
        if capacity > hi:
            reason = (
                "likely_annual_or_attached_population"
                if service_type == "polyclinic"
                else f"exceeds_absolute_max_{hi}"
            )
            return SanityResult(False, reason, suggested_action="check_unit_or_multi_campus")
        if capacity < lo:
            return SanityResult(False, f"below_absolute_min_{lo}", suggested_action="check_partial_count")

    if effective_area_m2 is not None and effective_area_m2 > 0:
        corridor = AREA_PER_UNIT_CORRIDORS.get((service_type, placement_type)) or DEFAULT_CORRIDOR_BY_TYPE.get(
            service_type
        )
        if corridor is not None:
            r_min, r_max = corridor
            if not storeys_known:
                # Unknown OSM storeys make effective area unreliable: widen the corridor.
                r_min, r_max = r_min * 0.45, r_max * 2.5
                corridor = (round(r_min, 2), round(r_max, 2))
            ratio = round(effective_area_m2 / float(capacity), 2)
            if ratio < r_min and organization_level:
                # Organization-wide total (multi-building university/college) vs a single footprint:
                # a small m2/unit ratio is expected, so only absolute bounds apply.
                return SanityResult(True, "ok_organization_level", ratio_m2_per_unit=ratio, expected_range=corridor)
            if ratio < r_min:
                return SanityResult(
                    False,
                    "area_per_unit_too_small",
                    ratio_m2_per_unit=ratio,
                    expected_range=corridor,
                    suggested_action="check_multi_campus_or_unit_error",
                )
            if ratio > r_max:
                return SanityResult(
                    False,
                    "area_per_unit_too_large",
                    ratio_m2_per_unit=ratio,
                    expected_range=corridor,
                    suggested_action="check_partial_count_or_underestimate",
                )
            return SanityResult(True, "ok", ratio_m2_per_unit=ratio, expected_range=corridor)

    return SanityResult(True, "ok_without_building_area")
