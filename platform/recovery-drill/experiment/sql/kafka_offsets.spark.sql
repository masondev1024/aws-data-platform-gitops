-- Run over the Spark Kafka source after assigning the three frozen [start, end) ranges.
SELECT topic, partition, count(*) AS deliveries, count(DISTINCT offset) AS distinct_offsets,
       min(offset) AS first_offset, max(offset) + 1 AS end_offset,
       count_if(key IS NULL OR NOT (
           CAST(key AS STRING) <=> get_json_object(CAST(value AS STRING), '$.data.entry_id')
       )) AS bad_keys
FROM kafka_deliveries
GROUP BY topic, partition
ORDER BY topic, partition
