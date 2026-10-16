# `gatchina/` — сценарий «Гатчина» (Ленинградская область)

> Финальная интермодальная модель города Гатчина (517 кварталов, Ленинградская область).
> Совместима с `blocksnet-agent` из коробки: имена файлов соответствуют контракту `data.py`.

## Структура

```
gatchina/
├── README.md                    ← этот файл
├── raw/                         ← сырьё OSM / НСПД / ФГИС ТП (для Гатчины пусто — см. raw/README.md)
├── build/                       ← промежуточные агрегаты
│   ├── README.md
│   ├── boundary.gpkg, buildings.gpkg, landuse.gpkg, roads.gpkg, blocks.gpkg
│   ├── services/*.gpkg          ← 52 POI-файла OSM
│   ├── graph_*.urbangraph       ← drive, walk, PT, intermodal, full_intermodal
│   ├── graphs_summary.json
│   └── scripts/README.md
└── model/                       ← готовая модель
    ├── README.md
    ├── data/                    ← DATA_DIR для запуска
    │   ├── README.md
    │   ├── blocks_with_services.gpkg   ← кварталы 517, 126 колонок
    │   ├── acc_mx.pickle               ← OD 517×517, median 9.1 мин, 0% недостижимых
    │   ├── service_type.json           ← нормативы 98 сервисов
    │   └── land_use_rules.json         ← маппинг ФГИС ТП → LandUse
    └── outputs/                 ← runtime-артефакты (НЕ в релизе)
```

**В архиве** (`<scenario>-data.zip`) — только плоская часть: `README.md` + `model/data/*` (без `raw/`, `build/`, `model/outputs/`). См. `data/README.md` → «Что идёт в архив».

## Состав релиза

| Файл | Размер | Назначение |
|---|---|---|
| `README.md` | — | этот файл |
| `model/data/blocks_with_services.gpkg` | 0.5 МБ | кварталы (517, EPSG:32636) с `land_use`, `population`, `site_area`, 52 `count_*` + 52 `capacity_*` колонками |
| `model/data/acc_mx.pickle` | 2.1 МБ | **Главный артефакт** — OD-матрица доступности 517×517 (Sparse[float32, inf]) по графу drive + PT + walk |
| `model/data/service_type.json` | 72 КБ | каталог нормативов 98 сервисов |
| `model/data/land_use_rules.json` | 1 К | маппинг `TYPE_ZONE_` ФГИС ТП → `LandUse` (для воспроизводства) |

**Итого в релизе: 5 файлов модели + README.md, ~2.7 МБ распакованных.**

## Контракт с `blocksnet-agent`

```bash
DATA_DIR=data/gatchina/model/data python -m blocksnet_agent
#   → load_blocks() / load_accessibility_matrix() / compute_service_provision(...)
```

| Инструмент | Работает? | Источник данных |
|---|---|---|
| `load_blocks` | ✅ | `model/data/blocks_with_services.gpkg` |
| `load_accessibility_matrix` | ✅ | `model/data/acc_mx.pickle` |
| `compute_service_provision` | ✅ | `model/data/blocks_with_services.gpkg` + `model/data/acc_mx.pickle` |
| `compute_scenario_provision` | ✅ | то же |
| `recommend_blocks_for_services` | ✅ | то же |
| `compute_road_congestion` | ❌ | требует `graph_drive.graphml` + `blocks_to_nodes.pickle` + `nodes_to_nodes.pickle` (не входят в релиз) |

Проверка: `ensure_blocks` / `ensure_acc_mx` + `competitive_provision` отрабатывают на школах (12 кварталов, 10 370 мест → обеспеченность 0.93), детсадах (0.84), поликлиниках (0.41), аптеках (1.00).

## Краткая сводка по данным

- **Кварталы**: 517 блоков в EPSG:32636 (UTM 36N).
- **Население**: 91 464 чел. (агрегировано по 7 514 зданиям OSM; жилых кварталов — 300).
- **Land use**: распределение по ФГИС ТП через spatial join по максимальному пересечению:
  - RESIDENTIAL: 278; BUSINESS: 80; RECREATION: 73; TRANSPORT: 47; INDUSTRIAL: 25; SPECIAL: 10; None: 4
- **POI**: 52 сервиса, 910 объектов в кварталах, каждый со своими `count_<slug>` / `capacity_<slug>` колонками в `model/data/blocks_with_services.gpkg`.
- **OD-матрица**: полная интермодальная (drive + PT + walk) — 517×517 Sparse[float32, inf].

## Кварталы: `model/data/blocks_with_services.gpkg`

| Колонки | Что это |
|---|---|
| `block_id`, `src_id`, `mp` | идентификатор, индекс в исходном файле кварталов, значение мастер-плана |
| `land_use` | класс с наибольшей площадью пересечения с ФЗ ФГИС ТП, формат `LandUse.<X>` |
| `residential`…`agriculture`, `share` | доли площади квартала по классам (пересечение / площадь квартала), `share` = максимальная доля |
| `population`, `count`, `is_living`, `number_of_floors`, `footprint_area`, `build_floor_area`, `living_area`, `non_living_area` | суммы по зданиям, чья `representative_point` попала в квартал; `count` — число зданий |
| `site_area` | площадь квартала, м² |
| `capacity_<slug>`, `count_<slug>` | ёмкость и число POI сервиса в квартале (52 сервиса) |

19 кварталов меньше 1000 м² (в т.ч. осколки 2.7 м² и 332 м²: `block_id` 172, 80) оставлены как в исходнике.

### Распределение `land_use`

| LandUse | Кварталов |
|---|---|
| `RESIDENTIAL` | 278 |
| `BUSINESS` | 80 |
| `RECREATION` | 73 |
| `TRANSPORT` | 47 |
| `INDUSTRIAL` | 25 |
| `SPECIAL` | 10 |
| `None` | 4 (кварталы 80, 172, 232, 234 не покрыты ФЗ) |

Маппинг `TYPE_ZONE_` ФГИС ТП → LandUse (полный — в `model/data/land_use_rules.json`): 1, 5 → RESIDENTIAL; 2 → BUSINESS; 3 → INDUSTRIAL; 4 → TRANSPORT; 6 → RECREATION; 0, 7 → SPECIAL. `AGRICULTURE` в ФЗ Гатчины нет.

### Здания и сервисы

- Здания: 7 514 в слое, 7 513 попали в кварталы (1 вне границ).
- Сервисы: 52 файла POI, 910 объектов в кварталах. `capacity_<slug>` = сумма поля `capacity` POI; если оно пусто — ёмкость минимального юнита из `service_type.json` на каждый POI.
- Сервисов нет в каталоге нормативов `service_type.json`: `camp`, `marketplace`, `mfz`, `post_office`, `sport_centre` — колонки есть, но обеспеченность по ним не считается.

## Что внутри матрицы `model/data/acc_mx.pickle`

- **OD-матрица 517×517**, индекс и колонки = `block_id`; `mx[i, j]` — кратчайшее время в пути (мин) от репрезентативной точки квартала `i` до `j`.
- Граф `graph_full_intermodal`: **drive** (857 узлов / 1 157 рёбер) + **walk** (8 001 / 11 463) + **public transport** (2 678 / 7 118; автобус и маршрутное такси) → intermodal 10 407 узлов; полный граф 11 264 узлов / 20 209 рёбер, одна компонента связности.
- **Связка drive↔walk**: каждый из 857 drive-узлов соединён с ближайшим пешеходным узлом в радиусе 100 м (ребро = пешком, 83.33 м/мин). Это матрица «лучший из способов»: пересадка пешком ↔ авто возможна в любом месте, где пешеходный узел рядом с дорогой.

### Сводные метрики

| Метрика | Значение |
|---|---|
| Median (мин) | 9.1 |
| p90 / p99 (мин) | 16.8 / 27.2 |
| Max (мин) | 45.4 |
| Min (мин) | 0.05 |
| Unreachable (%) | **0.0** |

## Известные артефакты

- **110 пар (i ≠ j) имеют 0.0** — блоки привязаны к одному узлу графа (`iduedu.nearest_nodes`, 469 уникальных узлов на 517 блоков). 0 ≠ «мгновенный доступ», а «один узел»; для provision блоки с общим узлом считаются полностью обеспеченными друг другом. Глобальные метрики не затронуты.

## Версионирование

- `iduedu==2.2.0` (UrbanGraph API), `geopandas 1.1.4`.
- `model/data/service_type.json` — каталог нормативов 98 сервисов.

## Как воспроизвести

Сырьё, промежуточные слои и скрипты сборки находятся в `data/_sources/gatchina/` (локальный кэш, в репозиторий не входит). Воспроизведение:

```bash
.venv/bin/python scripts/build_gatchina_graphs.py data/_sources/gatchina
.venv/bin/python scripts/build_gatchina_blocks_with_services.py \
    data/_sources/gatchina \
    data/_sources/gatchina/input/blocks_gatchina.gpkg \
    data/_sources/gatchina/work/blocks_with_services.gpkg
.venv/bin/python scripts/build_gatchina_acc_mx.py \
    data/_sources/gatchina \
    data/_sources/gatchina/work/blocks_with_services.gpkg \
    data/_sources/gatchina/work/acc_mx.pickle
cp data/_sources/gatchina/work/{acc_mx.pickle,blocks_with_services.gpkg} data/gatchina/model/data/
cp data/service_type.json data/gatchina/model/data/
```

Скачивание графов идемпотентно (готовые `*.urbangraph` и ответы Overpass кэшируются в `data/_sources/gatchina/graphs/.overpass_cache/`). При перегрузке `overpass-api.de` скрипт переключается на зеркала (`maps.mail.ru`, `kumi.systems`, `private.coffee`).