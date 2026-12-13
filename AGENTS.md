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
- `research_data/<mode>/` — выходные данные research-пайплайна активной группы:
  - `tables/` — `target_pages.csv`, `geochronology_ref.csv`, `raw_fauna.csv`, `synced_fauna.csv` (промежуточный), `final_fauna.csv` (единый обогащённый), `taxonomic_tree.csv`.
  - `snapshots/` — технические снапшоты для `audit_tool.py`.
  - `known_migrations.json` — реестр научных миграций (`{"OldGenus oldspecies": "NewGenus newspecies"}`, полный новый биномен; legacy-записи с одним родом апгрейдит `audit_tool.py`).
  - `deleted_registry.json` — реестр пропавших из Википедии видов (ведёт `audit_tool.py`).
- `catalog/<mode>.json` — **мастер-каталог** (научные поля, статусы, этапы, авторы/кураторы, образцы, замеры). Локальное состояние (в `.gitignore`). Запись атомарная, сортировка по `asset_id`; каждая запись — 6 логических строк: identity / research / Paleofile (`holotype`, `horizon`) / образцы и замеры / производство / хэши.
- `database/` — `prehistoric_library.sqlite` (научная проекция) и `sql/queries.sql`.
- `models/` — Junction на внешний диск с рабочими папками (`models/<mode>/<Genus>/<Genus species>/`).
- `storage_mock/` — локальное хранилище (`.tar.zst` + `.webp`); альтернатива — Hugging Face.
- `templates/` — `local_settings_template.txt`, `workspace_template.json`, `queries_template.sql`.
- `project_history.txt` — журнал научных изменений из `audit_tool.py`.

### 2. Научный ETL-конвейер (`scripts/research/` и раннер)
Отвечает за сбор таксономии и геологии из Википедии, обогащение данных Paleofile, аудит изменений, формирование мастер-каталога и SQL-проекции:
- `scripts/pipeline_research.py` — оркестратор (8 шагов):
  1. `fetch_taxa_list.py` — краулер таксономии (DFS/BFS, `TAXONOMY_START_NODE`, стоп-границы `WIKI_STOP_URL`) или загрузка `custom_lists/<CUSTOM_LIST_NAME>` при `USE_CUSTOM_LIST = True` → `target_pages.csv`.
  2. `fetch_geochronology.py` — парсит ICS `Geologic_time_scale` → `geochronology_ref.csv`.
  3. `parse_wiki_details.py` — многопоточный парсер: геология, дерево предков (`taxonomic_tree.csv`), виды/авторы/статусы/годы (`raw_fauna.csv`), миграции типовых видов (`known_migrations.json`). Ошибки загрузки (429/таймаут) логируются, страницы повторяются последовательно; нерешённые — в отчёте `FETCH ERRORS (GAVE UP)`.
  4. `sync_geostages.py` — синхронизирует ярусы по `Ma` и погрешностям → промежуточный `synced_fauna.csv`.
  5. `parse_paleofile.py` — обогащение из `paleofile.com`: для каждого вида ищет страницу рода (таксономические списки/прямые URL, `requests.Session`, обход `<frameset>`), берёт `Holotype` и все уникальные `Horizon` (включая `Referred material`), нормализует формации, убирает точки в конце и склеивает через `; `. `Locality` не парсится. Ненайденные виды пишутся как `ERROR` только в лог, консоль показывает счётчик. Читает `synced_fauna.csv`, добавляет колонки `holotype`, `horizon`, `paleofile_source`, `paleofile_status` и пишет единый `final_fauna.csv`.
  6. `audit_tool.py` — сверяет единственный `final_fauna.csv` со снапшотом (`NEW`/`UPDATED`/`LOST`/`RESURRECTED`), включая Paleofile-поля (`PALEOFIL:<Genus>:<species>`), пишет `project_history.txt`, обновляет `deleted_registry.json` и `known_migrations.json`.
  7. `build_catalog.py` — строит/мерджит мастер-каталог из единого `final_fauna.csv` (научные поля + `holotype`/`horizon` из колонок Paleofile): сохраняет производственные, применяет `known_migrations.json`. В полном режиме мягко архивирует пропавших; в частичном — записи вне списка не трогает.
  8. `build_db.py` — SQL-проекция: таблица видов из мастер-каталога (включая `base_specimen`, `scale_specimen`, `length`, `volume`, `mass`, `holotype`, `horizon`), `*_taxonomy` из `taxonomic_tree.csv`, `geological_time` из `geochronology_ref.csv`, `database/sql/queries.sql`. Если каталога нет — fallback на `final_fauna.csv`.

### 3. Производственный блок и DAM (`scripts/production/` и `pfl.py`)
- `scripts/pfl.py` — GUI DAM-менеджер (CustomTkinter + Treeview): фильтры (по умолчанию `Free`, если у пользователя нет своих ассетов), карточки, `Claim`, `Release`, `Submit`, `Pull (Inspect)`, `Approve`, `Reject`, окна предполетной проверки. `Fix All Warnings` недоступна, если нет fixable-пунктов.
- `scripts/production/asset_validator.py` — валидация, автофиксы, конвертация `.webp`, метрики BioMass, очистка/стандартизация `.blend` через Pillow и фоновый Blender. Проверки mesh включают: один `.blend`, `Model`, polycount, manifold, нормали, трансформы, subdivision, skeletal-референс, BioMass и обязательный `Eyes` (child `Model`). Отсутствующий skeletal-референс — ошибка.
- `scripts/production/storage_transport.py` — **чистый транспорт**: упаковка whitelist в `.tar.zst` (на `mesh` без `textures/`), распаковка, превью `.webp`, `storage_mock/` или HF (`STORAGE_BACKEND`), без логики `.blend`. HF-клиент не шумит прогрессбарами; токен берётся из `local_settings.HF_TOKEN`.

### 4. Конфигурация, настройка и обслуживание (`scripts/`)
- `scripts/config.py` — **только пользовательские настройки**: `BRIEF_CONSOLE`, `RESEARCH_MODE`, `USE_CUSTOM_LIST`, `CUSTOM_LIST_NAME`, `USE_PARALLEL`, `MAX_WORKERS`.
- `scripts/internal_config.py` — импортирует `config`, считает производные значения (URL, имена таблиц, пути), хранит `WIKI_SETTINGS`, `PALEOFIL_BASE_URL`/`PALEOFIL_SETTINGS` (списки страниц/каталогов, правила полей), `STATUS_WEIGHTS` и схему/атомарную запись каталога (`write_catalog`).
- `scripts/local_settings.py` — личные настройки ПК (`USER_NAME`, `CURATORS`, `BLENDER_PATH`, `USER_EMAIL`, `HF_TOKEN`). Исключён из Git, не перезаписывать.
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
   - `MAX_WORKERS=20` при обращениях к Википедии может вызывать 429; парсер теперь логирует и повторяет, но при частых 429 стоит снизить воркеры.
   - `paleofile.com` — старый HTML (`<frameset>`, ISO-8859-1, битые `file://`-ссылки); парсер держит сессию, обходит фреймы и пробует альтернативные страницы рода.

## Известные ограничения (не баги, ещё не реализовано)
- `asset_hash` и `preview_hash` — пустые заглушки под будущий контроль версий/кэша.
- При переименовании рода архив в хранилище не переносится автоматически (`move_asset`/`archive`/`restore` не реализованы).
- «Базовый меш» (pull чужой одобренной ретопологии) не реализован.
- `texture`-валидатор пока рассчитан на `Body + Groom` и не учитывает `Eyes`.
- Paleofile покрывает не все современные виды: отсутствующие остаются с `-`, причина пишется в лог `parse_paleofile.log`.

## Правила безопасности для агента
- ЗАПРЕЩЕНО без явной команды менять или удалять файлы в `models/`, `storage_mock/`, `database/` и `local_settings.py`.
- ЗАПРЕЩЕНО делать `git commit` или `git push` без явного подтверждения пользователя.
- Делать только точечные изменения строго по задаче; не переписывать соседние модули и не добавлять лишние зависимости без согласования.
