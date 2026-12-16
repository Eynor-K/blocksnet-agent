# `data/` — сценарии и общие reference-данные для `blocksnet-agent`

Этот каталог содержит **сценарии** (по одному подкаталогу на город/территорию)
и служебные файлы, описывающие их упаковку и распространение через GitHub
Releases.

## Структура (стандарт)

```
data/
├── README.md                        ← этот файл
├── manifest.json                    ← SHA256 + размеры каждого архива
├── service_aliases.json             ← синонимы сервисов (в репо)
├── service_type.json                ← каталог нормативов 98 сервисов (в репо, единый)
├── archetypes.csv                   ← соц.-культурные архетипы регионов (в репо)
│
├── cmut_parser/                     ← ГЛОБАЛЬНЫЙ reference-каталог сервисов (ФГИС ТП / ЕГРН)
│   ├── README.md
│   ├── parser.csv                   ← почищенная CSV-таблица
│   └── parser.gpkg                  ← тот же датасет в GeoPackage (для GIS)
│
├── <scenario>/                      ← один подкаталог на город
│   ├── README.md                    ← описание сценария (в архиве)
│   │
│   ├── raw/                         ← СЫРЬЁ: то, что скачано из OSM / НСПД / ФГИС ТП
│   │   └── README.md                ← (если пусто — объясняет, почему)
│   │
│   ├── build/                       ← ПРОМЕЖУТОЧНОЕ: агрегаты сырья, из которых собирается модель
│   │   ├── README.md
│   │   ├── boundary.gpkg            ← городская граница
│   │   ├── buildings.gpkg           ← здания
│   │   ├── landuse.gpkg             ← функциональные зоны (ФГИС ТП)
│   │   ├── roads.gpkg, railways.gpkg, water.gpkg
│   │   ├── blocks.gpkg              ← кварталы (агрегация зданий)
│   │   ├── blocks_with_buildings_and_services.gpkg  ← кварталы + count_*/capacity_*
│   │   └── services/<slug>.gpkg     ← POI по сервисам (по одному файлу на slug)
│   │
│   ├── audit/                       ← отчёты, источники атрибутов и решения обработки
│   └── model/                       ← ГОТОВАЯ МОДЕЛЬ: то, что читает blocksnet-agent
│       ├── README.md
│       ├── data/                    ← DATA_DIR для запуска
│       │   ├── blocks_with_services.gpkg
│       │   ├── acc_mx.pickle        ← OD-матрица (если собрана)
│       │   ├── service_type.json    ← (симлинк или копия корневого)
│       │   └── graph_*.graphml/.urbangraph (опц.)
│       └── outputs/                 ← runtime-артефакты (НЕ в архиве)
│
└── _releases/                       ← собранные zip-архивы (для GitHub Release)
    ├── saint-petersburg-data.zip
    ├── ...
    └── ekaterinburg-data.zip
```

## Контракт имён

Частично подготовленная коллекция хранится в той же структуре: слои находятся в `build/`, а `model/data/` остаётся пустым до сборки модели. `model/metadata.json` явно указывает стадию и недостающие входы. Технические поля и отчёты хранятся в `audit/`, отдельно от предметных слоёв. Кандидатные категории в `build/services/` следуют закреплённому реестру сбора; их соответствие нормативному `service_type.json` проверяется перед сборкой модели. Пустой слой категории не доказывает отсутствие объектов на территории.

Все файлы в `build/` и `model/data/` — **только GeoPackage (.gpkg)** (никаких `.geojson`, `.shp`).
Имена фиксированы и **одинаковые во всех сценариях** для совместимости скриптов сборки:

| Файл | Что внутри |
|---|---|
| `build/boundary.gpkg` | Граница города (мультиплигон) |
| `build/buildings.gpkg` | Здания OSM с `population_balanced`, `is_living` |
| `build/landuse.gpkg` | Функциональные зоны (ФГИС ТП) — атрибут `urban10_classid_v` |
| `build/roads.gpkg`, `railways.gpkg`, `water.gpkg` | Инфраструктура |
| `build/blocks.gpkg` | Кварталы (агрегация зданий) |
| `build/blocks_with_buildings_and_services.gpkg` | Кварталы с count_*/capacity_* (агрегация services/) |
| `build/services/<slug>.gpkg` | POI по сервисам (по одному файлу на slug, slug = ключ в service_type.json) |
| `model/data/blocks_with_services.gpkg` | **Квито**: всё что нужно для `load_blocks()` |
| `model/data/acc_mx.pickle` | OD-матрица для `load_accessibility_matrix()` |
| `model/data/service_type.json` | Нормативы сервисов |
| `model/data/land_use_rules.json` | Маппинг ФГИС ТП → LandUse (для воспроизводства) |

## Что идёт в архив (правило)

В `<scenario>-data.zip` (GitHub Release) включаются только файлы, необходимые `blocksnet-agent` для работы. README сценария описывает **только то, что лежит в этом архиве** — без сравнений с предыдущими версиями и без упоминания других сценариев.

**Структура на диске** — полная `raw/build/model`:

```
data/<scenario>/
├── README.md
├── raw/                         ← сырьё OSM / НСПД / ФГИС ТП (для большинства сценариев пусто)
├── build/                       ← промежуточные агрегаты (для Гатчины — полный набор)
│   └── model/
│       ├── data/                ← DATA_DIR — финальные файлы
│       └── outputs/             ← runtime-артефакты (НЕ в архиве)
```

Этот layout единый для всех сценариев: `gatchina`, `yuzhno-sakhalinsk`, `ekaterinburg`, `korsakov`, `uray`, `saint-petersburg`, `moscow`, `vasilievsky-island`.

**В архиве** (`<scenario>-data.zip`) — только плоская часть `<scenario>/data/*`:

| В архиве | Не в архиве |
|---|---|
| `<scenario>/README.md` | `<scenario>/raw/` — сырьё |
| `<scenario>/data/blocks_with_services.gpkg` | `<scenario>/build/` — промежуточные слои, графы |
| `<scenario>/data/acc_mx.pickle` | `<scenario>/model/outputs/` — runtime-артефакты |
| `<scenario>/data/service_type.json` | |
| `<scenario>/data/land_use_rules.json` (если применимо) | |

Путь `<scenario>/model/data/*` на диске публикуется в архиве как `<scenario>/data/*` (без `model/`). Это переименование делает `scripts/package_data.py` автоматически. Размер архива: ~1 МБ — 1.3 ГБ.

Документация в архиве должна описывать только текущее состояние данных этого сценария — без упоминания «прежняя модель», «новая геометрия», сравнений с предыдущими версиями или ссылок на другие города.

Это правило зафиксировано в `scripts/package_data.py` через `source_globs` каждого `ScenarioSpec` (явный список финальных файлов из `model/data/`) и переименование arcname `model/data/` → `data/` при упаковке в zip. При добавлении нового сценария — добавить entry в `SCENARIOS` по этому правилу.

## Сценарии

| Сценарий | Размер | Стандарт | provision | road_congestion | Ссылка |
|---|---|---|---|---|---|
| `saint-petersburg` | 494 МБ | `raw/build/model/{data,outputs}` | ✅ | ⚠️ требует подготовки | [README](saint-petersburg/README.md) |
| `vasilievsky-island` | 140 МБ | `raw/build/model/{data,outputs}` + road_congestion inputs в корне | ❌ нет acc_mx | ✅ готов | [README](vasilievsky-island/README.md) |
| `yuzhno-sakhalinsk` | ~17 МБ | `raw/build/model/{data,outputs}` | ✅ | ❌ | [README](yuzhno-sakhalinsk/README.md) |
| `ekaterinburg` | ~70 МБ | `raw/build/model/{data,outputs}` | ✅ полная OD 3111×3111 | ⏳ в процессе | [README](ekaterinburg/README.md) |
| `gatchina` | ~2.7 МБ | `raw/build/model/{data,outputs}` (build полный) | ✅ полная OD 517×517 | ❌ | [README](gatchina/README.md) |
| `moscow` | ~0.81 ГБ (архив) | `raw/build/model/{data,outputs}` | ⚠️ 40 нормируемых | ❌ | [README](moscow/README.md) |
| `korsakov` | ~5 МБ | `raw/build/model/{data,outputs}` | ✅ | ❌ | [README](korsakov/README.md) |
| `uray` | ~1 МБ | `raw/build/model/{data,outputs}` | ✅ | ❌ | [README](uray/README.md) |

**Все сценарии — единый стандарт `raw/build/model/{data,outputs}`** на диске. В архиве — плоская `<scenario>/data/*` (без `model/`). Единый стандарт с 2026-10-16.

## Reference-данные (глобальные)

| Файл | Что внутри |
|---|---|
| `service_type.json` | Каталог нормативов 98 сервисов (`name`, `name_ru`, `demand`, `accessibility`, `land_use`, `units`) |
| `service_aliases.json` | Синонимы сервисов для парсинга по содержанию |
| `archetypes.csv` | Соц.-культурные архетипы регионов (для непокрытых регионов) |
| `cmut_parser/parser.csv` (.gpkg) | ЦМУТ-классификатор сервисов (русские названия, OSM-теги, качество данных) |

`service_type.json` единый для всех сценариев.

## Где живут данные в репозитории vs. в Releases

- **В репозиторий** попадают: `manifest.json`, `service_type.json`, `service_aliases.json`, `archetypes.csv`, `cmut_parser/parser.{csv,gpkg}`, `README.md` каждого сценария — мелочь суммарно <200 КБ.
- **Через GitHub Releases** распространяются: `<scenario>-data.zip` — снапшоты файлов сценариев на конкретную дату. Иммутабельные ссылки, привязанные к SHA256.

## Workflow упаковки → публикации

```bash
# 1. Упаковать (zip + manifest.json). По умолчанию всё, можно --only
python scripts/package_data.py
# → data/_releases/<scenario>-data.zip
# → data/manifest.json (с SHA256)

# 2. Создать релизы (через gh CLI)
gh release create v2026-data-spb      data/_releases/saint-petersburg-data.zip \
  --title "Saint-Petersburg data snapshot 2026" \
  --notes "Блоки, здания, сервисы, acc_mx. ~331 МБ."

gh release create v2026-data-yuzhno-sakhalinsk \
  data/_releases/yuzhno-sakhalinsk-data.zip \
  --title "Yuzhno-Sakhalinsk data snapshot 2026" \
  --notes "blocks_with_services.gpkg готов. ~7 МБ."

# 3. Опционально: прописать release_url в manifest.json (для удобства fetch_data.py)
python scripts/inject_release_urls.py
# (по умолчанию — Eynor-K/blocksnet-agent, теги v2026-data-spb, v2026-data-yuzhno-sakhalinsk)
git add data/manifest.json && git commit -m "chore(data): pin release URLs"
```

## Получение данных пользователем

```bash
# Один сценарий из GitHub Release
python scripts/fetch_data.py saint-petersburg

# Все сценарии
python scripts/fetch_data.py --all

# Локальный архив (для CI / smoke-тестов без сети)
python scripts/fetch_data.py saint-petersburg --local data/_releases/saint-petersburg-data.zip

# Конкретный релиз (переопределяет release_url из манифеста)
python scripts/fetch_data.py saint-petersburg --tag v2026-data-spb --repo <owner>/blocksnet-agent

# Перезаписать существующие данные
python scripts/fetch_data.py --all --force
```

Скрипт проверяет SHA256 перед распаковкой — повреждённый или подменённый архив будет отвергнут.

## Сборка `acc_mx.pickle` (когда потребуется)

`acc_mx.pickle` — это **предвычисленная матрица доступности**. Для каждого нового сценария её нужно собирать отдельно. Источник:
- `blocksnet-agent` использует её «как есть» (см. `blocksnet_agent/tools/data.py:198`).
- Сборка требует `blocks_with_services.gpkg` + Overpass-графа (`iduedu.get_walk_graph` / `osmnx`).

Подробнее — в `blocksnet_agent/tools/preparation.py` (MCP-tool `prepare_accessibility_matrix` через Overpass).

## Проверка целостности

```bash
# Перерасчёт SHA256 всех архивов
python - <<'PY'
import hashlib, json
from pathlib import Path
m = json.loads(Path("data/manifest.json").read_text())
for sid, e in m["scenarios"].items():
    p = Path("data/_releases") / e["archive"]
    if not p.exists():
        print(f"{sid}: MISSING {p}")
        continue
    actual = hashlib.sha256(p.read_bytes()).hexdigest()
    print(f"{sid}: {'OK' if actual == e['sha256'] else 'MISMATCH'}")
PY
```

## Миграция остальных сценариев на новый стандарт

Завершена 2026-10-16. Все сценарии приведены к плоской структуре `<scenario>/{README.md, data/}` — `gatchina`, `yuzhno-sakhalinsk`, `ekaterinburg` мигрированы с `raw/build/model/` к `data/`. Подробности — в секции «Что идёт в архив» выше.

Если потребуется вернуть сценарий на расширенную структуру (raw/build/model) — это индивидуальная задача для каждого сценария.
