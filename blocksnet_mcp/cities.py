"""Materialize missing city models without overwriting existing data."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import shutil
import tempfile
import threading
import uuid
import urllib.request
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from blocksnet_agent.context import _safe_data_dir, _validate_scenario_id, model_data_dir


def _write_json(path: Path, value: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    temp.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def model_info(data_dir: Path, scenario_id: str) -> dict | None:
    _validate_scenario_id(scenario_id)
    model = model_data_dir(_safe_data_dir(scenario_id, data_dir))
    if model is None:
        return None
    import geopandas as gpd
    sample = gpd.read_file(model / "blocks_with_services.gpkg")
    if (sample.empty or sample.crs is None or sample.geometry.isna().any()
            or sample.geometry.is_empty.any() or not sample.geometry.is_valid.all()
            or not sample.geometry.geom_type.isin(["Polygon", "MultiPolygon"]).all()):
        raise ValueError("existing city model has no valid blocks or CRS")
    if "block_id" in sample and (sample["block_id"].isna().any() or not sample["block_id"].is_unique):
        raise ValueError("existing city model has invalid block_id")
    metadata_path = model.parent / "metadata.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.is_file() else {}
    return {"scenario_id": scenario_id, "data_dir": str(model), "source": metadata.get("source", "existing"),
            "osm_relation_id": metadata.get("osm_relation_id"),
            "capabilities": {"blocks": True, "accessibility": (model / "acc_mx.pickle").is_file(),
                             "population": "population" in sample and bool(sample["population"].notna().all()),
                             "service_capacity": (metadata.get("valid_until", "") >= datetime.now(timezone.utc).date().isoformat()
                                                  and any(item.get("provision_ready", False) for item in metadata.get("services", {}).values())
                                                  if metadata.get("source") == "service_pipeline" else
                                                  any(c.startswith("capacity_") and sample[c].notna().all() for c in sample.columns))},
            "metadata": metadata}


def _check_identity(info: dict, relation_id: int) -> None:
    if info.get("osm_relation_id") not in (None, relation_id):
        raise ValueError("scenario_id already belongs to a different OSM relation")


def _checkpoint(job: Path, stage: str) -> None:
    state = json.loads(job.read_text(encoding="utf-8"))
    if job.with_suffix(".cancel").exists():
        raise InterruptedError("preparation cancelled")
    state.update(status="running", stage=stage, updated_at=datetime.now(timezone.utc).isoformat())
    _write_json(job, state)


def _download_and_build(relation_id: int, target: Path, checkpoint, calculate_accessibility: bool = False,
                        service_profile: str = "core", refresh_osm: bool = False,
                        cache_dir: Path | None = None) -> dict:
    """Download OSM geometry and cut blocks using the BlocksNet enclosure method."""
    import geopandas as gpd
    import osmnx as ox
    import pandas as pd
    from shapely.ops import polygonize
    from blocksnet_agent.data_pipeline.osm import collect_services, fetch_osm_features
    from blocksnet_agent.data_pipeline.preparation import prepare_services
    from blocksnet_agent.data_pipeline.registry import REGISTRY_VERSION, service_registry
    from blocksnet_agent.data_pipeline import SCHEMA_VERSION

    registry = service_registry(service_profile)

    # OSMnx uses process-wide settings, so configure them consistently from the
    # server environment rather than modifying them per user request.
    ox.settings.requests_timeout = int(os.environ.get("OSM_REQUEST_TIMEOUT", "60"))
    if os.environ.get("OSM_OVERPASS_URL"):
        ox.settings.overpass_url = os.environ["OSM_OVERPASS_URL"]

    checkpoint("boundary")
    boundary = ox.geocode_to_gdf(f"R{relation_id}", by_osmid=True).to_crs(4326)
    polygon = boundary.geometry.union_all()
    if polygon.is_empty or polygon.geom_type not in ("Polygon", "MultiPolygon") or not polygon.is_valid:
        raise ValueError("OSM relation does not resolve to a valid polygon")
    projected = boundary.to_crs(boundary.estimate_utm_crs())
    if projected.geometry.area.sum() > 2_500_000_000:
        raise ValueError("city boundary exceeds the 2500 km² preparation limit")

    checkpoint("roads")
    graph = ox.graph_from_polygon(polygon, network_type="all", simplify=True)
    _, edges = ox.graph_to_gdfs(graph)
    lines = edges[["geometry"]].to_crs(projected.crs)
    if lines.empty:
        raise ValueError("OSM contains no road network in the selected boundary")

    checkpoint("collect_buildings")
    buildings, building_collection = fetch_osm_features(polygon, {"building": True},
        lambda: checkpoint("collect_buildings"), cache_dir, refresh_osm)
    services, service_collection = collect_services(polygon, service_profile, checkpoint, cache_dir, refresh_osm)
    checkpoint("normalize_services")
    prepared, service_report = prepare_services(services.to_crs(projected.crs), profile=service_profile)
    service_report["collection"] = service_collection
    checkpoint("blocks")
    # BlocksNet's cut_urban_blocks imports its optional torch classifier even
    # when no classifier is requested. Reproduce its enclosure operation here
    # without requiring a multi-gigabyte ML runtime for basic OSM preparation.
    barriers = gpd.GeoSeries(pd.concat([lines.geometry, projected.boundary]), crs=projected.crs)
    polygons = list(polygonize(barriers.union_all()))
    territory = projected.geometry.union_all()
    polygons = [part for part in polygons if territory.covers(part.representative_point())]
    blocks = gpd.GeoDataFrame(geometry=polygons, crs=projected.crs)
    blocks = blocks[blocks.geometry.notna() & ~blocks.geometry.is_empty].reset_index(drop=True)
    if blocks.empty or not blocks.geometry.is_valid.all():
        raise ValueError("BlocksNet did not produce valid blocks")
    blocks["block_id"] = blocks.index
    blocks["site_area"] = blocks.geometry.area

    # Count each prepared object once, including points on block boundaries.
    # A count does not certify normative eligibility or physical capacity.
    checkpoint("attribute_services")
    assignments = []
    block_lookup = blocks[["block_id", "geometry"]]
    for row in prepared.itertuples(index=False):
        point = row.geometry if row.geometry.geom_type == "Point" else row.geometry.representative_point()
        hits = block_lookup.sindex.query(point, predicate="intersects")
        choices = sorted(int(blocks.iloc[int(i)]["block_id"]) for i in hits)
        if not choices:
            service_report["events"].append({"code": "outside_blocks", "service_id": row.service_id})
            continue
        if len(choices) > 1:
            service_report["events"].append({"code": "block_boundary_assignment", "service_id": row.service_id,
                                             "candidates": choices, "selected": choices[0]})
        assignments.append({"service_id": row.service_id, "service_type": row.service_type, "block_id": choices[0]})
    for name in registry:
        count = pd.Series([a["block_id"] for a in assignments if a["service_type"] == name], dtype="int64").value_counts()
        blocks["count_" + name] = blocks["block_id"].map(count).fillna(0).astype("int64")
    # A rejected or unresolved representation can hide/double a physical
    # facility. Its category's count is unknown, rather than a plausible zero.
    from blocksnet_agent.data_pipeline.registry import classify
    from blocksnet_agent.data_pipeline.schemas import missing
    incomplete_counts = set()
    nonblocking = {"point_absorbed", "duplicate_removed", "geometry_repaired", "block_boundary_assignment"}
    by_id = {row.service_id: row.service_type for row in prepared.itertuples(index=False)}
    for event in service_report["events"]:
        if event["code"] in nonblocking:
            continue
        if event.get("service_id") in by_id:
            incomplete_counts.add(by_id[event["service_id"]])
        for source_id in event.get("record_ids", []):
            properties = service_report["sources"][source_id]["properties"]
            properties = {key: None if missing(value) else value for key, value in properties.items()}
            incomplete_counts.update(classify(properties, service_profile))
    for name in incomplete_counts:
        blocks["count_" + name] = pd.Series(pd.NA, index=blocks.index, dtype="Int64")
    from collections import Counter
    service_report["assignments"] = assignments
    service_report["event_counts"] = dict(Counter(e["code"] for e in service_report["events"]))
    if service_report["event_counts"].get("outside_blocks"):
        service_report["status"] = "partial"
    service_report["assigned_features"] = len(assignments)
    service_report["incomplete_count_categories"] = sorted(incomplete_counts)

    data = target / "data"
    raw = target / "raw"
    data.mkdir(parents=True)
    raw.mkdir()
    audit = target / "audit"
    audit.mkdir()
    blocks.to_file(data / "blocks_with_services.gpkg", driver="GPKG", index=False)
    prepared.to_file(data / "services.gpkg", layer="services", driver="GPKG", index=False)
    _write_json(audit / "service_preparation.json", service_report)
    _write_json(audit / "collection.json", {"buildings": building_collection, "services": service_collection})
    ox.save_graphml(graph, data / "graph_all.graphml")
    if calculate_accessibility:
        import networkx as nx
        import numpy as np
        if len(blocks) > 2000:
            raise ValueError("walking matrix is limited to 2000 blocks; prepare a smaller area")
        checkpoint("walking_accessibility")
        walk = ox.graph_from_polygon(polygon, network_type="walk", simplify=True)
        walk = ox.project_graph(walk, to_crs=projected.crs)
        for _, _, edge in walk.edges(data=True):
            edge["time_min"] = float(edge["length"]) / 80.0
        points = blocks.geometry.representative_point()
        nearest = ox.distance.nearest_nodes(walk, points.x.to_numpy(), points.y.to_numpy())
        matrix = np.full((len(blocks), len(blocks)), np.inf, dtype="float32")
        for i, origin in enumerate(nearest):
            if i % 25 == 0:
                checkpoint("walking_accessibility")
            distances = nx.single_source_dijkstra_path_length(walk, origin, weight="time_min")
            matrix[i, :] = [distances.get(node, np.inf) for node in nearest]
        pd.DataFrame(matrix, index=blocks["block_id"], columns=blocks["block_id"]).to_pickle(data / "acc_mx.pickle")
        ox.save_graphml(walk, data / "graph_walk.graphml")
    # GeoJSON output preserves OSM tags as JSON-compatible strings when needed.
    for name, layer in (("boundary", boundary), ("roads", lines), ("buildings", buildings), ("services", services)):
        (raw / f"{name}.geojson").write_text(layer.to_crs(4326).to_json(default=str, drop_id=True), encoding="utf-8")
    checkpoint("validate_services")
    restored = gpd.read_file(data / "services.gpkg")
    if (len(restored) != len(prepared) or restored.crs != prepared.crs
            or not restored["service_id"].is_unique or restored.geometry.isna().any()
            or restored.geometry.is_empty.any() or not restored.geometry.is_valid.all()
            or set(restored) != set(prepared)):
        raise ValueError("prepared service export failed validation")
    summary = {key: value for key, value in service_report.items()
               if key not in ("sources", "events", "lineage", "assignments", "collection")}
    return {"source": "OpenStreetMap", "osm_relation_id": relation_id,
            "created_at": datetime.now(timezone.utc).isoformat(), "crs": str(blocks.crs),
            "block_count": len(blocks), "building_count": len(buildings), "service_count": len(services),
            "schema_version": SCHEMA_VERSION, "registry_version": REGISTRY_VERSION,
            "service_profile": service_profile, "prepared_service_count": len(prepared),
            "service_preparation": summary, "collection": {"buildings": building_collection, "services": service_collection},
            "artifacts": {"services": "data/services.gpkg", "raw_services": "raw/services.geojson",
                          "service_report": "audit/service_preparation.json"},
            "accessibility_method": "walk network, 4.8 km/h; nearest graph node, without access legs" if calculate_accessibility else None,
            "limitations": ["OSM geometries only; population and service capacities are not estimated.",
                            "Block boundaries are cut from the OSM road network and may require review."]}


def _restore_archive(data_dir: Path, scenario_id: str, work: Path, checkpoint,
                      service_profile: str | None = None, relation_id: int | None = None) -> bool:
    manifest = data_dir / "manifest.json"
    if not manifest.is_file():
        return False
    entry = json.loads(manifest.read_text(encoding="utf-8")).get("scenarios", {}).get(scenario_id)
    if not entry:
        return False
    name = entry.get("archive", "")
    if not name or Path(name).name != name:
        raise ValueError("invalid archive name in city manifest")
    archive = next((p for p in (data_dir / "_releases" / name, data_dir / "_cache" / name) if p.is_file()), None)
    if archive is None:
        url = entry.get("release_url")
        if not isinstance(url, str) or not url.startswith("https://"):
            raise ValueError("existing city is registered but its archive is unavailable")
        archive = work / name
        with urllib.request.urlopen(url, timeout=60) as response, archive.open("wb") as out:
            shutil.copyfileobj(response, out)
    digest = hashlib.sha256()
    with archive.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    if digest.hexdigest() != entry.get("sha256"):
        raise ValueError("existing city archive failed SHA256 verification")
    unpack = work / "release"
    unpack.mkdir()
    with zipfile.ZipFile(archive) as zipped:
        declared = entry.get("size_uncompressed_bytes", 0)
        if sum(info.file_size for info in zipped.infolist()) > max(int(declared or 0), 10_000_000_000):
            raise ValueError("city archive exceeds the uncompressed size limit")
        for info in zipped.infolist():
            member = Path(info.filename)
            if member.is_absolute() or ".." in member.parts or (info.external_attr >> 16) & 0o170000 == 0o120000:
                raise ValueError("unsafe path in city archive")
            if not member.parts or member.parts[0] != scenario_id:
                raise ValueError("archive contains an unexpected top-level directory")
        zipped.extractall(unpack)
    restored = unpack / scenario_id
    if model_data_dir(restored) is None:
        raise ValueError("city archive has no model blocks")
    restored_info = model_info(unpack, scenario_id)
    if relation_id is not None:
        _check_identity(restored_info, relation_id)
    if service_profile is not None:
        _check_profile(restored_info, service_profile)
    checkpoint("publishing_archive")
    scenario = _safe_data_dir(scenario_id, data_dir)
    scenario.mkdir(parents=True, exist_ok=True)
    destination = scenario / "release_model"
    if destination.exists():
        raise FileExistsError("release_model already exists; refusing to overwrite it")
    os.rename(restored, destination)
    return True


def _run_job(data_dir: Path, job: Path, scenario_id: str, relation_id: int, calculate_accessibility: bool,
             service_profile: str = "core", refresh_osm: bool = False) -> None:
    work = None
    try:
        lock_path = data_dir / ".city-locks" / (scenario_id + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _checkpoint(job, "checking_existing")
            existing = model_info(data_dir, scenario_id)
            if existing:
                _check_identity(existing, relation_id)
                _check_profile(existing, service_profile)
                result = existing
                reused = True
            else:
                work = Path(tempfile.mkdtemp(prefix=".city-build-", dir=data_dir))
                _checkpoint(job, "checking_archive")
                reused = _restore_archive(data_dir, scenario_id, work, lambda stage: _checkpoint(job, stage),
                                          service_profile, relation_id)
                if not reused:
                    staging = work / "osm_model"
                    metadata = _download_and_build(relation_id, staging, lambda stage: _checkpoint(job, stage),
                        calculate_accessibility, service_profile, refresh_osm, data_dir / ".osm-sources")
                    _write_json(staging / "metadata.json", metadata)
                    _checkpoint(job, "publishing")
                    scenario = _safe_data_dir(scenario_id, data_dir)
                    scenario.mkdir(parents=True, exist_ok=True)
                    destination = scenario / "osm_model"
                    if destination.exists():
                        raise FileExistsError("incomplete osm_model directory exists; refusing to overwrite it")
                    os.rename(staging, destination)
                result = model_info(data_dir, scenario_id)
            state = json.loads(job.read_text(encoding="utf-8"))
            state.update(status="completed", stage="completed", reused=reused, model=result)
            _write_json(job, state)
    except Exception as exc:
        state = json.loads(job.read_text(encoding="utf-8"))
        state.update(status="cancelled" if isinstance(exc, InterruptedError) else "failed", error=str(exc))
        _write_json(job, state)
    finally:
        if work is not None:
            shutil.rmtree(work, ignore_errors=True)


def _check_profile(info: dict, service_profile: str) -> None:
    actual = info.get("metadata", {}).get("service_profile")
    if actual is not None and actual != service_profile:
        raise ValueError(f"existing model uses service profile {actual}; choose another scenario_id for {service_profile}")


def start_city_job(data_dir: Path, output_dir: Path, scenario_id: str, relation_id: int, calculate_accessibility: bool = False,
                    service_profile: str = "core", refresh_osm: bool = False) -> dict:
    from blocksnet_agent.data_pipeline.registry import service_registry
    service_registry(service_profile)
    _validate_scenario_id(scenario_id)
    if isinstance(relation_id, bool) or not isinstance(relation_id, int) or relation_id <= 0:
        raise ValueError("osm_relation_id must be a positive OSM relation ID")
    data_dir.mkdir(parents=True, exist_ok=True)
    existing = model_info(data_dir, scenario_id)
    if existing:
        _check_identity(existing, relation_id)
        _check_profile(existing, service_profile)
        return {"status": "completed", "reused": True, "model": existing}
    job_id = uuid.uuid4().hex
    job = output_dir / ".city-jobs" / (job_id + ".json")
    state = {"job_id": job_id, "scenario_id": scenario_id, "osm_relation_id": relation_id, "owner_pid": os.getpid(),
             "calculate_accessibility": calculate_accessibility, "service_profile": service_profile,
             "refresh_osm": refresh_osm, "status": "queued", "stage": "queued"}
    _write_json(job, state)
    threading.Thread(target=_run_job, args=(data_dir, job, scenario_id, relation_id, calculate_accessibility,
                                           service_profile, refresh_osm), daemon=True).start()
    return state


def city_job(output_dir: Path, job_id: str, cancel: bool = False) -> dict:
    if len(job_id) != 32 or any(c not in "0123456789abcdef" for c in job_id):
        raise ValueError("invalid job id")
    job = output_dir / ".city-jobs" / (job_id + ".json")
    if not job.is_file():
        raise ValueError("job not found")
    state = json.loads(job.read_text(encoding="utf-8"))
    if state["status"] in ("queued", "running") and state.get("owner_pid"):
        try:
            os.kill(state["owner_pid"], 0)
        except ProcessLookupError:
            state.update(status="failed", error="preparation process stopped; retry prepare_city")
            _write_json(job, state)
        except PermissionError:
            pass
    if cancel and state["status"] in ("queued", "running"):
        job.with_suffix(".cancel").touch()
        state["cancellation_requested"] = True
    return state
