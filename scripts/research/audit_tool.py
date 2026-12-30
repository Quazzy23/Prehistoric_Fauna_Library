import sys
sys.dont_write_bytecode = True
import os
# Добавляем путь к папке scripts, чтобы увидеть config.py
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.append(os.path.dirname(os.path.abspath(__file__)))

import csv
import json
import logging
import config
import internal_config
from migration_utils import same_epithet_base, has_valid_meta
from datetime import datetime

# --- ПУТИ ---
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

WIKI_FAUNA_CSV = os.path.join(BASE_DIR, internal_config.WIKI_FAUNA_SYNCED_CSV)
PBDB_FAUNA_FILE = os.path.join(BASE_DIR, internal_config.PBDB_FAUNA_JSON)
SNAPSHOT_DIR = os.path.join(BASE_DIR, internal_config.SNAPSHOTS_DIR)
DELETED_REGISTRY = os.path.join(BASE_DIR, internal_config.DELETED_REGISTRY)
HISTORY_FILE = os.path.join(BASE_DIR, internal_config.HISTORY_FILE)
MIGRATIONS_FILE = os.path.join(BASE_DIR, internal_config.MIGRATIONS_FILE)

# Настройка логов (Берем путь строго из config.py)
LOG_FILE = os.path.join(internal_config.MODE_LOGS_DIR, "audit_tool.log")
os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)

# Настройка лога
logger = logging.getLogger("audit_tool")
logger.setLevel(logging.INFO)
if logger.hasHandlers(): logger.handlers.clear()
handler = logging.FileHandler(LOG_FILE, mode='w', encoding='utf-8')
handler.setFormatter(logging.Formatter('%(asctime)s [%(levelname)s] %(message)s', datefmt='%Y-%m-%d %H:%M:%S'))
logger.addHandler(handler)

def load_json(path):
    if os.path.exists(path):
        with open(path, 'r', encoding='utf-8') as f:
            try: return json.load(f)
            except: return {}
    return {}


def clean_value(value):
    if value is None:
        return ""
    return str(value).strip()


def normalize_pbdb_status(value):
    status = clean_value(value)
    return "" if status.lower() == "not_found" else status


def normalize_pbdb_record(record):
    if not isinstance(record, dict):
        return {
            "pbdb_status": "",
            "type_specimen": "",
        }
    return {
        "pbdb_status": normalize_pbdb_status(record.get("pbdb_status")),
        "type_specimen": clean_value(record.get("type_specimen")),
    }


def pbdb_summary(record):
    record = normalize_pbdb_record(record)
    status = record["pbdb_status"] or "-"
    type_specimen = record["type_specimen"] or "-"
    return f"{status} | {type_specimen}"


def describe_pbdb_change(key, old_record, new_record):
    old_record = normalize_pbdb_record(old_record)
    new_record = normalize_pbdb_record(new_record)

    parts = []
    old_status = old_record["pbdb_status"]
    new_status = new_record["pbdb_status"]
    if old_status != new_status:
        parts.append(f"status {old_status or '-'} -> {new_status or '-'}")

    old_type = old_record["type_specimen"]
    new_type = new_record["type_specimen"]
    if old_type != new_type:
        parts.append(f"type_specimen '{old_type or '-'}' -> '{new_type or '-'}'")

    if not parts:
        parts.append("PBDB data changed")
    return f"{key}: " + "; ".join(parts)

# --- ДЕТЕКЦИЯ МИГРАЦИЙ НЕТИПОВЫХ ВИДОВ ---
# Сравнение основ эпитетов (same_epithet_base / has_valid_meta) живёт в
# migration_utils.py — общий модуль для парсера и аудита.

def detect_non_type_migrations(lost_species, new_species):
    """
    Сопоставляет LOST и NEW текущего прогона.
    Миграция нетипового вида = совпали автор, год и основа эпитета
    (смена рода или исправление окончания эпитета в том же роде).
    Если подходящих NEW несколько, предпочитаем грамматически согласованную
    комбинацию (эпитет отличается от старого).
    """
    matched_new = set()
    pairs = []
    for lost in lost_species:
        if not has_valid_meta(lost["author"]) or not has_valid_meta(lost["year"]):
            continue
        lost_author = lost["author"].strip().lower()
        lost_year = lost["year"].strip()
        lost_species_low = lost["species"].strip().lower()

        candidates = []
        for idx, new in enumerate(new_species):
            if idx in matched_new:
                continue
            same_genus = (
                new["genus"].strip().lower() == lost["genus"].strip().lower()
            )
            if same_genus and new["species"].strip().lower() == lost_species_low:
                continue
            if not has_valid_meta(new["author"]) or not has_valid_meta(new["year"]):
                continue
            if new["author"].strip().lower() != lost_author:
                continue
            if new["year"].strip() != lost_year:
                continue
            if not same_epithet_base(lost["species"], new["species"]):
                continue
            candidates.append((idx, new))

        if not candidates:
            continue

        chosen = next(
            ((idx, new) for idx, new in candidates if new["species"].strip().lower() != lost_species_low),
            candidates[0],
        )
        matched_new.add(chosen[0])
        pairs.append((lost, chosen[1]))
    return pairs


def load_species_index(facts):
    """Индекс (genus.lower(), species.lower()) -> {author, year} по снапшоту/текущим данным."""
    index = {}
    for key, value in facts.items():
        if not key.startswith("SPECIES:"):
            continue
        parts = key.split(":")
        if len(parts) < 3:
            continue
        val_parts = str(value).split(" | ")
        index[(parts[1].lower(), parts[2].lower())] = {
            "author": val_parts[-3] if len(val_parts) >= 3 else "-",
            "year": val_parts[-2] if len(val_parts) >= 2 else "-",
        }
    return index


def upgrade_legacy_migrations(migrations, old_index, current_index):
    """
    Апгрейдит legacy-записи с одним словом (новый род) до полного биномена.
    Новый эпитет ищется по автору+году+основе эпитета в текущих данных;
    иначе берётся прежний эпитет (переезд без смены окончания).
    """
    changed = False
    for old_full in list(migrations.keys()):
        target = migrations.get(old_full)
        target_parts = str(target or "").strip().split()
        if len(target_parts) >= 2 or not target_parts:
            continue  # уже полный биномен или пусто

        new_genus = target_parts[0]
        new_genus_low = new_genus.strip().lower()
        old_parts = str(old_full).strip().split()
        if len(old_parts) < 2:
            continue
        old_species = old_parts[-1].lower()

        meta = old_index.get((old_parts[0].lower(), old_species), {})
        old_author = str(meta.get("author", "-")).strip()
        old_year = str(meta.get("year", "-")).strip()

        new_species = None
        if has_valid_meta(old_author) and has_valid_meta(old_year):
            for (g_low, s_low), cur_meta in current_index.items():
                if g_low != new_genus_low:
                    continue
                if str(cur_meta.get("author", "")).strip().lower() != old_author.lower():
                    continue
                if str(cur_meta.get("year", "")).strip() != old_year:
                    continue
                if same_epithet_base(old_species, s_low):
                    new_species = s_low
                    break

        if new_species is None and (new_genus_low, old_species) in current_index:
            new_species = old_species
        if new_species is None:
            new_species = old_species

        migrations[old_full] = f"{new_genus} {new_species}"
        changed = True
    return changed


def sync_migrations_file(pairs, old_index, current_index, path):
    """
    Полная синхронизация known_migrations.json:
    - дописывает найденные пары как old full name -> new full binomial;
    - апгрейдит legacy-записи с одним словом до полного биномена.
    """
    data = load_json(path)
    if not isinstance(data, dict):
        data = {}
    original = dict(data)

    for lost, new in pairs:
        data[f"{lost['genus']} {lost['species']}"] = f"{new['genus']} {new['species']}"

    upgrade_legacy_migrations(data, old_index, current_index)

    if data == original:
        return False
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, indent=2, ensure_ascii=False)
    return True


def run_final_audit():
    # [1] ИНИЦИАЛИЗАЦИЯ КОНСОЛИ И ЛОГОВ
    if config.BRIEF_CONSOLE:
        print("AUDIT_TOOL...", end=" ", flush=True)
    else:
        print("Starting script: AUDIT_TOOL")
    
    logger.info("--- SCRIPT START: AUDIT_TOOL ---")
    logger.info("Configuration loaded successfully")

    if not os.path.exists(WIKI_FAUNA_CSV):
        err = f"Synced Wikipedia fauna CSV not found: {WIKI_FAUNA_CSV}"
        logger.error(err); print(f"[ERROR] {err}"); return False

    # [2] ОПРЕДЕЛЕНИЕ ИСТОЧНИКОВ
    if config.USE_CUSTOM_LIST:
        source_name = config.CUSTOM_LIST_NAME
    else:
        source_name = os.path.basename(internal_config.TARGET_PAGES_CSV)

    snapshot_path = os.path.join(SNAPSHOT_DIR, f"{source_name.split('.')[0]}.json")

    logger.info(f"Opening synced Wikipedia fauna source: {os.path.abspath(WIKI_FAUNA_CSV)}")
    logger.info(f"Opening technical snapshot: {os.path.abspath(snapshot_path)}")

    old_facts = load_json(snapshot_path)
    is_first_run = not bool(old_facts)
    had_pbdb_facts = any(str(key).startswith("PBDB:") for key in old_facts)

    pbdb_available = os.path.exists(PBDB_FAUNA_FILE)
    pbdb_index = {}
    if pbdb_available:
        pbdb_raw = load_json(PBDB_FAUNA_FILE)
        if isinstance(pbdb_raw, dict):
            for pbdb_key, pbdb_value in pbdb_raw.items():
                if isinstance(pbdb_value, dict):
                    pbdb_index[clean_value(pbdb_key).lower()] = pbdb_value
            logger.info(f"Opening PBDB source: {os.path.abspath(PBDB_FAUNA_FILE)}")
            logger.info(f"Loaded PBDB records for audit: {len(pbdb_index)}")
        else:
            pbdb_available = False
            logger.error(f"PBDB source has invalid format: {PBDB_FAUNA_FILE}")
    else:
        logger.error(f"PBDB fauna JSON not found: {PBDB_FAUNA_FILE}; PBDB audit skipped")

    # Загружаем реестр удаленных (всегда приводим к формату списка)
    deleted_registry_raw = load_json(DELETED_REGISTRY)
    if isinstance(deleted_registry_raw, dict):
        deleted_registry = list(deleted_registry_raw.keys())
    else:
        deleted_registry = deleted_registry_raw

    # [3] ПОДГОТОВКА ДАННЫХ
    current_facts = {}
    seen_in_this_session = set()
    seen_pbdb_keys = set()
    report = {'NEW': [], 'UPDATED': [], 'LOST': [], 'RESURRECTED': [], 'MIGRATED': []}

    new_species = []
    lost_species = []

    if not pbdb_available:
        # Не теряем прежние PBDB-данные в снапшоте, если файл временно недоступен.
        for old_key, old_value in old_facts.items():
            if str(old_key).startswith("PBDB:"):
                current_facts[old_key] = normalize_pbdb_record(old_value)

    with open(WIKI_FAUNA_CSV, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f, delimiter=';')
        # [!] Запоминаем все колонки из файла
        cols = reader.fieldnames
        rows = list(reader)

    # Список системных колонок, которые НЕ идут в "паспорт" данных
    sys_cols = ["genus", "species", "source_genus"]
    total_rows = len(rows)
    logger.info(f"Detected {total_rows} species in {source_name}")
    if not config.BRIEF_CONSOLE: print(f"Total entries to process: {total_rows}")

    # [4] ОСНОВНОЙ ЦИКЛ СРАВНЕНИЯ
    for i, row in enumerate(rows, 1):
        if not config.BRIEF_CONSOLE:
            sys.stdout.write(f"\rAnalyzing... [{i}/{total_rows}]"); sys.stdout.flush()

        g, s = row['genus'], row['species']
        page = row['source_genus']
        
        # --- Б) ОБРАБОТКА ВИДА (SPECIES) ---
        # Все научные поля вида: status, is_type, is_extant, clade, stage,
        # age_max, age_min, author, year.
        species_info_list = [
            row[c] for c in cols
            if c not in sys_cols
        ]

        # Ключ и итоговое значение (с страницей-источником в конце для LOST)
        s_key = f"SPECIES:{g}:{s}"
        s_val = " | ".join(species_info_list + [page])
        current_facts[s_key] = s_val
        seen_in_this_session.add(s_key)
        
        old_s_v = old_facts.get(s_key)
        full_name = f"{g} {s}"

        if old_s_v == s_val:
            logger.info(f"[OK] {s_key}: {s_val}")
        elif old_s_v is not None:
            # Убираем последний элемент (страницу) из обеих строк для вывода
            old_v_clean = " | ".join(old_s_v.split(" | ")[:-1])
            new_v_clean = " | ".join(s_val.split(" | ")[:-1])
            clean_msg = f"{s_key}: {old_v_clean} -> {new_v_clean}"
            report['UPDATED'].append(clean_msg); logger.warning(f"[UPDATED] {clean_msg}")
        else:
            # NEW или RESURRECTED или INIT для Вида
            is_res = False
            if full_name in deleted_registry:
                # Отрезаем страницу для лога
                v_clean = " | ".join(s_val.split(" | ")[:-1])
                clean_msg = f"{full_name}: {v_clean}"
                report['RESURRECTED'].append(clean_msg); logger.warning(f"[RESURRECTED] {clean_msg}")
                deleted_registry.remove(full_name); is_res = True # [!] Исправлено для списка
            
            if not is_res:
                v_clean = " | ".join(s_val.split(" | ")[:-1])
                if is_first_run: logger.info(f"[INIT] {s_key}: {v_clean}")
                else:
                    clean_msg = f"{s_key}: {v_clean}"
                    report['NEW'].append(clean_msg); logger.warning(f"[NEW] {clean_msg}")
                    # Кандидат на миграцию нетипового вида
                    new_species.append({
                        "key": s_key,
                        "genus": g,
                        "species": s,
                        "author": row.get('author', '-'),
                        "year": row.get('year', '-'),
                        "clean_msg": clean_msg,
                    })

        # --- В) ОБРАБОТКА PBDB-ДАННЫХ ВИДА (СТАТУС И ТИПОВОЙ ОБРАЗЕЦ) ---
        if pbdb_available:
            pbdb_key = f"PBDB:{g}:{s}"
            pbdb_record = pbdb_index.get(full_name.lower())
            if pbdb_record is None:
                logger.error(f"{full_name}: PBDB record missing; pbdb_status left empty")
            pbdb_fact = normalize_pbdb_record(pbdb_record)
            current_facts[pbdb_key] = pbdb_fact
            seen_pbdb_keys.add(pbdb_key)

            old_pbdb_v = old_facts.get(pbdb_key)
            old_pbdb_fact = normalize_pbdb_record(old_pbdb_v) if old_pbdb_v is not None else None
            if old_pbdb_fact is None:
                pbdb_msg = f"{pbdb_key}: {pbdb_summary(pbdb_fact)}"
                if is_first_run or not had_pbdb_facts:
                    logger.info(f"[INIT] {pbdb_msg}")
                else:
                    report['NEW'].append(pbdb_msg)
                    logger.warning(f"[NEW] {pbdb_msg}")
            elif old_pbdb_fact == pbdb_fact:
                logger.info(f"[OK] {pbdb_key}: {pbdb_summary(pbdb_fact)}")
            else:
                pbdb_msg = describe_pbdb_change(pbdb_key, old_pbdb_fact, pbdb_fact)
                report['UPDATED'].append(pbdb_msg)
                logger.warning(f"[UPDATED] {pbdb_msg}")

    # [5] ОБРАБОТКА ПРОПАВШИХ (в порядке снапшота)
    all_old_keys = list(old_facts.keys())
    old_pages_ordered = []
    for k in all_old_keys:
        if not k.startswith("SPECIES:") or k in seen_in_this_session:
            continue
        p_name = old_facts[k].split(" | ")[-1]
        if p_name not in old_pages_ordered:
            old_pages_ordered.append(p_name)

    for page in old_pages_ordered:
        for k in all_old_keys:
            if k.startswith("SPECIES:") and k not in seen_in_this_session:
                if old_facts[k].split(" | ")[-1] == page:
                    val_parts = old_facts[k].split(" | ")
                    clean_val = " | ".join(val_parts[:-1])
                    clean_msg = f"{k}: {clean_val}"
                    report['LOST'].append(clean_msg); logger.warning(f"[LOST] {clean_msg}")

                    p = k.split(":")
                    lost_species.append({
                        "key": k,
                        "genus": p[1],
                        "species": p[2],
                        "full_name": f"{p[1]} {p[2]}",
                        "author": val_parts[-3] if len(val_parts) >= 3 else "-",
                        "year": val_parts[-2] if len(val_parts) >= 2 else "-",
                        "clean_msg": clean_msg,
                    })

    # [5.0] ПРОПАВШИЕ PBDB-ЗАПИСИ (статус и типовой образец)
    if pbdb_available:
        for old_key in all_old_keys:
            if not str(old_key).startswith("PBDB:") or old_key in seen_pbdb_keys:
                continue
            lost_pbdb_msg = f"{old_key}: {pbdb_summary(old_facts.get(old_key))}"
            report['LOST'].append(lost_pbdb_msg)
            logger.warning(f"[LOST] {lost_pbdb_msg}")

    # [5.1] ДЕТЕКЦИЯ МИГРАЦИЙ НЕТИПОВЫХ ВИДОВ (только LOST + NEW текущего прогона)
    migration_pairs = detect_non_type_migrations(lost_species, new_species)
    for lost, new in migration_pairs:
        mig_msg = f"{lost['full_name']} -> {new['genus']} {new['species']}"
        report['MIGRATED'].append(mig_msg); logger.warning(f"[MIGRATED] {mig_msg}")
        # Исключаем участников переезда из отчётов LOST/NEW
        if lost['clean_msg'] in report['LOST']:
            report['LOST'].remove(lost['clean_msg'])
        if new['clean_msg'] in report['NEW']:
            report['NEW'].remove(new['clean_msg'])

    # Миграции в known_migrations.json (полный новый биномен) + апгрейд legacy-записей
    if migration_pairs or os.path.exists(MIGRATIONS_FILE):
        try:
            old_index = load_species_index(old_facts)
            current_index = load_species_index(current_facts)
            if sync_migrations_file(migration_pairs, old_index, current_index, MIGRATIONS_FILE):
                logger.info(f"Migrations recorded: {os.path.abspath(MIGRATIONS_FILE)}")
        except Exception as e:
            logger.error(f"Failed to write migrations file: {e}")

    # В deleted_registry попадают только реально исчезнувшие (не переехавшие) виды
    migrated_lost_keys = {lost['key'] for lost, _ in migration_pairs}
    for lost in lost_species:
        if lost['key'] in migrated_lost_keys:
            continue
        if lost['full_name'] not in deleted_registry:
            deleted_registry.append(lost['full_name'])

    # [6] ЗАПИСЬ В ИСТОРИЮ
    all_changes_count = sum(len(v) for v in report.values())
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    mode_str = internal_config.ACTIVE_MODE.upper()
    header = f"\n=== SESSION: {ts} | Mode: {mode_str} | Source: {source_name} ===\n"

    if is_first_run:
        with open(HISTORY_FILE, 'a', encoding='utf-8') as f:
            f.write(header + "[INITIALIZED] Baseline established.\n")
    elif all_changes_count > 0:
        with open(HISTORY_FILE, 'a', encoding='utf-8') as f:
            f.write(header)
            for tag, items in report.items():
                for item in items: f.write(f"[{tag}] {item}\n")

    # [7] ЗАВЕРШЕНИЕ И СОХРАНЕНИЕ
    if not config.BRIEF_CONSOLE: print()
    logger.info(f"Audit finished. Total changes: {all_changes_count}")

    os.makedirs(SNAPSHOT_DIR, exist_ok=True)
    with open(snapshot_path, 'w', encoding='utf-8') as f:
        json.dump(current_facts, f, indent=2, ensure_ascii=False)
    logger.info(f"Snapshot saved to: {os.path.abspath(snapshot_path)}")

    # Сохранение реестра удаленных (в столбик)
    if deleted_registry:
        with open(DELETED_REGISTRY, 'w', encoding='utf-8') as f:
            # indent=2 превратит список в "столбик"
            json.dump(sorted(list(set(deleted_registry))), f, indent=2, ensure_ascii=False)
        logger.info(f"Deleted registry updated: {os.path.abspath(DELETED_REGISTRY)}")
    elif os.path.exists(DELETED_REGISTRY):
        os.remove(DELETED_REGISTRY)
        logger.info("Deleted registry file removed (empty)")

    # [8] ФИНАЛЬНЫЙ ОТЧЕТ В ЛОГИ
    if pbdb_available:
        logger.info(
            f"PBDB audit covered {len(seen_pbdb_keys)} species "
            f"(status and type_specimen only)"
        )
    logger.info("=== FINAL AUDIT REPORT ===")
    final_report_structure = [
        ('NEW DATA FOUND', report['NEW'], logging.WARNING),
        ('UPDATED SCIENTIFIC DATA', report['UPDATED'], logging.WARNING),
        ('LOST DATA (MISSING IN SOURCE)', report['LOST'], logging.WARNING),
        ('RESURRECTED DATA', report['RESURRECTED'], logging.WARNING),
        ('MIGRATED SPECIES', report['MIGRATED'], logging.WARNING)
    ]
    for idx, (title, items, level) in enumerate(final_report_structure, 1):
        use_level = level if items else logging.INFO
        logger.log(use_level, f"[{idx}] {title} ({len(items)})")
        for item in items:
            logger.log(use_level, item)

    # [9] ЗАВЕРШЕНИЕ В КОНСОЛИ
    if config.BRIEF_CONSOLE:
        if is_first_run: print("Baseline established")
        elif all_changes_count == 0: print("No changes")
        else: print(f"{all_changes_count} changes recorded")
    else:
        if is_first_run:
            print("Audit completed.")
            print("Baseline established.")
        else:
            print("Audit completed.")
            print(f"Total changes found: {all_changes_count}")
        
        print(f"Snapshot saved to: {os.path.abspath(snapshot_path)}")
        if deleted_registry:
            print(f"Deleted registry updated: {os.path.abspath(DELETED_REGISTRY)}")
        
        if is_first_run or all_changes_count > 0:
            print(f"Project history updated: {os.path.abspath(HISTORY_FILE)}")
        
        print("Script ended: AUDIT_TOOL")

    logger.info("--- SCRIPT END: AUDIT_TOOL ---")
    return True

if __name__ == "__main__":
    if not run_final_audit():
        sys.exit(1)