"""Track B2: Quantile ML imputation models with Conformal intervals and L1-L4 cascade."""
from __future__ import annotations

from dataclasses import asdict, dataclass
import math
from typing import Any

import numpy as np
import pandas as pd
from sklearn.ensemble import HistGradientBoostingRegressor
from sklearn.impute import SimpleImputer
from sklearn.linear_model import HuberRegressor, Ridge
from sklearn.model_selection import KFold
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from .features import FEATURE_COLUMNS

# Normative L4 fallback medians (when neither building nor local peers exist).
L4_FALLBACK_MEDIANS: dict[str, tuple[int, int, int]] = {
    "kindergarten": (90, 180, 320),
    "school": (300, 750, 1200),
    "polyclinic": (150, 350, 700),
    "hospital": (150, 450, 1100),
    "college": (200, 500, 1500),
    "university": (500, 2000, 8000),
    "stadium": (2000, 10000, 40000),
    "parking": (30, 100, 350),
}

# Cascade feature subsets.
L1_FEATURES = list(FEATURE_COLUMNS)
L2_FEATURES = [c for c in FEATURE_COLUMNS if c not in ("storeys_count", "has_storeys")]
L3_FEATURES = [
    "idw_log_cap_k5",
    "idw_log_cap_k10",
    "nn_median_log_cap_2km",
    "peer_density_2km",
    "district_eb_log_cap",
    "mo_eb_log_cap",
    "is_children_num",
    "name_is_lyceum_gymn",
    "name_is_branch",
]


@dataclass(frozen=True)
class ImputationPrediction:
    service_id: str
    service_type: str
    q10: int
    q50: int
    q90: int
    cascade_level: str  # L1 | L2 | L3 | L4
    confidence_score: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _select_cascade_level(row: pd.Series) -> str:
    has_b = bool(row.get("has_building", 0) == 1.0)
    has_s = bool(row.get("has_storeys", 0) == 1.0)
    has_peers = pd.notna(row.get("idw_log_cap_k5")) or pd.notna(row.get("district_eb_log_cap"))
    if has_b and has_s and has_peers:
        return "L1"
    if has_b and (has_peers or pd.notna(row.get("log_footprint_area"))):
        return "L2"
    if has_peers:
        return "L3"
    return "L4"


class CategoryCapacityModel:
    """Per-category quantile regressor with Conformalized Quantile Regression (CQR) bounds."""

    def __init__(self, service_type: str, random_state: int = 42):
        self.service_type = service_type
        self.random_state = random_state
        self.model_kind: str = "fallback"
        self.models: dict[float, Any] = {}
        self.l3_model: Any = None
        self.active_cols: list[str] = list(L1_FEATURES)
        self.active_l3_cols: list[str] = list(L3_FEATURES)
        self.cqr_margin: float = 0.0
        self.train_size: int = 0
        self.train_q10_q50_q90: tuple[float, float, float] | None = None

    def fit(self, X: pd.DataFrame, y_capacity: np.ndarray) -> "CategoryCapacityModel":
        y_cap = np.asarray(y_capacity, dtype=float)
        valid = np.isfinite(y_cap) & (y_cap > 0)
        X_raw = X.loc[valid, L1_FEATURES].reset_index(drop=True)
        y_log = np.log1p(y_cap[valid])
        self.train_size = len(y_log)

        if self.train_size == 0:
            self.model_kind = "fallback"
            return self

        self.train_q10_q50_q90 = (
            float(np.quantile(y_log, 0.10)),
            float(np.quantile(y_log, 0.50)),
            float(np.quantile(y_log, 0.90)),
        )

        # Keep only columns with at least 1 observed value to avoid imputer warnings.
        self.active_cols = [c for c in L1_FEATURES if X_raw[c].notna().any()]
        self.active_l3_cols = [c for c in L3_FEATURES if X_raw[c].notna().any()]
        X_clean = X_raw[self.active_cols] if self.active_cols else X_raw

        # L3 spatial/district-only fallback model.
        if self.active_l3_cols:
            self.l3_model = Pipeline([
                ("imp", SimpleImputer(strategy="median")),
                ("sc", StandardScaler()),
                ("reg", Ridge(alpha=15.0)),
            ])
            self.l3_model.fit(X_raw[self.active_l3_cols], y_log)

        if self.train_size >= 120 and self.active_cols:
            self.model_kind = "hgbr_quantile"
            for q in (0.10, 0.50, 0.90):
                reg = HistGradientBoostingRegressor(
                    loss="quantile",
                    quantile=q,
                    max_depth=4,
                    max_iter=120,
                    learning_rate=0.05,
                    min_samples_leaf=max(5, min(10, self.train_size // 12)),
                    l2_regularization=2.0,
                    random_state=self.random_state,
                )
                reg.fit(X_clean, y_log)
                self.models[q] = reg

            # Out-of-fold CQR calibration for honest 80% coverage.
            oof_scores: list[float] = []
            kf = KFold(n_splits=5, shuffle=True, random_state=self.random_state)
            for tr, va in kf.split(X_clean):
                m10 = HistGradientBoostingRegressor(loss="quantile", quantile=0.10, max_depth=4, max_iter=100, learning_rate=0.05, min_samples_leaf=5, l2_regularization=2.0, random_state=self.random_state).fit(X_clean.iloc[tr], y_log[tr])
                m90 = HistGradientBoostingRegressor(loss="quantile", quantile=0.90, max_depth=4, max_iter=100, learning_rate=0.05, min_samples_leaf=5, l2_regularization=2.0, random_state=self.random_state).fit(X_clean.iloc[tr], y_log[tr])
                s = np.maximum(m10.predict(X_clean.iloc[va]) - y_log[va], y_log[va] - m90.predict(X_clean.iloc[va]))
                oof_scores.extend(s.tolist())
            self.cqr_margin = max(0.05, float(np.quantile(oof_scores, 0.80)))
        elif self.train_size >= 6 and self.active_cols:
            # Small-N regime (<120): strongly regularized Ridge in log-space beats GBDT
            # and avoids overfitting on 19 features; OOF Conformal residuals guarantee ~80% coverage.
            self.model_kind = "ridge_loglinear"
            alpha = 25.0 if self.train_size < 40 else 15.0
            reg = Pipeline([
                ("imp", SimpleImputer(strategy="median")),
                ("sc", StandardScaler()),
                ("reg", Ridge(alpha=alpha)),
            ])
            reg.fit(X_clean, y_log)
            self.models[0.50] = reg

            n_splits = min(5, self.train_size)
            kf = KFold(n_splits=n_splits, shuffle=True, random_state=self.random_state)
            oof_abs_err: list[float] = []
            for tr, va in kf.split(X_clean):
                fold_reg = Pipeline([
                    ("imp", SimpleImputer(strategy="median")),
                    ("sc", StandardScaler()),
                    ("reg", Ridge(alpha=alpha)),
                ])
                fold_reg.fit(X_clean.iloc[tr], y_log[tr])
                oof_abs_err.extend(np.abs(y_log[va] - fold_reg.predict(X_clean.iloc[va])).tolist())
            # Finite-sample conformal quantile level: ceil((n+1)*0.8)/n
            q_level = min(0.95, math.ceil((len(oof_abs_err) + 1) * 0.80) / max(1, len(oof_abs_err)))
            self.cqr_margin = max(0.15, float(np.quantile(oof_abs_err, q_level)))
        else:
            self.model_kind = "empirical_median"
            self.cqr_margin = 0.35

        return self

    def predict_frame(self, X: pd.DataFrame) -> list[ImputationPrediction]:
        preds: list[ImputationPrediction] = []
        conf_by_level = {"L1": 0.75, "L2": 0.60, "L3": 0.42, "L4": 0.22}

        for idx, row in X.iterrows():
            sid = str(row["service_id"])
            level = _select_cascade_level(row)

            if self.model_kind == "fallback" or level == "L4":
                if self.train_q10_q50_q90 is not None:
                    lo, mid, hi = (int(max(1, round(math.expm1(v)))) for v in self.train_q10_q50_q90)
                else:
                    lo, mid, hi = L4_FALLBACK_MEDIANS.get(self.service_type, (50, 200, 600))
                preds.append(ImputationPrediction(sid, self.service_type, lo, mid, hi, "L4", conf_by_level["L4"]))
                continue

            if level == "L3" and self.l3_model is not None and self.active_l3_cols:
                row_l3 = X.loc[[idx], self.active_l3_cols]
                mid_log = float(self.l3_model.predict(row_l3)[0])
                lo_log = mid_log - max(0.30, self.cqr_margin * 1.15)
                hi_log = mid_log + max(0.30, self.cqr_margin * 1.15)
            elif self.model_kind == "hgbr_quantile":
                row_x = X.loc[[idx], self.active_cols]
                lo_log = float(self.models[0.10].predict(row_x)[0]) - self.cqr_margin
                mid_log = float(self.models[0.50].predict(row_x)[0])
                hi_log = float(self.models[0.90].predict(row_x)[0]) + self.cqr_margin
            elif self.model_kind == "ridge_loglinear":
                row_x = X.loc[[idx], self.active_cols]
                mid_log = float(self.models[0.50].predict(row_x)[0])
                lo_log = mid_log - self.cqr_margin
                hi_log = mid_log + self.cqr_margin
            else:
                lo_log, mid_log, hi_log = self.train_q10_q50_q90 or (math.log1p(50), math.log1p(200), math.log1p(600))

            # Enforce strict monotonicity and positive integers.
            mid_i = max(1, int(round(math.expm1(mid_log))))
            lo_i = max(1, min(mid_i, int(round(math.expm1(lo_log)))))
            hi_i = max(mid_i, int(round(math.expm1(hi_log))))
            preds.append(ImputationPrediction(sid, self.service_type, lo_i, mid_i, hi_i, level, conf_by_level[level]))

        return preds
