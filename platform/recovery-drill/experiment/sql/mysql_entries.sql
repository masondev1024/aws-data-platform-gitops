SELECT id, user_id, item_id
FROM raffle_entries
WHERE user_id IN ({users}) OR item_id IN ({items})
LIMIT %s
