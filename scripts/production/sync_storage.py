import sys
sys.dont_write_bytecode = True

import os
import json
import argparse
import logging

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.append(os.path.join(BASE_DIR, "scripts"))

import config
import internal_config
from production import storage_transport

CATALOG_PATH = os.path.join(BASE_DIR, internal_config.MASTER_CATALOG)
MIGRATIONS_FILE = os.path.join(BASE_DIR, internal_config.MIGRATIONS_FILE)
DELETED_REGISTRY = os.path.join(BASE_DIR, internal_config.DELETED_REGISTRY)

LOG_FILE = os.path.join(internal_config.LOGS_DIR, "sync_storage.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

logger = logging.getLogger("sync_storage")
logger.setLevel(logging.INFO)
if logger.hasHandlers():
    logger.handlers.clear()
handler = logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8")
handler.setFormatter(logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
logger.addHandler(handler)


def load_json(path, fallback):
    if not os.path.exists(path):
        return fallback
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return fallback


def normalize_full_name(full_name):
    return " ".join(str(full_name or "").strip().split()).lower()


def parse_asset_name(full_name):
    parts = str(full_name or "").strip().split()
    if len(parts) < 2:
        return None
    genus = parts[0].capitalize()
    species = parts[-1].lower()
    return f"{genus}_{species}", genus


def build_name_index(catalog):
    """Индекс 'Genus species' (lower) -> (asset_id, genus) по мастер-каталогу."""
    index = {}
    for entry in catalog:
        if not isinstance(entry, dict):
            continue
        genus = str(entry.get("genus") or "").strip()
        species = str(entry.get("species") or "").strip()
        asset_id = str(entry.get("asset_id") or "").strip()
        if genus and species and asset_id:
            index[f"{genus} {species}".lower()] = (asset_id, genus)
    return index


def migration_targets(old_full_name, target_value, name_index):
    value_parts = str(target_value or "").strip().split()
    if not value_parts:
        return None

    old_lookup = name_index.get(normalize_full_name(old_full_name))
    if old_lookup is not None:
        old_asset_id, old_genus = old_lookup
        old_species = old_asset_id.split("_", 1)[1] if "_" in old_asset_id else ""
    else:
        parsed = parse_asset_name(old_full_name)
        if parsed is None:
            return None
        old_asset_id, old_genus = parsed
        old_species = old_asset_id.split("_", 1)[1]

    new_genus_raw = value_parts[0]
    new_species = old_species if len(value_parts) == 1 else value_parts[1].lower()
    new_lookup = name_index.get(normalize_full_name(f"{new_genus_raw} {new_species}"))
    if new_lookup is not None:
        new_asset_id, new_genus = new_lookup
    else:
        new_genus = new_genus_raw.capitalize()
        new_asset_id = f"{new_genus}_{new_species}"

    return old_asset_id, old_genus, new_asset_id, new_genus


def key_state(key, normal_keys, archived_keys):
    """False — в обычном хранилище, True — в _archived, None — нигде."""
    if key in normal_keys:
        return False
    if key in archived_keys:
        return True
    return None


def split_catalog(catalog):
    active = {}
    archived = {}
    for entry in catalog:
        if not isinstance(entry, dict):
            continue
        asset_id = str(entry.get("asset_id") or "").strip()
        if not asset_id:
            continue
        genus = str(entry.get("genus") or "").strip()
        if entry.get("is_archived", False):
            archived[asset_id] = genus
        else:
            active[asset_id] = genus
    return active, archived


def run(apply_changes):
    mode = config.RESEARCH_MODE.upper()
    logger.info("--- SCRIPT START: SYNC_STORAGE ---")
    logger.info(f"Mode: {mode} | Backend: {storage_transport.STORAGE_BACKEND} | Apply: {apply_changes}")

    catalog_raw = load_json(CATALOG_PATH, [])
    if not isinstance(catalog_raw, list):
        catalog_raw = []
    active, archived = split_catalog(catalog_raw)
    name_index = build_name_index(catalog_raw)
    normal_keys = storage_transport.list_asset_keys(archived=False)
    archived_keys = storage_transport.list_asset_keys(archived=True)

    migrations_raw = load_json(MIGRATIONS_FILE, {})
    if not isinstance(migrations_raw, dict):
        migrations_raw = {}

    registry_raw = load_json(DELETED_REGISTRY, [])
    if isinstance(registry_raw, dict):
        registry_names = list(registry_raw.keys())
    elif isinstance(registry_raw, list):
        registry_names = registry_raw
    else:
        registry_names = []

    if not apply_changes:
        print(f"DRY-RUN (mode: {mode}, backend: {storage_transport.STORAGE_BACKEND}). Use --apply to change files.")
    print(f"Catalog: {CATALOG_PATH}")
    print(f"Migrations: {MIGRATIONS_FILE}")
    print(f"Deleted registry: {DELETED_REGISTRY}")

    stats = {"moved": 0, "archived": 0, "restored": 0, "skipped": 0, "failed": 0}

    # [1] Переименования родов из known_migrations.json
    for old_full_name, target_value in migrations_raw.items():
        targets = migration_targets(old_full_name, target_value, name_index)
        if targets is None:
            stats["skipped"] += 1
            continue
        old_asset_id, old_genus, new_asset_id, new_genus = targets
        old_key = (old_asset_id, old_genus)
        new_key = (new_asset_id, new_genus)

        state = key_state(old_key, normal_keys, archived_keys)
        if state is None:
            stats["skipped"] += 1
            continue
        if old_asset_id == new_asset_id:
            stats["skipped"] += 1
            continue
        state_keys = archived_keys if state else normal_keys
        if new_key in state_keys:
            stats["skipped"] += 1
            logger.warning(f"[SKIP] {old_asset_id} -> {new_asset_id}: target already exists")
            continue

        action = f"move {old_asset_id} -> {new_asset_id}" + (" (_archived)" if state else "")
        print(f"[MOVE] {action}")
        logger.info(f"[MOVE] {action}")
        stats["moved"] += 1
        if apply_changes:
            ok, msg = storage_transport.move_asset(
                old_asset_id, old_genus, new_asset_id, new_genus, archived=state
            )
            if ok:
                state_keys.discard(old_key)
                state_keys.add(new_key)
                logger.info(f"[OK] {msg}")
            else:
                stats["moved"] -= 1
                stats["failed"] += 1
                logger.error(f"[FAIL] {msg}")
                print(f"[ERROR] {msg}")

    # [2] Архивация: каталог (is_archived) + имена из deleted_registry.json
    archive_targets = dict(archived)
    known_ids = set(active) | set(archived)
    for full_name in registry_names:
        found = name_index.get(normalize_full_name(full_name))
        if found is not None:
            asset_id, genus = found
        else:
            parsed = parse_asset_name(full_name)
            if parsed is None:
                continue
            asset_id, genus = parsed
        if asset_id in known_ids:
            continue
        archive_targets.setdefault(asset_id, genus)

    for asset_id, genus in archive_targets.items():
        key = (asset_id, genus)
        if key in archived_keys:
            continue
        if key not in normal_keys:
            stats["skipped"] += 1
            continue

        print(f"[ARCHIVE] {asset_id}")
        logger.info(f"[ARCHIVE] {asset_id}")
        stats["archived"] += 1
        if apply_changes:
            ok, msg = storage_transport.archive_asset(asset_id, genus)
            if ok:
                normal_keys.discard(key)
                archived_keys.add(key)
                logger.info(f"[OK] {msg}")
            else:
                stats["archived"] -= 1
                stats["failed"] += 1
                logger.error(f"[FAIL] {msg}")
                print(f"[ERROR] {msg}")

    # [3] Восстановление: активная запись каталога, но файлы лежат в _archived
    for asset_id, genus in active.items():
        key = (asset_id, genus)
        if key in normal_keys:
            continue
        if key not in archived_keys:
            continue

        print(f"[RESTORE] {asset_id}")
        logger.info(f"[RESTORE] {asset_id}")
        stats["restored"] += 1
        if apply_changes:
            ok, msg = storage_transport.restore_asset(asset_id, genus)
            if ok:
                archived_keys.discard(key)
                normal_keys.add(key)
                logger.info(f"[OK] {msg}")
            else:
                stats["restored"] -= 1
                stats["failed"] += 1
                logger.error(f"[FAIL] {msg}")
                print(f"[ERROR] {msg}")

    summary = (
        f"Moved: {stats['moved']}, Archived: {stats['archived']}, "
        f"Restored: {stats['restored']}, Skipped: {stats['skipped']}, Failed: {stats['failed']}"
    )
    logger.info(f"Sync completed. {summary}")
    logger.info(f"Log saved to: {os.path.abspath(LOG_FILE)}")
    logger.info("--- SCRIPT END: SYNC_STORAGE ---")

    print()
    print("Sync completed." if apply_changes else "Dry-run completed.")
    print(summary)
    print(f"Log saved to: {os.path.abspath(LOG_FILE)}")
    print("Script ended: SYNC_STORAGE")
    return 0 if stats["failed"] == 0 else 1


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Move renamed assets and archive/restore LOST assets in local or HF storage."
    )
    parser.add_argument("--apply", action="store_true", help="Actually modify storage (default: dry-run).")
    args = parser.parse_args()

    print("Starting script: SYNC_STORAGE")
    sys.exit(run(args.apply))
