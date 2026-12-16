"""Conservative preparation of service candidates with separate audit records."""
from __future__ import annotations

from collections import Counter
from hashlib import sha256
import json

import geopandas as gpd
import numpy as np
import shapely

from . import SCHEMA_VERSION
from .registry import REGISTRY_VERSION, classify, service_registry
from .schemas import (INTEGER_FIELDS, STRING_FIELDS, SERVICE_FIELDS, boolean_value,
                      integer_value, missing, text_value, typed_frame)

MAX_FEATURES = 20000


def _hash(value):
    return sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, default=str).encode()).hexdigest()[:24]


def _json_value(value):
    if missing(value):
        return None
    return json.loads(json.dumps(value, default=str, ensure_ascii=False))


def _source_key(index, props):
    if not missing(props.get("osmid")) and not missing(props.get("element_type")):
        return f"{props['element_type']}/{props['osmid']}"
    if isinstance(index, tuple) and len(index) == 2 and index[0] in ("node", "way", "relation"):
        return f"{index[0]}/{index[1]}"
    return props.get("_source_feature_id")


def _value(props, *names):
    for name in names:
        value = props.get(name)
        if not missing(value) and value != "":
            return value
    return None


def _address(props):
    address = _value(props, "address", "addr:full")
    if address is not None:
        return text_value(address)
    return text_value(" ".join(str(props[k]) for k in ("addr:street", "addr:housenumber")
                               if not missing(props.get(k))))


def _same_object(left, right):
    if left["service_type"] != right["service_type"] or left["object_role"] != right["object_role"]:
        return False
    # Different names, addresses or organizations are explicit contradictions.
    for field in ("name", "address", "organization_id"):
        a, b = left[field], right[field]
        if a and b and a.casefold() != b.casefold():
            return False
    # A name alone is only accepted for a one-to-one spatial candidate below.
    return bool(left["name"] and right["name"] and left["name"].casefold() == right["name"].casefold())


def _merge_conflicts(left, right):
    return [field for field in SERVICE_FIELDS if field not in ("geometry", "service_id")
            and left[field] is not None and right[field] is not None and left[field] != right[field]]


def prepare_services(layer: gpd.GeoDataFrame, profile="core", service_type: str | None = None,
                     repair_invalid=False) -> tuple[gpd.GeoDataFrame, dict]:
    """Normalize candidates, merge unambiguous representations, then make points.

    This stage does not certify source capacities or normative eligibility.
    A partial result is inspectable but must not be used as a validated model.
    """
    registry = service_registry(profile)
    if service_type is not None and service_type not in registry:
        raise ValueError("service_type is outside the selected profile")
    if not isinstance(layer, gpd.GeoDataFrame):
        raise ValueError("source must be a GeoDataFrame")
    if layer.crs is None:
        raise ValueError("source CRS is missing")
    if len(layer) > MAX_FEATURES:
        raise ValueError(f"synchronous preparation is limited to {MAX_FEATURES} features")
    # Estimate projection only after invalid/empty source geometries have been
    # reported. A wholly empty geographic source still needs a useful report.
    crs = layer.crs
    original = layer.copy()
    events, sources, records = [], {}, []
    seen = {}
    for index, row in original.iterrows():
        geom = row[original.geometry.name]
        props = {k: _json_value(v) for k, v in row.items() if k != original.geometry.name}
        source = _source_key(index, props)
        rid = _hash([source, props, None if geom is None else shapely.normalize(geom).wkb_hex])
        sources[rid] = {"source_key": source, "properties": props,
                        "geometry_wkt": None if geom is None else geom.wkt}
        def issue(code, **details):
            events.append({"code": code, "record_ids": [rid], **details})
        if geom is None or geom.is_empty:
            issue("missing_geometry" if geom is None else "empty_geometry")
            continue
        if not np.isfinite(shapely.get_coordinates(geom)).all():
            issue("nonfinite_geometry")
            continue
        if not geom.is_valid:
            if not repair_invalid:
                issue("invalid_geometry")
                continue
            fixed = shapely.make_valid(geom)
            if (fixed.geom_type not in ("Polygon", "MultiPolygon") or not fixed.is_valid
                    or fixed.is_empty or geom.area <= 0
                    or abs(fixed.area - geom.area) / geom.area > .01):
                issue("repair_requires_review")
                continue
            geom = fixed
            issue("geometry_repaired")
        if geom.geom_type not in ("Point", "Polygon", "MultiPolygon"):
            issue("unsupported_geometry", geometry_type=geom.geom_type)
            continue
        if geom.geom_type != "Point" and geom.area <= 0:
            issue("zero_area")
            continue
        kinds = [service_type] if service_type else classify(props, profile)
        if len(kinds) != 1:
            issue("unknown_category" if not kinds else "ambiguous_category", candidates=kinds)
            continue
        kind = kinds[0]
        record = dict.fromkeys(SERVICE_FIELDS)
        record.update(service_type=kind, geometry=geom)
        field_errors = []
        for field in STRING_FIELDS:
            if field in ("service_type", "service_id"):
                continue
            try:
                record[field] = _address(props) if field == "address" else text_value(props.get(field))
            except ValueError as exc:
                field_errors.append(field)
                issue("invalid_attribute", field=field, error=str(exc))
        record["object_role"] = record["object_role"] or (
            "entrance" if props.get("railway") == "subway_entrance" else "station" if kind == "subway" else "facility")
        for field in INTEGER_FIELDS:
            try:
                record[field] = integer_value(props.get(field))
            except ValueError as exc:
                field_errors.append(field)
                issue("invalid_attribute", field=field, error=str(exc))
        try:
            record["is_children"] = boolean_value(props.get("is_children"))
        except ValueError as exc:
            field_errors.append("is_children")
            issue("invalid_attribute", field="is_children", error=str(exc))
        for field, allowed in (("normative_scope", {"local_normative", "specialized", "commercial", "citywide_federal"}),
                               ("ownership", {"public", "private", "other"}),
                               ("object_role", {"facility", "building", "station", "entrance"})):
            if record[field] is not None and record[field] not in allowed:
                field_errors.append(field)
                issue("invalid_attribute", field=field, error="unknown enum value")
        spec = registry[kind]
        if ((record["capacity"] is not None and record["capacity_unit"] is None)
                or (record["capacity_unit"] is not None and record["capacity_unit"] != spec.capacity_unit)):
            field_errors.append("capacity_unit")
            issue("capacity_unit_requires_review", expected=spec.capacity_unit)
        if field_errors:
            # Do not erase invalid values and silently publish a successful row.
            continue
        existing_id = props.get("service_id")
        identity = source or [kind, record["name"], record["address"], record["organization_id"],
                              record["object_role"], shapely.normalize(geom).wkb_hex]
        try:
            record["service_id"] = text_value(existing_id) if existing_id is not None else "svc_" + _hash([kind, identity])
        except ValueError as exc:
            issue("invalid_attribute", field="service_id", error=str(exc))
            continue
        if not record["service_id"]:
            record["service_id"] = "svc_" + _hash([kind, identity])
        signature = _hash({k: (shapely.normalize(v).wkb_hex if k == "geometry" else v)
                           for k, v in record.items() if k != "service_id"})
        if signature in seen:
            target = seen[signature]
            target["sources"].append(rid)
            target["record"]["service_id"] = min(target["record"]["service_id"], record["service_id"])
            issue("duplicate_removed", retained_record_id=target["sources"][0])
            continue
        item = {"record": record, "sources": [rid]}
        seen[signature] = item
        records.append(item)

    # Different representations with the same claimed ID need review, not a
    # random first row. Never emit duplicate subject identifiers.
    id_counts = Counter(item["record"]["service_id"] for item in records)
    kept = []
    for item in records:
        if id_counts[item["record"]["service_id"]] > 1:
            events.append({"code": "conflicting_identifier", "record_ids": item["sources"]})
        else:
            kept.append(item)
    records = sorted(kept, key=lambda item: item["record"]["service_id"])
    if records:
        frame = typed_frame([i["record"] for i in records], original.crs)
        crs = frame.crs if frame.crs.is_projected else frame.estimate_utm_crs()
        if crs is None:
            raise ValueError("cannot determine a metric CRS")
        frame = frame.to_crs(crs)
        for item, geom in zip(records, frame.geometry):
            item["record"]["geometry"] = geom
    polygon_indices = [i for i, item in enumerate(records) if item["record"]["geometry"].geom_type != "Point"]
    polygons = gpd.GeoSeries([records[i]["record"]["geometry"] for i in polygon_indices], crs=crs)
    pairs = {}
    reverse = Counter()
    for i, item in enumerate(records):
        r = item["record"]
        if r["geometry"].geom_type != "Point":
            continue
        intersecting = [polygon_indices[int(j)] for j in polygons.sindex.query(r["geometry"], predicate="intersects")]
        candidates = [j for j in intersecting
                      if _same_object(r, records[j]["record"])]
        unknown_identity = [j for j in intersecting
                            if r["service_type"] == records[j]["record"]["service_type"]
                            and r["object_role"] == records[j]["record"]["object_role"]
                            and (not r["name"] or not records[j]["record"]["name"])]
        if unknown_identity:
            events.append({"code": "unresolved_identity", "record_ids": item["sources"],
                           "candidate_service_ids": [records[j]["record"]["service_id"] for j in unknown_identity]})
            # An unidentified representation might refer to the named object;
            # do not merge any of its candidates until it has been reviewed.
            candidates = list(set(candidates + unknown_identity))
        if candidates:
            pairs[i] = candidates
            reverse.update(candidates)
    removed = set()
    for i, candidates in pairs.items():
        if len(candidates) != 1 or reverse[candidates[0]] != 1:
            events.append({"code": "ambiguous_intersection", "record_ids": records[i]["sources"],
                           "candidate_service_ids": [records[j]["record"]["service_id"] for j in candidates]})
            continue
        j = candidates[0]
        point, polygon = records[i], records[j]
        if not _same_object(point["record"], polygon["record"]):
            continue
        conflicts = _merge_conflicts(point["record"], polygon["record"])
        if conflicts:
            events.append({"code": "attribute_conflict", "record_ids": point["sources"] + polygon["sources"], "fields": conflicts})
            continue
        for field in SERVICE_FIELDS:
            if field not in ("geometry", "service_id") and polygon["record"][field] is None:
                polygon["record"][field] = point["record"][field]
        polygon["sources"] = sorted(set(polygon["sources"] + point["sources"]))
        removed.add(i)
        events.append({"code": "point_absorbed", "record_ids": polygon["sources"],
                       "service_id": polygon["record"]["service_id"]})
    final, lineage = [], []
    for i, item in enumerate(records):
        if i in removed:
            continue
        record = item["record"]
        spec = registry[record["service_type"]]
        if spec.geometry == "Polygon" and record["geometry"].geom_type == "Point":
            events.append({"code": "polygon_required", "record_ids": item["sources"]})
            continue
        if spec.geometry == "Point" and record["geometry"].geom_type != "Point":
            record["geometry"] = record["geometry"].representative_point()
        final.append(record)
        lineage.append({"service_id": record["service_id"], "record_ids": sorted(set(item["sources"]))})
    result = typed_frame(final, crs)
    required = result["service_type"].map(lambda kind: registry[kind].capacity_requirement == "required")
    missing_capacity = int((required & result["capacity"].isna()).sum())
    warnings = {"point_absorbed", "duplicate_removed", "geometry_repaired"}
    counts = dict(Counter(e["code"] for e in events))
    has_issues = any(e["code"] not in warnings for e in events)
    report = {"schema_version": SCHEMA_VERSION, "registry_version": REGISTRY_VERSION,
              "profile": profile, "input_features": len(layer), "output_features": len(result),
              "crs": str(result.crs), "event_counts": counts, "missing_required_capacity": missing_capacity,
              "status": "partial" if has_issues or missing_capacity else "ok",
              "provision_ready": False,
              "limitations": ["Candidate preparation only: eligibility and capacity evidence are not verified.",
                              "Geometry repair permits polygonal changes up to 1% source area; other cases require review."],
              "events": events, "sources": sources, "lineage": lineage}
    return result, report


def validate_service_layer(layer, profile="core"):
    """Inspect without mutating the source. All findings remain in a report."""
    _, report = prepare_services(layer, profile)
    return report
