import sys
sys.dont_write_bytecode = True

import os
import re
import csv
import time
import logging
from urllib.parse import urljoin, urlparse, unquote

import requests
from bs4 import BeautifulSoup

# Подтягиваем конфигурацию проекта
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))
import config
import internal_config
import local_settings

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
DATA_ROOT = os.path.join(BASE_DIR, internal_config.TABLES_DIR)

# Вход — промежуточный CSV от sync_geostages.py; выход — единый финальный CSV
# со всеми научными полями (включая обогащение Paleofile), который получает
# audit_tool.py. Отдельный paleofile_data.csv больше не создаётся.
INPUT_SYNCED_CSV = os.path.join(DATA_ROOT, "synced_fauna.csv")
INPUT_RAW_CSV = os.path.join(DATA_ROOT, "raw_fauna.csv")
OUTPUT_CSV = os.path.join(DATA_ROOT, "final_fauna.csv")

LOG_FILE = os.path.join(internal_config.LOGS_DIR, "parse_paleofile.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

PALEOFIL_BASE = internal_config.PALEOFIL_BASE_URL
PALEOFIL_TAXALIST_PAGE = internal_config.PALEOFIL_TAXALIST_PAGE
PALEOFIL_MODE_SETTINGS = internal_config.PALEOFIL_SETTINGS.get(config.RESEARCH_MODE, {})

USER_EMAIL = getattr(local_settings, "USER_EMAIL", "")
HEADERS = {"User-Agent": f"PrehistoricFaunaLibrary/2.0 (mailto:{USER_EMAIL})"}

REQUEST_TIMEOUT = 30
REQUEST_RETRIES = 2
MISSING_VAL = "-"

total_bytes_downloaded = 0

TARGET_COLUMNS = [
    "genus", "species", "holotype", "horizon",
    "paleofile_source", "paleofile_status",
]

FIELD_KEY_TO_LABELS = internal_config.PALEOFIL_FIELD_KEY_TO_LABELS
FIELD_BOUNDARY_LABELS = internal_config.PALEOFIL_FIELD_BOUNDARY_LABELS


def setup_logger():
    logging.basicConfig(
        level=logging.INFO,
        format='%(asctime)s [%(levelname)s] %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S',
        filename=LOG_FILE,
        filemode='w',
        encoding='utf-8',
    )
    return logging.getLogger("parse_paleofile")


def clean_value(value):
    s = str(value if value is not None else "").strip()
    return "" if s == MISSING_VAL else s


def collapse_ws(text):
    return " ".join(str(text or "").split())


def decode_html(content, content_type):
    """Paleofile is an old ISO-8859-1 site; newer pages may carry UTF-8."""
    encoding = None
    meta = re.search(br'charset=["\']?([\w-]+)', content[:4096], re.IGNORECASE)
    if meta:
        encoding = meta.group(1).decode("ascii", "ignore")

    if not encoding:
        header_match = re.search(r'charset=([\w-]+)', content_type or "", re.IGNORECASE)
        if header_match:
            encoding = header_match.group(1)

    encoding = encoding or "iso-8859-1"
    try:
        return content.decode(encoding, errors="replace")
    except LookupError:
        return content.decode("iso-8859-1", errors="replace")


def flatten_html(raw_html):
    """Turns an old malformed Paleofile page into clean line-oriented text."""
    soup = BeautifulSoup(raw_html, "html.parser")

    for tag in soup.find_all(["script", "style"]):
        tag.decompose()

    for br in soup.find_all("br"):
        br.replace_with("\n")

    for block in soup.find_all(["p", "blockquote", "tr", "div", "table"]):
        block.insert_before("\n")
        block.insert_after("\n")

    text = soup.get_text("")
    text = text.replace("\r", "")
    text = re.sub(r'[ \t]+', ' ', text)
    text = re.sub(r'\n[ \t]+', '\n', text)
    text = re.sub(r'\n{2,}', '\n', text)
    return text.strip()


def field_pattern(labels):
    label_pattern = "|".join(re.escape(label) for label in labels)
    boundary_pattern = "|".join(re.escape(label) for label in FIELD_BOUNDARY_LABELS)
    return re.compile(
        r'(?i)(?<![A-Za-z])(' + label_pattern + r')\s*:\s*'
        r'(.*?)'
        r'(?=\s*(?:' + boundary_pattern + r')\s*:|\Z)',
        re.DOTALL,
    )


def extract_field(block, labels):
    """Extracts the first field value up to the next known Paleofile label."""
    match = field_pattern(labels).search(block)
    if not match:
        return MISSING_VAL

    value = collapse_ws(match.group(2))
    return value if value else MISSING_VAL


def clean_horizon(value):
    value = collapse_ws(value)
    value = re.sub(r'\s*\.+\s*$', '', value)
    return value.strip()


HORIZON_MODIFIERS = {
    "upper", "lower", "middle", "late", "early", "latest", "earliest",
    "uppermost", "lowermost", "base", "top", "part", "of", "the", "unit",
    "member", "members",
    "cretaceous", "jurassic", "triassic", "permian", "carboniferous",
    "devonian", "silurian", "ordovician", "cambrian", "paleogene",
    "neogene", "quaternary", "tertiary",
}

FORMATION_RE = re.compile(
    r'\b([A-Z][A-Za-z\-]+(?:\s+[A-Z][A-Za-z\-]+)*\s+Formation)\b',
    re.IGNORECASE,
)

UNIT_SUFFIX_PATTERNS = [
    r'\bformations?\b', r'\bgroups?\b', r'\bbeds?\b', r'\bclays?\b',
    r'\bsandstones?\b', r'\blimestones?\b', r'\bshales?\b',
    r'\bmudstones?\b', r'\bsiltstones?\b', r'\bcoals?\b', r'\btuffs?\b',
    r'\bmembers?\b',
]


def normalize_horizon_value(value):
    """Reduces a Horizon string to the formation/unit it names."""
    value = clean_horizon(value)
    if not value or value == MISSING_VAL:
        return None

    parts = [part.strip() for part in value.split(',') if part.strip()]

    for part in parts:
        match = FORMATION_RE.search(part)
        if not match:
            continue

        words = match.group(1).split()
        while len(words) > 2 and words[0].lower() in HORIZON_MODIFIERS:
            words.pop(0)
        return " ".join(words)

    lowered = value.lower()
    if any(re.search(pattern, lowered) for pattern in UNIT_SUFFIX_PATTERNS):
        return parts[0]

    return None


def extract_all_fields(block, labels):
    """Extracts every occurrence of a repeated field, e.g. Horizon."""
    values = []
    for match in field_pattern(labels).finditer(block):
        unit = normalize_horizon_value(match.group(2))
        if unit:
            values.append(unit)
    return values


def unique_values(values):
    seen = set()
    result = []
    for value in values:
        key = value.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
    return result


def split_species_blocks(page_text):
    """Returns [(epithet, block_text), ...] for every Species: header."""
    marker_re = re.compile(
        r'(?im)(?:^|\n)[ \t]*Species\s*:\s*\??\s*([A-Za-z][A-Za-z\-]*)'
    )
    markers = list(marker_re.finditer(page_text))

    blocks = []
    for idx, marker in enumerate(markers):
        block_start = marker.start()
        block_end = markers[idx + 1].start() if idx + 1 < len(markers) else len(page_text)
        blocks.append((marker.group(1).lower(), page_text[block_start:block_end]))
    return blocks


def trim_at_referred_material(block):
    """Fields must be taken strictly before the first Referred material block."""
    match = re.search(r'(?i)\bReferred\s+mat', block)
    if match:
        return block[:match.start()]
    return block


def build_species_fields(block):
    holotype_labels = FIELD_KEY_TO_LABELS.get("holotype", ["Holotype"])
    horizon_labels = FIELD_KEY_TO_LABELS.get("horizon", ["Horizon"])

    main_block = trim_at_referred_material(block)
    holotype = extract_field(main_block, holotype_labels)

    horizons = unique_values(extract_all_fields(block, horizon_labels))
    horizon = "; ".join(horizons) if horizons else MISSING_VAL

    return {
        "holotype": holotype,
        "horizon": horizon,
    }


def extract_species_fields(page_text, genus, species):
    blocks = split_species_blocks(page_text)

    if blocks:
        target = species.lower()
        for epithet, block in blocks:
            if epithet != target:
                continue
            return build_species_fields(block)
        return None

    # Fallback for rare pages without an explicit "Species:" header:
    # accept the page only when the target epithet is present before the first
    # holotype line and the page contains a single holotype.
    lower_text = page_text.lower()
    first_holotype = lower_text.find("holotype:")
    head = page_text[:first_holotype if first_holotype > 0 else 2000]
    if not re.search(r'\b' + re.escape(species) + r'\b', head, re.IGNORECASE):
        return None
    if lower_text.count("holotype:") != 1:
        return None

    return build_species_fields(page_text)


class PaleofileResolver:
    """Discovers genus pages through Paleofile taxonomic lists and direct probes."""

    def __init__(self, mode, session, logger, settings):
        self.mode = mode
        self.session = session
        self.logger = logger
        self.settings = settings or {}
        self._page_cache = {}
        self._candidates = {}
        self._dirs = set()
        self._index_loaded = False

    def _get(self, url):
        global total_bytes_downloaded
        last_error = None
        for attempt in range(1, REQUEST_RETRIES + 1):
            try:
                response = self.session.get(url, timeout=REQUEST_TIMEOUT)
                total_bytes_downloaded += len(response.content)
                if response.status_code == 200:
                    return response
                if response.status_code == 404:
                    return response
                last_error = f"HTTP {response.status_code}"
            except requests.RequestException as exc:
                last_error = str(exc)
            if attempt < REQUEST_RETRIES:
                time.sleep(1)
        self.logger.warning(f"Paleofile request failed: {url} ({last_error})")
        return None

    def fetch(self, url):
        if url in self._page_cache:
            return self._page_cache[url]

        response = self._get(url)
        if response is None:
            self._page_cache[url] = (None, "")
            return self._page_cache[url]

        raw = decode_html(response.content, response.headers.get("content-type", ""))
        result = (response.status_code, raw)
        self._page_cache[url] = result
        return result

    def fetch_text(self, url):
        status, raw = self.fetch(url)
        if status != 200:
            return status, ""

        # Some very old pages reply with a <frameset> wrapper instead of data.
        # Follow the main frame while preserving the same session/cookies.
        if re.search(r'<frameset', raw, re.IGNORECASE):
            soup = BeautifulSoup(raw, "html.parser")
            frames = []
            for frame in soup.find_all("frame"):
                src = frame.get("src")
                if not src:
                    continue
                frame_url = urljoin(url, src)
                name = (frame.get("name") or "").lower()
                priority = 2
                if "main" in name or "mainframe" in frame_url.lower():
                    priority = 0
                elif name in ("navigation", "top"):
                    priority = 1
                frames.append((priority, frame_url))

            for _, frame_url in sorted(frames, key=lambda item: item[0]):
                frame_status, frame_raw = self.fetch(frame_url)
                if frame_status == 200 and not re.search(r'<frameset', frame_raw, re.IGNORECASE):
                    return frame_status, flatten_html(frame_raw)

        return status, flatten_html(raw)

    @staticmethod
    def _normalize_href(href, base_url):
        href = (href or "").strip()
        if not href:
            return None
        if href.lower().startswith("file://"):
            marker = "/Lists/"
            marker_pos = href.find(marker)
            if marker_pos < 0:
                return None
            href = href[marker_pos:]

        # Page-level parsing does not need anchors; stripping them also
        # deduplicates links like Genus.asp#anchor and Genus.asp.
        return urljoin(base_url, href).split("#", 1)[0]

    @staticmethod
    def _stem_from_url(url):
        path = unquote(urlparse(url).path)
        stem = path.rsplit("/", 1)[-1]
        if stem.lower().endswith(".asp"):
            stem = stem[:-4]
        return stem

    def _list_pages(self):
        configured = list(self.settings.get("list_pages", []))
        if configured:
            return configured

        taxalist_url = urljoin(PALEOFIL_BASE, PALEOFIL_TAXALIST_PAGE)
        status, raw = self.fetch(taxalist_url)
        if status != 200:
            return []

        soup = BeautifulSoup(raw, "html.parser")
        pages = []
        for anchor in soup.find_all("a", href=True):
            url = self._normalize_href(anchor["href"], taxalist_url)
            if not url or not url.lower().endswith(".asp"):
                continue
            if "/Lists/" not in url and "/Fish/" not in url:
                continue
            if url not in pages:
                pages.append(url)
        return pages

    def _score_candidate(self, url, anchor, stem, genus):
        score = 0
        if url.lower().startswith("file://"):
            score -= 50

        stem_clean = re.sub(r'[^a-z]', '', stem.lower())
        genus_clean = re.sub(r'[^a-z]', '', genus.lower())
        if stem_clean == genus_clean:
            score += 20

        anchor_first = re.split(r'[\s,]+', anchor.strip())[0].strip(".,;:()[]")
        if anchor_first.lower() == genus.lower():
            score += 10

        if "/Dinosaurs/" in url:
            score += 5

        stem_lower = stem.lower()
        if any(token in stem_lower for token in ("non", "nova", "incertae", "indet", " sp", "sp.")):
            score -= 10

        return score

    def _scan_list_page(self, list_url):
        status, raw = self.fetch(list_url)
        if status != 200:
            self.logger.warning(f"Paleofile list page unavailable: {list_url} (HTTP {status})")
            return

        soup = BeautifulSoup(raw, "html.parser")
        link_markers = self.settings.get("link_markers", [])
        for anchor in soup.find_all("a", href=True):
            href = anchor.get("href", "")
            if link_markers:
                if not any(marker in href for marker in link_markers):
                    continue
            else:
                lowered = href.lower()
                if any(part in lowered for part in (
                    "/lists/", "/buttons/", "/ages/", "/localities/",
                    "/alphabets/", "/css/", "/imges/",
                )):
                    continue

            url = self._normalize_href(href, list_url)
            if not url or not url.lower().endswith(".asp"):
                continue

            stem = self._stem_from_url(url)
            anchor_text = collapse_ws(anchor.get_text(" ", strip=True))
            if not stem:
                continue

            self._dirs.add(url.rsplit("/", 1)[0] + "/")

            keys = set()
            anchor_first = re.split(r'[\s,]+', anchor_text)[0].strip(".,;:()[]")
            if anchor_first and anchor_first[0].isupper():
                keys.add(anchor_first.lower())
            stem_first = re.split(r'[\s,]+', stem)[0].strip(".,;:()[]")
            if stem_first and stem_first[0].isupper():
                keys.add(stem_first.lower())
            keys.add(stem.lower())

            for key in keys:
                self._candidates.setdefault(key, []).append((url, anchor_text, stem))

    def _load_index(self):
        if self._index_loaded:
            return
        self._index_loaded = True

        for list_page in self._list_pages():
            list_url = urljoin(PALEOFIL_BASE, list_page)
            self._scan_list_page(list_url)

    def _scored_index_candidates(self, genus):
        candidates = self._candidates.get(genus.lower(), [])
        if not candidates:
            return []

        scored = []
        seen = set()
        for url, anchor, stem in candidates:
            if url in seen:
                continue
            seen.add(url)
            scored.append((self._score_candidate(url, anchor, stem, genus), url))
        scored.sort(key=lambda item: item[0], reverse=True)
        return scored

    def _probe_dirs(self, genus):
        configured = list(self.settings.get("dir_order", []))
        if configured:
            dirs = [urljoin(PALEOFIL_BASE, path) for path in configured]
        else:
            dirs = sorted(self._dirs)

        for directory in dirs:
            for filename in (f"{genus}.asp", f"{genus.lower()}.asp"):
                url = urljoin(directory, filename)
                status, raw = self.fetch(url)
                if status != 200:
                    continue
                text = flatten_html(raw)
                if re.search(r'\b' + re.escape(genus) + r'\b', text[:2000], re.IGNORECASE):
                    return url
        return None

    def resolve_candidates(self, genus):
        """Returns every plausible page for a genus, best first.

        Paleofile sometimes splits one genus across several pages, e.g.
        Tyrannosaurus.asp and "Tyrannosaurus new.asp".
        """
        self._load_index()
        scored = self._scored_index_candidates(genus)

        urls = []

        def add(url):
            if url and url not in urls and not url.lower().startswith("file://"):
                urls.append(url)

        best_url = scored[0][1] if scored else None
        best_score = scored[0][0] if scored else -999

        if best_url and best_score >= 25:
            add(best_url)
        else:
            add(self._probe_dirs(genus))

        for score, url in scored:
            if score >= 0:
                add(url)

        if not urls:
            add(self._probe_dirs(genus))

        return urls


def load_source():
    """Loads the intermediate CSV produced by sync_geostages.py.

    Falls back to raw_fauna.csv when the sync step has not been run.
    Returns (headers, rows, source_path).
    """
    source = None
    for candidate in (INPUT_SYNCED_CSV, INPUT_RAW_CSV):
        if os.path.exists(candidate):
            source = candidate
            break

    if source is None:
        return [], [], None

    try:
        with open(source, "r", encoding="utf-8-sig") as handle:
            reader = csv.DictReader(handle, delimiter=";")
            headers = list(reader.fieldnames or [])
            rows = list(reader)
    except Exception as exc:
        logging.error(f"Failed to read source CSV: {exc}")
        return [], [], source

    return headers, rows, source


def collect_targets(rows):
    """Returns [(genus, species), ...] for parsing Paleofile pages."""
    targets = []
    seen = set()
    for row in rows:
        genus = clean_value(row.get("genus"))
        species = clean_value(row.get("species"))
        if not genus or not species or species == MISSING_VAL:
            continue
        key = (genus.lower(), species.lower())
        if key in seen:
            continue
        seen.add(key)
        targets.append((genus, species))
    return targets


def merge_and_save(headers, rows, results):
    """Appends Paleofile fields to every source row and writes the single final CSV."""
    output_columns = [column for column in headers if column]
    for column in TARGET_COLUMNS:
        if column not in output_columns:
            output_columns.append(column)

    for row in rows:
        genus = clean_value(row.get("genus"))
        species = clean_value(row.get("species"))
        result = results.get((genus.lower(), species.lower()))
        if result is None:
            result = {
                "holotype": MISSING_VAL,
                "horizon": MISSING_VAL,
                "paleofile_source": MISSING_VAL,
                "paleofile_status": "not_found",
            }
        for column in TARGET_COLUMNS:
            if column not in ("genus", "species"):
                row[column] = result.get(column, MISSING_VAL)

    os.makedirs(os.path.dirname(OUTPUT_CSV), exist_ok=True)
    with open(OUTPUT_CSV, "w", newline="", encoding="utf-8-sig") as handle:
        writer = csv.DictWriter(
            handle, fieldnames=output_columns, delimiter=";", extrasaction="ignore"
        )
        writer.writeheader()
        writer.writerows(rows)


def main():
    logger = setup_logger()
    logger.info("--- SCRIPT START: PARSE_PALEOFILE ---")
    logger.info("Configuration loaded successfully")
    logger.info(f"Active Research Mode: [{config.RESEARCH_MODE.upper()}]")

    if config.BRIEF_CONSOLE:
        print("PARSE_PALEOFILE...", end=" ", flush=True)
    else:
        print("Starting script: PARSE_PALEOFILE")

    headers, source_rows, source = load_source()
    targets = collect_targets(source_rows)
    if not source or not targets:
        message = f"No target species found in {source}"
        logger.error(message)
        print(f"[ERROR] {message}")
        return False

    logger.info(f"Opening target species source: {os.path.abspath(source)}")
    logger.info(f"Detected {len(targets)} target species")

    session = requests.Session()
    session.headers.update(HEADERS)

    resolver = PaleofileResolver(
        config.RESEARCH_MODE, session, logger, PALEOFIL_MODE_SETTINGS
    )

    results = {}
    found_names = []
    not_found_details = []
    logged_pages = set()

    for index, (genus, species) in enumerate(targets, 1):
        candidates = resolver.resolve_candidates(genus)
        source_url = candidates[0] if candidates else MISSING_VAL

        fields = None
        tried_pages = []
        for candidate_url in candidates:
            status, page_text = resolver.fetch_text(candidate_url)
            if status != 200:
                tried_pages.append(f"{candidate_url} -> HTTP {status}")
                continue

            candidate_fields = extract_species_fields(page_text, genus, species)
            if candidate_fields is not None:
                fields = candidate_fields
                source_url = candidate_url
                break
            tried_pages.append(f"{candidate_url} -> species absent")

        key = (genus.lower(), species.lower())

        if fields is None:
            if candidates:
                details = "; ".join(tried_pages)
            else:
                details = "page not resolved"

            logger.error(f"{genus} {species}: ERROR (Species not found; {details})")
            not_found_details.append(f"{genus} {species}: {details}")
            results[key] = {
                "holotype": MISSING_VAL,
                "horizon": MISSING_VAL,
                "paleofile_source": source_url,
                "paleofile_status": "not_found",
            }
        else:
            row = {
                "holotype": fields.get("holotype", MISSING_VAL),
                "horizon": fields.get("horizon", MISSING_VAL),
                "paleofile_source": source_url,
                "paleofile_status": "found",
            }
            results[key] = row
            found_names.append(f"{genus} {species}")

            page_key = (genus, source_url)
            if page_key not in logged_pages:
                logger.info(f"GENUS: {genus} ({source_url})")
                logged_pages.add(page_key)

            logger.info(
                f"{genus}: {genus} | {species} | "
                f"{row['holotype']} | {row['horizon']}"
            )

        if not config.BRIEF_CONSOLE:
            sys.stdout.write(f"\rParsing paleofile... [{index}/{len(targets)}]")
            sys.stdout.flush()

    if not config.BRIEF_CONSOLE:
        print()

    try:
        merge_and_save(headers, source_rows, results)
    except Exception as exc:
        message = f"Failed to save final CSV: {exc}"
        logger.error(message)
        print(f"[ERROR] {message}")
        return False

    logger.info("Parsing completed.")
    logger.info(f"Total species extracted: {len(found_names)}")
    size_mb = total_bytes_downloaded / (1024 * 1024)
    logger.info(f"Total data downloaded: {size_mb:.2f} MB")
    logger.info(f"Final enriched CSV saved to: {os.path.abspath(OUTPUT_CSV)}")

    logger.info("=== FINAL DATA FETCH REPORT ===")
    logger.info(f"[1] SPECIES NOT FOUND ({len(not_found_details)})")
    for item in not_found_details:
        logger.info(item)

    logger.info("--- SCRIPT END: PARSE_PALEOFILE ---")

    if config.BRIEF_CONSOLE:
        print(f"{len(not_found_details)} not found")
    else:
        print("Parsing completed.")
        print(f"[ERROR] Species not found: {len(not_found_details)} (see log)")
        print(f"Final enriched CSV saved to: {os.path.abspath(OUTPUT_CSV)}")
        print("Script ended: PARSE_PALEOFILE")

    return True


if __name__ == "__main__":
    ok = main()
    if not ok:
        sys.exit(1)
