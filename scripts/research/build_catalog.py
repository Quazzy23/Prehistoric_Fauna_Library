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
DATA_ROOT = os.path.join(BASE_DIR, internal_config.TABLES_DIR)

INPUT_CSV = os.path.join(DATA_ROOT, "final_fauna.csv")
PALEOFIL_CSV = os.path.join(DATA_ROOT, "paleofile_data.csv")
CATALOG_PATH = os.path.join(BASE_DIR, internal_config.MASTER_CATALOG)
MIGRATIONS_FILE = os.path.join(BASE_DIR, internal_config.MIGRATIONS_FILE)

LOG_FILE = os.path.join(internal_config.LOGS_DIR, "build_catalog.log")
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


def make_default_entry(genus, species):
    return {
        "asset_id": f"{genus}_{species}",
        "genus": genus,
        "species": species,
        # production
        "m_status": "free",
        "stage": "skeletal",
        "claimed_by": "",
        "base_specimen": "",
        "scale_specimen": "",
        "length": None,
        "volume": None,
        "mass": None,
        "skeletal_by": "",
        "mesh_by": "",
        "texture_by": "",
        "rig_by": "",
        "is_published": False,
        "asset_hash": "",
        "preview_hash": "",
        "is_archived": False,
        # research
        "taxon_status": "",
        "is_type": False,
        "is_extant": "",
        "clade": "",
        "geo_stage": "",
        "age_ma": "",
        "author": "",
        "year": None,
        "source_genus": "",
        "holotype": "",
        "horizon": "",
        "locality": "",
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

    for key, default_val in defaults.items():
        if key not in entry or entry[key] is None:
            if key not in ("length", "volume", "mass", "year"):
                entry[key] = default_val
        elif key in ("m_status", "stage") and str(entry[key]).strip() in ("", "-"):
            entry[key] = default_val

    for key in ("length", "volume", "mass", "year"):
        if key not in entry:
            entry[key] = None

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


def load_paleofile_data(path):
    """Loads Paleofile enrichment keyed by (genus, species)."""
    data = {}
    if not os.path.exists(path):
        return data

    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            reader = csv.DictReader(f, delimiter=";")
            for row in reader:
                genus = clean(row.get("genus"))
                species = clean(row.get("species"))
                if not genus or not species:
                    continue
                if clean(row.get("status")) != "found":
                    continue
                key = (genus.lower(), species.lower())
                data[key] = {
                    "holotype": clean(row.get("holotype")),
                    "horizon": clean(row.get("horizon")),
                    "locality": clean(row.get("locality")),
                }
    except Exception as e:
        logging.warning(f"Failed to read Paleofile CSV: {e}")

    return data


def apply_paleofile_fields(entry, paleofile_row):
    # Remove the deprecated field from catalogs built by older versions.
    entry.pop("paleofile_age", None)

    if not paleofile_row:
        return

    for key in ("holotype", "horizon", "locality"):
        value = clean(paleofile_row.get(key))
        if value:
            entry[key] = value


def apply_research_fields(entry, row):
    entry["taxon_status"] = clean(row.get("status"))
    entry["is_type"] = clean(row.get("is_type")).lower() == "true"
    entry["is_extant"] = clean(row.get("is_extant"))
    entry["clade"] = clean(row.get("clade"))
    entry["geo_stage"] = clean(row.get("stage"))
    entry["age_ma"] = clean(row.get("age"))
    entry["author"] = clean(row.get("author"))

    y = re.search(r"\d{4}", str(row.get("year") or ""))
    entry["year"] = int(y.group(0)) if y else None

    entry["source_genus"] = clean(row.get("source_genus"))


def build_catalog():
    logger = setup_logger()
    logger.info("--- SCRIPT START: BUILD_CATALOG ---")
    logger.info("Configuration loaded successfully")

    if config.BRIEF_CONSOLE:
        print("BUILD_CATALOG...", end=" ", flush=True)
    else:
        print("Starting script: BUILD_CATALOG")

    logger.info(f"Mode: {config.RESEARCH_MODE}")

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

    paleofile_data = load_paleofile_data(PALEOFIL_CSV)
    if os.path.exists(PALEOFIL_CSV):
        logger.info(f"Paleofile enrichment records: {len(paleofile_data)}")
    else:
        logger.info("Paleofile enrichment file not found, continuing without it")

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
        apply_paleofile_fields(entry, paleofile_data.get((genus.lower(), species.lower())))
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
        print(f"\n[ERROR] {msg}")
        return False

    summary = (
        f"Active: {stats['total']}, New: {stats['new']}, Migrated: {stats['migrated']}, "
        f"Resurrected: {stats['resurrected']}, Archived: {stats['archived']}, Kept: {stats['kept']}"
    )

    logger.info("=== FINAL CATALOG REPORT ===")
    logger.info(f"[1] NEW ({stats['new']})")
    logger.info(f"[2] MIGRATED ({stats['migrated']})")
    logger.info(f"[3] RESURRECTED ({stats['resurrected']})")
    logger.info(f"[4] ARCHIVED ({stats['archived']})")
    logger.info(f"[5] KEPT ({stats['kept']})")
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
