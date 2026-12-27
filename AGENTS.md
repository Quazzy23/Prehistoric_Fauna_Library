# AGENTS.md — Prehistoric Fauna Library (PFL)

## Суть и философия проекта
**Prehistoric Fauna Library (PFL)** — автоматизированный научный ETL-пайплайн и DAM-система для создания и управления 3D-реконструкциями доисторической фауны в Blender 5.1 (~1600–2000+ видов).
Помимо библиотеки ассетов для будущего пользовательского аддона Blender, проект является научно-исследовательской работой (НИР): с готовых 3D-моделей через аддон BioMass Calculator снимаются объём, масса и длина по позвоночнику.

Неизменные принципы:
1. **Архитектура «Сверху вниз» (Top-Down):** источник истины по видам — мастер-каталог `catalog/<mode>.json` (научные + производственные поля). Научная БД SQLite (`database/prehistoric_library.sqlite`) — **производная проекция** каталога и research-справочников.
2. **Единый контур:** проект работает в одном контуре (без Sandbox). Тяжёлые рабочие 3D-файлы хранятся на внешнем диске через Windows Directory Junction `models/`.
3. **Экономия места (под лимит 100 ГБ Hugging Face):** архивы сжимаются в `.tar.zst`, текстуры и референсы — в `.webp`, файлы `.blend` хранятся без внутреннего сжатия (`compress=False`) и без вшитых текстур.
4. **Хранилище переключаемое:** `STORAGE_BACKEND = "local"` (папка `storage_mock/`) или `"hf"` (Hugging Face dataset). Токен — `HF_TOKEN` в `scripts/local_settings.py` (fallback: переменная окружения).

## Как устроено производство: этапы работы
Каждая модель проходит цепочку: **`skeletal` → `mesh` → `texture` → `rig` → `finished`**.
Один активный этап выполняет **один** художник (`Claim` → работа → `Submit`), после чего куратор скачивает результат (`Pull (Inspect)`), проверяет и либо переводит дальше (`Approve`), либо возвращает (`Reject`).

1. **`skeletal` (Скелетная реконструкция):**
   Иллюстратор загружает ортогональную скелетную реконструкцию (вид сбоку) и фиксирует музейные образцы: `base_specimen` (основа анатомии) и `scale_specimen` (эталон размера). На этом этапе **рабочая папка в `models/` не создаётся**: валидация и упаковка идут через временную папку, в хранилище уходит только `skeletal/<asset_id>_skeletal.webp`. Кураторский инспект пуллит картинку в `models/` и открывает её.
2. **`mesh` (3D-скульптинг и ретопология):**
   Моделлер скачивает утверждённую скелетку, подкладывает её как референс, лепит анатомию и делает чистую герметичную ретопологию тела (`Model`), а также прогоняет расчёты в BioMass Calculator (кривая позвоночника `Spine`).
   Обязательные объекты сцены: **`Model`** и **дочерний `Eyes`** (имя без учёта регистра: `eyes`/`Eyes`/`EYES`, parent = `Model`). Без `Eyes` или без родительства — блокер.
   Claim создаёт папку вида с `skeletal/` и **без `textures/`**. При Submit валидатор проверяет геометрию, снимает `length` и `mass` (объём пока не снимается), `standardize` переименовывает `Model` → `{asset_id}`, сохраняет `Eyes`, удаляет мусор и сохраняет `.blend` (`compress=False`). В архив уходят только `.blend` + `skeletal/`.
3. **`texture` (UV-развертка, материалы и покровы):**
   Текстурщик делает UV-развертку, при необходимости добавляет дочерний объект перьев/меха (`Groom`) и рисует 3 PBR-карты (`base`, `rough`, `norm`). Валидатор проверяет развертку, шейдер, цветовые пространства, пути, переводит карты в `.webp`. На этом и последующих этапах в архив добавляются `textures/`.
4. **`rig` (Риггинг и финальное превью):**
   Риггер собирает арматуру/кости (тело и `Groom`) и готовит финальное рендер-превью для витрины пользовательского аддона.
5. **`finished` (Готово к публикации):**
   После финального одобрения куратором ассет готов к выгрузке на Hugging Face и использованию в аддоне.

## Структура проекта и карта файлов

### 1. Корневые папки и данные
- `custom_lists/` — входные тестовые списки для частичного запуска ETL (`taxon;url`).
- `research_data/<mode>/` — рабочие и итоговые данные research-пайплайна активной группы:
  - `sources/` — списки и справочники из внешних источников: `wiki_target_pages.csv` (целевые страницы Wikipedia), `geochronology_ref.csv` (шкала ICS).
  - `parsed/` — первичные результаты парсинга: `wiki_fauna_raw.csv` (виды и даты из Википедии до синхронизации ярусов), `wiki_taxonomy_tree.csv` (таксономическое дерево).
  - `tables/` — синхронизированные и обогащённые таблицы для аудита и сборки: `wiki_fauna_synced.csv` (ярусы сверены с `geochronology_ref.csv`), `pbdb_fauna.json` (статус PBDB, типовой образец и все находки по видам).
  - `snapshots/` — технические снапшоты для `audit_tool.py`: поля видов Wikipedia и PBDB-статус с типовым образцом (без `occurrences`).
  - `known_migrations.json` — реестр научных миграций (`{"OldGenus oldspecies": "NewGenus newspecies"}`, полный новый биномен; legacy-записи с одним родом апгрейдит `audit_tool.py`).
  - `deleted_registry.json` — реестр пропавших из целевого списка видов (ведёт `audit_tool.py`).
- `catalog/<mode>.json` — **мастер-каталог** (научные поля, PBDB-находки, производство, хэши). Локальное состояние (в `.gitignore`). Запись атомарная, сортировка по `asset_id`; каждая запись — блоки identity / research / occurrences / производство / хэши, где каждая PBDB-находка записывается одной строкой.
- `database/` — `prehistoric_library.sqlite` (научная проекция) и `sql/queries.sql`.
- `models/` — Junction на внешний диск с рабочими папками (`models/<mode>/<Genus>/<Genus species>/`).
- `storage_mock/` — локальное хранилище (`.tar.zst` + `.webp`); альтернатива — Hugging Face.
- `templates/` — `local_settings_template.txt`, `workspace_template.json`, `queries_template.sql`.
- `project_history.txt` — журнал научных изменений из `audit_tool.py`.

### 2. Научный ETL-конвейер (`scripts/research/` и раннер)
Отвечает за сбор геохронологии и списка целевых страниц из Википедии, извлечение видов, дат и таксономического древа из Википедии, обогащение PBDB, аудит изменений, формирование мастер-каталога и SQL-проекции:
- `scripts/pipeline_research.py` — оркестратор (8 шагов):
  1. `fetch_taxa_list.py` — краулер таксономии (DFS/BFS, `TAXONOMY_START_NODE`, стоп-границы `WIKI_STOP_URL`) или загрузка `custom_lists/<CUSTOM_LIST_NAME>` при `USE_CUSTOM_LIST = True` → `sources/wiki_target_pages.csv`.
  2. `fetch_geochronology.py` — парсит ICS `Geologic_time_scale` через Wikimedia API → `sources/geochronology_ref.csv`.
  3. `parse_wiki_details.py` — единый парсер Википедии по `sources/wiki_target_pages.csv`: извлекает виды, авторов, годы, статусы, `Temporal range` (`age_ma`) и ярус (`stage`) из инфобоксов, по `Template:Taxonomy/{genus}` от `TAXONOMY_START_NODE` определяет наименьшую кладу (последний предок рода в цепочке) и записывает её в `clade` для всех видов этого рода, а также строит полное дерево предков → `parsed/wiki_taxonomy_tree.csv`; ошибки/429 логирует и повторяет. Результат видов → `parsed/wiki_fauna_raw.csv`.
  4. `sync_geostages.py` — синхронизирует ярусы по `Ma` и погрешностям из `sources/geochronology_ref.csv`, читает `parsed/wiki_fauna_raw.csv` и пишет `tables/wiki_fauna_synced.csv`.
  5. `parse_pbdb.py` — обогащает виды через PBDB API (`taxa/list` + `occs/list`) → `tables/pbdb_fauna.json`: `pbdb_taxon_status` по `difference`, `type_specimen`, `occurrences` (`formation`, `cc`, `state`, `lat`, `lng`, `paleolat`, `paleolng`); при отсутствии прямого совпадения пробует старые названия из `known_migrations.json`; ненайденные виды получают `not_found`; `difference` вида «misspelling of»/«variant of» даёт статус `invalid`. Пишет полный лог по каждому виду (`[SPECIES]`: `pbdb_taxon_status | type_specimen | число находок`) и каждой находке (`[OCCURRENCE]`: `formation | cc | state | lat | lng | paleolat | paleolng`) в `parse_pbdb.log`; fallback и not_found дополнительно отмечаются предупреждениями.
  6. `audit_tool.py` — запускается после сбора всех данных; сверяет `tables/wiki_fauna_synced.csv` и `tables/pbdb_fauna.json` со снапшотом (`NEW`/`UPDATED`/`LOST`/`RESURRECTED`/`MIGRATED`). Аудирует все научные поля Wikipedia (`status`, `is_type`, `is_extant`, `clade`, `stage`, `age`, `author`, `year`), а также PBDB-статус и `type_specimen`; `occurrences` в снапшот и аудит не входят. Пишет `project_history.txt`, обновляет `deleted_registry.json` и `known_migrations.json`.
  7. `build_catalog.py` — строит/мерджит мастер-каталог из `tables/wiki_fauna_synced.csv` и `tables/pbdb_fauna.json`: сохраняет производственные поля, применяет `known_migrations.json`; в карточке хранит `taxon_status` (Википедия), `pbdb_taxon_status`, `type_specimen`, `occurrences`, не перезаписывая Wikipedia-поля. В полном режиме мягко архивирует пропавших; в частичном — записи вне списка не трогает.
  8. `build_db.py` — SQL-проекция: таблица видов из мастер-каталога (`asset_id`, `genus`, `species`, `is_type`, `is_extant`, `status`, `pbdb_taxon_status`, `type_specimen`, `clade`, `stage`, `age_ma`, `author`, `year`), общая таблица находок `occurrences` (связь по `asset_id`), `*_taxonomy` из `parsed/wiki_taxonomy_tree.csv`, `geological_time` из `sources/geochronology_ref.csv`, `database/sql/queries.sql`. Если каталога нет — fallback на `tables/wiki_fauna_synced.csv`.

### 3. Производственный блок и DAM (`scripts/production/` и `pfl.py`)
- `scripts/pfl.py` — GUI DAM-менеджер (CustomTkinter + Treeview): фильтры (по умолчанию `Free`, если у пользователя нет своих ассетов), карточки, `Claim`, `Release`, `Submit`, `Pull (Inspect)`, `Approve`, `Reject`, окна предполетной проверки. `Fix All Warnings` недоступна, если нет fixable-пунктов.
- `scripts/production/asset_validator.py` — валидация, автофиксы, конвертация `.webp`, метрики BioMass, очистка/стандартизация `.blend` через Pillow и фоновый Blender. Проверки mesh включают: один `.blend`, `Model`, polycount, manifold, нормали, трансформы, subdivision, skeletal-референс, BioMass и обязательный `Eyes` (child `Model`). Отсутствующий skeletal-референс — ошибка.
- `scripts/production/storage_transport.py` — **чистый транспорт**: упаковка whitelist в `.tar.zst` (на `mesh` без `textures/`), распаковка, превью `.webp`, `storage_mock/` или HF (`STORAGE_BACKEND`), без логики `.blend`. HF-клиент не шумит прогрессбарами; токен берётся из `local_settings.HF_TOKEN`.

### 4. Конфигурация, настройка и обслуживание (`scripts/`)
- `scripts/config.py` — **только пользовательские настройки**: `BRIEF_CONSOLE`, `RESEARCH_MODE`, `USE_CUSTOM_LIST`, `CUSTOM_LIST_NAME`.
- `scripts/internal_config.py` — импортирует `config`, считает производные значения (URL, имена таблиц, пути), хранит `WIKI_SETTINGS`, `STATUS_WEIGHTS`, настройки производительности (`USE_PARALLEL`, `MAX_WORKERS`) и схему/атомарную запись каталога (`write_catalog`).
- `scripts/local_settings.py` — личные настройки ПК (`USER_NAME`, `CURATORS`, `BLENDER_PATH`, `HF_TOKEN`). Исключён из Git, не перезаписывать.
- `scripts/setup_env.py` — инициализация окружения (`local_settings.py`, Junction `models/`, `PFL_Project.code-workspace`).
- `scripts/maintenance/reset_system.py` — выборочная очистка: `r` — `research_data/`, БД, логи (**каталог не трогает**); `c` — каталог (`catalog/*.json`, пустая папка удаляется); `m` — модели (Junction сохраняется); `h` — история; `s` — `storage_mock/`; `f` — HF-репозиторий (delete+recreate; скрывается, если репо чисто).
- `scripts/debug/` — legacy-скрипты, в пайплайне не участвуют, могут ссылаться на устаревшие поля.

## Незыблемые технические стандарты
1. **Окружение:** локально Python 3.15; внутри Blender 5.1 — Python 3.13.9 (`zstandard` встроен).
2. **Каждый Python-скрипт** начинается с `import sys; sys.dont_write_bytecode = True`.
3. **Логи:** `%LOCALAPPDATA%\PFL_Library\logs\<name>.log`, формат `%(asctime)s [%(levelname)s] %(message)s` (`%Y-%m-%d %H:%M:%S`), без эмодзи и табов. В консоли — единый стиль: `Starting script: NAME`, итог, пути сохранения, `Script ended: NAME`.
4. **Разделение слоёв:** UI (`pfl.py`), валидация (`asset_validator.py`) и транспорт (`storage_transport.py`) строго разделены; бизнес-логика не смешивается с транспортом.
5. **Технические ловушки:**
   - Windows `os.path.basename` ломается на Blender-путях `//...`; имя файла брать через `.replace("\\", "/").split("/")[-1]`.
   - API BioMass (`obj.biomass_settings`) отдаёт данные в СИ (метры, килограммы, м³).
   - `internal_config.MAX_WORKERS` по умолчанию равен 8: большее число потоков при обращениях к Википедии вызывает 429; `parse_wiki_details.py` логирует и повторяет запросы.

## Известные ограничения (не баги, ещё не реализовано)
- `asset_hash` и `preview_hash` — пустые заглушки под будущий контроль версий/кэша.
- При переименовании рода архив в хранилище не переносится автоматически (`move_asset`/`archive`/`restore` не реализованы).
- «Базовый меш» (pull чужой одобренной ретопологии) не реализован.
- `texture`-валидатор пока рассчитан на `Body + Groom` и не учитывает `Eyes`.
- `clade` в `parsed/wiki_fauna_raw.csv`/`tables/wiki_fauna_synced.csv`/мастер-каталоге/SQL-таблице видов — наименьшая клада (последний предок рода) из Wikipedia `Template:Taxonomy/{genus}`; при ошибке/отсутствии шаблона ставится `-`.

## Правила безопасности для агента
- ЗАПРЕЩЕНО без явной команды менять или удалять файлы в `models/`, `storage_mock/`, `database/` и `local_settings.py`.
- ЗАПРЕЩЕНО делать `git commit` или `git push` без явного подтверждения пользователя.
- Делать только точечные изменения строго по задаче; не переписывать соседние модули и не добавлять лишние зависимости без согласования.
