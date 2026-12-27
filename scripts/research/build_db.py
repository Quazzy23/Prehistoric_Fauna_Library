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

INPUT_CSV = os.path.join(BASE_DIR, internal_config.WIKI_FAUNA_SYNCED_CSV)
GEO_CSV = os.path.join(BASE_DIR, internal_config.GEOCHRONOLOGY_REF_CSV)
CLASSIFICATION_CSV = os.path.join(BASE_DIR, internal_config.WIKI_TAXONOMY_TREE_CSV)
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

def to_extant_bool(val):
    if isinstance(val, bool):
        return val
    return str(val or "").strip().lower() in ("extant", "true", "1", "yes")


def to_float_or_none(val):
    if val is None:
        return None
    text = str(val).strip()
    if not text or text == "-":
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def existing_table_columns(cursor, table_name):
    cursor.execute(f"PRAGMA table_info([{table_name}])")
    return [row[1] for row in cursor.fetchall()]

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
    n_occ = 0
    for row in data_species:
        occ_list = row.get("occurrences")
        if isinstance(occ_list, list):
            n_occ += sum(1 for occ in occ_list if isinstance(occ, dict))
    total_items = n_species + n_geo + n_taxo + n_occ

    if not config.BRIEF_CONSOLE:
        print(f"Total species/geo units/taxa branches/occurrences: {n_species}/{n_geo}/{n_taxo}/{n_occ}")
    logging.info(f"Summary total to import: {total_items} items (occurrences: {n_occ})")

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
        
        old_species_table = internal_config.TABLE_SPECIES
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (old_species_table,),
        )
        old_asset_ids = set()
        if cursor.fetchone():
            old_cols = existing_table_columns(cursor, old_species_table)
            if "asset_id" in old_cols:
                cursor.execute(f"SELECT asset_id FROM [{old_species_table}]")
                old_asset_ids.update(
                    str(r[0]).strip() for r in cursor.fetchall()
                    if r and r[0] is not None and str(r[0]).strip()
                )
            elif "genus" in old_cols and "species" in old_cols:
                cursor.execute(f"SELECT genus, species FROM [{old_species_table}]")
                for genus, species in cursor.fetchall():
                    if genus and species:
                        old_asset_ids.add(f"{genus}_{species}")

        mode_tables = [
            internal_config.TABLE_SPECIES,
            internal_config.TABLE_TAXONOMY,
        ]
        for t_name in mode_tables:
            cursor.execute(f"DROP TABLE IF EXISTS [{t_name}]")
            try:
                cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (t_name,))
            except:
                pass
            logging.info(f"Dropped existing mode table: {t_name}")

        if old_asset_ids:
            cursor.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
                (internal_config.TABLE_OCCURRENCES,),
            )
            if cursor.fetchone():
                cursor.executemany(
                    f"DELETE FROM [{internal_config.TABLE_OCCURRENCES}] WHERE asset_id = ?",
                    [(asset_id,) for asset_id in sorted(old_asset_ids)],
                )
                logging.info(
                    f"Removed old occurrences for {len(old_asset_ids)} assets of mode [{config.RESEARCH_MODE}]"
                )

        conn.commit()
        
        # Создаем таблицу видов текущего режима
        logging.info(f"Creating table: {internal_config.TABLE_SPECIES}")
        cursor.execute(f"""
            CREATE TABLE [{internal_config.TABLE_SPECIES}] (
                asset_id TEXT,
                genus TEXT, species TEXT, is_type BOOLEAN, is_extant BOOLEAN,
                status TEXT, pbdb_taxon_status TEXT, type_specimen TEXT,
                clade TEXT, stage TEXT, age_ma TEXT, author TEXT, year INTEGER
            )""")

        # Общая таблица находок PBDB (связь с видом по asset_id)
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS [{internal_config.TABLE_OCCURRENCES}] (
                asset_id TEXT,
                formation TEXT, cc TEXT, state TEXT,
                lat REAL, lng REAL, paleolat REAL, paleolng REAL
            )""")
        cursor.execute(
            f"CREATE INDEX IF NOT EXISTS [idx_occurrences_asset_id] "
            f"ON [{internal_config.TABLE_OCCURRENCES}] (asset_id)"
        )

        # Таблица геохронологии (общая для всех, пересоздаем безопасно)
        logging.info(f"Creating table: {internal_config.TABLE_GEOLOGY}")
        cursor.execute(f"DROP TABLE IF EXISTS [{internal_config.TABLE_GEOLOGY}]")
        cursor.execute(f"""
            CREATE TABLE [{internal_config.TABLE_GEOLOGY}] (
                eon TEXT, era TEXT, period TEXT, epoch TEXT, stage TEXT, start_ma REAL, uncertainty REAL
            )""")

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

    # В) Виды и находки PBDB
    logging.info("Starting Species import...")
    imported_occ = 0
    try:
        for row in data_species:
            is_catalog = "asset_id" in row
            asset_id_val = (
                str(row.get("asset_id") or "").strip()
                if is_catalog else ""
            ) or f"{row['genus']}_{row['species']}"

            status_val = row.get('taxon_status') if is_catalog else row.get('status')
            pbdb_status_val = (row.get('pbdb_taxon_status') or "") if is_catalog else ""
            type_specimen_val = (row.get('type_specimen') or "") if is_catalog else ""
            stage_val = row.get('geo_stage') if is_catalog else row.get('stage')
            age_val = row.get('age_ma') if is_catalog else row.get('age')

            is_type_val = row.get('is_type', 'False')
            is_extant_val = to_extant_bool(row.get('is_extant'))

            raw_y = row.get('year')
            clean_year = re.sub(r'\D', '', str(raw_y)) if raw_y is not None else None
            year_val = int(clean_year) if clean_year else None

            cursor.execute(f"""
                INSERT INTO [{internal_config.TABLE_SPECIES}] 
                (asset_id, genus, species, is_type, is_extant, status, pbdb_taxon_status,
                 type_specimen, clade, stage, age_ma, author, year)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (asset_id_val, row['genus'], row['species'], is_type_val, is_extant_val,
                 status_val, pbdb_status_val, type_specimen_val,
                 row.get('clade'), stage_val, age_val,
                 row.get('author'), year_val))

            current_progress += 1
            if not config.BRIEF_CONSOLE:
                sys.stdout.write(f"\rImporting... [{current_progress}/{total_items}]")
                sys.stdout.flush()
                time.sleep(0.0001)

            occurrences = row.get("occurrences") if is_catalog else []
            cursor.execute(
                f"DELETE FROM [{internal_config.TABLE_OCCURRENCES}] WHERE asset_id = ?",
                (asset_id_val,),
            )
            if isinstance(occurrences, list):
                for occ in occurrences:
                    if not isinstance(occ, dict):
                        continue
                    cursor.execute(f"""
                        INSERT INTO [{internal_config.TABLE_OCCURRENCES}]
                        (asset_id, formation, cc, state, lat, lng, paleolat, paleolng)
                        VALUES (?,?,?,?,?,?,?,?)""",
                        (
                            asset_id_val,
                            occ.get('formation', '') or '',
                            occ.get('cc', '') or '',
                            occ.get('state', '') or '',
                            to_float_or_none(occ.get('lat')),
                            to_float_or_none(occ.get('lng')),
                            to_float_or_none(occ.get('paleolat')),
                            to_float_or_none(occ.get('paleolng')),
                        ))
                    imported_occ += 1
                    current_progress += 1
                    if not config.BRIEF_CONSOLE:
                        sys.stdout.write(f"\rImporting... [{current_progress}/{total_items}]")
                        sys.stdout.flush()
        logging.info(f"Species table: OK (Imported {n_species} records)")
        logging.info(f"Occurrences table: OK (Imported {imported_occ} records)")
    except Exception as e: 
        errors.append(f"Species import failed: {e}")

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