"""Hybrid Track A -> Track B -> Calibration evaluation on the SPb benchmark (+ non-SPb RF smoke test).

Leakage control (leave-one-MO-out):
  * For every held-out MO the target services have capacity blanked; only Track A *found*
    values (frozen from ``checkpoint.jsonl``) are injected.
  * Track B reference pool = ground truth of the OTHER 4 MOs only (never the held-out MO).
  * Macro-calibration uses the official per-(MO, type) aggregate as the district total
    (SAMIS Step 5 input). That aggregate is an *input* by design -> the calibrated district
    total error is therefore optimistic by construction; ``hybrid_median`` is the honest one.
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd

from blocksnet_agent.data_pipeline.web.runner import campus_addresses, normalize_checkpoint_record
from blocksnet_agent.data_pipeline.imputation.pipeline import impute_missing_capacities

DEFAULT_TYPES = ["school", "kindergarten", "polyclinic", "hospital", "college", "university"]


def _load_track_a(checkpoint: Path, addresses: dict | None = None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    known_addresses = campus_addresses((addresses or {}).values())
    for line in checkpoint.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rec = json.loads(line)
            rec = normalize_checkpoint_record(rec, (addresses or {}).get(rec["service_id"]), known_addresses)
            out[rec["service_id"]] = rec
    return out


def _metrics(rows: list[dict[str, Any]], key: str) -> dict[str, Any]:
    if not rows:
        return {"n": 0, "mdape": None, "wape": None, "cov80": None, "total_err": None}
    y = np.array([r["gt"] for r in rows], dtype=float)
    p = np.array([r[key] for r in rows], dtype=float)
    ape = np.abs(p - y) / np.maximum(1.0, y)
    cov = [r["q10"] <= r["gt"] <= r["q90"] for r in rows if r.get("q10") is not None and r.get("q90") is not None]
    return {
        "n": len(rows),
        "mdape": float(np.median(ape)),
        "wape": float(np.abs(p - y).sum() / max(1.0, y.sum())),
        "cov80": float(np.mean(cov)) if cov else None,
        "total_err": float((p.sum() - y.sum()) / max(1.0, y.sum())),
    }


def _pct(v: float | None, signed: bool = False) -> str:
    if v is None:
        return "—"
    return f"{v * 100:+.1f}%" if signed else f"{v * 100:.1f}%"


def _table(groups: dict[str, list[dict[str, Any]]], first_col: str) -> list[str]:
    lines = [
        f"| {first_col} | N | Track A | Track B | Cov. A | Cov. B | MdAPE Median | MdAPE Cal | WAPE Median | WAPE Cal | Cov@80% (B rows) | Total err Median | Total err Cal |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, rows in groups.items():
        n = len(rows)
        a = sum(1 for r in rows if r["source"] == "track_a")
        b = n - a
        mm, mc = _metrics(rows, "median"), _metrics(rows, "calibrated")
        b_rows = [r for r in rows if r["source"] != "track_a"]
        cov = _metrics(b_rows, "median")["cov80"]
        lines.append(
            f"| {name} | {n} | {a} | {b} | {_pct(a / n if n else None)} | {_pct(b / n if n else None)} "
            f"| {_pct(mm['mdape'])} | {_pct(mc['mdape'])} | {_pct(mm['wape'])} | {_pct(mc['wape'])} "
            f"| {_pct(cov)} | {_pct(mm['total_err'], True)} | {_pct(mc['total_err'], True)} |"
        )
    return lines


def run_hybrid(args: argparse.Namespace) -> dict[str, Any]:
    gt = gpd.read_file(args.benchmark_dir / "ground_truth.gpkg")
    buildings = gpd.read_file(args.benchmark_dir / "buildings.gpkg")
    subset = gt[gt["service_type"].isin(args.types) & gt["capacity"].notna() & gt["anomaly_flag"].isna()].copy()
    subset["capacity"] = subset["capacity"].astype(float)
    subset = subset.reset_index(drop=True)
    addresses = dict(zip(subset["service_id"], subset["address"])) if "address" in subset else {}
    track_a = _load_track_a(args.output_dir / args.checkpoint_name, addresses)

    rows: list[dict[str, Any]] = []
    for mo in sorted(subset["mo_name"].unique()):
        target = subset[subset["mo_name"] == mo].copy().reset_index(drop=True)
        reference = subset[subset["mo_name"] != mo].copy().reset_index(drop=True)  # strictly other MOs
        gt_cap = dict(zip(target["service_id"], target["capacity"]))
        target["capacity"] = np.nan
        a_found: dict[str, int] = {}
        for i, r in target.iterrows():
            rec = track_a.get(r["service_id"])
            if rec and rec["status"] == "found" and rec.get("capacity"):
                target.loc[i, "capacity"] = float(rec["capacity"])
                a_found[r["service_id"]] = int(rec["capacity"])
        aggregates = {
            (mo, st): int(round(grp["capacity"].sum()))
            for st, grp in subset[subset["mo_name"] == mo].groupby("service_type")
        }
        results: dict[str, dict[str, int]] = {}
        preds_meta: dict[str, dict[str, Any]] = {}
        for policy in ("hybrid_median", "hybrid_calibrated"):
            out, rep = impute_missing_capacities(
                target, buildings, reference_verified=reference, policy=policy,
                district_col="mo_name", district_aggregates=aggregates,
            )
            results[policy] = {str(s): c for s, c in zip(out["service_id"], out["capacity"])}
            for imp in rep["imputations"]:
                preds_meta.setdefault(imp["service_id"], imp)
        for _, r in target.iterrows():
            sid = str(r["service_id"])
            meta = preds_meta.get(sid, {})
            src = "track_a" if sid in a_found else "track_b"
            med = results["hybrid_median"].get(sid)
            cal = results["hybrid_calibrated"].get(sid)
            if med is None or pd.isna(med):
                continue
            rows.append({
                "service_id": sid, "mo": mo, "district": str(r["district"]),
                "type": str(r["service_type"]), "name": str(r["name"]),
                "gt": float(gt_cap[sid]), "source": src,
                "median": float(med), "calibrated": float(cal if cal is not None and not pd.isna(cal) else med),
                "q10": None if src == "track_a" else meta.get("q10"),
                "q90": None if src == "track_a" else meta.get("q90"),
            })

    # Pure Track A-only comparison (found subset) for reference.
    by_mo: dict[str, list] = {}
    by_type: dict[str, list] = {}
    for r in rows:
        by_mo.setdefault(r["mo"], []).append(r)
        by_type.setdefault(r["type"], []).append(r)
    overall = {"ALL": rows}
    lines = [
        "# Hybrid Track A → Track B → Calibration (SPb, 5 MO, leave-one-MO-out)",
        "",
        "- Базовая выборка: чистые GT-объекты (capacity задан, без anomaly_flag), capacity обнулён.",
        "- **Track A**: замороженные `found` значения из `checkpoint.jsonl` (source / formula_estimate).",
        "- **Track B**: `impute_missing_capacities`; reference-пул = GT только ДРУГИХ 4 МО (leave-one-MO-out, нет утечки GT целевого МО).",
        "- **Hybrid Median** = A + B(q50); **Hybrid Calibrated** = A + B с макро-калибровкой по официальному агрегату (МО, тип).",
        "- ⚠️ Калибровка получает официальный агрегат на вход (SAMIS Step 5), поэтому её `Total err` оптимистичен по построению; честная оценка точности — Hybrid Median.",
        "- Cov@80% — доля GT внутри [q10, q90] только для Track B строк.",
        "",
        "## 1. Итого",
        "",
        *_table(overall, "Scope"),
        "",
        "## 2. По МО / районам",
        "",
        *_table({f"{k} ({v[0]['district']})": v for k, v in by_mo.items()}, "МО"),
        "",
        "## 3. По service_type",
        "",
        *_table({k: by_type[k] for k in args.types if k in by_type}, "Тип"),
        "",
    ]
    return {"rows": rows, "lines": lines}


def run_smoke(args: argparse.Namespace) -> list[str]:
    from shapely.geometry import Point

    from blocksnet_agent.data_pipeline.web.runner import TrackAConfig, run_web_enrichment

    items = [
        ("Казань", "Вахитовский район", "school", "Гимназия № 2"),
        ("Казань", "Приволжский район", "kindergarten", "Детский сад № 359"),
        ("Казань", "Вахитовский район", "hospital", "Республиканская клиническая больница"),
        ("Самара", "Ленинский район", "school", "Школа № 56"),
        ("Самара", "Октябрьский район", "university", "Самарский национальный исследовательский университет имени академика С.П. Королёва"),
        ("Самара", "Самарский район", "kindergarten", "Детский сад № 1"),
        ("Екатеринбург", "Ленинский район", "polyclinic", "Городская поликлиника № 4"),
        ("Екатеринбург", "Верх-Исетский район", "school", "Гимназия № 9"),
    ]
    lines = [
        "## Non-SPb RF Portability Smoke Test",
        "",
        "Тот же RF-универсальный Track A runner, живые запросы; GT отсутствует — проверяется переносимость (поиск → документ → извлечение).",
        "",
        "| Город | Район | Тип | Название | Статус | Найдено | Метод/метрика | Источник URL |",
        "| --- | --- | --- | --- | --- | ---: | --- | --- |",
    ]
    stats = {"found": 0, "conflict": 0, "nf": 0}
    for i, (city, dist, st, name) in enumerate(items):
        layer = gpd.GeoDataFrame(
            [{"service_id": f"smoke_{i}", "service_type": st, "name": name, "district": dist,
              "capacity": None, "geometry": Point(0, 0)}], crs="EPSG:4326")
        cfg = TrackAConfig(max_queries_per_service=2, max_urls_per_service=4, max_subpages_per_domain=3,
                           checkpoint_path=None,
                           **({"searxng_url": args.searxng_url} if args.searxng_url else {}))
        try:
            _, rep = run_web_enrichment(layer, city=city, district_col="district",
                                        cache_path=args.output_dir / args.cache_name, config=cfg)
            rec = rep["records"][0]
        except Exception as exc:  # noqa: BLE001
            lines.append(f"| {city} | {dist} | {st} | {name} | error: {str(exc)[:60]} | — | — | — |")
            stats["nf"] += 1
            continue
        key = {"found": "found", "sanity_conflict": "conflict"}.get(rec["status"], "nf")
        stats[key] += 1
        url = (rec.get("candidate") or {}).get("source_url")
        lines.append(
            f"| {city} | {dist} | {st} | {name} | {rec['status']} | {rec['capacity'] if rec['capacity'] is not None else '—'} "
            f"| {(rec['method'] or '—')} / {(rec['metric'] or '—')} | {url or '—'} |"
        )
    lines += ["", f"Итого: найдено {stats['found']}/{len(items)}, sanity-конфликтов {stats['conflict']}, не найдено {stats['nf']}.", ""]
    return lines


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--benchmark-dir", type=Path, default=Path("outputs/benchmarks/spb_v1"))
    p.add_argument("--output-dir", type=Path, default=Path("outputs/eval_track_a_spb"))
    p.add_argument("--types", nargs="+", default=DEFAULT_TYPES)
    p.add_argument("--checkpoint-name", default="checkpoint.jsonl")
    p.add_argument("--cache-name", default="web_cache.sqlite")
    p.add_argument("--report-name", default="hybrid_comparison.md")
    p.add_argument("--rows-name", default="hybrid_rows.json")
    p.add_argument("--searxng-url", default=None)
    p.add_argument("--no-smoke", action="store_true")
    args = p.parse_args()

    res = run_hybrid(args)
    lines = res["lines"]
    if not args.no_smoke:
        lines += run_smoke(args)
    (args.output_dir / args.report_name).write_text("\n".join(lines), encoding="utf-8")
    (args.output_dir / args.rows_name).write_text(json.dumps(res["rows"], ensure_ascii=False, indent=2), encoding="utf-8")
    print("\n".join(lines))


if __name__ == "__main__":
    main()

