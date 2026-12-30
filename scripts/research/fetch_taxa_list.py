import sys
sys.dont_write_bytecode = True

import os
import re
import csv
import html
import time
import logging
import threading
from urllib.parse import urlparse, parse_qs, unquote, quote
from concurrent.futures import ThreadPoolExecutor, as_completed
import requests

# Подключение корневой конфигурации PFL
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

# ==============================================================================
# ПЕРЕКЛЮЧАТЕЛЬ СКОРОСТИ И РЕЖИМА ОБХОДА
# ==============================================================================
# True  — БЫСТРЫЙ РЕЖИМ (Очередь задач + многопоточность по internal_config.USE_PARALLEL)
# False — ОТЛАДОЧНЫЙ РЕЖИМ (Синхронный DFS, строго сверху вниз по веточкам)
FAST_CRAWL = True

# ==============================================================================
# ПУТИ И ИНИЦИАЛИЗАЦИЯ ЛОГИРОВАНИЯ
# ==============================================================================

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
TARGET_PAGES_CSV = os.path.join(BASE_DIR, internal_config.TARGET_PAGES_CSV)
CUSTOM_LIST_PATH = os.path.join(BASE_DIR, internal_config.CUSTOM_LISTS_DIR, config.CUSTOM_LIST_NAME)

LOG_FILE = os.path.join(internal_config.MODE_LOGS_DIR, "fetch_taxa_list.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

logger = logging.getLogger("fetch_taxa_list")
logger.setLevel(logging.INFO)
if logger.hasHandlers():
    logger.handlers.clear()

file_handler = logging.FileHandler(LOG_FILE, mode='w', encoding='utf-8')
file_handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
logger.addHandler(file_handler)

HEADERS = {
    'User-Agent': f'PrehistoricFaunaLibraryCollector/2.0 ({internal_config.USER_AGENT_CONTACT})'
}

START_PAGE = internal_config.WIKI_START_URL
STOP_PAGE = internal_config.WIKI_STOP_URL
API_URL = f"{internal_config.BASE_WIKI_URL}/w/api.php"

# Префиксы и шаблоны MediaWiki
TAXONOMY_PREFIX = "Template:Taxonomy/"
TAXOBOX_TEMPLATES = ("Automatic taxobox", "Speciesbox", "Species box", "Taxobox")

# Настройки запросов к MediaWiki API
WIKI_TIMEOUT = 20
MAX_API_ATTEMPTS = 6
WIKI_UNAVAILABLE_AFTER = 5
MIN_API_INTERVAL = 0.1

# Батчевая предзагрузка страниц (аналог parse_wiki_details.py)
PAGE_BATCH_SIZE = 50
BFS_BATCH_SIZE = 1000
PREFETCH_WORKERS = max(1, min(8, getattr(internal_config, "MAX_WORKERS", 8)))

# Технические структуры для викитекста
COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
REF_RE = re.compile(r"<ref\b[^>]*/\s*>|<ref\b[^>]*>.*?</ref\s*>", re.I | re.S)
LINK_RE = re.compile(r"\[\[([^\[\]]+)\]\]")
SKIP_LINK_NAMESPACES = {
    "file", "help", "special", "talk", "template", "category", "wikipedia"
}
SMALL_TEMPLATE_NAMES = {
    "small", "smaller", "tiny", "smalldiv", "efn", "refn", "notelist",
    "citation needed", "cn", "sfn", "harvnb"
}

# Общие счётчики и блокировки API
api_lock = threading.Lock()
bytes_lock = threading.Lock()
site_state_lock = threading.Lock()
last_api_request = 0.0
total_bytes_downloaded = 0
site_failure_count = 0
site_unavailable_reason = None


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


# ==============================================================================
# MEDIAWIKI API
# ==============================================================================

def api_get(session, params, context="API"):
    """Выполняет запрос к MediaWiki API с ограничением частоты и повторами."""
    global last_api_request, total_bytes_downloaded
    request_params = dict(params)
    request_params.setdefault("format", "json")
    request_params.setdefault("formatversion", "2")
    last_reason = "unknown"

    for attempt in range(1, MAX_API_ATTEMPTS + 1):
        _check_wiki_available()
        try:
            with api_lock:
                wait = MIN_API_INTERVAL - (time.monotonic() - last_api_request)
                if wait > 0:
                    time.sleep(wait)
                last_api_request = time.monotonic()

            response = session.get(API_URL, params=request_params, timeout=WIKI_TIMEOUT)
            with bytes_lock:
                total_bytes_downloaded += len(response.content)

            if response.status_code == 429:
                _mark_wiki_reachable()
                retry_after = response.headers.get("Retry-After")
                if retry_after and str(retry_after).strip().isdigit():
                    wait = max(5, min(int(retry_after), 60))
                else:
                    wait = min(60, 5 * attempt)
                last_reason = "HTTP 429 (rate limited)"
                logger.warning(f"{context}: HTTP 429 (attempt {attempt}/{MAX_API_ATTEMPTS}), waiting {wait}s")
                time.sleep(wait)
                continue
            if response.status_code >= 500:
                last_reason = f"HTTP {response.status_code}"
                wait = min(30, 3 * attempt)
                logger.warning(f"{context}: HTTP {response.status_code} (attempt {attempt}/{MAX_API_ATTEMPTS}), waiting {wait}s")
                _mark_wiki_failure(context, last_reason)
                if attempt < MAX_API_ATTEMPTS:
                    time.sleep(wait)
                continue
            if response.status_code != 200:
                last_reason = f"HTTP {response.status_code}"
                logger.warning(f"{context}: HTTP {response.status_code}")
                _mark_wiki_failure(context, last_reason)
                return None, last_reason
            try:
                data = response.json()
            except ValueError:
                last_reason = "invalid JSON response"
                logger.warning(f"{context}: invalid JSON response")
                _mark_wiki_failure(context, last_reason)
                return None, last_reason
            _mark_wiki_reachable()
            return data, None
        except WikiUnavailableError:
            raise
        except Exception as e:
            last_reason = f"{type(e).__name__}: {e}"
            logger.warning(f"{context}: API error (attempt {attempt}/{MAX_API_ATTEMPTS}): {last_reason}")
            _mark_wiki_failure(context, last_reason)
            if attempt < MAX_API_ATTEMPTS:
                time.sleep(min(15, 2 * attempt))
    return None, last_reason


def _resolve_query_title(title, normalized, redirects):
    current = normalized.get(title, title)
    seen = set()
    while current in redirects and current not in seen:
        seen.add(current)
        current = redirects[current]
    return current


def fetch_pages_batch(session, titles, context="pages"):
    """Батчево загружает викитекст страниц через action=query prop=revisions."""
    requested = []
    seen = set()
    for title in titles:
        title = (title or "").strip()
        if title and title not in seen:
            seen.add(title)
            requested.append(title)
    if not requested:
        return {}

    data, error = api_get(session, {
        "action": "query",
        "prop": "revisions",
        "rvprop": "content",
        "rvslots": "main",
        "titles": "|".join(requested),
        "redirects": "1",
    }, context=context)
    if error or not data:
        reason = error or "empty response"
        return {title: {"error": reason} for title in requested}
    if data.get("error"):
        api_error = data["error"]
        reason = f"API error {api_error.get('code', 'unknown')}: {api_error.get('info', '')}".strip()
        logger.warning(f"{context}: failed to load {len(requested)} page(s): {reason}")
        return {title: {"error": reason} for title in requested}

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
    for title in requested:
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
        result[title] = {
            "title": page.get("title") or resolved,
            "wikitext": content,
            "ns": page.get("ns", 0),
        }
    return result


# ==============================================================================
# ВСПОМОГАТЕЛЬНЫЕ УТИЛИТЫ ВИКТЕКСТА И URL
# ==============================================================================

def clean_text(raw_text):
    """Очищает строку от пометок вымирания (†), знаков вопроса, кавычек и скобок."""
    if not raw_text:
        return ""
    text = re.sub(r'[†\?\"“”\(\)\[\]]', '', raw_text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip(" ,.:;")


def clean_taxon_title(raw_text):
    """Очищает название таксона, сохраняя уточнение в скобках (например, (dinosaur))."""
    if not raw_text:
        return ""
    text = wikitext_to_plain(raw_text)
    text = re.sub(r'[†\?"“”\[\]]', '', text)
    text = re.sub(r'\s+', ' ', text)
    return text.strip(" ,.:;")


def taxon_title_candidates(raw_text):
    """Возвращает точное название таксона и fallback без уточнения в скобках."""
    title = clean_taxon_title(raw_text)
    if not title:
        return []
    candidates = [title]
    if "(" in title and title.endswith(")"):
        base = title.split("(", 1)[0].strip()
        if base and base != title:
            candidates.append(base)
    return candidates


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
    """Находит и возвращает имя и тело шаблона таксобокса из викитекста."""
    cleaned = strip_noise(wikitext)
    matches = []
    for name in TAXOBOX_TEMPLATES:
        m = re.search(r"\{\{\s*" + re.escape(name) + r"\s*(?=\||\}\})", cleaned, re.I)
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
    if not taxobox_wikitext:
        return {}
    inner = taxobox_wikitext[2:-2]
    parts = split_top_level(inner, "|")
    named, _ = parse_template_args(parts[1:])
    return {key.strip().lower(): value for key, value in named.items()}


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


def remove_named_templates(text, names):
    """Удаляет шаблоны с указанными именами (включая вложенные)."""
    if not text:
        return ""
    result = []
    i = 0
    while i < len(text):
        if text.startswith("{{", i):
            end = find_balanced_template_end(text, i)
            if end == -1:
                result.append(text[i:])
                break
            inner = text[i + 2:end - 2]
            name = split_top_level(inner, "|")[0].strip().lower()
            if name in names:
                result.append(" ")
            else:
                result.append("{{" + remove_named_templates(inner, names) + "}}")
            i = end
        else:
            result.append(text[i])
            i += 1
    return "".join(result)


def strip_small_and_refs(raw_text):
    """
    Удаляет сноски, small/sup и служебные шаблоны, имитируя clean_node_from_metadata.
    Нужно, чтобы не захватывать авторов, годы и пометки 'type' из мелкого текста.
    """
    text = strip_noise(raw_text or "")
    for tag in ("small", "sup"):
        while True:
            new_text = re.sub(rf"<{tag}\b[^>]*>.*?</{tag}\s*>", " ", text, flags=re.I | re.S)
            if new_text == text:
                break
            text = new_text
    for tag in ("span", "div", "p"):
        pattern = rf"<{tag}\b[^>]*(?:font-size|class\s*=\s*[\"'][^\"']*small)[^>]*>.*?</{tag}\s*>"
        text = re.sub(pattern, " ", text, flags=re.I | re.S)
    text = remove_named_templates(text, SMALL_TEMPLATE_NAMES)
    return text


def wikitext_to_plain(raw_text):
    """Превращает фрагмент викитекста в читаемый текст без разметки."""
    if not raw_text:
        return ""
    text = strip_noise(raw_text)
    while True:
        new_text = re.sub(r"\{\{[^{}]*\}\}", " ", text)
        if new_text == text:
            break
        text = new_text

    def _link_repl(match):
        inner = match.group(1)
        parts = split_top_level(inner, "|")
        if len(parts) > 1:
            return "|".join(parts[1:])
        return parts[0]

    text = LINK_RE.sub(_link_repl, text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = text.replace("'''", "").replace("''", "")
    return html.unescape(text)


def first_word(raw_text):
    plain = clean_text(wikitext_to_plain(raw_text))
    words = plain.split()
    return words[0] if words else ""


def taxonomy_link_display(link_value):
    """Достаёт отображаемое имя таксона из параметра link шаблона Taxonomy."""
    if not link_value:
        return ""
    parts = split_top_level(str(link_value), "|")
    value = parts[1] if len(parts) > 1 and parts[1].strip() else parts[0]
    return clean_text(wikitext_to_plain(value))


def url_from_title(title):
    title = (title or "").strip().replace(" ", "_")
    if not title:
        return None
    safe = "/:@!$&'()*+,;=-._~"
    return f"{internal_config.BASE_WIKI_URL}/wiki/{quote(title, safe=safe)}"


def title_from_url(page_url, fallback=""):
    if not page_url:
        return fallback
    parsed = urlparse(page_url)
    if "/wiki/" in parsed.path:
        title = unquote(parsed.path.split("/wiki/", 1)[1])
        return title.replace("_", " ").strip() or fallback
    query = parse_qs(parsed.query)
    if query.get("title"):
        return query["title"][0].replace("_", " ").strip()
    return fallback


# ==============================================================================
# РАЗБОР АКЦЕНТОВ, ССЫЛОК И СПИСКА SUBDIVISION
# ==============================================================================

def emphasis_state_up_to(text, pos):
    """Возвращает (italic, bold) для позиции pos с учётом вики-апострофов."""
    italic = False
    bold = False
    i = 0
    while i < pos:
        if text[i] == "'":
            j = i
            while j < pos and text[j] == "'":
                j += 1
            count = j - i
            if count >= 5:
                italic = not italic
                bold = not bold
            elif count == 4:
                bold = not bold
            elif count == 3:
                bold = not bold
            elif count == 2:
                italic = not italic
            i = j
        else:
            i += 1
    return italic, bold


def is_position_italic(text, pos):
    italic, _ = emphasis_state_up_to(text, pos)
    return italic


def contains_italic_markup(text):
    """Проверяет, есть ли в тексте курсивное выделение ('' или ''''')."""
    italic = False
    bold = False
    i = 0
    while i < len(text):
        if text[i] == "'":
            j = i
            while j < len(text) and text[j] == "'":
                j += 1
            count = j - i
            if count >= 5:
                italic = not italic
                bold = not bold
            elif count == 4:
                bold = not bold
            elif count == 3:
                bold = not bold
            elif count == 2:
                italic = not italic
            i = j
        else:
            if italic:
                return True
            i += 1
    return False


def extract_bold_text(text):
    """Возвращает содержимое первого жирного фрагмента, если он есть."""
    match = re.search(r"'{3,5}(.+?)'{3,5}", text or "", re.S)
    return match.group(1) if match else None


def build_link_map(links_data):
    """Строит карту нормализованных названий ссылок из ответа action=parse."""
    link_map = {}
    for item in links_data or []:
        if not isinstance(item, dict) or item.get("ns") != 0:
            continue
        title = (item.get("title") or "").strip()
        if title:
            link_map.setdefault(title.lower(), item)
    return link_map


def build_wikitext_link_map(wikitext):
    """
    Строит предварительную карту существующих ссылок прямо из викитекста.
    Существование и пространство имён проверяются батчем перед постановкой в очередь.
    """
    link_map = {}
    for match in LINK_RE.finditer(wikitext or ""):
        parts = split_top_level(match.group(1), "|")
        target = parts[0].strip()
        if not target or target.startswith("#"):
            continue
        if target.startswith(":"):
            target = target[1:].strip()
        base = target.split("#", 1)[0].strip()
        if not base:
            continue
        base = html.unescape(base).replace("_", " ")
        if ":" in base:
            prefix = base.split(":", 1)[0].strip().lower()
            if prefix in SKIP_LINK_NAMESPACES:
                continue
        title = base[:1].upper() + base[1:] if base else base
        if title:
            link_map.setdefault(title.lower(), {"title": title, "exists": True, "ns": 0})
    return link_map


def extract_link_items(cleaned_text, is_genus_page, links_map):
    """Извлекает внутренние ссылки из очищенного фрагмента викитекста."""
    items = []
    for match in LINK_RE.finditer(cleaned_text):
        raw = match.group(1)
        parts = split_top_level(raw, "|")
        target = parts[0].strip()
        if not target or target.startswith("#"):
            continue
        if target.startswith(":"):
            target = target[1:].strip()
        base = target.split("#", 1)[0].strip()
        if not base:
            continue
        base = html.unescape(base).replace("_", " ")

        if ":" in base:
            prefix = base.split(":", 1)[0].strip().lower()
            if prefix in SKIP_LINK_NAMESPACES:
                continue

        entry = links_map.get(base.lower())
        if entry is None:
            alt = base[:1].upper() + base[1:] if base else base
            entry = links_map.get(alt.lower())
        if not entry or not entry.get("exists", False):
            continue

        title = (entry.get("title") or base).strip()
        if len(parts) > 1:
            display_raw = "|".join(parts[1:])
        else:
            display_raw = base
        trail_end = match.end()
        while trail_end < len(cleaned_text) and cleaned_text[trail_end].isalpha():
            trail_end += 1
        display_raw += cleaned_text[match.end():trail_end]
        t_name = clean_text(wikitext_to_plain(display_raw))
        if not t_name or not t_name[0].isalpha():
            continue

        if is_genus_page and not is_position_italic(cleaned_text, match.start()):
            continue

        norm_url = url_from_title(title)
        if norm_url:
            items.append(('LINK', t_name, norm_url))
    return items


def no_link_candidate(cleaned_text):
    """Вычисляет NO_LINK-кандидата для бессылочного пункта списка."""
    if contains_italic_markup(cleaned_text):
        return None
    bold_text = extract_bold_text(cleaned_text)
    candidate_raw = bold_text if bold_text is not None else cleaned_text
    candidate_name = clean_text(wikitext_to_plain(candidate_raw))
    if not candidate_name:
        return None
    first = candidate_name.split()[0]
    if first and first[0].isupper() and not any(ch.isdigit() for ch in first):
        return first
    return None


def _process_subdivision_node(node, is_genus_page, links_map):
    cleaned = strip_small_and_refs(node["text"])
    links = extract_link_items(cleaned, is_genus_page, links_map)
    if links:
        return links

    items = []
    if not is_genus_page:
        candidate = no_link_candidate(cleaned)
        if candidate:
            items.append(('NO_LINK', candidate, None))
    for child in node["children"]:
        items.extend(_process_subdivision_node(child, is_genus_page, links_map))
    return items


def parse_subdivision_items(subdivision_raw, is_genus_page, links_map):
    """
    Разбирает wikitext параметра subdivision в дерево списков * / ** / ***
    с той же логикой обхода, что и старый HTML-вариант.
    """
    text = strip_noise(subdivision_raw or "")
    if not text.strip():
        return []

    lines = text.splitlines()
    has_bullet = any(re.match(r"^\s*[*#]+\s*", line) for line in lines)
    if not has_bullet:
        cleaned = strip_small_and_refs(text)
        return extract_link_items(cleaned, is_genus_page, links_map)

    roots = []
    stack = []
    last_node = None
    for line in lines:
        stripped = line.strip()
        if re.match(r"^\{\{\s*(collapse top|collapse bottom|cot|col-begin|col-break|col-end)\b", stripped, re.I):
            continue
        m = re.match(r"^\s*([*#]+)\s*(.*)$", line)
        if m:
            level = len(m.group(1))
            content = m.group(2).strip()
            while stack and stack[-1][0] >= level:
                stack.pop()
            node = {"text": content, "children": []}
            if stack:
                stack[-1][1]["children"].append(node)
            else:
                roots.append(node)
            stack.append((level, node))
            last_node = node
        elif not stripped:
            continue
        elif stripped.startswith(("{{", "}}", "|")):
            continue
        elif last_node is not None:
            last_node["text"] += " " + stripped

    items = []
    for root in roots:
        items.extend(_process_subdivision_node(root, is_genus_page, links_map))
    return items


# ==============================================================================
# КЛАСС 1: ВАЛИДАТОР СКОУПА ТАКСОНОМИИ (ФИЛЬТР БИЗОНА)
# ==============================================================================

class TaxonomyEngine:
    """Загружает и кэширует шаблоны Template:Taxonomy через MediaWiki API."""

    def __init__(self, start_node):
        self.start_node = (start_node or "").lower().strip()
        self.templates = {}
        self.template_index = {}
        self.chain_cache = {}
        self._attempted = set()
        self._lock = threading.RLock()
        self._fetch_lock = threading.Lock()

    def _register_template(self, title, content):
        meta = parse_taxonomy_template(content)
        if not meta:
            return
        title = (title or "").strip()
        if not title:
            return
        suffix = title.split(TAXONOMY_PREFIX, 1)[-1] if TAXONOMY_PREFIX in title else title
        with self._lock:
            self.templates[title] = meta
            self.template_index[suffix.lower()] = title

    def _register_alias(self, alias_title, target_title):
        with self._lock:
            meta = self.templates.get(target_title)
            if meta is None:
                return
            alias_title = (alias_title or "").strip()
            if not alias_title:
                return
            self.templates[alias_title] = meta
            suffix = alias_title.split(TAXONOMY_PREFIX, 1)[-1] if TAXONOMY_PREFIX in alias_title else alias_title
            self.template_index[suffix.lower()] = target_title

    def _has_title(self, title):
        with self._lock:
            if title in self.templates:
                return True
            suffix = title.split(TAXONOMY_PREFIX, 1)[-1] if TAXONOMY_PREFIX in title else title
            return suffix.lower() in self.template_index

    def _find_template_title(self, name):
        name = (name or "").strip()
        if not name:
            return None
        with self._lock:
            if name.startswith(TAXONOMY_PREFIX):
                if name in self.templates:
                    return name
                suffix = name[len(TAXONOMY_PREFIX):]
            else:
                direct = TAXONOMY_PREFIX + name
                if direct in self.templates:
                    return direct
                suffix = name
            return self.template_index.get(suffix.lower())

    def _fetch_templates_batch(self, titles, session, context="taxonomy"):
        data, error = api_get(session, {
            "action": "query",
            "prop": "revisions",
            "rvprop": "content",
            "rvslots": "main",
            "titles": "|".join(titles),
            "redirects": "1",
        }, context=context)
        if error or not data:
            logger.warning(f"Taxonomy fetch failed: {error or 'empty response'}")
            return
        query = data.get("query", {})
        pages = query.get("pages", [])
        redirects = query.get("redirects", [])
        normalized = query.get("normalized", [])
        for page in pages:
            if not isinstance(page, dict) or page.get("missing"):
                continue
            revisions = page.get("revisions") or []
            if not revisions:
                continue
            content = ((revisions[0].get("slots") or {}).get("main") or {}).get("content")
            if content:
                self._register_template(page.get("title"), content)
        for red in redirects or []:
            if isinstance(red, dict) and red.get("from") and red.get("to"):
                self._register_alias(red["from"], red["to"])
        for norm in normalized or []:
            if isinstance(norm, dict) and norm.get("from") and norm.get("to"):
                self._register_alias(norm["from"], norm["to"])

    def preload(self, titles, session):
        """Батчево предзагружает недостающие шаблоны Taxonomy."""
        candidates = []
        for title in titles or []:
            title = (title or "").strip()
            if not title.startswith(TAXONOMY_PREFIX):
                continue
            if title not in candidates:
                candidates.append(title)
        if not candidates:
            return

        with self._lock:
            if all(self._has_title(t) for t in candidates):
                return

        # Блокировка ждёт уже идущую загрузку, чтобы не вернуться до её завершения.
        with self._fetch_lock:
            with self._lock:
                missing = [
                    t for t in candidates
                    if not self._has_title(t) and t not in self._attempted
                ]
            if not missing:
                return
            for start in range(0, len(missing), 50):
                batch = missing[start:start + 50]
                with self._lock:
                    for title in batch:
                        self._attempted.add(title)
                self._fetch_templates_batch(batch, session)

    def _taxonomy_parent_candidates(self, raw_name):
        raw_name = str(raw_name or "").strip()
        if not raw_name or any(ch in raw_name for ch in "{}|"):
            return []
        bare = raw_name[len(TAXONOMY_PREFIX):] if raw_name.startswith(TAXONOMY_PREFIX) else raw_name
        candidates = [TAXONOMY_PREFIX + bare]
        if "/" in bare:
            candidates.append(TAXONOMY_PREFIX + bare.split("/", 1)[0])
        return candidates

    def _fetch_title_batches(self, titles, session, context="taxonomy-chain"):
        batches = [
            titles[i:i + PAGE_BATCH_SIZE]
            for i in range(0, len(titles), PAGE_BATCH_SIZE)
        ]
        if not batches:
            return
        with self._lock:
            for batch in batches:
                for title in batch:
                    self._attempted.add(title)

        use_parallel = getattr(internal_config, "USE_PARALLEL", False)
        workers = min(PREFETCH_WORKERS, len(batches)) if use_parallel else 1
        if workers <= 1:
            for idx, batch in enumerate(batches, 1):
                self._fetch_templates_batch(batch, session, context=f"{context}[{idx}/{len(batches)}]")
            return

        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_batch = {
                executor.submit(
                    self._fetch_templates_batch,
                    batch,
                    session,
                    f"{context}[{idx}/{len(batches)}]"
                ): batch
                for idx, batch in enumerate(batches, 1)
            }
            try:
                for future in as_completed(future_to_batch):
                    future.result()
            except WikiUnavailableError:
                for future in future_to_batch:
                    future.cancel()
                raise

    def preload_chains(self, names, session):
        """Батчево предзагружает стартовые шаблоны и все их цепочки предков."""
        frontier = []
        seen = set()
        for name in names or []:
            raw = str(name or "").strip()
            if not raw:
                continue
            bare = raw[len(TAXONOMY_PREFIX):] if raw.startswith(TAXONOMY_PREFIX) else raw
            candidates = [TAXONOMY_PREFIX + bare]
            if "/" in bare:
                candidates.append(TAXONOMY_PREFIX + bare.split("/", 1)[0])
            for title in candidates:
                if title not in seen:
                    seen.add(title)
                    frontier.append(title)

        processed = set()
        while frontier:
            pending = []
            for title in frontier:
                if title in processed:
                    continue
                processed.add(title)
                with self._lock:
                    known = self._has_title(title) or title in self._attempted
                if not known:
                    pending.append(title)
            if pending:
                self._fetch_title_batches(pending, session)

            next_frontier = []
            for title in frontier:
                resolved = self._find_template_title(title)
                if not resolved:
                    continue
                with self._lock:
                    meta = self.templates.get(resolved)
                if not meta:
                    continue
                suffix = resolved.split(TAXONOMY_PREFIX, 1)[-1].strip().lower().replace("_", " ")
                link_display = taxonomy_link_display(meta.get("link", "")).lower()
                if suffix == self.start_node or link_display == self.start_node:
                    continue
                same_as = meta.get("same_as") or meta.get("same as")
                next_raw = same_as if same_as else meta.get("parent", "")
                for candidate in self._taxonomy_parent_candidates(next_raw):
                    if candidate not in processed:
                        next_frontier.append(candidate)
            frontier = next_frontier

    def _ensure_single(self, name, session):
        title = self._find_template_title(name)
        if title:
            return title
        if not name:
            return None
        full_title = name if name.startswith(TAXONOMY_PREFIX) else TAXONOMY_PREFIX + name
        self.preload([full_title], session)
        return self._find_template_title(name)

    def _get_meta_by_title(self, title, session):
        if not title:
            return None
        with self._lock:
            meta = self.templates.get(title)
        if meta is not None:
            return meta
        self.preload([title], session)
        with self._lock:
            return self.templates.get(title)

    def get_meta(self, name, session):
        title = self._find_template_title(name) or self._ensure_single(name, session)
        if not title:
            return None
        return self._get_meta_by_title(title, session)

    def get_rank(self, name, session):
        meta = self.get_meta(name, session)
        if not meta:
            return ""
        return str(meta.get("rank", "")).strip().lower()

    def _resolve_parent_title(self, parent, session):
        parent = (parent or "").strip()
        if not parent:
            return None
        name = parent[len(TAXONOMY_PREFIX):] if parent.startswith(TAXONOMY_PREFIX) else parent
        if "/" in name:
            # Точный шаблон с суффиксом (например, Incertae sedis/Ornithopoda) имеет
            # собственного parent и обрабатывается как обычный узел цепочки.
            title = self._find_template_title(name) or self._ensure_single(name, session)
            if title:
                return title
            canonical = name.split("/", 1)[0]
            return self._find_template_title(canonical) or self._ensure_single(canonical, session)
        return self._find_template_title(name) or self._ensure_single(name, session)

    def chain_reaches_start(self, name, session):
        """Проверяет, встречается ли стартовый узел в цепочке предков таксона."""
        current_title = self._find_template_title(name) or self._ensure_single(name, session)
        if not current_title:
            return False

        visited = []
        visited_set = set()
        result = False
        while current_title and current_title not in visited_set:
            with self._lock:
                cached = self.chain_cache.get(current_title)
            if cached is not None:
                result = cached
                break
            visited.append(current_title)
            visited_set.add(current_title)
            meta = self._get_meta_by_title(current_title, session)
            if meta is None:
                result = False
                break

            same_as = meta.get("same_as") or meta.get("same as")
            if same_as:
                next_title = self._find_template_title(same_as.strip()) or self._ensure_single(same_as.strip(), session)
                if not next_title:
                    result = False
                    break
                current_title = next_title
                continue

            suffix = current_title.split(TAXONOMY_PREFIX, 1)[-1].strip().lower().replace("_", " ")
            if suffix == self.start_node:
                result = True
                break
            link_display = meta.get("_link_display")
            if link_display is None:
                link_display = taxonomy_link_display(meta.get("link", "")).lower()
                meta["_link_display"] = link_display
            if link_display == self.start_node:
                result = True
                break

            parent = str(meta.get("parent", "")).strip()
            if not parent:
                result = False
                break
            next_title = self._resolve_parent_title(parent, session)
            if not next_title:
                result = False
                break
            current_title = next_title

        with self._lock:
            for visited_title in visited:
                self.chain_cache[visited_title] = result
        return result


class TaxonomyScopeValidator:
    """
    Отвечает за филогенетическую валидацию таксонов.
    Проверяет, восходит ли таксон к опорному узлу internal_config.TAXONOMY_START_NODE.
    Изолирует посторонние группы (например, крокодиломорфа Smok при сборе динозавров).
    """
    def __init__(self, start_node):
        self.start_node = start_node.lower().strip()
        self.engine = TaxonomyEngine(start_node)
        self.scope_cache = {self.start_node: True}
        self.lock = threading.Lock()

    def preload_templates(self, titles, session):
        self.engine.preload(titles, session)

    def preload_chains(self, titles, session):
        self.engine.preload_chains(titles, session)

    def get_rank(self, taxon_name, session):
        return self.engine.get_rank(taxon_name, session)

    def get_meta(self, taxon_name, session):
        return self.engine.get_meta(taxon_name, session)

    def is_in_scope(self, taxon_name, session, infobox=None, alternatives=None):
        """Проверяет принадлежность таксона к целевому филогенетическому узлу."""
        names = []
        for candidate in [taxon_name] + list(alternatives or []):
            candidate = (candidate or "").strip()
            if candidate and candidate not in names:
                names.append(candidate)
        if not names:
            return False

        with self.lock:
            first_key = names[0].lower()
            if first_key in self.scope_cache:
                return self.scope_cache[first_key]

        for name in names:
            key = name.lower()
            with self.lock:
                cached = self.scope_cache.get(key)
            if cached is True:
                with self.lock:
                    self.scope_cache[first_key] = True
                return True
            if cached is False:
                continue
            if key == self.start_node:
                result = True
            else:
                result = self.engine.chain_reaches_start(name, session)
            with self.lock:
                self.scope_cache[key] = result
            if result:
                with self.lock:
                    self.scope_cache[first_key] = True
                return True

        with self.lock:
            self.scope_cache[first_key] = False
        return False


# ==============================================================================
# КЛАСС 2: ГЛАВНЫЙ КРАУЛЕР ФИЛОГЕНЕТИЧЕСКОГО ДЕРЕВА
# ==============================================================================

class TaxaTreeCrawler:
    """
    Главный оркестратор графового обхода таксономического дерева.
    Поддерживает:
    - Парсинг taxobox/subdivision из викитекста через MediaWiki API.
    - Переключение DFS (пошаговый отладочный) / BFS (быстрый многопоточный).
    """
    def __init__(self, start_url, stop_url, scope_validator, fast_mode=True):
        self.start_url = start_url
        self.stop_url = stop_url
        self.validator = scope_validator
        self.fast_mode = fast_mode

        self.target_manifest = []
        self.discovered_genera = set()
        self.visited_urls = set()
        self.total_bytes_downloaded = 0

        self.page_cache = {}
        self.missing_titles = set()

        self.data_lock = threading.Lock()
        self.log_lock = threading.Lock()

    # --------------------------------------------------------------------------
    # ПРОВЕРКА ГРАНИЦ И РАНГОВ
    # --------------------------------------------------------------------------

    def is_stop_boundary(self, url):
        """Проверяет достижение любой из стоп-границ (поддерживает список или одиночный URL)."""
        if not self.stop_url or not url:
            return False

        current_slug = unquote(urlparse(url).path.strip('/').split('/')[-1]).lower().replace('_', ' ')
        stop_list = self.stop_url if isinstance(self.stop_url, (list, tuple, set)) else [self.stop_url]

        for stop_item in stop_list:
            if not stop_item:
                continue
            stop_slug = unquote(urlparse(stop_item).path.strip('/').split('/')[-1]).lower().replace('_', ' ')
            if current_slug == stop_slug:
                return True

        return False

    def _full_species_name(self, species_text, genus_name, fallback_name):
        clean_words = re.findall(r'[A-Za-z\-]+', species_text) if species_text else []
        if genus_name and clean_words:
            specific_epithet = clean_words[-1].lower()
            if len(clean_words) >= 2 and specific_epithet == genus_name.lower():
                specific_epithet = clean_words[1].lower()
            return f"{genus_name} {specific_epithet}"
        return species_text if species_text else fallback_name

    def determine_page_rank(self, taxobox_name, params, fallback_name, session):
        """
        Определяет ранг страницы по параметрам таксобокса (аналог строк Genus:/Species:):
        1. Speciesbox / genus + species -> SPECIES (с биноминальным именем).
        2. Genus в Taxobox/Taxonomy -> GENUS.
        3. Иначе -> CLADE.
        """
        template_lower = (taxobox_name or "").lower()
        template_compact = template_lower.replace(" ", "")
        genus_param_raw = params.get("genus", "")
        species_param_raw = params.get("species", "")
        taxon_raw = params.get("taxon", "")

        genus_plain = clean_text(wikitext_to_plain(genus_param_raw))
        species_plain = clean_text(wikitext_to_plain(species_param_raw))
        taxon_plain = clean_text(wikitext_to_plain(taxon_raw))

        if "speciesbox" in template_compact or (genus_param_raw and species_param_raw):
            if genus_plain:
                genus_words = re.findall(r'[A-Za-z\-]+', genus_plain)
                genus_name = genus_words[0] if genus_words else first_word(genus_param_raw)
            else:
                taxon_words = re.findall(r'[A-Za-z\-]+', taxon_plain)
                genus_name = taxon_words[0] if taxon_words else first_word(taxon_raw)

            species_text = species_plain if species_plain else taxon_plain
            full_species = self._full_species_name(species_text, genus_name, fallback_name)
            return "SPECIES", full_species, genus_name

        if genus_plain:
            genus_words = re.findall(r'[A-Za-z\-]+', genus_plain)
            genus_name = genus_words[0] if genus_words else first_word(genus_param_raw)
            return "GENUS", genus_name or fallback_name, None

        if taxon_raw:
            for candidate in taxon_title_candidates(taxon_raw):
                meta = self.validator.get_meta(candidate, session)
                if not meta:
                    continue
                rank = str(meta.get("rank", "")).strip().lower()
                display = taxonomy_link_display(meta.get("link", "")) or clean_text(wikitext_to_plain(candidate))
                if rank == "genus":
                    genus_name = first_word(display) or fallback_name
                    return "GENUS", genus_name, None
                if rank in ("species", "subspecies"):
                    taxon_words = re.findall(r'[A-Za-z\-]+', taxon_plain or display)
                    if len(taxon_words) >= 2:
                        genus_name = taxon_words[0]
                        full_species = self._full_species_name(taxon_plain or display, genus_name, fallback_name)
                        return "SPECIES", full_species, genus_name

        return "CLADE", fallback_name, None

    # --------------------------------------------------------------------------
    # ИЗВЛЕЧЕНИЕ ДОЧЕРНИХ ТАКСОНОВ (EXTRACTION PIPELINE)
    # --------------------------------------------------------------------------

    def extract_child_taxa(self, params, links_map, is_genus_page, rank):
        """
        Главная точка входа пайплайна извлечения дочерних таксонов.
        Берёт ссылки из type_species (для рода) и subdivision таксобокса.
        """
        raw_items = []
        if rank == "GENUS" and params.get("type_species"):
            cleaned_type = strip_small_and_refs(params.get("type_species", ""))
            raw_items.extend(extract_link_items(cleaned_type, True, links_map))

        subdivision_raw = params.get("subdivision", "")
        if subdivision_raw:
            raw_items.extend(parse_subdivision_items(subdivision_raw, is_genus_page, links_map))

        # Защита от дублей ссылок на одной странице (Type species + Species) и уже посещённых URL
        items = []
        with self.data_lock:
            visited_snapshot = set(self.visited_urls)
        for it in raw_items:
            if it[0] == 'LINK':
                c_url = it[2]
                already_in_list = any(x[0] == 'LINK' and x[2] == c_url for x in items)
                if not already_in_list and c_url not in visited_snapshot:
                    items.append(it)
            else:
                items.append(it)
        return items

    # --------------------------------------------------------------------------
    # БАТЧЕВАЯ ПРЕДЗАГРУЗКА ДЛЯ БЫСТРОГО BFS
    # --------------------------------------------------------------------------

    def _prefetch_titles(self, titles, session):
        pending = []
        seen = set()
        for title in titles or []:
            title = (title or "").strip()
            if not title or title in seen:
                continue
            seen.add(title)
            if title in self.page_cache or title in self.missing_titles:
                continue
            pending.append(title)
        if not pending:
            return

        batches = [
            pending[i:i + PAGE_BATCH_SIZE]
            for i in range(0, len(pending), PAGE_BATCH_SIZE)
        ]

        def merge(batch_result):
            for requested, entry in (batch_result or {}).items():
                if entry.get("missing"):
                    self.missing_titles.add(requested)
                    continue
                if entry.get("error"):
                    continue
                self.page_cache[requested] = entry
                final_title = entry.get("title")
                if final_title and final_title not in self.page_cache:
                    self.page_cache[final_title] = entry

        use_parallel = getattr(internal_config, "USE_PARALLEL", False)
        workers = min(PREFETCH_WORKERS, len(batches)) if use_parallel else 1
        if workers <= 1:
            for idx, batch in enumerate(batches, 1):
                merge(fetch_pages_batch(session, batch, f"pages[{idx}/{len(batches)}]"))
            return

        with ThreadPoolExecutor(max_workers=workers) as executor:
            future_to_batch = {
                executor.submit(
                    fetch_pages_batch,
                    session,
                    batch,
                    f"pages[{idx}/{len(batches)}]"
                ): batch
                for idx, batch in enumerate(batches, 1)
            }
            try:
                for future in as_completed(future_to_batch):
                    merge(future.result())
            except WikiUnavailableError:
                for future in future_to_batch:
                    future.cancel()
                raise

    def _collect_speculative_child_titles(self, batch):
        titles = []
        seen = set()
        for name, url, _expected in batch:
            page_title = title_from_url(url, name)
            entry = self.page_cache.get(page_title)
            if not entry:
                continue
            if not entry.get("_taxobox_parsed"):
                wikitext = entry.get("wikitext") or ""
                if wikitext:
                    taxobox_name, taxobox_wt = extract_taxobox(wikitext)
                    params = parse_taxobox_params(taxobox_wt) if taxobox_wt else {}
                else:
                    taxobox_name, taxobox_wt, params = None, None, {}
                entry["_taxobox_parsed"] = True
                entry["_taxobox_name"] = taxobox_name
                entry["_taxobox_wt"] = taxobox_wt
                entry["_taxobox_params"] = params
            params = entry.get("_taxobox_params") or {}
            if not params:
                continue
            child_wikitext = "\n".join([
                params.get("type_species", "") or "",
                params.get("subdivision", "") or "",
            ])
            links_map = build_wikitext_link_map(child_wikitext)
            candidates = []
            if params.get("subdivision"):
                candidates.extend(parse_subdivision_items(params.get("subdivision", ""), False, links_map))
            if params.get("type_species"):
                cleaned_type = strip_small_and_refs(params.get("type_species", ""))
                candidates.extend(extract_link_items(cleaned_type, True, links_map))
            for item in candidates:
                if item[0] != "LINK":
                    continue
                c_url = item[2]
                if self.is_stop_boundary(c_url) or c_url in self.visited_urls:
                    continue
                c_title = title_from_url(c_url, item[1])
                if c_title and c_title not in seen:
                    seen.add(c_title)
                    titles.append(c_title)
        return titles

    def _preload_taxonomy_cached(self, session):
        templates = []
        seen_entries = set()
        for entry in list(self.page_cache.values()):
            if id(entry) in seen_entries:
                continue
            seen_entries.add(id(entry))
            if entry.get("_taxonomy_preloaded"):
                continue
            entry["_taxonomy_preloaded"] = True
            wikitext = entry.get("wikitext") or ""
            if not wikitext:
                entry["_taxobox_parsed"] = True
                entry["_taxobox_name"] = None
                entry["_taxobox_wt"] = None
                entry["_taxobox_params"] = {}
                continue
            if entry.get("_taxobox_parsed"):
                params = entry.get("_taxobox_params") or {}
            else:
                taxobox_name, taxobox_wt = extract_taxobox(wikitext)
                params = parse_taxobox_params(taxobox_wt) if taxobox_wt else {}
                entry["_taxobox_parsed"] = True
                entry["_taxobox_name"] = taxobox_name
                entry["_taxobox_wt"] = taxobox_wt
                entry["_taxobox_params"] = params
            if not params:
                continue
            taxon_title = clean_taxon_title(params.get("taxon", ""))
            if taxon_title:
                templates.append(TAXONOMY_PREFIX + taxon_title)
                if " " in taxon_title and not taxon_title.endswith(")"):
                    genus_word = taxon_title.split()[0]
                    if genus_word:
                        templates.append(TAXONOMY_PREFIX + genus_word)
            genus_title = clean_taxon_title(params.get("genus", ""))
            if genus_title:
                templates.append(TAXONOMY_PREFIX + genus_title)
        if templates:
            self.validator.preload_chains(templates, session)

    def _filter_prefetched_children(self, inspect_results, session):
        candidate_titles = []
        for inspect_res in inspect_results:
            if inspect_res[0] not in ("CLADE", "GENUS"):
                continue
            for item in inspect_res[4]:
                if item[0] != "LINK":
                    continue
                if self.is_stop_boundary(item[2]):
                    continue
                c_title = title_from_url(item[2], item[1])
                if c_title:
                    candidate_titles.append(c_title)
        if candidate_titles:
            self._prefetch_titles(candidate_titles, session)

        filtered = []
        for inspect_res in inspect_results:
            if inspect_res[0] not in ("CLADE", "GENUS"):
                filtered.append(inspect_res)
                continue
            kept = []
            for item in inspect_res[4]:
                if item[0] == "LINK":
                    c_title = title_from_url(item[2], item[1])
                    if not c_title:
                        continue
                    if c_title in self.missing_titles:
                        continue
                    entry = self.page_cache.get(c_title)
                    if entry is not None and entry.get("ns", 0) != 0:
                        continue
                kept.append(item)
            filtered.append(inspect_res[:4] + (kept,) + inspect_res[5:])
        return filtered

    # --------------------------------------------------------------------------
    # ЯДРО ОБРАБОТКИ СТРАНИЦЫ
    # --------------------------------------------------------------------------

    def inspect_page(self, display_name, page_url, session):
        """Запрашивает викитекст страницы и извлекает ранг, ссылки и предупреждения."""
        warnings = []

        # 1. Проверка границы ДО запроса
        if self.is_stop_boundary(page_url):
            warnings.append(('WARNING', f"CLADE (BOUNDARY STOP): {display_name}"))
            return 'STOP', display_name, page_url, None, [], warnings

        page_title = title_from_url(page_url, display_name)
        prefetched = self.page_cache.get(page_title)
        if prefetched is not None:
            parse_data = {
                "title": prefetched.get("title") or page_title,
                "templates": [],
                "links": None,
            }
            wikitext = prefetched.get("wikitext") or ""
        else:
            if page_title in self.missing_titles:
                warnings.append(('ERROR', f"Failed to fetch {page_url}: missing page"))
                return 'ERROR', display_name, page_url, None, [], warnings
            data, error = api_get(session, {
                "action": "parse",
                "page": page_title,
                "prop": "wikitext|templates|links",
                "redirects": "1",
                "disablelimitreport": "1",
                "disableeditsection": "1",
            }, context=f"parse:{page_title}")
            if error or not data:
                warnings.append(('ERROR', f"Failed to fetch {page_url}: {error or 'empty response'}"))
                return 'ERROR', display_name, page_url, None, [], warnings
            if data.get("error"):
                err_info = data["error"].get("info") or data["error"].get("code") or "API error"
                warnings.append(('ERROR', f"Failed to fetch {page_url}: {err_info}"))
                return 'ERROR', display_name, page_url, None, [], warnings

            parse_data = data.get("parse") or {}
            wikitext = parse_data.get("wikitext") or ""

        # 2. Определение канонического URL
        actual_title_raw = (parse_data.get("title") or page_title).strip()
        actual_title = clean_text(actual_title_raw)
        final_url = url_from_title(actual_title_raw) or page_url

        # 3. Фиксация редиректа
        if final_url != page_url:
            warnings.append(('WARNING', f"REDIRECT: {page_title} -> {actual_title_raw} ({final_url})"))

        # 4. Проверка границы ПОСЛЕ редиректа
        if self.is_stop_boundary(final_url):
            warnings.append(('WARNING', f"CLADE (BOUNDARY STOP): {actual_title}"))
            return 'STOP', actual_title, final_url, None, [], warnings

        # Таксобокс
        if prefetched is not None and prefetched.get("_taxobox_parsed"):
            taxobox_name = prefetched.get("_taxobox_name")
            taxobox_wt = prefetched.get("_taxobox_wt")
            params = prefetched.get("_taxobox_params") or {}
        else:
            taxobox_name, taxobox_wt = extract_taxobox(wikitext)
            params = parse_taxobox_params(taxobox_wt) if taxobox_wt else {}
        if not taxobox_name or not taxobox_wt:
            return 'NO_INFOBOX', display_name, final_url, None, [], warnings

        # Предзагрузка цепочки Template:Taxonomy из списка шаблонов страницы
        taxonomy_titles = []
        for tmpl in parse_data.get("templates", []) or []:
            if isinstance(tmpl, dict):
                title = tmpl.get("title") or ""
                if title.startswith(TAXONOMY_PREFIX):
                    taxonomy_titles.append(title)
        taxon_raw = params.get("taxon", "")
        taxon_plain = clean_text(wikitext_to_plain(taxon_raw))
        if taxon_plain:
            taxonomy_titles.append(TAXONOMY_PREFIX + taxon_plain)
        self.validator.preload_templates(taxonomy_titles, session)

        # 5. Определение ранга и валидация скоупа
        rank, actual_name, parent_genus = self.determine_page_rank(
            taxobox_name, params, actual_title, session
        )

        taxon_to_check = parent_genus if parent_genus else actual_name
        scope_candidates = []
        if rank == "SPECIES":
            if params.get("genus"):
                scope_candidates.extend(taxon_title_candidates(params.get("genus", "")))
            elif parent_genus:
                scope_candidates.extend(taxon_title_candidates(parent_genus))
        else:
            if taxon_raw:
                scope_candidates.extend(taxon_title_candidates(taxon_raw))
            if params.get("genus"):
                for candidate in taxon_title_candidates(params.get("genus", "")):
                    if candidate not in scope_candidates:
                        scope_candidates.append(candidate)
        if not scope_candidates:
            if parent_genus:
                scope_candidates.extend(taxon_title_candidates(parent_genus))
            if not scope_candidates:
                scope_candidates = [taxon_to_check]

        scope_name = scope_candidates[0]
        alternatives = []
        for candidate in scope_candidates[1:] + [parent_genus, actual_name, taxon_plain, actual_title, first_word(taxon_raw)]:
            if candidate and candidate != scope_name and candidate not in alternatives:
                alternatives.append(candidate)
        if not self.validator.is_in_scope(scope_name, session, alternatives=alternatives):
            warnings.append(('WARNING', f"OUT OF SCOPE: {taxon_to_check} ({internal_config.TAXONOMY_START_NODE} not in taxonomy)"))
            return 'OUT_OF_SCOPE', actual_name, final_url, None, [], warnings

        # 6. Извлечение дочерних элементов через Extraction Pipeline
        is_genus = (rank == "GENUS")
        if prefetched is not None:
            child_wikitext = "\n".join([
                params.get("type_species", "") or "",
                params.get("subdivision", "") or "",
            ])
            links_map = build_wikitext_link_map(child_wikitext)
        else:
            links_map = build_link_map(parse_data.get("links", []))
        child_items = self.extract_child_taxa(params, links_map, is_genus, rank)

        return rank, actual_name, final_url, parent_genus, child_items, warnings

    def handle_page_result(self, orig_name, orig_url, expected_genus, inspect_res):
        """
        Единая регистрация результатов (общая для DFS и BFS):
        Логирование, отсечение омонимов и подготовка дочерних задач.
        """
        rank, actual_name, final_url, parent_genus, child_items, warnings = inspect_res

        # Вывод предупреждений
        with self.log_lock:
            for level, msg in warnings:
                if level == 'WARNING':
                    logger.warning(msg)
                elif level == 'ERROR':
                    logger.error(msg)

        if rank in ['STOP', 'ERROR', 'NO_INFOBOX', 'OUT_OF_SCOPE']:
            with self.data_lock:
                self.visited_urls.add(orig_url)
                if final_url:
                    self.visited_urls.add(final_url)
            return []

        # Защита от повторного входа после редиректа
        if final_url in self.visited_urls and orig_url != final_url:
            with self.log_lock:
                logger.warning(f"CLADE (ALREADY VISITED): {actual_name}")
            with self.data_lock:
                self.visited_urls.add(orig_url)
            return []

        # Защита от омонимов (переход со страницы рода на чужой таксон)
        if expected_genus:
            is_foreign_clade = (rank == "CLADE")
            is_foreign_genus = (rank == "GENUS" and actual_name.lower() != expected_genus.lower())
            is_foreign_species = (rank == "SPECIES" and parent_genus and parent_genus.lower() != expected_genus.lower())

            if is_foreign_clade or is_foreign_genus or is_foreign_species:
                with self.log_lock:
                    logger.warning(f"OUT OF SCOPE (HOMONYM COLLISION): {expected_genus} -> {actual_name} ({final_url})")
                return []

        next_tasks = []
        with self.data_lock:
            self.visited_urls.add(orig_url)
            self.visited_urls.add(final_url)

            # Сохранение результатов
            if rank == "SPECIES":
                final_page_title = title_from_url(final_url, actual_name)
                resolved_to_parent_genus = (
                    bool(parent_genus)
                    and final_page_title.strip().lower() == parent_genus.strip().lower()
                )
                requested_genus_redirect = bool(parent_genus) and orig_name.lower() == parent_genus.lower()
                if resolved_to_parent_genus or requested_genus_redirect:
                    if parent_genus in self.discovered_genera:
                        with self.log_lock:
                            logger.warning(f"GENUS (ALREADY VISITED): {parent_genus}")
                    else:
                        self.discovered_genera.add(parent_genus)
                        with self.log_lock:
                            logger.info(f"GENUS: {parent_genus} ({final_url})")
                        self.target_manifest.append({'taxon': parent_genus, 'url': final_url, 'rank': 'genus'})
                else:
                    with self.log_lock:
                        logger.info(f"SPECIES: {actual_name} ({final_url})")
                    self.target_manifest.append({'taxon': actual_name, 'url': final_url, 'rank': 'species'})
                    if parent_genus and parent_genus not in self.discovered_genera:
                        parent_url = url_from_title(parent_genus)
                        if parent_url and parent_url not in self.visited_urls:
                            next_tasks.append(('LINK', parent_genus, parent_url, parent_genus))

            elif rank == "GENUS":
                if actual_name in self.discovered_genera:
                    with self.log_lock:
                        logger.warning(f"GENUS (ALREADY VISITED): {actual_name}")
                else:
                    self.discovered_genera.add(actual_name)
                    with self.log_lock:
                        logger.info(f"GENUS: {actual_name} ({final_url})")
                    self.target_manifest.append({'taxon': actual_name, 'url': final_url, 'rank': 'genus'})

            elif rank == "CLADE":
                with self.log_lock:
                    if final_url != orig_url:
                        logger.info(f"CLADE: {orig_name} -> {final_url}")
                    else:
                        logger.info(f"CLADE: {orig_name} ({final_url})")

            # Подготовка задач
            if rank in ["CLADE", "GENUS"]:
                next_expected = actual_name if rank == "GENUS" else expected_genus
                for item in child_items:
                    if item[0] == 'LINK':
                        c_name, c_url = item[1], item[2]
                        if self.is_stop_boundary(c_url):
                            with self.log_lock:
                                logger.warning(f"CLADE (BOUNDARY STOP): {c_name}")
                            continue
                        if c_url in self.visited_urls:
                            next_tasks.append(('ALREADY_VISITED', c_name, c_url, None))
                            continue
                        next_tasks.append(('LINK', c_name, c_url, next_expected))
                    elif item[0] == 'NO_LINK':
                        next_tasks.append(('NO_LINK', item[1], None, None))

            if not config.BRIEF_CONSOLE:
                self._progress_written = True
                sys.stdout.write(f"\rDiscovered: [Genera: {len(self.discovered_genera)}] [Pages: {len(self.target_manifest)}]")
                sys.stdout.flush()

        return next_tasks

    # --------------------------------------------------------------------------
    # ДИСПЕТЧЕРЫ ОБХОДА (DFS / BFS)
    # --------------------------------------------------------------------------

    def _dfs_crawl(self, display_name, page_url, session, expected_genus=None):
        """Синхронный пошаговый обход в глубину (DFS) для точной отладки."""
        if self.is_stop_boundary(page_url):
            logger.warning(f"CLADE (BOUNDARY STOP): {display_name}")
            return

        if page_url in self.visited_urls:
            logger.warning(f"CLADE (ALREADY VISITED): {display_name}")
            return

        inspect_res = self.inspect_page(display_name, page_url, session)
        next_tasks = self.handle_page_result(display_name, page_url, expected_genus, inspect_res)

        for task_type, c_name, c_url, next_exp in next_tasks:
            if task_type == 'LINK':
                self._dfs_crawl(c_name, c_url, session, next_exp)
            elif task_type == 'NO_LINK':
                logger.warning(f"CLADE (NO LINK): {c_name}")
            elif task_type == 'ALREADY_VISITED':
                logger.warning(f"CLADE (ALREADY VISITED): {c_name}")

    def _bfs_crawl(self, root_name, start_url, session):
        """Быстрый батчевый BFS: страницы грузятся пачками по 50 через action=query."""
        queue = [(root_name, start_url, None)]
        self.visited_urls.add(start_url)

        while queue:
            batch = []
            while queue and len(batch) < BFS_BATCH_SIZE:
                batch.append(queue.pop(0))

            batch_titles = []
            for name, url, _expected in batch:
                page_title = title_from_url(url, name)
                if page_title:
                    batch_titles.append(page_title)
            self._prefetch_titles(batch_titles, session)
            speculative_titles = self._collect_speculative_child_titles(batch)
            use_parallel = getattr(internal_config, "USE_PARALLEL", False)
            if speculative_titles and use_parallel:
                with ThreadPoolExecutor(max_workers=2) as executor:
                    tax_future = executor.submit(self._preload_taxonomy_cached, session)
                    pages_future = executor.submit(self._prefetch_titles, speculative_titles, session)
                    for future in (tax_future, pages_future):
                        try:
                            future.result()
                        except WikiUnavailableError:
                            raise
                        except Exception as e:
                            logger.error(f"Prefetch task error: {e}")
            else:
                self._preload_taxonomy_cached(session)
                if speculative_titles:
                    self._prefetch_titles(speculative_titles, session)

            inspected = []
            for orig_name, orig_url, exp_genus in batch:
                try:
                    inspect_res = self.inspect_page(orig_name, orig_url, session)
                except WikiUnavailableError:
                    raise
                except Exception as e:
                    logger.error(f"Task error on {orig_url}: {e}")
                    continue
                inspected.append((orig_name, orig_url, exp_genus, inspect_res))

            filtered_results = self._filter_prefetched_children(
                [item[3] for item in inspected],
                session
            )

            for (orig_name, orig_url, exp_genus, _old_res), inspect_res in zip(inspected, filtered_results):
                next_tasks = self.handle_page_result(orig_name, orig_url, exp_genus, inspect_res)

                with self.data_lock:
                    for task_type, c_name, c_url, next_exp in next_tasks:
                        if task_type == 'LINK':
                            if not any(q[1] == c_url for q in queue):
                                self.visited_urls.add(c_url)
                                queue.append((c_name, c_url, next_exp))
                        elif task_type == 'NO_LINK':
                            with self.log_lock:
                                logger.warning(f"CLADE (NO LINK): {c_name}")
                        elif task_type == 'ALREADY_VISITED':
                            with self.log_lock:
                                logger.warning(f"CLADE (ALREADY VISITED): {c_name}")

    # --------------------------------------------------------------------------
    # ЗАПУСК И ЭКСПОРТ
    # --------------------------------------------------------------------------

    def run(self):
        """Главная точка запуска краулера."""
        global last_api_request, total_bytes_downloaded

        if config.BRIEF_CONSOLE:
            print("FETCH_TAXA_LIST...", end=" ", flush=True)
        else:
            print("Starting script: FETCH_TAXA_LIST")

        logger.info("--- SCRIPT START: FETCH_TAXA_LIST ---")
        logger.info(f"Research Mode: {internal_config.ACTIVE_MODE}")
        logger.info(f"Start URL: {self.start_url}")
        if isinstance(self.stop_url, (list, tuple)):
            logger.info(f"Stop URLs: {', '.join(self.stop_url)}")
        else:
            logger.info(f"Stop URL: {self.stop_url if self.stop_url else 'None'}")

        session = requests.Session()
        session.headers.update(HEADERS)
        if getattr(internal_config, 'USE_PARALLEL', False) and self.fast_mode:
            adapter = requests.adapters.HTTPAdapter(pool_connections=internal_config.MAX_WORKERS, pool_maxsize=internal_config.MAX_WORKERS)
            session.mount('https://', adapter)

        with api_lock:
            last_api_request = 0.0
        with bytes_lock:
            total_bytes_downloaded = 0

        root_name = unquote(urlparse(self.start_url).path.strip('/').split('/')[-1]).replace('_', ' ')

        # 1. Режим кастомного списка (готовый CSV формата taxon;url)
        if config.USE_CUSTOM_LIST:
            if not os.path.exists(CUSTOM_LIST_PATH):
                msg = f"Custom list file not found: {CUSTOM_LIST_PATH}"
                logger.error(msg)
                print(f"[ERROR] {msg}")
                return False

            logger.info(f"Custom list mode active: loading {CUSTOM_LIST_PATH}")
            with open(CUSTOM_LIST_PATH, 'r', encoding='utf-8-sig') as f:
                reader = csv.DictReader(f, delimiter=';')
                for row in reader:
                    taxon = (row.get('taxon') or '').strip()
                    url = (row.get('url') or '').strip()
                    if taxon and url:
                        self.target_manifest.append({'taxon': taxon, 'url': url})
        else:
            # 2. Обход дерева
            if self.fast_mode:
                self._bfs_crawl(root_name, self.start_url, session)
            else:
                self._dfs_crawl(root_name, self.start_url, session)

        with bytes_lock:
            self.total_bytes_downloaded = total_bytes_downloaded

        if not config.BRIEF_CONSOLE:
            if getattr(self, "_progress_written", False):
                print()
            print("Discovery completed.")

        # 1. Логируем завершение обнаружения на двух отдельных строках
        logger.info("Discovery finished.")
        logger.info(f"Total target pages found: {len(self.target_manifest)}")

        # 2. Логируем размер скачанных данных (только в лог)
        size_mb = self.total_bytes_downloaded / (1024 * 1024)
        size_report = f"Total data downloaded: {size_mb:.2f} MB"
        logger.info(size_report)

        # 3. И только потом сохраняем файл и пишем в лог, куда сохранили
        os.makedirs(os.path.dirname(TARGET_PAGES_CSV), exist_ok=True)
        try:
            with open(TARGET_PAGES_CSV, 'w', newline='', encoding='utf-8-sig') as f:
                writer = csv.writer(f, delimiter=';')
                writer.writerow(["taxon", "url"])
                for row in self.target_manifest:
                    writer.writerow([row['taxon'], row['url']])
            logger.info(f"Target pages saved to: {os.path.abspath(TARGET_PAGES_CSV)}")
        except Exception as e:
            logger.error(f"Failed to save {TARGET_PAGES_CSV}: {e}")
            print(f"[ERROR] Failed to save {TARGET_PAGES_CSV}: {e}")
            return False

        # 4. Вывод в консоль
        if config.BRIEF_CONSOLE:
            print(f"{len(self.target_manifest)} targets discovered")
        else:
            print(f"Target pages found: {len(self.target_manifest)}")
            print(f"Target pages saved to: {os.path.abspath(TARGET_PAGES_CSV)}")
            print("Script ended: FETCH_TAXA_LIST")

        logger.info("--- SCRIPT END: FETCH_TAXA_LIST ---")
        return True


# ==============================================================================
# ТОЧКА ВХОДА (ENTRY POINT)
# ==============================================================================

def main():
    validator = TaxonomyScopeValidator(start_node=internal_config.TAXONOMY_START_NODE)
    crawler = TaxaTreeCrawler(
        start_url=START_PAGE,
        stop_url=STOP_PAGE,
        scope_validator=validator,
        fast_mode=FAST_CRAWL
    )
    try:
        ok = crawler.run()
        if not ok:
            sys.exit(1)
    except WikiUnavailableError as e:
        logger.error(str(e))
        print(f"\n[ERROR] {e}", flush=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
