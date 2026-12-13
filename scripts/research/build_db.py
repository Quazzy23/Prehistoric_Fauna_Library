import sys
sys.dont_write_bytecode = True

import sqlite3
import csv
import json
import os
import re
import logging
import time

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

# --- ПУТИ И НАСТРОЙКИ ---
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATA_ROOT = os.path.join(BASE_DIR, internal_config.TABLES_DIR)

INPUT_CSV = os.path.join(DATA_ROOT, "final_fauna.csv")
GEO_CSV = os.path.join(DATA_ROOT, "geochronology_ref.csv")
CLASSIFICATION_CSV = os.path.join(DATA_ROOT, "taxonomic_tree.csv")
CATALOG_JSON = os.path.join(BASE_DIR, internal_config.MASTER_CATALOG)

DB_DIR = os.path.join(BASE_DIR, "database")
DB_FILE = os.path.join(DB_DIR, internal_config.DB_NAME)

SQL_DIR = os.path.join(DB_DIR, "sql")
SQL_FILE = os.path.join(SQL_DIR, "queries.sql")
T_SQL = os.path.join(BASE_DIR, "templates", "queries_template.sql")

LOG_FILE = os.path.join(internal_config.LOGS_DIR, "build_db.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

MISSING_VAL = "-"

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    filename=LOG_FILE,
    filemode='w',
    encoding='utf-8'
)

def to_float_or_none(val):
    if val is None or val == "" or val == "-":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None

def to_str_or_none(val):
    if val is None:
        return None
    s = str(val).strip()
    return s if s and s != "-" else None

def enrich_species_from_catalog(cursor, table_name, catalog_path):
    """Переносит научные замеры (образцы, длину, объём, массу) из мастер-каталога в SQLite."""
    if not os.path.exists(catalog_path):
        return 0

    try:
        with open(catalog_path, 'r', encoding='utf-8') as f:
            catalog = json.load(f)
    except Exception as e:
        logging.warning(f"Failed to read catalog for enrichment: {e}")
        return 0

    if not isinstance(catalog, list):
        return 0

    updated_count = 0
    for item in catalog:
        if item.get("is_archived", False):
            continue

        genus = str(item.get("genus", "")).strip()
        species = str(item.get("species", "")).strip()
        if not genus or not species:
            continue

        base_spec = to_str_or_none(item.get("base_specimen"))
        scale_spec = to_str_or_none(item.get("scale_specimen"))
        length_val = to_float_or_none(item.get("length"))
        volume_val = to_float_or_none(item.get("volume"))
        mass_val = to_float_or_none(item.get("mass"))

        if base_spec is None and scale_spec is None and length_val is None and volume_val is None and mass_val is None:
            continue

        cursor.execute(
            f"""
            UPDATE [{table_name}]
            SET base_specimen = ?, scale_specimen = ?, length = ?, volume = ?, mass = ?
            WHERE LOWER(genus) = ? AND LOWER(species) = ?
            """,
            (base_spec, scale_spec, length_val, volume_val, mass_val, genus.lower(), species.lower())
        )
        if cursor.rowcount > 0:
            updated_count += 1

    return updated_count

def build_database():
    logging.info("--- SCRIPT START: BUILD_DB ---")
    if config:
        logging.info("Configuration loaded successfully")
    else:
        logging.error("Configuration loading failed")
    
    if config.BRIEF_CONSOLE:
        print("BUILD_DB...", end=" ", flush=True)
    else:
        print("Starting script: BUILD_DB")

    # 1. ПРЕДВАРИТЕЛЬНЫЙ ПОДСЧЕТ И ЗАГРУЗКА ДАННЫХ
    data_geo, data_taxo, data_species = [], [], []
    
    try:
        # Геохронология
        if os.path.exists(GEO_CSV):
            logging.info(f"Opening geochronology source: {GEO_CSV}")
            with open(GEO_CSV, 'r', encoding='utf-8-sig') as f:
                data_geo = list(csv.DictReader(f, delimiter=';'))
                logging.info(f"Detected {len(data_geo)} geo units")
        
        # Таксономия
        if os.path.exists(CLASSIFICATION_CSV):
            logging.info(f"Opening taxonomy source: {CLASSIFICATION_CSV}")
            with open(CLASSIFICATION_CSV, 'r', encoding='utf-8-sig') as f:
                data_taxo = list(csv.reader(f, delimiter=';'))
                logging.info(f"Detected {len(data_taxo)-1} taxonomy branches")

        # Виды: источник — мастер-каталог (fallback — research CSV)
        def species_sort_key(x):
            y = x.get('year')
            if isinstance(y, int):
                y_int = y
            else:
                y_str = str(y or '')
                y_int = int(y_str) if y_str.isdigit() else 9999
            is_type = x.get('is_type')
            type_rank = 0 if (is_type is True or str(is_type).lower() == 'true') else 1
            return (str(x.get('genus', '')).lower(), type_rank, y_int, str(x.get('species', '')).lower())

        if os.path.exists(CATALOG_JSON):
            logging.info(f"Opening species source (catalog): {CATALOG_JSON}")
            with open(CATALOG_JSON, 'r', encoding='utf-8') as f:
                catalog = json.load(f)
            if isinstance(catalog, list):
                data_species = [
                    it for it in catalog
                    if isinstance(it, dict)
                    and not it.get('is_archived', False)
                    and it.get('genus') and it.get('species')
                ]

        if not data_species and os.path.exists(INPUT_CSV):
            logging.info(f"Catalog empty/missing; fallback species source: {INPUT_CSV}")
            with open(INPUT_CSV, 'r', encoding='utf-8-sig') as f:
                data_species = list(csv.DictReader(f, delimiter=';'))

        data_species = sorted(data_species, key=species_sort_key)
        logging.info(f"Detected {len(data_species)} species records (sorted scientifically)")
    except Exception as e:
        msg = f"Failed to read source CSV files: {e}"
        print(f"[ERROR] {msg}")
        logging.error(msg)
        return

    n_species = len(data_species)
    n_geo = len(data_geo)
    n_taxo = len(data_taxo) - 1 if len(data_taxo) > 0 else 0
    total_items = n_species + n_geo + n_taxo

    if not config.BRIEF_CONSOLE:
        print(f"Total species/geo units/taxa branches: {n_species}/{n_geo}/{n_taxo}")
    logging.info(f"Summary total to import: {total_items} items")

    # 2. ПОДГОТОВКА БД И ТАБЛИЦ
    if not os.path.exists(DB_DIR): 
        os.makedirs(DB_DIR, exist_ok=True)
        logging.info(f"Created directory: {DB_DIR}")

    try:
        conn = sqlite3.connect(DB_FILE)
        cursor = conn.cursor()
        logging.info(f"Connected to SQLite: {DB_FILE}")
        
        # [!] 3. ТОЧЕЧНАЯ ОЧИСТКА ТОЛЬКО ТАБЛИЦ ТЕКУЩЕГО РЕЖИМА
        # Удаляем ТОЛЬКО таблицы текущей группы (например, dinosaurs и dinosaurs_taxonomy),
        # не трогая таблицы других животных (ichthyosaurs, pterosaurs и др.)
        logging.info(f"Refreshing tables for mode [{config.RESEARCH_MODE}]...")
        
        mode_tables = [internal_config.TABLE_SPECIES, internal_config.TABLE_TAXONOMY]
        for t_name in mode_tables:
            cursor.execute(f"DROP TABLE IF EXISTS [{t_name}]")
            try:
                cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (t_name,))
            except:
                pass
            logging.info(f"Dropped existing mode table: {t_name}")
            
        conn.commit()
        
        # Создаем таблицу видов текущего режима
        logging.info(f"Creating table: {internal_config.TABLE_SPECIES}")
        cursor.execute(f"""
            CREATE TABLE [{internal_config.TABLE_SPECIES}] (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                genus TEXT, species TEXT, is_type BOOLEAN, is_extant TEXT, status TEXT,
                clade TEXT, stage TEXT, age_ma TEXT, author TEXT, year INTEGER,
                base_specimen TEXT, scale_specimen TEXT, length REAL, volume REAL, mass REAL,
                holotype TEXT, horizon TEXT, locality TEXT
            )""")

        # Таблица геохронологии (общая для всех, пересоздаем безопасно)
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS [{internal_config.TABLE_GEOLOGY}] (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                eon TEXT, era TEXT, period TEXT, epoch TEXT, stage TEXT, start_ma REAL, uncertainty REAL
            )""")
        # Очищаем старые гео-записи, чтобы не дублировать
        cursor.execute(f"DELETE FROM [{internal_config.TABLE_GEOLOGY}]")
        try:
            cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (internal_config.TABLE_GEOLOGY,))
        except:
            pass

        # Таблица таксономии текущего режима
        if len(data_taxo) > 0:
            logging.info(f"Creating table: {internal_config.TABLE_TAXONOMY}")
            cursor.execute(f"CREATE TABLE [{internal_config.TABLE_TAXONOMY}] (clade TEXT PRIMARY KEY, path TEXT)")
        
        conn.commit()
    except Exception as e:
        msg = f"Database structure creation failed: {e}"
        print(f"[ERROR] {msg}")
        logging.error(msg)
        return

    # 4. ИМПОРТ ДАННЫХ
    current_progress = 0
    errors = []

    # А) Геохронология
    logging.info("Starting Geochronology import...")
    try:
        for row in data_geo:
            start_ma = float(row['start_ma']) if row['start_ma'] != MISSING_VAL else None
            uncertainty = float(row['uncertainty']) if row['uncertainty'] != MISSING_VAL else None
            cursor.execute(f"""
                INSERT INTO [{internal_config.TABLE_GEOLOGY}] 
                (eon, era, period, epoch, stage, start_ma, uncertainty) 
                VALUES (?,?,?,?,?,?,?)""",
                (row['eon'], row['era'], row['period'], row['epoch'], row['stage'], start_ma, uncertainty))
            current_progress += 1
            if not config.BRIEF_CONSOLE:
                sys.stdout.write(f"\rImporting... [{current_progress}/{total_items}]")
                sys.stdout.flush()
        logging.info(f"Geochronology table: OK (Imported {n_geo} units)")
    except Exception as e: 
        errors.append(f"Geochronology import failed: {e}")

    # Б) Таксономия
    logging.info("Starting Taxonomy import...")
    try:
        if len(data_taxo) > 1:
            for row in data_taxo[1:]:
                clade_name = row[0]
                ancestors = row[2:]
                
                unique_chain = []
                for node in ancestors:
                    if node and node != clade_name and node not in unique_chain:
                        unique_chain.append(node)
                
                hierarchy_path = "|" + "|".join(unique_chain) + "|" + clade_name + "|"
                
                cursor.execute(f"INSERT OR REPLACE INTO [{internal_config.TABLE_TAXONOMY}] (clade, path) VALUES (?, ?)",
                             (clade_name, hierarchy_path))
                
                current_progress += 1
                if not config.BRIEF_CONSOLE:
                    sys.stdout.write(f"\rImporting... [{current_progress}/{total_items}]")
                    sys.stdout.flush()
        logging.info(f"Taxonomy table: OK (Imported {n_taxo} branches)")
    except Exception as e: 
        errors.append(f"Taxonomy import failed: {e}")

    # В) Виды
    logging.info("Starting Species import...")
    try:
        for row in data_species:
            is_catalog = "asset_id" in row

            status_val = row.get('taxon_status') if is_catalog else row.get('status')
            stage_val = row.get('geo_stage') if is_catalog else row.get('stage')
            age_val = row.get('age_ma') if is_catalog else row.get('age')

            is_type_val = row.get('is_type', 'False')
            is_extant_val = row.get('is_extant', 'extinct')

            raw_y = row.get('year')
            clean_year = re.sub(r'\D', '', str(raw_y)) if raw_y is not None else None
            year_val = int(clean_year) if clean_year else None

            base_spec = to_str_or_none(row.get('base_specimen'))
            scale_spec = to_str_or_none(row.get('scale_specimen'))
            length_val = to_float_or_none(row.get('length'))
            volume_val = to_float_or_none(row.get('volume'))
            mass_val = to_float_or_none(row.get('mass'))
            holotype_val = to_str_or_none(row.get('holotype'))
            horizon_val = to_str_or_none(row.get('horizon'))
            locality_val = to_str_or_none(row.get('locality'))

            cursor.execute(f"""
                INSERT INTO [{internal_config.TABLE_SPECIES}] 
                (genus, species, is_type, is_extant, status, clade, stage, age_ma, author, year,
                 base_specimen, scale_specimen, length, volume, mass,
                 holotype, horizon, locality) 
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (row['genus'], row['species'], is_type_val, is_extant_val, status_val,
                 row.get('clade'), stage_val, age_val, row.get('author'), year_val,
                 base_spec, scale_spec, length_val, volume_val, mass_val,
                 holotype_val, horizon_val, locality_val))
            
            current_progress += 1
            if not config.BRIEF_CONSOLE:
                sys.stdout.write(f"\rImporting... [{current_progress}/{total_items}]")
                sys.stdout.flush()
                time.sleep(0.0001)
        logging.info(f"Species table: OK (Imported {n_species} records)")
    except Exception as e: 
        errors.append(f"Species import failed: {e}")

    # Г) Обогащение научными замерами из мастер-каталога
    enriched = enrich_species_from_catalog(cursor, internal_config.TABLE_SPECIES, CATALOG_JSON)
    if enriched > 0:
        logging.info(f"Research metrics enrichment: {enriched} species updated from catalog")

    conn.commit()
    conn.close()

    if not config.BRIEF_CONSOLE:
        print()
    if not errors:
        if not config.BRIEF_CONSOLE:
            print("Import completed.")
        logging.info("Import completed successfully.")
    else:
        for err in errors:
            print(f"[ERROR] {err}")
            logging.error(err)

    # 5. SQL ФАЙЛ (из шаблона)
    if os.path.exists(T_SQL):
        try:
            if not os.path.exists(SQL_DIR): os.makedirs(SQL_DIR, exist_ok=True)
            with open(T_SQL, "r", encoding="utf-8") as f:
                sql_template = f.read()
            
            sql_content = sql_template.format(table_species=internal_config.TABLE_SPECIES)
            with open(SQL_FILE, 'w', encoding='utf-8') as f: 
                f.write(sql_content)
            logging.info(f"SQL queries template created from file.")
        except Exception as e:
            logging.error(f"SQL template failed: {e}")

    logging.info(f"Database saved to {DB_FILE}")
    
    if config.BRIEF_CONSOLE:
        print(f"Database saved ({total_items} records)")
    else:
        print(f"Database saved to {DB_FILE}")
        print(f"SQL queries saved to {SQL_FILE}")
        print("Script ended: BUILD_DB")
    logging.info(f"--- SCRIPT END: BUILD_DB ---")

if __name__ == "__main__":
    build_database()