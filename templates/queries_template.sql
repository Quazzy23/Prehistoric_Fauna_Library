-- Prehistoric Fauna Library: Useful SQL Queries

-- Вывести все записи (Научная сортировка)
SELECT * FROM {table_species} 
ORDER BY genus ASC, is_type DESC, year ASC;

-- Поиск по конкретному роду
-- SELECT * FROM {table_species} WHERE genus = 'Tyrannosaurus';

-- Находки PBDB для конкретного вида (связь по asset_id)
-- SELECT * FROM occurrences WHERE asset_id = 'Tyrannosaurus_rex';