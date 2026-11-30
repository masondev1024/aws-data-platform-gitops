"""Cohort fixtures and independent MySQL writer-snapshot verification."""

from contextlib import closing
from datetime import datetime, timedelta
import json
import os
from pathlib import Path
import sys
from uuid import UUID

from common import EVENT, SIZE, TOTAL, canonical, digest, logical_id, prefix, require, write_matching


def connection():
    import pymysql
    # Use the checkout's real RDS CA / hostname-verification policy.
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "app"))
    from db import db_tls_options
    return pymysql.connect(host=os.environ["DB_WRITER_HOST"], port=int(os.getenv("DB_PORT", "3306")),
                           user=os.environ["DB_APP_USER"], password=os.environ["DB_APP_PASSWORD"],
                           database=os.environ["DB_NAME"], autocommit=False, charset="utf8mb4",
                           connect_timeout=5, read_timeout=20, write_timeout=10, **db_tls_options())


def writer_target():
    locator = [os.environ["DB_WRITER_HOST"].lower(), int(os.getenv("DB_PORT", "3306")), os.environ["DB_NAME"]]
    return digest(canonical(locator).encode())


def names(session, run, arm, kind):
    return [f"{prefix(session, run, arm)}-{kind}{i:03d}" for i in range(1, SIZE + 1)]


def placeholders(values):
    return ",".join(["%s"] * len(values))


def lookup(cur, session, run, arm):
    users, items = {}, {}
    for label, table, field, target in (("u", "users", "username", users), ("i", "raffle_items", "title", items)):
        keys = names(session, run, arm, label)
        cur.execute(f"SELECT id,{field} FROM {table} WHERE {field} IN ({placeholders(keys)}) ORDER BY {field}", keys)
        rows = cur.fetchall()
        require([r[1] for r in rows] == keys, f"incomplete or ambiguous {table} fixtures")
        target.update((row[0], index) for index, row in enumerate(rows, 1))
    return users, items


def seed(session, run, arm):
    from werkzeug.security import generate_password_hash
    password = os.environ["TEST_PASSWORD"]
    require(12 <= len(password) <= 128, "TEST_PASSWORD needs 12-128 characters")
    verifier = generate_password_hash(password)
    with closing(connection()) as db, db.cursor() as cur:
        cur.executemany("INSERT INTO users(username,password) VALUES(%s,%s)",
                        [(u, verifier) for u in names(session, run, arm, "u")])
        cur.executemany("INSERT INTO raffle_items(title,end_time) VALUES(%s,UTC_TIMESTAMP()+INTERVAL 1 DAY)",
                        [(i,) for i in names(session, run, arm, "i")])
        lookup(cur, session, run, arm)
        db.commit()
    return {"users": SIZE, "items": SIZE}


def read_fixtures(session, run, arm):
    with closing(connection()) as db, db.cursor() as cur:
        return lookup(cur, session, run, arm)


def oracle_rows(users, items, entries, events):
    require(len(entries) == len(events) == TOTAL, f"expected {TOTAL} entries/outbox rows, got {len(entries)}/{len(events)}")
    by_id = {}
    logical_keys = set()
    for entry, user, item in entries:
        require(user in users and item in items, "entry crosses the cohort boundary")
        key = logical_id(users[user], items[item])
        require(entry not in by_id and key not in logical_keys, "duplicate source entry or normalized identity")
        by_id[entry] = (user, item, key)
        logical_keys.add(key)

    records = []
    event_ids, matched = set(), set()
    for eid, kind, entry, event_type, version, raw in events:
        require(kind == "raffle_entry" and event_type == EVENT and version == 1, "outbox contract mismatch")
        require(entry in by_id and entry not in matched and eid not in event_ids, "orphan or duplicate outbox event")
        require(str(UUID(eid)) == eid and UUID(eid).version == 4, "invalid outbox event UUID")
        user, item, key = by_id[entry]
        payload = json.loads(raw)
        expect = {"entry_id": entry, "user_id": user, "item_id": item}
        require(set(payload) == {"event_id", "event_type", "event_version", "occurred_at", "data"} and
                payload["event_id"] == eid and payload["event_type"] == EVENT and
                type(payload["event_version"]) is int and payload["event_version"] == 1 and
                canonical(payload["data"]) == canonical(expect), "entry and outbox payload disagree")
        occurred = datetime.fromisoformat(payload["occurred_at"].replace("Z", "+00:00"))
        require(occurred.utcoffset() == timedelta(0), "expected UTC occurrence time")
        records.append({**expect, "event_id": eid, "occurred_at": payload["occurred_at"],
                        "payload_sha256": digest(canonical(payload).encode()),
                        "logical_user": users[user], "logical_item": items[item], "logical_entry": key})
        matched.add(entry)
        event_ids.add(eid)
    require(logical_keys == set(range(1, TOTAL + 1)), "normalized 100x100 cohort incomplete")
    return sorted(records, key=lambda r: r["logical_entry"])


def export(session, run, arm, folder):
    with closing(connection()) as db, db.cursor() as cur:
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        cur.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
        users, items = lookup(cur, session, run, arm)
        u, i = placeholders(users), placeholders(items)
        sql_dir = Path(__file__).resolve().parents[1] / "experiment/sql"
        args = (*users, *items)
        entries_sql = (sql_dir / "mysql_entries.sql").read_text().format(users=u, items=i)
        cur.execute(entries_sql, (*args, TOTAL + 1))
        entries = cur.fetchall()
        # Both directions: include records claiming a cohort entry OR a cohort user/item.
        # A valid-looking inner join alone hides orphaned events.
        outbox_sql = (sql_dir / "mysql_outbox.sql").read_text().format(users=u, items=i)
        cur.execute(outbox_sql, (*args, *args, TOTAL + 1))
        events = cur.fetchall()
        db.rollback()
    records = oracle_rows(users, items, entries, events)
    data = "".join(canonical(r) + "\n" for r in records).encode()
    write_matching(folder / "source.jsonl", data)
    result = {"session_id": session, "run_id": run, "arm": arm, "topic": f"raffle.{session}.{run}.{arm}", "unique_entries": len(records), "source_sha256": digest(data),
              "normalized_sha256": digest(canonical([(r["logical_user"], r["logical_item"]) for r in records]).encode())}
    write_matching(folder / "oracle.json", (canonical(result) + "\n").encode())
    return result
