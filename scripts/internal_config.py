import sys
sys.dont_write_bytecode = True

import os
import json

import config

# ========================================================================
#
# PREHISTORIC FAUNA LIBRARY (PFL)
# INTERNAL CONFIG — ВНУТРЕННИЕ КОНСТАНТЫ ДЛЯ РАЗРАБОТЧИКА
#
# ЭТОТ ФАЙЛ НЕ ДЛЯ ПОЛЬЗОВАТЕЛЯ.
# Пользовательские настройки (режим, список, BRIEF_CONSOLE)
# лежат в scripts/config.py.
#
# Этот модуль импортирует config.py и сам считает все производные
# значения (URL, имена таблиц, пути). Обратной зависимости нет:
# config.py НЕ импортирует internal_config.
#
# Здесь же — схема и атомарная запись мастер-каталога.
#
# ========================================================================

# ПУТЬ К ЛОГАМ (Вынос за пределы репозитория в системное хранилище Windows)
# Общие скрипты пишут в корень LOGS_DIR, порежимные — в LOGS_DIR/<mode>.
LOGS_DIR = os.path.join(os.getenv('LOCALAPPDATA', ''), 'PFL_Library', 'logs')


def mode_logs_dir(mode):
    return os.path.join(LOGS_DIR, mode)

# БАЗОВЫЕ URL ВИКИПЕДИИ
BASE_WIKI_URL = "https://en.wikipedia.org"
GEO_WIKI_URL = f"{BASE_WIKI_URL}/wiki/Geologic_time_scale"

# Контакт в User-Agent для внешних API (публичный URL проекта)
USER_AGENT_CONTACT = "https://github.com/Quazzy23/Prehistoric_Fauna_Library"

# ПРОИЗВОДИТЕЛЬНОСТЬ (PERFORMANCE)
# USE_PARALLEL: внутренний переключатель многопоточного парсинга.
# MAX_WORKERS: общий предел потоков; Википедия и PBDB дополнительно ограничены в своих парсерах.
USE_PARALLEL = True
MAX_WORKERS = 8

# PBDB API (Paleobiology Database)
PBDB_API_URL = "https://paleobiodb.org/data1.2"
PBDB_OCCURRENCE_FIELDS = [
    "formation", "cc", "state", "lat", "lng", "paleolat", "paleolng",
    "age_max", "age_min",
]
PBDB_OCCURRENCE_SOURCE_FIELDS = {
    "age_max": "max_ma",
    "age_min": "min_ma",
}
PBDB_UNKNOWN_FORMATION_MARKERS = {
    "?", "unknown", "unidentified", "undetermined", "indet", "n/a", "na", "none",
    "upper", "lower", "middle", "undifferentiated", "unnamed",
}
FORMATION_NAME_ALIASES = {
    "Baharîje": "Bahariya",
    "Pawpaw": "Paw Paw",
    "Kalazha": "Kalaza",
    "Bayingebi": "Bayangobi",
    "Pedee": "Peedee",
}

_FORMATION_NAME_ALIAS_LOOKUP = {
    alias.casefold(): canonical
    for alias, canonical in FORMATION_NAME_ALIASES.items()
}


def canonical_formation_name(value):
    if value is None:
        return ""
    name = " ".join(str(value).strip().split())
    while len(name) >= 2 and name[0] in ("'", '"') and name[-1] == name[0]:
        name = " ".join(name[1:-1].strip().split())
    return _FORMATION_NAME_ALIAS_LOOKUP.get(name.casefold(), name)

# СПРАВОЧНИК СТРАН (UNICODE CLDR)
CLDR_RELEASE = "49.1.0"
CLDR_TERRITORIES_URL = (
    "https://raw.githubusercontent.com/unicode-org/cldr-json/"
    f"{CLDR_RELEASE}/cldr-json/cldr-localenames-full/main/en/territories.json"
)
# Служебные океанические коды PBDB (config.txt?show=countries), не страны
PBDB_OCEAN_CODES = {
    "O1": "Arctic Ocean",
    "O2": "North Atlantic Ocean",
    "O3": "South Atlantic Ocean",
    "O4": "North Pacific Ocean",
    "O5": "South Pacific Ocean",
    "O6": "Indian Ocean",
    "O7": "Southern Ocean",
}
# Дополнительные названия частей стран, отсутствующие в CLDR (ISO 3166-2:GB)
EXTRA_COUNTRY_ALIASES = {
    "GB": ("England", "Scotland", "Wales", "Northern Ireland"),
}

# НАСТРОЙКИ ИСТОЧНИКОВ (SOURCE MAPPING: CLADE TREE CRAWLER)
# start_article — начальная статья (откуда начинаем обход)
# stop_article  — стоп-граница (одиночная статья, список статей или None)
# taxonomy_node — опорный таксономический узел для дерева предков (Фильтр Бизона)
WIKI_SETTINGS = {
    "dinosaurs": {
        "start_article": "Dinosauromorpha",
        "stop_article": ["Avialae"],
        "taxonomy_node": "Dinosauromorpha"
    },
    "pterosaurs": {
        "start_article": "Pterosauromorpha",
        "stop_article": None,
        "taxonomy_node": "Pterosauromorpha"
    },
    "ichthyosaurs": {
        "start_article": "Ichthyosauromorpha",
        "stop_article": None,
        "taxonomy_node": "Ichthyosauromorpha"
    },
    "sauropterygians": {
        "start_article": "Sauropterygiformes",
        "stop_article": None,
        "taxonomy_node": "Sauropterygiformes"
    },
    "mosasaurs": {
        "start_article": "Mosasauria",
        "stop_article": None,
        "taxonomy_node": "Mosasauria"
    },
    "cariamiformes": {
        "start_article": "Cariamiformes",
        "stop_article": None,
        "taxonomy_node": "Cariamiformes"
    },
    "dicynodonts": {
        "start_article": "Dicynodontia",
        "stop_article": None,
        "taxonomy_node": "Dicynodontia"
    },
    "elephants": {
        "start_article": "Elephantidae",
        "stop_article": None,
        "taxonomy_node": "Elephantidae"
    },
    "pseudosuchians": {
        "start_article": "Pseudosuchia",
        "stop_article": None,
        "taxonomy_node": "Pseudosuchia"
    },
    "archosaurs": {
        "start_article": "Archosauriformes",
        "stop_article": ["Avialae"],
        "taxonomy_node": "Archosauriformes"
    },
}

# НАСТРОЙКИ БАЗЫ ДАННЫХ (DATABASE)
DB_DIR = "database"
DB_NAME = "prehistoric_library.sqlite"
TABLE_GEOLOGY = "geological_time"  # Общая таблица геохронологии для всех групп
TABLE_FORMATIONS = "formations"  # Общая таблица формаций для всех групп
MODE_TABLE_SUFFIXES = ("species", "taxonomy", "occurrences")


def mode_table_names(mode):
    """Возвращает таблицы группы с префиксом режима: <mode>_species/_taxonomy/_occurrences."""
    return {suffix: f"{mode}_{suffix}" for suffix in MODE_TABLE_SUFFIXES}

# ЕДИНЫЕ БАЗОВЫЕ ИМЕНА ПАПОК
CUSTOM_LISTS_DIR = "custom_lists"
RESEARCH_DATA_DIR = "research_data"
CATALOG_DIR = "catalog"

# Общие справочники для всех режимов (не зависят от RESEARCH_MODE)
SHARED_DATA_DIR = os.path.join(RESEARCH_DATA_DIR, "_shared")
SHARED_SOURCES_DIR = os.path.join(SHARED_DATA_DIR, "sources")
GEOCHRONOLOGY_REF_CSV = os.path.join(SHARED_SOURCES_DIR, "geochronology_ref.csv")
CLDR_TERRITORIES_JSON = os.path.join(SHARED_SOURCES_DIR, "cldr_territories_en.json")

HISTORY_FILE = "project_history.txt"

# НАУЧНАЯ ИЕРАРХИЯ СТАТУСОВ (SCIENTIFIC WEIGHTS)
# 5 канонических статусов PFL
STATUS_WEIGHTS = {
    'nudum': 1,
    'synonym': 2,
    'dubium': 2,
    'provisional': 3,
    'valid': 4
}


def build_mode_values(mode):
    """Считает производные URL/таблицы/пути для выбранного RESEARCH_MODE."""
    current = WIKI_SETTINGS.get(mode)
    if current is None:
        raise ValueError(f"Unknown research mode: {mode}")

    start_url = f"{BASE_WIKI_URL}/wiki/{current['start_article']}"

    raw_stop = current.get("stop_article")
    if isinstance(raw_stop, list):
        stop_url = [f"{BASE_WIKI_URL}/wiki/{s}" for s in raw_stop]
    elif isinstance(raw_stop, str):
        stop_url = f"{BASE_WIKI_URL}/wiki/{raw_stop}"
    else:
        stop_url = None

    storage_root = os.path.join(RESEARCH_DATA_DIR, mode)
    sources_dir = os.path.join(storage_root, "sources")
    parsed_dir = os.path.join(storage_root, "parsed")
    tables_dir = os.path.join(storage_root, "tables")
    mode_tables = mode_table_names(mode)

    return {
        "WIKI_START_URL": start_url,
        "WIKI_STOP_URL": stop_url,
        "TAXONOMY_START_NODE": current.get("taxonomy_node", "Dinosauromorpha"),
        "TABLE_SPECIES": mode_tables["species"],
        "TABLE_TAXONOMY": mode_tables["taxonomy"],
        "TABLE_OCCURRENCES": mode_tables["occurrences"],
        "STORAGE_ROOT": storage_root,
        # sources/ — внешние списки и справочники
        "SOURCES_DIR": sources_dir,
        "TARGET_PAGES_CSV": os.path.join(sources_dir, "wiki_target_pages.csv"),
        "GEOCHRONOLOGY_REF_CSV": GEOCHRONOLOGY_REF_CSV,
        "CLDR_TERRITORIES_JSON": CLDR_TERRITORIES_JSON,
        "MODE_LOGS_DIR": mode_logs_dir(mode),
        # parsed/ — первичные результаты парсинга
        "PARSED_DIR": parsed_dir,
        "WIKI_FAUNA_RAW_CSV": os.path.join(parsed_dir, "wiki_fauna_raw.csv"),
        "WIKI_TAXONOMY_TREE_CSV": os.path.join(parsed_dir, "wiki_taxonomy_tree.csv"),
        # tables/ — синхронизированные и обогащённые данные для аудита и сборки
        "TABLES_DIR": tables_dir,
        "WIKI_FAUNA_SYNCED_CSV": os.path.join(tables_dir, "wiki_fauna_synced.csv"),
        "PBDB_FAUNA_JSON": os.path.join(tables_dir, "pbdb_fauna.json"),
        "PBDB_FORMATIONS_JSON": os.path.join(tables_dir, "pbdb_formations.json"),
        "FORMATIONS_JSON": os.path.join(tables_dir, "formations.json"),
        # Служебные данные research-режима
        "SNAPSHOTS_DIR": os.path.join(storage_root, "snapshots"),
        "MASTER_CATALOG": os.path.join(CATALOG_DIR, f"{mode}.json"),
        "DELETED_REGISTRY": os.path.join(storage_root, "deleted_registry.json"),
        "MIGRATIONS_FILE": os.path.join(storage_root, "known_migrations.json"),
    }


def normalize_research_modes(raw_values):
    """Нормализует строку, список или кортеж режимов в уникальный список."""
    if raw_values is None:
        items = []
    elif isinstance(raw_values, str):
        items = [raw_values]
    elif isinstance(raw_values, (list, tuple, set)):
        items = list(raw_values)
    else:
        items = [raw_values]

    modes = []
    for raw in items:
        for part in str(raw).split(","):
            mode = part.strip().lower()
            if mode and mode not in modes:
                modes.append(mode)
    return modes


def configured_modes():
    """Список режимов из config.RESEARCH_MODE."""
    return normalize_research_modes(getattr(config, "RESEARCH_MODE", ""))


def resolve_active_mode():
    """Активный режим: PFL_RESEARCH_MODE (дочерний процесс) или первый из config.RESEARCH_MODE."""
    env_mode = os.environ.get("PFL_RESEARCH_MODE", "").strip().lower()
    if env_mode:
        mode = env_mode
    else:
        modes = configured_modes()
        if not modes:
            raise ValueError("RESEARCH_MODE is empty")
        mode = modes[0]
    if mode not in WIKI_SETTINGS:
        raise ValueError(f"Unknown research mode: {mode}")
    return mode


# Применяем производные значения под активный режим
ACTIVE_MODE = resolve_active_mode()
_mode_values = build_mode_values(ACTIVE_MODE)

WIKI_START_URL = _mode_values["WIKI_START_URL"]
WIKI_STOP_URL = _mode_values["WIKI_STOP_URL"]
TAXONOMY_START_NODE = _mode_values["TAXONOMY_START_NODE"]
TABLE_SPECIES = _mode_values["TABLE_SPECIES"]
TABLE_TAXONOMY = _mode_values["TABLE_TAXONOMY"]
TABLE_OCCURRENCES = _mode_values["TABLE_OCCURRENCES"]
STORAGE_ROOT = _mode_values["STORAGE_ROOT"]
SOURCES_DIR = _mode_values["SOURCES_DIR"]
TARGET_PAGES_CSV = _mode_values["TARGET_PAGES_CSV"]
GEOCHRONOLOGY_REF_CSV = _mode_values["GEOCHRONOLOGY_REF_CSV"]
CLDR_TERRITORIES_JSON = _mode_values["CLDR_TERRITORIES_JSON"]
PARSED_DIR = _mode_values["PARSED_DIR"]
WIKI_FAUNA_RAW_CSV = _mode_values["WIKI_FAUNA_RAW_CSV"]
WIKI_TAXONOMY_TREE_CSV = _mode_values["WIKI_TAXONOMY_TREE_CSV"]
TABLES_DIR = _mode_values["TABLES_DIR"]
WIKI_FAUNA_SYNCED_CSV = _mode_values["WIKI_FAUNA_SYNCED_CSV"]
PBDB_FAUNA_JSON = _mode_values["PBDB_FAUNA_JSON"]
PBDB_FORMATIONS_JSON = _mode_values["PBDB_FORMATIONS_JSON"]
FORMATIONS_JSON = _mode_values["FORMATIONS_JSON"]
SNAPSHOTS_DIR = _mode_values["SNAPSHOTS_DIR"]
MASTER_CATALOG = _mode_values["MASTER_CATALOG"]
DELETED_REGISTRY = _mode_values["DELETED_REGISTRY"]
MIGRATIONS_FILE = _mode_values["MIGRATIONS_FILE"]
MODE_LOGS_DIR = _mode_values["MODE_LOGS_DIR"]


# ========================================================================
# Мастер-каталог: порядок полей и атомарная запись
# На запись — пять логических строк:
#   1) identity (asset_id / genus / species)
#   2) Wikipedia-поля вида
#   3) PBDB-поля вида
#   4) производство (статус, этап, авторы этапов, публикация, архив)
#   5) хэши (asset_hash / preview_hash)
# Находки (occurrences) в каталог не входят: они собираются в build_db.py
# из research-слоя (pbdb_fauna.json) и справочника formations.json.
# ========================================================================

CATALOG_IDENTITY_FIELDS = ["asset_id", "genus", "species"]

CATALOG_WIKI_FIELDS = [
    "taxon_status", "is_type", "is_extant", "clade",
    "geo_stage", "age_max", "age_min", "author", "year",
]

CATALOG_PBDB_FIELDS = ["pbdb_status", "type_specimen"]

CATALOG_PRODUCTION_FIELDS = [
    "m_status", "stage", "claimed_by",
    "skeletal_by", "mesh_by", "texture_by", "rig_by",
    "is_published", "is_archived",
]

CATALOG_HASH_FIELDS = ["asset_hash", "preview_hash"]

CATALOG_EXCLUDED_FIELDS = {"occurrences", "source_genus"}


def order_catalog_entry(entry):
    """Возвращает запись: identity → Wikipedia → PBDB → production → hashes → extras."""
    ordered = {}
    all_fields = (
        CATALOG_IDENTITY_FIELDS + CATALOG_WIKI_FIELDS
        + CATALOG_PBDB_FIELDS
        + CATALOG_PRODUCTION_FIELDS + CATALOG_HASH_FIELDS
    )
    for key in all_fields:
        if key in entry:
            ordered[key] = entry[key]
    for key, val in entry.items():
        if key not in ordered and key not in CATALOG_EXCLUDED_FIELDS:
            ordered[key] = val
    return ordered


def _catalog_kv_line(obj):
    return ", ".join(
        f"{json.dumps(str(k), ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
        for k, v in obj.items()
    )


def write_catalog(path, catalog):
    """Атомарно пишет каталог: identity, Wikipedia, PBDB, production, hashes."""
    entries = [order_catalog_entry(entry) for entry in catalog if isinstance(entry, dict)]
    entries.sort(key=lambda e: (bool(e.get("is_archived", False)), str(e.get("asset_id", "")).lower()))
    total = len(entries)

    lines = ["["]
    for idx, entry in enumerate(entries):
        identity = {k: entry[k] for k in CATALOG_IDENTITY_FIELDS if k in entry}
        wiki = {k: entry[k] for k in CATALOG_WIKI_FIELDS if k in entry}
        pbdb = {k: entry[k] for k in CATALOG_PBDB_FIELDS if k in entry}
        production = {k: entry[k] for k in CATALOG_PRODUCTION_FIELDS if k in entry}
        hashes = {k: entry[k] for k in CATALOG_HASH_FIELDS if k in entry}
        extras = {
            k: v for k, v in entry.items()
            if k not in identity and k not in wiki and k not in pbdb
            and k not in CATALOG_EXCLUDED_FIELDS
            and k not in production and k not in hashes
        }
        if extras:
            production.update(extras)

        blocks = []
        for group in (identity, wiki, pbdb, production, hashes):
            line = _catalog_kv_line(group)
            if line:
                blocks.append([f"        {line}"])

        lines.append("    {")
        for block_idx, block in enumerate(blocks):
            for line_idx, line in enumerate(block):
                if line_idx == len(block) - 1 and block_idx < len(blocks) - 1:
                    line = f"{line},"
                lines.append(line)
        lines.append("    }" + ("," if idx < total - 1 else ""))
    lines.append("]")

    text = "\n".join(lines) + "\n"

    dirname = os.path.dirname(path)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(text)
    os.replace(tmp_path, path)
