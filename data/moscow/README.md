# `data/moscow/` — сценарий «Москва»

> Этот файл упаковывается в архив `moscow-data.zip` (см. `data/manifest.json`).
> Контрольные суммы и размер пересчитываются скриптом `scripts/package_data.py`.

> ⚠️ **Релизный архив ≠ содержимое этого каталога.** В репозитории лежит ~4.1 ГБ
> рабочих артефактов пайплайна (`model.pickle`, `t_zones*.gpkg`, `graph_*.pickle`,
> `result_*.geojson`, `*.parquet`, `building_population_2022.gpkg`). В архив
> входит только runtime-набор (~1.3 ГБ), перечисленный ниже.

## Что внутри архива

| Файл / каталог | Размер | Назначение |
|---|---|---|
| `data/blocks_with_services.gpkg` | 22 МБ | Кварталы (23 926) + population + land_use + `count_<service>` + `capacity_<service>` для 43 сервисов. Capacity — точная сумма исходной per-POI capacity. |
| `data/acc_mx.pickle` | 1.1 ГБ | Матрица доступности 23 926×23 926, float16, индекс = `id` квартала |
| `data/service_type.json` | 67 КБ | Каталог нормативов сервисов (98 записей, как в СПб) |
| `data/services/*.geojson` | ~60 файлов, 137 МБ | POI по сервисам |

## Совместимость с инструментами

| Инструмент | Работает? | Примечание |
|---|---|---|
| `load_blocks` | ✅ | CRS EPSG:32637; `land_use` — строки (`RESIDENTIAL`, `UNCLASSIFIED`, …), нормализуются через `_parse_land_use` |
| `load_accessibility_matrix` | ⚠️ | Матрица читается, но `ensure_acc_mx` приводит к float64 → **~4.6 ГБ RAM**; нужна машина с ≥8 ГБ свободной памяти |
| `list_service_types`, `list_key_services` | ✅ | 43 `capacity_*` колонок; `brewery`, `oil_refinery`, `woodworking_plant` отсутствуют в каталоге нормативов |
| `compute_service_provision`, `compute_scenario_provision` | ✅ для 40 нормируемых сервисов | Работают только для сервисов, присутствующих в `capacity_*`; `school` отсутствует в исходном Moscow `services_gdf.parquet` |
| `recommend_blocks_for_services` | ✅ | В пределах доступных `capacity_*` сервисов |
| `compute_road_congestion` | ❌ | `graph_drive.pickle` — не graphml; нет `blocks_to_nodes.pickle` / `nodes_to_nodes.pickle` |

## Как запустить

```bash
DATA_DIR=data/moscow/model/data python -m blocksnet_agent
```

## Ограничения provision

- В исходном `services_gdf.parquet` есть 43 типа с численной per-POI `capacity`; она
  **детерминированно агрегирована** как `sum(capacity)` по `block_id × service_type`.
- `school` в исходной московской выгрузке отсутствует, поэтому `capacity_school` намеренно
  не создаётся. Capacity нельзя подменять `count × const`: это изменило бы смысл входных
  данных. Для школ нужен отдельный первичный слой POI с capacity.
- `brewery`, `oil_refinery`, `woodworking_plant` есть в данных, но отсутствуют
  в каталоге нормативов `service_type.json`; они доступны как capacity, но не для
  нормированного provision.

Для road_congestion: MCP-tool `prepare_road_congestion_inputs` (Overpass через
`blocksnet.relations.get_accessibility_graph`) — на Москве тяжёлый, считать
по районам.

## Известные ограничения

- Сырые выгрузки POI содержали дубли имён с пробелом (`food_industry .geojson`,
  `chemical .geojson`) — такие файлы исключаются из архива (см. `EXCLUDE_GLOBS`
  в `scripts/package_data.py`), в репозитории остаются.
- `brewery`, `oil_refinery`, `woodworking_plant` есть в данных, но отсутствуют
  в каталоге нормативов `service_type.json`.

## Контрольные суммы

| Файл | SHA256 |
|---|---|
| `moscow-data.zip` | `см. data/manifest.json` |
