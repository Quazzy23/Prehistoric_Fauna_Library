import sys
sys.dont_write_bytecode = True

import argparse
import json
import logging
import os
import subprocess
from datetime import datetime

# [1] ПОДГОТОВКА ИСТОЧНИКА ИСТИНЫ
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import config
import internal_config

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(BASE_DIR)
SCRIPTS_DIR = os.path.join(BASE_DIR, "research")

# [2] НАСТРОЙКА ЛОГОВ (общий лог оркестратора — в корне LOGS_DIR)
LOGS_DIR = internal_config.LOGS_DIR
os.makedirs(LOGS_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOGS_DIR, "pipeline_research.log")

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    filename=LOG_FILE,
    filemode='w',
    encoding='utf-8'
)

# [3] ОБЩИЕ И ПОРЕЖИМНЫЕ ЭТАПЫ
SHARED_PIPELINE = [
    "fetch_geochronology.py",      # Шкала ICS -> research_data/_shared/sources/geochronology_ref.csv
    "fetch_cldr_territories.py",   # Страны CLDR -> research_data/_shared/sources/cldr_territories_en.json
]

MODE_PIPELINE = [
    "fetch_taxa_list.py",          # 1. Список целевых страниц Wikipedia -> sources/wiki_target_pages.csv
    "parse_wiki_details.py",       # 2. Виды и таксономия Wikipedia -> parsed/wiki_fauna_raw.csv, parsed/wiki_taxonomy_tree.csv
    "sync_geostages.py",           # 3. Синхронизация ярусов -> tables/wiki_fauna_synced.csv
    "parse_pbdb.py",               # 4. PBDB -> tables/pbdb_fauna.json, tables/pbdb_formations.json
    "parse_wiki_formations.py",    # 5. Уточнение дат формаций -> tables/formations.json
    "audit_tool.py",               # 6. Аудит Wikipedia и PBDB
    "build_catalog.py",            # 7. Мастер-каталог из research-данных
]

DB_SCRIPT = "build_db.py"

# Если общий справочник не обновился, но прошлая копия есть — работаем с ней.
SHARED_FALLBACK_OUTPUTS = {
    "fetch_geochronology.py": internal_config.GEOCHRONOLOGY_REF_CSV,
    "fetch_cldr_territories.py": internal_config.CLDR_TERRITORIES_JSON,
}


def run_script(script_name, mode=None, extra_args=None):
    """Запускает скрипт и транслирует его вывод в консоль в реальном времени."""
    script_path = os.path.join(SCRIPTS_DIR, script_name)

    if not os.path.exists(script_path):
        msg = f"Script not found: {script_name}"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    if mode:
        logging.info(f">>> Executing [{mode}]: {script_name}")
    else:
        logging.info(f">>> Executing: {script_name}")

    env = os.environ.copy()
    if mode:
        env["PFL_RESEARCH_MODE"] = mode
    else:
        env.pop("PFL_RESEARCH_MODE", None)

    cmd = [sys.executable, script_path]
    if extra_args:
        cmd.extend(extra_args)

    # Не перехватываем stdout, чтобы сохранить \r и цвета дочернего процесса.
    result = subprocess.call(cmd, env=env)

    if result == 0:
        if mode:
            logging.info(f"<<< Successfully finished [{mode}]: {script_name}")
        else:
            logging.info(f"<<< Successfully finished: {script_name}")
        return True

    if mode:
        logging.error(f"!!! Failed [{mode}]: {script_name} (Exit code: {result})")
    else:
        logging.error(f"!!! Failed: {script_name} (Exit code: {result})")
    return False


def shared_fallback_path(script_name):
    rel_path = SHARED_FALLBACK_OUTPUTS.get(script_name)
    if not rel_path:
        return None
    return os.path.join(PROJECT_ROOT, rel_path)


def mode_status_path(mode):
    rel_root = internal_config.build_mode_values(mode)["STORAGE_ROOT"]
    return os.path.join(PROJECT_ROOT, rel_root, "pipeline_status.json")


def write_mode_status(mode, status, **details):
    """Фиксирует результат последнего запуска режима для build_db --all."""
    path = mode_status_path(mode)
    tmp_path = path + ".tmp"
    payload = {
        "mode": mode,
        "status": status,
        "updated_at": datetime.now().isoformat(timespec="seconds"),
    }
    payload.update(details)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, path)
    except Exception as e:
        logging.warning(f"Failed to write pipeline status for [{mode}]: {e}")
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass


def parse_modes_args():
    parser = argparse.ArgumentParser(
        description="Run the PFL research pipeline for one or more modes."
    )
    parser.add_argument(
        "--modes",
        nargs="+",
        help="Research modes to run (for example: dinosaurs pterosaurs ichthyosaurs).",
    )
    args = parser.parse_args()

    raw_modes = args.modes if args.modes is not None else internal_config.configured_modes()
    modes = internal_config.normalize_research_modes(raw_modes)

    if not modes:
        parser.error("No research modes specified.")

    unknown = [mode for mode in modes if mode not in internal_config.WIKI_SETTINGS]
    if unknown:
        allowed = ", ".join(internal_config.WIKI_SETTINGS.keys())
        parser.error(f"Unknown research mode(s): {', '.join(unknown)}. Allowed: {allowed}")

    return modes


def main():
    modes = parse_modes_args()
    print("Starting script: PIPELINE_RESEARCH")
    if not config.BRIEF_CONSOLE:
        print()

    start_time = datetime.now()
    logging.info("--- SCRIPT START: PIPELINE_RESEARCH ---")
    logging.info("Configuration loaded successfully from config.py")
    logging.info(f"Requested research modes: {', '.join(modes)}")

    abort_batch = False
    cached_shared = []

    # [4] ОБЩИЕ СПРАВОЧНИКИ — ОДИН РАЗ ДО ВСЕХ РЕЖИМОВ
    if not config.BRIEF_CONSOLE:
        print("=== SHARED REFERENCES ===")
    logging.info("--- SHARED REFERENCES ---")
    for script in SHARED_PIPELINE:
        if run_script(script):
            # Разделитель строк нужен только в полном режиме
            if not config.BRIEF_CONSOLE:
                print()
            continue

        fallback = shared_fallback_path(script)
        if fallback and os.path.exists(fallback):
            cached_shared.append(script)
            msg = (
                f"Shared script failed: {script}; using existing reference: "
                f"{fallback}"
            )
            logging.warning(msg)
            print(f"[WARNING] {msg}")
            if not config.BRIEF_CONSOLE:
                print()
            continue

        msg = f"Shared reference failed and no cached file exists: {script}"
        logging.critical(msg)
        print(f"[CRITICAL ERROR] {msg}")
        abort_batch = True
        break

    # [5] ПОРЕЖИМНЫЕ ЦЕПОЧКИ — НЕЗАВИСИМО ДРУГ ОТ ДРУГА
    mode_failures = {}
    if not abort_batch:
        for mode in modes:
            if not config.BRIEF_CONSOLE:
                print(f"=== MODE: {mode.upper()} ===")
            logging.info(f"--- MODE START: {mode} ---")
            write_mode_status(mode, "running")
            failed_script = None
            for script in MODE_PIPELINE:
                if run_script(script, mode=mode):
                    if not config.BRIEF_CONSOLE:
                        print()
                else:
                    failed_script = script
                    print(f"\n[CRITICAL ERROR] Mode [{mode}] stopped at {script}")
                    logging.critical(f"Mode [{mode}] stopped at {script}")
                    break
            if failed_script:
                mode_failures[mode] = failed_script
                write_mode_status(mode, "failed", failed_script=failed_script)
            else:
                write_mode_status(mode, "success", scripts=len(MODE_PIPELINE))
                logging.info(f"--- MODE END: {mode} (SUCCESS) ---")

    # [6] БД — ТОЛЬКО ПОСЛЕ УСПЕШНЫХ РЕЖИМОВ И ОДИН РАЗ, АТОМАРНО
    db_built = False
    db_skipped_reason = ""
    if abort_batch:
        db_skipped_reason = "shared references unavailable"
    elif mode_failures:
        db_skipped_reason = "one or more modes failed"
    else:
        if not config.BRIEF_CONSOLE:
            print("=== DATABASE BUILD ===")
        logging.info("--- DATABASE BUILD (ALL AVAILABLE MODES) ---")
        db_built = run_script(DB_SCRIPT, extra_args=["--all"])
        if db_built and not config.BRIEF_CONSOLE:
            print()

    # [7] ИТОГОВАЯ СВОДКА
    duration = datetime.now() - start_time
    successful_modes = [] if abort_batch else [
        mode for mode in modes if mode not in mode_failures
    ]
    print()
    print("=== PIPELINE SUMMARY ===")
    print(f"Modes requested: {len(modes)}")
    print(f"Modes successful: {len(successful_modes)}/{len(modes)}")
    for mode in modes:
        if abort_batch:
            print(f"  {mode}: SKIPPED (shared references unavailable)")
        elif mode in mode_failures:
            print(f"  {mode}: FAILED at {mode_failures[mode]}")
        else:
            print(f"  {mode}: OK")
    if cached_shared:
        print(f"Shared references used from cache: {', '.join(cached_shared)}")
    if db_built:
        print("Database: rebuilt successfully")
    else:
        print(f"Database: NOT rebuilt ({db_skipped_reason or 'build failed'})")

    summary = (
        f"Pipeline execution finished. Duration: {duration}. "
        f"Modes successful: {len(successful_modes)}/{len(modes)}. "
        f"Database rebuilt: {'yes' if db_built else 'no'}."
    )
    logging.info(summary)
    if cached_shared:
        logging.warning(f"Shared references used from cache: {', '.join(cached_shared)}")
    if not db_built:
        logging.warning(f"Database rebuild skipped/failed: {db_skipped_reason or 'build failed'}")

    if not config.BRIEF_CONSOLE:
        print("Pipeline completed.")
    print("Script ended: PIPELINE_RESEARCH")
    logging.info("--- SCRIPT END: PIPELINE_RESEARCH ---")

    if abort_batch or mode_failures or not db_built:
        sys.exit(1)


if __name__ == "__main__":
    main()
