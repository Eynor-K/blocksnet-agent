"""Blind evaluation of Track A web enrichment on the SPb Ground-Truth benchmark.

Evaluates Track A across all verified SPb municipal districts (MOs) and mandatory
capacity categories, wires spatial building matching into Sanity-Check, and
generates both ``eval_summary.json`` and ``district_comparison.md``.
"""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import json
from pathlib import Path
import threading
import time
from typing import Any

import geopandas as gpd
import numpy as np
import pandas as pd

from blocksnet_agent.data_pipeline.imputation.building_matcher import match_services_to_buildings
from blocksnet_agent.data_pipeline.registry import service_registry
from blocksnet_agent.data_pipeline.schemas import missing
from blocksnet_agent.data_pipeline.web.cache import WebCache
from blocksnet_agent.data_pipeline.web.registries import BusGovRegistry, WikipediaRuRegistry
from blocksnet_agent.data_pipeline.web.runner import (
    TrackAConfig,
    apply_multi_campus_allocation,
    campus_addresses,
    enrich_single_service,
    normalize_checkpoint_record,
    run_web_enrichment,
)
from blocksnet_agent.data_pipeline.web import search as _search
from blocksnet_agent.data_pipeline.web.search import CachedSearchClient, DuckDuckGoProvider

DEFAULT_TYPES = ["school", "kindergarten", "polyclinic", "hospital", "college", "university"]


def _providers(config: TrackAConfig) -> list:
    builder = getattr(_search, "build_default_providers", None)
    if builder is None:
        return [DuckDuckGoProvider()]
    return builder(getattr(config, "searxng_url", None))


def _md_escape(value: Any) -> str:
    if value is None:
        return "—"
    text = str(value).replace("\r", " ").replace("\n", " ").replace("|", "\\|").strip()
    return text if text else "—"


def _fmt_pct(ratio: float | None) -> str:
    if ratio is None:
        return "—"
    return f"{ratio * 100:.1f}%"


def _fmt_signed_pct(val: float | None) -> str:
    if val is None:
        return "—"
    sign = "+" if val > 0 else ""
    return f"{sign}{val * 100:.1f}%"


def _build_note(
    rec: dict[str, Any],
    placement_type: str | None,
    effective_area_m2: float | None,
    true_cap: int,
    found_cap: int | None,
) -> str:
    parts: list[str] = []
    scope = rec.get("scope")
    if scope == "institution_total":
        parts.append("общая мощность учреждения (все корпуса)")
    elif scope == "site_single":
        parts.append("отдельное здание/корпус")

    if found_cap is not None and true_cap > 0:
        ratio = found_cap / true_cap
        if ratio >= 1.8 and scope != "institution_total":
            parts.append("возможно суммарно по корпусам")
        elif ratio <= 0.5:
            parts.append("возможно отдельный корпус/филиал")

    if placement_type and placement_type not in ("standalone", "pending"):
        placement_labels = {
            "embedded_in_living": "встроенно-пристроенное (жилой дом)",
            "shared_nonliving": "совмещённое здание",
            "unmatched": "здание не сопоставлено",
        }
        parts.append(placement_labels.get(placement_type, placement_type))

    if rec.get("estimate_bounds"):
        lo, hi = rec["estimate_bounds"]
        parts.append(f"оценка [{lo}–{hi}]")

    sanity = rec.get("sanity") or {}
    if sanity.get("ok") is False and sanity.get("reason"):
        parts.append(f"sanity: {sanity['reason']}")
    elif sanity.get("warnings"):
        parts.append("предупр.: " + "; ".join(str(w) for w in sanity["warnings"]))

    if not parts and effective_area_m2 is not None:
        parts.append(f"S≈{int(round(effective_area_m2))} м²")

    return "; ".join(parts) if parts else "—"


def _summarize_group(items: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(items)
    found_items = [x for x in items if x["status"] == "found" and x["found_capacity"] is not None]
    conflicts = [x for x in items if x["status"] == "sanity_conflict"]
    not_found = [x for x in items if x["status"] == "not_found"]
    skipped = [x for x in items if x["status"] == "skipped_non_normative"]
    headcount_only = [x for x in items if x["status"] == "headcount_only"]
    apes = [x["ape"] for x in found_items if x["ape"] is not None]
    within_20_count = sum(1 for a in apes if a <= 0.20)
    return {
        "total": total,
        "found": len(found_items),
        "coverage": round(len(found_items) / total, 4) if total else 0.0,
        "sanity_conflicts": len(conflicts),
        "not_found": len(not_found),
        "skipped_non_normative": len(skipped),
        "headcount_only": len(headcount_only),
        "mdape": round(float(np.median(apes)), 4) if apes else None,
        "within_20pct_count": within_20_count,
        "within_20pct_rate": round(within_20_count / len(apes), 4) if apes else None,
    }


def _run_concurrent_enrichment(
    blind: gpd.GeoDataFrame,
    city: str,
    district_col: str,
    cache_path: Path,
    config: TrackAConfig,
    building_areas: dict[str, tuple],
    workers: int,
) -> dict[str, Any]:
    """Run Track A enrichment concurrently with thread-safe checkpointing."""
    registry = service_registry("extended")
    cache = WebCache(cache_path)
    # Pre-initialize DB schema before spawning worker threads.
    completed: dict[str, dict[str, Any]] = {}
    if config.checkpoint_path and config.checkpoint_path.exists():
        for line in config.checkpoint_path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rec = json.loads(line)
                completed[rec["service_id"]] = rec

    pending_rows: list[tuple[dict[str, Any], str, float | None, str, bool]] = []
    ordered_sids: list[str] = []
    known_addresses = campus_addresses(blind.get("address", ()))
    for _, row in blind.iterrows():
        stype = str(row["service_type"])
        if stype not in registry or registry[stype].capacity_requirement == "none":
            continue
        if not missing(row.get("capacity")):
            continue
        sid = str(row["service_id"])
        ordered_sids.append(sid)
        if sid in completed:
            completed[sid] = normalize_checkpoint_record(
                completed[sid], row.get("address"), known_addresses, building_areas.get(sid),
            )
            continue
        district = (
            str(row[district_col])
            if district_col in blind.columns and not missing(row.get(district_col))
            else ""
        )
        entry = building_areas.get(sid, (None, "standalone", True))
        area_m2, placement = entry[0], entry[1]
        storeys_known = bool(entry[2]) if len(entry) > 2 else True
        pending_rows.append((row.to_dict(), district, area_m2, placement, storeys_known))

    total_to_run = len(pending_rows)
    already_done = len(ordered_sids) - total_to_run
    print(
        f"[eval] Total services: {len(ordered_sids)} "
        f"(cached in checkpoint: {already_done}, to process: {total_to_run}, workers: {workers})",
        flush=True,
    )

    write_lock = threading.Lock()
    done_counter = 0
    t0 = time.monotonic()
    shared_providers = _providers(config)
    print(f"[eval] Active search providers: {[p.name for p in shared_providers]}", flush=True)

    def _worker(item: tuple[dict[str, Any], str, float | None, str, bool]) -> dict[str, Any]:
        row_dict, district, area_m2, placement, storeys_known = item
        local_cache = WebCache(cache_path)
        local_search = CachedSearchClient(shared_providers, cache=local_cache, offline_only=config.offline_only)
        local_bus = BusGovRegistry(cache=local_cache, offline_only=config.offline_only) if config.use_bus_gov else None
        return enrich_single_service(
            row=row_dict,
            known_addresses=known_addresses,
            city=city,
            district=district,
            search_client=local_search,
            cache=local_cache,
            bus_registry=local_bus,
            config=config,
            effective_area_m2=area_m2,
            placement_type=placement,
            wiki_registry=(
                WikipediaRuRegistry(cache=local_cache, offline_only=config.offline_only)
                if getattr(config, "use_wikipedia", False) else None
            ),
            storeys_known=storeys_known,
        )

    if pending_rows:
        if config.checkpoint_path:
            config.checkpoint_path.parent.mkdir(parents=True, exist_ok=True)
        with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
            future_map = {pool.submit(_worker, item): item[0]["service_id"] for item in pending_rows}
            for fut in as_completed(future_map):
                sid = future_map[fut]
                rec = fut.result()
                with write_lock:
                    completed[sid] = rec
                    if config.checkpoint_path:
                        with config.checkpoint_path.open("a", encoding="utf-8") as fh:
                            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
                    done_counter += 1
                    if done_counter % 10 == 0 or done_counter == total_to_run:
                        elapsed = time.monotonic() - t0
                        found_so_far = sum(1 for s in ordered_sids if s in completed and completed[s]["status"] == "found")
                        print(
                            f"[eval] Progress {already_done + done_counter}/{len(ordered_sids)} "
                            f"| found={found_so_far} | elapsed={elapsed:.1f}s",
                            flush=True,
                        )

    records = [completed[sid] for sid in ordered_sids if sid in completed]
    out_df = blind.copy()
    alloc_count = apply_multi_campus_allocation(out_df, records, building_areas)
    if alloc_count:
        print(f"[eval] Multi-campus allocation applied to {alloc_count} sibling campus records", flush=True)
        if config.checkpoint_path:
            config.checkpoint_path.write_text(
                "\n".join(json.dumps(r, ensure_ascii=False) for r in records) + "\n",
                encoding="utf-8",
            )
    found = [r for r in records if r["status"] == "found"]
    conflicts = [r for r in records if r["status"] == "sanity_conflict"]
    not_found = [r for r in records if r["status"] == "not_found"]
    return {
        "total_processed": len(records),
        "found_count": len(found),
        "sanity_conflict_count": len(conflicts),
        "not_found_count": len(not_found),
        "coverage": round(len(found) / len(records), 4) if records else 0.0,
        "records": records,
    }


def _render_markdown_report(summary: dict[str, Any]) -> str:
    lines: list[str] = []
    lines.append("# Track A Live Coverage Evaluation — Санкт-Петербург (5 МО)")
    lines.append("")
    lines.append(
        f"- **Всего оценено объектов (clean GT):** {summary['evaluated']}  \n"
        f"- **Найдено Треком А:** {summary['found']} ({_fmt_pct(summary['coverage'])})  \n"
        f"- **Sanity-конфликты:** {summary['sanity_conflicts']}  \n"
        f"- **Не найдено:** {summary['not_found']}  \n"
        f"- **Пропущено (нестандартные/частные):** {summary['skipped_non_normative']}  \n"
        f"- **Median APE:** {_fmt_pct(summary['mdape'])}  \n"
        f"- **В пределах ±20%:** {summary['within_20pct_count']}/{summary['found']} ({_fmt_pct(summary['within_20pct'])})"
    )
    lines.append("")

    # (a) Summary table by MO/district
    lines.append("## 1. Сводка по муниципальным образованиям (МО / районам)")
    lines.append("")
    lines.append("| MO | Район | Всего объектов | Найдено Треком А | Покрытие % | Sanity-конфликты | Median APE | В пределах ±20% |")
    lines.append("| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in summary["by_mo"]:
        w20 = f"{row['within_20pct_count']}/{row['found']}" if row["found"] else "0/0"
        if row["within_20pct_rate"] is not None:
            w20 += f" ({_fmt_pct(row['within_20pct_rate'])})"
        lines.append(
            f"| {_md_escape(row['mo_name'])} "
            f"| {_md_escape(row['district'])} "
            f"| {row['total']} "
            f"| {row['found']} "
            f"| {_fmt_pct(row['coverage'])} "
            f"| {row['sanity_conflicts']} "
            f"| {_fmt_pct(row['mdape'])} "
            f"| {w20} |"
        )
    lines.append("")

    # (b) Summary table by service_type
    lines.append("## 2. Сводка по типам сервисов (`service_type`)")
    lines.append("")
    lines.append("| Тип сервиса | Всего объектов | Найдено Треком А | Покрытие % | Sanity-конфликты | Median APE | В пределах ±20% |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
    for row in summary["by_service_type"]:
        w20 = f"{row['within_20pct_count']}/{row['found']}" if row["found"] else "0/0"
        if row["within_20pct_rate"] is not None:
            w20 += f" ({_fmt_pct(row['within_20pct_rate'])})"
        lines.append(
            f"| {_md_escape(row['service_type'])} "
            f"| {row['total']} "
            f"| {row['found']} "
            f"| {_fmt_pct(row['coverage'])} "
            f"| {row['sanity_conflicts']} "
            f"| {_fmt_pct(row['mdape'])} "
            f"| {w20} |"
        )
    lines.append("")

    # (c) Detailed comparison table of found objects
    found_rows = [
        c for c in summary["comparisons"]
        if c["status"] == "found" and c["found_capacity"] is not None
    ]
    found_rows.sort(key=lambda c: (c["mo_name"], c["service_type"], c["name"]))
    lines.append(f"## 3. Детальное сравнение найденных объектов ({len(found_rows)})")
    lines.append("")
    lines.append(
        "| MO | Район | Тип | Название | Данные пользователя (GT) | Найдено Треком А | Отклонение % | Метод/метрика | Источник URL | Примечание (корпуса/аномалии) |"
    )
    lines.append("| --- | --- | --- | --- | ---: | ---: | ---: | --- | --- | --- |")
    for c in found_rows:
        method_metric = f"{c['method'] or '—'} / {c['metric'] or '—'}"
        url_cell = f"[{c['source_url']}]({c['source_url']})" if c.get("source_url") else "—"
        lines.append(
            f"| {_md_escape(c['mo_name'])} "
            f"| {_md_escape(c['district'])} "
            f"| {_md_escape(c['service_type'])} "
            f"| {_md_escape(c['name'])} "
            f"| {c['true_capacity']} "
            f"| {c['found_capacity']} "
            f"| {_fmt_signed_pct(c['signed_diff_pct'])} "
            f"| {_md_escape(method_metric)} "
            f"| {url_cell} "
            f"| {_md_escape(c['note'])} |"
        )
    lines.append("")

    # (d) Optional section for sanity conflicts so anomalies are transparent
    conflict_rows = [c for c in summary["comparisons"] if c["status"] == "sanity_conflict"]
    if conflict_rows:
        conflict_rows.sort(key=lambda c: (c["mo_name"], c["service_type"], c["name"]))
        lines.append(f"## 4. Sanity-конфликты ({len(conflict_rows)})")
        lines.append("")
        lines.append("| MO | Район | Тип | Название | GT | Кандидат | Источник URL | Причина Sanity-конфликта |")
        lines.append("| --- | --- | --- | --- | ---: | ---: | --- | --- |")
        for c in conflict_rows:
            cand_val = (c.get("candidate_value") if c.get("candidate_value") is not None else "—")
            url_cell = f"[{c['source_url']}]({c['source_url']})" if c.get("source_url") else "—"
            lines.append(
                f"| {_md_escape(c['mo_name'])} "
                f"| {_md_escape(c['district'])} "
                f"| {_md_escape(c['service_type'])} "
                f"| {_md_escape(c['name'])} "
                f"| {c['true_capacity']} "
                f"| {cand_val} "
                f"| {url_cell} "
                f"| {_md_escape(c['note'])} |"
            )
        lines.append("")

    return "\n".join(lines)


def main() -> None:
    parser = argparse.ArgumentParser(description="Evaluate Track A on SPb benchmark across all 5 MOs.")
    parser.add_argument("--benchmark-dir", type=Path, default=Path("outputs/benchmarks/spb_v1"))
    parser.add_argument("--output-dir", type=Path, default=Path("outputs/eval_track_a_spb"))
    parser.add_argument("--types", nargs="+", default=DEFAULT_TYPES)
    parser.add_argument("--limit", type=int, default=0, help="Max services to query in live run (0 = all)")
    parser.add_argument(
        "--per-mo-type",
        type=int,
        default=0,
        help="Optional stratified cap per (mo_name, service_type) pair (0 = all)",
    )
    parser.add_argument("--workers", type=int, default=4, help="Concurrent workers for live web fetches (1 = sequential)")
    parser.add_argument("--max-queries", type=int, default=2, help="Max search queries per service")
    parser.add_argument("--max-urls", type=int, default=5, help="Max URLs to fetch per service")
    parser.add_argument("--max-subpages", type=int, default=3, help="Max /sveden/* subpages per domain")
    parser.add_argument("--offline", action="store_true", help="Replay strictly from local SQLite cache")
    parser.add_argument("--no-bus-gov", action="store_true", help="Disable bus.gov.ru Tier-1 calls")
    parser.add_argument("--no-ocr", action="store_true", help="Disable CPU OCR on scanned PDFs")
    parser.add_argument("--checkpoint-name", default="checkpoint.jsonl")
    parser.add_argument("--cache-name", default="web_cache.sqlite")
    parser.add_argument("--report-name", default="district_comparison.md")
    parser.add_argument("--summary-name", default="eval_summary.json")
    parser.add_argument("--searxng-url", default=None)
    parser.add_argument("--fresh", action="store_true", help="Delete existing checkpoint.jsonl before running")
    args = parser.parse_args()

    gt = gpd.read_file(args.benchmark_dir / "ground_truth.gpkg")
    buildings = gpd.read_file(args.benchmark_dir / "buildings.gpkg").reset_index(drop=True)

    # Wire spatial building matching across full GT so co_located_services_count is accurate.
    matched = match_services_to_buildings(gt, buildings)
    building_areas: dict[str, tuple[float | None, str, bool]] = {}
    building_meta: dict[str, tuple[float | None, str]] = {}
    building_addresses: dict[str, str] = {}
    for _, mrow in matched.iterrows():
        sid = str(mrow["service_id"])
        eff_area = None if pd.isna(mrow["effective_service_area"]) else float(mrow["effective_service_area"])
        placement = str(mrow["placement_type"]) if not pd.isna(mrow["placement_type"]) else "unmatched"
        storeys_known = not pd.isna(mrow.get("storeys_count"))
        building_areas[sid] = (eff_area, placement, bool(storeys_known))
        building_meta[sid] = (eff_area, placement)
        b_idx = mrow.get("building_idx")
        if b_idx is not None and not pd.isna(b_idx) and "address" in buildings.columns:
            b_addr = buildings.iloc[int(b_idx)].get("address")
            if not missing(b_addr):
                building_addresses[sid] = str(b_addr).strip()

    subset = gt[gt["service_type"].isin(args.types) & gt["capacity"].notna() & gt["anomaly_flag"].isna()].copy()
    subset = subset.sort_values(["mo_name", "service_type", "service_id"]).reset_index(drop=True)

    # Fill missing service addresses from matched building footprints so address-based fallback search can fire.
    filled_addr_count = 0
    if "address" not in subset.columns:
        subset["address"] = None
    for idx, row in subset.iterrows():
        if missing(row.get("address")):
            b_addr = building_addresses.get(str(row["service_id"]))
            if b_addr:
                subset.loc[idx, "address"] = b_addr
                filled_addr_count += 1
    print(f"[eval] Filled {filled_addr_count}/{len(subset)} missing addresses from buildings.gpkg", flush=True)

    if args.per_mo_type > 0:
        subset = (
            subset.groupby(["mo_name", "service_type"], group_keys=False)
            .head(args.per_mo_type)
            .reset_index(drop=True)
        )
    if args.limit > 0:
        subset = subset.head(args.limit).copy()

    blind = subset.copy()
    blind["capacity"] = None

    args.output_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = args.output_dir / args.checkpoint_name
    if args.fresh and checkpoint_path.exists():
        checkpoint_path.unlink()

    cfg = TrackAConfig(
        max_queries_per_service=args.max_queries,
        max_urls_per_service=args.max_urls,
        max_subpages_per_domain=args.max_subpages,
        use_bus_gov=not args.no_bus_gov,
        use_ocr=not args.no_ocr,
        offline_only=args.offline,
        checkpoint_path=checkpoint_path,
        **({"searxng_url": args.searxng_url} if args.searxng_url else {}),
    )

    if args.workers <= 1:
        _, report = run_web_enrichment(
            blind,
            city="Санкт-Петербург",
            district_col="district",
            cache_path=args.output_dir / args.cache_name,
            config=cfg,
            building_areas=building_areas,
        )
    else:
        report = _run_concurrent_enrichment(
            blind=blind,
            city="Санкт-Петербург",
            district_col="district",
            cache_path=args.output_dir / args.cache_name,
            config=cfg,
            building_areas=building_areas,
            workers=args.workers,
        )

    # Compare found capacities against ground truth.
    gt_rows = subset.set_index("service_id").to_dict(orient="index")
    comparisons: list[dict[str, Any]] = []
    for rec in report["records"]:
        sid = rec["service_id"]
        gt_row = gt_rows[sid]
        true_cap = int(round(float(gt_row["capacity"])))
        pred_cap = rec["capacity"]
        signed_diff = (pred_cap - true_cap) / true_cap if pred_cap is not None and true_cap > 0 else None
        ape = abs(signed_diff) if signed_diff is not None else None
        eff_area, placement = building_meta.get(sid, (None, "unmatched"))
        cand = rec.get("candidate") or {}
        note = _build_note(rec, placement, eff_area, true_cap, pred_cap)
        comparisons.append({
            "service_id": sid,
            "mo_name": str(gt_row["mo_name"]),
            "district": str(gt_row["district"]),
            "service_type": rec["service_type"],
            "name": str(gt_row["name"]),
            "canonical_name": rec["canonical_name"],
            "status": rec["status"],
            "method": rec["method"],
            "metric": rec["metric"],
            "scope": rec.get("scope"),
            "placement_type": placement,
            "effective_service_area": round(eff_area, 1) if eff_area is not None else None,
            "true_capacity": true_cap,
            "found_capacity": pred_cap,
            "candidate_value": cand.get("value"),
            "signed_diff_pct": round(signed_diff, 4) if signed_diff is not None else None,
            "ape": round(ape, 4) if ape is not None else None,
            "within_20pct": (ape <= 0.20) if ape is not None else None,
            "source_url": cand.get("source_url"),
            "sanity": rec.get("sanity"),
            "note": note,
        })

    overall = _summarize_group(comparisons)

    # Per-MO breakdown
    mo_names = sorted({c["mo_name"] for c in comparisons})
    by_mo: list[dict[str, Any]] = []
    for mo in mo_names:
        grp = [c for c in comparisons if c["mo_name"] == mo]
        stats = _summarize_group(grp)
        stats["mo_name"] = mo
        stats["district"] = grp[0]["district"] if grp else ""
        by_mo.append(stats)

    # Per-service_type breakdown
    type_order = [t for t in args.types if any(c["service_type"] == t for c in comparisons)]
    by_service_type: list[dict[str, Any]] = []
    for stype in type_order:
        grp = [c for c in comparisons if c["service_type"] == stype]
        stats = _summarize_group(grp)
        stats["service_type"] = stype
        by_service_type.append(stats)

    summary = {
        "evaluated": overall["total"],
        "found": overall["found"],
        "sanity_conflicts": overall["sanity_conflicts"],
        "not_found": overall["not_found"],
        "skipped_non_normative": overall["skipped_non_normative"],
        "headcount_only": overall["headcount_only"],
        "coverage": overall["coverage"],
        "mdape": overall["mdape"],
        "within_20pct": overall["within_20pct_rate"],
        "within_20pct_count": overall["within_20pct_count"],
        "by_mo": by_mo,
        "by_service_type": by_service_type,
        "comparisons": comparisons,
    }

    summary_path = args.output_dir / args.summary_name
    summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")

    md_path = args.output_dir / args.report_name
    md_path.write_text(_render_markdown_report(summary), encoding="utf-8")

    print(
        json.dumps(
            {k: v for k, v in summary.items() if k not in ("comparisons",)},
            ensure_ascii=False,
            indent=2,
        )
    )
    print(f"[eval] Wrote {summary_path} and {md_path}", flush=True)


if __name__ == "__main__":
    main()

