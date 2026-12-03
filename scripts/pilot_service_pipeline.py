"""Run a bounded live OSM pilot; optionally publish a partial model version."""
from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil
import time

import geopandas as gpd
from shapely.geometry import box
import shapely

from blocksnet_agent.data_pipeline.osm import collect_services, fetch_osm_features
from blocksnet_agent.data_pipeline.preparation import prepare_services


def full_model_pilot(boundary, raw, args, checkpoint, roads=None, collection=None):
    """Exercise MCP through durable recovery; source facts remain unverified."""
    from mcp.server.fastmcp import FastMCP
    from blocksnet_mcp.data_pipeline import register_data_pipeline_tools
    from blocksnet_mcp.service_enrichment import register_service_enrichment_tools
    from blocksnet_mcp.service_model import register_service_model_tools
    from blocksnet_mcp.session import get_session_store, reset_session_store
    from shapely.ops import polygonize

    if roads is None:
        checkpoint("collect_roads")
        roads, road_source = fetch_osm_features(boundary.geometry.iloc[0], {"highway": True}, lambda: None,
                                               args.output.parent / ".osm-sources", args.refresh)
    else:
        road_source = collection
    roads.to_file(args.output / "raw_roads.geojson", driver="GeoJSON", index=False)
    projected = boundary.to_crs(boundary.estimate_utm_crs())
    area = projected.geometry.iloc[0]
    lines = [geom.intersection(area) for geom in roads.to_crs(projected.crs).geometry
             if geom is not None and geom.geom_type in ("LineString", "MultiLineString")]
    if not lines:
        raise ValueError("no OSM road lines; pilot blocks cannot be built")
    polygons = sorted((p for p in polygonize(shapely.union_all([area.boundary, *lines]))
                       if area.covers(p.representative_point())), key=lambda geom: shapely.normalize(geom).wkb_hex)
    blocks = gpd.GeoDataFrame({"block_id": range(len(polygons)), "geometry": polygons}, crs=projected.crs)
    blocks.to_file(args.output / "pilot_blocks.gpkg", driver="GPKG", index=False)
    server = FastMCP("pilot")
    for register in (register_data_pipeline_tools, register_service_enrichment_tools, register_service_model_tools):
        register(server)

    def invoke(name, **kwargs):
        result = asyncio.run(server.call_tool(name, kwargs))[1]
        if result.get("status") == "failed":
            raise ValueError(f"{name}: {result}")
        return result

    checkpoint("mcp_prepare_enrich_build_publish")
    session = get_session_store().get_or_create("live-pilot", data_dir=args.output / "input", output_dir=args.output)
    session.state["blocks"] = blocks
    invoke("import_service_layer", geojson=json.loads(raw.to_crs(4326).to_json()), session_id=session.session_id)
    invoke("prepare_service_layer", source_key="raw_services", session_id=session.session_id)
    session.state["_service_preparation_reports"]["prepared_services"]["collection"] = collection or {}
    enriched = invoke("apply_service_evidence", evidence=[], city=args.city, district=args.district,
                      session_id=session.session_id)
    built = invoke("build_service_model", session_id=session.session_id)
    published = invoke("publish_service_model", session_id=session.session_id)
    shutil.copyfile(session.state["_mcp_artifacts"][published["artifact_id"]], args.output / "model.zip")
    opened = invoke("open_service_model", session_id=session.session_id)
    # Lose all in-memory sessions, as happens on restart; recover only from disk.
    reset_session_store()
    fresh = get_session_store().get_or_create("after-restart", data_dir=args.output / "input", output_dir=args.output)
    catalog = invoke("list_service_models", session_id=fresh.session_id)
    restored = invoke("open_service_model", model_version=published["model_version"], session_id=fresh.session_id)
    report = invoke("get_service_model_report", session_id=restored["session_id"])
    tasks, offset = [], 0
    while True:
        page = invoke("get_service_enrichment_tasks", city=args.city, district=args.district,
                      source_key="enriched_services_restored", session_id=restored["session_id"], offset=offset, limit=100)
        tasks.extend(page["items"])
        if page["next_offset"] is None:
            break
        offset = page["next_offset"]
    (args.output / "enrichment_tasks.json").write_text(json.dumps(tasks, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"status": "partial", "road_collection": road_source, "blocks": len(blocks), "enrichment": enriched,
            "model_version": built["model_version"], "publication": published, "opened": opened["model_version"],
            "restored": restored["model_version"], "catalog_total": catalog["total"], "readiness": report,
            "enrichment_tasks": len(tasks), "model_archive": "model.zip",
            "limitations": ["Pilot blocks are road enclosures clipped to an artificial bounding box.",
                            "No official evidence, population or accessibility was fabricated; capacity/provision remain unready."]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bbox", nargs=4, type=float, required=True, metavar=("WEST", "SOUTH", "EAST", "NORTH"))
    parser.add_argument("--profile", choices=("core", "extended"), default="core")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--refresh", action="store_true")
    parser.add_argument("--source", choices=("overpass", "osm-api"), default="overpass")
    parser.add_argument("--osm-xml", type=Path, help="replay a local map snapshot instead of network collection")
    parser.add_argument("--full-model", action="store_true", help="exercise MCP assembly, publication and durable recovery")
    parser.add_argument("--city")
    parser.add_argument("--district")
    args = parser.parse_args()
    if args.full_model and (not args.city or not args.district):
        parser.error("--full-model requires --city and --district for enrichment context")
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
                "started_at": datetime.now(timezone.utc).isoformat(), "live_network": args.osm_xml is None,
                "source": "osm_xml" if args.osm_xml else args.source}
    try:
        roads = None
        if args.osm_xml or args.source == "osm-api":
            from blocksnet_agent.data_pipeline.osm_xml import download_map, read_map
            snapshot = args.osm_xml or args.output / "map.osm"
            if not args.osm_xml:
                checkpoint("download_osm_map")
                download_map(args.bbox, snapshot)
            raw, roads, collection = read_map(snapshot, boundary.geometry.iloc[0], args.profile)
        else:
            raw, collection = collect_services(boundary.geometry.iloc[0], args.profile, checkpoint,
                                               args.output.parent / ".osm-sources", args.refresh)
        raw.to_crs(4326).to_file(args.output / "raw_services.geojson", driver="GeoJSON", index=False)
        prepared, report = prepare_services(raw, args.profile)
        prepared.to_file(args.output / "services.gpkg", layer="services", driver="GPKG", index=False)
        (args.output / "audit.json").write_text(json.dumps({**report, "collection": collection}, ensure_ascii=False, indent=2))
        metadata.update({key: value for key, value in report.items() if key not in ("events", "sources", "lineage")})
        metadata["collection"] = collection
        if args.full_model:
            metadata["model_pilot"] = full_model_pilot(boundary, raw, args, checkpoint, roads, collection)
        if collection["status"] != "complete" or metadata.get("model_pilot", {}).get("status") == "partial":
            metadata["status"] = "partial"
        metadata["checksums"] = {p.name: sha256(p.read_bytes()).hexdigest() for p in args.output.iterdir() if p.is_file()}
    except Exception as exc:
        metadata.update(status="failed", error=f"{type(exc).__name__}: {exc}")
    metadata["elapsed_seconds"] = round(time.monotonic() - started, 2)
    (args.output / "summary.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2))
    print(json.dumps(metadata, ensure_ascii=False, indent=2), flush=True)
    return 1 if metadata["status"] == "failed" else 0


if __name__ == "__main__":
    raise SystemExit(main())
