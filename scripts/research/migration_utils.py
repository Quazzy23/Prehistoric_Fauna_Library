import sys
sys.dont_write_bytecode = True

# ========================================================================
#
# PREHISTORIC FAUNA LIBRARY (PFL)
# MIGRATION UTILS — общие помощники сопоставления научных миграций.
#
# Используются аудитом (audit_tool.py) и legacy-парсером (parse_wiki_details.py),
# чтобы оба механизма сравнивали видовые эпитеты одинаково.
#
# ========================================================================

# Латинские падежные/родовые окончания видового эпитета.
# При переезде в род другого грамматического рода эпитет меняет окончание
# (-us / -um / -a / -is / -e / -er / -ra / -rum), но основа остаётся прежней.
EPITHET_ENDINGS = ("us", "um", "is", "e", "a", "i", "os", "on", "er", "ra", "rum")
MIN_EPITHET_STEM = 3

MISSING_META = "-"


def epithet_stems(epithet):
    """
    Возвращает набор возможных основ эпитета.
    Учитывает латинское согласование: bonus/bona/bonum -> bon,
    gracilis/gracile -> gracil, niger/nigra/nigrum -> nig.
    """
    word = str(epithet or "").strip().lower()
    stems = {word}
    for end in EPITHET_ENDINGS:
        if word.endswith(end) and len(word) - len(end) >= MIN_EPITHET_STEM:
            stems.add(word[:-len(end)])
    return stems


def same_epithet_base(a, b):
    """Совпадают ли основы эпитетов (точное совпадение или пересечение основ)."""
    a, b = str(a or "").strip().lower(), str(b or "").strip().lower()
    if not a or not b:
        return False
    if a == b:
        return True
    return bool(epithet_stems(a) & epithet_stems(b))


def has_valid_meta(value):
    """Автор/год пригодны для сверки: не пустые и не '-'."""
    v = str(value or "").strip()
    return bool(v) and v != MISSING_META
