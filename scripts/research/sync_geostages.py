import sys
sys.dont_write_bytecode = True  # Сначала запрещаем
import csv
import os
import re
import time
import logging
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import config
import internal_config

# --- ПУТИ К ФАЙЛАМ ---
BASE_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))

GEO_CSV = os.path.join(BASE_DIR, internal_config.GEOCHRONOLOGY_REF_CSV)
SOURCE_CSV = os.path.join(BASE_DIR, internal_config.WIKI_FAUNA_RAW_CSV)
SYNCED_CSV = os.path.join(BASE_DIR, internal_config.WIKI_FAUNA_SYNCED_CSV)

# Настройка логов
LOG_FILE = os.path.join(internal_config.MODE_LOGS_DIR, "sync_geostages.log")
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

def get_geological_stages():
    """Загружает ярусы, вычисляет границы и обрабатывает NULL."""
    if not os.path.exists(GEO_CSV): 
        logging.error(f"Geochronology file not found: {GEO_CSV}")
        return []
    
    logging.info(f"Opening geochronology reference: {GEO_CSV}")
    with open(GEO_CSV, 'r', encoding='utf-8-sig') as f:
        raw_data = list(csv.DictReader(f, delimiter=';'))
    
    logging.info(f"Geochronology: Loaded {len(raw_data)} units")
    
    stages = []
    for i in range(len(raw_data)):
        row = raw_data[i]
        name = row['stage'] if row['stage'] != "-" else row['period']
        if not name or name == "-": continue
        
        try:
            older = round(float(row['start_ma'] or 0), 4)
            younger = round(float(raw_data[i-1]['start_ma']), 4) if i > 0 else 0.0
            err_raw = str(row.get('uncertainty', '0')).upper()
            error = round(float(err_raw), 4) if err_raw not in ["NULL", "-", "", "NONE"] else 0.0
            
            stages.append({'name': name, 'older': older, 'younger': younger, 'error': error})
        except: continue
    return stages

def format_age_bound(value):
    rounded = round(float(value), 4)
    if rounded.is_integer():
        return str(int(rounded))
    return f"{rounded:.4f}".rstrip("0").rstrip(".")


def format_age_range(older, younger):
    older_text = format_age_bound(older)
    younger_text = format_age_bound(younger)
    if older_text == younger_text:
        return older_text
    return f"{older_text}–{younger_text}"


def parse_age_bounds(age_value):
    """Возвращает числовые (age_max, age_min) в Ma без знаков приблизительности."""
    text = str(age_value or '').strip()
    if not text or text in (MISSING_VAL, "Unknown"):
        return None

    text = text.replace(',', ' ')
    text = re.sub(r'[~≈?]', ' ', text)
    text = re.sub(
        r'\b(?:ca\.?|circa|approx\.?|approximately|about)\b',
        ' ',
        text,
        flags=re.IGNORECASE,
    )
    numbers = re.findall(r'\d+(?:\.\d+)?', text)
    if not numbers:
        return None

    first = round(float(numbers[0]), 4)
    if len(numbers) == 1:
        return first, first
    second = round(float(numbers[1]), 4)
    return max(first, second), min(first, second)


def get_stage_age_units():
    """Возвращает интервалы для stage, 'Epoch Period' и period из ICS."""
    if not os.path.exists(GEO_CSV):
        return {}

    with open(GEO_CSV, 'r', encoding='utf-8-sig') as f:
        raw_data = list(csv.DictReader(f, delimiter=';'))

    units = {}
    epoch_ranges = {}
    period_ranges = {}

    for i, row in enumerate(raw_data):
        try:
            older = round(float(row['start_ma'] or 0), 4)
            younger = round(float(raw_data[i-1]['start_ma']), 4) if i > 0 else 0.0
        except (TypeError, ValueError):
            continue

        stage = str(row.get('stage') or '').strip()
        epoch = str(row.get('epoch') or '').strip()
        period = str(row.get('period') or '').strip()

        if stage and stage != MISSING_VAL:
            units.setdefault(stage.casefold(), (older, younger))

        if period and period != MISSING_VAL:
            bounds = period_ranges.get(period)
            if bounds is None:
                period_ranges[period] = [older, younger]
            else:
                bounds[0] = max(bounds[0], older)
                bounds[1] = min(bounds[1], younger)

            if epoch and epoch != MISSING_VAL:
                epoch_name = f"{epoch} {period}"
                bounds = epoch_ranges.get(epoch_name)
                if bounds is None:
                    epoch_ranges[epoch_name] = [older, younger]
                else:
                    bounds[0] = max(bounds[0], older)
                    bounds[1] = min(bounds[1], younger)

    for name, bounds in epoch_ranges.items():
        units.setdefault(name.casefold(), (bounds[0], bounds[1]))
    for name, bounds in period_ranges.items():
        units.setdefault(name.casefold(), (bounds[0], bounds[1]))
    return units


def resolve_stage_age_bounds(stage_value, units):
    raw_stage = str(stage_value or '').strip()
    if not raw_stage or raw_stage in (MISSING_VAL, "Unknown"):
        return None

    parts = [
        part.strip()
        for part in re.split(r'\s*[-–—]\s*', raw_stage)
        if part.strip()
    ]
    if not parts:
        return None

    bounds = []
    for part in parts:
        unit = units.get(part.casefold())
        if unit is None:
            return None
        bounds.append(unit)

    older = max(item[0] for item in bounds)
    younger = min(item[1] for item in bounds)
    if older < younger:
        older, younger = younger, older
    return older, younger


def sync_stages():
    logging.info("--- SCRIPT START: SYNC_GEOSTAGES ---")
    if config.BRIEF_CONSOLE:
        print("SYNC_GEOSTAGES...", end=" ", flush=True)
    else:
        print("Starting script: SYNC_GEOSTAGES")

    stages_ref = get_geological_stages()
    if not stages_ref:
        print("[ERROR] No geochronology data loaded! Check logs.")
        logging.error("No geochronology data loaded")
        return False

    stage_age_units = get_stage_age_units()

    if not os.path.exists(SOURCE_CSV):
        msg = f"Raw Wikipedia fauna file not found: {SOURCE_CSV}"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    logging.info(f"Opening raw Wikipedia fauna for syncing: {SOURCE_CSV}")
    with open(SOURCE_CSV, 'r', encoding='utf-8-sig') as f:
        csv_reader = csv.DictReader(f, delimiter=';')
        # [!] Запоминаем заголовки автоматически
        headers = list(csv_reader.fieldnames or [])
        reader = list(csv_reader)

    if "age" not in headers:
        msg = f"Raw Wikipedia fauna file has no 'age' column: {SOURCE_CSV}"
        logging.error(msg)
        print(f"[ERROR] {msg}")
        return False

    age_header_index = headers.index("age")
    output_headers = (
        headers[:age_header_index]
        + ["age_max", "age_min"]
        + headers[age_header_index + 1:]
    )
    
    total = len(reader)
    logging.info(f"Started synchronization for {total} species")
    if not config.BRIEF_CONSOLE:
        print(f"Total species to process: {total}")

    synced_data = []
    report_fixed = []
    report_ok = []
    report_filled = []
    report_skipped = []
    report_out_of_bounds = []

    for i, row in enumerate(reader, 1):
        if not config.BRIEF_CONSOLE:
            sys.stdout.write(f"\rSyncing... [{i}/{total}]")
            sys.stdout.flush()

        full_name = f"{row['genus']} {row['species']}"
        age_raw = row.pop('age', None)
        age_str = str(age_raw or '').strip()
        current_stage = str(row.get('stage') or '').strip()
        age_bounds = parse_age_bounds(age_str)

        # 1. Заполняем отсутствующую дату границами stage
        if age_bounds is None:
            stage_bounds = resolve_stage_age_bounds(current_stage, stage_age_units)
            if stage_bounds is not None:
                older, younger = stage_bounds
                d_max = round(max(older, younger), 4)
                d_min = round(min(older, younger), 4)
                row['age_max'] = format_age_bound(d_max)
                row['age_min'] = format_age_bound(d_min)
                filled_age = format_age_range(d_max, d_min)
                msg = (
                    f"{full_name}: FILL (No age data) stage '{current_stage}' "
                    f"-> {filled_age} Ma"
                )
                logging.info(msg)
                report_filled.append(msg)
                synced_data.append(row)
                continue

            row['age_max'] = MISSING_VAL
            row['age_min'] = MISSING_VAL
            msg = f"{full_name}: SKIP (No age data, stage not resolved: {current_stage})"
            logging.warning(msg)
            report_skipped.append(full_name)
            synced_data.append(row)
            continue

        # 2. Записываем числовые границы без знаков приблизительности
        d_max, d_min = age_bounds
        row['age_max'] = format_age_bound(d_max)
        row['age_min'] = format_age_bound(d_min)

        # 3. Поиск пересечений
        matches = []
        for st in stages_ref:
            overlap_start = max(d_min, st['younger'])
            overlap_end = min(d_max, st['older'])
            intersection = round(overlap_end - overlap_start, 4)

            if d_max == d_min: # Точка
                # Мы делаем старую границу исключающей (<), чтобы точка 66.0 
                # попадала в Maastrichtian [66.0 - 72.1), а не в Danian [61.6 - 66.0)
                if (st['younger'] - st['error']) <= d_max < (st['older'] + st['error']):
                    matches.append({'name': st['name'], 'marginal': False})
            elif intersection > 0:
                is_marginal = intersection < st['error']
                matches.append({'name': st['name'], 'marginal': is_marginal})

        # 4. Фильтрация маргинальных зацепов
        final_selection = [m['name'] for m in matches if not m['marginal']]
        if not final_selection and matches:
            final_selection = [m['name'] for m in matches]

        if not final_selection:
            # Ищем границы для лога
            max_limit = max(st['older'] for st in stages_ref)
            min_limit = min(st['younger'] for st in stages_ref)
            
            # ЭТО ОШИБКА (ERROR): данные выходят за пределы шкалы
            msg = f"{full_name}: ERROR (Out of bounds: {age_str}) [{d_max}-{d_min} Ma] is outside scale [{max_limit}-{min_limit} Ma]"
            logging.error(msg)
            report_out_of_bounds.append(f"{full_name} ({age_str})")
            synced_data.append(row)
            continue

        # Собираем диапазон ярусов
        res_names = []
        for st in reversed(stages_ref):
            if st['name'] in final_selection and st['name'] not in res_names:
                res_names.append(st['name'])
        
        new_stage = res_names[0] if len(res_names) == 1 else f"{res_names[0]}-{res_names[-1]}"

        # Собираем границы выбранного диапазона времени для обоснования в логе
        matched_stages = [st for st in stages_ref if st['name'] in final_selection]
        # Границы "цели": самый старый из ярусов и самый молодой
        ref_older = max(st['older'] for st in matched_stages)
        ref_younger = min(st['younger'] for st in matched_stages)
        # Максимальная погрешность в этом диапазоне (для справки)
        ref_err = max(st['error'] for st in matched_stages)
        
        # Формируем строку обоснования: [Вид Ma] vs [Ярус Ma ± погрешность]
        age_justification = f"[{d_max}-{d_min} Ma] vs [{ref_older}-{ref_younger} Ma ±{ref_err}]"

        # 5. Сверка и Логирование
        clean_current = current_stage.replace('-', ' ').lower()
        clean_new = new_stage.replace('-', ' ').lower()

        if clean_new == clean_current:
            # СТАТУС OK: только в лог (INFO)
            log_msg = f"{full_name}: OK ({new_stage}) {age_justification}"
            logging.info(log_msg)
            report_ok.append(log_msg)
        else:
            # СТАТУС FIX: предупреждение в лог (WARNING)
            log_msg = f"{full_name}: FIX ({current_stage} -> {new_stage}) {age_justification}"
            logging.warning(log_msg)
            report_fixed.append(log_msg)
            row['stage'] = new_stage
        
        synced_data.append(row)

    # 6. ЗАВЕРШЕНИЕ
    if not config.BRIEF_CONSOLE:
        print()
    logging.info("Synchronization completed.")

    # Статистика
    logging.info(f"Total species processed: {total}")
    logging.info(f"Stages updated: {len(report_fixed)}")
    logging.info(f"Ages filled from stage: {len(report_filled)}")
    if report_skipped:
        logging.warning(f"Skipped (no age data): {len(report_skipped)}")
    if report_out_of_bounds:
        logging.error(f"Errors (OUT OF BOUNDS): {len(report_out_of_bounds)}")

    if config.BRIEF_CONSOLE:
        print(
            f"{len(report_fixed)} stages synchronized, "
            f"{len(report_filled)} ages filled"
        )
    else:
        print("Synchronization completed.")
        print(f"Total species processed: {total}")
        print(f"Stages updated: {len(report_fixed)}")
        print(f"Ages filled from stage: {len(report_filled)}")
        if report_skipped:
            print(f"Skipped (no age data): {len(report_skipped)}")
        if report_out_of_bounds:
            print(f"Errors (OUT OF BOUNDS): {len(report_out_of_bounds)}")

    # Сохранение
    saved = False
    if synced_data:
        try:
            os.makedirs(os.path.dirname(SYNCED_CSV), exist_ok=True)
            with open(SYNCED_CSV, 'w', newline='', encoding='utf-8-sig') as f:
                # Используем захваченные заголовки (headers)
                writer = csv.DictWriter(f, fieldnames=output_headers, delimiter=';')
                writer.writeheader()
                writer.writerows(synced_data)
            
            path_msg = f"Synced Wikipedia fauna saved to {os.path.abspath(SYNCED_CSV)}"
            if not config.BRIEF_CONSOLE:
                print(path_msg)
            logging.info(path_msg)
            saved = True
        except Exception as e:
            err_msg = f"Save failed: {e}"
            print(f"[ERROR] {err_msg}")
            logging.error(err_msg)

    if report_out_of_bounds and not config.BRIEF_CONSOLE:
        print("Out-of-bounds cases (see log for details):")
        for err in report_out_of_bounds:
            print(f"[ERROR] {err}")

    if not config.BRIEF_CONSOLE:
        print("Script ended: SYNC_GEOSTAGES")

    # СВОДКА СИНХРОНИЗАЦИИ В ЛОГ
    logging.info("=== GEO STAGE SYNC SUMMARY ===")

    audit_lists = [
        (
            'STAGES UPDATED (FIX)',
            [f"Total updated: {len(report_fixed)}"],
            len(report_fixed),
            logging.WARNING if report_fixed else logging.INFO,
        ),
        (
            'STAGES MATCHING (OK)',
            [f"Total matches: {len(report_ok)}"],
            len(report_ok),
            logging.INFO,
        ),
        ('AGES FILLED FROM STAGE', report_filled, len(report_filled), logging.INFO),
        (
            'SKIPPED (NO AGE DATA)',
            report_skipped,
            len(report_skipped),
            logging.WARNING if report_skipped else logging.INFO,
        ),
        (
            'ERRORS (OUT OF BOUNDS)',
            report_out_of_bounds,
            len(report_out_of_bounds),
            logging.ERROR if report_out_of_bounds else logging.INFO,
        ),
    ]

    for idx, (title, items, count, level) in enumerate(audit_lists, 1):
        logging.log(level, f"[{idx}] {title} ({count})")
        for item in items:
            logging.log(level, item)

    logging.info("--- SCRIPT END: SYNC_GEOSTAGES ---")
    return saved

if __name__ == "__main__":
    ok = sync_stages()
    if not ok:
        sys.exit(1)