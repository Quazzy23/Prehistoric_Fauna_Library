import sys
import os
import shutil
import sqlite3

# [0] СИСТЕМНЫЕ НАСТРОЙКИ
sys.dont_write_bytecode = True

# Подтягиваем конфиг
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.append(os.path.join(BASE_DIR, "scripts"))
import internal_config
from production import storage_transport

# --- ПУТИ БЕРУТСЯ СТРОГО И ИСКЛЮЧИТЕЛЬНО ИЗ CONFIG.PY ---
RESEARCH_DATA_DIR = os.path.join(BASE_DIR, internal_config.RESEARCH_DATA_DIR)
CATALOG_DIR = os.path.join(BASE_DIR, internal_config.CATALOG_DIR)

DB_DIR = os.path.join(BASE_DIR, internal_config.DB_DIR)
DB_FILE = os.path.join(DB_DIR, internal_config.DB_NAME)

MODELS_ROOT = os.path.join(BASE_DIR, "models")
STORAGE_MOCK_DIR = os.path.join(BASE_DIR, "storage_mock")
LOGS_DIR = internal_config.LOGS_DIR

HISTORY_FILES = [
    os.path.join(BASE_DIR, internal_config.HISTORY_FILE)
]

# ==============================================================================
# ВСПОМОГАТЕЛЬНЫЕ ФУНКЦИИ ПРОВЕРКИ И УДАЛЕНИЯ
# ==============================================================================

def is_junction(path):
    if not os.path.exists(path): 
        return False
    try:
        return bool(os.lstat(path).st_file_attributes & 1024)
    except:
        return False

def get_rel_path(path):
    try:
        return os.path.relpath(path, BASE_DIR).replace('/', '\\')
    except ValueError:
        return os.path.abspath(path).replace('/', '\\')

def silent_delete(path):
    rel = get_rel_path(path)
    if not os.path.exists(path):
        return False
    try:
        if is_junction(path):
            return False 
        
        if os.path.isdir(path):
            shutil.rmtree(path)
        else:
            os.remove(path)
        print(f"removed: {rel}")
        return True
    except Exception as e:
        print(f"error: {rel} ({e})")
        return False

def _remove_empty_log_dirs(root):
    if not os.path.isdir(root):
        return
    for dirpath, dirnames, filenames in os.walk(root, topdown=False):
        if os.path.abspath(dirpath) == os.path.abspath(root):
            continue
        try:
            if not os.listdir(dirpath):
                os.rmdir(dirpath)
        except OSError:
            pass


def clean_logs(target_mode=None):
    if not os.path.exists(LOGS_DIR):
        return

    if target_mode and target_mode != "all":
        roots = [os.path.join(LOGS_DIR, target_mode)]
    else:
        roots = [LOGS_DIR]

    for root in roots:
        if not os.path.exists(root):
            continue
        for dirpath, _dirnames, filenames in os.walk(root):
            for filename in filenames:
                if not filename.lower().endswith(".log"):
                    continue
                path = os.path.join(dirpath, filename)
                rel = os.path.relpath(path, os.path.dirname(LOGS_DIR)).replace("/", "\\")
                try:
                    os.remove(path)
                    print(f"removed: {rel}")
                except Exception as e:
                    print(f"error: {rel} ({e})")

    if target_mode and target_mode != "all":
        target_root = os.path.join(LOGS_DIR, target_mode)
        _remove_empty_log_dirs(target_root)
        if os.path.isdir(target_root) and not os.listdir(target_root):
            try:
                os.rmdir(target_root)
            except OSError:
                pass
    else:
        _remove_empty_log_dirs(LOGS_DIR)

def clean_db_tables(target_mode, db_path):
    if not os.path.exists(db_path):
        return

    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        target_tables = list(internal_config.mode_table_names(target_mode).values())

        for t_name in target_tables:
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (t_name,))
            if cursor.fetchone():
                cursor.execute(f"DROP TABLE IF EXISTS [{t_name}]")
                try:
                    cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (t_name,))
                except sqlite3.OperationalError:
                    pass
                print(f"removed: DB table '{t_name}' in {os.path.basename(db_path)}")

        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (internal_config.TABLE_FORMATIONS,),
        )
        if cursor.fetchone():
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
            occurrence_tables = [
                name for (name,) in cursor.fetchall() if name.endswith("_occurrences")
            ]
            referenced = set()
            for table_name in occurrence_tables:
                cursor.execute(
                    f"SELECT DISTINCT TRIM(formation) FROM [{table_name}] "
                    "WHERE formation IS NOT NULL AND TRIM(formation) <> ''"
                )
                referenced.update(
                    str(formation).strip()
                    for (formation,) in cursor.fetchall()
                    if formation is not None and str(formation).strip()
                )
            if referenced:
                cursor.execute(f"SELECT formation FROM [{internal_config.TABLE_FORMATIONS}]")
                stale = [
                    str(formation)
                    for (formation,) in cursor.fetchall()
                    if str(formation) not in referenced
                ]
                if stale:
                    cursor.executemany(
                        f"DELETE FROM [{internal_config.TABLE_FORMATIONS}] WHERE formation = ?",
                        [(formation,) for formation in stale],
                    )
                    print(
                        f"removed: {len(stale)} stale DB formations in {os.path.basename(db_path)}"
                    )
            else:
                cursor.execute(f"DROP TABLE [{internal_config.TABLE_FORMATIONS}]")
                print(
                    f"removed: empty DB table '{internal_config.TABLE_FORMATIONS}' "
                    f"in {os.path.basename(db_path)}"
                )

        conn.commit()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        remaining = [r[0] for r in cursor.fetchall()]
        conn.close()

        if not remaining or (len(remaining) == 1 and remaining[0] == internal_config.TABLE_GEOLOGY):
            silent_delete(os.path.dirname(db_path))

    except Exception as e:
        print(f"error: database access ({e})")


# ==============================================================================
# АДАПТИВНЫЙ СКАНЕР РЕАЛЬНОГО СОСТОЯНИЯ ДИСКА (DISCOVERY ENGINE)
# ==============================================================================

def get_existing_research_modes():
    existing = set()

    if os.path.exists(RESEARCH_DATA_DIR):
        for item in os.listdir(RESEARCH_DATA_DIR):
            if item == "_shared":
                continue
            p = os.path.join(RESEARCH_DATA_DIR, item)
            if os.path.isdir(p) and os.listdir(p):
                existing.add(item)

    if os.path.exists(DB_FILE):
        try:
            conn = sqlite3.connect(DB_FILE)
            cursor = conn.cursor()
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name NOT LIKE 'sqlite_%' AND name != ?",
                (internal_config.TABLE_GEOLOGY,),
            )
            for (table_name,) in cursor.fetchall():
                if table_name in ("occurrences", internal_config.TABLE_FORMATIONS):
                    continue
                matched = False
                for suffix in internal_config.MODE_TABLE_SUFFIXES:
                    marker = f"_{suffix}"
                    if table_name.endswith(marker):
                        mode_clean = table_name[:-len(marker)]
                        if mode_clean:
                            existing.add(mode_clean)
                        matched = True
                        break
                if not matched:
                    existing.add(table_name)
            conn.close()
        except:
            pass

    return sorted(list(existing))

def get_existing_catalog_modes():
    existing = set()
    if os.path.exists(CATALOG_DIR):
        for item in os.listdir(CATALOG_DIR):
            cat_file = os.path.join(CATALOG_DIR, item)
            if os.path.isfile(cat_file) and item.lower().endswith(".json"):
                existing.add(item[:-5])
    return sorted(list(existing))

def get_existing_models_modes():
    if not os.path.exists(MODELS_ROOT):
        return []
    try:
        items = os.listdir(MODELS_ROOT)
        return sorted([it for it in items if os.path.isdir(os.path.join(MODELS_ROOT, it))])
    except:
        return []

def has_history_files():
    return any(os.path.exists(f) for f in HISTORY_FILES)

def has_logs():
    if not os.path.exists(LOGS_DIR):
        return False
    for _dirpath, _dirnames, filenames in os.walk(LOGS_DIR):
        if any(f.lower().endswith(".log") for f in filenames):
            return True
    return False


# ==============================================================================
# ИНТЕРАКТИВНОЕ АДАПТИВНОЕ МЕНЮ
# ==============================================================================

def select_from_existing(title, existing_items):
    if not existing_items:
        return None

    print(f"\n--- {title} ---")
    print("a. ALL (Global)")

    for i, item in enumerate(existing_items, 1):
        print(f"{i}. {item.capitalize()}")
    print("0. Cancel")

    c = input("Select: ").lower().strip()
    if c == 'a':
        return 'all'
    if c.isdigit():
        idx = int(c)
        if 1 <= idx <= len(existing_items):
            return existing_items[idx - 1]
    return None


# ==============================================================================
# ОПЕРАЦИИ ОЧИСТКИ
# ==============================================================================

def run_research_cleanup():
    modes = get_existing_research_modes()
    if (
        not modes
        and not has_logs()
        and not os.path.exists(DB_DIR)
        and not os.path.exists(RESEARCH_DATA_DIR)
    ):
        print("\nResearch data is already empty.")
        return

    if not modes:
        print("\nConfirm cleanup of logs, shared references and database cache? (y/n): ", end="")
        if input().lower() == 'y':
            print()
            silent_delete(RESEARCH_DATA_DIR)
            silent_delete(DB_DIR)
            clean_logs()
        return

    target = select_from_existing("RESEARCH CLEANUP", modes)
    if not target:
        return

    print(f"\nConfirm RESEARCH cleanup: {target}? (y/n): ", end="")
    if input().lower() != 'y':
        return
    print()

    if target == 'all':
        silent_delete(RESEARCH_DATA_DIR)
        silent_delete(DB_DIR)
        clean_logs()
    else:
        silent_delete(os.path.join(RESEARCH_DATA_DIR, target))
        if os.path.exists(RESEARCH_DATA_DIR) and not os.listdir(RESEARCH_DATA_DIR):
            silent_delete(RESEARCH_DATA_DIR)

        clean_db_tables(target, DB_FILE)
        clean_logs(target)


def run_catalog_cleanup():
    modes = get_existing_catalog_modes()
    if not modes:
        print("\nNo catalog files found.")
        return

    target = select_from_existing("CATALOG CLEANUP", modes)
    if not target:
        return

    print(f"\nConfirm CATALOG delete: {target}? (y/n): ", end="")
    if input().lower() != 'y':
        return
    print()

    if target == 'all':
        if os.path.exists(CATALOG_DIR):
            for item in os.listdir(CATALOG_DIR):
                p = os.path.join(CATALOG_DIR, item)
                if os.path.isfile(p) and item.lower().endswith(".json"):
                    silent_delete(p)
    else:
        silent_delete(os.path.join(CATALOG_DIR, f"{target}.json"))

    # Если после очистки в catalog/ ничего не осталось — убираем и саму папку
    if os.path.exists(CATALOG_DIR) and not os.listdir(CATALOG_DIR):
        silent_delete(CATALOG_DIR)


def run_models_cleanup():
    modes = get_existing_models_modes()
    if not modes and (not os.path.exists(MODELS_ROOT) or not os.listdir(MODELS_ROOT)):
        print("\nModels directory is already empty.")
        return

    target = select_from_existing("MODELS CLEANUP (DISK E:)", modes)
    if not target:
        return

    print(f"\nConfirm MODELS wipe: {target}? (y/n): ", end="")
    if input().lower() != 'y':
        return
    print()

    if target == 'all':
        for item in os.listdir(MODELS_ROOT):
            silent_delete(os.path.join(MODELS_ROOT, item))
        if is_junction(MODELS_ROOT):
            print("keeped: models (Directory Junction preserved)")
        else:
            silent_delete(MODELS_ROOT)
    else:
        mode_path = os.path.join(MODELS_ROOT, target)
        silent_delete(mode_path)


def run_history_cleanup():
    existing_h = [f for f in HISTORY_FILES if os.path.exists(f)]
    if not existing_h:
        print("\nHistory files are already empty.")
        return

    print("\nConfirm HISTORY files wipe? (y/n): ", end="")
    if input().lower() != 'y':
        return
    print()
    for f in existing_h:
        silent_delete(f)


def run_storage_mock_cleanup():
    if not os.path.exists(STORAGE_MOCK_DIR):
        print("\nstorage_mock is already absent.")
        return

    print("\nConfirm STORAGE MOCK wipe (delete whole storage_mock/)? (y/n): ", end="")
    if input().lower() != 'y':
        return
    print()
    silent_delete(STORAGE_MOCK_DIR)


def _hf_delete_all_files(api, repo_id, repo_type):
    try:
        files = api.list_repo_files(repo_id=repo_id, repo_type=repo_type)
    except Exception as e:
        print(f"error: list_repo_files failed ({e})")
        return

    if not files:
        print("repository is already empty.")
        return

    for f in files:
        try:
            api.delete_file(path_in_repo=f, repo_id=repo_id, repo_type=repo_type)
            print(f"deleted: {f}")
        except Exception as e:
            print(f"error deleting '{f}': {e}")


def hf_repo_has_data(repo_id, repo_type, token):
    """True — в репозитории есть файлы кроме .gitattributes/.gitkeep; False — чисто; None — проверить не удалось."""
    try:
        from huggingface_hub import HfApi
    except ImportError:
        return None
    try:
        storage_transport._silence_hf()
        api = HfApi(token=token)
        files = api.list_repo_files(repo_id=repo_id, repo_type=repo_type)
    except Exception as e:
        print(f"warning: HF repo check failed ({e})")
        return None
    return any(f not in (".gitattributes", ".gitkeep") for f in files)


def run_hf_repo_cleanup():
    repo_id = getattr(storage_transport, "HF_REPO_ID", "")
    repo_type = getattr(storage_transport, "HF_REPO_TYPE", "dataset")
    if not repo_id:
        print("\nHF repository is not configured.")
        return

    token = storage_transport._hf_token()

    print(f"\nWARNING: repository '{repo_id}' ({repo_type}) will be DELETED and recreated empty.")
    print("All files and the full commit history will be wiped. This cannot be undone.")
    print("Type the repo id to confirm: ", end="")
    if input().strip() != repo_id:
        print("Cancelled.")
        return

    try:
        from huggingface_hub import HfApi
    except ImportError as e:
        print(f"error: huggingface_hub is not installed ({e})")
        return

    api = HfApi(token=token)

    private = True
    try:
        info = api.repo_info(repo_id=repo_id, repo_type=repo_type)
        private = bool(getattr(info, "private", True))
    except Exception as e:
        print(f"warning: repo_info failed ({e}); assuming private=True")

    try:
        api.delete_repo(repo_id=repo_id, repo_type=repo_type)
        print(f"deleted repository: {repo_id}")
    except Exception as e:
        print(f"error: delete_repo failed ({e})")
        print("Falling back to file-by-file deletion (commit history will remain)...")
        _hf_delete_all_files(api, repo_id, repo_type)
        return

    import time
    for attempt in range(5):
        try:
            api.create_repo(repo_id=repo_id, repo_type=repo_type, private=private, exist_ok=False)
            print(f"recreated empty repository: {repo_id} (private={private})")
            return
        except Exception as e:
            if attempt == 4:
                print(f"error: create_repo failed ({e})")
            else:
                time.sleep(2)


# ==============================================================================
# ТОЧКА ВХОДА (ДИНАМИЧЕСКОЕ ГЛАВНОЕ МЕНЮ)
# ==============================================================================

def main():
    hf_repo_id = getattr(storage_transport, "HF_REPO_ID", "")
    hf_repo_type = getattr(storage_transport, "HF_REPO_TYPE", "dataset")
    hf_has_data = None
    hf_checked = False

    while True:
        research_modes = get_existing_research_modes()
        catalog_modes = get_existing_catalog_modes()
        models_modes = get_existing_models_modes()
        has_hist = has_history_files()
        has_any_logs = has_logs()
        has_storage_mock = os.path.exists(STORAGE_MOCK_DIR)

        if not hf_checked:
            hf_has_data = hf_repo_has_data(hf_repo_id, hf_repo_type, storage_transport._hf_token()) if hf_repo_id else False
            hf_checked = True

        menu_options = {}

        if research_modes or has_any_logs or os.path.exists(DB_DIR) or os.path.exists(RESEARCH_DATA_DIR):
            count_str = f" ({len(research_modes)} modes)" if research_modes else ""
            menu_options['r'] = f"Research Cleanup{count_str} (Data/DB/Logs)"

        if catalog_modes:
            menu_options['c'] = f"Catalog Cleanup  ({len(catalog_modes)} catalogs)"

        if models_modes:
            menu_options['m'] = f"Models Cleanup   ({len(models_modes)} modes on Disk E:)"

        if has_hist:
            menu_options['h'] = "History Cleanup  (project_history.txt)"

        if has_storage_mock:
            menu_options['s'] = "Storage Mock Cleanup (storage_mock/)"

        if hf_repo_id and hf_has_data is not False:
            menu_options['f'] = f"HF Repo Wipe     ({hf_repo_id})"

        print(f"\n=== PFL RESET ===")
        if not menu_options:
            print("System is completely clean. Nothing to reset.")
            break

        for key, text in menu_options.items():
            print(f"{key}. {text}")
        print("0. Exit")

        choice = input("Select: ").lower().strip()
        if choice == '0':
            break

        if choice in menu_options:
            if choice == 'r':
                run_research_cleanup()
            elif choice == 'c':
                run_catalog_cleanup()
            elif choice == 'm':
                run_models_cleanup()
            elif choice == 'h':
                run_history_cleanup()
            elif choice == 's':
                run_storage_mock_cleanup()
            elif choice == 'f':
                run_hf_repo_cleanup()
                hf_checked = False
        else:
            print("Invalid option.")

if __name__ == "__main__":
    main()