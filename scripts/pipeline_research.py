import sys
sys.dont_write_bytecode = True
import os
import subprocess
import logging
from datetime import datetime

# [1] ПОДГОТОВКА ИСТОЧНИКА ИСТИНЫ
# Добавляем текущую папку в пути, чтобы сразу подтянуть config.py
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import config
import internal_config

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

# [2] НАСТРОЙКА ЛОГОВ (Берем путь строго из config.py)
LOGS_DIR = internal_config.LOGS_DIR
os.makedirs(LOGS_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOGS_DIR, "pipeline_research.log")

# 3. ИНИЦИАЛИЗИРУЕМ ЛОГИРОВАНИЕ НЕМЕДЛЕННО
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    filename=LOG_FILE,
    filemode='w',
    encoding='utf-8'
)

logging.info("--- SCRIPT START: PIPELINE_RESEARCH ---")
logging.info("Configuration loaded successfully from config.py")
logging.info(f"Active Research Mode: [{config.RESEARCH_MODE.upper()}]")

# 5. НАСТРОЙКА ПУТЕЙ И ПАЙПЛАЙНА
SCRIPTS_DIR = os.path.join(BASE_DIR, "research")

PIPELINE = [
    "fetch_taxa_list.py",          # 1. Список целевых страниц Wikipedia -> sources/wiki_target_pages.csv
    "fetch_geochronology.py",      # 2. Шкала ICS -> sources/geochronology_ref.csv
    "fetch_cldr_territories.py",   # 3. Страны CLDR -> sources/cldr_territories_en.json
    "parse_wiki_details.py",       # 4. Виды и таксономия Wikipedia -> parsed/wiki_fauna_raw.csv, parsed/wiki_taxonomy_tree.csv
    "sync_geostages.py",           # 5. Синхронизация ярусов -> tables/wiki_fauna_synced.csv
    "parse_pbdb.py",               # 6. PBDB -> tables/pbdb_fauna.json, tables/pbdb_formations.json
    "parse_wiki_formations.py",    # 7. Уточнение дат формаций -> tables/formations.json
    "audit_tool.py",               # 8. Аудит Wikipedia и PBDB (статус и типовой образец)
    "build_catalog.py",            # 9. Мастер-каталог из research-данных
    "build_db.py"                  # 10. SQL-проекция из каталога
]

def run_script(script_name):
    """Запускает скрипт и транслирует его вывод в консоль в реальном времени."""
    script_path = os.path.join(SCRIPTS_DIR, script_name)
    
    if not os.path.exists(script_path):
        msg = f"Script not found: {script_name}"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    logging.info(f">>> Executing: {script_name}")
    
    # Запускаем скрипт как отдельный процесс
    # Мы не перехватываем stdout, чтобы он шел напрямую в текущую консоль
    # Это позволит сохранить все \r и цвета.
    result = subprocess.call([sys.executable, script_path])
    
    if result == 0:
        logging.info(f"<<< Successfully finished: {script_name}")
        return True
    else:
        logging.error(f"!!! Failed: {script_name} (Exit code: {result})")
        return False

def main():
    print("Starting script: PIPELINE_RESEARCH")
    if not config.BRIEF_CONSOLE:
        print()

    start_time = datetime.now()
    success_count = 0

    for script in PIPELINE:
        # Запускаем очередной скрипт из цепочки
        if run_script(script):
            success_count += 1
            # Разделитель строк нужен только в полном режиме
            if not config.BRIEF_CONSOLE:
                print()
        else:
            print(f"\n[CRITICAL ERROR] Pipeline stopped at {script}")
            logging.critical(f"Pipeline stopped at {script}")
            break

    # Итоговое время
    duration = datetime.now() - start_time
    summary = (
        f"Pipeline execution finished. Duration: {duration}. "
        f"Scripts successful: {success_count}/{len(PIPELINE)}"
    )

    if not config.BRIEF_CONSOLE:
        print("Pipeline completed.")
    print("Script ended: PIPELINE_RESEARCH")

    # Финальные логи
    logging.info(summary)
    logging.info("--- SCRIPT END: PIPELINE_RESEARCH ---")
    if success_count != len(PIPELINE):
        sys.exit(1)

if __name__ == "__main__":
    main()