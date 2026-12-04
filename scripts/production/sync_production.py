import sys
sys.dont_write_bytecode = True

import os
import json
import sqlite3
import logging

# [1] ПОДГОТОВКА ПУТЕЙ И КОНФИГА
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

DB_PATH = os.path.join(BASE_DIR, config.DB_DIR, config.DB_NAME)
CATALOG_PATH = os.path.join(BASE_DIR, config.MASTER_CATALOG)
MIGRATIONS_FILE = os.path.join(BASE_DIR, config.MIGRATIONS_FILE)

LOG_FILE = os.path.join(config.LOGS_DIR, "sync_production.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)


def setup_logger():
    logger = logging.getLogger("sync_production")
    logger.setLevel(logging.INFO)
    if logger.hasHandlers():
        logger.handlers.clear()
    handler = logging.FileHandler(LOG_FILE, mode='w', encoding='utf-8')
    handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
    logger.addHandler(handler)
    return logger


def make_default_entry(genus, species):
    return {
        "asset_id": f"{genus}_{species}",
        "genus": genus,
        "species": species,
        "m_status": "free",
        "stage": "skeletal",
        "claimed_by": "",
        "base_specimen": "",
        "scale_specimen": "",
        "length": None,
        "mass": None,
        "skeletal_by": "",
        "mesh_by": "",
        "texture_by": "",
        "rig_by": "",
        "is_published": False,
        "asset_hash": "",
        "preview_hash": "",
        "is_archived": False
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
            if key not in ("length", "mass"):
                entry[key] = default_val
        elif key in ("m_status", "stage") and str(entry[key]).strip() in ("", "-"):
            entry[key] = default_val

    if "length" not in entry:
        entry["length"] = None
    if "mass" not in entry:
        entry["mass"] = None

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
    """
    Ищет старую запись в каталоге через known_migrations.json.
    Поддерживает:
      - {"OldGenus species": "NewGenus"}
      - {"OldGenus old_species": "NewGenus new_species"}
    """
    g_low = genus.lower()
    s_low = species.lower()

    for old_full_name, target_val in migrations.items():
        if not old_full_name or not target_val:
            continue

        old_key = " ".join(old_full_name.strip().split()).lower()
        if old_key in consumed_keys or old_key not in old_catalog_dict:
            continue

        old_parts = old_key.split()
        val_parts = target_val.strip().split()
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


def sync_production():
    logger = setup_logger()
    logger.info("--- SCRIPT START: SYNC_PRODUCTION ---")

    if config.BRIEF_CONSOLE:
        print("SYNC_PRODUCTION...", end=" ", flush=True)
    else:
        print("Starting script: SYNC_PRODUCTION")

    if getattr(config, "USE_CUSTOM_LIST", False):
        logger.info("Syncing in partial list mode (USE_CUSTOM_LIST=True)")

    logger.info(f"Mode: {config.RESEARCH_MODE}")
    logger.info(f"Opening database source: {os.path.abspath(DB_PATH)}")

    if not os.path.exists(DB_PATH):
        msg = f"Database not found: {DB_PATH}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    # 1. Чтение видов напрямую из SQLite
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()

        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (config.TABLE_SPECIES,)
        )
        if not cursor.fetchone():
            conn.close()
            msg = f"Table [{config.TABLE_SPECIES}] not found in {DB_PATH}. Run research pipeline first."
            logger.error(msg)
            print(f"[ERROR] {msg}")
            return False

        cursor.execute(f"SELECT genus, species FROM [{config.TABLE_SPECIES}] ORDER BY id")
        db_rows = cursor.fetchall()
        conn.close()
    except Exception as e:
        msg = f"Database read error: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    logger.info(f"Detected {len(db_rows)} rows in table [{config.TABLE_SPECIES}]")

    # 2. Загрузка существующего каталога и миграций
    old_catalog = load_json_safe(CATALOG_PATH, [])
    if not isinstance(old_catalog, list):
        old_catalog = []

    migrations = load_json_safe(MIGRATIONS_FILE, {})
    if not isinstance(migrations, dict):
        migrations = {}

    old_catalog_dict = {}
    for item in old_catalog:
        g = str(item.get("genus", "")).strip()
        s = str(item.get("species", "")).strip()
        if g and s:
            old_catalog_dict[f"{g} {s}".lower()] = item

    new_catalog = []
    consumed_keys = set()
    seen_active = set()

    stats = {
        "total": 0,
        "new": 0,
        "migrated": 0,
        "resurrected": 0,
        "archived": 0,
        "skipped": 0
    }

    total_rows = len(db_rows)
    if not config.BRIEF_CONSOLE:
        print(f"Total species in database: {total_rows}")

    # 3. Синхронизация активных видов из БД
    for i, (raw_genus, raw_species) in enumerate(db_rows, 1):
        if not config.BRIEF_CONSOLE:
            sys.stdout.write(f"\rSyncing... [{i}/{total_rows}]")
            sys.stdout.flush()

        genus = str(raw_genus or "").strip().capitalize()
        species = str(raw_species or "").strip().lower()

        if not genus or not species or species == "-":
            stats["skipped"] += 1
            logger.warning(f"[SKIPPED] Invalid species record in DB: genus='{raw_genus}', species='{raw_species}'")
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
                logger.warning(f"[RESURRECTED] {genus} {species} (production data restored)")
            else:
                logger.info(f"[OK] {genus} {species} | {entry.get('m_status', 'free')} | {entry.get('stage', 'skeletal')}")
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
                logger.info(f"[NEW] {genus} {species} | free | skeletal")

        clean_entry = normalize_entry(entry, genus, species)
        new_catalog.append(clean_entry)
        stats["total"] += 1

    # 4. Сохраняем пропавшие записи с флагом is_archived = True (только при полном прогоне)
    if not getattr(config, "USE_CUSTOM_LIST", False):
        for old_key, old_item in old_catalog_dict.items():
            if old_key in consumed_keys:
                continue

            g = str(old_item.get("genus", "")).strip().capitalize()
            s = str(old_item.get("species", "")).strip().lower()
            if not g or not s:
                continue

            was_archived = bool(old_item.get("is_archived", False))
            old_item["is_archived"] = True
            clean_archived = normalize_entry(old_item, g, s)
            new_catalog.append(clean_archived)
            stats["archived"] += 1

            if not was_archived:
                logger.warning(f"[ARCHIVED] {g} {s} (missing in DB, metadata preserved)")

    # 5. Атомарная запись species_catalog.json
    try:
        os.makedirs(os.path.dirname(CATALOG_PATH), exist_ok=True)
        tmp_path = f"{CATALOG_PATH}.tmp"
        with open(tmp_path, 'w', encoding='utf-8') as jf:
            jf.write("[\n")
            for idx, item in enumerate(new_catalog):
                line = json.dumps(item, ensure_ascii=False)
                comma = "," if idx < len(new_catalog) - 1 else ""
                jf.write(f"    {line}{comma}\n")
            jf.write("]")
        os.replace(tmp_path, CATALOG_PATH)
    except Exception as e:
        msg = f"Failed to save catalog JSON: {e}"
        logger.error(msg)
        print(f"\n[ERROR] {msg}")
        return False

    summary = (
        f"Active: {stats['total']}, New: {stats['new']}, Migrated: {stats['migrated']}, "
        f"Resurrected: {stats['resurrected']}, Archived: {stats['archived']}"
    )
    logger.info(f"Catalog synced. {summary}")
    logger.info(f"Data saved to {os.path.abspath(CATALOG_PATH)}")
    logger.info("--- SCRIPT END: SYNC_PRODUCTION ---")

    if config.BRIEF_CONSOLE:
        print(f"OK ({summary})")
    else:
        print()
        print("Production catalog sync completed.")
        print(summary)
        print(f"Data saved to {os.path.abspath(CATALOG_PATH)}")
        print("Script ended: SYNC_PRODUCTION")

    return True


if __name__ == "__main__":
    ok = sync_production()
    if not ok:
        sys.exit(1)