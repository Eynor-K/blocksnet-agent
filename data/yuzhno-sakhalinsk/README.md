# `data/yuzhno-sakhalinsk/` — сценарий «Южно-Сахалинск»

> Финальная интермодальная модель города Южно-Сахалинск (Сахалинская область).
> Структура `raw/build/model/{data,outputs}` по образцу `ekaterinburg` и `gatchina`.

## Что внутри

| Подкаталог | Назначение |
|---|---|
| `raw/` | Сырьё, скачанное напрямую из источников. Сейчас пуст — сырьё уже агрегировано в `build/`. |
| `build/` | Промежуточное: агрегированные слои (boundary, landuse, buildings, services, blocks, дорожные графы) — то, **из чего собирается финальная модель**. |
| `model/` | Готовая модель. |
| `model/data/` | Финальные файлы, которые читает `blocksnet-agent` через `DATA_DIR=...`. |
| `model/outputs/` | Runtime-артефакты прогонов (CSV результатов, карты). НЕ идут в релиз. |

## Краткая сводка по сценарию

- **Кварталы**: 1529 блоков в EPSG:32654 (UTM 54N) — 1541 исходных минус 12 пустых MultiPolygon (артефакт мастер-плана).
  - Источник: `build/blocks.gpkg` (обновлённая геометрия, мастер-план с МП-зонами СТК Горный воздух, АЭРО Сити, Северная долина, Реновация северной ПРОМ зоны, Технопарк, Уюн, Агропарк, Реновация, Спортивные объекты ПАО Газпром, Логистический центр, Научно-образовательный центр, Район 4.0).
  - Прежняя версия: 903 блока (без мастер-плана).
- **Население**: 186 684 (агрегировано по 28 688 зданиям OSM).
- **Land use**: распределение по ПЗЗ (`build/landuse.geojson`, 832 полигона) → spatial join по максимальному пересечению → `LandUse.<X>`:
  - RESIDENTIAL: 401 (26%)
  - AGRICULTURE: 312 (20%)
  - RECREATION: 296 (19%)
  - BUSINESS: 196 (13%)
  - INDUSTRIAL: 153 (10%)
  - TRANSPORT: 118 (8%)
  - SPECIAL: 65 (4%) — включает 12 блоков без ПЗЗ-покрытия, отнесённых к SPECIAL.
- **POI**: 43 сервиса (bakery, bank, bar, …, university), каждый со своими `count_<slug>` / `capacity_<slug>` колонками в `model/data/blocks_with_services.gpkg`.
- **OD-матрица**: полная интермодальная (drive + PT + walk) — 1529×1529 Sparse[float32, inf] (`model/data/acc_mx.pickle`), median 64.5 мин, max 401.6 мин, 19.3% пар недостижимы.

## Как запустить

```bash
DATA_DIR=data/yuzhno-sakhalinsk/model/data OUTPUT_DIR=data/yuzhno-sakhalinsk/model/outputs \
  .venv/bin/python -m blocksnet_agent
# load_blocks, load_accessibility_matrix, compute_service_provision, ...
```

## Источник данных

- Функциональные зоны ПЗЗ: `data/yuzhno-sakhalinsk/build/landuse.geojson` (832 полигона, шифры Ж1/ОД1/…)
- Здания OSM: `data/yuzhno-sakhalinsk/build/buildings.gpkg` (28 688 зданий, агрегировано в `population` по блокам).
- POI по сервисам OSM: `data/yuzhno-sakhalinsk/build/services/*.geojson` (43 файла).
- Boundary: `data/yuzhno-sakhalinsk/build/boundaries.gpkg` (WGS84, 1 мультиполигон).
- Дорожная сеть OSM: `data/yuzhno-sakhalinsk/build/roads.geojson` (используется только как сырьё; рабочий граф собирается Overpass+iduedu в `graph_*.urbangraph`).
- Дорожные графы: `data/yuzhno-sakhalinsk/build/graph_{drive,intermodal,full_intermodal}.urbangraph` (iduedu 2.2.0).

## Версионирование и совместимость

- **Blocks contract** (`blocksnet-agent` 1.0.0a9+): `land_use`, `population`, `site_area`, `count_*`, `capacity_*`, `geometry`, `block_id` (0..1540). ✓ совместимо.
- **iduedu**: 2.2.0.
- **CRS блоков**: EPSG:32654 (UTM 54N).
- **CRS графа**: WGS84 (iduedu по умолчанию). Перепроецируется в коде.

## Совместимость с инструментами

| Инструмент | Работает? | Примечание |
|---|---|---|
| `load_blocks` | ✅ | CRS EPSG:32654, `land_use` в формате `LandUse.RESIDENTIAL` (нормализуется через `_parse_land_use`) |
| `load_accessibility_matrix` | ✅ | 1529×1529 Sparse[float32, inf] |
| `list_service_types`, `list_key_services` | ✅ | 43 `capacity_*` колонки; 43 POI в `services/` |
| `compute_service_provision`, `compute_scenario_provision` | ✅ | требует `acc_mx.pickle` |
| `recommend_blocks_for_services` | ✅ | |
| `compute_road_congestion` | ❌ | нет `graph_drive.graphml` + `blocks_to_nodes.pickle` + `nodes_to_nodes.pickle` (графы в `build/` в формате `.urbangraph`) |

## Известные артефакты

- **`block_id` присутствует** в `model/data/blocks_with_services.gpkg` (первая колонка, int64, 0..1528) — совпадает с индексом `acc_mx.pickle`.
- **MP (мастер-план)** — 161 блок из 1529 (10.5%) принадлежит одной из 13 МП-зон (СТК Горный воздух, АЭРО Сити, Северная долина, и т.д.). Поле `MP` сохранено в `blocks_with_services.gpkg` для downstream-сценариев.
- **12 пустых MultiPolygon-блоков** (block_id 275, 338, 346, 436-440, 452, 484-486) — артефакт исходной геометрии мастер-плана. Не имеют ни площади, ни centroid, не могут быть привязаны к графу. Исключены из модели.
- **population match с прежней версией**: 186 684 — идентично прежней модели с 903 блоками, что подтверждает полноту агрегации зданий.

## Воспроизводство

- `scripts/build_yuzhno_sakhalinsk_blocks_with_services.py` — spatial join ПЗЗ + агрегация зданий + POI → `blocks_with_services.gpkg`.
- `scripts/build_yuzhno_sakhalinsk_full_intermodal_matrix.py` — Overpass + iduedu → графики + `acc_mx.pickle` (идемпотентен: кэширует `.urbangraph`).

## Контрольные суммы

| Файл | SHA256 |
|---|---|
| `yuzhno-sakhalinsk-data.zip` | `см. data/manifest.json` |
| `build/blocks.gpkg` | `3bc055cfbe6e90053088463214740d2a75f36d26c64f2c209a26b9a60367efe9` |
