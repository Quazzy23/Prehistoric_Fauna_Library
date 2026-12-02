import sys
import os
import shutil
import sqlite3

# [0] СИСТЕМНЫЕ НАСТРОЙКИ
sys.dont_write_bytecode = True

# Подтягиваем конфиг
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
sys.path.append(os.path.join(BASE_DIR, "scripts"))
import config

# --- ПУТИ БЕРУТСЯ СТРОГО И ИСКЛЮЧИТЕЛЬНО ИЗ CONFIG.PY ---
EXPORT_DIR = os.path.join(BASE_DIR, config.PRODUCTION_EXPORT_DIR)
SANDBOX_DIR = os.path.join(BASE_DIR, config.SANDBOX_EXPORT_DIR)

DB_DIR = os.path.join(BASE_DIR, "database")
DB_FILE = os.path.join(DB_DIR, config.DB_NAME)
SANDBOX_DB_FILE = os.path.join(BASE_DIR, "sandbox", "database", config.SANDBOX_DB_NAME)

MODELS_ROOT = os.path.join(BASE_DIR, "models")
LOGS_DIR = config.LOGS_DIR

HISTORY_FILES = [
    os.path.join(BASE_DIR, config.HISTORY_FILE),
    os.path.join(BASE_DIR, "sandbox_history.txt")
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

def clean_logs():
    if not os.path.exists(LOGS_DIR):
        return
    log_files = [f for f in os.listdir(LOGS_DIR) if f.endswith('.log')]
    for f in log_files:
        p = os.path.join(LOGS_DIR, f)
        try:
            os.remove(p)
            print(f"removed: logs\\{f}")
        except Exception as e:
            print(f"error: logs\\{f} ({e})")

def clean_db_tables(target_mode, db_path):
    if not os.path.exists(db_path):
        return

    try:
        conn = sqlite3.connect(db_path)
        cursor = conn.cursor()
        target_tables = [target_mode, f"{target_mode}_taxonomy"]
        
        for t_name in target_tables:
            cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?", (t_name,))
            if cursor.fetchone():
                cursor.execute(f"DROP TABLE IF EXISTS [{t_name}]")
                try:
                    cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (t_name,))
                except:
                    pass
                print(f"removed: DB table '{t_name}' in {os.path.basename(db_path)}")
        
        conn.commit()
        cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")
        remaining = [r[0] for r in cursor.fetchall()]
        conn.close()

        if not remaining or (len(remaining) == 1 and remaining[0] == config.TABLE_GEOLOGY):
            silent_delete(os.path.dirname(db_path))
            
    except Exception as e:
        print(f"error: database access ({e})")


# ==============================================================================
# АДАПТИВНЫЙ СКАНЕР РЕАЛЬНОГО СОСТОЯНИЯ ДИСКА (DISCOVERY ENGINE)
# ==============================================================================

def get_existing_research_modes():
    existing = set()

    if os.path.exists(EXPORT_DIR):
        for item in os.listdir(EXPORT_DIR):
            p = os.path.join(EXPORT_DIR, item)
            if os.path.isdir(p) and os.listdir(p):
                existing.add(item)

    if os.path.exists(SANDBOX_DIR):
        for item in os.listdir(SANDBOX_DIR):
            p = os.path.join(SANDBOX_DIR, item)
            if os.path.isdir(p) and os.listdir(p):
                existing.add(item)

    for db_f in [DB_FILE, SANDBOX_DB_FILE]:
        if os.path.exists(db_f):
            try:
                conn = sqlite3.connect(db_f)
                cursor = conn.cursor()
                cursor.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' AND name != ?", (config.TABLE_GEOLOGY,))
                for row in cursor.fetchall():
                    mode_clean = row[0].replace('_taxonomy', '')
                    existing.add(mode_clean)
                conn.close()
            except:
                pass

    return sorted(list(existing))

def get_existing_catalog_modes():
    existing = set()
    for root_dir in [EXPORT_DIR, SANDBOX_DIR]:
        if os.path.exists(root_dir):
            for item in os.listdir(root_dir):
                cat_file = os.path.join(root_dir, item, "species_catalog.json")
                if os.path.exists(cat_file):
                    existing.add(item)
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
    return any(f.endswith('.log') for f in os.listdir(LOGS_DIR))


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
    if not modes and not has_logs() and not os.path.exists(DB_DIR) and not os.path.exists(SANDBOX_DIR):
        print("\nResearch data is already empty.")
        return

    if not modes:
        print("\nConfirm cleanup of logs and database cache? (y/n): ", end="")
        if input().lower() == 'y':
            print()
            silent_delete(EXPORT_DIR)
            silent_delete(SANDBOX_DIR)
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
        silent_delete(EXPORT_DIR)
        silent_delete(SANDBOX_DIR)
        silent_delete(DB_DIR)
        clean_logs()
    else:
        silent_delete(os.path.join(EXPORT_DIR, target))
        silent_delete(os.path.join(SANDBOX_DIR, target))
        
        if os.path.exists(EXPORT_DIR) and not os.listdir(EXPORT_DIR):
            silent_delete(EXPORT_DIR)
        if os.path.exists(SANDBOX_DIR) and not os.listdir(SANDBOX_DIR):
            silent_delete(SANDBOX_DIR)

        clean_db_tables(target, DB_FILE)
        clean_db_tables(target, SANDBOX_DB_FILE)
        clean_logs()


def run_catalog_cleanup():
    modes = get_existing_catalog_modes()
    if not modes:
        print("\nNo species_catalog.json files found.")
        return

    target = select_from_existing("CATALOG CLEANUP", modes)
    if not target:
        return

    print(f"\nConfirm CATALOG delete: {target}? (y/n): ", end="")
    if input().lower() != 'y':
        return
    print()

    if target == 'all':
        for root_dir in [EXPORT_DIR, SANDBOX_DIR]:
            if not os.path.exists(root_dir):
                continue
            for mode in os.listdir(root_dir):
                silent_delete(os.path.join(root_dir, mode, "species_catalog.json"))
    else:
        for root_dir in [EXPORT_DIR, SANDBOX_DIR]:
            silent_delete(os.path.join(root_dir, target, "species_catalog.json"))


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


# ==============================================================================
# ТОЧКА ВХОДА (ДИНАМИЧЕСКОЕ ГЛАВНОЕ МЕНЮ)
# ==============================================================================

def main():
    while True:
        research_modes = get_existing_research_modes()
        catalog_modes = get_existing_catalog_modes()
        models_modes = get_existing_models_modes()
        has_hist = has_history_files()
        has_any_logs = has_logs()

        menu_options = {}

        if research_modes or has_any_logs or os.path.exists(DB_DIR) or os.path.exists(SANDBOX_DIR):
            count_str = f" ({len(research_modes)} modes)" if research_modes else ""
            menu_options['r'] = f"Research Cleanup{count_str} (Data/DB/Logs)"

        if catalog_modes:
            menu_options['c'] = f"Catalog Cleanup  ({len(catalog_modes)} catalogs)"

        if models_modes:
            menu_options['m'] = f"Models Cleanup   ({len(models_modes)} modes on Disk E:)"

        if has_hist:
            menu_options['h'] = "History Cleanup  (project & sandbox history)"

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
        else:
            print("Invalid option.")

if __name__ == "__main__":
    main()