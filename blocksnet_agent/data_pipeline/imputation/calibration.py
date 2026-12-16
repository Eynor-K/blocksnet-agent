"""Track B3: Bounded quadratic macro-calibration (SAMIS Step 5 adaptation).

Reconciles imputed service capacities against an official district/municipal
aggregate total while:
  1. Freezing all verified ``source`` capacities untouched;
  2. Keeping every adjusted capacity strictly inside its predicted ``[q10, q90]``;
  3. Detecting coverage anomalies (missing services or duplicates) instead of
     blindly distorting objects when the residual falls outside feasible bounds;
  4. Preserving exact integer sum via bounded largest-remainder rounding.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass
from typing import Any

import numpy as np


@dataclass(frozen=True)
class CalibrationReport:
    status: str  # calibrated | surplus_anomaly | missing_objects_anomaly | nothing_to_calibrate
    official_total: int
    fixed_total: int
    residual_target: int
    feasible_min: int
    feasible_max: int
    pre_calibration_imputed_sum: int
    post_calibration_imputed_sum: int
    calibrated_values: dict[str, int]
    applied: bool

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def calibrate_district_capacities(
    official_total: int,
    fixed_capacities: dict[str, int],
    imputed_intervals: dict[str, tuple[int, int, int]],
) -> CalibrationReport:
    """Calibrate imputed capacities ``{sid: (q10, q50, q90)}`` to match ``official_total``."""
    fixed_sum = int(sum(fixed_capacities.values()))
    residual = int(official_total) - fixed_sum

    if not imputed_intervals:
        status = "nothing_to_calibrate" if residual == 0 else (
            "surplus_anomaly" if residual < 0 else "missing_objects_anomaly"
        )
        return CalibrationReport(
            status=status,
            official_total=int(official_total),
            fixed_total=fixed_sum,
            residual_target=residual,
            feasible_min=0,
            feasible_max=0,
            pre_calibration_imputed_sum=0,
            post_calibration_imputed_sum=0,
            calibrated_values={},
            applied=False,
        )

    sids = sorted(imputed_intervals.keys())
    lows = np.array([int(imputed_intervals[s][0]) for s in sids], dtype=float)
    mids = np.array([int(imputed_intervals[s][1]) for s in sids], dtype=float)
    highs = np.array([int(imputed_intervals[s][2]) for s in sids], dtype=float)
    # Uncertainty scale sigma_j proportional to interval half-width.
    sigmas = np.maximum(1.0, (highs - lows) / 2.56)
    variances = sigmas ** 2

    feas_min = int(np.sum(lows))
    feas_max = int(np.sum(highs))
    pre_sum = int(np.sum(mids))

    # Anomaly detection: never distort predictions outside physically feasible bounds!
    if residual < feas_min:
        return CalibrationReport(
            status="surplus_anomaly",
            official_total=int(official_total),
            fixed_total=fixed_sum,
            residual_target=residual,
            feasible_min=feas_min,
            feasible_max=feas_max,
            pre_calibration_imputed_sum=pre_sum,
            post_calibration_imputed_sum=pre_sum,
            calibrated_values={s: int(imputed_intervals[s][1]) for s in sids},
            applied=False,
        )
    if residual > feas_max:
        return CalibrationReport(
            status="missing_objects_anomaly",
            official_total=int(official_total),
            fixed_total=fixed_sum,
            residual_target=residual,
            feasible_min=feas_min,
            feasible_max=feas_max,
            pre_calibration_imputed_sum=pre_sum,
            post_calibration_imputed_sum=pre_sum,
            calibrated_values={s: int(imputed_intervals[s][1]) for s in sids},
            applied=False,
        )

    # Exact 1D Lagrange bisection for:
    #   min sum_j ((c_j - mid_j) / sigma_j)^2   s.t. sum_j c_j = residual, low_j <= c_j <= high_j
    # Solution has closed form c_j(lam) = clip(mid_j + lam * sigma_j^2, low_j, high_j).
    lam_lo = float(np.min((lows - mids) / variances)) - 1.0
    lam_hi = float(np.max((highs - mids) / variances)) + 1.0
    for _ in range(80):
        lam_mid = 0.5 * (lam_lo + lam_hi)
        c_try = np.clip(mids + lam_mid * variances, lows, highs)
        if float(np.sum(c_try)) < residual:
            lam_lo = lam_mid
        else:
            lam_hi = lam_mid

    c_cont = np.clip(mids + 0.5 * (lam_lo + lam_hi) * variances, lows, highs)

    # Bounded largest-remainder integer rounding preserving exact sum == residual.
    c_floor = np.floor(c_cont).astype(int)
    c_floor = np.clip(c_floor, lows.astype(int), highs.astype(int))
    diff = residual - int(np.sum(c_floor))

    if diff > 0:
        frac = c_cont - c_floor
        eligible = [idx for idx in range(len(sids)) if c_floor[idx] < int(highs[idx])]
        eligible.sort(key=lambda idx: (-frac[idx], sids[idx]))
        for idx in eligible[:diff]:
            c_floor[idx] += 1
    elif diff < 0:
        frac = c_cont - c_floor
        eligible = [idx for idx in range(len(sids)) if c_floor[idx] > int(lows[idx])]
        eligible.sort(key=lambda idx: (frac[idx], sids[idx]))
        for idx in eligible[: -diff]:
            c_floor[idx] -= 1

    calibrated = {sids[i]: int(c_floor[i]) for i in range(len(sids))}
    post_sum = int(sum(calibrated.values()))
    assert post_sum == residual, f"Calibration rounding mismatch: {post_sum} != {residual}"

    return CalibrationReport(
        status="calibrated",
        official_total=int(official_total),
        fixed_total=fixed_sum,
        residual_target=residual,
        feasible_min=feas_min,
        feasible_max=feas_max,
        pre_calibration_imputed_sum=pre_sum,
        post_calibration_imputed_sum=post_sum,
        calibrated_values=calibrated,
        applied=True,
    )
