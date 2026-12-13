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
# Пользовательские настройки (режим, список, потоки, BRIEF_CONSOLE)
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
LOGS_DIR = os.path.join(os.getenv('LOCALAPPDATA', ''), 'PFL_Library', 'logs')

# БАЗОВЫЕ URL ВИКИПЕДИИ
BASE_WIKI_URL = "https://en.wikipedia.org"
GEO_WIKI_URL = f"{BASE_WIKI_URL}/wiki/Geologic_time_scale"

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

# НАСТРОЙКИ ИСТОЧНИКА PALEOFIL (PALEOFIL.COM)
PALEOFIL_BASE_URL = "http://www.paleofile.com/"
PALEOFIL_TAXALIST_PAGE = "Buttons/Taxalist.asp"
PALEOFIL_SETTINGS = {
    "dinosaurs": {
        "list_pages": [
            "Lists/Dinosaurlists/Theropodlist.asp",
            "Lists/Dinosaurlists/Sauropoda.asp",
            "Lists/Dinosaurlists/Ornithopodalist.asp",
            "Lists/Dinosaurlists/Armorlist.asp",
            "Lists/Dinosaurlists/Aves.asp",
        ],
        "dir_order": [
            "Dinosaurs/Theropods/",
            "Dinosaurs/Ornithopods/",
            "Dinosaurs/Sauropoda/",
            "Dinosaurs/Aves/",
            "Dinosaurs/Sauropoda/Armor/",
            "Dinosaurs/Armor/",
        ],
        "link_markers": ["/Dinosaurs/"],
    },
}

# ПРАВИЛА РАЗБОРА PALEOFIL: какие поля забирать и где они заканчиваются.
PALEOFIL_FIELD_KEY_TO_LABELS = {
    "holotype": ["Holotype"],
    "horizon": ["Horizon"],
    "locality": ["Locality", "Localitiy"],
}

PALEOFIL_FIELD_BOUNDARY_LABELS = [
    "Holotype", "Locality", "Localitiy",
    "Horizon", "Biostratigraphy", "Age", "Material", "Note", "Etymology",
    "Referred material", "Referred matrial", "Referred materials",
    "Referred mat.", "Taphonomy", "Discussion", "Comments", "Species", "Genus",
]

# НАСТРОЙКИ БАЗЫ ДАННЫХ (DATABASE)
DB_DIR = "database"
DB_NAME = "prehistoric_library.sqlite"
TABLE_GEOLOGY = "geological_time"  # Общая таблица геохронологии для всех групп

# ЕДИНЫЕ БАЗОВЫЕ ИМЕНА ПАПОК
CUSTOM_LISTS_DIR = "custom_lists"
RESEARCH_DATA_DIR = "research_data"
CATALOG_DIR = "catalog"

HISTORY_FILE = "project_history.txt"

# НАУЧНАЯ ИЕРАРХИЯ СТАТУСОВ (SCIENTIFIC WEIGHTS)
# 4 канонических статуса PFL
STATUS_WEIGHTS = {
    'nudum': 1,
    'dubious': 2,
    'provisional': 3,
    'valid': 4
}


def build_mode_values(mode):
    """Считает производные URL/таблицы/пути для выбранного RESEARCH_MODE."""
    current = WIKI_SETTINGS.get(mode, WIKI_SETTINGS["dinosaurs"])

    start_url = f"{BASE_WIKI_URL}/wiki/{current['start_article']}"

    raw_stop = current.get("stop_article")
    if isinstance(raw_stop, list):
        stop_url = [f"{BASE_WIKI_URL}/wiki/{s}" for s in raw_stop]
    elif isinstance(raw_stop, str):
        stop_url = f"{BASE_WIKI_URL}/wiki/{raw_stop}"
    else:
        stop_url = None

    storage_root = os.path.join(RESEARCH_DATA_DIR, mode)

    return {
        "WIKI_START_URL": start_url,
        "WIKI_STOP_URL": stop_url,
        "TAXONOMY_START_NODE": current.get("taxonomy_node", "Dinosauromorpha"),
        "TABLE_SPECIES": mode,
        "TABLE_TAXONOMY": f"{mode}_taxonomy",
        "STORAGE_ROOT": storage_root,
        "TABLES_DIR": os.path.join(storage_root, "tables"),
        "SNAPSHOTS_DIR": os.path.join(storage_root, "snapshots"),
        "MASTER_CATALOG": os.path.join(CATALOG_DIR, f"{mode}.json"),
        "DELETED_REGISTRY": os.path.join(storage_root, "deleted_registry.json"),
        "MIGRATIONS_FILE": os.path.join(storage_root, "known_migrations.json"),
    }


# Применяем производные значения под текущий режим из config.py
_mode_values = build_mode_values(config.RESEARCH_MODE)

WIKI_START_URL = _mode_values["WIKI_START_URL"]
WIKI_STOP_URL = _mode_values["WIKI_STOP_URL"]
TAXONOMY_START_NODE = _mode_values["TAXONOMY_START_NODE"]
TABLE_SPECIES = _mode_values["TABLE_SPECIES"]
TABLE_TAXONOMY = _mode_values["TABLE_TAXONOMY"]
STORAGE_ROOT = _mode_values["STORAGE_ROOT"]
TABLES_DIR = _mode_values["TABLES_DIR"]
SNAPSHOTS_DIR = _mode_values["SNAPSHOTS_DIR"]
MASTER_CATALOG = _mode_values["MASTER_CATALOG"]
DELETED_REGISTRY = _mode_values["DELETED_REGISTRY"]
MIGRATIONS_FILE = _mode_values["MIGRATIONS_FILE"]


# ========================================================================
# МАСТЕР-КАТАЛОГ: ПОРЯДОК ПОЛЕЙ И АТОМАРНАЯ ЗАПИСЬ
# На запись — шесть логических строк:
#   1) identity (asset_id / genus / species)
#   2) research-поля
#   3) Paleofile-поля (holotype / horizon / locality)
#   4) образцы и замеры (base_specimen / scale_specimen / length / volume / mass)
#   5) производство (статус, этап, авторы этапов, публикация, архив)
#   6) хэши (asset_hash / preview_hash)
# ========================================================================

CATALOG_IDENTITY_FIELDS = ["asset_id", "genus", "species"]

CATALOG_RESEARCH_FIELDS = [
    "taxon_status", "is_type", "is_extant", "clade",
    "geo_stage", "age_ma", "author", "year", "source_genus",
]

CATALOG_PALEOFIL_FIELDS = ["holotype", "horizon", "locality"]

CATALOG_SPECIMEN_FIELDS = [
    "base_specimen", "scale_specimen", "length", "volume", "mass",
]

CATALOG_PRODUCTION_FIELDS = [
    "m_status", "stage", "claimed_by",
    "skeletal_by", "mesh_by", "texture_by", "rig_by",
    "is_published", "is_archived",
]

CATALOG_HASH_FIELDS = ["asset_hash", "preview_hash"]


def order_catalog_entry(entry):
    """Возвращает запись: identity → research → paleofile → specimen → production → hashes → extras."""
    ordered = {}
    all_fields = (
        CATALOG_IDENTITY_FIELDS + CATALOG_RESEARCH_FIELDS + CATALOG_PALEOFIL_FIELDS
        + CATALOG_SPECIMEN_FIELDS + CATALOG_PRODUCTION_FIELDS + CATALOG_HASH_FIELDS
    )
    for key in all_fields:
        if key in entry:
            ordered[key] = entry[key]
    for key, val in entry.items():
        if key not in ordered:
            ordered[key] = val
    return ordered


def _catalog_kv_line(obj):
    return ", ".join(
        f"{json.dumps(str(k), ensure_ascii=False)}: {json.dumps(v, ensure_ascii=False)}"
        for k, v in obj.items()
    )


def write_catalog(path, catalog):
    """Атомарно пишет каталог: identity, research, specimen, production, hashes."""
    entries = [order_catalog_entry(entry) for entry in catalog if isinstance(entry, dict)]
    entries.sort(key=lambda e: (bool(e.get("is_archived", False)), str(e.get("asset_id", "")).lower()))
    total = len(entries)

    lines = ["["]
    for idx, entry in enumerate(entries):
        identity = {k: entry[k] for k in CATALOG_IDENTITY_FIELDS if k in entry}
        research = {k: entry[k] for k in CATALOG_RESEARCH_FIELDS if k in entry}
        paleofile = {k: entry[k] for k in CATALOG_PALEOFIL_FIELDS if k in entry}
        specimen = {k: entry[k] for k in CATALOG_SPECIMEN_FIELDS if k in entry}
        production = {k: entry[k] for k in CATALOG_PRODUCTION_FIELDS if k in entry}
        hashes = {k: entry[k] for k in CATALOG_HASH_FIELDS if k in entry}
        extras = {
            k: v for k, v in entry.items()
            if k not in identity and k not in research and k not in paleofile
            and k not in specimen and k not in production and k not in hashes
        }
        if extras:
            production.update(extras)

        groups = [g for g in (
            _catalog_kv_line(identity),
            _catalog_kv_line(research),
            _catalog_kv_line(paleofile),
            _catalog_kv_line(specimen),
            _catalog_kv_line(production),
            _catalog_kv_line(hashes),
        ) if g]

        lines.append("    {")
        for group_idx, group in enumerate(groups):
            comma = "," if group_idx < len(groups) - 1 else ""
            lines.append(f"        {group}{comma}")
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
