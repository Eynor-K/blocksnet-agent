"""Run a bounded live collection/preparation pilot, without publishing a city."""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import time

import geopandas as gpd
from shapely.geometry import box

from blocksnet_agent.data_pipeline.osm import collect_services
from blocksnet_agent.data_pipeline.preparation import prepare_services


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bbox", nargs=4, type=float, required=True, metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    parser.add_argument("--profile", choices=("core", "extended"), default="core")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--refresh", action="store_true")
    args = parser.parse_args()
    west, south, east, north = args.bbox
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        parser.error("bbox must be WGS84 west south east north")
    boundary = gpd.GeoDataFrame(geometry=[box(*args.bbox)], crs=4326)
    if boundary.to_crs(boundary.estimate_utm_crs()).area.sum() > 25_000_000:
        parser.error("pilot is limited to 25 km²")
    if args.output.exists():
        parser.error("output directory already exists; choose another directory")
    args.output.mkdir(parents=True)
    started = time.monotonic()
    last_stage = None
    def checkpoint(stage):
        nonlocal last_stage
        if stage != last_stage:
            print(stage, flush=True)
            last_stage = stage
    metadata = {"bbox": args.bbox, "profile": args.profile,
                "started_at": datetime.now(timezone.utc).isoformat(), "live_network": True}
    try:
        raw, collection = collect_services(boundary.geometry.iloc[0], args.profile, checkpoint,
                                           args.output.parent / ".osm-sources", args.refresh)
        raw.to_crs(4326).to_file(args.output / "raw_services.geojson", driver="GeoJSON", index=False)
        prepared, report = prepare_services(raw, args.profile)
        prepared.to_file(args.output / "services.gpkg", layer="services", driver="GPKG", index=False)
        (args.output / "audit.json").write_text(json.dumps({**report, "collection": collection}, ensure_ascii=False, indent=2))
        metadata.update({key: value for key, value in report.items() if key not in ("events", "sources", "lineage")})
        metadata["collection"] = collection
        metadata["checksums"] = {p.name: sha256(p.read_bytes()).hexdigest() for p in args.output.iterdir() if p.is_file()}
    except Exception as exc:
        metadata.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    metadata["elapsed_seconds"] = round(time.monotonic() - started, 2)
    (args.output / "summary.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2))
    print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
    return 1 if metadata["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
