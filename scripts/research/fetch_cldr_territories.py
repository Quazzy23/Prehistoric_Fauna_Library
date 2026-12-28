import sys
sys.dont_write_bytecode = True

import json
import logging
import os
import time

import requests

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

CLDR_URL = internal_config.CLDR_TERRITORIES_URL
OUTPUT_FILE = os.path.join(BASE_DIR, internal_config.CLDR_TERRITORIES_JSON)
LOG_FILE = os.path.join(internal_config.LOGS_DIR, "fetch_cldr_territories.log")

TIMEOUT = 30
MAX_ATTEMPTS = 3
HEADERS = {
    "User-Agent": f"PrehistoricFaunaLibrary/2.0 ({internal_config.USER_AGENT_CONTACT})",
    "Accept": "application/json",
}

os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

logger = logging.getLogger("fetch_cldr_territories")
logger.setLevel(logging.INFO)
if logger.hasHandlers():
    logger.handlers.clear()
handler = logging.FileHandler(LOG_FILE, mode="w", encoding="utf-8")
handler.setFormatter(logging.Formatter(
    "%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
))
logger.addHandler(handler)


def fetch_payload(session):
    last_error = "unknown error"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            response = session.get(CLDR_URL, timeout=TIMEOUT)
        except requests.RequestException as e:
            last_error = f"{type(e).__name__}: {e}"
            logger.warning(f"CLDR request failed (attempt {attempt}/{MAX_ATTEMPTS}): {last_error}")
        else:
            if response.status_code == 200:
                return response.content, None
            last_error = f"HTTP {response.status_code}"
            logger.warning(f"CLDR request failed (attempt {attempt}/{MAX_ATTEMPTS}): {last_error}")
            if response.status_code not in (429, 500, 502, 503, 504):
                break
        if attempt < MAX_ATTEMPTS:
            time.sleep(min(10, 2 * attempt))
    return None, last_error


def extract_territories(payload):
    data = json.loads(payload.decode("utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("root must be an object")
    territories = (
        ((data.get("main") or {}).get("en") or {})
        .get("localeDisplayNames", {})
        .get("territories")
    )
    if not isinstance(territories, dict) or not territories:
        raise ValueError("territories dictionary not found")
    return territories


def save_payload(payload):
    dirname = os.path.dirname(OUTPUT_FILE)
    if dirname:
        os.makedirs(dirname, exist_ok=True)
    tmp_path = f"{OUTPUT_FILE}.tmp"
    try:
        with open(tmp_path, "wb") as f:
            f.write(payload)
        os.replace(tmp_path, OUTPUT_FILE)
    except Exception:
        if os.path.exists(tmp_path):
            os.remove(tmp_path)
        raise


def fetch_cldr_territories():
    logger.info("--- SCRIPT START: FETCH_CLDR_TERRITORIES ---")
    logger.info("Configuration loaded successfully")
    logger.info(f"CLDR release: {internal_config.CLDR_RELEASE}")
    logger.info(f"CLDR source: {CLDR_URL}")

    if config.BRIEF_CONSOLE:
        print("FETCH_CLDR_TERRITORIES...", end=" ", flush=True)
    else:
        print("Starting script: FETCH_CLDR_TERRITORIES")

    session = requests.Session()
    session.headers.update(HEADERS)

    payload, error = fetch_payload(session)
    if payload is None:
        msg = f"Failed to download CLDR territories: {error}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    try:
        territories = extract_territories(payload)
    except Exception as e:
        msg = f"Invalid CLDR territories payload: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    try:
        save_payload(payload)
    except Exception as e:
        msg = f"Failed to save CLDR territories: {e}"
        logger.error(msg)
        print(f"[ERROR] {msg}")
        return False

    count = len(territories)
    size_kb = len(payload) / 1024
    path_abs = os.path.abspath(OUTPUT_FILE)
    logger.info(f"CLDR territories loaded: {count}")
    logger.info(f"Downloaded size: {size_kb:.2f} KB")
    logger.info(f"CLDR territories saved to: {path_abs}")
    logger.info("=== CLDR TERRITORIES SUMMARY ===")
    for raw_key in sorted(territories, key=lambda key: (str(key).casefold(), str(key))):
        logger.info(
            f"[TERRITORY] {raw_key}: {json.dumps(territories[raw_key], ensure_ascii=False)}"
        )
    logger.info("--- SCRIPT END: FETCH_CLDR_TERRITORIES ---")

    if config.BRIEF_CONSOLE:
        print(f"{count} CLDR territories loaded")
    else:
        print(f"CLDR territories loaded: {count}")
        print(f"CLDR territories saved to: {path_abs}")
        print("Script ended: FETCH_CLDR_TERRITORIES")

    return True


if __name__ == "__main__":
    sys.exit(0 if fetch_cldr_territories() else 1)
