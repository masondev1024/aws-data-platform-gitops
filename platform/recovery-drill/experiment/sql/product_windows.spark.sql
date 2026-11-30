-- Both input views use UTC occurred_at. Keep windows missing from either side.
WITH source_counts AS (
    SELECT item_id, window(occurred_at, '5 minutes').start AS window_start, count(*) AS n
    FROM mysql_source GROUP BY item_id, window(occurred_at, '5 minutes')
), fact_counts AS (
    SELECT item_id, window(occurred_at, '5 minutes').start AS window_start, count(*) AS n
    FROM snapshot_facts GROUP BY item_id, window(occurred_at, '5 minutes')
)
SELECT item_id, window_start, coalesce(s.n, 0) AS source_count,
       coalesce(f.n, 0) AS fact_count, coalesce(f.n, 0) - coalesce(s.n, 0) AS delta
FROM source_counts s FULL OUTER JOIN fact_counts f USING (item_id, window_start)
ORDER BY item_id, window_start
