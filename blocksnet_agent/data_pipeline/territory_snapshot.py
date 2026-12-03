"""Migrate a frozen OSM pilot snapshot into the documented territory layout.

Usage: python -m blocksnet_agent.data_pipeline.territory_snapshot SOURCE DESTINATION
This is a collection export, not an analytical model publication.
"""
from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tempfile

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely

from .registry import service_registry
from .schemas import SERVICE_FIELDS, typed_frame


def _hash(path):
    with Path(path).open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def _json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _source_path(root, relative):
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError("snapshot path escapes source directory")
    return path


def verify_snapshot(source):
    """Verify the complete frozen baseline before reading or copying its data."""
    source = Path(source)
    manifest = json.loads((source / "manifest.json").read_text())
    for relative, expected in manifest["files"].items():
        if _hash(_source_path(source, relative)) != expected:
            raise ValueError(f"snapshot checksum mismatch: {relative}")
    return manifest


def _write_layer(frame, path, layer, crs, geometry_type=None):
    if frame.crs is None:
        raise ValueError(f"missing CRS: {layer}")
    frame = frame.to_crs(crs)
    frame = frame[[*frame.columns.drop("geometry"), "geometry"]]
    if frame.geometry.isna().any() or frame.geometry.is_empty.any() or not frame.geometry.is_valid.all():
        raise ValueError(f"invalid or empty geometries: {layer}")
    if not np.isfinite(shapely.get_coordinates(frame.geometry.array)).all():
        raise ValueError(f"nonfinite coordinates: {layer}")
    options = {"geometry_type": geometry_type} if geometry_type else {}
    if geometry_type == "MultiPolygon":
        options["promote_to_multi"] = True
    frame.to_file(path, layer=layer, driver="GPKG", index=False, **options)
    restored = gpd.read_file(path, layer=layer)
    if list(restored) != list(frame) or len(restored) != len(frame) or restored.crs != frame.crs:
        raise ValueError(f"GeoPackage schema roundtrip failed: {layer}")
    for field in frame.columns.drop("geometry"):
        original = frame[field].reset_index(drop=True)
        pd.testing.assert_series_equal(original.isna(), restored[field].isna(), check_names=False)
        present = original.notna()
        pd.testing.assert_series_equal(original[present].astype(object),
                                       restored.loc[present, field].astype(object),
                                       check_dtype=False, check_names=False)
    if not shapely.equals(frame.geometry.array, restored.geometry.array).all():
        raise ValueError(f"GeoPackage geometry roundtrip failed: {layer}")
    return {"features": len(frame), "crs": frame.crs.to_string(), "fields": list(frame.columns),
            "sha256": _hash(path)}


def standardize_snapshot(source, destination):
    """Create a new territory directory atomically; never overwrite a dataset.

    The frozen pilot has piskarevka.gpkg, base_layers.gpkg and manifest.json.
    Original downloads remain byte-identical. Rejected records and source tags
    stay in audit/raw, never in the clean service layers. Missing model inputs
    do not become fabricated empty model files.
    """
    source, destination = Path(source).resolve(), Path(destination).resolve()
    if destination.exists():
        raise FileExistsError(f"destination already exists: {destination}")
    manifest = verify_snapshot(source)
    registry = service_registry(manifest["profile"])
    services = gpd.read_file(source / "piskarevka.gpkg", layer="services")
    if set(services) != set(SERVICE_FIELDS):
        raise ValueError("unexpected service fields; technical data must be separated before export")
    services = typed_frame(services.to_dict("records"), services.crs)
    if services.service_id.isna().any() or not services.service_id.is_unique:
        raise ValueError("service IDs must be non-null and unique")
    if services.service_type.isna().any() or not set(services.service_type).issubset(registry):
        raise ValueError("service category outside pinned registry")
    if not services.crs.is_projected or any(a.unit_name != "metre" for a in services.crs.axis_info):
        raise ValueError("working CRS must use projected metre coordinates")
    destination.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination.name}-", dir=destination.parent))
    try:
        for directory in ("raw/osm", "raw/boundary", "build/services", "audit", "model/data", "model/outputs"):
            (staging / directory).mkdir(parents=True, exist_ok=True)
        for relative in manifest["files"]:
            origin = _source_path(source, relative)
            target = None
            if relative.startswith("raw/") and origin.name not in ("merged.osm", "parseable.osm"):
                target = staging / "raw/osm" / origin.name
            elif relative in ("nominatim.json", "boundary_relation.json", "boundary.geojson"):
                target = staging / "raw/boundary" / relative
            elif relative.startswith("raw_") and relative.endswith(".geojson"):
                target = staging / "raw" / relative
            elif origin.suffix in (".json", ".csv") or relative == "services_review.geojson":
                if relative not in ("services.csv",):
                    target = staging / "audit" / origin.name
            if target:
                shutil.copyfile(origin, target)
        shutil.copyfile(source / "manifest.json", staging / "audit/source_manifest.json")
        layers = {}
        boundary = gpd.read_file(source / "piskarevka.gpkg", layer="boundary")
        layers["build/boundary.gpkg"] = _write_layer(
            boundary, staging / "build/boundary.gpkg", "boundary", services.crs, "MultiPolygon")
        for name in ("buildings", "roads", "railways", "water"):
            frame = gpd.read_file(source / "base_layers.gpkg", layer=name)
            if name == "buildings":
                # These attributes have not been established by the OSM pilot.
                frame["population_balanced"] = pd.Series(pd.NA, index=frame.index, dtype="Int64")
                frame["is_living"] = pd.Series(pd.NA, index=frame.index, dtype="boolean")
            relative = f"build/{name}.gpkg"
            layers[relative] = _write_layer(frame, staging / relative, name, services.crs)
        for slug, spec in registry.items():
            frame = services.loc[services.service_type == slug].copy()
            expected = {"Point"} if spec.geometry == "Point" else {"Polygon", "MultiPolygon"}
            if not set(frame.geom_type).issubset(expected):
                raise ValueError(f"unexpected geometry for {slug}")
            relative = f"build/services/{slug}.gpkg"
            layers[relative] = _write_layer(frame, staging / relative, slug, services.crs,
                                            "Point" if spec.geometry == "Point" else "MultiPolygon")
        metadata = {
            "dataset_id": manifest["dataset_id"], "territory_id": destination.name,
            "scope": manifest["scope"], "schema_version": manifest["schema_version"],
            "registry_version": manifest["registry_version"], "profile": manifest["profile"],
            "crs": services.crs.to_string(), "stage": "prepared_collection", "status": "partial",
            "source_manifest_sha256": _hash(source / "manifest.json"),
            "source_code_commit": manifest.get("code_commit"),
            "reference_used": manifest["reference_used"], "layers": layers,
            "capabilities": {"service_geometry": True, "provision": False, "accessibility": False},
            "missing": ["verified_service_attributes_and_capacity", "normative_catalog_mapping",
                        "blocks", "building_population_and_is_living", "accessibility_matrix"],
        }
        _json(staging / "model/metadata.json", metadata)
        descriptions = {
            "README.md": f"# {manifest['scope']}\n\nСтандартизированный сбор OSM. CRS: {services.crs}.\n\n"
                f"Подготовлено {len(services)} сервисов; категории разложены по {len(registry)} GeoPackage, "
                "включая пустые категории. Пустой слой означает отсутствие принятых кандидатов в этой выгрузке, "
                "а не доказанное отсутствие объектов на территории.\n\n"
                "`raw/` — исходники; `build/` — подготовленные слои; `audit/` — отчёты и технические сведения; "
                "`model/data/` — место для готовой модели; `model/metadata.json` — состав и готовность.\n\n"
                "Это частичный набор для дальнейшей обработки. Вместимости не восполнены, нормативный отбор "
                "не завершён, кварталы и матрица доступности не построены.\n",
            "raw/README.md": "# Исходники\n\nОтветы OSM и исходные GeoJSON сохранены без изменения байтов. "
                "Состав и контрольные суммы исходной выгрузки — в `../audit/source_manifest.json`.\n",
            "build/README.md": "# Подготовленные слои\n\nПо одному GeoPackage на базовый слой и категорию сервиса. "
                "Сервисы содержат только предметные поля схемы версии 1. "
                "Базовые слои сохраняют исходные OSM-атрибуты и требуют дальнейшей нормализации. "
                "`population_balanced` и `is_living` неизвестны и записаны как NULL.\n",
            "audit/README.md": "# Аудит\n\nИсходные свойства, решения подготовки, отклонённые записи, "
                "проверки качества, задачи восполнения и неподтверждённые предложения адресов. "
                "Эти файлы не являются предметными слоями модели.\n",
            "model/README.md": "# Состояние модели\n\n`data/` пуст: готовая модель ещё не построена. "
                "В `metadata.json` перечислены подготовленные слои и недостающие входы. "
                "Наличие выгрузки не означает готовность расчёта обеспеченности.\n",
        }
        for relative, description in descriptions.items():
            (staging / relative).write_text(description)
        _json(staging / "manifest.json", {"format": "territory-collection-v1", "files": {
            str(path.relative_to(staging)): _hash(path)
            for path in sorted(staging.rglob("*")) if path.is_file()}})
        verify_snapshot(source)  # ensure migration did not alter the frozen baseline
        staging.rename(destination)
    except BaseException:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    return metadata


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    result = standardize_snapshot(args.source, args.destination)
    print(json.dumps({"status": result["status"], "layers": len(result["layers"]),
                      "destination": str(args.destination)}, ensure_ascii=False))
