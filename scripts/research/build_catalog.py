import sys
sys.dont_write_bytecode = True

import os
import csv
import json
import re
import logging

# [1] ПОДГОТОВКА ПУТЕЙ И КОНФИГА
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

INPUT_CSV = os.path.join(BASE_DIR, internal_config.WIKI_FAUNA_SYNCED_CSV)
PBDB_DATA_PATH = os.path.join(BASE_DIR, internal_config.PBDB_FAUNA_JSON)
CATALOG_PATH = os.path.join(BASE_DIR, internal_config.MASTER_CATALOG)
MIGRATIONS_FILE = os.path.join(BASE_DIR, internal_config.MIGRATIONS_FILE)

LOG_FILE = os.path.join(internal_config.MODE_LOGS_DIR, "build_catalog.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)


def setup_logger():
    logger = logging.getLogger("build_catalog")
    logger.setLevel(logging.INFO)
    if logger.hasHandlers():
        logger.handlers.clear()
    handler = logging.FileHandler(LOG_FILE, mode='w', encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    logger.addHandler(handler)
    return logger


def clean(val):
    s = str(val if val is not None else "").strip()
    return "" if s == "-" else s


def normalize_taxon_status(val):
    s = clean(val)
    return "dubium" if s.lower() == "dubious" else s


def normalize_pbdb_status(val):
    s = clean(val)
    low = s.lower()
    if low == "not_found":
        return ""
    if low == "dubious":
        return "dubium"
    return s


def to_float_or_none(val):
    if val is None:
        return None
    s = str(val).strip()
    if not s or s == "-":
        return None
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def parse_age_range_text(val):
    if val is None:
        return None, None
    text = str(val).strip()
    if not text or text == "-":
        return None, None
    text = re.sub(r'[~≈?]', ' ', text.replace(',', ' '))
    numbers = re.findall(r'\d+(?:\.\d+)?', text)
    if not numbers:
        return None, None
    first = round(float(numbers[0]), 4)
    if len(numbers) == 1:
        return first, first
    second = round(float(numbers[1]), 4)
    return max(first, second), min(first, second)


def make_default_entry(genus, species):
    return {
        "asset_id": f"{genus}_{species}",
        "genus": genus,
        "species": species,
        # Wikipedia
        "taxon_status": "",
        "is_type": False,
        "is_extant": "",
        "clade": "",
        "geo_stage": "",
        "age_max": None,
        "age_min": None,
        "author": "",
        "year": None,
        # PBDB
        "pbdb_status": "",
        "type_specimen": "",
        # production
        "m_status": "free",
        "stage": "skeletal",
        "claimed_by": "",
        "skeletal_by": "",
        "mesh_by": "",
        "texture_by": "",
        "rig_by": "",
        "is_published": False,
        "is_archived": False,
        # hashes
        "asset_hash": "",
        "preview_hash": "",
    }


def normalize_entry(entry, genus, species):
    """Дополняет запись недостающими полями по схеме, сохраняя любые существующие доп. поля."""
    defaults = make_default_entry(genus, species)
    entry["genus"] = genus
    entry["species"] = species

    old_id = str(entry.get("asset_id") or "")
    if "__" in old_id:
        suffix = old_id.split("__", 1)[1]
        entry["asset_id"] = f"{genus}_{species}__{suffix}"
    else:
        entry["asset_id"] = f"{genus}_{species}"

    if "age_max" not in entry and "age_min" not in entry:
        legacy_age = entry.get("age_ma") or entry.get("age")
        if legacy_age not in (None, ""):
            entry["age_max"], entry["age_min"] = parse_age_range_text(legacy_age)

    for key, default_val in defaults.items():
        if key not in entry or entry[key] is None:
            if key != "year":
                entry[key] = default_val
        elif key in ("m_status", "stage") and str(entry[key]).strip() in ("", "-"):
            entry[key] = default_val

    for obsolete_key in (
        "wiki_age", "age_ma", "pbdb_age_ma",
        "base_specimen", "scale_specimen", "length", "volume", "mass",
        "holotype", "paratype", "neotype", "lectotype", "syntype",
        "horizon", "paleofile_age", "locality",
        "occurrences", "source_genus",
    ):
        entry.pop(obsolete_key, None)

    entry["taxon_status"] = normalize_taxon_status(entry.get("taxon_status"))
    entry["pbdb_status"] = normalize_pbdb_status(entry.get("pbdb_status"))
    entry["type_specimen"] = clean(entry.get("type_specimen"))

    if "year" not in entry:
        entry["year"] = None

    ordered = {}
    for key in defaults:
        ordered[key] = entry[key]
    for key, val in entry.items():
        if key not in ordered:
            ordered[key] = val

    return ordered


def load_json_safe(path, fallback):
    if not os.path.exists(path):
        return fallback
    try:
        with open(path, 'r', encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return fallback


def find_migrated_entry(genus, species, migrations, old_catalog_dict, consumed_keys):
    """Ищет старую запись в каталоге через known_migrations.json."""
    g_low = genus.lower()
    s_low = species.lower()

    for old_full_name, target_val in migrations.items():
        if not old_full_name or not target_val:
            continue

        old_key = " ".join(old_full_name.strip().split()).lower()
        if old_key in consumed_keys or old_key not in old_catalog_dict:
            continue

        old_parts = old_key.split()
        val_parts = str(target_val).strip().split()
        if len(old_parts) < 2 or not val_parts:
            continue

        if len(val_parts) == 1:
            target_genus = val_parts[0].lower()
            target_species = old_parts[-1].lower()
        else:
            target_genus = val_parts[0].lower()
            target_species = val_parts[1].lower()

        if target_genus == g_low and target_species == s_low:
            return old_key, old_catalog_dict[old_key]

    return None, None


def apply_research_fields(entry, row):
    entry["taxon_status"] = normalize_taxon_status(row.get("status"))
    entry["is_type"] = clean(row.get("is_type")).lower() == "true"
    entry["is_extant"] = clean(row.get("is_extant"))
    entry["clade"] = clean(row.get("clade"))
    entry["geo_stage"] = clean(row.get("stage"))
    entry["age_max"] = to_float_or_none(row.get("age_max"))
    entry["age_min"] = to_float_or_none(row.get("age_min"))
    if entry["age_max"] is None and entry["age_min"] is None:
        legacy_age = row.get("age_ma") or row.get("age")
        entry["age_max"], entry["age_min"] = parse_age_range_text(legacy_age)
    if (
        entry["age_max"] is not None
        and entry["age_min"] is not None
        and entry["age_max"] < entry["age_min"]
    ):
        entry["age_max"], entry["age_min"] = entry["age_min"], entry["age_max"]
    entry["author"] = clean(row.get("author"))

    y = re.search(r"\d{4}", str(row.get("year") or ""))
    entry["year"] = int(y.group(0)) if y else None


def apply_pbdb_fields(entry, pbdb_entry):
    if not isinstance(pbdb_entry, dict):
        entry["pbdb_status"] = ""
        entry["type_specimen"] = ""
        return

    entry["pbdb_status"] = normalize_pbdb_status(pbdb_entry.get("pbdb_status"))
    entry["type_specimen"] = clean(pbdb_entry.get("type_specimen"))


def build_catalog():
    logger = setup_logger()
    logger.info("--- SCRIPT START: BUILD_CATALOG ---")
    logger.info("Configuration loaded successfully")

    if config.BRIEF_CONSOLE:
        print("BUILD_CATALOG...", end=" ", flush=True)
    else:
        print("Starting script: BUILD_CATALOG")

    logger.info(f"Mode: {internal_config.ACTIVE_MODE}")

    if not os.path.exists(INPUT_CSV):
        msg = f"Research CSV not found: {INPUT_CSV}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    logger.info(f"Opening research source: {os.path.abspath(INPUT_CSV)}")

    if os.path.exists(CATALOG_PATH):
        logger.info(f"Opening existing catalog: {os.path.abspath(CATALOG_PATH)}")
    else:
        logger.info(f"Existing catalog not found, will create: {os.path.abspath(CATALOG_PATH)}")

    if os.path.exists(MIGRATIONS_FILE):
        logger.info(f"Opening migrations: {os.path.abspath(MIGRATIONS_FILE)}")
    else:
        logger.info(f"Migrations file not found, starting empty: {os.path.abspath(MIGRATIONS_FILE)}")

    pbdb_available = os.path.exists(PBDB_DATA_PATH)
    if pbdb_available:
        logger.info(f"Opening PBDB data: {os.path.abspath(PBDB_DATA_PATH)}")
    else:
        logger.info(f"PBDB data not found, keeping existing PBDB fields: {os.path.abspath(PBDB_DATA_PATH)}")

    try:
        with open(INPUT_CSV, 'r', encoding='utf-8-sig') as f:
            rows = list(csv.DictReader(f, delimiter=';'))
    except Exception as e:
        msg = f"Failed to read research CSV: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    logger.info(f"Detected {len(rows)} research species records")

    old_catalog = load_json_safe(CATALOG_PATH, [])
    if not isinstance(old_catalog, list):
        old_catalog = []

    migrations = load_json_safe(MIGRATIONS_FILE, {})
    if not isinstance(migrations, dict):
        migrations = {}

    pbdb_index = {}
    if pbdb_available:
        pbdb_raw = load_json_safe(PBDB_DATA_PATH, {})
        if isinstance(pbdb_raw, dict):
            for pbdb_key, pbdb_value in pbdb_raw.items():
                if isinstance(pbdb_value, dict):
                    pbdb_index[clean(pbdb_key).lower()] = pbdb_value
        logger.info(f"Loaded PBDB records: {len(pbdb_index)}")

    logger.info(f"Existing catalog entries: {len(old_catalog)}")
    logger.info(f"Known migrations: {len(migrations)}")

    old_catalog_dict = {}
    for item in old_catalog:
        g = clean(item.get("genus"))
        s = clean(item.get("species"))
        if g and s:
            old_catalog_dict[f"{g} {s}".lower()] = item

    new_catalog = []
    consumed_keys = set()
    seen_active = set()

    stats = {"total": 0, "new": 0, "migrated": 0, "resurrected": 0, "archived": 0, "kept": 0, "skipped": 0}

    total_rows = len(rows)
    for i, row in enumerate(rows, 1):
        if not config.BRIEF_CONSOLE:
            sys.stdout.write(f"\rBuilding catalog... [{i}/{total_rows}]")
            sys.stdout.flush()

        genus = clean(row.get("genus")).capitalize()
        species = clean(row.get("species")).lower()

        if not genus or not species or species == "-":
            stats["skipped"] += 1
            continue

        key = f"{genus} {species}".lower()
        if key in seen_active:
            continue
        seen_active.add(key)

        entry = old_catalog_dict.get(key)
        if entry is not None:
            consumed_keys.add(key)
            if entry.get("is_archived", False):
                entry["is_archived"] = False
                stats["resurrected"] += 1
                logger.warning(f"[RESURRECTED] {genus} {species}")
        else:
            old_key, migrated_entry = find_migrated_entry(genus, species, migrations, old_catalog_dict, consumed_keys)
            if migrated_entry is not None:
                consumed_keys.add(old_key)
                entry = migrated_entry
                entry["is_archived"] = False
                stats["migrated"] += 1
                logger.warning(f"[MIGRATED] {old_key} -> {genus} {species}")
            else:
                entry = make_default_entry(genus, species)
                stats["new"] += 1
                logger.info(f"[NEW] {genus} {species}")

        apply_research_fields(entry, row)
        if pbdb_available:
            apply_pbdb_fields(entry, pbdb_index.get(key))
        new_catalog.append(normalize_entry(entry, genus, species))
        stats["total"] += 1

    if not config.BRIEF_CONSOLE and total_rows:
        print()

    full_mode = not getattr(config, "USE_CUSTOM_LIST", False)

    for old_key, old_item in old_catalog_dict.items():
        if old_key in consumed_keys:
            continue

        g = clean(old_item.get("genus")).capitalize()
        s = clean(old_item.get("species")).lower()
        if not g or not s:
            continue

        if full_mode:
            was_archived = bool(old_item.get("is_archived", False))
            old_item["is_archived"] = True
            new_catalog.append(normalize_entry(old_item, g, s))
            stats["archived"] += 1
            if not was_archived:
                logger.warning(f"[ARCHIVED] {g} {s} (missing in research, metadata preserved)")
        else:
            new_catalog.append(normalize_entry(old_item, g, s))
            stats["kept"] += 1

    try:
        internal_config.write_catalog(CATALOG_PATH, new_catalog)
    except Exception as e:
        msg = f"Failed to save catalog JSON: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    summary = (
        f"Active: {stats['total']}, New: {stats['new']}, Migrated: {stats['migrated']}, "
        f"Resurrected: {stats['resurrected']}, Archived: {stats['archived']}, Kept: {stats['kept']}"
    )

    logger.info("=== FINAL CATALOG REPORT ===")
    report_sections = [
        ('NEW', stats['new'], logging.INFO),
        ('MIGRATED', stats['migrated'], logging.WARNING),
        ('RESURRECTED', stats['resurrected'], logging.WARNING),
        ('ARCHIVED', stats['archived'], logging.WARNING),
        ('KEPT', stats['kept'], logging.INFO),
        ('SKIPPED', stats['skipped'], logging.WARNING),
    ]
    for idx, (title, count, level) in enumerate(report_sections, 1):
        use_level = level if count else logging.INFO
        logger.log(use_level, f"[{idx}] {title} ({count})")
    logger.info(f"Active total: {stats['total']}")
    logger.info(f"Catalog build completed. {summary}")
    logger.info(f"Catalog saved to: {os.path.abspath(CATALOG_PATH)}")
    logger.info("--- SCRIPT END: BUILD_CATALOG ---")

    if config.BRIEF_CONSOLE:
        print(f"Catalog saved ({stats['total']} species)")
    else:
        print("Catalog build completed.")
        print(summary)
        print(f"Catalog saved to: {os.path.abspath(CATALOG_PATH)}")
        print("Script ended: BUILD_CATALOG")

    return True


if __name__ == "__main__":
    ok = build_catalog()
    if not ok:
        sys.exit(1)
