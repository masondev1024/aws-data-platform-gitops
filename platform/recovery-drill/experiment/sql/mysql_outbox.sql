SELECT event_id, aggregate_type, aggregate_id, event_type, event_version, payload
FROM raffle_outbox_events
WHERE aggregate_id IN (
    SELECT id FROM raffle_entries WHERE user_id IN ({users}) OR item_id IN ({items})
)
OR CAST(JSON_UNQUOTE(JSON_EXTRACT(payload, '$.data.user_id')) AS UNSIGNED) IN ({users})
OR CAST(JSON_UNQUOTE(JSON_EXTRACT(payload, '$.data.item_id')) AS UNSIGNED) IN ({items})
LIMIT %s
