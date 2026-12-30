import sys
sys.dont_write_bytecode = True  # Сначала запрещаем
import requests
from bs4 import BeautifulSoup
import os
import re
import csv
import logging
import time
from urllib.parse import urlparse, unquote
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

# --- ПУТИ И НАСТРОЙКИ ---
WIKI_URL = internal_config.GEO_WIKI_URL
API_URL = f"{internal_config.BASE_WIKI_URL}/w/api.php"
PAGE_TITLE = unquote(urlparse(WIKI_URL).path.split("/wiki/", 1)[-1]).replace("_", " ").strip()
HEADERS = {
    'User-Agent': f'PrehistoricFaunaLibraryCollector/1.0 ({internal_config.USER_AGENT_CONTACT})'
}

WIKI_TIMEOUT = 20
MAX_API_ATTEMPTS = 6
WIKI_UNAVAILABLE_AFTER = 5
MIN_API_INTERVAL = 0.1
last_api_request = 0.0
total_bytes_downloaded = 0
site_failure_count = 0
site_unavailable_reason = None

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

GEO_OUTPUT_FILE = os.path.join(BASE_DIR, internal_config.GEOCHRONOLOGY_REF_CSV)

# Настройка логов
LOG_FILE = os.path.join(internal_config.LOGS_DIR, "fetch_geochronology.log")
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


class WikiUnavailableError(RuntimeError):
    pass


def _check_wiki_available():
    if site_unavailable_reason:
        raise WikiUnavailableError(site_unavailable_reason)


def _mark_wiki_reachable():
    global site_failure_count
    if not site_unavailable_reason:
        site_failure_count = 0


def _mark_wiki_failure(context, reason):
    global site_failure_count, site_unavailable_reason
    if site_unavailable_reason:
        raise WikiUnavailableError(site_unavailable_reason)
    site_failure_count += 1
    if site_failure_count >= WIKI_UNAVAILABLE_AFTER:
        site_unavailable_reason = (
            f"Wikipedia is not responding after {site_failure_count} consecutive failed attempts "
            f"(last error: {context}: {reason}). Try again later."
        )
        raise WikiUnavailableError(site_unavailable_reason)


def api_get(session, params, context="API"):
    global last_api_request, total_bytes_downloaded
    request_params = dict(params)
    request_params.setdefault("format", "json")
    request_params.setdefault("formatversion", "2")
    last_reason = "unknown"

    for attempt in range(1, MAX_API_ATTEMPTS + 1):
        _check_wiki_available()
        try:
            wait = MIN_API_INTERVAL - (time.monotonic() - last_api_request)
            if wait > 0:
                time.sleep(wait)
            last_api_request = time.monotonic()

            response = session.get(API_URL, params=request_params, timeout=WIKI_TIMEOUT)
            total_bytes_downloaded += len(response.content)

            if response.status_code == 429:
                _mark_wiki_reachable()
                retry_after = response.headers.get("Retry-After")
                if retry_after and str(retry_after).strip().isdigit():
                    wait = max(5, min(int(retry_after), 60))
                else:
                    wait = min(60, 5 * attempt)
                last_reason = "HTTP 429 (rate limited)"
                logging.warning(f"{context}: HTTP 429 (attempt {attempt}/{MAX_API_ATTEMPTS}), waiting {wait}s")
                if attempt < MAX_API_ATTEMPTS:
                    time.sleep(wait)
                continue
            if response.status_code >= 500:
                last_reason = f"HTTP {response.status_code}"
                wait = min(30, 3 * attempt)
                logging.warning(f"{context}: HTTP {response.status_code} (attempt {attempt}/{MAX_API_ATTEMPTS}), waiting {wait}s")
                _mark_wiki_failure(context, last_reason)
                if attempt < MAX_API_ATTEMPTS:
                    time.sleep(wait)
                continue
            if response.status_code != 200:
                last_reason = f"HTTP {response.status_code}"
                logging.warning(f"{context}: HTTP {response.status_code}")
                _mark_wiki_failure(context, last_reason)
                return None, last_reason
            try:
                data = response.json()
            except ValueError:
                last_reason = "invalid JSON response"
                logging.warning(f"{context}: invalid JSON response")
                _mark_wiki_failure(context, last_reason)
                return None, last_reason
            if "error" in data:
                api_error = data["error"]
                code = api_error.get("code", "unknown")
                info = api_error.get("info", "")
                last_reason = f"API error: {code}: {info}"
                logging.warning(f"{context}: {last_reason}")
                if code in ("maxlag", "ratelimited", "readonly"):
                    _mark_wiki_reachable()
                    if attempt < MAX_API_ATTEMPTS:
                        time.sleep(min(30, 5 * attempt))
                    continue
                _mark_wiki_failure(context, last_reason)
                return None, last_reason
            warnings = data.get("warnings")
            if warnings:
                logging.warning(f"{context}: API warnings: {warnings}")
            _mark_wiki_reachable()
            return data, None
        except WikiUnavailableError:
            raise
        except Exception as e:
            last_reason = f"{type(e).__name__}: {e}"
            logging.warning(f"{context}: API error (attempt {attempt}/{MAX_API_ATTEMPTS}): {last_reason}")
            _mark_wiki_failure(context, last_reason)
            if attempt < MAX_API_ATTEMPTS:
                time.sleep(min(15, 2 * attempt))
    return None, last_reason


def is_clean_name(text):
    """Проверяет, является ли текст названием, а не описанием событий."""
    if not text or text in ["-", ""]: return False
    
    # Геологические названия могут содержать / (Upper/Late) или () (formerly...)
    # Но они не должны быть слишком длинными (описания событий обычно > 60 символов)
    if len(text) > 60: 
        return False
        
    # Если в тексте слишком много слов - это описание
    if len(text.split()) > 5: 
        return False
        
    # Ключевые слова, которые характерны для описаний событий, а не для названий
    bad_words = ["evolve", "climate", "volcanism", "occurs", "starts", "forms", "extinct"]
    if any(word in text.lower() for word in bad_words):
        return False
        
    return True

def fetch_geochronology():
    global total_bytes_downloaded
    logging.info("--- SCRIPT START: FETCH_GEOCHRONOLOGY ---")
    if config:
        logging.info("Configuration loaded successfully")
    else:
        logging.error("Configuration loading failed")

    if config.BRIEF_CONSOLE:
        print("FETCH_GEOCHRONOLOGY...", end=" ", flush=True)
    else:
        print("Starting script: FETCH_GEOCHRONOLOGY")

    logging.info(f"Connecting to: {WIKI_URL} (via Wikimedia API)")
    total_bytes_downloaded = 0
    session = requests.Session()
    session.headers.update(HEADERS)

    try:
        data, error = api_get(session, {
            "action": "parse",
            "page": PAGE_TITLE,
            "prop": "text|revid|displaytitle",
            "disablelimitreport": "1",
            "redirects": "1",
        }, context="geochronology parse")
    except WikiUnavailableError as e:
        logging.error(str(e))
        print(f"[ERROR] {e}", flush=True)
        return False

    if not data or error or "parse" not in data:
        msg = f"Connection error: {error or 'empty API response'}"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    parse_data = data["parse"]
    html_text = parse_data.get("text")
    if isinstance(html_text, dict):
        html_text = html_text.get("*")
    if not html_text:
        msg = "API ERROR: parsed HTML text is empty"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    revid = parse_data.get("revid")
    resolved_title = parse_data.get("title", PAGE_TITLE)
    logging.info(
        f"Successfully connected to Wikipedia: page '{resolved_title}', revision {revid}, "
        f"{len(html_text)} HTML chars"
    )

    soup = BeautifulSoup(html_text, 'html.parser')
    table = soup.find('table', class_='sticky-header')
    if not table:
        logging.error("HTML ERROR: Geologic time table (sticky-header) not found")
        print("[ERROR] Geologic time table (sticky-header) not found")
        return False

    rows = table.find_all('tr')
    
    # Сразу оставляем только те строки, которые являются данными (не пустые и не шапка)
    data_rows = [tr for tr in rows if tr.find_all('td')]
    
    total_data = len(data_rows)
    # Матрицу строим по размеру чистых данных
    grid = [[None for _ in range(7)] for _ in range(total_data)]
    
    logging.info(f"HTML: Building virtual matrix for {total_data} data rows")

    # 1. ЗАПОЛНЕНИЕ МАТРИЦЫ
    r_idx = 0
    for tr in data_rows: # Итерируем только по данным
        cells = tr.find_all(['td', 'th'])

        c_idx = 0
        for cell in cells:
            while c_idx < 7 and grid[r_idx][c_idx] is not None:
                c_idx += 1
            if c_idx >= 7: break

            for sup in cell.find_all('sup'): sup.decompose()
            val = cell.get_text(" ", strip=True)
            
            rs = int(cell.get('rowspan') or 1)
            cs = int(cell.get('colspan') or 1)

            for r in range(rs):
                for c in range(cs):
                    if r_idx + r < len(grid) and c_idx + c < 7:
                        grid[r_idx + r][c_idx + c] = val
            c_idx += cs
        
        r_idx += 1
        # Счетчик в консоли (теперь будет [117/117])
        if not config.BRIEF_CONSOLE:
            sys.stdout.write(f"\rBuilding matrix... [{r_idx}/{total_data}]")
            sys.stdout.flush()

    if not config.BRIEF_CONSOLE:
        print()
    logging.info("Matrix built successfully")

    # 2. ИЗВЛЕЧЕНИЕ И ОЧИСТКА
    final_results = []
    logging.info("Starting data extraction and cleaning")

    for row_data in grid:
        if not row_data or row_data[0] is None or "Eonothem" in row_data[0]: continue
        
        # Предварительная очистка имен
        eon = row_data[0] if is_clean_name(row_data[0]) else MISSING_VAL
        era = row_data[1] if is_clean_name(row_data[1]) else MISSING_VAL
        period = row_data[2] if is_clean_name(row_data[2]) else MISSING_VAL
        epoch = row_data[3] if is_clean_name(row_data[3]) else MISSING_VAL
        stage = row_data[4] if is_clean_name(row_data[4]) else MISSING_VAL
        age_raw = row_data[6]

        def clean_val(t):
            if not t or t == "-": return MISSING_VAL
            t = re.sub(r'\(.*?\)', '', t)
            t = t.replace("'", "").replace('"', '').replace('[', '').replace(']', '')
            if '/' in t:
                parts = [p.strip() for p in t.split('/')]
                for p in ["Early", "Middle", "Late"]:
                    if p in parts: return p
                return parts[-1]
            return t.strip()

        eon, era, period, epoch, stage = map(clean_val, [eon, era, period, epoch, stage])

        if stage.lower() == epoch.lower() or stage.lower() == period.lower(): stage = "-"
        if epoch.lower() == period.lower() or epoch.lower() == era.lower(): epoch = "-"
        if period.lower() == era.lower(): period = "-"

        age_val, uncertainty = MISSING_VAL, MISSING_VAL
        if age_raw and any(c.isdigit() for c in age_raw):
            age_source = age_raw
        else:
            age_source = " ".join(v or "" for v in row_data)
        age_source = age_source.replace(',', '').replace('−', '-').replace('–', '-')

        age_match = re.search(r'(\d+\.?\d*)', age_source)
        if age_match: age_val = age_match.group(1)
        
        error_match = re.search(r'±\s*(\d+\.?\d*)', age_source)
        if error_match: uncertainty = error_match.group(1)

        if stage in ["Stage / Age", "Stage", "Age"]: continue
        if eon == "-" and era == "-" and stage == "-": continue
        
        if final_results and final_results[-1]['stage'] == stage and final_results[-1]['start_ma'] == age_val:
            continue

        item = {
            'eon': eon, 'era': era, 'period': period,
            'epoch': epoch, 'stage': stage, 
            'start_ma': age_val, 'uncertainty': uncertainty
        }
        final_results.append(item)
        logging.info(f"{period} | {epoch} | {stage} | {age_val}")

    # 3. ЗАВЕРШЕНИЕ И СОХРАНЕНИЕ
    if not config.BRIEF_CONSOLE:
        sys.stdout.write('\r' + ' ' * 40 + '\r')
        sys.stdout.flush()
        print("Discovery completed.")
    logging.info("Discovery completed.")

    if not final_results:
        msg = "Parsing error: no geological units extracted"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    size_mb = total_bytes_downloaded / (1024 * 1024)
    size_report = f"Total data downloaded: {size_mb:.2f} MB"
    count_msg = f"Total geological units found: {len(final_results)}"

    # [!] В логе: сначала количество найденных единиц, затем размер скачанных данных
    logging.info(count_msg)
    logging.info(size_report)

    # [!] В консоли: только количество (без размера данных)
    if config.BRIEF_CONSOLE:
        print(f"{len(final_results)} geological units loaded")
    else:
        print(count_msg)

    if not save_geodata_to_csv(final_results, GEO_OUTPUT_FILE):
        return False

    if not config.BRIEF_CONSOLE:
        print("Script ended: FETCH_GEOCHRONOLOGY")
    logging.info("--- SCRIPT END: FETCH_GEOCHRONOLOGY ---")
    return True

def save_geodata_to_csv(results, filename):
    """Сохраняет геохронологию в CSV атомарно."""
    keys = ["eon", "era", "period", "epoch", "stage", "start_ma", "uncertainty"]
    tmp_path = f"{filename}.tmp"
    try:
        os.makedirs(os.path.dirname(filename), exist_ok=True)
        with open(tmp_path, 'w', newline='', encoding='utf-8-sig') as f:
            writer = csv.DictWriter(f, fieldnames=keys, delimiter=';')
            writer.writeheader()
            writer.writerows(results)
        os.replace(tmp_path, filename)
        
        path_msg = f"Geochronology ref saved to {os.path.abspath(filename)}"
        if not config.BRIEF_CONSOLE:
            print(path_msg)
        logging.info(path_msg)
        return True
    except Exception as e:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except OSError:
                pass
        err_msg = f"FILES: ERROR (CSV export failed: {e})"
        logging.error(err_msg)
        print(f"[ERROR] {err_msg}")
        return False

if __name__ == "__main__":
    sys.exit(0 if fetch_geochronology() else 1)
