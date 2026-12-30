import sys
sys.dont_write_bytecode = True

# ========================================================================
#
# PREHISTORIC FAUNA LIBRARY (PFL)
# USER CONFIG — ПОЛЬЗОВАТЕЛЬСКИЕ НАСТРОЙКИ
#
# Этот файл — «простой настройщик»: режимы, список, BRIEF_CONSOLE.
# Ничего внутреннего здесь нет.
#
# Внутренние константы (пути, таблицы, таксономические узлы, веса статусов),
# расчёт производных значений и формат/запись мастер-каталога лежат
# в scripts/internal_config.py. Он импортирует этот файл и сам считает
# все производные значения.
#
# ========================================================================

# [0] СИСТЕМНЫЕ НАСТРОЙКИ (SYSTEM)
# BRIEF_CONSOLE: Режим вывода в консоль
# True  — лаконичные отчеты (одна строка на скрипт)
# False — подробная техническая информация и прогресс-бары
BRIEF_CONSOLE = False


# [1] ГЛОБАЛЬНЫЕ РЕЖИМЫ ИССЛЕДОВАНИЯ (THE MASTER SWITCH)
# Укажите список групп животных для research-пайплайна.
# Пайплайн пройдёт по ним последовательно. Первый режим в списке
# используется как активный для одиночных скриптов и production-блока.
# Одиночная строка тоже поддерживается: RESEARCH_MODE = "ichthyosaurs".
RESEARCH_MODE = ["dinosaurs", "pterosaurs", "ichthyosaurs", "sauropterygians", "mosasaurs"]


# [2] ЛОГИКА СБОРА ДАННЫХ (DATA INPUT & FETCH SETTINGS)
# USE_CUSTOM_LIST: True — парсить только список родов из custom_lists/, False — полный обход дерева
USE_CUSTOM_LIST = False
CUSTOM_LIST_NAME = "test_pages.csv"
CREATE_CUSTOM_LIST_DIR = True
