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
PBDB_DATA_PATH = os.path.join(BASE_DIR, internal_config.PBDB_FAUNA_JSON)
FORMATIONS_JSON = os.path.join(BASE_DIR, internal_config.FORMATIONS_JSON)
PBDB_FORMATIONS_JSON = os.path.join(BASE_DIR, internal_config.PBDB_FORMATIONS_JSON)

DB_DIR = os.path.join(BASE_DIR, "database")
DB_FILE = os.path.join(DB_DIR, internal_config.DB_NAME)

SQL_DIR = os.path.join(DB_DIR, "sql")
SQL_FILE = os.path.join(SQL_DIR, "queries.sql")
T_SQL = os.path.join(BASE_DIR, "templates", "queries_template.sql")

LOG_FILE = os.path.join(internal_config.LOGS_DIR, "build_db.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

MISSING_VAL = "-"

OCCURRENCE_STATUS_VALID = "valid"
OCCURRENCE_STATUS_CONTROVERSIAL = "controversial"
OCCURRENCE_AGE_TOLERANCE_MA = 2.5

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


def clean_text(val):
    text = str(val if val is not None else "").strip()
    return "" if text == "-" else text


def normalize_species_status(val):
    text = clean_text(val)
    low = text.lower()
    if low == "provisional":
        return "controversial"
    if low == "dubious":
        return "dubium"
    return text


def normalize_pbdb_status(val):
    text = clean_text(val)
    low = text.lower()
    if low == "not_found":
        return ""
    if low == "dubious":
        return "dubium"
    return text


def clean_formation_name(value):
    text = clean_text(value)
    while len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        text = text[1:-1].strip()
    return internal_config.canonical_formation_name(" ".join(text.split()))


def normalize_formation_key(value):
    return clean_formation_name(value).casefold()


def build_formation_age_index(formations):
    index = {}
    if not isinstance(formations, dict):
        return index
    for name, record in formations.items():
        key = normalize_formation_key(name)
        if not key or not isinstance(record, dict):
            continue
        index[key] = (
            to_float_or_none(record.get("max_ma")),
            to_float_or_none(record.get("min_ma")),
        )
    return index


def build_stage_interval_index(geo_rows):
    index = []
    boundaries = []
    for row in geo_rows or []:
        if not isinstance(row, dict):
            continue
        stage_name = clean_text(row.get("stage"))
        base_ma = to_float_or_none(row.get("start_ma"))
        if base_ma is None:
            continue
        boundaries.append((base_ma, stage_name))
    boundaries.sort(key=lambda item: item[0])
    previous_base = 0.0
    for base_ma, stage_name in boundaries:
        if stage_name:
            index.append((stage_name.casefold(), previous_base, base_ma))
        previous_base = base_ma
    return index


def get_stages_for_interval(age_max, age_min, stage_intervals):
    if not stage_intervals:
        return set()
    interval_max = max(age_max, age_min)
    interval_min = min(age_max, age_min)
    return {
        stage_name
        for stage_name, top_ma, base_ma in stage_intervals
        if min(interval_max, base_ma) - max(interval_min, top_ma) > 1e-9
    }


def ages_compatible(age_max, age_min, other_max, other_min, stage_intervals=None):
    age_max, age_min = max(age_max, age_min), min(age_max, age_min)
    other_max, other_min = max(other_max, other_min), min(other_max, other_min)
    if other_min <= age_max and other_max >= age_min:
        return True
    age_gap = max(other_min - age_max, age_min - other_max)
    if age_gap <= OCCURRENCE_AGE_TOLERANCE_MA:
        return True
    age_stages = get_stages_for_interval(age_max, age_min, stage_intervals)
    other_stages = get_stages_for_interval(other_max, other_min, stage_intervals)
    return bool(age_stages & other_stages)


def classify_occurrence(
    species_age_max,
    species_age_min,
    formation_name,
    formation_ages,
    stage_intervals=None,
    occurrence_age_max=None,
    occurrence_age_min=None,
):
    species_max = to_float_or_none(species_age_max)
    species_min = to_float_or_none(species_age_min)
    if species_max is None or species_min is None:
        return OCCURRENCE_STATUS_VALID
    if species_max < species_min:
        species_max, species_min = species_min, species_max

    record = (formation_ages or {}).get(normalize_formation_key(formation_name))
    if not record:
        return OCCURRENCE_STATUS_VALID
    formation_max, formation_min = record
    if formation_max is None or formation_min is None:
        return OCCURRENCE_STATUS_VALID
    formation_max, formation_min = max(formation_max, formation_min), min(formation_max, formation_min)

    if not ages_compatible(species_max, species_min, formation_max, formation_min, stage_intervals):
        return OCCURRENCE_STATUS_CONTROVERSIAL

    occurrence_max = to_float_or_none(occurrence_age_max)
    occurrence_min = to_float_or_none(occurrence_age_min)
    if occurrence_max is not None and occurrence_min is not None:
        if not ages_compatible(occurrence_max, occurrence_min, formation_max, formation_min, stage_intervals):
            return OCCURRENCE_STATUS_CONTROVERSIAL

    return OCCURRENCE_STATUS_VALID


def species_pbdb_key(row):
    genus = clean_text(row.get("genus"))
    species = clean_text(row.get("species"))
    return " ".join(f"{genus} {species}".split()).lower()


def get_pbdb_occurrences(row, pbdb_index):
    record = (pbdb_index or {}).get(species_pbdb_key(row))
    if not isinstance(record, dict):
        return []
    occurrences = record.get("occurrences")
    if not isinstance(occurrences, list):
        return []
    return [occ for occ in occurrences if isinstance(occ, dict)]


def load_existing_occurrences():
    if not os.path.exists(DB_FILE):
        return {}
    result = {}
    try:
        conn = sqlite3.connect(DB_FILE)
        cursor = conn.cursor()
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (internal_config.TABLE_OCCURRENCES,),
        )
        if not cursor.fetchone():
            conn.close()
            return {}
        columns = [
            row[1]
            for row in cursor.execute(
                f"PRAGMA table_info([{internal_config.TABLE_OCCURRENCES}])"
            ).fetchall()
        ]
        has_status = "status" in columns
        select_status = "status" if has_status else "'' AS status"
        select_age_max = "age_max" if "age_max" in columns else "NULL AS age_max"
        select_age_min = "age_min" if "age_min" in columns else "NULL AS age_min"
        cursor.execute(
            f"SELECT asset_id, formation, cc, state, lat, lng, paleolat, paleolng, "
            f"{select_status}, {select_age_max}, {select_age_min} "
            f"FROM [{internal_config.TABLE_OCCURRENCES}]"
        )
        for (
            asset_id, formation, cc, state, lat, lng, paleolat, paleolng,
            status, age_max, age_min,
        ) in cursor.fetchall():
            key = str(asset_id or "").strip()
            if not key:
                continue
            result.setdefault(key, []).append({
                "formation": clean_formation_name(formation),
                "cc": cc,
                "state": state,
                "lat": lat,
                "lng": lng,
                "paleolat": paleolat,
                "paleolng": paleolng,
                "age_max": age_max,
                "age_min": age_min,
                "status": status,
            })
        conn.close()
    except Exception as e:
        logging.warning(f"Failed to read existing occurrences: {e}")
        return {}
    return result


def normalize_formation_record(record):
    if not isinstance(record, dict):
        return None, None, "", "pbdb"
    source = str(record.get("source") or "pbdb").strip().lower()
    if source not in ("wiki", "geo", "pbdb"):
        source = "pbdb"
    return (
        to_float_or_none(record.get("max_ma")),
        to_float_or_none(record.get("min_ma")),
        str(record.get("cc") or "").strip(),
        source,
    )


def ensure_formations_schema(cursor):
    table = internal_config.TABLE_FORMATIONS
    cursor.execute(f"PRAGMA table_info([{table}])")
    columns = [row[1] for row in cursor.fetchall()]
    if not columns:
        cursor.execute(f"""
            CREATE TABLE [{table}] (
                formation TEXT PRIMARY KEY,
                max_ma REAL,
                min_ma REAL,
                cc TEXT,
                source TEXT
            )""")
        return
    if "source" not in columns:
        cursor.execute(f"ALTER TABLE [{table}] ADD COLUMN source TEXT")
    if "geo_ref" in columns:
        temp_table = f"{table}__new"
        cursor.execute(f"DROP TABLE IF EXISTS [{temp_table}]")
        cursor.execute(f"""
            CREATE TABLE [{temp_table}] (
                formation TEXT PRIMARY KEY,
                max_ma REAL,
                min_ma REAL,
                cc TEXT,
                source TEXT
            )""")
        cursor.execute(
            f"INSERT INTO [{temp_table}] (formation, max_ma, min_ma, cc, source) "
            f"SELECT formation, max_ma, min_ma, cc, source FROM [{table}]"
        )
        cursor.execute(f"DROP TABLE [{table}]")
        cursor.execute(f"ALTER TABLE [{temp_table}] RENAME TO [{table}]")
        logging.info(f"Removed legacy geo_ref column from table: {table}")


def sync_formations_table(cursor, current_metadata):
    ensure_formations_schema(cursor)
    cursor.execute(
        f"SELECT formation, max_ma, min_ma, cc, source FROM [{internal_config.TABLE_FORMATIONS}]"
    )
    existing_rows = {}
    for formation, max_ma, min_ma, cc, source in cursor.fetchall():
        name = clean_formation_name(formation)
        if name:
            source_value = str(source or "pbdb").strip().lower()
            if source_value not in ("wiki", "geo", "pbdb"):
                source_value = "pbdb"
            existing_rows[name] = (
                to_float_or_none(max_ma),
                to_float_or_none(min_ma),
                str(cc or "").strip(),
                source_value,
            )

    metadata = {}
    for raw_name, record in (current_metadata or {}).items():
        name = clean_formation_name(raw_name)
        if name:
            metadata[name] = record
    metadata_lower = {name.casefold(): record for name, record in metadata.items()}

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
            clean_formation_name(formation)
            for (formation,) in cursor.fetchall()
            if clean_formation_name(formation)
        )

    rows = []
    for formation in sorted(referenced, key=lambda x: x.casefold()):
        if formation in metadata:
            max_ma, min_ma, cc, source = normalize_formation_record(metadata[formation])
        elif formation.casefold() in metadata_lower:
            max_ma, min_ma, cc, source = normalize_formation_record(
                metadata_lower[formation.casefold()]
            )
        elif formation in existing_rows:
            max_ma, min_ma, cc, source = existing_rows[formation]
        else:
            max_ma, min_ma, cc, source = None, None, "", "pbdb"
        rows.append((formation, max_ma, min_ma, cc, source))

    cursor.execute(f"DELETE FROM [{internal_config.TABLE_FORMATIONS}]")
    cursor.executemany(
        f"INSERT INTO [{internal_config.TABLE_FORMATIONS}] "
        "(formation, max_ma, min_ma, cc, source) VALUES (?,?,?,?,?)",
        rows,
    )
    logging.info(f"Formations table: OK ({len(rows)} unique formations)")


def push_database_to_hf(db_path=DB_FILE, repo_path=None):
    """Загружает SQLite-базу в Hugging Face репозиторий хранилища."""
    if not os.path.exists(db_path):
        logging.error(f"Database file not found for HF upload: {db_path}")
        return False

    try:
        from huggingface_hub import HfApi
        from production import storage_transport
    except ImportError as e:
        logging.error(f"HF database upload unavailable: {e}")
        return False

    repo_id = getattr(storage_transport, "HF_DB_REPO_ID", "")
    repo_type = getattr(storage_transport, "HF_REPO_TYPE", "dataset")
    revision = getattr(storage_transport, "HF_REVISION", "main")
    if not repo_id:
        logging.error("HF repository id is not configured")
        return False

    rel_path = repo_path or f"database/{os.path.basename(db_path)}"
    try:
        storage_transport._silence_hf()
        api = HfApi(token=storage_transport._hf_token())
        api.upload_file(
            path_or_fileobj=db_path,
            path_in_repo=rel_path,
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            commit_message=f"Update {rel_path} [{config.RESEARCH_MODE}]",
        )
        logging.info(
            f"Database uploaded to HF: {repo_id}/{rel_path} "
            f"(revision: {revision})"
        )
        return True
    except Exception as e:
        logging.error(f"HF database upload failed: {e}")
        return False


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
    data_formations = {}
    pbdb_index = {}
    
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

        # Формации (метаданные для глобальной таблицы formations)
        formations_source = FORMATIONS_JSON if os.path.exists(FORMATIONS_JSON) else PBDB_FORMATIONS_JSON
        if os.path.exists(formations_source):
            logging.info(f"Opening formations source: {formations_source}")
            with open(formations_source, 'r', encoding='utf-8') as f:
                loaded_formations = json.load(f)
            if isinstance(loaded_formations, dict):
                data_formations = loaded_formations
                logging.info(f"Detected {len(data_formations)} formation metadata records")

        # Находки PBDB: источник — research-слой
        if os.path.exists(PBDB_DATA_PATH):
            logging.info(f"Opening PBDB source: {PBDB_DATA_PATH}")
            with open(PBDB_DATA_PATH, 'r', encoding='utf-8') as f:
                loaded_pbdb = json.load(f)
            if isinstance(loaded_pbdb, dict):
                for key, record in loaded_pbdb.items():
                    if not isinstance(record, dict):
                        continue
                    normalized_key = " ".join(str(key).strip().split()).lower()
                    if normalized_key:
                        pbdb_index[normalized_key] = record
                logging.info(f"Detected {len(pbdb_index)} PBDB species records")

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
        return False

    existing_occurrences = load_existing_occurrences()
    formation_ages = build_formation_age_index(data_formations)
    stage_intervals = build_stage_interval_index(data_geo)

    def get_species_occurrences(row):
        if species_pbdb_key(row) in pbdb_index:
            return get_pbdb_occurrences(row, pbdb_index)
        asset_id = clean_text(row.get("asset_id")) or f"{clean_text(row.get('genus'))}_{clean_text(row.get('species'))}"
        return existing_occurrences.get(asset_id, [])

    n_species = len(data_species)
    n_geo = len(data_geo)
    n_taxo = len(data_taxo) - 1 if len(data_taxo) > 0 else 0
    n_occ = sum(len(get_species_occurrences(row)) for row in data_species)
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
        
        # [!] 3. ТОЧЕЧНАЯ ОЧИСТКА ТОЛЬКО ТАБЛИЦ ТЕКУЩЕЙ ГРУППЫ
        # Таблицы группы имеют префикс <mode>_ и не затрагивают другие группы.
        logging.info(f"Refreshing tables for mode [{config.RESEARCH_MODE}]...")

        # Разовая миграция со старой плоской схемы: <mode> (виды) + общая occurrences.
        legacy_species_table = config.RESEARCH_MODE
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (legacy_species_table,),
        )
        if cursor.fetchone():
            current_tables = {
                internal_config.TABLE_SPECIES,
                internal_config.TABLE_TAXONOMY,
                internal_config.TABLE_OCCURRENCES,
            }
            for legacy_table in (legacy_species_table, "occurrences"):
                if legacy_table in current_tables:
                    continue
                cursor.execute(f"DROP TABLE IF EXISTS [{legacy_table}]")
                try:
                    cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (legacy_table,))
                except sqlite3.OperationalError:
                    pass
                logging.info(f"Dropped legacy table: {legacy_table}")

        mode_tables = [
            internal_config.TABLE_SPECIES,
            internal_config.TABLE_TAXONOMY,
            internal_config.TABLE_OCCURRENCES,
        ]
        for t_name in mode_tables:
            cursor.execute(f"DROP TABLE IF EXISTS [{t_name}]")
            try:
                cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (t_name,))
            except sqlite3.OperationalError:
                pass
            logging.info(f"Dropped existing mode table: {t_name}")

        conn.commit()
        
        # Создаем таблицу видов текущего режима
        logging.info(f"Creating table: {internal_config.TABLE_SPECIES}")
        cursor.execute(f"""
            CREATE TABLE [{internal_config.TABLE_SPECIES}] (
                asset_id TEXT,
                genus TEXT, species TEXT, is_type BOOLEAN, is_extant BOOLEAN,
                status TEXT, pbdb_status TEXT, type_specimen TEXT,
                clade TEXT, age_max REAL, age_min REAL, stage TEXT, formation TEXT,
                cc TEXT, author TEXT, year INTEGER
            )""")

        # Таблица находок PBDB текущей группы (связь с видом по asset_id)
        cursor.execute(f"""
            CREATE TABLE [{internal_config.TABLE_OCCURRENCES}] (
                asset_id TEXT,
                formation TEXT, status TEXT,
                age_max REAL, age_min REAL, cc TEXT, state TEXT,
                lat REAL, lng REAL, paleolat REAL, paleolng REAL
            )""")
        cursor.execute(
            f"CREATE INDEX [idx_{internal_config.TABLE_OCCURRENCES}_asset_id] "
            f"ON [{internal_config.TABLE_OCCURRENCES}] (asset_id)"
        )

        # Таблица геохронологии (общая для всех, пересоздаем безопасно)
        logging.info(f"Creating table: {internal_config.TABLE_GEOLOGY}")
        cursor.execute(f"DROP TABLE IF EXISTS [{internal_config.TABLE_GEOLOGY}]")
        cursor.execute(f"""
            CREATE TABLE [{internal_config.TABLE_GEOLOGY}] (
                eon TEXT, era TEXT, period TEXT, epoch TEXT, stage TEXT, start_ma REAL, uncertainty REAL
            )""")

        # Общая таблица формаций (наполняется после импорта находок всех групп)
        ensure_formations_schema(cursor)

        # Таблица таксономии текущего режима
        if len(data_taxo) > 0:
            logging.info(f"Creating table: {internal_config.TABLE_TAXONOMY}")
            cursor.execute(f"CREATE TABLE [{internal_config.TABLE_TAXONOMY}] (clade TEXT PRIMARY KEY, path TEXT)")
        
        conn.commit()
    except Exception as e:
        msg = f"Database structure creation failed: {e}"
        print(f"[ERROR] {msg}")
        logging.error(msg)
        try:
            conn.close()
        except Exception:
            pass
        return False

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
    imported_controversial = 0
    try:
        for row in data_species:
            is_catalog = "asset_id" in row
            asset_id_val = (
                str(row.get("asset_id") or "").strip()
                if is_catalog else ""
            ) or f"{row['genus']}_{row['species']}"

            status_val = normalize_species_status(
                row.get('taxon_status') if is_catalog else row.get('status')
            )
            pbdb_status_val = normalize_pbdb_status(row.get('pbdb_status')) if is_catalog else ""
            type_specimen_val = (row.get('type_specimen') or "") if is_catalog else ""
            stage_val = row.get('geo_stage') if is_catalog else row.get('stage')
            age_max_val = to_float_or_none(row.get('age_max'))
            age_min_val = to_float_or_none(row.get('age_min'))

            is_type_val = row.get('is_type', 'False')
            is_extant_val = to_extant_bool(row.get('is_extant'))

            raw_y = row.get('year')
            clean_year = re.sub(r'\D', '', str(raw_y)) if raw_y is not None else None
            year_val = int(clean_year) if clean_year else None

            occurrences = get_species_occurrences(row)
            prepared_occurrences = []
            valid_formations = set()
            valid_cc = set()
            if isinstance(occurrences, list):
                for occ in occurrences:
                    if not isinstance(occ, dict):
                        continue
                    formation_val = clean_formation_name(occ.get('formation'))
                    cc_val = clean_text(occ.get('cc'))
                    occ_status = classify_occurrence(
                        age_max_val,
                        age_min_val,
                        formation_val,
                        formation_ages,
                        stage_intervals,
                        occurrence_age_max=occ.get('age_max'),
                        occurrence_age_min=occ.get('age_min'),
                    )
                    prepared_occurrences.append((
                        asset_id_val,
                        formation_val,
                        occ_status,
                        to_float_or_none(occ.get('age_max')),
                        to_float_or_none(occ.get('age_min')),
                        cc_val,
                        clean_text(occ.get('state')),
                        to_float_or_none(occ.get('lat')),
                        to_float_or_none(occ.get('lng')),
                        to_float_or_none(occ.get('paleolat')),
                        to_float_or_none(occ.get('paleolng')),
                    ))
                    if occ_status == OCCURRENCE_STATUS_VALID:
                        if formation_val:
                            valid_formations.add(formation_val)
                        if cc_val:
                            valid_cc.add(cc_val)

            formations_val = ", ".join(sorted(valid_formations, key=str.casefold))
            cc_val = ", ".join(sorted(valid_cc))

            cursor.execute(f"""
                INSERT INTO [{internal_config.TABLE_SPECIES}] 
                (asset_id, genus, species, is_type, is_extant, status, pbdb_status,
                 type_specimen, clade, age_max, age_min, stage, formation, cc, author, year)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (asset_id_val, row['genus'], row['species'], is_type_val, is_extant_val,
                 status_val, pbdb_status_val, type_specimen_val,
                 row.get('clade'), age_max_val, age_min_val, stage_val, formations_val,
                 cc_val, row.get('author'), year_val))

            current_progress += 1
            if not config.BRIEF_CONSOLE:
                sys.stdout.write(f"\rImporting... [{current_progress}/{total_items}]")
                sys.stdout.flush()
                time.sleep(0.0001)

            cursor.execute(
                f"DELETE FROM [{internal_config.TABLE_OCCURRENCES}] WHERE asset_id = ?",
                (asset_id_val,),
            )
            for occ_record in prepared_occurrences:
                cursor.execute(f"""
                    INSERT INTO [{internal_config.TABLE_OCCURRENCES}]
                    (asset_id, formation, status, age_max, age_min, cc, state,
                     lat, lng, paleolat, paleolng)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                    occ_record)
                imported_occ += 1
                if occ_record[2] == OCCURRENCE_STATUS_CONTROVERSIAL:
                    imported_controversial += 1
                current_progress += 1
                if not config.BRIEF_CONSOLE:
                    sys.stdout.write(f"\rImporting... [{current_progress}/{total_items}]")
                    sys.stdout.flush()
        logging.info(f"Species table: OK (Imported {n_species} records)")
        logging.info(
            f"Occurrences table: OK (Imported {imported_occ} records; "
            f"valid: {imported_occ - imported_controversial}, controversial: {imported_controversial})"
        )
    except Exception as e: 
        errors.append(f"Species import failed: {e}")

    try:
        sync_formations_table(cursor, data_formations)
    except Exception as e:
        errors.append(f"Formations sync failed: {e}")

    conn.commit()
    conn.close()

    if not config.BRIEF_CONSOLE:
        print()
    if errors:
        for err in errors:
            print(f"[ERROR] {err}")
            logging.error(err)
        logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
        return False

    logging.info("Import completed successfully.")

    # 5. SQL ФАЙЛ (из шаблона)
    if os.path.exists(T_SQL):
        try:
            if not os.path.exists(SQL_DIR): os.makedirs(SQL_DIR, exist_ok=True)
            with open(T_SQL, "r", encoding="utf-8") as f:
                sql_template = f.read()
            
            sql_content = sql_template.format(
                table_species=internal_config.TABLE_SPECIES,
                table_taxonomy=internal_config.TABLE_TAXONOMY,
                table_occurrences=internal_config.TABLE_OCCURRENCES,
                table_formations=internal_config.TABLE_FORMATIONS,
                table_geology=internal_config.TABLE_GEOLOGY,
            )
            with open(SQL_FILE, 'w', encoding='utf-8') as f: 
                f.write(sql_content)
            logging.info(f"SQL queries template created from file.")
        except Exception as e:
            msg = f"SQL template failed: {e}"
            logging.error(msg)
            print(f"[ERROR] {msg}")
            logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
            return False

    logging.info(f"Database saved to {DB_FILE}")
    logging.info(f"SQL queries saved to {SQL_FILE}")

    # Временно отключено для анализа режима pterosaurs.
    # if not push_database_to_hf():
    #     msg = "Database built locally, but upload to Hugging Face failed"
    #     logging.error(msg)
    #     logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
    #     if config.BRIEF_CONSOLE:
    #         print("HF upload failed")
    #     else:
    #         print(f"[ERROR] {msg}")
    #     return False
    logging.info("HF database upload skipped (temporarily disabled)")

    logging.info("--- SCRIPT END: BUILD_DB ---")

    if config.BRIEF_CONSOLE:
        print(f"Database saved locally ({total_items} records); HF push skipped")
    else:
        print("Import completed.")
        print(f"Imported records: species {n_species}, geochronology {n_geo}, taxonomy {n_taxo}, occurrences {imported_occ}")
        print(f"Database saved to: {DB_FILE}")
        print(f"SQL queries saved to: {SQL_FILE}")
        print("Database saved locally; Hugging Face push skipped.")
        print("Script ended: BUILD_DB")
    return True

if __name__ == "__main__":
    if not build_database():
        sys.exit(1)