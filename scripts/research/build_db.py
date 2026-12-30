import sys
sys.dont_write_bytecode = True

import argparse
import sqlite3
import csv
import json
import os
import re
import logging

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

# --- ПУТИ И НАСТРОЙКИ ---
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

GEO_CSV = os.path.join(BASE_DIR, internal_config.GEOCHRONOLOGY_REF_CSV)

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
FORMATION_AGE_EPS = 1e-9
PBDB_FORMATION_MAX_RELIABLE_SPAN_MA = 50.0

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


def canonical_formation_cc(value):
    codes = {
        part.strip().upper()
        for part in clean_text(value).split(",")
        if part.strip()
    }
    return ",".join(sorted(codes))


def format_ma_value(value):
    if value is None:
        return "-"
    text = f"{float(value):.9f}".rstrip("0").rstrip(".")
    return "0" if text in ("", "-0") else text


def format_age_range(max_ma, min_ma):
    if max_ma is None or min_ma is None:
        return "-"
    return f"{format_ma_value(max_ma)}-{format_ma_value(min_ma)}"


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


def mode_source_paths(mode):
    values = internal_config.build_mode_values(mode)
    return {
        "synced_csv": os.path.join(BASE_DIR, values["WIKI_FAUNA_SYNCED_CSV"]),
        "taxonomy_csv": os.path.join(BASE_DIR, values["WIKI_TAXONOMY_TREE_CSV"]),
        "catalog": os.path.join(BASE_DIR, values["MASTER_CATALOG"]),
        "pbdb_json": os.path.join(BASE_DIR, values["PBDB_FAUNA_JSON"]),
        "formations_json": os.path.join(BASE_DIR, values["FORMATIONS_JSON"]),
        "pbdb_formations_json": os.path.join(BASE_DIR, values["PBDB_FORMATIONS_JSON"]),
    }


def normalize_modes(raw_modes):
    modes = []
    for raw in raw_modes or []:
        for part in str(raw).split(","):
            mode = part.strip().lower()
            if mode and mode not in modes:
                modes.append(mode)
    if not modes:
        raise ValueError("No research modes specified")
    unknown = [mode for mode in modes if mode not in internal_config.WIKI_SETTINGS]
    if unknown:
        allowed = ", ".join(internal_config.WIKI_SETTINGS.keys())
        raise ValueError(
            f"Unknown research mode(s): {', '.join(unknown)}. Allowed: {allowed}"
        )
    return modes


def mode_status_path(mode):
    values = internal_config.build_mode_values(mode)
    return os.path.join(BASE_DIR, values["STORAGE_ROOT"], "pipeline_status.json")


def discover_available_modes():
    """Режимы для --all: успешные по статусу либо legacy-режимы с каталогом."""
    modes = []
    for mode in internal_config.WIKI_SETTINGS:
        status_path = mode_status_path(mode)
        if os.path.exists(status_path):
            try:
                with open(status_path, "r", encoding="utf-8") as f:
                    status_data = json.load(f)
            except Exception as e:
                logging.warning(f"Failed to read pipeline status for [{mode}]: {e}")
                continue
            if not isinstance(status_data, dict) or status_data.get("status") != "success":
                continue
            modes.append(mode)
            continue
        if os.path.exists(mode_source_paths(mode)["catalog"]):
            modes.append(mode)
    return modes


def load_geo_rows():
    if not os.path.exists(GEO_CSV):
        logging.warning(f"Geochronology source not found: {GEO_CSV}")
        return []
    logging.info(f"Opening geochronology source: {GEO_CSV}")
    with open(GEO_CSV, 'r', encoding='utf-8-sig') as f:
        rows = list(csv.DictReader(f, delimiter=';'))
    logging.info(f"Detected {len(rows)} geo units")
    return rows


def load_mode_sources(mode):
    paths = mode_source_paths(mode)
    data_taxo = []
    data_species = []
    data_formations = {}
    pbdb_index = {}

    if os.path.exists(paths["taxonomy_csv"]):
        logging.info(f"Opening taxonomy source [{mode}]: {paths['taxonomy_csv']}")
        with open(paths["taxonomy_csv"], 'r', encoding='utf-8-sig') as f:
            data_taxo = list(csv.reader(f, delimiter=';'))
        logging.info(f"Detected {len(data_taxo) - 1} taxonomy branches [{mode}]")

    formations_source = (
        paths["formations_json"]
        if os.path.exists(paths["formations_json"])
        else paths["pbdb_formations_json"]
    )
    if os.path.exists(formations_source):
        logging.info(f"Opening formations source [{mode}]: {formations_source}")
        with open(formations_source, 'r', encoding='utf-8') as f:
            loaded_formations = json.load(f)
        if isinstance(loaded_formations, dict):
            data_formations = loaded_formations
            logging.info(f"Detected {len(data_formations)} formation metadata records [{mode}]")

    if os.path.exists(paths["pbdb_json"]):
        logging.info(f"Opening PBDB source [{mode}]: {paths['pbdb_json']}")
        with open(paths["pbdb_json"], 'r', encoding='utf-8') as f:
            loaded_pbdb = json.load(f)
        if isinstance(loaded_pbdb, dict):
            for key, record in loaded_pbdb.items():
                if not isinstance(record, dict):
                    continue
                normalized_key = " ".join(str(key).strip().split()).lower()
                if normalized_key:
                    pbdb_index[normalized_key] = record
            logging.info(f"Detected {len(pbdb_index)} PBDB species records [{mode}]")

    if os.path.exists(paths["catalog"]):
        logging.info(f"Opening species source (catalog) [{mode}]: {paths['catalog']}")
        with open(paths["catalog"], 'r', encoding='utf-8') as f:
            catalog = json.load(f)
        if isinstance(catalog, list):
            data_species = [
                it for it in catalog
                if isinstance(it, dict)
                and not it.get('is_archived', False)
                and it.get('genus') and it.get('species')
            ]

    if not data_species and os.path.exists(paths["synced_csv"]):
        logging.info(f"Catalog empty/missing; fallback species source [{mode}]: {paths['synced_csv']}")
        with open(paths["synced_csv"], 'r', encoding='utf-8-sig') as f:
            data_species = list(csv.DictReader(f, delimiter=';'))

    if not os.path.exists(paths["catalog"]) and not os.path.exists(paths["synced_csv"]):
        raise RuntimeError(
            f"No species source for mode [{mode}]: catalog and synced CSV are missing"
        )

    data_species = sorted(data_species, key=species_sort_key)
    logging.info(f"Detected {len(data_species)} species records [{mode}]")
    return {
        "data_taxo": data_taxo,
        "data_species": data_species,
        "data_formations": data_formations,
        "pbdb_index": pbdb_index,
    }


def load_existing_occurrences(cursor, mode):
    result = {}
    table_name = internal_config.mode_table_names(mode)["occurrences"]
    try:
        cursor.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
            (table_name,),
        )
        if not cursor.fetchone():
            return {}
        columns = [
            row[1]
            for row in cursor.execute(
                f"PRAGMA table_info([{table_name}])"
            ).fetchall()
        ]
        select_status = "status" if "status" in columns else "'' AS status"
        select_age_max = "age_max" if "age_max" in columns else "NULL AS age_max"
        select_age_min = "age_min" if "age_min" in columns else "NULL AS age_min"
        cursor.execute(
            f"SELECT asset_id, formation, cc, state, lat, lng, paleolat, paleolng, "
            f"{select_status}, {select_age_max}, {select_age_min} "
            f"FROM [{table_name}]"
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
    except Exception as e:
        logging.warning(f"Failed to read existing occurrences for [{mode}]: {e}")
        return result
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


def formation_record_tuple(record):
    max_ma, min_ma, cc, source = normalize_formation_record(record)
    return (
        round(max_ma, 9) if max_ma is not None else None,
        round(min_ma, 9) if min_ma is not None else None,
        canonical_formation_cc(cc),
        source,
    )


def pbdb_formation_tuple(record):
    max_ma = to_float_or_none(record.get("max_ma"))
    min_ma = to_float_or_none(record.get("min_ma"))
    if max_ma is None or min_ma is None:
        max_ma, min_ma = None, None
    else:
        max_ma, min_ma = max(max_ma, min_ma), min(max_ma, min_ma)
        max_ma, min_ma = round(max_ma, 9), round(min_ma, 9)
    return (max_ma, min_ma, canonical_formation_cc(record.get("cc")))


def format_formation_record(record):
    max_ma, min_ma, cc, source = record
    return f"{source} {format_age_range(max_ma, min_ma)} [{cc or '-'}]"


def format_pbdb_formation_record(record):
    max_ma, min_ma, cc = record
    return f"pbdb {format_age_range(max_ma, min_ma)} [{cc or '-'}]"


def load_all_formation_metadata():
    final_by_mode = {}
    pbdb_by_mode = {}
    for mode in internal_config.WIKI_SETTINGS:
        paths = mode_source_paths(mode)
        for key, path, target in (
            ("formations_json", paths["formations_json"], final_by_mode),
            ("pbdb_formations_json", paths["pbdb_formations_json"], pbdb_by_mode),
        ):
            if not os.path.exists(path):
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict):
                    raise ValueError("root must be an object")
            except Exception as e:
                logging.warning(f"Failed to read {key} for [{mode}]: {e}")
                continue
            target[mode] = loaded
            logging.info(f"Detected {len(loaded)} formation metadata records [{mode}] from {os.path.basename(path)}")
    return final_by_mode, pbdb_by_mode


def load_all_occurrence_table_names(cursor):
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
    )
    return sorted(
        name for (name,) in cursor.fetchall() if name.endswith("_occurrences")
    )


def add_formation_profile_sample(profiles, name, age_max, age_min, cc, mode):
    if not name:
        return
    key = name.casefold()
    entry = profiles.setdefault(key, {
        "names": set(),
        "modes": set(),
        "max_values": [],
        "min_values": [],
        "cc": set(),
        "count": 0,
    })
    entry["names"].add(name)
    if mode:
        entry["modes"].add(mode)
    entry["count"] += 1
    age_max_val = to_float_or_none(age_max)
    age_min_val = to_float_or_none(age_min)
    if age_max_val is not None and age_min_val is not None:
        entry["max_values"].append(max(age_max_val, age_min_val))
        entry["min_values"].append(min(age_max_val, age_min_val))
    for code in canonical_formation_cc(cc).split(","):
        if code:
            entry["cc"].add(code)


def build_formation_occurrence_profiles(cursor):
    profiles = {}
    for table_name in load_all_occurrence_table_names(cursor):
        mode = table_name[: -len("_occurrences")]
        columns = {
            row[1]
            for row in cursor.execute(f"PRAGMA table_info([{table_name}])").fetchall()
        }
        if "formation" not in columns:
            continue
        select_age_max = "age_max" if "age_max" in columns else "NULL"
        select_age_min = "age_min" if "age_min" in columns else "NULL"
        select_cc = "cc" if "cc" in columns else "NULL"
        cursor.execute(
            f"SELECT formation, {select_age_max}, {select_age_min}, {select_cc} "
            f"FROM [{table_name}]"
        )
        for formation, age_max, age_min, cc in cursor.fetchall():
            add_formation_profile_sample(
                profiles,
                clean_formation_name(formation),
                age_max,
                age_min,
                cc,
                mode,
            )

    for mode in internal_config.WIKI_SETTINGS:
        source_path = mode_source_paths(mode)["pbdb_json"]
        if not os.path.exists(source_path):
            continue
        try:
            with open(source_path, "r", encoding="utf-8") as f:
                loaded = json.load(f)
        except Exception as e:
            logging.warning(f"Failed to read occurrence profiles for [{mode}]: {e}")
            continue
        if not isinstance(loaded, dict):
            logging.warning(f"Occurrence source is not a JSON object [{mode}]: {source_path}")
            continue
        mode_keys = set()
        for record in loaded.values():
            if not isinstance(record, dict):
                continue
            occurrences = record.get("occurrences")
            if not isinstance(occurrences, list):
                continue
            for occurrence in occurrences:
                if not isinstance(occurrence, dict):
                    continue
                name = clean_formation_name(occurrence.get("formation"))
                if not name:
                    continue
                mode_keys.add(name.casefold())
                add_formation_profile_sample(
                    profiles,
                    name,
                    occurrence.get("age_max"),
                    occurrence.get("age_min"),
                    occurrence.get("cc"),
                    mode,
                )
        logging.info(
            f"Scanned occurrence profiles [{mode}]: {len(mode_keys)} formations"
        )

    result = {}
    for key, entry in profiles.items():
        result[key] = {
            "name": sorted(entry["names"], key=lambda x: (x.casefold(), x))[0],
            "modes": entry["modes"],
            "max_ma": max(entry["max_values"]) if entry["max_values"] else None,
            "min_ma": min(entry["min_values"]) if entry["min_values"] else None,
            "cc": entry["cc"],
            "count": entry["count"],
        }
    return result


def index_formation_metadata(by_mode, normalizer):
    indexed = {}
    for mode, mapping in (by_mode or {}).items():
        if not isinstance(mapping, dict):
            continue
        for raw_name, record in mapping.items():
            if not isinstance(record, dict):
                continue
            name = clean_formation_name(raw_name)
            if not name:
                continue
            key = name.casefold()
            indexed.setdefault(key, {})[mode] = normalizer(record)
    return indexed


def resolve_global_pbdb(name, pbdb_by_mode, profile):
    records = list(pbdb_by_mode.values())
    valid = [
        (record[0], record[1], {code for code in record[2].split(",") if code})
        for record in records
        if record[0] is not None and record[1] is not None
    ]
    all_cc = set().union(*(record[2].split(",") for record in records)) if records else set()
    all_cc = {code for code in all_cc if code}
    if not valid:
        return None, None, ",".join(sorted(all_cc)), "pbdb_missing"

    selected = list(valid)
    decision = "pbdb_candidate"
    if len(valid) > 1 and profile.get("max_ma") is not None and profile.get("min_ma") is not None:
        occ_max = profile["max_ma"]
        occ_min = profile["min_ma"]
        occ_cc = profile.get("cc") or set()
        candidates = [
            record for record in valid
            if (not record[2] or not occ_cc or (record[2] & occ_cc))
            and record[0] >= occ_max - FORMATION_AGE_EPS
            and record[1] <= occ_min + FORMATION_AGE_EPS
        ]
        if candidates:
            min_span = min(record[0] - record[1] for record in candidates)
            narrowed = [
                record for record in candidates
                if record[0] - record[1] <= min_span + FORMATION_AGE_EPS
            ]
            if len(narrowed) < len(valid):
                selected = narrowed
                decision = "pbdb_profile_narrowed"
            else:
                selected = narrowed
                decision = "pbdb_union"
        else:
            decision = "pbdb_union"

    max_ma = max(record[0] for record in selected)
    min_ma = min(record[1] for record in selected)
    selected_cc = set().union(*(record[2] for record in selected))
    if (
        profile.get("max_ma") is not None
        and profile.get("min_ma") is not None
        and max_ma - min_ma > PBDB_FORMATION_MAX_RELIABLE_SPAN_MA
    ):
        logging.warning(
            f"{name}: [FORMATION_OCCURRENCE_FALLBACK] PBDB "
            f"{format_age_range(max_ma, min_ma)} Ma -> occurrences "
            f"{format_age_range(profile['max_ma'], profile['min_ma'])} Ma"
        )
        max_ma, min_ma = profile["max_ma"], profile["min_ma"]
        decision = "pbdb_occurrence_fallback"
    return max_ma, min_ma, ",".join(sorted(selected_cc)), decision


def choose_source_interval(name, source, entries):
    groups = {}
    for mode, record in entries:
        key = (round(record[0], 9), round(record[1], 9))
        groups.setdefault(key, []).append((mode, record))
    if len(groups) == 1:
        first_record = next(iter(groups.values()))[0][1]
        return first_record[0], first_record[1], False

    parts = ", ".join(
        f"{mode}={format_age_range(record[0], record[1])}"
        for mode, record in sorted(entries, key=lambda item: item[0])
    )
    logging.warning(
        f"[FORMATION_SOURCE_CONFLICT] {name} | source={source} | {parts}"
    )
    ordered = sorted(
        groups.items(),
        key=lambda item: (
            -len(item[1]),
            -(item[0][0] - item[0][1]),
            -item[0][0],
            item[0][1],
        ),
    )
    chosen = ordered[0][1][0][1]
    return chosen[0], chosen[1], True


def resolve_global_formations(
    occurrence_profiles,
    final_by_mode,
    pbdb_by_mode,
    existing_rows=None,
):
    profiles = occurrence_profiles or {}
    final_index = index_formation_metadata(final_by_mode, formation_record_tuple)
    pbdb_index = index_formation_metadata(pbdb_by_mode, pbdb_formation_tuple)
    existing_by_key = {}
    for raw_name, record in (existing_rows or {}).items():
        name = clean_formation_name(raw_name)
        if name:
            existing_by_key[name.casefold()] = record

    stats = {
        "shared": 0,
        "matching": 0,
        "final_conflicts": 0,
        "pbdb_conflicts": 0,
        "source_conflicts": 0,
    }
    resolved = {}
    keys = sorted(
        set(profiles) | set(final_index) | set(pbdb_index) | set(existing_by_key),
        key=lambda key: (profiles.get(key, {}).get("name", key).casefold(), key),
    )
    for key in keys:
        profile = profiles.get(key, {
            "name": key,
            "modes": set(),
            "max_ma": None,
            "min_ma": None,
            "cc": set(),
            "count": 0,
        })
        name = profile.get("name") or key
        final_records = final_index.get(key, {})
        pbdb_records = pbdb_index.get(key, {})
        shared_modes = set(profile.get("modes") or set()) | set(final_records) | set(pbdb_records)
        is_shared = len(shared_modes) > 1

        final_conflict = (
            len(final_records) > 1
            and len(set(final_records.values())) > 1
        )
        pbdb_conflict = (
            len(pbdb_records) > 1
            and len(set(pbdb_records.values())) > 1
        )
        if is_shared:
            stats["shared"] += 1
            if len(final_records) > 1:
                if final_conflict:
                    stats["final_conflicts"] += 1
                    parts = ", ".join(
                        f"{mode}={format_formation_record(record)}"
                        for mode, record in sorted(final_records.items())
                    )
                    logging.warning(f"[FORMATION_CONFLICT] {name} | {parts}")
                else:
                    stats["matching"] += 1
            if pbdb_conflict:
                stats["pbdb_conflicts"] += 1
                parts = ", ".join(
                    f"{mode}={format_pbdb_formation_record(record)}"
                    for mode, record in sorted(pbdb_records.items())
                )
                logging.warning(f"[FORMATION_PBDB_CONFLICT] {name} | {parts}")

        if not final_records and not pbdb_records:
            record = existing_by_key.get(key, (None, None, "", "pbdb"))
            decision = "existing_fallback"
        else:
            pbdb_map = dict(pbdb_records)
            for mode, record in final_records.items():
                if record[3] == "pbdb" and mode not in pbdb_map:
                    pbdb_map[mode] = (record[0], record[1], record[2])
            pbdb_metadata_present = bool(pbdb_map)
            if pbdb_map:
                p_max, p_min, p_cc, pbdb_decision = resolve_global_pbdb(
                    name, pbdb_map, profile
                )
            else:
                p_max, p_min, p_cc, pbdb_decision = None, None, "", "pbdb_missing"
            if not pbdb_metadata_present and not p_cc and final_records:
                p_cc = canonical_formation_cc(
                    ",".join(record[2] for record in final_records.values())
                )

            wiki_entries = sorted(
                (
                    (mode, record)
                    for mode, record in final_records.items()
                    if record[3] == "wiki"
                    and record[0] is not None
                    and record[1] is not None
                ),
                key=lambda item: item[0],
            )
            geo_entries = sorted(
                (
                    (mode, record)
                    for mode, record in final_records.items()
                    if record[3] == "geo"
                    and record[0] is not None
                    and record[1] is not None
                ),
                key=lambda item: item[0],
            )

            if wiki_entries:
                w_max, w_min, source_conflict = choose_source_interval(
                    name, "wiki", wiki_entries
                )
                record = (round(w_max, 9), round(w_min, 9), p_cc, "wiki")
                decision = "wiki_numeric"
                if source_conflict:
                    stats["source_conflicts"] += 1
                    decision += "_source_conflict"
            elif geo_entries:
                g_max, g_min, source_conflict = choose_source_interval(
                    name, "geo", geo_entries
                )
                if source_conflict:
                    stats["source_conflicts"] += 1
                if p_max is None or p_min is None:
                    record = (round(g_max, 9), round(g_min, 9), p_cc, "geo")
                    decision = "geo_pick"
                else:
                    p_within_g = (
                        p_max <= g_max + FORMATION_AGE_EPS
                        and p_min >= g_min - FORMATION_AGE_EPS
                    )
                    if p_within_g:
                        if (
                            abs(p_max - g_max) <= FORMATION_AGE_EPS
                            and abs(p_min - g_min) <= FORMATION_AGE_EPS
                        ):
                            record = (round(g_max, 9), round(g_min, 9), p_cc, "geo")
                            decision = "geo_confirm"
                        else:
                            record = (round(p_max, 9), round(p_min, 9), p_cc, "pbdb")
                            decision = "pbdb_contained"
                    else:
                        overlap = max(g_min, p_min) <= min(g_max, p_max) + FORMATION_AGE_EPS
                        record = (round(g_max, 9), round(g_min, 9), p_cc, "geo")
                        if overlap:
                            decision = "geo_refine"
                        else:
                            decision = "geo_conflict"
                            logging.warning(
                                f"[FORMATION_GEO_CONFLICT] {name} | "
                                f"pbdb {format_age_range(p_max, p_min)} != "
                                f"geo {format_age_range(g_max, g_min)} -> geo"
                            )
                if source_conflict:
                    decision += "_source_conflict"
            else:
                record = (p_max, p_min, p_cc, "pbdb")
                decision = pbdb_decision

        resolved[name] = {
            "max_ma": record[0],
            "min_ma": record[1],
            "cc": record[2],
            "source": record[3],
        }
        if is_shared:
            logging.info(
                f"[FORMATION_RESOLVE] {name} | {format_formation_record(record)} | {decision}"
            )

    logging.info(
        f"Formation cross-mode check: shared={stats['shared']}, "
        f"matching={stats['matching']}, conflicts={stats['final_conflicts']}, "
        f"pbdb_conflicts={stats['pbdb_conflicts']}, source_conflicts={stats['source_conflicts']}"
    )
    return resolved, stats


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


def load_existing_formation_rows(cursor):
    ensure_formations_schema(cursor)
    cursor.execute(
        f"SELECT formation, max_ma, min_ma, cc, source FROM [{internal_config.TABLE_FORMATIONS}]"
    )
    existing_rows = {}
    for formation, max_ma, min_ma, cc, source in cursor.fetchall():
        name = clean_formation_name(formation)
        if not name:
            continue
        source_value = str(source or "pbdb").strip().lower()
        if source_value not in ("wiki", "geo", "pbdb"):
            source_value = "pbdb"
        max_ma_val = to_float_or_none(max_ma)
        min_ma_val = to_float_or_none(min_ma)
        existing_rows[name] = (
            round(max_ma_val, 9) if max_ma_val is not None else None,
            round(min_ma_val, 9) if min_ma_val is not None else None,
            canonical_formation_cc(cc),
            source_value,
        )
    return existing_rows


def sync_formations_table(cursor, current_metadata, existing_rows=None):
    ensure_formations_schema(cursor)
    if existing_rows is None:
        existing_rows = load_existing_formation_rows(cursor)
    existing_lower = {name.casefold(): record for name, record in existing_rows.items()}

    metadata = {}
    for raw_name, record in (current_metadata or {}).items():
        name = clean_formation_name(raw_name)
        if name:
            metadata[name] = record
    metadata_lower = {name.casefold(): record for name, record in metadata.items()}

    occurrence_tables = load_all_occurrence_table_names(cursor)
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
        elif formation.casefold() in existing_lower:
            max_ma, min_ma, cc, source = existing_lower[formation.casefold()]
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


def refresh_occurrence_statuses(cursor, formation_ages, stage_intervals):
    mode_stats = {}
    for table_name in load_all_occurrence_table_names(cursor):
        mode = table_name[: -len("_occurrences")]
        species_table = internal_config.mode_table_names(mode)["species"]
        occurrence_columns = {
            row[1]
            for row in cursor.execute(f"PRAGMA table_info([{table_name}])").fetchall()
        }
        species_columns = {
            row[1]
            for row in cursor.execute(f"PRAGMA table_info([{species_table}])").fetchall()
        }
        required_occ = {
            "asset_id", "formation", "status", "age_max", "age_min", "cc",
        }
        required_species = {"asset_id", "age_max", "age_min", "formation", "cc"}
        if not required_occ.issubset(occurrence_columns) or not required_species.issubset(species_columns):
            logging.warning(
                f"Skipping global occurrence refresh for incomplete tables [{mode}]"
            )
            continue

        cursor.execute(
            f"SELECT rowid, asset_id, age_max, age_min FROM [{species_table}]"
        )
        species_rows = cursor.fetchall()
        species_ages = {}
        species_assets = set()
        for _, asset_id, age_max, age_min in species_rows:
            asset_key = str(asset_id or "").strip()
            species_assets.add(asset_key)
            species_ages[asset_key] = (age_max, age_min)

        cursor.execute(
            f"SELECT rowid, asset_id, formation, cc, age_max, age_min, status "
            f"FROM [{table_name}]"
        )
        occurrence_rows = cursor.fetchall()
        forms_by_asset = {asset_id: set() for asset_id in species_assets}
        cc_by_asset = {asset_id: set() for asset_id in species_assets}
        controversial = 0
        for rowid, asset_id, formation, cc, age_max, age_min, old_status in occurrence_rows:
            asset_key = str(asset_id or "").strip()
            species_age_max, species_age_min = species_ages.get(asset_key, (None, None))
            formation_val = clean_formation_name(formation)
            cc_val = clean_text(cc)
            status = classify_occurrence(
                species_age_max,
                species_age_min,
                formation_val,
                formation_ages,
                stage_intervals,
                occurrence_age_max=age_max,
                occurrence_age_min=age_min,
            )
            if status != old_status:
                cursor.execute(
                    f"UPDATE [{table_name}] SET status = ? WHERE rowid = ?",
                    (status, rowid),
                )
            if status == OCCURRENCE_STATUS_CONTROVERSIAL:
                controversial += 1
            else:
                if formation_val:
                    forms_by_asset.setdefault(asset_key, set()).add(formation_val)
                if cc_val:
                    cc_by_asset.setdefault(asset_key, set()).add(cc_val)

        for rowid, asset_id, _, _ in species_rows:
            asset_key = str(asset_id or "").strip()
            formations_val = ", ".join(
                sorted(forms_by_asset.get(asset_key, set()), key=str.casefold)
            )
            cc_val = ", ".join(sorted(cc_by_asset.get(asset_key, set())))
            cursor.execute(
                f"UPDATE [{species_table}] SET formation = ?, cc = ? WHERE rowid = ?",
                (formations_val, cc_val, rowid),
            )

        total = len(occurrence_rows)
        mode_stats[mode] = {
            "occurrences": total,
            "controversial": controversial,
        }
        logging.info(
            f"Occurrences table [{mode}]: OK (Imported {total} records; "
            f"valid: {total - controversial}, controversial: {controversial})"
        )
    logging.info("Occurrence statuses and species formation/cc refreshed against global formations")
    return mode_stats


def import_geology(cursor, data_geo):
    logging.info(f"Creating table: {internal_config.TABLE_GEOLOGY}")
    cursor.execute(f"DROP TABLE IF EXISTS [{internal_config.TABLE_GEOLOGY}]")
    cursor.execute(f"""
        CREATE TABLE [{internal_config.TABLE_GEOLOGY}] (
            eon TEXT, era TEXT, period TEXT, epoch TEXT, stage TEXT, start_ma REAL, uncertainty REAL
        )""")
    for row in data_geo:
        cursor.execute(
            f"INSERT INTO [{internal_config.TABLE_GEOLOGY}] "
            "(eon, era, period, epoch, stage, start_ma, uncertainty) VALUES (?,?,?,?,?,?,?)",
            (
                row.get('eon'),
                row.get('era'),
                row.get('period'),
                row.get('epoch'),
                row.get('stage'),
                to_float_or_none(row.get('start_ma')),
                to_float_or_none(row.get('uncertainty')),
            ),
        )
    logging.info(f"Geochronology table: OK (Imported {len(data_geo)} units)")


def import_mode_tables(cursor, mode, payload, existing_occurrences, stage_intervals):
    tables = internal_config.mode_table_names(mode)
    species_table = tables["species"]
    taxonomy_table = tables["taxonomy"]
    occurrences_table = tables["occurrences"]
    mode_tables = (species_table, taxonomy_table, occurrences_table)

    logging.info(f"Refreshing tables for mode [{mode}]...")

    # Разовая миграция со старой плоской схемы: <mode> (виды) + общая occurrences.
    cursor.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (mode,),
    )
    if cursor.fetchone():
        for legacy_table in (mode, "occurrences"):
            if legacy_table in mode_tables:
                continue
            cursor.execute(f"DROP TABLE IF EXISTS [{legacy_table}]")
            try:
                cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (legacy_table,))
            except sqlite3.OperationalError:
                pass
            logging.info(f"Dropped legacy table: {legacy_table}")

    for table_name in mode_tables:
        cursor.execute(f"DROP TABLE IF EXISTS [{table_name}]")
        try:
            cursor.execute("DELETE FROM sqlite_sequence WHERE name = ?", (table_name,))
        except sqlite3.OperationalError:
            pass
        logging.info(f"Dropped existing mode table: {table_name}")

    cursor.execute(f"""
        CREATE TABLE [{species_table}] (
            asset_id TEXT,
            genus TEXT, species TEXT, is_type BOOLEAN, is_extant BOOLEAN,
            status TEXT, pbdb_status TEXT, type_specimen TEXT,
            clade TEXT, age_max REAL, age_min REAL, stage TEXT, formation TEXT,
            cc TEXT, author TEXT, year INTEGER
        )""")

    cursor.execute(f"""
        CREATE TABLE [{occurrences_table}] (
            asset_id TEXT,
            formation TEXT, status TEXT,
            age_max REAL, age_min REAL, cc TEXT, state TEXT,
            lat REAL, lng REAL, paleolat REAL, paleolng REAL
        )""")
    cursor.execute(
        f"CREATE INDEX [idx_{occurrences_table}_asset_id] "
        f"ON [{occurrences_table}] (asset_id)"
    )

    data_taxo = payload["data_taxo"]
    if len(data_taxo) > 0:
        logging.info(f"Creating table: {taxonomy_table}")
        cursor.execute(f"CREATE TABLE [{taxonomy_table}] (clade TEXT PRIMARY KEY, path TEXT)")

    # Таксономия
    taxonomy_count = 0
    if len(data_taxo) > 1:
        for row in data_taxo[1:]:
            if not row or not row[0]:
                continue
            clade_name = row[0]
            ancestors = row[2:]
            unique_chain = []
            for node in ancestors:
                if node and node != clade_name and node not in unique_chain:
                    unique_chain.append(node)
            hierarchy_path = "|" + "|".join(unique_chain) + "|" + clade_name + "|"
            cursor.execute(
                f"INSERT OR REPLACE INTO [{taxonomy_table}] (clade, path) VALUES (?, ?)",
                (clade_name, hierarchy_path),
            )
            taxonomy_count += 1
    logging.info(f"Taxonomy table [{mode}]: OK (Imported {taxonomy_count} branches)")

    # Виды и находки PBDB
    data_species = payload["data_species"]
    data_formations = payload["data_formations"]
    pbdb_index = payload["pbdb_index"]
    formation_ages = build_formation_age_index(data_formations)

    def get_species_occurrences(row):
        if species_pbdb_key(row) in pbdb_index:
            return get_pbdb_occurrences(row, pbdb_index)
        asset_id = clean_text(row.get("asset_id")) or f"{clean_text(row.get('genus'))}_{clean_text(row.get('species'))}"
        return existing_occurrences.get(asset_id, [])

    imported_occ = 0
    imported_controversial = 0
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

        cursor.execute(
            f"""
            INSERT INTO [{species_table}]
            (asset_id, genus, species, is_type, is_extant, status, pbdb_status,
             type_specimen, clade, age_max, age_min, stage, formation, cc, author, year)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                asset_id_val, row['genus'], row['species'], is_type_val, is_extant_val,
                status_val, pbdb_status_val, type_specimen_val,
                row.get('clade'), age_max_val, age_min_val, stage_val, formations_val,
                cc_val, row.get('author'), year_val,
            ),
        )

        cursor.execute(
            f"DELETE FROM [{occurrences_table}] WHERE asset_id = ?",
            (asset_id_val,),
        )
        for occ_record in prepared_occurrences:
            cursor.execute(
                f"""
                INSERT INTO [{occurrences_table}]
                (asset_id, formation, status, age_max, age_min, cc, state,
                 lat, lng, paleolat, paleolng)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                occ_record,
            )
            imported_occ += 1
            if occ_record[2] == OCCURRENCE_STATUS_CONTROVERSIAL:
                imported_controversial += 1

    logging.info(f"Species table [{mode}]: OK (Imported {len(data_species)} records)")
    return {
        "species": len(data_species),
        "taxonomy": taxonomy_count,
        "occurrences": imported_occ,
        "controversial": imported_controversial,
    }


def build_sql_content(modes):
    if not os.path.exists(T_SQL):
        return None
    with open(T_SQL, "r", encoding="utf-8") as f:
        sql_template = f.read()

    sections = []
    for mode in modes:
        tables = internal_config.mode_table_names(mode)
        content = sql_template.format(
            table_species=tables["species"],
            table_taxonomy=tables["taxonomy"],
            table_occurrences=tables["occurrences"],
            table_formations=internal_config.TABLE_FORMATIONS,
            table_geology=internal_config.TABLE_GEOLOGY,
        )
        if len(modes) > 1:
            sections.append(
                "-- ==============================================================================\n"
                f"-- RESEARCH MODE: {mode}\n"
                "-- ==============================================================================\n"
                f"{content}"
            )
        else:
            sections.append(content)
    return "\n\n".join(sections)


def cleanup_sqlite_files(base_path, include_main=True):
    suffixes = ("-journal", "-wal", "-shm")
    paths = [base_path + suffix for suffix in suffixes]
    if include_main:
        paths.insert(0, base_path)
    for path in paths:
        if os.path.exists(path):
            try:
                os.remove(path)
            except OSError:
                pass


def copy_database(source_path, target_path):
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(target_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def push_database_to_hf(db_path=DB_FILE, repo_path=None, modes=None):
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
    modes_label = ", ".join(modes) if modes else internal_config.ACTIVE_MODE
    try:
        storage_transport._silence_hf()
        api = HfApi(token=storage_transport._hf_token())
        api.upload_file(
            path_or_fileobj=db_path,
            path_in_repo=rel_path,
            repo_id=repo_id,
            repo_type=repo_type,
            revision=revision,
            commit_message=f"Update {rel_path} [{modes_label}]",
        )
        logging.info(
            f"Database uploaded to HF: {repo_id}/{rel_path} "
            f"(revision: {revision})"
        )
        return True
    except Exception as e:
        logging.error(f"HF database upload failed: {e}")
        return False


def build_database(modes=None):
    logging.info("--- SCRIPT START: BUILD_DB ---")
    logging.info("Configuration loaded successfully")

    try:
        requested_modes = normalize_modes(
            modes if modes is not None else [internal_config.ACTIVE_MODE]
        )
    except ValueError as e:
        msg = str(e)
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    if config.BRIEF_CONSOLE:
        print("BUILD_DB...", end=" ", flush=True)
    else:
        print("Starting script: BUILD_DB")

    logging.info(f"Modes to build: {', '.join(requested_modes)}")

    # 1. ЗАГРУЗКА ВСЕХ ИСХОДНИКОВ ДО ИЗМЕНЕНИЯ БД
    try:
        data_geo = load_geo_rows()
        payloads = {}
        for mode in requested_modes:
            payload = load_mode_sources(mode)
            payloads[mode] = payload
        all_final_formations, all_pbdb_formations = load_all_formation_metadata()
    except Exception as e:
        msg = f"Failed to read source files: {e}"
        print(f"[ERROR] {msg}")
        logging.error(msg)
        logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
        return False

    total_species = sum(len(payloads[m]["data_species"]) for m in requested_modes)
    total_taxo = sum(max(0, len(payloads[m]["data_taxo"]) - 1) for m in requested_modes)
    total_items_preview = total_species + len(data_geo) + total_taxo
    if not config.BRIEF_CONSOLE:
        print(
            "Total species/geo units/taxa branches: "
            f"{total_species}/{len(data_geo)}/{total_taxo}"
        )
    logging.info(
        f"Summary total to import: {total_items_preview}+ items "
        f"(species: {total_species}, geo units: {len(data_geo)}, taxonomy: {total_taxo})"
    )

    # 2. АТОМАРНАЯ ПОДГОТОВКА ВРЕМЕННОЙ БД
    os.makedirs(DB_DIR, exist_ok=True)
    temp_db = DB_FILE + ".tmp"
    temp_sql = SQL_FILE + ".tmp"
    cleanup_sqlite_files(temp_db)
    if os.path.exists(temp_sql):
        try:
            os.remove(temp_sql)
        except OSError:
            pass

    if os.path.exists(DB_FILE):
        try:
            copy_database(DB_FILE, temp_db)
            logging.info(f"Existing database copied to temporary file: {temp_db}")
        except Exception as e:
            cleanup_sqlite_files(temp_db)
            msg = f"Failed to copy existing database: {e}"
            logging.error(msg)
            print(f"[ERROR] {msg}")
            logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
            return False
    else:
        logging.info(f"Database does not exist yet; creating: {DB_FILE}")

    conn = None
    sql_content = None
    try:
        conn = sqlite3.connect(temp_db)
        cursor = conn.cursor()
        logging.info(f"Connected to temporary SQLite: {temp_db}")

        existing_by_mode = {
            mode: load_existing_occurrences(cursor, mode)
            for mode in requested_modes
        }
        stage_intervals = build_stage_interval_index(data_geo)

        import_geology(cursor, data_geo)

        mode_stats = {}
        for mode in requested_modes:
            logging.info(f"Importing mode [{mode}]...")
            mode_stats[mode] = import_mode_tables(
                cursor,
                mode,
                payloads[mode],
                existing_by_mode[mode],
                stage_intervals,
            )

        existing_formation_rows = load_existing_formation_rows(cursor)
        occurrence_profiles = build_formation_occurrence_profiles(cursor)
        resolved_formations, formation_stats = resolve_global_formations(
            occurrence_profiles,
            all_final_formations,
            all_pbdb_formations,
            existing_formation_rows,
        )
        sync_formations_table(
            cursor,
            resolved_formations,
            existing_rows=existing_formation_rows,
        )
        formation_ages = build_formation_age_index(resolved_formations)
        refreshed_stats = refresh_occurrence_statuses(
            cursor, formation_ages, stage_intervals
        )
        for mode in requested_modes:
            st = mode_stats[mode]
            refreshed = refreshed_stats.get(mode)
            if refreshed:
                st["occurrences"] = refreshed["occurrences"]
                st["controversial"] = refreshed["controversial"]
            if not config.BRIEF_CONSOLE:
                print(
                    f"Mode [{mode}]: species {st['species']}, taxonomy {st['taxonomy']}, "
                    f"occurrences {st['occurrences']}"
                )
        if not config.BRIEF_CONSOLE:
            print(
                f"Formations cross-mode: shared {formation_stats['shared']}, "
                f"conflicts {formation_stats['final_conflicts']}, "
                f"PBDB conflicts {formation_stats['pbdb_conflicts']}"
            )
        conn.commit()

        integrity = cursor.execute("PRAGMA integrity_check").fetchone()
        if not integrity or str(integrity[0]).lower() != "ok":
            raise RuntimeError(f"SQLite integrity_check failed: {integrity}")
        conn.close()
        conn = None
        logging.info("SQLite integrity_check: OK")

        sql_content = build_sql_content(requested_modes)
        if sql_content is not None:
            os.makedirs(SQL_DIR, exist_ok=True)
            with open(temp_sql, "w", encoding="utf-8") as f:
                f.write(sql_content)
            logging.info("SQL queries prepared from template")

    except Exception as e:
        msg = f"Database build failed: {e}"
        logging.error(msg)
        if not config.BRIEF_CONSOLE:
            print(f"[ERROR] {msg}")
        else:
            print("build failed")
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
        cleanup_sqlite_files(temp_db)
        if os.path.exists(temp_sql):
            try:
                os.remove(temp_sql)
            except OSError:
                pass
        logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
        return False

    # 3. ПУБЛИКАЦИЯ АТОМАРНОГО РЕЗУЛЬТАТА
    try:
        os.replace(temp_db, DB_FILE)
        cleanup_sqlite_files(temp_db, include_main=False)
        if sql_content is not None and os.path.exists(temp_sql):
            os.replace(temp_sql, SQL_FILE)
    except Exception as e:
        cleanup_sqlite_files(temp_db)
        if os.path.exists(temp_sql):
            try:
                os.remove(temp_sql)
            except OSError:
                pass
        msg = f"Failed to replace database atomically: {e}"
        logging.error(msg)
        if not config.BRIEF_CONSOLE:
            print(f"[ERROR] {msg}")
        else:
            print("build failed")
        logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
        return False

    total_occ = sum(st["occurrences"] for st in mode_stats.values())
    total_species = sum(st["species"] for st in mode_stats.values())
    total_taxo = sum(st["taxonomy"] for st in mode_stats.values())
    total_items = total_species + len(data_geo) + total_taxo + total_occ

    logging.info(f"Database saved to {DB_FILE}")
    if sql_content is not None:
        logging.info(f"SQL queries saved to {SQL_FILE}")
    logging.info(
        f"Build summary: modes={len(requested_modes)}, species={total_species}, "
        f"taxonomy={total_taxo}, occurrences={total_occ}"
    )

    if not push_database_to_hf(modes=requested_modes):
        msg = "Database built locally, but upload to Hugging Face failed"
        logging.error(msg)
        logging.info("--- SCRIPT END: BUILD_DB (FAILED) ---")
        if config.BRIEF_CONSOLE:
            print("HF upload failed")
        else:
            print(f"[ERROR] {msg}")
        return False
    logging.info("HF database upload completed")

    if config.BRIEF_CONSOLE:
        print(f"Database saved locally ({total_items} records); HF push completed")
    else:
        print("Import completed.")
        print(
            f"Imported records: species {total_species}, geochronology {len(data_geo)}, "
            f"taxonomy {total_taxo}, occurrences {total_occ}"
        )
        print(f"Database saved to: {DB_FILE}")
        if sql_content is not None:
            print(f"SQL queries saved to: {SQL_FILE}")
        print("Database uploaded to Hugging Face.")
        print("Script ended: BUILD_DB")
    logging.info("--- SCRIPT END: BUILD_DB ---")
    return True


def parse_args():
    parser = argparse.ArgumentParser(
        description="Build the PFL SQLite database from one or more research modes."
    )
    group = parser.add_mutually_exclusive_group()
    group.add_argument(
        "--modes",
        nargs="+",
        help="Research modes to build, for example: dinosaurs pterosaurs ichthyosaurs.",
    )
    group.add_argument(
        "--all",
        action="store_true",
        help="Build all successfully completed modes (legacy fallback: modes with a catalog).",
    )
    args = parser.parse_args()

    if args.all:
        modes = discover_available_modes()
        if not modes:
            parser.error("No successfully completed modes with available research data.")
        return modes
    if args.modes:
        try:
            return normalize_modes(args.modes)
        except ValueError as e:
            parser.error(str(e))
    return [internal_config.ACTIVE_MODE]


if __name__ == "__main__":
    sys.exit(0 if build_database(parse_args()) else 1)
