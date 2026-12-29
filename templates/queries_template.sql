-- Prehistoric Fauna Library: Useful SQL Queries
-- Таблицы группы: {table_species}, {table_taxonomy}, {table_occurrences}
-- Общие таблицы: {table_formations}, {table_geology}

-- Вывести все записи (Научная сортировка)
SELECT * FROM {table_species}
ORDER BY genus ASC, is_type DESC, year ASC;

-- Поиск по конкретному роду
-- SELECT * FROM {table_species} WHERE genus = 'Tyrannosaurus';

-- Находки PBDB для конкретного вида (связь по asset_id)
-- age_max/age_min — возраст находки из PBDB, млн лет
-- status: valid — формация пересекается с возрастом вида; controversial — вне его
-- SELECT * FROM {table_occurrences} WHERE asset_id = 'Tyrannosaurus_rex';

-- Возраст каждой находки
-- SELECT asset_id, formation, age_max, age_min, status FROM {table_occurrences};

-- Только спорные находки
-- SELECT * FROM {table_occurrences} WHERE status = 'controversial';

-- Таксономия группы
-- SELECT * FROM {table_taxonomy};

-- Формации (общие для всех групп)
-- source: wiki (числовой возраст Wikipedia), geo (geochronology_ref), pbdb (PBDB strata/list)
-- SELECT * FROM {table_formations};

-- Геохронологическая шкала (общая для всех групп)
-- SELECT * FROM {table_geology};