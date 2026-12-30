========================================================================
PREHISTORIC FAUNA LIBRARY (PFL)
========================================================================

О ПРОЕКТЕ
PFL — научный ETL-пайплайн и DAM-система для 3D-реконструкций
доисторической фауны в Blender 5.1. Research-часть собирает таксономию
и геологию из Википедии, ведёт мастер-каталог catalog/<mode>.json
и строит производную базу SQLite. Производственная часть (pfl.py)
позволяет художникам брать виды в работу и сдавать этапы, а кураторам —
проверять и одобрять их.

------------------------------------------------------------------------
ТРЕБОВАНИЯ
------------------------------------------------------------------------
- Python 3.15 (проект разрабатывается на 3.15)
- Библиотеки: requests, beautifulsoup4, Pillow, customtkinter
- Для Hugging Face: huggingface_hub
- Blender 5.1 + аддон BioMass Calculator (для этапа mesh)
- Интернет-соединение (research-пайплайн)

------------------------------------------------------------------------
УСТАНОВКА И НАСТРОЙКА
------------------------------------------------------------------------

1. PYTHON И VS CODE
   - Установите Python с python.org. При установке включите
     "Add Python to PATH".
   - Рекомендуется VS Code: откройте папку проекта.

2. ЗАВИСИМОСТИ
   pip install requests beautifulsoup4 Pillow customtkinter
   pip install huggingface_hub    (только для STORAGE_BACKEND = "hf")

3. ИНИЦИАЛИЗАЦИЯ ОКРУЖЕНИЯ
   python scripts/setup_env.py
   Скрипт создаст:
   - scripts/local_settings.py
   - Junction models/ (на внешний диск)
   - PFL_Project.code-workspace

4. ЛИЧНЫЕ НАСТРОЙКИ
   Откройте scripts/local_settings.py и заполните:
   - USER_NAME    — ваше имя в PFL
   - CURATORS     — список кураторов
   - BLENDER_PATH — полный путь к blender.exe
   - HF_TOKEN     — токен Hugging Face (если используете HF)

5. НАСТРОЙКИ ИССЛЕДОВАНИЯ
   scripts/config.py (пользовательские настройки):
   - RESEARCH_MODE      — группа: "dinosaurs", "pterosaurs" и т.д.
   - USE_CUSTOM_LIST    — True: только custom_lists/<CUSTOM_LIST_NAME>,
                          False: полный обход Википедии
   - CUSTOM_LIST_NAME   — имя тестового списка (taxon;url)
   - BRIEF_CONSOLE      — краткий вывод в консоль

   Внутренние пути, константы и настройки производительности
   (USE_PARALLEL, MAX_WORKERS) лежат в scripts/internal_config.py.
   Их трогать не нужно.

------------------------------------------------------------------------
ЗАПУСК RESEARCH-ПАЙПЛАЙНА
------------------------------------------------------------------------
   python scripts/pipeline_research.py

Шаги пайплайна:
   1. fetch_taxa_list.py     — sources/wiki_target_pages.csv
   2. fetch_geochronology.py — sources/geochronology_ref.csv
   3. fetch_cldr_territories.py — sources/cldr_territories_en.json
   4. parse_wiki_details.py  — parsed/wiki_fauna_raw.csv,
                               parsed/wiki_taxonomy_tree.csv (эпитет типового
                               вида при миграции уточняется по PBDB,
                               known_migrations.json обновляется)
   5. sync_geostages.py      — tables/wiki_fauna_synced.csv (ярусы; возраст
                               в числовых age_max/age_min, пустые даты —
                               границами stage)
   6. parse_pbdb.py          — tables/pbdb_fauna.json (статус, тип, находки PBDB;
                               у находок age_max/age_min из PBDB max_ma/min_ma;
                               pbdb_age_ma остаётся только в сыром JSON;
                               некорректные formation очищаются до пустой строки;
                               алиасы из FORMATION_NAME_ALIASES в internal_config
                               сводятся к каноническому названию),
                               tables/pbdb_formations.json (валидные формации:
                               max_ma, min_ma, cc); полный лог — parse_pbdb.log
   7. parse_wiki_formations.py — tables/formations.json (даты формаций:
                               max_ma, min_ma, cc, source = wiki/geo/pbdb);
                               лог — parse_wiki_formations.log
   8. audit_tool.py          — project_history.txt, deleted_registry.json,
                               known_migrations.json; сравнение Wikipedia + PBDB
                               (статус, тип; миграции со сменой рода или
                               исправлением окончания эпитета)
   9. build_catalog.py       — catalog/<mode>.json (мастер-каталог: карточка
                               вида без находок)
  10. build_db.py            — database/prehistoric_library.sqlite,
                               database/sql/queries.sql (находки из pbdb_fauna.json
                               с age_max/age_min; статусы valid/controversial
                               по formations.json: пересечение, допуск 2,5 млн лет
                               или общий ярус); загрузка SQLite в публичный
                               HF-репозиторий БД (HF_DB_REPO_ID) по пути
                               database/prehistoric_library.sqlite

РЕЗУЛЬТАТ:
   - catalog/<mode>.json                 — мастер-каталог (истина по видам)
   - research_data/<mode>/sources/       — внешние списки и справочники
   - research_data/<mode>/parsed/        — первичные результаты парсинга
   - research_data/<mode>/tables/        — синхронизированные research-таблицы
                                           и pbdb_fauna.json
   - database/prehistoric_library.sqlite — производная SQL-проекция
     (таблицы группы <mode>_species, <mode>_taxonomy, <mode>_occurrences
     и общие для всех групп formations, geological_time)

------------------------------------------------------------------------
ЗАПУСК PFL (DAM)
------------------------------------------------------------------------
   python scripts/pfl.py

Основной цикл:
   Claim -> работа в Blender -> Submit -> Pull (Inspect) -> Approve/Reject

Важно:
   - Этап skeletal не создаёт папку в models/; Submit идёт через
     временную папку, в хранилище уходит только скелетный .webp.
   - Этап mesh создаёт папку вида с skeletal/ (без textures/).
     В сцене обязательны Model и дочерний Eyes, а также BioMass (Spine).
   - На этапе mesh в архив уходят только .blend и skeletal/.
   - Фильтры: Free / Mine / Busy / Review / Finished / All.

ПРОСМОТР БАЗЫ ДАННЫХ
   VS Code: расширение SQLite (alexcvzz) -> Open Database.
   Вне VS Code: DB Browser for SQLite (sqlitebrowser.org).

------------------------------------------------------------------------
ХРАНИЛИЩЕ
------------------------------------------------------------------------
scripts/production/storage_transport.py:
   STORAGE_BACKEND = "local"  -> storage_mock/
   STORAGE_BACKEND = "hf"     -> Hugging Face dataset
                                 (HF_REPO_ID, HF_REPO_TYPE, HF_TOKEN)
   HF_DB_REPO_ID               -> публичный HF dataset только для БД
                                 (по умолчанию Quazzy/pfl-storage)

Токен берётся из scripts/local_settings.py (HF_TOKEN) или из
переменной окружения HF_TOKEN. Токен не коммитится.

АРХИВЫ:
   storage_mock/<mode>/<Genus>/<asset_id>.tar.zst
   storage_mock/<mode>/<Genus>/<asset_id>.webp

------------------------------------------------------------------------
СБРОС СИСТЕМЫ
------------------------------------------------------------------------
   python scripts/maintenance/reset_system.py

Опции:
   r — research_data/, таблицы БД и логи (каталог НЕ трогает)
   c — catalog/<mode>.json (пустая папка catalog/ удаляется)
   m — модели (Junction models/ сохраняется)
   h — project_history.txt
   s — storage_mock/
   f — HF-репозиторий (delete+recreate; скрыт, если репо чисто)

Для полного сброса перед новым прогоном обычно нужны c и r
(плюс s/f/m/h по желанию).

------------------------------------------------------------------------
СТАТУС
------------------------------------------------------------------------
🚧 Under Development (Phase: Code Infrastructure & Logic).
Research-пайплайн и базовый DAM-контур работают; часть
производственных сценариев ещё тестируется.
========================================================================
