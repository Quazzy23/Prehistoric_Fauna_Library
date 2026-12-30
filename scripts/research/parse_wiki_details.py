import sys
sys.dont_write_bytecode = True

import os
import re
import csv
import html
import json
import time
import logging
import threading
import requests
from urllib.parse import urlparse, parse_qs, unquote
from concurrent.futures import ThreadPoolExecutor, as_completed

# Подтягиваем конфигурацию проекта
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import config
import internal_config
from migration_utils import same_epithet_base, has_valid_meta

# --- ПУТИ И НАСТРОЙКИ ---
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

INPUT_CSV = os.path.join(BASE_DIR, internal_config.TARGET_PAGES_CSV)
OUTPUT_FILE = os.path.join(BASE_DIR, internal_config.WIKI_FAUNA_RAW_CSV)
CLASSIFICATION_FILE = os.path.join(BASE_DIR, internal_config.WIKI_TAXONOMY_TREE_CSV)
GEO_REF_CSV = os.path.join(BASE_DIR, internal_config.GEOCHRONOLOGY_REF_CSV)

MIGRATIONS_FILE = os.path.join(BASE_DIR, internal_config.MIGRATIONS_FILE)

LOG_FILE = os.path.join(internal_config.MODE_LOGS_DIR, "parse_wiki_details.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

BUFFER_LOGS = True

data_lock = threading.Lock()
log_lock = threading.Lock()

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    datefmt='%Y-%m-%d %H:%M:%S',
    filename=LOG_FILE,
    filemode='w',
    encoding='utf-8'
)

BASE_WIKI_URL = internal_config.BASE_WIKI_URL
API_URL = f"{BASE_WIKI_URL}/w/api.php"
HEADERS = {
    'User-Agent': f'PrehistoricFaunaLibrary/2.0 ({internal_config.USER_AGENT_CONTACT})'
}

USE_PARALLEL = internal_config.USE_PARALLEL
MAX_WORKERS = internal_config.MAX_WORKERS
WIKI_TIMEOUT = 20
MISSING_VAL = "-"

PBDB_API_URL = internal_config.PBDB_API_URL.rstrip("/")
PBDB_TIMEOUT = 20
PBDB_MAX_ATTEMPTS = 3
PBDB_HEADERS = {
    'User-Agent': f'PrehistoricFaunaLibrary/2.0 ({internal_config.USER_AGENT_CONTACT})',
    'Accept': 'application/json',
}
_pbdb_taxon_cache = {}
_pbdb_cache_lock = threading.Lock()

MAX_API_ATTEMPTS = 6
WIKI_UNAVAILABLE_AFTER = 5
MIN_API_INTERVAL = 0.1
TAXONOMY_MIN_INTERVAL = 0.25
MAX_API_INTERVAL = 0.3
PAGE_BATCH_SIZE = 50
PREFETCH_WORKERS = min(8, MAX_WORKERS) if USE_PARALLEL and MAX_WORKERS > 1 else 1
TAXONOMY_PREFIX = "Template:Taxonomy/"
TAXOBOX_TEMPLATES = ("Automatic taxobox", "Speciesbox", "Species box")
RANGE_TEMPLATES = {"fossil range", "fossilrange", "geological range", "period fossil range"}
LIST_TEMPLATES = {"collapsible list", "species list", "plainlist", "ubl", "unbulleted list", "hlist"}
DROP_TEMPLATES = {"efn", "refn", "notelist", "citation needed", "cn", "r", "ref", "sfn", "sfnp", "harv", "harvnb", "harvp"}

total_bytes_downloaded = 0
last_api_request = 0.0
api_interval = MIN_API_INTERVAL
successes_since_limit = 0
rate_limit_events = 0
api_lock = threading.Lock()
site_state_lock = threading.Lock()
site_failure_count = 0
site_unavailable_reason = None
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


class WikiUnavailableError(RuntimeError):
    pass


def _check_wiki_available():
    with site_state_lock:
        if site_unavailable_reason:
            raise WikiUnavailableError(site_unavailable_reason)


def _mark_wiki_reachable():
    global site_failure_count
    with site_state_lock:
        if not site_unavailable_reason:
            site_failure_count = 0


def _mark_wiki_failure(context, reason):
    global site_failure_count, site_unavailable_reason
    with site_state_lock:
        if site_unavailable_reason:
            raise WikiUnavailableError(site_unavailable_reason)
        site_failure_count += 1
        if site_failure_count >= WIKI_UNAVAILABLE_AFTER:
            site_unavailable_reason = (
                f"Wikipedia is not responding after {site_failure_count} consecutive failed attempts "
                f"(last error: {context}: {reason}). Try again later."
            )
            raise WikiUnavailableError(site_unavailable_reason)


COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
REF_RE = re.compile(r"<ref\b[^>]*/\s*>|<ref\b[^>]*>.*?</ref\s*>", re.I | re.S)
EXTINCT_TEMPLATE_RE = re.compile(r"\{\{\s*extinct\b[^{}]*\}\}", re.I)
EMPHASIS_RE = re.compile(r"'''''(.*?)'''''|'''(.*?)'''|''(.*?)''", re.S)


# ========================================================================
# [0] WIKITEXT HELPERS
# ========================================================================

def strip_noise(text):
    """Убирает HTML-комментарии и ссылки <ref> из викитекста."""
    if not text:
        return ""
    text = COMMENT_RE.sub("", str(text))
    while True:
        new_text = REF_RE.sub("", text)
        if new_text == text:
            return new_text
        text = new_text


def has_extinct_template(text):
    """Проверяет наличие маркера вымирания {{extinct}} в викитексте."""
    if not text:
        return False
    return bool(EXTINCT_TEMPLATE_RE.search(strip_noise(text)))


def find_balanced_template_end(text, start):
    """Возвращает индекс сразу после закрывающих }} шаблона."""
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
    """Делит строку по разделителю, игнорируя вложенные {{...}} и [[...]]."""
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


def extract_taxobox(wikitext):
    """Находит и вырезает {{Automatic taxobox ...}}, {{Speciesbox ...}} или {{Species box ...}}."""
    cleaned = strip_noise(wikitext)
    matches = []
    for name in TAXOBOX_TEMPLATES:
        name_pattern = r"[\s_]+".join(re.escape(part) for part in name.split())
        m = re.search(r"\{\{\s*" + name_pattern + r"\s*(?=\||\}\})", cleaned, re.I)
        if m:
            matches.append((m.start(), name))
    if not matches:
        return None, None
    matches.sort(key=lambda item: (item[0], 0 if item[1].lower() == "automatic taxobox" else 1))
    pos, name = matches[0]
    end = find_balanced_template_end(cleaned, pos)
    if end == -1:
        return name, None
    return name, cleaned[pos:end]


def parse_taxobox_params(taxobox_wikitext):
    inner = taxobox_wikitext[2:-2]
    parts = split_top_level(inner, "|")
    named, _ = parse_template_args(parts[1:])
    return named


def parse_taxonomy_template(content):
    cleaned = strip_noise(content)
    match = re.search(r"\{\{\s*Don['’]?t edit this line", cleaned, re.I)
    if not match:
        match = re.search(r"\{\{", cleaned)
    if not match:
        return {}
    end = find_balanced_template_end(cleaned, match.start())
    if end == -1:
        return {}
    raw = cleaned[match.start():end]
    parts = split_top_level(raw[2:-2], "|")
    named, _ = parse_template_args(parts[1:])
    return {key.strip().lower().replace(" ", "_"): value.strip() for key, value in named.items()}


def is_ma_number(value):
    compact = re.sub(r"\s+", "", value)
    return bool(re.fullmatch(r"[~≈]?\d+(?:\.\d+)?\??", compact))


def render_range_template(name, positional):
    values = [wikitext_to_text(value).strip() for value in positional]
    if name == "period fossil range":
        return (values[0] + " ") if values else ""
    if not values:
        return ""
    first = values[0]
    second = values[1] if len(values) > 1 else ""
    if is_ma_number(first) or (second and is_ma_number(second)):
        if second and is_ma_number(second):
            if first == second:
                return f"{first} Ma "
            return f"{first}–{second} Ma "
        return f"{first} Ma "
    if second and second != first:
        return f"{first}–{second} "
    return first + " "


def render_link(inner):
    inner = inner.strip()
    if "|" in inner:
        target, label = inner.split("|", 1)
    else:
        target, label = inner, inner
    if target.strip().lower().startswith(("file:", "image:", "category:")):
        return ""
    if target.strip().startswith("#") and label == target:
        label = target.lstrip("#")
    return wikitext_to_text(label.replace("_", " "))


def render_template(raw_template):
    inner = raw_template[2:-2]
    parts = split_top_level(inner, "|")
    if not parts:
        return ""
    name = re.sub(r"\s+", " ", parts[0].strip().replace("_", " ")).lower()
    named_raw, positional = parse_template_args(parts[1:])
    named = {key.lower(): value for key, value in named_raw.items()}

    if name == "extinct":
        return "†"
    if name == "small":
        return wikitext_to_text(positional[0]) if positional else ""
    if name in ("nowrap", "nobr", "no break"):
        return wikitext_to_text(positional[0]) if positional else ""
    if name.startswith("lang"):
        if name == "lang" and len(positional) >= 2:
            return wikitext_to_text(positional[-1])
        return wikitext_to_text(positional[0]) if positional else ""
    if name == "abbr":
        return wikitext_to_text(positional[0]) if positional else ""
    if name in RANGE_TEMPLATES:
        return render_range_template(name, positional)
    if name in DROP_TEMPLATES:
        return ""
    if positional:
        return wikitext_to_text(positional[0])
    if "text" in named:
        return wikitext_to_text(named["text"])
    return ""


def wikitext_to_text(text):
    """Преобразует викитекст в чистый текст без промежуточного HTML."""
    if not text:
        return ""
    text = strip_noise(text)
    output = []
    i = 0
    while i < len(text):
        if text.startswith("{{", i):
            end = find_balanced_template_end(text, i)
            if end == -1:
                output.append(text[i:])
                break
            output.append(render_template(text[i:end]))
            i = end
            continue
        if text.startswith("[[", i):
            end = text.find("]]", i + 2)
            if end == -1:
                output.append(text[i:])
                break
            output.append(render_link(text[i + 2:end]))
            i = end + 2
            continue
        output.append(text[i])
        i += 1

    result = "".join(output)
    result = re.sub(r"'''''(.*?)'''''", r"\1", result, flags=re.S)
    result = re.sub(r"'''(.*?)'''", r"\1", result, flags=re.S)
    result = re.sub(r"''(.*?)''", r"\1", result, flags=re.S)
    result = re.sub(r"<br\s*/?>", " ", result, flags=re.I)
    result = re.sub(r"<[^>]+>", "", result)
    result = html.unescape(result)
    return re.sub(r"\s+", " ", result).strip()


def strip_metadata_blocks(text):
    """Убирает блоки <small>, {{small|...}} и мелкий шрифт перед поиском курсива."""
    text = re.sub(r"<small\b[^>]*>.*?</small\s*>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<span\b[^>]*font-size[^>]*>.*?</span\s*>", " ", text, flags=re.I | re.S)
    while True:
        match = re.search(r"\{\{\s*small\s*\|", text, re.I)
        if not match:
            return text
        end = find_balanced_template_end(text, match.start())
        if end == -1:
            return text
        text = text[:match.start()] + " " + text[end:]


def extract_italic_names(wikitext):
    """Возвращает тексты курсивных фрагментов викитекста без метаданных."""
    if not wikitext:
        return []
    cleaned = strip_metadata_blocks(strip_noise(wikitext))
    tokens = []
    for match in EMPHASIS_RE.finditer(cleaned):
        if match.group(1) is not None:
            content = match.group(1)
        elif match.group(2) is not None:
            continue
        else:
            content = match.group(3)
        token = wikitext_to_text(content).replace("†", "").replace("?", "").strip()
        if any(ch.isalpha() for ch in token):
            tokens.append(token)
    return tokens


def remove_emphasis_wikitext(text):
    if not text:
        return ""
    text = re.sub(r"'''''(.*?)'''''", " ", text, flags=re.S)
    text = re.sub(r"'''(.*?)'''", " ", text, flags=re.S)
    text = re.sub(r"''(.*?)''", " ", text, flags=re.S)
    return text


def extract_small_wikitext(text):
    """Возвращает содержимое первого <small> или {{small|...}}."""
    text = strip_noise(text)
    match = re.search(r"<small\b[^>]*>(.*?)</small\s*>", text, flags=re.I | re.S)
    if match:
        return match.group(1)
    match = re.search(r"\{\{\s*small\s*\|", text, re.I)
    if match:
        end = find_balanced_template_end(text, match.start())
        if end != -1:
            raw = text[match.start():end]
            parts = split_top_level(raw[2:-2], "|")
            named, positional = parse_template_args(parts[1:])
            if positional:
                return positional[0]
            if "1" in named:
                return named["1"]
    return None


def extract_plain_species_name(wikitext):
    if "''" not in (wikitext or ""):
        return []
    cleaned = strip_metadata_blocks(strip_noise(wikitext or ""))
    plain = wikitext_to_text(cleaned)
    plain = plain.replace("'", "").replace("’", "")
    plain = re.sub(r"[†?]", " ", plain)
    plain = re.sub(r"\s+", " ", plain).strip()
    match = re.match(r"([A-Z][A-Za-z-]*\.?)\s+([a-z][a-z-]+)\b", plain)
    return [match.group(0)] if match else []


def extract_synonym_authority(synonyms_wikitext, species_epithet):
    if not synonyms_wikitext or not species_epithet:
        return ""
    epithet = species_epithet.lower()
    for line in str(synonyms_wikitext).splitlines():
        if epithet not in line.lower():
            continue
        small = extract_small_wikitext(line)
        if small and re.search(r'\b\d{4}[a-z]?\b', small):
            return small
    return ""


def determine_article_status(wikitext):
    _, taxobox = extract_taxobox(wikitext or "")
    body = wikitext.replace(taxobox, "", 1) if taxobox else (wikitext or "")
    lead = body.split("\n==", 1)[0]
    lead = wikitext_to_text(lead)
    if re.search(r'\b(?:nomen dubium|dubious species|doubtful species|species inquirenda)\b', lead, re.I):
        return "dubium"
    return None


def split_subdivision_items(subdivision):
    text = (subdivision or "").strip()
    if not text:
        return []
    chunks = text.splitlines()
    if text.startswith("{{"):
        end = find_balanced_template_end(text, 0)
        if end == len(text):
            parts = split_top_level(text[2:-2], "|")
            name = re.sub(r"\s+", " ", parts[0].strip().replace("_", " ")).lower() if parts else ""
            if name in LIST_TEMPLATES:
                _, positional = parse_template_args(parts[1:])
                if positional:
                    chunks = []
                    idx = 0
                    while idx < len(positional):
                        item = str(positional[idx])
                        if (
                            name == "species list"
                            and idx + 1 < len(positional)
                            and "''" in item
                            and "''" not in str(positional[idx + 1])
                        ):
                            item = f"{item} {positional[idx + 1]}"
                            idx += 1
                        chunks.extend(item.splitlines())
                        idx += 1
    entries = []
    for chunk in chunks:
        line = re.sub(r"^\s*[*#:]+\s*", "", chunk).strip()
        if line:
            entries.append(line)
    return entries


def clean_text(raw_text):
    """Очищает строку от пометок вымирания, кавычек и лишних скобок."""
    if not raw_text:
        return ""
    text = re.sub(r'[†\?\"“”\(\)\[\]]', '', raw_text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip(" ,.:;")


def clean_param(text):
    plain = wikitext_to_text(text or "")
    plain = re.sub(r"[†?]", "", plain)
    return re.sub(r"\s+", " ", plain).strip(" ,.;:")


# ========================================================================
# [1] ИЗВЛЕЧЕНИЕ ГЕОХРОНОЛОГИИ
# ========================================================================

class TemporalRangeExtractor:
    """
    Автономный экстрактор датировок и ярусов:
    - Загружает канонические ярусы и эпохи из sources/geochronology_ref.csv.
    - Маскирует скобки и раскрывает связки (Mid-Late).
    - Корректно понимает даты со знаками вопроса (~145? Ma).
    """
    def __init__(self, geo_csv_path):
        self.stages_dict, self.epochs_dict = self._load_ics_hierarchy(geo_csv_path)

    def _load_ics_hierarchy(self, csv_path):
        stages = set()
        epochs_and_periods = set()

        if not os.path.exists(csv_path):
            return stages, epochs_and_periods

        with open(csv_path, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f, delimiter=';')
            for row in reader:
                p = row.get('period', '').strip()
                ep = row.get('epoch', '').strip()
                st = row.get('stage', '').strip()

                if st and st not in ["-", "Late", "Early", "Middle", "Upper", "Lower"]:
                    stages.add(st)

                if p and p != "-":
                    epochs_and_periods.add(p)
                    for mod in ["Early", "Middle", "Late"]:
                        epochs_and_periods.add(f"{mod} {p}")

                if ep and ep not in ["-", "Late", "Early", "Middle", "Upper", "Lower"]:
                    epochs_and_periods.add(ep)
                    for mod in ["Early", "Middle", "Late"]:
                        epochs_and_periods.add(f"{mod} {ep}")

        epochs_and_periods.update(["Recent", "Present", "Holocene", "Extant", "Ediacaran", "Precambrian"])
        return stages, epochs_and_periods

    def _clean_typography(self, text):
        text = re.sub(r'\s+([,.:;\)\?])', r'\1', text)
        text = re.sub(r'\(\s+', '(', text)
        text = re.sub(r'\s+', ' ', text)
        return text.strip(" ,.;:~-–—")

    def _expand_shorthand_ranges(self, text):
        text = re.sub(r'\bMid\b', 'Middle', text, flags=re.IGNORECASE)
        pattern = r'\b(Early|Middle|Late|Upper|Lower)\s*(?:to|[-–—])\s*(Early|Middle|Late|Upper|Lower)\s+([A-Za-z]+)\b'

        def repl(m):
            return f"{m.group(1)} {m.group(3)} - {m.group(2)} {m.group(3)}"

        return re.sub(pattern, repl, text, flags=re.IGNORECASE)

    def _extract_stages_from_text(self, text_segment):
        found = []
        sorted_stages = sorted(list(self.stages_dict), key=len, reverse=True)
        matches_with_pos = []
        for st in sorted_stages:
            pattern = r'\b' + re.escape(st) + r'\b'
            for m in re.finditer(pattern, text_segment, re.IGNORECASE):
                matches_with_pos.append((m.start(), st))

        matches_with_pos.sort(key=lambda x: x[0])
        for _, st in matches_with_pos:
            if st not in found:
                found.append(st)

        if len(found) >= 2:
            return f"{found[0]}-{found[-1]}"
        elif len(found) == 1:
            return found[0]
        return None

    def _resolve_single_time_unit(self, text_part):
        if ',' in text_part:
            sub_parts = [p.strip() for p in text_part.split(',') if p.strip()]
            for sp in reversed(sub_parts):
                st = self._extract_stages_from_text(sp)
                if st:
                    return st
            for sp in sub_parts:
                ep = self._resolve_single_time_unit(sp)
                if ep and ep != sp:
                    return ep

        st_res = self._extract_stages_from_text(text_part)
        if st_res:
            return st_res

        sorted_epochs = sorted(list(self.epochs_dict), key=len, reverse=True)
        for ep in sorted_epochs:
            if re.search(r'\b' + re.escape(ep) + r'\b', text_part, re.IGNORECASE):
                return ep

        return text_part.strip(' ,()~-–—')

    def extract(self, wikitext):
        """Извлекает age и stage из викитекста поля fossil_range."""
        if not wikitext:
            return MISSING_VAL, MISSING_VAL

        raw_text = wikitext_to_text(wikitext)
        if "Temporal range:" in raw_text:
            raw_text = raw_text.split("Temporal range:")[-1].strip()
        else:
            raw_text = raw_text.replace("Temporal range", "").strip()

        clean_text_value = self._clean_typography(raw_text)

        # [!] Всегда отсекаем сомнительные ярусы (possible)
        if 'possible' in clean_text_value.lower():
            clean_text_value = self._clean_typography(
                re.split(r'possible', clean_text_value, flags=re.IGNORECASE)[0].strip(' ,()~-–—')
            )

        # 1. Извлечение цифр (Ma) с ГРАНИЦЕЙ СЛОВА \bMa\b
        age_val = MISSING_VAL
        ma_match = re.search(
            r'([~≈]?\s*\d+\.?\d*\s*\??)\s*(?:to|[–\-\—])?\s*([~≈]?\s*\d*\.?\d*\s*\??)\s*\bMa\b',
            clean_text_value,
            re.IGNORECASE,
        )
        if ma_match:
            g1, g2 = ma_match.group(1).strip(), ma_match.group(2).strip()
            g1 = re.sub(r'([~≈])\s+', r'\1', g1).replace('?', '').strip()
            g2 = re.sub(r'([~≈])\s+', r'\1', g2).replace('?', '').strip()
            age_val = f'{g1}–{g2}' if g2 else f'{g1}'

        # 2. Вырезаем блок Ma ТОЛЬКО если это отдельное слово \bMa\b (защита слова Maastrichtian!)
        text_no_digits = re.sub(
            r'(?:[~≈]\s*)?[\d\.,]+\s*\??\s*(?:to|[–\-\—])?\s*[~≈]?\s*[\d\.,]*\s*\??\s*\bMa\b',
            '',
            clean_text_value,
            flags=re.IGNORECASE,
        )
        text_no_digits = re.sub(
            r'\b(?:circa|c\.|ca\.|approx\.?)\b',
            '',
            text_no_digits,
            flags=re.IGNORECASE,
        )
        text_no_digits = re.sub(r'[~≈]', '', text_no_digits)
        text_no_digits = self._expand_shorthand_ranges(
            self._clean_typography(text_no_digits)
        )

        # 3. Правило диапазона в скобках
        paren_matches = re.findall(r'\((.*?)\)', text_no_digits)
        for p_content in paren_matches:
            stages_in_paren = self._extract_stages_from_text(p_content)
            if stages_in_paren and '-' in stages_in_paren:
                return age_val, stages_in_paren

        # 4. Маскирование скобок
        parens_tokens = {}

        def mask_paren(match):
            tok = f'__PAREN_TOKEN_{len(parens_tokens)}__'
            parens_tokens[tok] = match.group(0)
            return f' {tok} '

        masked_text = self._clean_typography(
            re.sub(r'\(.*?\)', mask_paren, text_no_digits)
        )
        range_parts = [
            p.strip()
            for p in re.split(
                r'\s+to\s+|\s*[–—]\s*|\s+-\s+', masked_text, flags=re.IGNORECASE
            )
            if p.strip()
        ]

        restored_parts = []
        for p in range_parts:
            for tok, original in parens_tokens.items():
                p = p.replace(tok, original)
            restored_parts.append(self._clean_typography(p))

        # 5. Резолвинг фрагментов
        resolved_units = []
        for part in restored_parts:
            paren_match = re.search(r'\((.*?)\)', part)
            if paren_match:
                paren_text = paren_match.group(1).strip()
                st_p = self._extract_stages_from_text(paren_text)
                if st_p:
                    resolved_units.append(st_p)
                    continue
                ep_p = self._resolve_single_time_unit(paren_text)
                if (
                    ep_p
                    and ep_p != paren_text
                    and (ep_p in self.epochs_dict or ep_p in self.stages_dict)
                ):
                    resolved_units.append(ep_p)
                    continue

            unit = self._resolve_single_time_unit(part)
            if unit:
                resolved_units.append(unit)

        # 6. Финальная сборка
        if len(resolved_units) >= 2 and resolved_units[0] != resolved_units[-1]:
            final_stage = f'{resolved_units[0]}-{resolved_units[-1]}'
        elif len(resolved_units) >= 1:
            final_stage = resolved_units[0]
        else:
            final_stage = MISSING_VAL

        return age_val, final_stage


# ========================================================================
# [2] УПРАВЛЕНИЕ ТАКСОНОМИЕЙ
# ========================================================================

def taxon_name_from_title(title):
    name = title.split(TAXONOMY_PREFIX, 1)[-1] if TAXONOMY_PREFIX in title else title
    name = name.replace("†", "")
    name = re.sub(r"\s*\([^()]*\)", "", name)
    return name.strip(" .")


class TaxonomyEngine:
    """
    Движок филогенетической классификации по Template:Taxonomy через MediaWiki API.
    """
    def __init__(self, start_node):
        self.start_node = start_node.lower().strip()
        self.taxon_cache = {}
        self.lock = threading.Lock()
        self.fetch_lock = threading.Lock()
        self.templates = {}
        self.template_index = {}
        self.genus_extinct = {}
        self.missing_templates = set()

    def _missing_key(self, title):
        title = (title or "").strip()
        if title.startswith(TAXONOMY_PREFIX):
            title = title[len(TAXONOMY_PREFIX):]
        return title.lower()

    def mark_missing(self, title):
        if title:
            self.missing_templates.add(self._missing_key(title))

    def _register_template(self, title, content):
        if not title or not content:
            return
        meta = parse_taxonomy_template(content)
        title = title.strip()
        if not meta:
            self.mark_missing(title)
            return
        self.templates[title] = meta
        suffix = title.split(TAXONOMY_PREFIX, 1)[-1] if TAXONOMY_PREFIX in title else title
        self.template_index[suffix.lower()] = title

    def _ensure_templates(self, titles, session):
        missing = []
        for title in titles or []:
            title = (title or "").strip()
            if not title.startswith(TAXONOMY_PREFIX):
                continue
            if self._missing_key(title) in self.missing_templates:
                continue
            if title not in self.templates and title not in missing:
                missing.append(title)
        for start in range(0, len(missing), 50):
            batch = missing[start:start + 50]
            contents = fetch_templates_wikitexts(session, batch, context="taxonomy")
            if not contents:
                for title in batch:
                    self.mark_missing(title)
            for title, content in contents.items():
                self._register_template(title, content)

    def _find_template_title(self, name):
        name = (name or "").strip()
        if not name:
            return None
        direct = name if name.startswith(TAXONOMY_PREFIX) else f"{TAXONOMY_PREFIX}{name}"
        if direct in self.templates:
            return direct
        suffix = name[len(TAXONOMY_PREFIX):] if name.startswith(TAXONOMY_PREFIX) else name
        return self.template_index.get(suffix.lower())

    def _ensure_single_template(self, name, session):
        title = self._find_template_title(name)
        if title:
            return title
        name = (name or "").strip()
        if not name:
            return None
        if self._missing_key(name) in self.missing_templates:
            return None
        full_title = name if name.startswith(TAXONOMY_PREFIX) else f"{TAXONOMY_PREFIX}{name}"
        contents = fetch_templates_wikitexts(session, [full_title], context="taxonomy")
        if not contents:
            self.mark_missing(full_title)
            return None
        for fetched_title, content in contents.items():
            self._register_template(fetched_title, content)
        found = self._find_template_title(name)
        if not found:
            self.mark_missing(full_title)
        return found

    def _resolve_parent_title(self, parent, session):
        parent = (parent or "").strip()
        if not parent:
            return None
        name = parent[len(TAXONOMY_PREFIX):] if parent.startswith(TAXONOMY_PREFIX) else parent
        if "/" in name:
            title = self._find_template_title(name) or self._ensure_single_template(name, session)
            meta = self.templates.get(title or "", {})
            same_as = meta.get("same_as") or meta.get("same as")
            if same_as:
                return self._find_template_title(same_as.strip()) or self._ensure_single_template(same_as.strip(), session)
            parent_name = str(meta.get("parent", "")).strip()
            if parent_name:
                return self._resolve_parent_title(parent_name, session)
            canonical = name.split("/", 1)[0]
            return self._find_template_title(canonical) or self._ensure_single_template(canonical, session)
        return self._find_template_title(name) or self._ensure_single_template(name, session)

    def fetch_lineage(self, genus_name, session, template_titles=None):
        """Возвращает ветку предков от TAXONOMY_START_NODE до рода."""
        with self.fetch_lock:
            self._ensure_templates(template_titles, session)
            genus_title = self._find_template_title(genus_name) or self._ensure_single_template(genus_name, session)
            reference = genus_title or f"{TAXONOMY_PREFIX}{genus_name}"
            if not genus_title:
                return None, reference

            chain_titles = []
            visited = set()
            current = genus_title
            extinct = False
            while current and current not in visited:
                visited.add(current)
                meta = self.templates.get(current)
                if meta is None:
                    contents = fetch_templates_wikitexts(session, [current], context="taxonomy")
                    for title, content in contents.items():
                        self._register_template(title, content)
                    meta = self.templates.get(current)
                    if meta is None:
                        if not chain_titles:
                            return None, reference
                        break

                same_as = meta.get("same_as") or meta.get("same as")
                if same_as:
                    next_title = self._find_template_title(same_as.strip()) or self._ensure_single_template(same_as.strip(), session)
                    if not next_title:
                        return None, reference
                    current = next_title
                    continue

                if not chain_titles:
                    extinct = str(meta.get("extinct", "")).strip().lower() in ("yes", "true", "1")
                chain_titles.append(current)

                parent = str(meta.get("parent", "")).strip()
                if not parent:
                    break
                next_title = self._resolve_parent_title(parent, session)
                if not next_title:
                    break
                current = next_title

            if not chain_titles:
                return None, reference

            nodes = []
            for title in reversed(chain_titles):
                meta = self.templates.get(title, {})
                nodes.append((taxon_name_from_title(title), str(meta.get("rank", "")).lower()))

            start_index = next(
                (idx for idx, (name, _) in enumerate(nodes) if name.lower() == self.start_node),
                None,
            )
            self.genus_extinct[genus_name.lower()] = extinct
            if start_index is None:
                return [], reference

            lineage = []
            for name, rank in nodes[start_index:]:
                if "genus" in rank or name.lower() == genus_name.lower():
                    break
                if "incertae" in name.lower():
                    continue
                lineage.append(name)
            return lineage, reference

    def is_genus_extinct(self, genus_name):
        return self.genus_extinct.get((genus_name or "").lower(), False)

    def resolve(self, genus, clade, session, audit_buffer, reports, lineage=None, taxo_url=None):
        """Проверяет принадлежность рода к дереву предков и регистрирует ветку."""
        if lineage is None:
            lineage, taxo_url = self.fetch_lineage(genus, session)
        if lineage is None:
            logging.error(f"{genus}: ERROR (Could not fetch tree from {taxo_url})")
            with data_lock:
                reports['taxonomy_errors'].append(f"{genus}: could not fetch tree")
            return clade

        if clade == MISSING_VAL or not clade:
            clade = lineage[-1] if lineage else MISSING_VAL
        if clade == MISSING_VAL:
            logging.error(f"{genus}: [TAXONOMY] REJECTED (No clade/family in infobox)")
            with data_lock:
                reports['out_of_class'].append(f"{genus} (No classification data)")
            return None

        is_incertae = "incertae" in clade.lower()

        if len(lineage) == 0:
            start_cap = self.start_node.capitalize()
            logging.error(f"{genus}: ERROR (Taxonomy out of scope: {start_cap} not found)")
            with data_lock:
                reports['out_of_class'].append(f"{genus} (Out of scope)")
            return None

        if is_incertae:
            for node in reversed(lineage):
                if "incertae" not in node.lower():
                    audit_buffer.append(f"{genus}: [TAXONOMY] 'incertae sedis' replaced by parent clade: '{node}'")
                    clade = node
                    break

        with self.lock:
            current_path = []
            for node in lineage:
                current_path.append(node)
                if node not in self.taxon_cache:
                    self.taxon_cache[node] = {'source': genus, 'path': list(current_path)}
            if clade not in self.taxon_cache:
                self.taxon_cache[clade] = {'source': genus, 'path': lineage}

        return clade

    def export_tree(self, filepath):
        """Сохраняет чистовое дерево классификации в CSV."""
        try:
            os.makedirs(os.path.dirname(filepath), exist_ok=True)
            with open(filepath, 'w', newline='', encoding='utf-8-sig') as f:
                with self.lock:
                    if not self.taxon_cache:
                        return
                    max_depth = max(len(v['path']) for v in self.taxon_cache.values())
                    headers = ["Lowest Unit", "Source Genus"] + [f"Level {i + 1}" for i in range(max_depth)]
                    writer = csv.writer(f, delimiter=';')
                    writer.writerow(headers)
                    for unit, data in sorted(self.taxon_cache.items()):
                        writer.writerow([unit, data['source']] + data['path'])
            logging.info(f"Taxonomic tree saved to: {os.path.abspath(filepath)}")
            if not config.BRIEF_CONSOLE:
                print(f"Taxonomic tree saved to: {os.path.abspath(filepath)}")
        except Exception as e:
            logging.error(f"Could not save taxonomic tree: {e}")


# ========================================================================
# [3] MEDIAWIKI API
# ========================================================================

def title_from_url(page_url, fallback):
    parsed = urlparse(page_url or "")
    if "/wiki/" in parsed.path:
        title = unquote(parsed.path.split("/wiki/", 1)[1])
        return title.replace("_", " ").strip() or fallback
    query = parse_qs(parsed.query)
    if query.get("title"):
        return query["title"][0]
    return fallback


def _register_rate_limit(attempt, response=None):
    global last_api_request, api_interval, successes_since_limit, rate_limit_events
    wait = None
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after and str(retry_after).strip().isdigit():
            wait = max(1, min(int(retry_after), 10))
    if wait is None:
        wait = min(5, attempt)
    with api_lock:
        now = time.monotonic()
        api_interval = min(MAX_API_INTERVAL, max(api_interval, MIN_API_INTERVAL) + 0.05)
        last_api_request = max(last_api_request, now + wait)
        successes_since_limit = 0
        rate_limit_events += 1
    return wait


def _register_success():
    global api_interval, successes_since_limit
    with api_lock:
        successes_since_limit += 1
        if successes_since_limit >= 20 and api_interval > MIN_API_INTERVAL:
            api_interval = max(MIN_API_INTERVAL, api_interval - 0.01)
            successes_since_limit = 0


def api_get(session, params, context=None):
    global last_api_request, total_bytes_downloaded
    request_params = dict(params)
    request_params.setdefault("format", "json")
    request_params.setdefault("formatversion", "2")
    label = context or "API"
    last_reason = "unknown"

    for attempt in range(1, MAX_API_ATTEMPTS + 1):
        _check_wiki_available()
        try:
            with api_lock:
                min_interval = TAXONOMY_MIN_INTERVAL if label.startswith("taxonomy") else MIN_API_INTERVAL
                interval = max(min_interval, api_interval)
                wait = interval - (time.monotonic() - last_api_request)
                if wait > 0:
                    time.sleep(wait)
                last_api_request = time.monotonic()
            response = session.get(API_URL, params=request_params, timeout=WIKI_TIMEOUT)
            with data_lock:
                total_bytes_downloaded += len(response.content)

            if response.status_code == 429:
                _mark_wiki_reachable()
                wait = _register_rate_limit(attempt, response)
                last_reason = "HTTP 429 (rate limited)"
                logging.warning(
                    f"{label}: HTTP 429 (attempt {attempt}/{MAX_API_ATTEMPTS}), "
                    f"backing off {wait}s"
                )
                continue
            if response.status_code >= 500:
                last_reason = f"HTTP {response.status_code}"
                wait = min(30, 3 * attempt)
                logging.warning(f"{label}: HTTP {response.status_code} (attempt {attempt}/{MAX_API_ATTEMPTS}), waiting {wait}s")
                _mark_wiki_failure(label, last_reason)
                if attempt < MAX_API_ATTEMPTS:
                    time.sleep(wait)
                continue
            if response.status_code != 200:
                last_reason = f"HTTP {response.status_code}"
                logging.warning(f"{label}: HTTP {response.status_code}")
                _mark_wiki_failure(label, last_reason)
                return None, last_reason
            try:
                data = response.json()
            except ValueError:
                last_reason = "invalid JSON response"
                logging.warning(f"{label}: invalid JSON response")
                _mark_wiki_failure(label, last_reason)
                return None, last_reason
            _mark_wiki_reachable()
            _register_success()
            return data, None
        except WikiUnavailableError:
            raise
        except Exception as e:
            last_reason = f"{type(e).__name__}: {e}"
            logging.warning(f"{label}: API error (attempt {attempt}/{MAX_API_ATTEMPTS}): {last_reason}")
            _mark_wiki_failure(label, last_reason)
            if attempt < MAX_API_ATTEMPTS:
                time.sleep(min(15, 2 * attempt))
    return None, last_reason


def fetch_templates_wikitexts(session, titles, context="taxonomy"):
    result = {}
    unique_titles = []
    for title in titles:
        if title and title not in unique_titles:
            unique_titles.append(title)
    for start in range(0, len(unique_titles), 50):
        batch = unique_titles[start:start + 50]
        data, error = api_get(session, {
            "action": "query",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "titles": "|".join(batch),
            "redirects": "1",
        }, context=context)
        if error or not data:
            logging.error(f"{context}: failed to fetch taxonomy templates: {error}")
            continue
        if "error" in data:
            logging.error(f"{context}: API error fetching taxonomy templates: {data['error'].get('info', data['error'])}")
            continue
        for page in data.get("query", {}).get("pages", []):
            if page.get("missing"):
                continue
            revisions = page.get("revisions") or []
            if not revisions:
                continue
            content = revisions[0].get("slots", {}).get("main", {}).get("content", "")
            if content:
                result[page.get("title", "")] = content
    return result


def fetch_page_by_url(taxon_name, page_url, session, reports):
    """Скачивает викитекст страницы таксона и список её шаблонов через MediaWiki API."""
    title = title_from_url(page_url, taxon_name)
    cached = PAGE_CACHE.get(title)
    if cached is not None:
        return cached.get("wikitext"), cached.get("templates", [])
    data, error = api_get(session, {
        "action": "parse",
        "page": title,
        "prop": "wikitext|templates",
        "redirects": "1",
    }, context=taxon_name)
    if error or not data:
        logging.error(f"{taxon_name}: ERROR ({error} at {page_url})")
        with data_lock:
            reports['fetch_errors'].append({"taxon": taxon_name, "url": page_url, "reason": error or "unknown"})
        return None, None
    if "error" in data:
        api_error = data["error"]
        reason = f"API error {api_error.get('code', 'unknown')}: {api_error.get('info', '')}".strip()
        logging.error(f"{taxon_name}: ERROR ({reason} at {page_url})")
        with data_lock:
            reports['fetch_errors'].append({"taxon": taxon_name, "url": page_url, "reason": reason})
        return None, None
    parsed = data.get("parse") or {}
    wikitext = parsed.get("wikitext")
    if not isinstance(wikitext, str):
        logging.error(f"{taxon_name}: ERROR (No infobox found at {page_url})")
        with data_lock:
            reports['no_infobox'].append(f"{taxon_name}: No infobox found")
        return None, None
    templates = [
        item.get("title", "")
        for item in parsed.get("templates", [])
        if isinstance(item, dict) and item.get("title")
    ]
    return wikitext, templates


def _resolve_query_title(title, normalized, redirects):
    current = normalized.get(title, title)
    seen = set()
    while current in redirects and current not in seen:
        seen.add(current)
        current = redirects[current]
    return current


def _fetch_revision_batch(session, titles, context):
    data, error = api_get(session, {
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": "|".join(titles),
        "redirects": "1",
    }, context=context)
    if error or not data:
        logging.warning(f"{context}: failed to prefetch {len(titles)} page(s): {error or 'empty response'}")
        return {title: {"error": error or "empty response"} for title in titles}
    if "error" in data:
        api_error = data["error"]
        reason = f"API error {api_error.get('code', 'unknown')}: {api_error.get('info', '')}".strip()
        logging.warning(f"{context}: failed to prefetch {len(titles)} page(s): {reason}")
        return {title: {"error": reason} for title in titles}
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
    for title in titles:
        resolved = _resolve_query_title(title, normalized, redirects)
        page = pages_by_title.get(resolved)
        if page is None:
            result[title] = {"error": "page not found in API response", "missing": True}
            continue
        if page.get("missing") or page.get("invalid"):
            reason = page.get("invalidreason") or "missing page"
            result[title] = {"error": reason, "missing": True}
            continue
        revisions = page.get("revisions") or []
        content = ((revisions[0].get("slots") or {}).get("main") or {}).get("content") if revisions else None
        if not isinstance(content, str):
            result[title] = {"error": "missing page content", "missing": True}
            continue
        result[title] = {"wikitext": content, "resolved_title": page.get("title") or resolved}
    return result


def _run_batch_jobs(jobs, worker, on_progress=None):
    if not jobs:
        return []
    total = len(jobs)
    if on_progress:
        on_progress(0, total)
    if PREFETCH_WORKERS <= 1 or total == 1:
        results = []
        for done, job in enumerate(jobs, 1):
            results.append(worker(job))
            if on_progress:
                on_progress(done, total)
        return results
    results = [None] * total
    completed = 0
    with ThreadPoolExecutor(max_workers=min(PREFETCH_WORKERS, total)) as executor:
        future_to_index = {executor.submit(worker, job): idx for idx, job in enumerate(jobs)}
        try:
            for future in as_completed(future_to_index):
                results[future_to_index[future]] = future.result()
                completed += 1
                if on_progress:
                    on_progress(completed, total)
        except WikiUnavailableError:
            for future in future_to_index:
                future.cancel()
            raise
    return results


def prefetch_pages(session, target_pages):
    titles = []
    seen = set()
    for item in target_pages:
        title = title_from_url(item.get("url"), item.get("name") or "")
        if title and title not in seen:
            seen.add(title)
            titles.append(title)
    batches = [titles[i:i + PAGE_BATCH_SIZE] for i in range(0, len(titles), PAGE_BATCH_SIZE)]
    if not batches:
        return 0, 0, []

    def worker(job):
        idx, batch = job
        return batch, _fetch_revision_batch(session, batch, f"pages[{idx}/{len(batches)}]")

    def progress(done, total_batches):
        pages_done = min(done * PAGE_BATCH_SIZE, len(titles))
        _console_progress(f"Preloading pages... [{pages_done}/{len(titles)}]")

    results = _run_batch_jobs(list(enumerate(batches, 1)), worker, progress)
    loaded = 0
    failed = []
    for batch, result in results:
        for title in batch:
            entry = result.get(title) or {}
            wikitext = entry.get("wikitext")
            if isinstance(wikitext, str):
                PAGE_CACHE[title] = {"wikitext": wikitext, "templates": []}
                loaded += 1
            else:
                failed.append(f"{title} ({entry.get('error') or 'no content'})")
    return loaded, len(titles), failed


def _taxonomy_title(name):
    name = (name or "").strip()
    if not name:
        return None
    return name if name.startswith(TAXONOMY_PREFIX) else TAXONOMY_PREFIX + name


def _taxonomy_candidates(raw_name):
    raw_name = (raw_name or "").strip()
    if not raw_name:
        return []
    candidates = [_taxonomy_title(raw_name)]
    bare = raw_name[len(TAXONOMY_PREFIX):] if raw_name.startswith(TAXONOMY_PREFIX) else raw_name
    if "/" in bare:
        candidates.append(_taxonomy_title(bare.split("/", 1)[0]))
    return [title for title in candidates if title]


def prefetch_taxonomy_templates(session, target_pages):
    initial_titles = set()
    for item in target_pages:
        title = title_from_url(item.get("url"), item.get("name") or "")
        entry = PAGE_CACHE.get(title) or {}
        wikitext = entry.get("wikitext")
        taxon_name = item.get("name") or title
        true_genus = None
        if isinstance(wikitext, str) and wikitext:
            _, taxobox_wikitext = extract_taxobox(wikitext)
            if taxobox_wikitext:
                params = parse_taxobox_params(taxobox_wikitext)
                _, true_genus, _ = classify_taxobox(params, taxon_name)
        if not true_genus:
            words = (taxon_name or "").strip().split()
            true_genus = words[0] if words else None
        taxonomy_title = _taxonomy_title(true_genus)
        if taxonomy_title:
            initial_titles.add(taxonomy_title)

    pending = set(initial_titles)
    fetched = set()
    missing_titles = set()
    contents = {}
    round_no = 0
    while pending:
        to_fetch = sorted(pending - fetched)
        if not to_fetch:
            break
        fetched.update(to_fetch)
        round_no += 1
        batches = [to_fetch[i:i + PAGE_BATCH_SIZE] for i in range(0, len(to_fetch), PAGE_BATCH_SIZE)]
        base_requested = len(fetched) - len(to_fetch)
        total_requested = len(fetched)

        def worker(job):
            idx, batch = job
            return batch, _fetch_revision_batch(session, batch, f"taxonomy[{round_no}:{idx}/{len(batches)}]")

        def progress(done, total_batches):
            completed = min(base_requested + done * PAGE_BATCH_SIZE, total_requested)
            _console_progress(
                f"Preloading taxonomy... [{completed}/{total_requested} templates]"
            )

        results = _run_batch_jobs(list(enumerate(batches, 1)), worker, progress)
        next_pending = set()
        for batch, result in results:
            for requested_title in batch:
                entry = result.get(requested_title) or {}
                wikitext = entry.get("wikitext")
                if not isinstance(wikitext, str) or not wikitext:
                    if entry.get("missing"):
                        missing_titles.add(requested_title)
                    continue
                resolved_title = entry.get("resolved_title") or requested_title
                contents[resolved_title] = wikitext
                if requested_title != resolved_title:
                    contents[requested_title] = wikitext
                meta = parse_taxonomy_template(wikitext)
                same_as = meta.get("same_as") or meta.get("same as")
                keys = ("same_as", "same as") if same_as else ("parent",)
                for key in keys:
                    for candidate in _taxonomy_candidates(meta.get(key)):
                        if any(ch in candidate for ch in "{}|"):
                            continue
                        if candidate not in fetched:
                            next_pending.add(candidate)
        pending = next_pending

    for title in missing_titles:
        taxonomy_engine.mark_missing(title)
    for title, content in contents.items():
        taxonomy_engine._register_template(title, content)
    return len(contents), len(missing_titles), sorted(missing_titles)


# ==============================================================================
# [4] ИЗВЛЕЧЕНИЕ ВИДОВ, АВТОРОВ И СТАТУСОВ
# ==============================================================================

def fetch_pbdb_species_record(full_name):
    key = clean_text(full_name).lower()
    if not key:
        return None
    with _pbdb_cache_lock:
        if key in _pbdb_taxon_cache:
            return _pbdb_taxon_cache[key]

    record = None
    url = f"{PBDB_API_URL}/taxa/list.json"
    params = {
        "name": full_name,
        "rank": "species",
        "show": "attr,type,app",
        "vocab": "pbdb",
        "limit": 20,
    }
    for attempt in range(1, PBDB_MAX_ATTEMPTS + 1):
        try:
            response = requests.get(
                url, params=params, headers=PBDB_HEADERS, timeout=PBDB_TIMEOUT
            )
            if response.status_code == 200:
                records = (response.json() or {}).get("records") or []
                for item in records:
                    if clean_text(item.get("taxon_name")).lower() == key:
                        record = item
                        break
                if record is None and records:
                    record = records[0]
                break
            if response.status_code in (429, 500, 502, 503, 504):
                logging.warning(
                    f"PBDB lookup for '{full_name}' returned HTTP {response.status_code} "
                    f"(attempt {attempt}/{PBDB_MAX_ATTEMPTS})"
                )
                if attempt < PBDB_MAX_ATTEMPTS:
                    time.sleep(2 * attempt)
                continue
            logging.warning(
                f"PBDB lookup for '{full_name}' failed: HTTP {response.status_code}"
            )
            break
        except Exception as e:
            logging.warning(
                f"PBDB lookup error for '{full_name}' (attempt {attempt}/{PBDB_MAX_ATTEMPTS}): {e}"
            )
            if attempt < PBDB_MAX_ATTEMPTS:
                time.sleep(2 * attempt)

    with _pbdb_cache_lock:
        _pbdb_taxon_cache[key] = record
    return record


class SpeciesDetailsExtractor:
    """Движок извлечения видов, авторов, статусов и научных миграций."""
    def __init__(self, migrations_file_path=None):
        self.migrations_file = migrations_file_path or MIGRATIONS_FILE
        self.lock = threading.Lock()

    def extract_author_and_year(self, metadata_text, current_genus=None, current_species=None):
        """
        Извлекает первоописателя (приоритет цитированию в скобках с годом).
        Год — 4 цифры (поддерживает суффиксы 1998a, 1998b).
        """
        if not metadata_text:
            return MISSING_VAL, MISSING_VAL

        text = str(metadata_text)
        text = re.sub(r'\[.*?\]', '', text)
        text = re.sub(r'\[\s*originally.*?\s*\]', '', text, flags=re.IGNORECASE)
        text = re.sub(r'\(?\s*nomen\s+(?:dubium|nudum|protectum|oblitum)\s*\)?', '', text, flags=re.IGNORECASE)

        paren_blocks = re.findall(r'\(([^()]*)\)', text)
        paren_with_year = [p for p in paren_blocks if re.search(r'\b\d{4}[a-z]?\b', p)]

        if paren_with_year:
            target_text = paren_with_year[0]
        else:
            target_text = re.sub(r'\([^()]*\)', '', text)

        if 'emend' in target_text.lower():
            target_text = re.split(r'\bemend\.?', target_text, flags=re.IGNORECASE)[0]

        years = re.findall(r'\b(\d{4})[a-z]?\b', target_text)
        if not years:
            clean_auth = clean_text(target_text)
            return (clean_auth if len(clean_auth) > 1 else MISSING_VAL), MISSING_VAL

        year = years[0]
        author_raw = re.split(r'\b' + re.escape(year) + r'[a-z]?\b', target_text, maxsplit=1)[0].strip(" ,;()—–-")

        if current_genus:
            author_raw = re.sub(r'\b' + re.escape(current_genus) + r'\b', '', author_raw, flags=re.IGNORECASE)
        if current_species:
            author_raw = re.sub(r'\b' + re.escape(current_species) + r'\b', '', author_raw, flags=re.IGNORECASE)

        author_clean = re.sub(r'[†\?\"“”\[\]\(\)]', '', author_raw).strip(" ,:;—–-")
        author_clean = re.sub(r'\bet\s+al\b\.?', 'et al.', author_clean, flags=re.IGNORECASE)
        if author_clean.lower().endswith("et al"):
            author_clean += "."

        return (author_clean if len(author_clean) > 1 else MISSING_VAL), year

    def determine_status(self, raw_text):
        """Определяет 5 канонических статусов: valid, provisional, synonym, dubium, nudum."""
        text_lower = raw_text.lower()
        if '"' in raw_text or '“' in raw_text or 'nudum' in text_lower:
            return 'nudum'
        if 'dubium' in text_lower or 'dubious' in text_lower:
            return 'dubium'
        if re.search(r'\bsynonyms?\b', text_lower):
            return 'synonym'
        if '?' in raw_text:
            return 'provisional'
        return 'valid'

    def determine_extinction(self, raw_text, genus_is_extant, has_extinct_marker=False):
        """Определяет статус вымирания: 'extant' или 'extinct'."""
        if has_extinct_marker or '†' in raw_text:
            return 'extinct'
        return 'extant' if genus_is_extant else 'extinct'

    def check_migrations(self, name_wikitext, authority_wikitext, sc_genus):
        """
        Проверяет блок Type species:
        если род базионима не совпадает с родом страницы, возвращает кандидата на миграцию.
        """
        if not name_wikitext or not sc_genus or sc_genus == MISSING_VAL:
            return None

        name_tokens = extract_italic_names(name_wikitext)
        if not name_tokens:
            return None

        full_type_name = clean_text(name_tokens[0])
        tokens = [t.strip(" ,.;:()[]") for t in full_type_name.split()]
        tokens = [t for t in tokens if t]
        if len(tokens) < 2:
            return None

        old_genus = tokens[0]
        old_species = next((t.lower() for t in tokens[1:] if t[0].islower()), tokens[-1].lower())

        if old_genus.lower() == sc_genus.lower() or not old_genus[0].isupper():
            return None

        metadata_text = f"{wikitext_to_text(name_wikitext)} {wikitext_to_text(authority_wikitext or '')}"
        author, year = self.extract_author_and_year(metadata_text, old_genus, old_species)
        return {
            "old_full": f"{old_genus} {old_species}",
            "old_species": old_species,
            "new_genus": sc_genus,
            "author": author,
            "year": year,
        }

    def resolve_pbdb_migration_species(self, candidate):
        """Уточняет новый эпитет по PBDB: recombined as с тем же родом и основой эпитета."""
        old_full = clean_text(candidate.get("old_full"))
        new_genus = clean_text(candidate.get("new_genus"))
        old_species = clean_text(candidate.get("old_species")).lower()
        if not old_full or not new_genus or not old_species:
            return None

        record = fetch_pbdb_species_record(old_full)
        if not record:
            return None
        difference = clean_text(record.get("difference")).lower()
        if not difference.startswith("recombined as"):
            return None
        if clean_text(record.get("accepted_rank")).lower() != "species":
            return None
        accepted_parts = clean_text(record.get("accepted_name")).split()
        if len(accepted_parts) != 2:
            return None
        accepted_genus, accepted_species = accepted_parts[0], accepted_parts[1].lower()
        if accepted_genus.lower() != new_genus.lower():
            return None
        if accepted_species == old_species:
            return None
        if not same_epithet_base(old_species, accepted_species):
            return None

        logging.info(
            f"{new_genus}: [MIGRATION_PBDB] {old_full} -> "
            f"{accepted_genus} {accepted_species} ({difference})"
        )
        return accepted_species

    def resolve_migration_species(self, candidate, audit_buffer):
        """Резолвит новый видовой эпитет по PBDB или видам, распарсенным на странице."""
        pbdb_species = self.resolve_pbdb_migration_species(candidate)
        if pbdb_species:
            return pbdb_species

        old_species = candidate["old_species"]
        new_genus_low = candidate["new_genus"].strip().lower()
        old_author = str(candidate.get("author") or MISSING_VAL).strip()
        old_year = str(candidate.get("year") or MISSING_VAL).strip()
        valid_meta = has_valid_meta(old_author) and has_valid_meta(old_year)

        base_matches = []
        for entry in audit_buffer:
            if not isinstance(entry, dict) or entry.get("type") != "MAIN":
                continue
            if str(entry.get("genus", "")).strip().lower() != new_genus_low:
                continue
            if not same_epithet_base(old_species, entry.get("species", "")):
                continue
            base_matches.append(entry)

        if valid_meta:
            meta_matches = [
                entry for entry in base_matches
                if str(entry.get("author", "")).strip().lower() == old_author.lower()
                and str(entry.get("year", "")).strip() == old_year
            ]
        else:
            meta_matches = []

        pool = meta_matches or base_matches
        for entry in pool:
            species = str(entry.get("species", "")).lower()
            if species != old_species:
                return species
        if pool:
            return str(pool[0].get("species", "")).lower()
        return old_species

    def record_migration(self, old_full, target_full, reports):
        """Пишет миграцию в known_migrations.json: old full name -> new full binomial."""
        with self.lock:
            m_data = {}
            if os.path.exists(self.migrations_file):
                try:
                    with open(self.migrations_file, 'r', encoding='utf-8') as f:
                        m_data = json.load(f)
                except Exception:
                    m_data = {}
            if not isinstance(m_data, dict):
                m_data = {}

            if m_data.get(old_full) != target_full:
                m_data[old_full] = target_full
                try:
                    os.makedirs(os.path.dirname(self.migrations_file), exist_ok=True)
                    with open(self.migrations_file, 'w', encoding='utf-8') as f:
                        json.dump(m_data, f, indent=2, ensure_ascii=False)
                except Exception as e:
                    logging.error(f"Failed to write migration file: {e}")
            with data_lock:
                note = f"{old_full} -> {target_full}"
                if note not in reports['hist_notes']:
                    reports['hist_notes'].append(note)

    def finalize_migrations(self, pending, true_genus, clade, age, stage,
                            seen_species, all_results, audit_buffer, reports):
        """Резолвит миграции типовых видов страницы."""
        for entry in pending:
            candidate = entry["candidate"]
            new_species = str(self.resolve_migration_species(candidate, audit_buffer)).lower()
            target_full = f"{candidate['new_genus']} {new_species}"
            self.record_migration(candidate["old_full"], target_full, reports)

            info = entry.get("info")
            if not info or not new_species or new_species == MISSING_VAL:
                continue

            info["genus"] = true_genus
            info["species"] = new_species

            if new_species in seen_species:
                result = self.add_species_to_results(all_results, info, clade, age, stage, true_genus)
                if result == "upgraded":
                    with data_lock:
                        note = f"{true_genus} {new_species}: metadata merged from type-species basionym"
                        if note not in reports['upgrades']:
                            reports['upgrades'].append(note)
                for audit_entry in audit_buffer:
                    if not isinstance(audit_entry, dict) or audit_entry.get('type') != 'MAIN':
                        continue
                    if str(audit_entry.get('genus', '')).strip().lower() != true_genus.strip().lower():
                        continue
                    if str(audit_entry.get('species', '')).strip().lower() != new_species:
                        continue
                    if info.get('is_type'):
                        audit_entry['is_type'] = True
                    if not has_valid_meta(audit_entry.get('author')):
                        audit_entry['author'] = info['author']
                    if not has_valid_meta(audit_entry.get('year')):
                        audit_entry['year'] = info['year']
                    break
                continue

            seen_species.add(new_species)
            self.add_species_to_results(all_results, info, clade, age, stage, true_genus)
            audit_buffer.append({
                'type': 'MAIN',
                'genus': info['genus'],
                'species': info['species'],
                'status': info['status'],
                'is_type': info['is_type'],
                'is_extant': info['is_extant'],
                'author': info['author'],
                'year': info['year']
            })

    def extract_species_from_item(self, name_wikitext, true_genus, header_says_type,
                                  genus_is_extant, authority_wikitext=None,
                                  has_extinct_marker=False, allow_type_marker=True):
        """Извлекает данные одного вида из викитекста."""
        name_plain = wikitext_to_text(name_wikitext)
        authority_plain = wikitext_to_text(authority_wikitext) if authority_wikitext is not None else ""
        raw_text_full = " ".join(part for part in (name_plain, authority_plain) if part)

        extinct_status = self.determine_extinction(raw_text_full, genus_is_extant, has_extinct_marker)
        species_part = MISSING_VAL
        found_type_marker = allow_type_marker and bool(
            re.search(r'\btype\b', raw_text_full, flags=re.IGNORECASE)
        )

        scientific_tokens = extract_italic_names(name_wikitext) or extract_plain_species_name(name_wikitext)
        if scientific_tokens:
            full_name = " ".join(scientific_tokens)
            full_name = re.sub(r'\bet\s+al\.?\b', '', full_name, flags=re.IGNORECASE).strip()
            parts = [w.strip(' ".,?') for w in full_name.split() if w.strip(' ".,?') and not w.startswith('(')]

            if len(parts) >= 2:
                if parts[1][0].islower():
                    species_part = parts[1].lower()
                elif len(parts) >= 3 and parts[2][0].islower():
                    species_part = parts[2].lower()
            elif len(parts) == 1:
                if parts[0][0].islower():
                    species_part = parts[0].lower()
                elif parts[0].lower() != true_genus.lower():
                    species_part = parts[0].lower()

        if species_part == MISSING_VAL:
            quoted = re.findall(r'["“](.*?)["”]', raw_text_full)
            if quoted:
                q_parts = [w.strip(' ".,?') for w in quoted[0].split() if w.strip(' ".,?')]
                if q_parts:
                    species_part = q_parts[-1].lower()

        if not species_part or species_part == MISSING_VAL:
            return None

        species_part = clean_text(species_part)
        if species_part.lower() in ["text", "see", "al", "none", MISSING_VAL]:
            return None

        if authority_wikitext is not None:
            meta_text = wikitext_to_text(authority_wikitext)
        else:
            small_text = extract_small_wikitext(name_wikitext)
            if small_text is not None:
                meta_text = wikitext_to_text(small_text)
            else:
                meta_text = wikitext_to_text(remove_emphasis_wikitext(name_wikitext))

        author, year = self.extract_author_and_year(meta_text, true_genus, species_part)
        final_status = self.determine_status(raw_text_full)

        return {
            "genus": true_genus,
            "species": species_part,
            "author": author,
            "year": year,
            "status": final_status,
            "is_type": bool(header_says_type) or found_type_marker,
            "is_extant": extinct_status
        }

    def parse_main_section(self, params, true_genus, genus_is_extant, clade, age, stage,
                           seen_species, all_results, reports, audit_buffer):
        """Парсит виды на странице рода из параметров таксобокса."""
        pending_migrations = []
        items = []

        type_species = params.get("type_species", "").strip()
        allow_type_marker = not bool(type_species)
        if type_species:
            type_authority = params.get("type_species_authority", "").strip()
            items.append({
                "name": type_species,
                "authority": type_authority or None,
                "type": True,
                "has_extinct": has_extinct_template(f"{type_species} {type_authority}"),
            })

        subdivision = params.get("subdivision", "")
        for line in split_subdivision_items(subdivision):
            items.append({
                "name": line,
                "authority": None,
                "type": False,
                "has_extinct": has_extinct_template(line),
            })

        for item in items:
            header_says_type = item["type"]

            if header_says_type:
                candidate = self.check_migrations(item["name"], item["authority"], true_genus)
                if candidate:
                    basionym_info = self.extract_species_from_item(
                        item["name"], true_genus, header_says_type, genus_is_extant,
                        authority_wikitext=item["authority"],
                        has_extinct_marker=item.get("has_extinct", False),
                        allow_type_marker=allow_type_marker
                    )
                    pending_migrations.append({"candidate": candidate, "info": basionym_info})
                    logging.warning(
                        f"{true_genus}: [MIGRATION] type-species basionym "
                        f"'{candidate['old_full']}' deferred to resolved combination"
                    )
                    continue

            info = self.extract_species_from_item(
                item["name"], true_genus, header_says_type, genus_is_extant,
                authority_wikitext=item["authority"],
                has_extinct_marker=item.get("has_extinct", False),
                allow_type_marker=allow_type_marker
            )
            if not info:
                continue

            s_low = info['species'].lower()
            if s_low in seen_species:
                with data_lock:
                    note = f"{true_genus} {s_low}: duplicate species entry ignored"
                    if note not in reports['duplicates']:
                        reports['duplicates'].append(note)
                continue
            seen_species.add(s_low)

            result = self.add_species_to_results(all_results, info, clade, age, stage, true_genus)
            if result == "upgraded":
                with data_lock:
                    note = f"{true_genus} {s_low}: duplicate species metadata merged"
                    if note not in reports['upgrades']:
                        reports['upgrades'].append(note)
            audit_buffer.append({
                'type': 'MAIN',
                'genus': info['genus'],
                'species': info['species'],
                'status': info['status'],
                'is_type': info['is_type'],
                'is_extant': info['is_extant'],
                'author': info['author'],
                'year': info['year']
            })

        if pending_migrations:
            self.finalize_migrations(
                pending_migrations, true_genus, clade, age, stage,
                seen_species, all_results, audit_buffer, reports
            )

    def add_species_to_results(self, all_results, info, clade, age, stage, source_genus,
                               source_priority=1):
        """Добавляет или обновляет вид."""
        if not info or not info.get('genus') or not info.get('species'):
            return "error"

        info['clade'] = clade
        info['age'] = age
        info['stage'] = stage
        info['source_genus'] = source_genus
        info['_source_priority'] = source_priority

        existing = next(
            (res for res in all_results
             if res['genus'].lower() == info['genus'].lower()
             and res['species'].lower() == info['species'].lower()),
            None
        )

        if not existing:
            all_results.append(info)
            return "added"

        existing_priority = existing.get('_source_priority', 0)
        incoming_wins = source_priority >= existing_priority

        for field in ('age', 'stage', 'author', 'year'):
            incoming_value = info.get(field)
            existing_value = existing.get(field)
            if has_valid_meta(incoming_value):
                if incoming_wins or not has_valid_meta(existing_value):
                    existing[field] = incoming_value

        if source_priority > existing_priority:
            if source_genus:
                existing['source_genus'] = source_genus
            existing['_source_priority'] = source_priority

        if info.get('is_type'):
            existing['is_type'] = True

        return "upgraded"


# ========================================================================
# [5] КЛАССИФИКАЦИЯ ТАКСОБОКСА
# ========================================================================

def classify_taxobox(params, taxon_name):
    taxon = clean_param(params.get("taxon", ""))
    genus_param = clean_param(params.get("genus", ""))
    species_param = clean_param(params.get("species", ""))
    is_species = bool(species_param) or bool(re.match(r"^\S+\s+[a-z][a-z-]+$", taxon))
    if is_species:
        if genus_param:
            genus = genus_param
        elif taxon:
            genus = taxon.split()[0]
        else:
            genus = taxon_name.split()[0]
        if species_param:
            species = species_param.split()[0].lower()
        elif taxon and len(taxon.split()) >= 2:
            species = taxon.split()[1].lower()
        else:
            species = ""
        return "SPECIES", genus, species
    genus = genus_param or (taxon.split()[0] if taxon else taxon_name.split()[0])
    return "GENUS", genus, ""


# ========================================================================
# [6] ИНИЦИАЛИЗАЦИЯ ДВИЖКОВ
# ========================================================================

geo_extractor = TemporalRangeExtractor(GEO_REF_CSV)
taxonomy_engine = TaxonomyEngine(start_node=internal_config.TAXONOMY_START_NODE)
species_extractor = SpeciesDetailsExtractor(migrations_file_path=MIGRATIONS_FILE)


# ========================================================================
# [7] ЛОГИ И ДИРИЖЕР ТАКСОНА
# ========================================================================

def flush_genus_logs(display_taxon, rank_type, page_url, data_str, audit_buffer, reports):
    formatted = []
    formatted.append(f"{rank_type}: {display_taxon} ({page_url})")
    if data_str:
        formatted.append(f"{display_taxon}: [DATA] {data_str}")

    main_count = 0
    for entry in audit_buffer:
        if isinstance(entry, dict) and entry.get('type') == 'MAIN':
            main_count += 1

            def f(v):
                return MISSING_VAL if (v is None or v == "" or str(v).lower() == "unknown") else str(v)

            line = (
                f"{display_taxon}: [MAIN] {f(entry['genus'])} | {f(entry['species'])} | "
                f"{f(entry['status'])} | {f(entry['is_type'])} | {f(entry['is_extant'])} | "
                f"{f(entry['author'])} | {f(entry['year'])}"
            )
            formatted.append(line)

    if BUFFER_LOGS:
        with log_lock:
            for line in formatted:
                logging.info(line)
    else:
        for line in formatted:
            logging.info(line)

    if main_count == 0:
        logging.error(f"{display_taxon}: ERROR (Found 0 species)")
        with data_lock:
            reports['zero_species'].append(f"{display_taxon}: 0 species extracted")


def process_single_taxon(taxon_name, page_url, initial_status, session, all_results, reports):
    """Дирижер обработки страницы таксона."""
    audit_buffer = []

    if "nudum" in str(initial_status).lower():
        logging.info(f"{taxon_name}: STUB CREATED (nomen nudum - skipping Wikipedia)")
        stub = {
            "genus": taxon_name,
            "species": MISSING_VAL,
            "author": MISSING_VAL,
            "year": MISSING_VAL,
            "status": "nudum",
            "is_extant": "extinct"
        }
        species_extractor.add_species_to_results(all_results, stub, MISSING_VAL, MISSING_VAL, MISSING_VAL, taxon_name)
        return

    wikitext, templates = fetch_page_by_url(taxon_name, page_url, session, reports)
    if wikitext is None:
        return

    taxobox_name, taxobox_wikitext = extract_taxobox(wikitext)
    if not taxobox_wikitext:
        logging.error(f"{taxon_name}: ERROR (No infobox found at {page_url})")
        with data_lock:
            reports['no_infobox'].append(f"{taxon_name}: No infobox found")
        return

    params = parse_taxobox_params(taxobox_wikitext)
    rank_type, true_genus, sp_epithet = classify_taxobox(params, taxon_name)
    taxonomy_genus = true_genus
    display_genus = taxon_name_from_title(true_genus)

    lineage, taxo_ref = taxonomy_engine.fetch_lineage(taxonomy_genus, session, templates)
    extinct = taxonomy_engine.is_genus_extinct(taxonomy_genus)

    if lineage is None:
        logging.error(f"{display_genus}: ERROR (Could not fetch tree from {taxo_ref})")
        with data_lock:
            reports['taxonomy_errors'].append(f"{display_genus}: could not fetch tree")
        clade = MISSING_VAL
        taxo_note = "taxonomy fetch error"
    elif len(lineage) == 0:
        start_cap = taxonomy_engine.start_node.capitalize()
        logging.error(f"{display_genus}: ERROR (Taxonomy out of scope: {start_cap} not found)")
        with data_lock:
            reports['out_of_class'].append(f"{display_genus} (Out of scope)")
        return
    else:
        clade = lineage[-1]
        taxo_note = f"new branch found '{clade}'"
        with taxonomy_engine.lock:
            if clade in taxonomy_engine.taxon_cache:
                taxo_note = f"data reused from '{taxonomy_engine.taxon_cache[clade]['source']}'"
        clade = taxonomy_engine.resolve(
            display_genus, clade, session, audit_buffer, reports,
            lineage=lineage, taxo_url=taxo_ref
        )
        if not clade:
            return

    genus_is_extant = not extinct

    age, stage = geo_extractor.extract(params.get("fossil_range", ""))
    age_disp = f"{age} Ma" if age != MISSING_VAL else MISSING_VAL
    data_str = f"{clade} | {age_disp} | {stage} ({taxo_note})"

    seen_species = set()

    if rank_type == "SPECIES":
        sp_genus = display_genus
        sp_epithet = sp_epithet or MISSING_VAL
        explicit_authority = params.get("authority", "").strip()
        authority_wikitext = explicit_authority
        if not authority_wikitext:
            authority_wikitext = extract_synonym_authority(params.get("synonyms", ""), sp_epithet)
        authority_plain = wikitext_to_text(authority_wikitext)
        sp_author, sp_year = species_extractor.extract_author_and_year(authority_plain, sp_genus, sp_epithet)
        sp_status = species_extractor.determine_status(f"{sp_genus} {sp_epithet} {authority_plain}")
        if sp_status == "valid" and not explicit_authority:
            sp_status = determine_article_status(wikitext) or sp_status
        is_type = taxon_name.strip().strip('"').lower() == display_genus.strip().strip('"').lower()
        extinct_status = species_extractor.determine_extinction(
            taxobox_wikitext, genus_is_extant, has_extinct_template(taxobox_wikitext)
        )

        info = {
            "genus": sp_genus,
            "species": sp_epithet,
            "author": sp_author,
            "year": sp_year,
            "status": sp_status,
            "is_type": is_type,
            "is_extant": extinct_status
        }
        result = species_extractor.add_species_to_results(
            all_results, info, clade, age, stage, taxon_name, source_priority=2
        )
        if result == "upgraded":
            with data_lock:
                note = f"{sp_genus} {sp_epithet}: species metadata merged from species page"
                if note not in reports['upgrades']:
                    reports['upgrades'].append(note)
        audit_buffer.append({
            'type': 'MAIN',
            'genus': sp_genus,
            'species': sp_epithet,
            'status': sp_status,
            'is_type': is_type,
            'is_extant': extinct_status,
            'author': sp_author,
            'year': sp_year
        })
    else:
        species_extractor.parse_main_section(
            params, display_genus, genus_is_extant, clade, age, stage,
            seen_species, all_results, reports, audit_buffer
        )

    flush_genus_logs(taxon_name, rank_type, page_url, data_str, audit_buffer, reports)


# ========================================================================
# [8] ГЛАВНЫЙ РАННЕР И ЭКСПОРТ
# ========================================================================

def load_target_pages():
    """Загружает список целевых страниц из sources/wiki_target_pages.csv."""
    if not os.path.exists(INPUT_CSV):
        logging.error(f"Target pages file not found: {INPUT_CSV}")
        return [], INPUT_CSV

    pages_info = []
    try:
        with open(INPUT_CSV, 'r', encoding='utf-8-sig') as f:
            reader = csv.DictReader(f, delimiter=';')
            for row in reader:
                taxon = row.get('taxon')
                url = row.get('url')
                if taxon and url:
                    pages_info.append({
                        'name': taxon,
                        'url': url,
                        'status': MISSING_VAL
                    })
    except Exception as e:
        logging.error(f"Error reading {INPUT_CSV}: {e}")

    return pages_info, INPUT_CSV


def start_mass_parsing():
    global total_bytes_downloaded
    logging.info("--- SCRIPT START: PARSE_WIKI_DETAILS ---")
    if config:
        logging.info("Configuration loaded successfully")
    else:
        logging.error("Configuration loading failed")

    if config.BRIEF_CONSOLE:
        print("PARSE_WIKI_DETAILS...", end=" ", flush=True)
    else:
        print("Starting script: PARSE_WIKI_DETAILS")

    target_pages, src_path = load_target_pages()
    if not target_pages:
        msg = f"No target pages to process at {src_path}"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    logging.info(f"Successfully opened input file: {src_path}")
    logging.info(f"Detected {len(target_pages)} targets in {os.path.basename(src_path)}")

    total = len(target_pages)
    all_results = []
    reports = {
        'hist_notes': [], 'zero_species': [], 'no_infobox': [], 'duplicates': [],
        'upgrades': [], 'out_of_class': [], 'taxonomy_errors': [], 'fetch_errors': []
    }

    session = requests.Session()
    session.headers.update(HEADERS)
    if USE_PARALLEL:
        logging.info(f"Mode: PARALLEL (Workers: {MAX_WORKERS})")
        adapter = requests.adapters.HTTPAdapter(pool_connections=MAX_WORKERS, pool_maxsize=MAX_WORKERS)
        session.mount('https://', adapter)
    else:
        logging.info("Mode: SINGLE-THREADED")

    prefetch_started = time.monotonic()
    pages_loaded, pages_total, pages_failed = prefetch_pages(session, target_pages)
    _end_console_progress()
    templates_loaded, templates_missing, missing_names = prefetch_taxonomy_templates(session, target_pages)
    _end_console_progress()
    prefetch_elapsed = time.monotonic() - prefetch_started

    log_summary = (
        f"Preload OK: pages {pages_loaded}/{pages_total} loaded, "
        f"taxonomy templates {templates_loaded} loaded, {templates_missing} missing"
    )
    if pages_failed:
        log_summary += f"; failed pages: {', '.join(pages_failed)}"
    if missing_names:
        log_summary += f"; missing templates: {', '.join(missing_names)}"
    log_summary += f"; elapsed {prefetch_elapsed:.1f}s"
    logging.info(log_summary)

    if not config.BRIEF_CONSOLE:
        console_summary = f"Preload: {pages_loaded} pages, {templates_loaded} templates"
        if templates_missing:
            console_summary += f" ({templates_missing} missing)"
        print(console_summary)

    if USE_PARALLEL:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
            futures = [
                executor.submit(
                    process_single_taxon,
                    item['name'], item['url'], item['status'],
                    session, all_results, reports
                )
                for item in target_pages
            ]
            try:
                for i, future in enumerate(futures, 1):
                    future.result()
                    if not config.BRIEF_CONSOLE:
                        sys.stdout.write(f"\rParsing... [{i}/{total}]")
                        sys.stdout.flush()
            except WikiUnavailableError:
                for future in futures:
                    future.cancel()
                raise
    else:
        for i, item in enumerate(target_pages, 1):
            process_single_taxon(
                item['name'], item['url'], item['status'],
                session, all_results, reports
            )
            if not config.BRIEF_CONSOLE:
                sys.stdout.write(f"\rParsing... [{i}/{total}]")
                sys.stdout.flush()

    failed_fetches = list(reports['fetch_errors'])
    if failed_fetches:
        logging.warning(f"Retrying {len(failed_fetches)} failed page(s) sequentially...")
        if not config.BRIEF_CONSOLE:
            print(f"\nRetrying {len(failed_fetches)} failed page(s) sequentially...")
        reports['fetch_errors'] = []
        target_by_url = {item['url']: item for item in target_pages}
        for err in failed_fetches:
            item = target_by_url.get(err.get('url'))
            if not item:
                continue
            logging.warning(f"Retry: {item['name']} ({item['url']})")
            process_single_taxon(
                item['name'], item['url'], item['status'],
                session, all_results, reports
            )
            time.sleep(3)

    if not config.BRIEF_CONSOLE:
        print("\nParsing completed.")

    species_count_msg = f"Total species extracted: {len(all_results)}"
    size_mb = total_bytes_downloaded / (1024 * 1024)
    size_report = f"Total data downloaded: {size_mb:.2f} MB"

    logging.info("Parsing completed.")
    logging.info(species_count_msg)
    logging.info(size_report)

    if not config.BRIEF_CONSOLE:
        print(species_count_msg)
        if reports['fetch_errors']:
            print(f"[WARNING] Failed to fetch {len(reports['fetch_errors'])} page(s); see log.")

    saved_ok = save_to_csv(all_results, OUTPUT_FILE)
    taxonomy_engine.export_tree(CLASSIFICATION_FILE)

    logging.info("=== WIKI PARSING SUMMARY ===")
    final_sections = [
        ('SCIENTIFIC MIGRATIONS FOUND', reports['hist_notes'], logging.WARNING),
        ('OUT OF CLASSIFICATION SCOPE', reports['out_of_class'], logging.ERROR),
        ('DATA UPGRADES', reports['upgrades'], logging.INFO),
        ('DUPLICATES IGNORED', reports['duplicates'], logging.WARNING),
        ('TAXONOMY FETCH ERRORS', reports['taxonomy_errors'], logging.ERROR),
        ('FETCH ERRORS (GAVE UP)', [f"{e['taxon']}: {e['reason']}" for e in reports['fetch_errors']], logging.ERROR),
        ('ZERO SPECIES FOUND', reports['zero_species'], logging.ERROR),
        ('NO INFOBOX FOUND', reports['no_infobox'], logging.ERROR)
    ]
    for idx, (title, items, level) in enumerate(final_sections, 1):
        use_level = level if items else logging.INFO
        logging.log(use_level, f"[{idx}] {title} ({len(items)})")
        for item in items:
            logging.log(use_level, item)

    if not config.BRIEF_CONSOLE:
        print("Script ended: PARSE_WIKI_DETAILS")
    logging.info("--- SCRIPT END: PARSE_WIKI_DETAILS ---")
    return saved_ok


def save_to_csv(all_results, filename):
    keys = ["genus", "species", "status", "is_type", "is_extant", "clade", "stage", "age", "author", "year", "source_genus"]
    try:
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        with open(filename, 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.DictWriter(f, fieldnames=keys, delimiter=';', extrasaction='ignore')
            writer.writeheader()
            for res in all_results:
                clean_row = {k: (" ".join(str(v).split()) if isinstance(v, str) else v) for k, v in res.items()}
                writer.writerow(clean_row)
        logging.info(f"Raw Wikipedia fauna saved to: {os.path.abspath(filename)}")
        if not config.BRIEF_CONSOLE:
            print(f"Raw Wikipedia fauna saved to: {os.path.abspath(filename)}")
        return True
    except Exception as e:
        logging.error(f"Could not save to CSV: {e}")
        return False


if __name__ == "__main__":
    try:
        ok = start_mass_parsing()
        if not ok:
            sys.exit(1)
    except WikiUnavailableError as e:
        logging.error(str(e))
        print(f"\n[ERROR] {e}", flush=True)
        sys.exit(1)
