"""Bounded OSM map snapshots for pilots when Overpass is unavailable.

The map API does not ensure complete relation membership or return a way that
crosses the bbox without any node inside. Never certify territorial coverage.
"""
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import time
import xml.etree.ElementTree as ET

import geopandas as gpd
import pandas as pd
import requests
from shapely.geometry import box

from .registry import classify, service_registry

MAP_API = "https://api.openstreetmap.org/api/0.6/map"
MAX_BYTES = 10 * 1024 * 1024


def download_map(bbox, destination):
    west, south, east, north = bbox
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("invalid WGS84 bbox")
    boundary = gpd.GeoSeries([box(*bbox)], crs=4326)
    if boundary.to_crs(boundary.estimate_utm_crs()).area.sum() > 25_000_000:
        raise ValueError("map API pilot is limited to 25 km²")
    destination = Path(destination)
    if destination.exists():
        raise ValueError("snapshot already exists")
    started = time.monotonic()
    with requests.get(MAP_API, params={"bbox": ",".join(map(str, bbox))}, stream=True,
                      headers={"User-Agent": "BlocksNetMCP/0.2 (+https://github.com/SevenSolarStudio/blocksnet-mcp)"},
                      timeout=(5, 20)) as response:
        response.raise_for_status()
        body = bytearray()
        for chunk in response.iter_content(65536):
            body.extend(chunk)
            if len(body) > MAX_BYTES or time.monotonic() - started > 30:
                raise ValueError("map snapshot exceeded size/time limit")
    if b"<!DOCTYPE" in body or b"<!ENTITY" in body or ET.fromstring(body).tag != "osm":
        raise ValueError("expected plain OSM XML without entities")
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(body)
    metadata = {"source": "osm_map_api", "url": MAP_API, "bbox": list(bbox), "live_network": True,
                "fetched_at": datetime.now(timezone.utc).isoformat(), "sha256": sha256(body).hexdigest()}
    destination.with_suffix(".source.json").write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
    return metadata


def read_map(path, polygon, profile="core"):
    import osmnx as ox
    from osmnx._errors import InsufficientResponseError
    service_registry(profile)
    path = Path(path)
    if path.stat().st_size > MAX_BYTES:
        raise ValueError("map snapshot exceeds size limit")
    payload = path.read_bytes()
    if b"<!DOCTYPE" in payload or b"<!ENTITY" in payload:
        raise ValueError("XML entities are not allowed")
    tree = ET.fromstring(payload)
    if tree.tag != "osm":
        raise ValueError("expected OSM XML")
    ids = {kind: {item.attrib["id"] for item in tree.findall(kind)} for kind in ("node", "way", "relation")}
    incomplete_ways = [item.attrib["id"] for item in tree.findall("way")
                       if any(ref.attrib["ref"] not in ids["node"] for ref in item.findall("nd"))]
    if incomplete_ways:
        raise ValueError("OSM snapshot contains ways with missing node references")
    incomplete_relations, parents = set(), {}
    for item in tree.findall("relation"):
        rid = item.attrib["id"]
        for ref in item.findall("member"):
            kind, child = ref.attrib["type"], ref.attrib["ref"]
            if child not in ids.get(kind, set()):
                incomplete_relations.add(rid)
            if kind == "relation":
                parents.setdefault(child, set()).add(rid)
    pending = list(incomplete_relations)
    while pending:
        for parent in parents.get(pending.pop(), set()):
            if parent not in incomplete_relations:
                incomplete_relations.add(parent)
                pending.append(parent)
    incomplete_relations = sorted(incomplete_relations)
    try:
        frame = ox.features_from_xml(path, polygon=polygon)
    except InsufficientResponseError as exc:
        if not str(exc).startswith("No matching features"):
            raise
        frame = gpd.GeoDataFrame(geometry=[], crs=4326)
    if not frame.empty:
        frame = frame.copy()
        frame["element_type"] = frame.index.get_level_values(0)
        frame["osmid"] = frame.index.get_level_values(1)
        frame = frame.reset_index(drop=True)
        # Incomplete relations may have plausible yet truncated polygons.
        frame = frame.loc[~((frame.element_type == "relation") & frame.osmid.astype(str).isin(incomplete_relations))]
        properties = frame.drop(columns=frame.geometry.name)
        matches = properties.apply(lambda row: bool(classify(row.where(row.notna(), None).to_dict(), profile)), axis=1)
        services = frame.loc[matches].copy().reset_index(drop=True)
        roads = frame.loc[frame.get("highway", pd.Series(index=frame.index, dtype=object)).notna()].copy()
    else:
        services, roads = frame.copy(), frame.copy()
    provenance_path = path.with_suffix(".source.json")
    provenance = json.loads(provenance_path.read_text(encoding="utf-8")) if provenance_path.is_file() else {}
    checksum = sha256(payload).hexdigest()
    if provenance and provenance.get("sha256") != checksum:
        raise ValueError("OSM XML provenance checksum mismatch")
    metadata = {"profile": profile, "status": "partial", "source": "osm_xml_map_snapshot", "sha256": checksum,
                "provenance": provenance, "features": len(services), "road_features": len(roads),
                "incomplete_relation_ids": incomplete_relations,
                "limitations": ["Map API bbox does not guarantee complete relations or all crossing ways; coverage is unconfirmed.",
                                "Relations with missing members were excluded before candidate selection."]}
    return services, roads, metadata
