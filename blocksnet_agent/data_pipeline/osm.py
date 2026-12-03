"""Bounded Overpass collection with validated, reusable source snapshots.

OSMnx 2.x is used only to tile polygons and construct geometries. Its HTTP
retry recursion and unchecked Overpass remarks are deliberately bypassed.
"""
from __future__ import annotations

from copy import deepcopy
from datetime import datetime, timezone
from hashlib import sha256
import json
import os
import re
from pathlib import Path
import uuid

import geopandas as gpd
import pandas as pd
import requests
import shapely

from .registry import REGISTRY_VERSION, classify, service_registry


class OSMCollectionError(ValueError):
    """Source completeness cannot be established; never substitute an empty layer."""


def _digest(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def _atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + "." + uuid.uuid4().hex + ".tmp")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _validate_response(response):
    if not isinstance(response, dict) or not isinstance(response.get("elements"), list):
        raise OSMCollectionError("Overpass returned no valid elements list")
    if response.get("remark") or response.get("error"):
        raise OSMCollectionError("incomplete Overpass response: " + str(response.get("remark") or response.get("error")))


def _request(query, endpoint, timeout, checkpoint):
    error = None
    for attempt in range(2):
        checkpoint()
        try:
            response = requests.post(endpoint.rstrip("/") + "/interpreter", data={"data": query},
                                     timeout=(10, timeout + 10), headers={"User-Agent": os.environ.get(
                                         "OSM_USER_AGENT", "BlocksNetMCP/0.2 (+https://github.com/SevenSolarStudio/blocksnet-mcp)")})
            response.raise_for_status()
            try:
                payload = response.json()
            except ValueError as exc:
                detail = " ".join(re.sub(r"<[^>]+>", " ", response.text).split())[:400]
                raise OSMCollectionError(f"Overpass returned non-JSON data (HTTP {response.status_code}): {detail}") from exc
            _validate_response(payload)
            checkpoint()
            return payload
        except (requests.RequestException, ValueError) as exc:
            error = exc
            # Cancellation raised by the caller must propagate immediately.
            checkpoint()
    raise OSMCollectionError(f"Overpass request failed after 2 attempts: {error}") from error


def fetch_osm_features(polygon, tags: dict, checkpoint, cache_dir: Path | None = None,
                       refresh=False) -> tuple[gpd.GeoDataFrame, dict]:
    """Fetch an OR-union of tags and verify every response tile before parsing.

    Cache keys include geometry, filters, endpoint and registry version. A
    cache hit reuses a documented snapshot, not an assertion of live freshness.
    """
    import osmnx as ox
    from osmnx._overpass import _make_overpass_polygon_coord_strs
    from osmnx.features import _create_gdf
    from osmnx._errors import InsufficientResponseError

    if polygon.geom_type not in ("Polygon", "MultiPolygon") or polygon.is_empty or not polygon.is_valid:
        raise ValueError("collection requires a valid WGS84 polygon")
    endpoint = os.environ.get("OSM_OVERPASS_URL", ox.settings.overpass_url)
    timeout = int(os.environ.get("OSM_REQUEST_TIMEOUT", "60"))
    if not 1 <= timeout <= 300:
        raise ValueError("OSM_REQUEST_TIMEOUT must be between 1 and 300 seconds")
    descriptor = {"boundary": shapely.normalize(polygon).wkb_hex, "tags": tags,
                  "endpoint": endpoint, "registry_version": REGISTRY_VERSION, "format_version": 1}
    key = _digest(descriptor)
    path = cache_dir / (key + ".json") if cache_dir is not None else None
    checkpoint()
    snapshot = None
    if path is not None and path.is_file() and not refresh:
        try:
            candidate = json.loads(path.read_text(encoding="utf-8"))
            if (candidate["descriptor"] != descriptor or not candidate["responses"]
                    or _digest(candidate["responses"]) != candidate["response_sha256"]):
                raise ValueError("source checksum or descriptor mismatch")
            for response in candidate["responses"]:
                _validate_response(response)
            snapshot = candidate
        except (ValueError, KeyError, TypeError) as exc:
            raise OSMCollectionError(f"invalid OSM source cache {key}: {exc}") from exc
    cached = snapshot is not None
    if snapshot is None:
        responses = []
        for coordinates in _make_overpass_polygon_coord_strs(polygon):
            selectors = []
            for name, values in sorted(tags.items()):
                for value in values if isinstance(values, list) else [values]:
                    condition = json.dumps(name) if value is True else json.dumps(name) + "=" + json.dumps(value)
                    selectors.append(f'nwr[{condition}](poly:"{coordinates}");')
            query = f'[out:json][timeout:{timeout}];(' + "".join(selectors) + ");out body;>;out skel qt;"
            responses.append(_request(query, endpoint, timeout, checkpoint))
        if not responses:
            raise OSMCollectionError("boundary produced no Overpass query tiles")
        snapshot = {"descriptor": descriptor, "responses": responses,
                    "response_sha256": _digest(responses), "fetched_at": datetime.now(timezone.utc).isoformat()}
        if path is not None:
            _atomic_json(path, snapshot)
    checkpoint()
    try:
        # OSMnx pops tags/geometry fields during parsing: protect the snapshot.
        frame = _create_gdf(deepcopy(snapshot["responses"]), polygon, tags)
    except InsufficientResponseError as exc:
        if not str(exc).startswith("No matching features"):
            raise OSMCollectionError(str(exc)) from exc
        frame = gpd.GeoDataFrame(geometry=[], crs=4326)
    if not frame.empty:
        if not isinstance(frame.index, pd.MultiIndex) or frame.index.nlevels != 2:
            raise OSMCollectionError("OSM geometry parser did not preserve element type and ID")
        frame = frame.copy()
        frame["element_type"] = frame.index.get_level_values(0)
        frame["osmid"] = frame.index.get_level_values(1)
        frame = frame.reset_index(drop=True)
    return frame, {"tags": tags, "status": "empty" if frame.empty else "complete", "features": len(frame),
                   "cache_key": key, "cached": cached, "fetched_at": snapshot["fetched_at"],
                   "response_sha256": snapshot["response_sha256"], "tiles": len(snapshot["responses"])}


def collection_queries(profile="core"):
    """Group filter values by key; exact AND classification is applied locally."""
    grouped = {}
    for spec in service_registry(profile).values():
        for clause in spec.filters:
            for name, value in clause.items():
                grouped.setdefault(name, set()).add(value)
    return [{name: sorted(values)} for name, values in sorted(grouped.items())]


def collect_services(polygon, profile, checkpoint, cache_dir=None, refresh=False):
    frames, queries = [], []
    for tags in collection_queries(profile):
        checkpoint("collect_services_" + next(iter(tags)))
        frame, metadata = fetch_osm_features(polygon, tags,
            lambda: checkpoint("collect_services_" + next(iter(tags))), cache_dir, refresh)
        queries.append(metadata)
        if not frame.empty:
            if frame.crs is None:
                raise OSMCollectionError("OSM source is missing CRS")
            frames.append(frame.to_crs(4326))
    if not frames:
        return gpd.GeoDataFrame(geometry=[], crs=4326), {"profile": profile, "queries": queries,
                                                      "status": "complete", "duplicates_removed": 0}
    source = gpd.GeoDataFrame(pd.concat(frames, ignore_index=True), crs=4326)
    if not {"element_type", "osmid"} <= set(source):
        raise OSMCollectionError("OSM source is missing element keys")
    # Merge complementary tags from independent queries; conflicting snapshots
    # need a new collection instead of arbitrary row ordering.
    rows, duplicates = [], 0
    for (element_type, osmid), group in source.groupby(["element_type", "osmid"], sort=True, dropna=False):
        if pd.isna(element_type) or pd.isna(osmid):
            raise OSMCollectionError("OSM source has a null element key")
        merged = {}
        for column in source.columns:
            values = [v for v in group[column] if v is not None and not (pd.api.types.is_scalar(v) and pd.isna(v))]
            signatures = {shapely.normalize(v).wkb_hex if column == source.geometry.name
                          else json.dumps(v, sort_keys=True, default=str) for v in values}
            if len(signatures) > 1:
                raise OSMCollectionError(f"conflicting OSM snapshots for {element_type}/{osmid}, field {column}")
            merged[column] = values[0] if values else None
        rows.append(merged)
        duplicates += len(group) - 1
    source = gpd.GeoDataFrame(rows, geometry=source.geometry.name, crs=4326)
    matches = source.apply(lambda row: bool(classify(row.drop(labels=source.geometry.name).where(row.notna(), None).to_dict(), profile)), axis=1)
    unmatched = int((~matches).sum())
    source = source.loc[matches].reset_index(drop=True)
    return source, {"profile": profile, "queries": queries, "status": "complete",
                    "duplicates_removed": duplicates, "nonmatching_candidates": unmatched}
