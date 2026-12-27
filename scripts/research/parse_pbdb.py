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

LOG_FILE = os.path.join(internal_config.LOGS_DIR, "parse_pbdb.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

PBDB_API_URL = internal_config.PBDB_API_URL.rstrip("/")

TIMEOUT = 30
MAX_ATTEMPTS = 5
OCCURRENCE_PAGE_LIMIT = 5000
WORKERS = max(1, min(8, int(getattr(internal_config, "MAX_WORKERS", 8) or 8)))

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


class PbdbRequestError(RuntimeError):
    pass


def clean_text(value):
    if value is None:
        return ""
    return str(value).strip()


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


def map_pbdb_status(difference, context=""):
    """Маппит PBDB difference в pbdb_taxon_status."""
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


def find_taxon_record(name):
    data = api_get("taxa/list.json", {
        "name": name,
        "rank": "species",
        "show": "attr,type",
        "vocab": "pbdb",
        "limit": 10,
    }, context=f"taxon '{name}'")
    target = clean_text(name).lower()
    for record in data.get("records") or []:
        if clean_text(record.get("taxon_name")).lower() == target:
            return record
    return None


def extract_occurrence(record):
    result = {}
    for field in internal_config.PBDB_OCCURRENCE_FIELDS:
        value = record.get(field)
        if field in ("lat", "lng", "paleolat", "paleolng"):
            result[field] = to_float(value)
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


def resolve_species(genus, species, aliases):
    full_name = f"{genus} {species}"
    record = find_taxon_record(full_name)
    matched_name = full_name
    used_fallback = False

    if record is None:
        for alias in aliases:
            record = find_taxon_record(alias)
            if record is not None:
                matched_name = alias
                used_fallback = True
                break

    if record is None:
        return {
            "pbdb_taxon_status": "not_found",
            "type_specimen": "",
            "occurrences": [],
        }, {
            "matched_name": "",
            "used_fallback": False,
            "not_found": True,
        }

    status = map_pbdb_status(record.get("difference"), context=full_name)
    type_specimen = clean_text(record.get("type_specimen"))
    # orig_no — идентификатор именно этого названия/варианта. accepted_no
    # у nomen dubium может вести на надвидовой таксон (род/кладу), и тогда
    # запрос находок по нему подтянул бы чужие находки целой клады.
    taxon_no = (
        clean_text(record.get("orig_no"))
        or clean_text(record.get("taxon_no"))
        or clean_text(record.get("accepted_no"))
    )
    if taxon_no:
        occurrences = get_occurrences(taxon_no)
    else:
        occurrences = []
        logger.warning(f"{full_name}: PBDB record has no taxon identifier; occurrences skipped")

    return {
        "pbdb_taxon_status": status,
        "type_specimen": type_specimen,
        "occurrences": occurrences,
    }, {
        "matched_name": matched_name,
        "used_fallback": used_fallback,
        "not_found": False,
    }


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
        lines.append(f"        \"pbdb_taxon_status\": {json.dumps(record.get('pbdb_taxon_status', ''), ensure_ascii=False)},")
        lines.append(f"        \"type_specimen\": {json.dumps(record.get('type_specimen', ''), ensure_ascii=False)},")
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


def log_json(value):
    return json.dumps(value, ensure_ascii=False)


def log_species_details(key, record):
    occurrences = record.get("occurrences") or []
    logger.info(
        f"{key}: [SPECIES] {log_json(record.get('pbdb_taxon_status', ''))} | "
        f"{log_json(record.get('type_specimen', ''))} | {len(occurrences)}"
    )
    for occurrence in occurrences:
        values = " | ".join(
            log_json(occurrence.get(field))
            for field in internal_config.PBDB_OCCURRENCE_FIELDS
        )
        logger.info(f"{key}: [OCCURRENCE] {values}")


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
    errors = []
    workers = WORKERS if (getattr(internal_config, "USE_PARALLEL", True) and total > 1) else 1
    logger.info(f"PBDB request workers: {workers}")

    def task(genus, species):
        aliases = collect_aliases(f"{genus} {species}", reverse)
        record, info = resolve_species(genus, species, aliases)
        return f"{genus} {species}", record, info

    if workers == 1:
        for i, (genus, species) in enumerate(species_list, 1):
            if not config.BRIEF_CONSOLE:
                sys.stdout.write(f"\rParsing PBDB... [{i}/{total}]")
                sys.stdout.flush()
            try:
                key, record, info = task(genus, species)
                results[key] = record
                meta[key] = info
            except Exception as e:
                errors.append(f"{genus} {species}: {e}")
                logger.error(f"{genus} {species}: {e}")
    else:
        with ThreadPoolExecutor(max_workers=workers) as executor:
            futures = {
                executor.submit(task, g, s): f"{g} {s}"
                for g, s in species_list
            }
            for i, future in enumerate(as_completed(futures), 1):
                if not config.BRIEF_CONSOLE:
                    sys.stdout.write(f"\rParsing PBDB... [{i}/{total}]")
                    sys.stdout.flush()
                try:
                    key, record, info = future.result()
                    results[key] = record
                    meta[key] = info
                except Exception as e:
                    name = futures.get(future, "unknown")
                    errors.append(f"{name}: {e}")
                    logger.error(f"{name}: {e}")

    if not config.BRIEF_CONSOLE and total:
        print()

    for key in sorted(meta.keys(), key=lambda x: x.lower()):
        log_species_details(key, results[key])

    if errors:
        msg = f"PBDB parsing failed for {len(errors)} species; output not saved"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        for err in errors[:10]:
            print(f"[ERROR] {err}")
        return False

    fallback_count = 0
    not_found_count = 0
    occurrence_count = 0
    status_counts = {}

    for key in sorted(results.keys(), key=lambda x: x.lower()):
        record = results[key]
        info = meta[key]
        status = record.get("pbdb_taxon_status", "")
        status_counts[status] = status_counts.get(status, 0) + 1
        occurrence_count += len(record.get("occurrences") or [])

        if info.get("not_found"):
            not_found_count += 1
            logger.warning(f"[NOT_FOUND] {key}")
        elif info.get("used_fallback"):
            fallback_count += 1
            logger.warning(f"[FALLBACK] {key} -> {info.get('matched_name')}")

    try:
        write_output(results)
    except Exception as e:
        msg = f"Failed to save PBDB data: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    status_summary = ", ".join(
        f"{status}={count}" for status, count in sorted(status_counts.items())
    )
    summary = (
        f"Species: {total}, found: {total - not_found_count}, fallback: {fallback_count}, "
        f"not found: {not_found_count}, occurrences: {occurrence_count}"
    )
    logger.info(f"Statuses: {status_summary}")
    logger.info(f"PBDB summary: {summary}")
    logger.info(f"PBDB data saved to: {os.path.abspath(OUTPUT_FILE)}")
    logger.info("--- SCRIPT END: PARSE_PBDB ---")

    if config.BRIEF_CONSOLE:
        print(f"PBDB saved ({total - not_found_count}/{total}, occ {occurrence_count})")
    else:
        print("PBDB parsing completed.")
        print(status_summary)
        print(summary)
        print(f"PBDB data saved to: {os.path.abspath(OUTPUT_FILE)}")
        print("Script ended: PARSE_PBDB")

    return True


if __name__ == "__main__":
    ok = parse_pbdb()
    if not ok:
        sys.exit(1)
