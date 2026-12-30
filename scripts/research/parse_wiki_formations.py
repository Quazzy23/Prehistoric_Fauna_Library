import sys
sys.dont_write_bytecode = True

import csv
import html
import json
import logging
import os
import re
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

PBDB_FORMATIONS_FILE = os.path.join(BASE_DIR, internal_config.PBDB_FORMATIONS_JSON)
PBDB_FAUNA_FILE = os.path.join(BASE_DIR, internal_config.PBDB_FAUNA_JSON)
GEO_CSV = os.path.join(BASE_DIR, internal_config.GEOCHRONOLOGY_REF_CSV)
CLDR_TERRITORIES_FILE = os.path.join(BASE_DIR, internal_config.CLDR_TERRITORIES_JSON)
OUTPUT_FILE = os.path.join(BASE_DIR, internal_config.FORMATIONS_JSON)

LOG_FILE = os.path.join(internal_config.MODE_LOGS_DIR, "parse_wiki_formations.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

BASE_WIKI_URL = internal_config.BASE_WIKI_URL
API_URL = f"{BASE_WIKI_URL}/w/api.php"
HEADERS = {
    "User-Agent": f"PrehistoricFaunaLibrary/2.0 ({internal_config.USER_AGENT_CONTACT})",
    "Accept": "application/json",
}

TIMEOUT = 30
MAX_ATTEMPTS = 5
MIN_API_INTERVAL = 0.1
SEARCH_MIN_INTERVAL = 0.11
MAX_API_INTERVAL = 0.2
RATE_LIMIT_LOG_LIMIT = 10
PAGE_BATCH_SIZE = 50
SEARCH_LIMIT = 5
USE_PARALLEL = internal_config.USE_PARALLEL
MAX_WORKERS = internal_config.MAX_WORKERS
PREFETCH_WORKERS = min(8, MAX_WORKERS) if USE_PARALLEL and MAX_WORKERS > 1 else 1
SEARCH_WORKERS = min(8, MAX_WORKERS) if USE_PARALLEL and MAX_WORKERS > 1 else 1

logger = logging.getLogger("parse_wiki_formations")
logger.setLevel(logging.INFO)
if logger.hasHandlers():
    logger.handlers.clear()
handler = logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8")
handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
logger.addHandler(handler)

_last_api_request = 0.0
_api_interval = MIN_API_INTERVAL
_api_lock = threading.Lock()
_rate_limit_events = 0
_rate_limit_logged = 0
_successes_since_limit = 0
_stats_lock = threading.Lock()
PAGE_CACHE = {}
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

GENERIC_MODIFIERS = {"early", "middle", "late", "upper", "lower"}
MODIFIER_ALIASES = {
    "Early": ("Early", "Lower"),
    "Middle": ("Middle", "Mid"),
    "Late": ("Late", "Upper"),
}

UNIT_SUFFIXES = {
    "formation", "formations", "group", "member", "members", "bed", "beds",
    "shale", "mudstone", "limestone", "sandstone", "clay", "coal",
    "conglomerate", "claystone", "dolomite", "lias", "oolite", "sand",
    "ironstone", "greensand", "marl", "chalk", "slate", "marble",
    "siltstone", "breccia", "tuff", "basalt", "volcanics", "sediments",
}

INFOBOX_TEMPLATE_NAMES = {
    "infobox rockunit",
    "infobox rock unit",
    "infobox geological formation",
    "infobox geologic formation",
    "infobox formation",
    "infobox stratigraphic unit",
    "infobox rock formation",
}

def clean_text(value):
    if value is None:
        return ""
    return str(value).strip()


def normalize_formation_name(value):
    text = clean_text(value)
    while len(text) >= 2 and text[0] in ("'", '"') and text[-1] == text[0]:
        text = text[1:-1].strip()
    return internal_config.canonical_formation_name(" ".join(text.split()))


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


def format_bound(value):
    number = round(float(value), 4)
    if number.is_integer():
        return str(int(number))
    return f"{number:.4f}".rstrip("0").rstrip(".")


def format_interval(older, younger):
    if older is None or younger is None:
        return ""
    older_text = format_bound(older)
    younger_text = format_bound(younger)
    if older_text == younger_text:
        return older_text
    return f"{older_text}–{younger_text}"


def format_age_range(older, younger):
    interval = format_interval(older, younger)
    return f"{interval} Ma" if interval else ""


def normalize_label(text):
    value = unicodedata.normalize("NFKD", str(text or ""))
    value = "".join(ch for ch in value if not unicodedata.combining(ch))
    value = value.replace("&", " and ")
    value = value.casefold()
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
REF_RE = re.compile(r"<ref\b[^>]*/\s*>|<ref\b[^>]*>.*?</ref\s*>", re.I | re.S)


def strip_noise(text):
    if not text:
        return ""
    value = COMMENT_RE.sub("", str(text))
    while True:
        new_value = REF_RE.sub("", value)
        if new_value == value:
            return new_value
        value = new_value


def find_balanced_template_end(text, start):
    i = start
    depth = 0
    while i < len(text) - 1:
        pair = text[i:i + 2]
        if pair == "{{":
            depth += 1
            i += 2
            continue
        if pair == "}}":
            depth -= 1
            i += 2
            if depth == 0:
                return i
            continue
        i += 1
    return -1


def split_top_level(text, separator="|"):
    parts = []
    buffer = []
    brace_depth = 0
    bracket_depth = 0
    i = 0
    while i < len(text):
        pair = text[i:i + 2]
        if pair == "{{":
            brace_depth += 1
            buffer.append(pair)
            i += 2
            continue
        if pair == "}}" and brace_depth:
            brace_depth -= 1
            buffer.append(pair)
            i += 2
            continue
        if pair == "[[":
            bracket_depth += 1
            buffer.append(pair)
            i += 2
            continue
        if pair == "]]" and bracket_depth:
            bracket_depth -= 1
            buffer.append(pair)
            i += 2
            continue
        if text[i] == separator and brace_depth == 0 and bracket_depth == 0:
            parts.append("".join(buffer))
            buffer = []
        else:
            buffer.append(text[i])
        i += 1
    parts.append("".join(buffer))
    return parts


def parse_template_args(parts):
    named = {}
    positional = []
    for part in parts:
        eq = -1
        depth = 0
        i = 0
        while i < len(part):
            if part.startswith("{{", i):
                depth += 1
                i += 2
                continue
            if part.startswith("}}", i) and depth:
                depth -= 1
                i += 2
                continue
            if part[i] == "=" and depth == 0:
                eq = i
                break
            i += 1
        if eq != -1 and re.fullmatch(r"\s*[\w\- ]+\s*", part[:eq]):
            named[part[:eq].strip()] = part[eq + 1:].strip()
        else:
            positional.append(part.strip())
    return named, positional


def wikitext_to_text(text):
    if not text:
        return ""
    value = strip_noise(text)
    output = []
    i = 0
    while i < len(value):
        if value.startswith("{{", i):
            end = find_balanced_template_end(value, i)
            if end == -1:
                output.append(value[i:])
                break
            raw = value[i:end]
            parts = split_top_level(raw[2:-2], "|")
            name = re.sub(r"\s+", " ", parts[0].strip().replace("_", " ")).lower() if parts else ""
            named, positional = parse_template_args(parts[1:])
            named_l = {key.lower(): val for key, val in named.items()}
            if name in ("small", "nowrap", "nobr", "no break", "lang", "abbr"):
                output.append(wikitext_to_text(positional[0] if positional else named_l.get("text", "")))
            elif name in ("flag", "flagcountry", "flagicon"):
                output.append(wikitext_to_text(positional[-1] if positional else ""))
            elif name in ("coord", "location map+", "location map~", "convert", "r", "ref", "sfn", "efn", "notelist"):
                pass
            elif name in ("fossil range", "fossilrange", "geological range") and positional:
                output.append(" ".join(wikitext_to_text(arg) for arg in positional))
            elif positional:
                output.append(wikitext_to_text(positional[0]))
            elif "text" in named_l:
                output.append(wikitext_to_text(named_l["text"]))
            i = end
            continue
        if value.startswith("[[", i):
            end = value.find("]]", i + 2)
            if end == -1:
                output.append(value[i:])
                break
            inner = value[i + 2:end].strip()
            target, label = inner.split("|", 1) if "|" in inner else (inner, inner)
            if not target.strip().lower().startswith(("file:", "image:", "category:")):
                output.append(wikitext_to_text(label.replace("_", " ")))
            i = end + 2
            continue
        output.append(value[i])
        i += 1
    result = "".join(output)
    result = re.sub(r"'''''(.*?)'''''", r"\1", result, flags=re.S)
    result = re.sub(r"'''(.*?)'''", r"\1", result, flags=re.S)
    result = re.sub(r"''(.*?)''", r"\1", result, flags=re.S)
    result = re.sub(r"<br\s*/?>", " ", result, flags=re.I)
    result = re.sub(r"<[^>]+>", "", result)
    result = html.unescape(result)
    return re.sub(r"\s+", " ", result).strip()


def _wait_api_slot(interval):
    global _last_api_request
    while True:
        with _api_lock:
            effective_interval = max(interval, _api_interval)
            now = time.monotonic()
            ready_at = _last_api_request + effective_interval
            if now >= ready_at:
                _last_api_request = now
                return
            wait = ready_at - now
        time.sleep(wait)


def _register_rate_limit(attempt, response=None, context="API", reason="HTTP 429 (rate limited)"):
    global _last_api_request, _api_interval, _rate_limit_events, _rate_limit_logged
    global _successes_since_limit
    wait = None
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after and str(retry_after).strip().isdigit():
            wait = max(0.5, min(int(retry_after), 0.75))
    if wait is None:
        wait = min(0.75, 0.25 * attempt)
    with _api_lock:
        now = time.monotonic()
        _api_interval = min(MAX_API_INTERVAL, max(_api_interval, SEARCH_MIN_INTERVAL) + 0.001)
        _last_api_request = max(_last_api_request, now + wait)
        _successes_since_limit = 0
    with _stats_lock:
        _rate_limit_events += 1
        should_log = _rate_limit_logged < RATE_LIMIT_LOG_LIMIT
        if should_log:
            _rate_limit_logged += 1
    if should_log:
        logger.warning(
            f"{context}: {reason} (attempt {attempt}/{MAX_ATTEMPTS}), "
            f"backing off {wait:.2f}s"
        )
    return wait


def _register_success():
    global _api_interval, _successes_since_limit
    with _api_lock:
        _successes_since_limit += 1
        if _successes_since_limit >= 20 and _api_interval > MIN_API_INTERVAL:
            _api_interval = max(MIN_API_INTERVAL, _api_interval - 0.001)
            _successes_since_limit = 0


def _retry_wait(attempt, cap=2.0):
    return min(cap, 0.25 * attempt)


def api_get(session, params, context, min_interval=None):
    interval = MIN_API_INTERVAL if min_interval is None else min_interval
    request_params = dict(params)
    request_params.setdefault("format", "json")
    request_params.setdefault("formatversion", "2")
    last_reason = "unknown"

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            _wait_api_slot(interval)
            response = session.get(API_URL, params=request_params, timeout=TIMEOUT)

            if response.status_code == 429:
                last_reason = "HTTP 429 (rate limited)"
                _register_rate_limit(attempt, response, context, last_reason)
                continue
            if response.status_code >= 500:
                last_reason = f"HTTP {response.status_code}"
                wait = _retry_wait(attempt)
                logger.warning(
                    f"{context}: {last_reason} (attempt {attempt}/{MAX_ATTEMPTS}), "
                    f"retrying in {wait:.2f}s"
                )
                if attempt < MAX_ATTEMPTS:
                    time.sleep(wait)
                continue
            if response.status_code != 200:
                last_reason = f"HTTP {response.status_code}"
                logger.warning(f"{context}: {last_reason}")
                return None, last_reason
            try:
                data = response.json()
            except ValueError:
                last_reason = "invalid JSON response"
                wait = _retry_wait(attempt)
                logger.warning(
                    f"{context}: {last_reason} (attempt {attempt}/{MAX_ATTEMPTS}), "
                    f"retrying in {wait:.2f}s"
                )
                if attempt < MAX_ATTEMPTS:
                    time.sleep(wait)
                continue
            if isinstance(data, dict) and data.get("error"):
                api_error = data.get("error")
                code = ""
                if isinstance(api_error, dict):
                    code = clean_text(api_error.get("code"))
                    info = clean_text(api_error.get("info"))
                    last_reason = "API error: " + " | ".join(part for part in (code, info) if part)
                else:
                    last_reason = f"API error: {api_error}"
                if code == "cirrussearch-too-busy-error":
                    _register_rate_limit(attempt, None, context, last_reason)
                    continue
                wait = _retry_wait(attempt)
                logger.warning(
                    f"{context}: {last_reason} (attempt {attempt}/{MAX_ATTEMPTS}), "
                    f"retrying in {wait:.2f}s"
                )
                if attempt < MAX_ATTEMPTS:
                    time.sleep(wait)
                continue
            _register_success()
            return data if isinstance(data, dict) else {}, None
        except Exception as e:
            last_reason = f"{type(e).__name__}: {e}"
            wait = _retry_wait(attempt)
            logger.warning(
                f"{context}: request error (attempt {attempt}/{MAX_ATTEMPTS}): "
                f"{last_reason}, retrying in {wait:.2f}s"
            )
            if attempt < MAX_ATTEMPTS:
                time.sleep(wait)
    return None, last_reason


def _resolve_query_title(title, normalized, redirects):
    current = normalized.get(title, title)
    seen = set()
    while current in redirects and current not in seen:
        seen.add(current)
        current = redirects[current]
    return current


def _fetch_page_batch(session, titles, context):
    data, error = api_get(session, {
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": "|".join(titles),
        "redirects": "1",
    }, context=context)
    if error or not data:
        reason = error or "empty response"
        return {
            title: {"missing": True, "error": reason, "fetch_failed": True}
            for title in titles
        }

    query = data.get("query") or {}
    pages_by_title = {}
    for page in query.get("pages") or []:
        if isinstance(page, dict) and page.get("title"):
            pages_by_title[page["title"]] = page
    normalized = {
        item.get("from"): item.get("to")
        for item in query.get("normalized") or []
        if isinstance(item, dict) and item.get("from") and item.get("to")
    }
    redirects = {
        item.get("from"): item.get("to")
        for item in query.get("redirects") or []
        if isinstance(item, dict) and item.get("from") and item.get("to")
    }

    result = {}
    for requested in titles:
        resolved = _resolve_query_title(requested, normalized, redirects)
        page = pages_by_title.get(resolved)
        if page is None:
            result[requested] = {"missing": True, "error": "page not found in API response"}
            continue
        if page.get("missing") or page.get("invalid"):
            result[requested] = {"missing": True, "error": page.get("invalidreason") or "missing page"}
            continue
        revisions = page.get("revisions") or []
        content = ((revisions[0].get("slots") or {}).get("main") or {}).get("content") if revisions else None
        if not isinstance(content, str):
            result[requested] = {"missing": True, "error": "missing page content"}
            continue
        result[requested] = {
            "missing": False,
            "title": page.get("title") or resolved,
            "wikitext": content,
        }
    return result


def _run_jobs(jobs, worker, on_progress=None, workers=None):
    if not jobs:
        return []
    total = len(jobs)
    if on_progress:
        on_progress(0, total)
    max_workers = PREFETCH_WORKERS if workers is None else workers
    if max_workers <= 1 or total == 1:
        results = []
        for done, job in enumerate(jobs, 1):
            results.append(worker(job))
            if on_progress:
                on_progress(done, total)
        return results

    results = [None] * total
    completed = 0
    with ThreadPoolExecutor(max_workers=min(max_workers, total)) as executor:
        futures = {executor.submit(worker, job): idx for idx, job in enumerate(jobs)}
        for future in as_completed(futures):
            results[futures[future]] = future.result()
            completed += 1
            if on_progress:
                on_progress(completed, total)
    return results


def fetch_pages_by_titles(session, titles, context, progress_label=None):
    unique_titles = []
    seen = set()
    for title in titles:
        title = clean_text(title)
        if title and title not in seen:
            seen.add(title)
            unique_titles.append(title)
    pending = [title for title in unique_titles if title not in PAGE_CACHE]
    batches = [pending[i:i + PAGE_BATCH_SIZE] for i in range(0, len(pending), PAGE_BATCH_SIZE)]

    def progress(done, total_batches):
        pages_done = min(done * PAGE_BATCH_SIZE, len(pending))
        _console_progress(f"{progress_label}... [{pages_done}/{len(pending)}]")

    def worker(job):
        idx, batch = job
        return batch, _fetch_page_batch(session, batch, f"{context} [{idx}/{len(batches)}]")

    batch_results = _run_jobs(
        list(enumerate(batches, 1)),
        worker,
        progress if progress_label else None,
    )
    failed_titles = []
    for batch, result in batch_results:
        for title in batch:
            entry = result.get(title) or {"missing": True, "error": "no result"}
            if entry.get("fetch_failed"):
                failed_titles.append(title)
                continue
            PAGE_CACHE[title] = entry

    if failed_titles:
        logger.warning(
            f"{context}: retrying {len(failed_titles)} failed page(s) in smaller batches"
        )
        still_failed = []
        retry_batches = [
            failed_titles[i:i + 10]
            for i in range(0, len(failed_titles), 10)
        ]
        retry_done = 0
        for idx, batch in enumerate(retry_batches, 1):
            result = _fetch_page_batch(
                session, batch, f"{context} retry [{idx}/{len(retry_batches)}]"
            )
            retry_done += len(batch)
            if progress_label:
                _console_progress(
                    f"{progress_label} retry... [{retry_done}/{len(failed_titles)}]"
                )
            for title in batch:
                entry = result.get(title) or {"missing": True, "error": "no result"}
                if entry.get("fetch_failed"):
                    still_failed.append(title)
                    continue
                PAGE_CACHE[title] = entry
        if still_failed:
            preview = ", ".join(still_failed[:5])
            raise RuntimeError(
                f"{context}: failed to fetch {len(still_failed)} page(s) after retries: {preview}"
            )

    return {title: PAGE_CACHE.get(title, {"missing": True}) for title in unique_titles}


def search_page_titles(session, query, context):
    data, error = api_get(session, {
        "action": "query",
        "list": "search",
        "srsearch": query,
        "srnamespace": "0",
        "srlimit": str(SEARCH_LIMIT),
    }, context=context, min_interval=SEARCH_MIN_INTERVAL)
    if error or not data:
        logger.warning(f"Wikipedia search failed ({context}): {error or 'empty response'}")
        return None
    items = (data.get("query") or {}).get("search") or []
    return [clean_text(item.get("title")) for item in items if isinstance(item, dict) and item.get("title")]


def search_formation_pages(session, formation_names):
    def worker(name):
        base_name = formation_name_variants(name)[0]
        titles = search_page_titles(
            session,
            f'"{base_name}" formation geology',
            f"search {name}",
        )
        if titles is None:
            return name, []
        if titles:
            return name, titles
        titles = search_page_titles(
            session,
            f"{base_name} formation",
            f"search {name}",
        )
        return name, titles or []

    def progress(done, total):
        _console_progress(f"Searching formations... [{done}/{total}]")

    try:
        results = _run_jobs(
            formation_names,
            worker,
            progress,
            workers=SEARCH_WORKERS,
        )
    finally:
        _end_console_progress()
    return {name: titles for name, titles in results}


def collect_valid_candidates(
    name, titles, validation_cc, seen_candidate_titles,
    country_aliases, country_code_aliases,
):
    valid_pages = {}
    rejected_notes = []
    rejected_count = 0
    for title in titles:
        page = PAGE_CACHE.get(title) or {"missing": True}
        if page.get("missing"):
            continue
        resolved_title = page.get("title") or title
        if resolved_title in seen_candidate_titles:
            continue
        seen_candidate_titles.add(resolved_title)
        validated, reason = validate_candidate(
            name, page, validation_cc, country_aliases, country_code_aliases
        )
        if validated:
            valid_pages[resolved_title] = validated
        else:
            rejected_count += 1
            rejected_notes.append((title, reason))
    return valid_pages, rejected_notes, rejected_count


def load_geochronology_units(path):
    if not os.path.exists(path):
        raise RuntimeError(f"Geochronology file not found: {path}")

    with open(path, "r", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f, delimiter=";"))

    units = {}

    def add_unit(name, older, younger, kind, rank, aliases=None):
        key = normalize_label(name)
        if not key:
            return
        entry = units.get(key)
        if entry is None:
            entry = {
                "name": name,
                "older": older,
                "younger": younger,
                "kind": kind,
                "rank": rank,
                "aliases": set(),
            }
            units[key] = entry
        else:
            entry["older"] = max(entry["older"], older)
            entry["younger"] = min(entry["younger"], younger)
            entry["rank"] = max(entry["rank"], rank)
        for alias in (aliases or ()):
            alias_key = normalize_label(alias)
            if alias_key:
                entry["aliases"].add(alias_key)

    for i, row in enumerate(rows):
        try:
            older = round(float(row.get("start_ma") or 0), 4)
            younger = round(float(rows[i - 1].get("start_ma")), 4) if i > 0 else 0.0
        except (TypeError, ValueError):
            continue

        stage = clean_text(row.get("stage"))
        epoch = clean_text(row.get("epoch"))
        period = clean_text(row.get("period"))

        stage_key = stage.casefold()
        if stage and stage != "-" and stage_key not in GENERIC_MODIFIERS:
            add_unit(stage, older, younger, "stage", 3)

        epoch_key = epoch.casefold()
        if epoch and epoch != "-" and epoch_key not in GENERIC_MODIFIERS:
            add_unit(epoch, older, younger, "epoch", 2)

        if epoch in MODIFIER_ALIASES and period and period != "-":
            name = f"{epoch} {period}"
            aliases = [f"{alias} {period}" for alias in MODIFIER_ALIASES[epoch]]
            add_unit(name, older, younger, "epoch", 2, aliases)

        if period and period != "-":
            add_unit(period, older, younger, "period", 1)

    alias_map = {}
    for key, entry in units.items():
        alias_map[key] = entry
        for alias in entry["aliases"]:
            alias_map.setdefault(alias, entry)

    aliases = sorted(alias_map.keys(), key=len, reverse=True)
    pattern = None
    if aliases:
        pattern = re.compile(
            r"(?<![a-z])(?:" + "|".join(re.escape(alias) for alias in aliases) + r")(?![a-z])",
            re.IGNORECASE,
        )
    return alias_map, pattern


def load_occurrence_countries(path):
    if not os.path.exists(path):
        return {}
    with open(path, "r", encoding="utf-8") as f:
        fauna = json.load(f)
    if not isinstance(fauna, dict):
        return {}
    result = {}
    for record in fauna.values():
        if not isinstance(record, dict):
            continue
        for occurrence in record.get("occurrences") or []:
            if not isinstance(occurrence, dict):
                continue
            formation = normalize_formation_name(occurrence.get("formation"))
            if not formation:
                continue
            codes = {
                code.strip().upper()
                for code in clean_text(occurrence.get("cc")).split(",")
                if code.strip()
            }
            if codes:
                result.setdefault(formation.casefold(), set()).update(codes)
    return {
        key: ",".join(sorted(codes))
        for key, codes in result.items()
    }


def resolve_georef_age(age_text, period_text, alias_map, unit_pattern):
    if unit_pattern is None:
        return None
    combined = f"{age_text} {period_text}".strip()
    if not combined:
        return None
    text = wikitext_to_text(combined)
    matches = []
    seen = set()
    for match in unit_pattern.finditer(text):
        key = normalize_label(match.group(0))
        unit = alias_map.get(key)
        if unit is None:
            continue
        unit_key = normalize_label(unit["name"])
        if unit_key in seen:
            continue
        seen.add(unit_key)
        matches.append(unit)

    if not matches:
        return None

    max_rank = max(unit["rank"] for unit in matches)
    selected = [unit for unit in matches if unit["rank"] == max_rank]
    selected.sort(key=lambda unit: (-unit["older"], -unit["younger"], unit["name"]))
    older = max(unit["older"] for unit in selected)
    younger = min(unit["younger"] for unit in selected)
    label = "–".join(unit["name"] for unit in selected)
    return {
        "older": round(older, 4),
        "younger": round(younger, 4),
        "label": label,
        "units": selected,
    }


def normalize_age_pair(first, second=None):
    first_value = to_float(first)
    second_value = to_float(second) if second is not None else first_value
    if first_value is None or second_value is None:
        return None
    if first_value < 0 or second_value < 0 or first_value > 5000 or second_value > 5000:
        return None
    older = round(max(first_value, second_value), 4)
    younger = round(min(first_value, second_value), 4)
    return older, younger


def extract_fossilrange_age(raw_value):
    if not raw_value:
        return None
    value = strip_noise(raw_value)
    i = 0
    while i < len(value) - 1:
        start = value.find("{{", i)
        if start == -1:
            break
        end = find_balanced_template_end(value, start)
        if end == -1:
            break
        raw_template = value[start:end]
        parts = split_top_level(raw_template[2:-2], "|")
        name = re.sub(r"\s+", " ", parts[0].strip().replace("_", " ")).lower() if parts else ""
        if name in ("fossil range", "fossilrange", "geological range"):
            _, positional = parse_template_args(parts[1:])
            numbers = []
            for arg in positional:
                text = wikitext_to_text(arg)
                numbers.extend(re.findall(r"\d+(?:\.\d+)?", text))
                if len(numbers) >= 2:
                    break
            if numbers:
                return normalize_age_pair(numbers[0], numbers[1] if len(numbers) > 1 else None)
        i = end
    return None


def extract_text_age(raw_value):
    if not raw_value:
        return None
    text = wikitext_to_text(raw_value)
    match = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:Ma|million years ago)?\s*(?:to|[–—\-])\s*(\d+(?:\.\d+)?)\s*(?:Ma|million years ago)",
        text,
        re.IGNORECASE,
    )
    if match:
        return normalize_age_pair(match.group(1), match.group(2))
    match = re.search(r"(\d+(?:\.\d+)?)\s*(?:Ma|million years ago)", text, re.IGNORECASE)
    if match:
        return normalize_age_pair(match.group(1))
    return None


def extract_explicit_age(params):
    age_fields = (
        "age", "fossil_range", "fossil range", "stratigraphic_range",
        "stratigraphic range", "age_range", "age range",
    )
    for field in age_fields:
        raw = params.get(field)
        if not raw:
            continue
        found = extract_fossilrange_age(raw)
        if found:
            return found
    for field in age_fields:
        raw = params.get(field)
        if not raw:
            continue
        found = extract_text_age(raw)
        if found:
            return found
    return None


def extract_infobox(wikitext):
    text = strip_noise(wikitext)
    i = 0
    while i < len(text) - 1:
        start = text.find("{{", i)
        if start == -1:
            break
        end = find_balanced_template_end(text, start)
        if end == -1:
            break
        raw = text[start:end]
        parts = split_top_level(raw[2:-2], "|")
        name = re.sub(r"\s+", " ", parts[0].strip().replace("_", " ")).lower() if parts else ""
        accepted = (
            name in INFOBOX_TEMPLATE_NAMES
            or (name.startswith("infobox") and "rock" in name and "unit" in name)
            or (name.startswith("infobox") and "formation" in name)
            or (name.startswith("infobox") and "stratigraphic" in name)
        )
        if accepted:
            named, _ = parse_template_args(parts[1:])
            params = {
                key.strip().lower().replace("_", " "): value.strip()
                for key, value in named.items()
            }
            return name, params
        i = end
    return None, None


def formation_name_variants(name):
    raw = clean_text(name)
    if len(raw) >= 2 and raw[0] == '"' and raw[-1] == '"':
        raw = raw[1:-1].strip()
    variants = [raw]
    if raw.casefold().startswith("beds of "):
        rest = raw[7:].strip()
        if rest:
            variants.append(rest)
            variants.append(f"{rest} Beds")
    if "/" in raw:
        for part in raw.split("/"):
            part = part.strip()
            if part:
                variants.append(part)
    result = []
    seen = set()
    for variant in variants:
        key = variant.casefold()
        if key and key not in seen:
            seen.add(key)
            result.append(variant)
    return result


def normalize_page_name(text):
    value = re.sub(r"\s*\([^()]*\)\s*", " ", str(text or ""))
    value = normalize_label(value)
    tokens = value.split()
    if tokens[:2] == ["beds", "of"]:
        tokens = tokens[2:]
    while len(tokens) > 1 and tokens[-1] in UNIT_SUFFIXES:
        tokens.pop()
    return " ".join(tokens)


def candidate_titles_for_formation(name):
    titles = []
    seen = set()
    for variant in formation_name_variants(name):
        candidates = [
            variant,
            f"{variant} Formation",
            f"{variant} Group",
            f"{variant} Member",
            f"{variant} Beds",
        ]
        for candidate in candidates:
            key = candidate.casefold()
            if key and key not in seen:
                seen.add(key)
                titles.append(candidate)
    return titles


def load_country_aliases(path):
    if not os.path.exists(path):
        raise RuntimeError(f"CLDR territories file not found: {path}")
    with open(path, "r", encoding="utf-8-sig") as f:
        data = json.load(f)
    if not isinstance(data, dict):
        raise ValueError("root must be an object")
    territories = (
        ((data.get("main") or {}).get("en") or {})
        .get("localeDisplayNames", {})
        .get("territories")
    )
    if not isinstance(territories, dict) or not territories:
        raise ValueError("territories dictionary not found")

    aliases = {}
    code_aliases = {}
    for raw_key, raw_value in territories.items():
        key = clean_text(raw_key)
        label = clean_text(raw_value)
        if not key or not label:
            continue
        base, is_alt, _ = key.partition("-alt-")
        if not re.fullmatch(r"[A-Z]{2}|[0-9]{3}", base):
            continue
        aliases.setdefault(base, []).append(label)
        if is_alt and re.fullmatch(r"[A-Z]{2}", label):
            code_aliases.setdefault(label, base)

    for raw_code, extra_labels in internal_config.EXTRA_COUNTRY_ALIASES.items():
        code = clean_text(raw_code).upper()
        code = code_aliases.get(code, code)
        aliases.setdefault(code, []).extend(extra_labels or ())

    normalized = {}
    for code, names in aliases.items():
        values = []
        seen = set()
        for name in names:
            alias_key = normalize_label(name)
            if alias_key and alias_key not in seen:
                seen.add(alias_key)
                values.append(alias_key)
        if values:
            normalized[code] = tuple(values)

    code_aliases = {
        alias_code: code
        for alias_code, code in code_aliases.items()
        if alias_code != code and code in normalized
    }
    return normalized, code_aliases


def resolve_country_codes(cc_value, country_aliases, country_code_aliases):
    land_codes = []
    ocean_codes = []
    unknown_codes = []
    for raw_code in clean_text(cc_value).split(","):
        code = raw_code.strip().upper()
        if not code:
            continue
        if code in internal_config.PBDB_OCEAN_CODES:
            ocean_codes.append(code)
            continue
        resolved = country_code_aliases.get(code, code)
        if resolved in country_aliases:
            if resolved not in land_codes:
                land_codes.append(resolved)
        else:
            unknown_codes.append(code)
    return land_codes, ocean_codes, unknown_codes


def country_text_from_params(params):
    value = params.get("country")
    return wikitext_to_text(value).strip() if value else ""


def country_matches(country_text, cc_value, country_aliases, country_code_aliases):
    if not country_text:
        return False
    normalized_text = normalize_label(country_text)
    if not normalized_text:
        return False
    land_codes, _, _ = resolve_country_codes(
        cc_value, country_aliases, country_code_aliases
    )
    for code in land_codes:
        for alias_key in country_aliases.get(code, ()):
            pattern = r"(?<![a-z0-9])" + re.escape(alias_key) + r"(?![a-z0-9])"
            if re.search(pattern, normalized_text):
                return True
    return False


def is_disambiguation(title, wikitext):
    if "(disambiguation)" in (title or "").lower():
        return True
    return bool(re.search(r"\{\{\s*(?:disambiguation|disambig|geodis)\b", wikitext or "", re.IGNORECASE))


def validate_candidate(formation_name, page, cc_value, country_aliases, country_code_aliases):
    title = clean_text(page.get("title"))
    wikitext = page.get("wikitext") or ""
    if page.get("missing") or not wikitext:
        return None, "missing"
    if is_disambiguation(title, wikitext):
        return None, "disambiguation"

    template_name, params = extract_infobox(wikitext)
    if not template_name or params is None:
        return None, "no formation infobox"

    infobox_name = wikitext_to_text(params.get("name", "")) or title
    formation_cores = {normalize_page_name(variant) for variant in formation_name_variants(formation_name)}
    page_cores = {normalize_page_name(title), normalize_page_name(infobox_name)}
    if not (formation_cores & page_cores):
        if infobox_name != title:
            return None, f"name mismatch | {title} | {infobox_name}"
        return None, f"name mismatch | {title}"

    country_text = country_text_from_params(params)
    if not country_text:
        return None, f"no country | {title}"
    land_codes, _, _ = resolve_country_codes(
        cc_value, country_aliases, country_code_aliases
    )
    if not land_codes:
        return None, f"no land country code | {title} | {clean_text(cc_value) or '-'}"
    if not country_matches(country_text, cc_value, country_aliases, country_code_aliases):
        return None, f"country mismatch | {title} | {country_text} | {cc_value}"

    return {
        "title": title,
        "params": params,
        "infobox": template_name,
        "country_text": country_text,
    }, None


def extract_wiki_age(params, alias_map, unit_pattern):
    explicit = extract_explicit_age(params)
    if explicit:
        return {
            "kind": "numeric",
            "older": explicit[0],
            "younger": explicit[1],
            "label": "",
        }

    age_raw = params.get("age") or params.get("fossil_range") or params.get("fossil range") or ""
    period_raw = params.get("period") or ""
    georef = resolve_georef_age(age_raw, period_raw, alias_map, unit_pattern)
    if georef:
        return {
            "kind": "georef",
            "older": georef["older"],
            "younger": georef["younger"],
            "label": georef["label"],
        }
    return None


def pick_age(pbdb_record, wiki_age, name):
    p_older = to_float(pbdb_record.get("max_ma"))
    p_younger = to_float(pbdb_record.get("min_ma"))
    if p_older is not None and p_younger is not None:
        p_older, p_younger = max(p_older, p_younger), min(p_older, p_younger)

    result = {
        "max_ma": p_older,
        "min_ma": p_younger,
        "cc": clean_text(pbdb_record.get("cc")),
        "source": "pbdb",
    }

    if not wiki_age:
        return result, "pbdb_fallback"

    w_older = wiki_age["older"]
    w_younger = wiki_age["younger"]

    if wiki_age["kind"] == "numeric":
        if p_older is not None and p_younger is not None:
            overlap = max(w_younger, p_younger) <= min(w_older, p_older) + 1e-9
            if not overlap:
                msg = (
                    f"{name}: [WIKI_CONFLICT] PBDB {format_age_range(p_older, p_younger)} "
                    f"≠ {format_age_range(w_older, w_younger)} → wiki"
                )
                logger.warning(msg)
        result["max_ma"] = w_older
        result["min_ma"] = w_younger
        result["source"] = "wiki"
        return result, "wiki_numeric"

    geo_label = wiki_age["label"]
    geo_age = f"{geo_label} {format_age_range(w_older, w_younger)}"
    p_age = format_age_range(p_older, p_younger)
    if p_older is None or p_younger is None:
        result["max_ma"] = w_older
        result["min_ma"] = w_younger
        result["source"] = "geo"
        logger.info(
            f"{name}: [GEO_PICK] PBDB missing → {geo_age}"
        )
        return result, "geo_pick"

    p_within_g = p_older <= w_older + 1e-9 and p_younger >= w_younger - 1e-9
    if p_within_g:
        result["source"] = "pbdb"
        if abs(p_older - w_older) <= 1e-9 and abs(p_younger - w_younger) <= 1e-9:
            result["source"] = "geo"
            logger.info(
                f"{name}: [GEO_CONFIRM] PBDB {p_age} = {geo_label}"
            )
            return result, "pbdb_confirmed"
        logger.info(
            f"{name}: [GEO_CONTAINED] PBDB {p_age} ⊂ {geo_age}"
        )
        return result, "pbdb_contained"

    overlap = max(w_younger, p_younger) <= min(w_older, p_older) + 1e-9
    if overlap:
        logger.info(
            f"{name}: [GEO_REFINE] PBDB {p_age} → {geo_age}"
        )
        decision = "geo_refine"
    else:
        msg = f"{name}: [GEO_CONFLICT] PBDB {p_age} ≠ {geo_age} → geo"
        logger.warning(msg)
        decision = "geo_conflict"
    result["max_ma"] = w_older
    result["min_ma"] = w_younger
    result["source"] = "geo"
    return result, decision


def format_formations_data(data):
    lines = ["{"]
    keys = sorted(data.keys(), key=lambda x: x.casefold())
    for idx, key in enumerate(keys):
        record = data[key]
        lines.append(f"    {json.dumps(key, ensure_ascii=False)}: {{")
        lines.append(f"        \"max_ma\": {json.dumps(record.get('max_ma'))},")
        lines.append(f"        \"min_ma\": {json.dumps(record.get('min_ma'))},")
        lines.append(f"        \"cc\": {json.dumps(record.get('cc', ''), ensure_ascii=False)},")
        lines.append(f"        \"source\": {json.dumps(record.get('source', 'pbdb'), ensure_ascii=False)}")
        lines.append("    }" + ("," if idx < len(keys) - 1 else ""))
    lines.append("}")
    return "\n".join(lines) + "\n"


def write_output(data):
    dirname = os.path.dirname(OUTPUT_FILE)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    tmp_path = f"{OUTPUT_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        f.write(format_formations_data(data))
    os.replace(tmp_path, OUTPUT_FILE)


def parse_wiki_formations():
    logger.info("--- SCRIPT START: PARSE_WIKI_FORMATIONS ---")
    logger.info("Configuration loaded successfully")

    if config.BRIEF_CONSOLE:
        print("PARSE_WIKI_FORMATIONS...", end=" ", flush=True)
    else:
        print("Starting script: PARSE_WIKI_FORMATIONS")

    if not os.path.exists(PBDB_FORMATIONS_FILE):
        msg = f"PBDB formations file not found: {PBDB_FORMATIONS_FILE}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    try:
        with open(PBDB_FORMATIONS_FILE, "r", encoding="utf-8") as f:
            loaded_pbdb_data = json.load(f)
        if not isinstance(loaded_pbdb_data, dict):
            raise ValueError("root must be an object")
        pbdb_data = {}
        for raw_name, record in loaded_pbdb_data.items():
            name = normalize_formation_name(raw_name)
            if name and isinstance(record, dict):
                pbdb_data[name] = record
    except Exception as e:
        msg = f"Failed to read PBDB formations: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    try:
        alias_map, unit_pattern = load_geochronology_units(GEO_CSV)
    except Exception as e:
        msg = f"Failed to load geochronology units: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    try:
        occurrence_countries = load_occurrence_countries(PBDB_FAUNA_FILE)
    except Exception as e:
        logger.warning(f"Failed to load occurrence countries: {e}")
        occurrence_countries = {}

    try:
        country_aliases, country_code_aliases = load_country_aliases(CLDR_TERRITORIES_FILE)
    except Exception as e:
        msg = f"Failed to load CLDR territories: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False
    logger.info(
        f"Loaded CLDR territories: {len(country_aliases)} codes"
    )

    formation_names = sorted(pbdb_data.keys(), key=lambda x: x.casefold())
    if not formation_names:
        msg = "No PBDB formations found"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    total = len(formation_names)
    candidates_by_name = {
        name: candidate_titles_for_formation(name)
        for name in formation_names
    }
    all_titles = []
    seen_titles = set()
    for name in formation_names:
        for title in candidates_by_name[name]:
            key = title.casefold()
            if key not in seen_titles:
                seen_titles.add(key)
                all_titles.append(title)

    logger.info(f"Detected {total} PBDB formations")
    logger.info(f"Candidate Wikipedia titles: {len(all_titles)}")
    session = requests.Session()
    session.headers.update(HEADERS)
    adapter = requests.adapters.HTTPAdapter(
        pool_connections=max(PREFETCH_WORKERS, SEARCH_WORKERS),
        pool_maxsize=max(PREFETCH_WORKERS, SEARCH_WORKERS),
    )
    session.mount("https://", adapter)

    try:
        fetch_pages_by_titles(session, all_titles, "candidate pages")
    except Exception as e:
        msg = f"Wikipedia candidate fetch failed: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    results = {}
    stats = {
        "wiki": 0,
        "geo": 0,
        "pbdb": 0,
        "matched_pages": 0,
        "search_hits": 0,
        "no_age": 0,
        "no_valid_page": 0,
        "wiki_numeric": 0,
        "geo_pick": 0,
        "geo_refine": 0,
        "geo_conflict": 0,
        "pbdb_confirmed": 0,
        "pbdb_contained": 0,
        "pbdb_fallback": 0,
        "ambiguous": 0,
    }
    rejected_candidates = 0
    formation_inputs = {}

    for name in formation_names:
        pbdb_record = pbdb_data.get(name) if isinstance(pbdb_data.get(name), dict) else {}
        validation_cc = occurrence_countries.get(name.casefold()) or clean_text(pbdb_record.get("cc"))
        seen_candidate_titles = set()
        valid_pages, rejected_notes, rejected_count = collect_valid_candidates(
            name,
            candidates_by_name[name],
            validation_cc,
            seen_candidate_titles,
            country_aliases,
            country_code_aliases,
        )
        rejected_candidates += rejected_count
        formation_inputs[name] = {
            "pbdb_record": pbdb_record,
            "validation_cc": validation_cc,
            "seen_candidate_titles": seen_candidate_titles,
            "valid_pages": valid_pages,
            "rejected_notes": rejected_notes,
        }

    pending_search_names = [
        name for name in formation_names
        if not formation_inputs[name]["valid_pages"]
    ]
    if pending_search_names:
        try:
            search_titles_by_name = search_formation_pages(session, pending_search_names)
        except Exception as e:
            msg = f"Wikipedia formation search failed: {e}"
            logger.error(msg)
            print(f"[ERROR] {msg}")
            return False
        search_titles_to_fetch = []
        for name in pending_search_names:
            titles = search_titles_by_name.get(name) or []
            if not titles:
                continue
            stats["search_hits"] += 1
            for title in titles:
                if title not in PAGE_CACHE and title not in search_titles_to_fetch:
                    search_titles_to_fetch.append(title)
        if search_titles_to_fetch:
            try:
                fetch_pages_by_titles(
                    session,
                    search_titles_to_fetch,
                    "search pages",
                    progress_label="Fetching search pages",
                )
            except Exception as e:
                msg = f"Wikipedia search page fetch failed: {e}"
                logger.error(msg)
                print(f"[ERROR] {msg}")
                return False
            finally:
                _end_console_progress()
        for done, name in enumerate(pending_search_names, 1):
            titles = search_titles_by_name.get(name) or []
            if titles:
                input_data = formation_inputs[name]
                valid_pages, rejected_notes, rejected_count = collect_valid_candidates(
                    name,
                    titles,
                    input_data["validation_cc"],
                    input_data["seen_candidate_titles"],
                    country_aliases,
                    country_code_aliases,
                )
                rejected_candidates += rejected_count
                input_data["valid_pages"].update(valid_pages)
                input_data["rejected_notes"].extend(rejected_notes)
            _console_progress(
                f"Checking search results... [{done}/{len(pending_search_names)}]"
            )
        _end_console_progress()

    fallback_items = []
    for done, name in enumerate(formation_names, 1):
        input_data = formation_inputs[name]
        pbdb_record = input_data["pbdb_record"]
        rejected_notes = input_data["rejected_notes"]
        valid_pages = input_data["valid_pages"]
        wiki_age = None
        fallback_reason = "no valid wiki page"

        if len(valid_pages) > 1:
            stats["ambiguous"] += 1
            titles_text = ", ".join(sorted(valid_pages.keys()))
            fallback_reason = f"ambiguous wiki pages: {titles_text}"
            logger.warning(f"{name}: [WIKI_AMBIGUOUS] {titles_text} | PBDB fallback")
        elif len(valid_pages) == 1:
            accepted_page = next(iter(valid_pages.values()))
            stats["matched_pages"] += 1
            wiki_age = extract_wiki_age(accepted_page["params"], alias_map, unit_pattern)
            if wiki_age:
                age_fields = [
                    accepted_page["title"],
                    format_age_range(wiki_age["older"], wiki_age["younger"]),
                ]
                if wiki_age["label"]:
                    age_fields.append(wiki_age["label"])
                logger.info(f"{name}: [WIKI_MATCH] " + " | ".join(age_fields))
            else:
                stats["no_age"] += 1
                fallback_reason = f"matched page without age: {accepted_page['title']}"
                logger.warning(
                    f"{name}: [WIKI_NO_AGE] {accepted_page['title']} | PBDB fallback"
                )
        else:
            stats["no_valid_page"] += 1
            for title, reason in rejected_notes[:5]:
                if reason.startswith(("country mismatch", "name mismatch", "no land country code")):
                    logger.info(f"{name}: [WIKI_REJECT] {reason}")
            logger.warning(f"{name}: [PBDB_FALLBACK] no valid wiki page")

        record, decision = pick_age(pbdb_record, wiki_age, name)
        if decision == "pbdb_fallback":
            fallback_items.append(f"{name}: {fallback_reason}")
        results[name] = record
        stats[record["source"]] = stats.get(record["source"], 0) + 1
        stats[decision] = stats.get(decision, 0) + 1
        formation_fields = [format_age_range(record.get("max_ma"), record.get("min_ma"))]
        if record.get("cc"):
            formation_fields.append(record["cc"])
        logger.info(f"{name}: [FORMATION] " + " | ".join(formation_fields))
        _console_progress(f"Parsing formations... [{done}/{total}]")
    _end_console_progress()

    try:
        write_output(results)
    except Exception as e:
        msg = f"Failed to save formations: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    summary = (
        f"Formations: {total}, wiki: {stats['wiki']}, "
        f"geo: {stats['geo']} (confirmed: {stats['pbdb_confirmed']}, "
        f"refine: {stats['geo_refine']}, conflict: {stats['geo_conflict']}), "
        f"pbdb: {stats['pbdb']} (contained: {stats['pbdb_contained']}, "
        f"fallback: {stats['pbdb_fallback']}; "
        f"no valid page: {stats['no_valid_page']}, ambiguous: {stats['ambiguous']}, "
        f"no age: {stats['no_age']}), matched pages: {stats['matched_pages']}, "
        f"wiki search: {stats['search_hits']}/{len(pending_search_names)} with results, "
        f"rate-limit retries: {_rate_limit_events}"
    )

    logger.info("=== FORMATIONS PARSING SUMMARY ===")
    summary_sections = [
        ("PBDB FALLBACK (NO USABLE WIKI AGE)", fallback_items, logging.WARNING),
    ]
    for idx, (title, items, level) in enumerate(summary_sections, 1):
        use_level = level if items else logging.INFO
        logger.log(use_level, f"[{idx}] {title} ({len(items)})")
        for item in items:
            logger.log(use_level, item)

    logger.info(f"Rejected candidate pages: {rejected_candidates}")
    logger.info(f"Summary: {summary}")
    logger.info(f"Formations saved to: {os.path.abspath(OUTPUT_FILE)}")
    logger.info("--- SCRIPT END: PARSE_WIKI_FORMATIONS ---")

    if config.BRIEF_CONSOLE:
        print(f"{total} formations")
    else:
        print("Formations parsing completed.")
        print(f"Formations total: {total}")
        print(f"Formations saved to: {os.path.abspath(OUTPUT_FILE)}")
        print("Script ended: PARSE_WIKI_FORMATIONS")

    return True


if __name__ == "__main__":
    ok = parse_wiki_formations()
    if not ok:
        sys.exit(1)
