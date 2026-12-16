"""Build a harmonized Saint Petersburg Ground-Truth benchmark from verified MO ZIPs.

Reads student/curator-verified municipal district ZIP archives (e.g. from
``P:/AI_asistent/projects/ITMO/blocksnet-data``), normalizes filenames,
categories, types, CRS (EPSG:32636 for SPb), attaches official administrative
districts, flags obvious capacity anomalies, and exports:
  - ``ground_truth.gpkg``: verified services with ``capacity`` + MO/district metadata
  - ``blind_input.gpkg``: strict ``SERVICE_FIELDS`` layer with ``capacity`` stripped
    for blind Track A evaluation
  - ``buildings.gpkg``: merged normalized buildings from all ZIPs
  - ``boundaries.gpkg``: MO boundaries
  - ``summary.json``: counts, coverage, and detected anomalies
"""
from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import re
import unicodedata
import zipfile

import geopandas as gpd
import pandas as pd
import shapely

from blocksnet_agent.data_pipeline.registry import service_registry
from blocksnet_agent.data_pipeline.schemas import SERVICE_FIELDS, boolean_value, integer_value, text_value, typed_frame

# Official mapping of SPb municipal districts (МО) -> administrative districts (районы).
MO_TO_DISTRICT: dict[str, str] = {
    "георгиевский": "Фрунзенский район",
    "купчино": "Фрунзенский район",
    "мо 78": "Центральный район",
    "пискаревка": "Калининский район",
    "ульянка": "Кировский район",
    "адмиралтейский округ": "Адмиралтейский район",
    "васильевский": "Василеостровский район",
    "остров декабристов": "Василеостровский район",
    "звездное": "Московский район",
    "финляндский округ": "Калининский район",
    "шушары": "Пушкинский район",
    "парголово": "Выборгский район",
    "юнтолово": "Приморский район",
}

FILE_STEM_ALIASES: dict[str, str] = {
    "school": "school",
    "kindergarten": "kindergarten",
    "kindergarden": "kindergarten",
    "polyclinic": "polyclinic",
    "clinic": "polyclinic",
    "hospital": "hospital",
    "college": "college",
    "university": "university",
    "stadium": "stadium",
    "parking": "parking",
}

# Coarse plausibility bounds for flagging obvious ground-truth unit errors
# (e.g. attached population 40,000 recorded instead of visits_per_shift).
PLAUSIBLE_CAPACITY_BOUNDS: dict[str, tuple[int, int]] = {
    "kindergarten": (15, 900),
    "school": (50, 3500),
    "polyclinic": (20, 3500),
    "hospital": (20, 4000),
    "college": (50, 8000),
    "university": (100, 50000),
    "stadium": (500, 90000),
    "parking": (5, 5000),
}

SPB_METRIC_CRS = "EPSG:32636"


def _norm_key(value: str) -> str:
    cleaned = unicodedata.normalize("NFKC", value).strip().casefold().replace("ё", "е")
    cleaned = re.sub(r"\bno\.?\s*", "", cleaned)
    cleaned = cleaned.replace("№", "")
    return " ".join(cleaned.split())


def _safe_int(value) -> int | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    if isinstance(value, bool):
        return None
    text = str(value).strip().replace("\u00a0", "").replace(" ", "")
    if not text or text.casefold() in ("null", "none", "nan", "н/д", "n/a"):
        return None
    try:
        if re.fullmatch(r"\d+\.0+", text):
            text = text.split(".", 1)[0]
        return integer_value(text)
    except ValueError:
        return None


def _safe_bool(value) -> bool | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    try:
        return boolean_value(value)
    except ValueError:
        return None


def _extract_address(props: dict) -> str | None:
    for key in ("address", "addr:full"):
        val = text_value(props.get(key)) if isinstance(props.get(key), str) else None
        if val:
            return val
    street = props.get("addr:street") or props.get("A_STRT")
    house = props.get("addr:housenumber") or props.get("A_HSNMBR")
    parts = [str(p).strip() for p in (street, house) if p is not None and str(p).strip()]
    return " ".join(parts) if parts else None


def _extract_storeys(props: dict) -> int | None:
    for key in ("storeys_count", "building:levels", "B_LEVELS", "levels"):
        val = _safe_int(props.get(key))
        if val is not None and 1 <= val <= 100:
            return val
    return None


def _stable_service_id(mo_name: str, service_type: str, name: str | None, geom) -> str:
    payload = [mo_name, service_type, name or "", shapely.normalize(geom).wkb_hex]
    digest = sha256(json.dumps(payload, ensure_ascii=False).encode("utf-8")).hexdigest()[:24]
    return f"svc_{digest}"


def _read_geojson_bytes(raw: bytes) -> gpd.GeoDataFrame:
    gj = json.loads(raw.decode("utf-8-sig"))
    feats = gj.get("features") or []
    if not feats:
        return gpd.GeoDataFrame(geometry=[], crs="EPSG:4326")
    gdf = gpd.GeoDataFrame.from_features(feats, crs="EPSG:4326")
    return gdf


def build_benchmark(source_dir: Path, output_dir: Path) -> dict:
    registry = service_registry("extended")
    zip_files = sorted(source_dir.glob("*.zip"))
    if not zip_files:
        raise FileNotFoundError(f"No ZIP archives found in {source_dir}")

    gt_rows: list[dict] = []
    blind_rows: list[dict] = []
    building_frames: list[gpd.GeoDataFrame] = []
    boundary_rows: list[dict] = []
    anomalies: list[dict] = []

    for zp in zip_files:
        mo_name = zp.stem.strip()
        district = MO_TO_DISTRICT.get(_norm_key(mo_name), f"Неизвестный район ({mo_name})")

        with zipfile.ZipFile(zp) as zf:
            for info in zf.infolist():
                if info.is_dir() or not info.filename.lower().endswith(".geojson"):
                    continue
                stem = Path(info.filename).stem.strip().lower()
                raw = zf.read(info)

                if stem == "boundary":
                    gdf = _read_geojson_bytes(raw).to_crs(SPB_METRIC_CRS)
                    if not gdf.empty:
                        geom = shapely.make_valid(gdf.geometry.union_all())
                        boundary_rows.append({"mo_name": mo_name, "district": district, "geometry": geom})
                    continue

                if stem == "building":
                    gdf = _read_geojson_bytes(raw)
                    if gdf.empty:
                        continue
                    gdf = gdf.to_crs(SPB_METRIC_CRS)
                    b_records = []
                    for _, row in gdf.iterrows():
                        geom = row.geometry
                        if geom is None or geom.is_empty:
                            continue
                        if not geom.is_valid:
                            geom = shapely.make_valid(geom)
                        props = {k: row[k] for k in gdf.columns if k != "geometry"}
                        b_records.append({
                            "mo_name": mo_name,
                            "district": district,
                            "storeys_count": _extract_storeys(props),
                            "is_living": _safe_bool(props.get("is_living")),
                            "address": _extract_address(props),
                            "geom_area": float(geom.area),
                            "geom_perimeter": float(geom.length),
                            "geometry": geom,
                        })
                    if b_records:
                        building_frames.append(gpd.GeoDataFrame(b_records, geometry="geometry", crs=SPB_METRIC_CRS))
                    continue

                if stem not in FILE_STEM_ALIASES:
                    continue
                service_type = FILE_STEM_ALIASES[stem]
                spec = registry[service_type]
                gdf = _read_geojson_bytes(raw)
                if gdf.empty:
                    continue
                gdf = gdf.to_crs(SPB_METRIC_CRS)

                for idx, row in gdf.iterrows():
                    geom = row.geometry
                    if geom is None or geom.is_empty:
                        anomalies.append({"mo_name": mo_name, "service_type": service_type, "reason": "empty_geometry"})
                        continue
                    if not geom.is_valid:
                        geom = shapely.make_valid(geom)
                    if spec.geometry == "Point" and geom.geom_type != "Point":
                        geom = geom.representative_point()
                    elif spec.geometry == "Polygon" and geom.geom_type == "Point":
                        anomalies.append({"mo_name": mo_name, "service_type": service_type, "reason": "point_in_polygon_layer"})
                        continue

                    props = {k: row[k] for k in gdf.columns if k != "geometry"}
                    name = text_value(str(props["name"])) if props.get("name") is not None and not pd.isna(props.get("name")) else None
                    official_name = text_value(str(props["official_name"])) if props.get("official_name") is not None and not pd.isna(props.get("official_name")) else None
                    address = _extract_address(props)
                    cap = _safe_int(props.get("capacity"))
                    is_children = _safe_bool(props.get("is_children"))
                    website = text_value(str(props.get("website") or props.get("contact:website") or "")) if (props.get("website") or props.get("contact:website")) else None
                    sid = _stable_service_id(mo_name, service_type, name, geom)

                    anomaly_flag = None
                    if cap is not None:
                        lo, hi = PLAUSIBLE_CAPACITY_BOUNDS[service_type]
                        if not (lo <= cap <= hi):
                            anomaly_flag = f"capacity_out_of_plausible_range[{lo},{hi}]:{cap}"
                            anomalies.append({
                                "service_id": sid,
                                "mo_name": mo_name,
                                "district": district,
                                "service_type": service_type,
                                "name": name,
                                "capacity": cap,
                                "reason": anomaly_flag,
                            })

                    gt_rows.append({
                        "service_id": sid,
                        "service_type": service_type,
                        "name": name,
                        "official_name": official_name,
                        "address": address,
                        "website": website,
                        "city": "Санкт-Петербург",
                        "district": district,
                        "mo_name": mo_name,
                        "is_children": is_children,
                        "capacity": cap,
                        "capacity_unit": spec.capacity_unit if cap is not None else None,
                        "anomaly_flag": anomaly_flag,
                        "source_file": f"{zp.name}::{info.filename}",
                        "geometry": geom,
                    })

                    blind = dict.fromkeys(SERVICE_FIELDS)
                    blind.update({
                        "service_id": sid,
                        "service_type": service_type,
                        "name": name,
                        "address": address,
                        "object_role": "facility",
                        "is_children": is_children,
                        "geometry": geom,
                    })
                    blind_rows.append(blind)

    # Deduplicate by service_id deterministically if any duplicate geometry+name existed.
    seen_ids: set[str] = set()
    unique_gt, unique_blind = [], []
    for gt_r, bl_r in zip(gt_rows, blind_rows):
        if gt_r["service_id"] in seen_ids:
            continue
        seen_ids.add(gt_r["service_id"])
        unique_gt.append(gt_r)
        unique_blind.append(bl_r)

    output_dir.mkdir(parents=True, exist_ok=True)
    gt_gdf = gpd.GeoDataFrame(unique_gt, geometry="geometry", crs=SPB_METRIC_CRS)
    gt_gdf["capacity"] = gt_gdf["capacity"].astype("Int64")
    gt_gdf["is_children"] = gt_gdf["is_children"].astype("boolean")
    gt_gdf.to_file(output_dir / "ground_truth.gpkg", driver="GPKG", index=False)

    blind_gdf = typed_frame(unique_blind, SPB_METRIC_CRS)
    blind_gdf.to_file(output_dir / "blind_input.gpkg", driver="GPKG", index=False)

    buildings_gdf = pd.concat(building_frames, ignore_index=True) if building_frames else gpd.GeoDataFrame(geometry=[], crs=SPB_METRIC_CRS)
    buildings_gdf = gpd.GeoDataFrame(buildings_gdf, geometry="geometry", crs=SPB_METRIC_CRS)
    if "storeys_count" in buildings_gdf:
        buildings_gdf["storeys_count"] = buildings_gdf["storeys_count"].astype("Int64")
    if "is_living" in buildings_gdf:
        buildings_gdf["is_living"] = buildings_gdf["is_living"].astype("boolean")
    buildings_gdf.to_file(output_dir / "buildings.gpkg", driver="GPKG", index=False)

    if boundary_rows:
        boundaries_gdf = gpd.GeoDataFrame(boundary_rows, geometry="geometry", crs=SPB_METRIC_CRS)
        boundaries_gdf.to_file(output_dir / "boundaries.gpkg", driver="GPKG", index=False)

    by_type = {}
    for stype, group in gt_gdf.groupby("service_type"):
        valid_caps = group[group["capacity"].notna() & group["anomaly_flag"].isna()]["capacity"]
        by_type[str(stype)] = {
            "total": int(len(group)),
            "named": int(group["name"].notna().sum()),
            "with_capacity": int(group["capacity"].notna().sum()),
            "clean_capacity": int(len(valid_caps)),
            "anomalies": int(group["anomaly_flag"].notna().sum()),
            "median_clean_capacity": int(valid_caps.median()) if len(valid_caps) else None,
        }

    summary = {
        "source_dir": str(source_dir),
        "zip_count": len(zip_files),
        "mos": sorted({r["mo_name"] for r in unique_gt}),
        "districts": sorted({r["district"] for r in unique_gt}),
        "total_services": len(unique_gt),
        "total_buildings": len(buildings_gdf),
        "by_service_type": by_type,
        "anomalies": anomalies,
    }
    (output_dir / "summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Build SPb capacity benchmark from verified MO ZIP archives.")
    parser.add_argument("--source", type=Path, default=Path(r"P:\AI_asistent\projects\ITMO\blocksnet-data"))
    parser.add_argument("--output", type=Path, default=Path("outputs/benchmarks/spb_v1"))
    args = parser.parse_args()
    summary = build_benchmark(args.source, args.output)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
