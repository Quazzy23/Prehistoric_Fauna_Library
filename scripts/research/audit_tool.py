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

# [!] УНИФИКАЦИЯ: Все пути теперь привязаны к config
FINAL_CSV = os.path.join(BASE_DIR, internal_config.TABLES_DIR, "final_fauna.csv")
SNAPSHOT_DIR= os.path.join(BASE_DIR, internal_config.SNAPSHOTS_DIR)
DELETED_REGISTRY = os.path.join(BASE_DIR, internal_config.DELETED_REGISTRY)
# Берем путь к истории динамически из конфига
HISTORY_FILE = os.path.join(BASE_DIR, internal_config.HISTORY_FILE)
MIGRATIONS_FILE = os.path.join(BASE_DIR, internal_config.MIGRATIONS_FILE)

# Настройка логов (Берем путь строго из config.py)
LOG_FILE = os.path.join(internal_config.LOGS_DIR, "audit_tool.log")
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

# --- ДЕТЕКЦИЯ МИГРАЦИЙ НЕТИПОВЫХ ВИДОВ ---
# Сравнение основ эпитетов (same_epithet_base / has_valid_meta) живёт в
# migration_utils.py — общий модуль для парсера и аудита.

def detect_non_type_migrations(lost_species, new_species):
    """
    Сопоставляет LOST и NEW текущего прогона.
    Миграция нетипового вида = совпали автор, год и основа эпитета,
    при этом род изменился. Если подходящих NEW несколько, предпочитаем
    грамматически согласованную комбинацию (эпитет отличается от старого).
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
            # Переезд — это смена рода
            if new["genus"].strip().lower() == lost["genus"].strip().lower():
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

    if not os.path.exists(FINAL_CSV):
        err = f"Final CSV not found: {FINAL_CSV}"
        logger.error(err); print(f"[ERROR] {err}"); return

    # [2] ОПРЕДЕЛЕНИЕ ИСТОЧНИКОВ
    if config.USE_CUSTOM_LIST:
        source_name = config.CUSTOM_LIST_NAME
    else:
        source_name = "target_pages.csv"
    
    snapshot_path = os.path.join(SNAPSHOT_DIR, f"{source_name.split('.')[0]}.json")
    
    logger.info(f"Opening final source: {os.path.abspath(FINAL_CSV)}")
    logger.info(f"Opening technical snapshot: {os.path.abspath(snapshot_path)}")
    
    old_facts = load_json(snapshot_path)
    is_first_run = not bool(old_facts)
    
    # Загружаем реестр удаленных (всегда приводим к формату списка)
    deleted_registry_raw = load_json(DELETED_REGISTRY)
    if isinstance(deleted_registry_raw, dict):
        deleted_registry = list(deleted_registry_raw.keys())
    else:
        deleted_registry = deleted_registry_raw
    
    # [3] ПОДГОТОВКА ДАННЫХ
    current_facts = {}
    seen_in_this_session = set()
    handled_data_keys_in_this_run = set()
    report = {'NEW': [], 'UPDATED': [], 'LOST': [], 'RESURRECTED': [], 'MIGRATED': []}

    # Структурированные списки текущего прогона для матчинга миграций
    new_species = []
    lost_species = []

    # Paleofile-обогащение теперь приходит в том же final_fauna.csv отдельными
    # колонками и аудируется так же, как остальные научные данные.
    has_old_paleofile = any(key.startswith("PALEOFIL:") for key in old_facts)

    with open(FINAL_CSV, 'r', encoding='utf-8-sig') as f:
        reader = csv.DictReader(f, delimiter=';')
        # [!] Запоминаем все колонки из файла
        cols = reader.fieldnames
        rows = list(reader)

    # Список системных колонок, которые НЕ идут в "паспорт" данных
    sys_cols = ["genus", "species", "source_genus"]
    # Колонки, которые относятся к Роду (DATA)
    genus_attr = ["clade", "age", "stage"]
    # Колонки обогащения Paleofile: аудируются отдельными PALEOFIL-ключами
    paleofile_cols = ["holotype", "horizon", "paleofile_source", "paleofile_status"]
    has_paleofile_columns = "paleofile_status" in (cols or [])
    if not has_paleofile_columns:
        logger.warning("Paleofile columns missing in final CSV; Paleofile audit skipped")
    
    total_rows = len(rows)
    logger.info(f"Detected {total_rows} species in {source_name}")
    if not config.BRIEF_CONSOLE: print(f"Total entries to process: {total_rows}")

    # [4] ОСНОВНОЙ ЦИКЛ СРАВНЕНИЯ
    for i, row in enumerate(rows, 1):
        if not config.BRIEF_CONSOLE:
            sys.stdout.write(f"\rAnalyzing... [{i}/{total_rows}]"); sys.stdout.flush()

        g, s = row['genus'], row['species']
        page = row['source_genus']
        
        # --- А) ОБРАБОТКА ДАННЫХ СТРАНИЦЫ (DATA) ---
        data_key = f"DATA:{page}"
        data_val = " | ".join([row[c] for c in genus_attr if c in row])
        current_facts[data_key] = data_val
        
        if data_key not in handled_data_keys_in_this_run:
            old_d_v = old_facts.get(data_key)
            if old_d_v == data_val:
                logger.info(f"[OK] {data_key}: {data_val}")
            elif old_d_v is not None:
                clean_msg = f"{data_key}: {old_d_v} -> {data_val}"
                report['UPDATED'].append(clean_msg); logger.warning(f"[UPDATED] {clean_msg}")
            else:
                # NEW или INIT для Рода
                if is_first_run:
                    logger.info(f"[INIT] {data_key}: {data_val}")
                else:
                    # [!] Проверка: если в архиве есть виды этого рода — Род тоже RESURRECTED
                    is_genus_res = any(name.lower().startswith(page.lower() + " ") for name in deleted_registry)
                    
                    clean_msg = f"{data_key}: {data_val}"
                    if is_genus_res:
                        report['RESURRECTED'].append(clean_msg)
                        logger.warning(f"[RESURRECTED] {clean_msg}")
                    else:
                        report['NEW'].append(clean_msg)
                        logger.warning(f"[NEW] {clean_msg}")
            
            seen_in_this_session.add(data_key)
            handled_data_keys_in_this_run.add(data_key)

        # --- Б) ОБРАБОТКА ВИДА (SPECIES) ---
        # Сначала собираем "паспорт" из всех колонок, которые не системные, не принадлежат Роду
        # и не являются полями Paleofile (они аудируются отдельно ниже).
        # Сюда автоматически попадут: status, is_type, is_extant, author, year
        species_info_list = [
            row[c] for c in cols
            if c not in sys_cols and c not in genus_attr and c not in paleofile_cols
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

    # [4.1] АУДИТ PALEOFIL-ПОЛЕЙ (из объединённых колонок final_fauna.csv)
    if has_paleofile_columns:
        handled_paleofile_keys = set()
        for row in rows:
            g = str(row.get('genus') or '').strip()
            s = str(row.get('species') or '').strip()
            if not g or not s:
                continue

            p_key = f"PALEOFIL:{g}:{s}"
            if p_key in handled_paleofile_keys:
                continue
            handled_paleofile_keys.add(p_key)

            p_val = " | ".join([
                str(row.get('holotype') or '-').strip() or '-',
                str(row.get('horizon') or '-').strip() or '-',
                str(row.get('paleofile_status') or '-').strip() or '-',
            ])
            current_facts[p_key] = p_val
            seen_in_this_session.add(p_key)

            old_p_v = old_facts.get(p_key)
            if old_p_v == p_val:
                logger.info(f"[OK] {p_key}: {p_val}")
            elif old_p_v is not None:
                clean_msg = f"{p_key}: {old_p_v} -> {p_val}"
                report['UPDATED'].append(clean_msg)
                logger.warning(f"[UPDATED] {clean_msg}")
            elif is_first_run or not has_old_paleofile:
                logger.info(f"[INIT] {p_key}: {p_val}")
            else:
                clean_msg = f"{p_key}: {p_val}"
                report['NEW'].append(clean_msg)
                logger.warning(f"[NEW] {clean_msg}")
    else:
        # If the columns are unavailable, preserve the previous Paleofile facts
        # instead of marking everything as LOST.
        for key, value in old_facts.items():
            if key.startswith("PALEOFIL:"):
                current_facts[key] = value
                seen_in_this_session.add(key)

    # [5] ОБРАБОТКА ПРОПАВШИХ (Иерархический вывод в порядке снапшота)
    all_old_keys = list(old_facts.keys()) # Берем список ключей в порядке их записи
    seen_in_this_session = seen_in_this_session # (для контекста)
    
    # Собираем страницы в порядке их появления в старой памяти
    old_pages_ordered = []
    for k in all_old_keys:
        if k.startswith("PALEOFIL:"):
            continue
        if k not in seen_in_this_session:
            p_name = k.split(":", 1)[1] if k.startswith("DATA:") else old_facts[k].split(" | ")[-1]
            if p_name not in old_pages_ordered:
                old_pages_ordered.append(p_name)

    for page in old_pages_ordered:
        # 1. Сначала DATA страницы (если она пропала)
        d_key = f"DATA:{page}"
        if d_key in all_old_keys and d_key not in seen_in_this_session:
            old_v = old_facts[d_key]
            clean_msg = f"{d_key}: {old_v}"
            report['LOST'].append(clean_msg); logger.warning(f"[LOST] {clean_msg}")

        # 2. Затем все Виды этой страницы (в порядке их записи в снапшоте)
        for k in all_old_keys:
            if k.startswith("SPECIES:") and k not in seen_in_this_session:
                if old_facts[k].split(" | ")[-1] == page:
                    val_parts = old_facts[k].split(" | ")
                    clean_val = " | ".join(val_parts[:-1])
                    clean_msg = f"{k}: {clean_val}"
                    report['LOST'].append(clean_msg); logger.warning(f"[LOST] {clean_msg}")

                    # Структурированный кандидат на миграцию (в реестр пишем позже,
                    # после матчинга, чтобы не хоронить переехавшие виды)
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

    # [5.0] ПРОПАВШИЕ PALEOFIL-ЗАПИСИ
    if has_paleofile_columns:
        for k in all_old_keys:
            if not k.startswith("PALEOFIL:") or k in seen_in_this_session:
                continue
            clean_msg = f"{k}: {old_facts[k]}"
            report['LOST'].append(clean_msg)
            logger.warning(f"[LOST] {clean_msg}")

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
    mode_str = config.RESEARCH_MODE.upper()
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
    logger.info("=== FINAL AUDIT REPORT ===")
    final_report_structure = [
        ('NEW DATA FOUND', report['NEW']),
        ('UPDATED SCIENTIFIC DATA', report['UPDATED']),
        ('LOST DATA (MISSING IN SOURCE)', report['LOST']),
        ('RESURRECTED DATA', report['RESURRECTED']),
        ('MIGRATED SPECIES', report['MIGRATED'])
    ]
    for idx, (title, items) in enumerate(final_report_structure, 1):
        logger.info(f"[{idx}] {title} ({len(items)})")
        for item in items: logger.info(item)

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

if __name__ == "__main__":
    run_final_audit()