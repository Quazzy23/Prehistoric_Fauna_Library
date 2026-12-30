import sys
sys.dont_write_bytecode = True

import os
import csv
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

# --- ПУТИ И НАСТРОЙКИ ---
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

INPUT_CSV = os.path.join(BASE_DIR, internal_config.WIKI_FAUNA_SYNCED_CSV)
MIGRATIONS_FILE = os.path.join(BASE_DIR, internal_config.MIGRATIONS_FILE)
OUTPUT_FILE = os.path.join(BASE_DIR, internal_config.PBDB_FAUNA_JSON)
FORMATIONS_FILE = os.path.join(BASE_DIR, internal_config.PBDB_FORMATIONS_JSON)

LOG_FILE = os.path.join(internal_config.MODE_LOGS_DIR, "parse_pbdb.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

PBDB_API_URL = internal_config.PBDB_API_URL.rstrip("/")

TIMEOUT = 30
MAX_ATTEMPTS = 5
OCCURRENCE_PAGE_LIMIT = 5000
FORMATION_BATCH_SIZE = 40
FORMATION_BATCH_LIMIT = 5000
PBDB_FORMATION_MAX_RELIABLE_SPAN_MA = 50.0
WORKERS = max(1, min(8, int(getattr(internal_config, "MAX_WORKERS", 8) or 8)))
TAXON_BATCH_SIZE = 80
OCCURRENCE_BATCH_SIZE = 80
TAXON_BATCH_LIMIT = 1000

HEADERS = {
    "User-Agent": f"PrehistoricFaunaLibraryCollector/2.0 ({internal_config.USER_AGENT_CONTACT})",
    "Accept": "application/json",
}

logger = logging.getLogger("parse_pbdb")
logger.setLevel(logging.INFO)
if logger.hasHandlers():
    logger.handlers.clear()
handler = logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8")
handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
logger.addHandler(handler)

_thread_local = threading.local()
_console_progress_width = 0


def _console_progress(message):
    global _console_progress_width
    if config.BRIEF_CONSOLE:
        return
    padded = message + " " * max(0, _console_progress_width - len(message))
    sys.stdout.write("\r" + padded)
    sys.stdout.flush()
    _console_progress_width = len(message)


def _end_console_progress():
    global _console_progress_width
    if config.BRIEF_CONSOLE or _console_progress_width == 0:
        return
    sys.stdout.write("\n")
    sys.stdout.flush()
    _console_progress_width = 0


class PbdbRequestError(RuntimeError):
    pass


def clean_text(value):
    if value is None:
        return ""
    return str(value).strip()


def normalize_formation_name(value):
    text = clean_text(value)
    while len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
        text = text[1:-1].strip()
    return " ".join(text.split())


def normalize_formation_key(name):
    return internal_config.canonical_formation_name(
        normalize_formation_name(name)
    ).casefold()


def is_valid_formation_name(value):
    key = normalize_formation_key(value)
    if not key:
        return False
    if key.strip(" .") in internal_config.PBDB_UNKNOWN_FORMATION_MARKERS:
        return False
    return any(char.isalpha() for char in key)


_unknown_formation_values = set()
_unknown_formation_lock = threading.Lock()
_alias_formation_values = set()
_alias_formation_lock = threading.Lock()


def sanitize_formation_name(value):
    raw = clean_text(value)
    if not raw:
        return ""
    name = normalize_formation_name(raw)
    if is_valid_formation_name(name):
        canonical = internal_config.canonical_formation_name(name)
        if canonical != name:
            with _alias_formation_lock:
                first_report = (name, canonical) not in _alias_formation_values
                _alias_formation_values.add((name, canonical))
            if first_report:
                logger.info(f"[FORMATION_ALIAS] {name} -> {canonical}")
        return canonical
    with _unknown_formation_lock:
        first_report = raw not in _unknown_formation_values
        _unknown_formation_values.add(raw)
    if first_report:
        logger.warning(
            f"[FORMATION_UNKNOWN] Invalid formation value cleared: "
            f"{json.dumps(raw, ensure_ascii=False)}"
        )
    return ""


def to_float(value):
    if value is None:
        return None
    text = str(value).strip()
    if not text or text == "-":
        return None
    try:
        return float(text)
    except (TypeError, ValueError):
        return None


def format_age_ma_value(value):
    number = to_float(value)
    if number is None:
        return ""
    rounded = round(number, 3)
    if float(rounded).is_integer():
        return str(int(rounded))
    return f"{rounded:.3f}".rstrip("0").rstrip(".")


def format_age_ma_range(oldest, youngest):
    oldest_text = format_age_ma_value(oldest)
    youngest_text = format_age_ma_value(youngest)
    if not oldest_text or not youngest_text:
        return ""
    if oldest_text == youngest_text:
        return oldest_text
    return f"{oldest_text}–{youngest_text}"


def extract_pbdb_age_ma(record):
    """Возвращает стратиграфический диапазон вида: первое появление (древняя
    граница firstapp_max_ma) — последнее появление (молодая граница
    lastapp_min_ma)."""
    return format_age_ma_range(
        record.get("firstapp_max_ma"),
        record.get("lastapp_min_ma"),
    )


def map_pbdb_status(difference, context=""):
    """Маппит PBDB difference в pbdb_status."""
    raw = clean_text(difference)
    low = raw.lower()
    if not low:
        return "valid"
    if low.startswith((
        "subjective synonym of",
        "objective synonym of",
        "recombined as",
        "replaced by",
    )):
        return "synonym"
    if low.startswith("nomen dubium"):
        return "dubium"
    if low.startswith("nomen nudum"):
        return "nudum"
    if low.startswith(("misspelling of", "variant of", "nomen vanum", "nomen oblitum", "invalid")):
        return "invalid"
    prefix = f"{context}: " if context else ""
    logger.warning(f"{prefix}Unrecognized PBDB difference '{raw}', defaulting to valid")
    return "valid"


def get_session():
    session = getattr(_thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update(HEADERS)
        _thread_local.session = session
    return session


def api_get(endpoint, params, context):
    session = get_session()
    url = f"{PBDB_API_URL}/{endpoint.lstrip('/')}"
    last_reason = "unknown"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = session.get(url, params=params, timeout=TIMEOUT)
            if response.status_code == 429:
                retry_after = response.headers.get("Retry-After")
                if retry_after and str(retry_after).strip().isdigit():
                    wait = max(2, min(int(retry_after), 60))
                else:
                    wait = min(60, 5 * attempt)
                last_reason = "HTTP 429 (rate limited)"
                logger.warning(f"{context}: HTTP 429 (attempt {attempt}/{MAX_ATTEMPTS}), waiting {wait}s")
                if attempt < MAX_ATTEMPTS:
                    time.sleep(wait)
                continue
            if response.status_code >= 500:
                last_reason = f"HTTP {response.status_code}"
                wait = min(30, 3 * attempt)
                logger.warning(f"{context}: HTTP {response.status_code} (attempt {attempt}/{MAX_ATTEMPTS}), waiting {wait}s")
                if attempt < MAX_ATTEMPTS:
                    time.sleep(wait)
                continue
            if response.status_code != 200:
                last_reason = f"HTTP {response.status_code}"
                raise PbdbRequestError(f"{context}: {last_reason}")
            try:
                data = response.json()
            except ValueError:
                last_reason = "invalid JSON response"
                logger.warning(f"{context}: invalid JSON response (attempt {attempt}/{MAX_ATTEMPTS})")
                if attempt < MAX_ATTEMPTS:
                    time.sleep(min(15, 2 * attempt))
                continue
            if isinstance(data, dict) and data.get("error"):
                last_reason = f"API error: {data.get('error')}"
                logger.warning(f"{context}: {last_reason}")
                if attempt < MAX_ATTEMPTS:
                    time.sleep(min(15, 2 * attempt))
                continue
            return data if isinstance(data, dict) else {}
        except PbdbRequestError:
            raise
        except Exception as e:
            last_reason = f"{type(e).__name__}: {e}"
            logger.warning(f"{context}: request error (attempt {attempt}/{MAX_ATTEMPTS}): {last_reason}")
            if attempt < MAX_ATTEMPTS:
                time.sleep(min(15, 2 * attempt))

    raise PbdbRequestError(f"{context}: {last_reason}")


def chunked(values, size):
    return [values[i:i + size] for i in range(0, len(values), size)]


def run_batch_jobs(jobs, worker, workers, on_progress=None):
    if not jobs:
        return []
    total = len(jobs)
    if on_progress:
        on_progress(0, total, None)
    if workers <= 1 or total == 1:
        results = []
        for done, job in enumerate(jobs, 1):
            results.append(worker(job))
            if on_progress:
                on_progress(done, total, job)
        return results
    results = [None] * total
    completed = 0
    with ThreadPoolExecutor(max_workers=min(workers, total)) as executor:
        future_to_index = {
            executor.submit(worker, job): idx
            for idx, job in enumerate(jobs)
        }
        for future in as_completed(future_to_index):
            idx = future_to_index[future]
            results[idx] = future.result()
            completed += 1
            if on_progress:
                on_progress(completed, total, jobs[idx])
    return results


def fetch_taxon_records_batch(names, context):
    data = api_get("taxa/list.json", {
        "name": ",".join(names),
        "rank": "species",
        "show": "attr,type,app",
        "vocab": "pbdb",
        "limit": TAXON_BATCH_LIMIT,
    }, context=context)
    return data.get("records") or []


def fetch_all_taxa(names, workers, progress_label="Parsing PBDB", progress_state=None):
    unique_names = list(dict.fromkeys(names))
    batches = chunked(unique_names, TAXON_BATCH_SIZE)
    if not batches:
        return {}

    own_progress = progress_state is None
    state = progress_state if progress_state is not None else {"completed": 0, "total": 0}
    state["total"] += len(unique_names)
    jobs = list(enumerate(batches, 1))

    def worker(job):
        idx, batch = job
        return fetch_taxon_records_batch(batch, f"taxa batch [{idx}/{len(batches)}]")

    def progress(done, total_jobs, job):
        if job is not None:
            state["completed"] = min(state["total"], state["completed"] + len(job[1]))
        _console_progress(f"{progress_label}... [{state['completed']}/{state['total']}]")

    lookup = {}
    for records in run_batch_jobs(jobs, worker, workers, progress):
        for record in records:
            key = clean_text(record.get("taxon_name")).lower()
            if key and key not in lookup:
                lookup[key] = record
    if own_progress:
        _end_console_progress()
    return lookup


def extract_occurrence(record):
    result = {}
    for field in internal_config.PBDB_OCCURRENCE_FIELDS:
        source_field = internal_config.PBDB_OCCURRENCE_SOURCE_FIELDS.get(field, field)
        value = record.get(source_field)
        if field in ("lat", "lng", "paleolat", "paleolng", "age_max", "age_min"):
            result[field] = to_float(value)
        elif field == "formation":
            result[field] = sanitize_formation_name(value)
        else:
            result[field] = clean_text(value)
    return result


def get_occurrences(taxon_no):
    records = []
    seen_ids = set()
    offset = 0
    total = None

    while True:
        data = api_get("occs/list.json", {
            "taxon_id": taxon_no,
            "show": "loc,coords,paleoloc,strat",
            "vocab": "pbdb",
            "limit": OCCURRENCE_PAGE_LIMIT,
            "offset": offset,
            "rowcount": 1,
        }, context=f"occurrences taxon {taxon_no}")

        batch = data.get("records") or []
        if total is None:
            try:
                total = int(data.get("records_found"))
            except (TypeError, ValueError):
                total = None

        if not batch:
            break

        for record in batch:
            oid = clean_text(record.get("occurrence_no"))
            key = oid or f"{offset}:{len(records)}"
            if key in seen_ids:
                continue
            seen_ids.add(key)
            records.append(extract_occurrence(record))

        offset += len(batch)
        if total is not None and offset >= total:
            break
        if total is None and len(batch) < OCCURRENCE_PAGE_LIMIT:
            break

    return records


def get_occurrences_batch(taxon_ids, context):
    records = []
    offset = 0
    total = None

    while True:
        data = api_get("occs/list.json", {
            "taxon_id": ",".join(taxon_ids),
            "show": "loc,coords,paleoloc,strat",
            "vocab": "pbdb",
            "limit": OCCURRENCE_PAGE_LIMIT,
            "offset": offset,
            "rowcount": 1,
        }, context=context)

        batch = data.get("records") or []
        if total is None:
            try:
                total = int(data.get("records_found"))
            except (TypeError, ValueError):
                total = None

        if not batch:
            break

        records.extend(batch)
        offset += len(batch)
        if total is not None and offset >= total:
            break
        if total is None and len(batch) < OCCURRENCE_PAGE_LIMIT:
            break

    return records


def occurrence_order_key(record):
    oid = clean_text(record.get("occurrence_no"))
    try:
        return (0, int(oid), oid)
    except (TypeError, ValueError):
        return (1, 0, oid)


def build_occurrences_from_batch(records):
    unique = {}
    for record in sorted(records, key=occurrence_order_key):
        oid = clean_text(record.get("occurrence_no"))
        occurrence = extract_occurrence(record)
        if not oid:
            unique[f"__no_id_{len(unique)}"] = occurrence
            continue
        existing = unique.get(oid)
        if existing is not None:
            if existing != occurrence:
                return None
            continue
        unique[oid] = occurrence
    return list(unique.values())


def build_formation_occurrence_profiles(results):
    raw = {}
    for record in (results or {}).values():
        if not isinstance(record, dict):
            continue
        for occurrence in record.get("occurrences") or []:
            if not isinstance(occurrence, dict):
                continue
            name = normalize_formation_name(occurrence.get("formation"))
            if not name:
                continue
            key = normalize_formation_key(name)
            entry = raw.setdefault(key, {"max_values": [], "min_values": [], "cc": set()})
            age_max = to_float(occurrence.get("age_max"))
            age_min = to_float(occurrence.get("age_min"))
            if age_max is not None and age_min is not None:
                entry["max_values"].append(max(age_max, age_min))
                entry["min_values"].append(min(age_max, age_min))
            for code in clean_text(occurrence.get("cc")).split(","):
                code = code.strip().upper()
                if code:
                    entry["cc"].add(code)
    profiles = {}
    for key, entry in raw.items():
        profiles[key] = {
            "max_ma": max(entry["max_values"]) if entry["max_values"] else None,
            "min_ma": min(entry["min_values"]) if entry["min_values"] else None,
            "cc": entry["cc"],
        }
    return profiles


def collect_formation_names(results):
    names = {}
    for record in results.values():
        for occurrence in record.get("occurrences") or []:
            name = sanitize_formation_name(occurrence.get("formation"))
            if name:
                names[name] = name
    return sorted(names.values(), key=lambda x: x.casefold())


def chunk_formation_names(names):
    batches = []
    current = []
    for name in names:
        if "," in name:
            if current:
                batches.append(current)
                current = []
            batches.append([name])
            continue
        current.append(name)
        if len(current) >= FORMATION_BATCH_SIZE:
            batches.append(current)
            current = []
    if current:
        batches.append(current)
    return batches


def get_formation_records_batch(names, context):
    records = []
    offset = 0
    total = None

    while True:
        data = api_get("strata/list.json", {
            "name": ",".join(names),
            "rank": "formation",
            "vocab": "pbdb",
            "limit": FORMATION_BATCH_LIMIT,
            "offset": offset,
            "rowcount": 1,
        }, context=context)

        batch = data.get("records") or []
        if total is None:
            try:
                total = int(data.get("records_found"))
            except (TypeError, ValueError):
                total = None

        if not batch:
            break

        records.extend(batch)
        offset += len(batch)
        if total is not None and offset >= total:
            break
        if total is None and len(batch) < FORMATION_BATCH_LIMIT:
            break

    return records


def parse_formation_records(records):
    parsed = []
    seen = set()
    for record in records or []:
        if not isinstance(record, dict):
            continue
        codes = set()
        for code in clean_text(record.get("cc_list")).split(","):
            code = code.strip().upper()
            if code:
                codes.add(code)
        max_ma = to_float(record.get("max_ma"))
        min_ma = to_float(record.get("min_ma"))
        if max_ma is None or min_ma is None:
            continue
        max_ma, min_ma = max(max_ma, min_ma), min(max_ma, min_ma)
        key = (max_ma, min_ma, tuple(sorted(codes)))
        if key in seen:
            continue
        seen.add(key)
        parsed.append({"max_ma": max_ma, "min_ma": min_ma, "cc": codes})
    return parsed


def select_formation_records(name, parsed, profile):
    if not parsed:
        return None, None, set()
    selected = parsed
    if len(parsed) > 1 and profile and profile.get("max_ma") is not None and profile.get("min_ma") is not None:
        occ_max = profile["max_ma"]
        occ_min = profile["min_ma"]
        occ_cc = profile.get("cc") or set()
        candidates = [
            record for record in parsed
            if (not record["cc"] or not occ_cc or record["cc"] & occ_cc)
            and record["max_ma"] >= occ_max - 1e-9
            and record["min_ma"] <= occ_min + 1e-9
        ]
        if candidates:
            min_span = min(record["max_ma"] - record["min_ma"] for record in candidates)
            narrowed = [
                record for record in candidates
                if record["max_ma"] - record["min_ma"] <= min_span + 1e-9
            ]
            if len(narrowed) < len(parsed):
                selected = narrowed
                logger.info(
                    f"{name}: [FORMATION_RECORD_PICK] {len(parsed)} records -> "
                    f"{format_age_ma_range(max(r['max_ma'] for r in selected), min(r['min_ma'] for r in selected))} Ma"
                )
    selected_cc = set().union(*(record["cc"] for record in selected))
    return (
        max(record["max_ma"] for record in selected),
        min(record["min_ma"] for record in selected),
        selected_cc,
    )


def fetch_formations_metadata(formation_names, workers, occurrence_profiles=None):
    if not formation_names:
        return {}, []

    batches = chunk_formation_names(formation_names)
    jobs = list(enumerate(batches, 1))
    logger.info(
        f"PBDB formation batches: {len(batches)} for {len(formation_names)} formations"
    )

    def formation_worker(job):
        idx, batch = job
        return get_formation_records_batch(batch, f"formations batch [{idx}/{len(batches)}]")

    batch_results = run_batch_jobs(jobs, formation_worker, workers)

    records_by_key = {}
    for records in batch_results:
        for record in records:
            key = normalize_formation_key(record.get("formation"))
            if key:
                records_by_key.setdefault(key, []).append(record)

    profiles = occurrence_profiles or {}
    metadata = {}
    missing_formations = []
    for name in sorted(formation_names, key=lambda x: x.casefold()):
        key = normalize_formation_key(name)
        records = records_by_key.get(key, [])
        parsed = parse_formation_records(records)
        profile = profiles.get(key)
        max_ma, min_ma, cc_codes = select_formation_records(name, parsed, profile)
        if (
            max_ma is not None
            and min_ma is not None
            and profile
            and profile.get("max_ma") is not None
            and profile.get("min_ma") is not None
            and max_ma - min_ma > PBDB_FORMATION_MAX_RELIABLE_SPAN_MA
        ):
            logger.warning(
                f"{name}: [FORMATION_OCCURRENCE_FALLBACK] PBDB "
                f"{format_age_ma_range(max_ma, min_ma)} Ma -> occurrences "
                f"{format_age_ma_range(profile['max_ma'], profile['min_ma'])} Ma"
            )
            max_ma, min_ma = profile["max_ma"], profile["min_ma"]

        metadata[name] = {
            "max_ma": max_ma,
            "min_ma": min_ma,
            "cc": ",".join(sorted(cc_codes)),
        }
        if not records:
            missing_formations.append(name)
            logger.error(f"[FORMATION_NOT_FOUND] {name}")

    return metadata, sorted(missing_formations, key=lambda x: x.casefold())


def build_alias_index(migrations):
    """Строит обратный индекс: актуальный биномен -> список старых названий."""
    reverse = {}
    if not isinstance(migrations, dict):
        return reverse
    for old_name, target in migrations.items():
        old_parts = clean_text(old_name).split()
        target_parts = clean_text(target).split()
        if len(old_parts) < 2 or not target_parts:
            continue
        if len(target_parts) == 1:
            target_full = f"{target_parts[0]} {old_parts[-1]}"
        else:
            target_full = f"{target_parts[0]} {target_parts[1]}"
        old_full = f"{old_parts[0]} {old_parts[1]}"
        reverse.setdefault(target_full.lower(), []).append(old_full)
    for values in reverse.values():
        values.sort(key=lambda x: x.lower())
    return reverse


def collect_aliases(full_name, reverse):
    aliases = []
    seen = {full_name.lower()}
    queue = list(reverse.get(full_name.lower(), []))
    while queue:
        alias = queue.pop(0)
        key = alias.lower()
        if key in seen:
            continue
        seen.add(key)
        aliases.append(alias)
        queue.extend(reverse.get(key, []))
    return aliases


def resolve_species_records(species_list, reverse, workers):
    full_names = [f"{genus} {species}" for genus, species in species_list]
    progress_state = {"completed": 0, "total": 0}
    direct_lookup = fetch_all_taxa(
        full_names, workers, "Parsing PBDB", progress_state=progress_state
    )

    resolved = {}
    aliases_by_name = {}
    unresolved = []

    for full_name in full_names:
        record = direct_lookup.get(full_name.lower())
        if record is not None:
            resolved[full_name] = record
            continue
        aliases = collect_aliases(full_name, reverse)
        if aliases:
            aliases_by_name[full_name] = aliases
            unresolved.append(full_name)
        else:
            resolved[full_name] = None

    alias_names = []
    seen_aliases = set()
    for full_name in unresolved:
        for alias in aliases_by_name[full_name]:
            key = alias.lower()
            if key not in seen_aliases:
                seen_aliases.add(key)
                alias_names.append(alias)

    alias_lookup = (
        fetch_all_taxa(
            alias_names, workers, "Parsing PBDB", progress_state=progress_state
        )
        if alias_names
        else {}
    )
    _end_console_progress()
    fallback_names = {}

    for full_name in unresolved:
        record = None
        matched_name = None
        for alias in aliases_by_name[full_name]:
            candidate = alias_lookup.get(alias.lower())
            if candidate is not None:
                record = candidate
                matched_name = alias
                break
        resolved[full_name] = record
        if matched_name is not None:
            fallback_names[full_name] = matched_name

    return resolved, fallback_names


def load_migrations():
    if not os.path.exists(MIGRATIONS_FILE):
        return {}
    try:
        with open(MIGRATIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except Exception as e:
        logger.warning(f"Failed to read migrations file: {e}")
        return {}


def read_species():
    with open(INPUT_CSV, "r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f, delimiter=";"))

    result = []
    seen = set()
    for row in rows:
        g = clean_text(row.get("genus")).capitalize()
        s = clean_text(row.get("species")).lower()
        if not g or not s or s == "-":
            continue
        key = f"{g} {s}".lower()
        if key in seen:
            continue
        seen.add(key)
        result.append((g, s))
    return result


def format_pbdb_data(data):
    lines = ["{"]
    keys = sorted(data.keys(), key=lambda x: x.lower())
    for idx, key in enumerate(keys):
        record = data[key]
        lines.append(f"    {json.dumps(key, ensure_ascii=False)}: {{")
        lines.append(f"        \"pbdb_status\": {json.dumps(record.get('pbdb_status', ''), ensure_ascii=False)},")
        lines.append(f"        \"type_specimen\": {json.dumps(record.get('type_specimen', ''), ensure_ascii=False)},")
        lines.append(f"        \"pbdb_age_ma\": {json.dumps(record.get('pbdb_age_ma', ''), ensure_ascii=False)},")
        occurrences = record.get("occurrences") or []
        if occurrences:
            lines.append("        \"occurrences\": [")
            for occ_idx, occ in enumerate(occurrences):
                comma = "," if occ_idx < len(occurrences) - 1 else ""
                occ_line = json.dumps(occ, ensure_ascii=False)
                lines.append(f"            {occ_line}{comma}")
            lines.append("        ]")
        else:
            lines.append("        \"occurrences\": []")
        lines.append("    }" + ("," if idx < len(keys) - 1 else ""))
    lines.append("}")
    return "\n".join(lines) + "\n"


def write_output(data):
    dirname = os.path.dirname(OUTPUT_FILE)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    tmp_path = f"{OUTPUT_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(format_pbdb_data(data))
    os.replace(tmp_path, OUTPUT_FILE)


def format_formations_data(data):
    lines = ["{"]
    keys = sorted(data.keys(), key=lambda x: x.casefold())
    for idx, key in enumerate(keys):
        record = data[key]
        lines.append(f"    {json.dumps(key, ensure_ascii=False)}: {{")
        lines.append(f"        \"max_ma\": {json.dumps(record.get('max_ma'))},")
        lines.append(f"        \"min_ma\": {json.dumps(record.get('min_ma'))},")
        lines.append(f"        \"cc\": {json.dumps(record.get('cc', ''), ensure_ascii=False)}")
        lines.append("    }" + ("," if idx < len(keys) - 1 else ""))
    lines.append("}")
    return "\n".join(lines) + "\n"


def write_formations_output(data):
    dirname = os.path.dirname(FORMATIONS_FILE)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    tmp_path = f"{FORMATIONS_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(format_formations_data(data))
    os.replace(tmp_path, FORMATIONS_FILE)


def log_json(value):
    return json.dumps(value, ensure_ascii=False)


def log_occurrence_values(occurrence):
    fields = internal_config.PBDB_OCCURRENCE_FIELDS
    coordinate_pairs = {
        "lat": "lng",
        "paleolat": "paleolng",
    }
    consumed = set()
    parts = []
    for field in fields:
        if field in consumed:
            continue
        pair_field = coordinate_pairs.get(field)
        if pair_field and pair_field in fields:
            parts.append(
                f"{log_json(occurrence.get(field))}, "
                f"{log_json(occurrence.get(pair_field))}"
            )
            consumed.add(pair_field)
        else:
            parts.append(log_json(occurrence.get(field)))
    return " | ".join(parts)


def log_species_details(key, record, info=None):
    occurrences = record.get("occurrences") or []
    status = record.get("pbdb_status", "")
    if isinstance(info, dict) and info.get("not_found"):
        level = logging.ERROR
    elif isinstance(info, dict) and info.get("used_fallback"):
        level = logging.WARNING
    else:
        level = logging.INFO
    logger.log(
        level,
        f"{key}: [SPECIES] {log_json(status)} | "
        f"{log_json(record.get('type_specimen', ''))} | "
        f"{log_json(record.get('pbdb_age_ma', ''))} | {len(occurrences)}"
    )
    for occurrence in occurrences:
        logger.info(f"{key}: [OCCURRENCE] {log_occurrence_values(occurrence)}")


def parse_pbdb():
    logger.info("--- SCRIPT START: PARSE_PBDB ---")
    logger.info("Configuration loaded successfully")

    if config.BRIEF_CONSOLE:
        print("PARSE_PBDB...", end=" ", flush=True)
    else:
        print("Starting script: PARSE_PBDB")

    if not os.path.exists(INPUT_CSV):
        msg = f"Synced Wikipedia fauna CSV not found: {INPUT_CSV}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    try:
        species_list = read_species()
    except Exception as e:
        msg = f"Failed to read synced Wikipedia fauna CSV: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    migrations = load_migrations()
    reverse = build_alias_index(migrations)
    total = len(species_list)
    logger.info(f"Detected {total} species records")
    logger.info(f"Loaded {len(migrations)} known migrations")

    if total == 0:
        msg = "No species records found for PBDB enrichment"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    results = {}
    meta = {}
    workers = WORKERS if (getattr(internal_config, "USE_PARALLEL", True) and total > 1) else 1
    logger.info(f"PBDB request workers: {workers}")

    try:
        resolved, fallback_names = resolve_species_records(species_list, reverse, workers)
    except Exception as e:
        msg = f"PBDB taxonomy batch lookup failed: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    batch_species = {}
    fallback_jobs = []
    occurrence_completed = 0
    occurrence_total = 0

    for genus, species in species_list:
        key = f"{genus} {species}"
        record = resolved.get(key)
        if record is None:
            results[key] = {
                "pbdb_status": "",
                "type_specimen": "",
                "pbdb_age_ma": "",
                "occurrences": [],
            }
            meta[key] = {
                "matched_name": "",
                "used_fallback": False,
                "not_found": True,
            }
            continue

        matched_name = fallback_names.get(key, key)
        meta[key] = {
            "matched_name": matched_name,
            "used_fallback": key in fallback_names,
            "not_found": False,
        }
        status = map_pbdb_status(record.get("difference"), context=key)
        type_specimen = clean_text(record.get("type_specimen"))
        # orig_no — идентификатор именно этого названия/варианта. accepted_no
        # у nomen dubium может вести на надвидовой таксон (род/кладу), и тогда
        # запрос находок по нему подтянул бы чужие находки целой клады.
        taxon_no = (
            clean_text(record.get("orig_no"))
            or clean_text(record.get("taxon_no"))
            or clean_text(record.get("accepted_no"))
        )
        results[key] = {
            "pbdb_status": status,
            "type_specimen": type_specimen,
            "pbdb_age_ma": extract_pbdb_age_ma(record),
            "occurrences": [],
        }
        if not taxon_no:
            logger.warning(f"{key}: PBDB record has no taxon identifier; occurrences skipped")
            continue

        if clean_text(record.get("difference")):
            fallback_jobs.append((key, taxon_no))
        else:
            batch_species[key] = taxon_no

    if batch_species:
        unique_ids = []
        seen_ids = set()
        for taxon_no in batch_species.values():
            if taxon_no not in seen_ids:
                seen_ids.add(taxon_no)
                unique_ids.append(taxon_no)

        batches = chunked(unique_ids, OCCURRENCE_BATCH_SIZE)
        jobs = list(enumerate(batches, 1))

        def occurrence_worker(job):
            idx, batch = job
            return get_occurrences_batch(batch, f"occurrence batch [{idx}/{len(batches)}]")

        occurrence_total = len(unique_ids)

        def occurrence_progress(done, total_jobs, job):
            nonlocal occurrence_completed
            if job is not None:
                occurrence_completed = min(occurrence_total, occurrence_completed + len(job[1]))
            _console_progress(
                f"Fetching occurrences... [{occurrence_completed}/{occurrence_total}]"
            )

        logger.info(
            f"PBDB occurrence batches: {len(batches)} for {len(unique_ids)} taxon ids"
        )
        try:
            batch_results = run_batch_jobs(
                jobs, occurrence_worker, workers, occurrence_progress
            )
        except Exception as e:
            _end_console_progress()
            msg = f"PBDB occurrence batch lookup failed: {e}"
            logger.error(msg)
            print(f"[ERROR] {msg}")
            return False

        records_by_accepted = {}
        for records in batch_results:
            for record in records:
                accepted_no = clean_text(record.get("accepted_no"))
                if accepted_no:
                    records_by_accepted.setdefault(accepted_no, []).append(record)

        unresolved_batch = []
        for key, taxon_no in batch_species.items():
            accepted_no = clean_text(resolved[key].get("accepted_no"))
            group = records_by_accepted.get(accepted_no, []) if accepted_no else None
            occurrences = build_occurrences_from_batch(group) if group is not None else None
            if occurrences is None:
                unresolved_batch.append((key, taxon_no))
            else:
                results[key]["occurrences"] = occurrences
        fallback_jobs.extend(unresolved_batch)

    if fallback_jobs:
        logger.info(f"PBDB per-species occurrence requests: {len(fallback_jobs)}")
        occurrence_total = occurrence_completed + len(fallback_jobs)

        def fallback_worker(job):
            key, taxon_no = job
            return key, get_occurrences(taxon_no)

        def fallback_progress(done, total_jobs, job):
            nonlocal occurrence_completed
            if job is not None:
                occurrence_completed += 1
            _console_progress(
                f"Fetching occurrences... [{occurrence_completed}/{occurrence_total}]"
            )

        try:
            fallback_results = run_batch_jobs(
                fallback_jobs, fallback_worker, workers, fallback_progress
            )
        except Exception as e:
            _end_console_progress()
            msg = f"PBDB per-species occurrence lookup failed: {e}"
            logger.error(msg)
            print(f"[ERROR] {msg}")
            return False

        for key, occurrences in fallback_results:
            results[key]["occurrences"] = occurrences
    _end_console_progress()

    formation_names = collect_formation_names(results)
    formation_occurrence_profiles = build_formation_occurrence_profiles(results)
    missing_formations = []
    try:
        formations, missing_formations = fetch_formations_metadata(
            formation_names, workers, formation_occurrence_profiles
        )
    except Exception as e:
        msg = f"PBDB formation metadata lookup failed: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    for name in sorted(formations.keys(), key=lambda x: x.casefold()):
        record = formations[name]
        logger.info(
            f"{name}: [FORMATION] "
            f"{log_json(format_age_ma_range(record.get('max_ma'), record.get('min_ma')))} | "
            f"{log_json(record.get('cc', ''))}"
        )

    for key in sorted(meta.keys(), key=lambda x: x.lower()):
        log_species_details(key, results[key], meta.get(key))

    fallback_count = 0
    not_found_count = 0
    occurrence_count = 0
    status_counts = {}
    not_found_items = []
    fallback_items = []

    for key in sorted(results.keys(), key=lambda x: x.lower()):
        record = results[key]
        info = meta[key]
        status = record.get("pbdb_status", "") or "empty"
        status_counts[status] = status_counts.get(status, 0) + 1
        occurrence_count += len(record.get("occurrences") or [])

        if info.get("not_found"):
            not_found_count += 1
            not_found_items.append(key)
        elif info.get("used_fallback"):
            fallback_count += 1
            fallback_items.append(f"{key} -> {info.get('matched_name')}")

    try:
        write_output(results)
        write_formations_output(formations)
    except Exception as e:
        msg = f"Failed to save PBDB data: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    status_summary = ", ".join(
        f"{status}={count}" for status, count in sorted(status_counts.items())
    )
    formations_with_age = sum(
        1 for record in formations.values()
        if record.get("max_ma") is not None and record.get("min_ma") is not None
    )
    missing_formation_set = set(missing_formations)
    formations_without_age = sorted(
        (
            name for name, record in formations.items()
            if name not in missing_formation_set
            and (record.get("max_ma") is None or record.get("min_ma") is None)
        ),
        key=lambda x: x.casefold(),
    )
    with _unknown_formation_lock:
        invalid_formation_values = [
            log_json(value) for value in sorted(_unknown_formation_values)
        ]
    with _alias_formation_lock:
        alias_formation_values = [
            f"{alias} -> {canonical}"
            for alias, canonical in sorted(_alias_formation_values)
        ]
    summary = (
        f"Species: {total}, found: {total - not_found_count}, fallback: {fallback_count}, "
        f"not found: {not_found_count}, occurrences: {occurrence_count}, "
        f"formations: {len(formations)} (with age: {formations_with_age})"
    )

    logger.info("=== PBDB PARSING SUMMARY ===")
    summary_sections = [
        ("NOT FOUND IN PBDB", not_found_items, logging.ERROR),
        ("MIGRATION FALLBACKS USED", fallback_items, logging.WARNING),
        ("FORMATIONS NOT FOUND IN PBDB", missing_formations, logging.ERROR),
        ("FORMATIONS WITHOUT AGE", formations_without_age, logging.WARNING),
        ("INVALID FORMATION VALUES CLEARED", invalid_formation_values, logging.WARNING),
        ("FORMATION ALIASES APPLIED", alias_formation_values, logging.INFO),
        (
            "STATUS COUNTS",
            [f"{status}: {count}" for status, count in sorted(status_counts.items())],
            logging.INFO,
        ),
    ]
    for idx, (title, items, level) in enumerate(summary_sections, 1):
        use_level = level if items else logging.INFO
        logger.log(use_level, f"[{idx}] {title} ({len(items)})")
        for item in items:
            logger.log(use_level, item)

    logger.info(f"PBDB summary: {summary}")
    logger.info(f"PBDB data saved to: {os.path.abspath(OUTPUT_FILE)}")
    logger.info(f"PBDB formations saved to: {os.path.abspath(FORMATIONS_FILE)}")
    logger.info("--- SCRIPT END: PARSE_PBDB ---")

    if config.BRIEF_CONSOLE:
        print(
            f"PBDB saved ({total - not_found_count}/{total}, occ {occurrence_count}, "
            f"formations {len(formations)})"
        )
    else:
        print("PBDB parsing completed.")
        print(status_summary)
        print(summary)
        print(f"PBDB data saved to: {os.path.abspath(OUTPUT_FILE)}")
        print(f"PBDB formations saved to: {os.path.abspath(FORMATIONS_FILE)}")
        print("Script ended: PARSE_PBDB")

    return True


if __name__ == "__main__":
    ok = parse_pbdb()
    if not ok:
        sys.exit(1)
