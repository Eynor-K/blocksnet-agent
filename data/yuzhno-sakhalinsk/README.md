# `yuzhno-sakhalinsk/` — модель города Южно-Сахалинск (Сахалинская область)

> Интермодальная модель городского округа: 1529 кварталов, население 186 684 чел.,
> OD-матрица доступности 1529×1529 (автомобиль + общественный транспорт + пешком).
> Версия данных: 2026-10-07. Система координат кварталов: EPSG:32654 (UTM 54N).

## Состав архива

| Файл | Размер | Назначение |
|---|---|---|
| `data/blocks_with_services.gpkg` | 1,6 МБ | 1529 кварталов (EPSG:32654), 109 колонок: `land_use`, `population`, `site_area`, `MP`, 44 `count_*`, 43 `capacity_*` и др. |
| `data/acc_mx.pickle` | 15,3 МБ | **Главный артефакт** — матрица доступности 1529×1529 (`Sparse[float32, inf]`), минуты |
| `data/service_type.json` | 73 КБ | Каталог нормативов 98 сервисов (fallback на `blocksnet.config.service_types`, если файла нет) |

Итого: 3 файла модели + README.md, ≈ 17 МБ распакованных. Имена файлов соответствуют контракту `blocksnet_agent.tools.data`.

## Сводка по данным

| Показатель | Значение |
|---|---|
| Кварталов в модели | 1529 (`block_id` 0…1528) |
| Население | 186 684 чел. (сумма по 28 688 зданиям) |
| Площадь кварталов | ≈ 905 км² |
| Охват (bbox, EPSG:32654) | X 609 504 … 650 924, Y 5 184 501 … 5 230 677 |
| Типов сервисов (POI) | 43 (`count_<slug>`, `capacity_<slug>`) |
| Матрица доступности | 1529×1529, `Sparse[float32, inf]`, значения в минутах |

### Распределение `land_use`

| LandUse | Кварталов | Доля |
|---|---|---|
| `RESIDENTIAL` | 401 | 26% |
| `AGRICULTURE` | 312 | 20% |
| `RECREATION` | 296 | 19% |
| `BUSINESS` | 196 | 13% |
| `INDUSTRIAL` | 153 | 10% |
| `TRANSPORT` | 118 | 8% |
| `SPECIAL` | 53 | 3% |

### Мастер-план

160 кварталов из 1529 входят в одну из 12 зон мастер-плана; название зоны хранится в поле `MP`:
СТК Горный воздух, АЭРО Сити, Северная долина, Реновация, Реновация северной ПРОМ зоны,
Технопарк, Уюн, Агропарк, Спортивные объекты ПАО Газпром, Логистический центр,
Научно-образовательный центр, Район 4.0. Для части кварталов заданы метки альтернативных
вариантов (`ALT-A` — 39 кварталов, `ALT-B` — 31 квартал).

## Матрица доступности `acc_mx.pickle`

- Индекс и столбцы совпадают с `block_id` из `blocks_with_services.gpkg` (0…1528).
- `mx[i, j]` — кратчайшее время в пути, мин, от центра квартала `i` до центра квартала `j` по интермодальному графу (пешком, автомобиль, общественный транспорт).
- `inf` — пути нет. Таких пар **19,3%**.

| Метрика (пары `i ≠ j`, конечные значения) | Значение |
|---|---|
| Медиана | 64,4 мин |
| Среднее | 67,5 мин |
| Максимум | 401,6 мин |
| Недостижимые пары | 19,3% |

## Колонки `blocks_with_services.gpkg`

Слой GeoPackage, один полигон на квартал. `block_id` — первая колонка (int64, 0…1528), совпадает с индексом `acc_mx.pickle`.

| Колонки | Смысл |
|---|---|
| `block_id` | идентификатор квартала |
| `land_use` | класс землепользования в формате `LandUse.RESIDENTIAL` (также `BUSINESS`, `TRANSPORT`, `INDUSTRIAL`, `RECREATION`, `SPECIAL`, `AGRICULTURE`) |
| `share` | преобладающий класс землепользования (совпадает с `land_use` у 99,6% кварталов) |
| `RESIDENTIAL`, `BUSINESS`, `TRANSPORT`, `INDUSTRIAL`, `RECREATION`, `SPECIAL`, `AGRICULTURE` | доли классов в квартале, 0…1 |
| `population` | население, чел. (сумма по зданиям; всего 186 684) |
| `site_area` | площадь квартала, м² |
| `MP` | название зоны мастер-плана (заполнено у 160 кварталов) |
| `ALT-A`, `ALT-B` | метки альтернативных вариантов мастер-плана (39 и 31 квартал) |
| `footprint_area`, `number_of_floors`, `is_living`, `living_area`, `non_living_area`, `build_floor_area` | суммы по зданиям квартала: площадь застройки, этажи, число жилых зданий, жилая / нежилая / общая площадь |
| `count_buildings` | число зданий (всего 28 688) |
| `count_<slug>` (43 сервиса) | число объектов сервиса в квартале |
| `capacity_<slug>` (43 сервиса) | суммарная вместимость сервиса в квартале (в единицах `units` из `service_type.json`) |
| `geometry` | полигон квартала |

Сервисы (`<slug>`): bakery, bank, bar, beauty, bus_stop, cafe, cinema, clothes, college, convenience, dentist, electronic, emergency, extra_education, fire_station, hairdresser, historic, hospital, hostel, hotel, kindergarten, lawyer, library, mall, mfz, museum, park, pharmacy, pitch, playground, police, post_office, recruitment, register_office, religion, restaurant, school, shop_sport, stadium, swimming_pool, train_building, train_station, university.

Крупнейшие по числу объектов: bus_stop (505), convenience (270), playground (242), pitch (152), pharmacy (102), cafe (85), park (77), lawyer (68), hotel (64), clothes (59), kindergarten (56), school (35).

## `service_type.json`

Список из 98 записей с полями `code`, `name`, `name_ru`, `demand`, `accessibility`, `land_use`, `units`: нормативы спроса и транспортной доступности для каждого типа сервиса. В Южно-Сахалинске используются 43 из них — те, для которых есть колонки `count_*` / `capacity_*`.

## Известные особенности

- **Исключены 12 кварталов.** Исходная геометрия содержала 1541 квартал; 12 из них — пустые MultiPolygon без площади и центроида (`block_id` исходной нумерации 275, 338, 346, 436–440, 452, 484–486), их невозможно привязать к графу. В модель они не входят, нумерация `block_id` в модели сплошная (0…1528).
- **Нулевые времена.** В матрице 2 522 пары разных кварталов с временем 0: как правило, такие кварталы привязаны к одному узлу графа, поэтому расстояние между их центрами не учитывается. Для расчёта обеспеченности они считаются взаимно доступными.
- **Недостижимые пары (19,3%)** — кварталы, между которыми в графе нет пути (`inf`); при анализе обеспеченности такие пары не учитываются.
- **Площадь кварталов.** Минимальная `site_area` близка к нулю (вырожденные фрагменты геометрии), максимальная — 37,9 км²; при анализе малые значения можно отфильтровать.
- **Объекты сервисов взяты из OpenStreetMap**, поэтому полнота зависит от разметки OSM; для `emergency`, `recruitment` и `register_office` в городе по 1–2 объекта.
- Сервисов `sport_centre` и `women_clinic` в модели нет (нет данных об объектах), в расчётах они не участвуют.

## Запуск

```bash
DATA_DIR=data/yuzhno-sakhalinsk/model/data \
  .venv/bin/python -m blocksnet_agent
```

| Инструмент | Работает? | Примечание |
|---|---|---|
| `load_blocks` | ✅ | `blocks_with_services.gpkg` |
| `load_accessibility_matrix` | ✅ | `acc_mx.pickle` |
| `compute_service_provision`, `compute_scenario_provision` | ✅ | `blocks_with_services.gpkg` + `acc_mx.pickle` |
| `recommend_blocks_for_services` | ✅ | то же |
| `compute_road_congestion` | ❌ | требует `graph_drive.graphml`, `blocks_to_nodes.pickle`, `nodes_to_nodes.pickle`; в архив они не входят |

## Источники

- Функциональные зоны ПЗЗ Южно-Сахалинского городского округа (832 полигона) и мастер-план — геометрия и `land_use` кварталов.
- OpenStreetMap — здания (28 688, агрегируются в `population` и показатели застройки) и объекты сервисов (`count_*`, `capacity_*`).
- OpenStreetMap через Overpass API и `iduedu` 2.2.0 — граф для матрицы доступности.

`land_use` кварталов получен пространственным соединением с зонами ПЗЗ по максимальному пересечению: Ж1, Ж1С, Ж2, Ж3 → `RESIDENTIAL`; ОД1, ОД1*, ОД4–ОД8, ОЖ1, ОЖ2 → `BUSINESS`; ОП, М1, М2 → `INDUSTRIAL`; Р1–Р4 → `RECREATION`; ИТ1, ИТ2, П → `TRANSPORT`; СН1–СН4 → `SPECIAL`; СХ1, СХ2, С3 → `AGRICULTURE`.

## Воспроизведение

- `scripts/build_yuzhno_sakhalinsk_blocks_with_services.py` — `blocks_with_services.gpkg`.
- `scripts/build_yuzhno_sakhalinsk_full_intermodal_matrix.py` — `acc_mx.pickle` (`iduedu==2.2.0`).

## Контрольные суммы

SHA256 архива `yuzhno-sakhalinsk-data.zip` — в `data/manifest.json` (`scenarios.yuzhno-sakhalinsk`).
