SELECT count(*) AS facts, count(DISTINCT event_id) AS events, count(DISTINCT entry_id) AS entries
FROM "{database}"."{table}" FOR VERSION AS OF {snapshot}
