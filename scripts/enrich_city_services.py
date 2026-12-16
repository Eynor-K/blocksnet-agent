"""Unified CLI: Track A (web search) -> Track B (ML imputation + macro-calibration) -> export."""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import geopandas as gpd

from blocksnet_agent.data_pipeline.imputation.building_matcher import match_services_to_buildings
from blocksnet_agent.data_pipeline.imputation.pipeline import impute_missing_capacities
from blocksnet_agent.data_pipeline.schemas import SERVICE_FIELDS, typed_frame
from blocksnet_agent.data_pipeline.web.runner import TrackAConfig, run_web_enrichment


def main() -> None:
    parser = argparse.ArgumentParser(description="End-to-end service capacity enrichment (Track A + Track B).")
    parser.add_argument("--services", type=Path, required=True, help="Input services GeoPackage/GeoJSON")
    parser.add_argument("--buildings", type=Path, required=True, help="Buildings GeoPackage/GeoJSON")
    parser.add_argument("--city", type=str, default="Санкт-Петербург")
    parser.add_argument("--district", type=str, default=None, help="Default district if not in services table")
    parser.add_argument("--reference", type=Path, default=None, help="Optional verified reference GeoPackage for Track B")
    parser.add_argument("--policy", choices=["strict", "hybrid_median", "hybrid_calibrated"], default="hybrid_calibrated")
    parser.add_argument("--skip-web", action="store_true", help="Skip Track A web lookup and run Track B only")
    parser.add_argument("--offline-cache", action="store_true", help="Use cached Track A results only")
    parser.add_argument("--output-dir", type=Path, required=True)
    args = parser.parse_args()

    services = gpd.read_file(args.services)
    buildings = gpd.read_file(args.buildings)
    reference = gpd.read_file(args.reference) if args.reference else None

    args.output_dir.mkdir(parents=True, exist_ok=True)
    matched = match_services_to_buildings(services, buildings)
    area_map = {
        str(r["service_id"]): (
            float(r["effective_service_area"]) if r["effective_service_area"] == r["effective_service_area"] else None,
            str(r["placement_type"]),
        )
        for _, r in matched.iterrows()
    }

    track_a_report = None
    working = services.copy()
    if not args.skip_web:
        cfg = TrackAConfig(
            offline_only=args.offline_cache,
            checkpoint_path=args.output_dir / "track_a_checkpoint.jsonl",
        )
        working, track_a_report = run_web_enrichment(
            working,
            city=args.city,
            district_col="district" if "district" in working.columns else None,
            default_district=args.district,
            cache_path=args.output_dir / "web_cache.sqlite",
            config=cfg,
            building_areas=area_map,
        )

    final_gdf, track_b_report = impute_missing_capacities(
        working,
        buildings,
        reference_verified=reference,
        policy=args.policy,
    )

    # Export clean subject layer strictly matching SERVICE_FIELDS.
    clean_rows = []
    for _, row in final_gdf.iterrows():
        rec = {field: row[field] if field in final_gdf.columns else None for field in SERVICE_FIELDS}
        clean_rows.append(rec)
    clean_gdf = typed_frame(clean_rows, final_gdf.crs)
    clean_gdf.to_file(args.output_dir / "services.gpkg", driver="GPKG", index=False)

    audit = {
        "city": args.city,
        "policy": args.policy,
        "track_a": track_a_report,
        "track_b": track_b_report,
    }
    (args.output_dir / "audit.json").write_text(json.dumps(audit, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "output_services": str(args.output_dir / "services.gpkg"),
        "track_a_found": track_a_report["found_count"] if track_a_report else 0,
        "track_b_imputed": track_b_report["imputed_count"],
        "capacity_breakdown": track_b_report["capacity_breakdown"],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
