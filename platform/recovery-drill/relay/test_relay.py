import json
import multiprocessing
import os
from pathlib import Path
import ssl
import sys
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import relay


def test_client_only_offers_verified_tls_and_iam():
    pytest.importorskip("kafka")
    conf = relay.broker_options(["host:9098"])
    assert conf["security_protocol"] == "SASL_SSL" and conf["sasl_mechanism"] == "OAUTHBEARER"
    assert conf["ssl_context"].verify_mode == ssl.CERT_REQUIRED and conf["ssl_context"].check_hostname
    assert conf["ssl_check_hostname"] and not conf["allow_auto_create_topics"]


def test_wrong_oracle_cannot_cross_session_or_arm(tmp_path):
    identity = relay.scope("session-a", "demo", "candidate")
    relay.save(tmp_path / "oracle.json", dict(**relay.scope("session-b", "demo", "candidate")))
    with pytest.raises(ValueError, match="another cohort"):
        relay.read_source(tmp_path, identity)
    assert identity["topic"] == "raffle.session-a.demo.candidate"
    assert relay.prefix("session-a", "demo", "candidate") != relay.prefix("session-b", "demo", "candidate")


@pytest.mark.parametrize("fault", [None, "account", "session", "name", "plaintext"])
def test_brokers_must_belong_to_session_and_use_private_iam(monkeypatch, fault):
    boto3 = pytest.importorskip("boto3")
    arn = "arn:aws:kafka:ap-northeast-2:123456789012:cluster/rd-session-a/uuid"
    monkeypatch.setenv("EXPECTED_ACCOUNT_ID", "222222222222" if fault == "account" else "123456789012")
    cluster = dict(ClusterArn=arn, State="ACTIVE", ClusterName="other" if fault == "name" else "rd-session-a",
                   Tags={"Session": "session-b" if fault == "session" else "session-a"})
    host = "b-1.example.kafka.ap-northeast-2.amazonaws.com:" + ("9092" if fault == "plaintext" else "9098")
    client = SimpleNamespace(describe_cluster_v2=lambda **_: {"ClusterInfo": cluster},
                             get_bootstrap_brokers=lambda **_: {"BootstrapBrokerStringSaslIam": host})
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: client)
    if fault is None:
        assert relay.scoped_bootstrap(arn, "session-a") == [host]
    else:
        with pytest.raises(ValueError):
            relay.scoped_bootstrap(arn, "session-a")


@pytest.mark.parametrize("session,run,arm", [("../file", "demo", "baseline"), ("session-a", "a.b", "baseline"),
                                               ("session-a", "demo", "baseline.extra")])
def test_invalid_topic_scope(session, run, arm):
    with pytest.raises(ValueError):
        relay.scope(session, run, arm)


def seed_local(db, identity):
    from schema import SCHEMA_STATEMENTS
    prefix = relay.prefix(identity["session_id"], identity["run_id"], identity["arm"])
    with db.cursor() as cur:
        for ddl in SCHEMA_STATEMENTS:
            cur.execute(ddl)
        users, items = [], []
        for i in range(1, 101):
            cur.execute("INSERT INTO users(username,password) VALUES (%s,'unused')", (f"{prefix}-u{i:03d}",))
            users.append(cur.lastrowid)
            cur.execute("INSERT INTO raffle_items(title,end_time) VALUES (%s,UTC_TIMESTAMP())", (f"{prefix}-i{i:03d}",))
            items.append(cur.lastrowid)
        cur.executemany("INSERT INTO raffle_entries(user_id,item_id) VALUES(%s,%s)",
                        [(u,i) for u in users for i in items])
        cur.execute("SELECT id,user_id,item_id FROM raffle_entries WHERE user_id IN (" + relay.placeholders(users) + ")", users)
        arguments = []
        for entry,user,item in cur.fetchall():
            eid = str(uuid4())
            value = {"event_id": eid, "event_type": relay.EVENT, "event_version": 1,
                     "occurred_at": "2026-01-01T00:00:00.123456Z",
                     "data": dict(entry_id=entry,user_id=user,item_id=item)}
            arguments.append((eid,entry,relay.EVENT,json.dumps(value)))
        cur.executemany("""INSERT INTO raffle_outbox_events(event_id,aggregate_type,aggregate_id,event_type,event_version,payload)
                           VALUES (%s,'raffle_entry',%s,%s,1,%s)""", arguments)
    db.commit()


def local_armed_relay(folder, identity, broker):
    """Fresh process: a real os._exit leaves the DB connection for MySQL to roll back."""
    import pymysql
    from kafka import KafkaConsumer, KafkaProducer
    db = pymysql.connect(host="127.0.0.1", port=int(os.environ["RELAY_TEST_MYSQL_PORT"]),
                         database="relay_test", user="root", password=os.getenv("RELAY_TEST_MYSQL_PASSWORD",""))
    producer = KafkaProducer(bootstrap_servers=broker, acks="all", enable_idempotence=True)
    consumer = KafkaConsumer(bootstrap_servers=broker, group_id=identity["topic"] + ".relay", enable_auto_commit=False)
    rows, fingerprint = relay.read_source(folder, identity)
    relay.run(db, producer, consumer, folder, identity, rows, fingerprint, "local-test", time.time()+90,
              fault_after_acks=100)


@pytest.mark.skipif(not os.getenv("RELAY_TEST_MYSQL_PORT") or not os.getenv("RELAY_TEST_KAFKA_PORT"),
                    reason="requires disposable loopback MySQL 8 and Kafka listeners")
@pytest.mark.parametrize("crash", [False, True])
def test_local_mysql_kafka_roundtrip(tmp_path, monkeypatch, crash):
    import pymysql
    from kafka import KafkaAdminClient, KafkaConsumer, KafkaProducer
    from kafka.admin import NewTopic
    import source

    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "app"))
    def connect():
        return pymysql.connect(host="127.0.0.1", port=int(os.environ["RELAY_TEST_MYSQL_PORT"]),
                               database="relay_test", user="root", password=os.getenv("RELAY_TEST_MYSQL_PASSWORD",""))
    monkeypatch.setattr(source, "connection", connect)
    identity = relay.scope("session-a", uuid4().hex, "candidate" if crash else "baseline")
    broker = "127.0.0.1:" + os.environ["RELAY_TEST_KAFKA_PORT"]
    admin = KafkaAdminClient(bootstrap_servers=broker)
    try:
        admin.create_topics([NewTopic(identity["topic"], num_partitions=3, replication_factor=1)])
    finally:
        admin.close()
    db = connect()
    producer = KafkaProducer(bootstrap_servers=broker, acks="all", enable_idempotence=True)
    consumer = KafkaConsumer(bootstrap_servers=broker, group_id=identity["topic"] + ".relay", enable_auto_commit=False)
    def publish():
        return relay.run(db, producer, consumer, tmp_path, identity, records, fingerprint, "local-test", time.time()+90)
    try:
        seed_local(db, identity)
        source.export(identity["session_id"], identity["run_id"], identity["arm"], tmp_path)
        records, fingerprint = relay.read_source(tmp_path, identity)
        with pytest.raises(ValueError, match="cross-cohort"):
            relay.publish_batch(db, producer, "foreign", identity["topic"], records[:1], tmp_path, time.time()+10)
        altered = {**records[0], "payload_sha256": "0"*64}
        with pytest.raises(ValueError, match="payload changed"):
            relay.publish_batch(db, producer, relay.prefix(identity["session_id"], identity["run_id"], identity["arm"]),
                                identity["topic"], [altered], tmp_path, time.time()+10)
        if crash:
            proc = multiprocessing.get_context("spawn").Process(target=local_armed_relay, args=(tmp_path, identity, broker))
            proc.start()
            proc.join(95)
            if proc.is_alive():
                proc.kill()
                proc.join()
            assert proc.exitcode == relay.FAULT_EXIT == 75
            marker = relay.load(tmp_path / "relay-fault.json")
            ack = tmp_path / "relay-acks" / (marker["ack_journal_sha256"] + ".json")
            assert relay.digest(ack.read_bytes()) == marker["ack_journal_sha256"]
            assert len(relay.load(ack)) == marker["acknowledged_records"] == 100
            assert marker["unique_db_marks"] == 0 and marker["source_sha256"] == fingerprint
            assert identity.items() <= marker.items()
            with db.cursor() as cur:
                ids = [r["event_id"] for r in records]
                cur.execute("SELECT COUNT(published_at) FROM raffle_outbox_events WHERE event_id IN (" +
                            relay.placeholders(ids) + ")", ids)
                assert cur.fetchone() == (0,)
            db.rollback()
            with pytest.raises(ValueError, match="pristine"):
                relay.run(db, producer, consumer, tmp_path, identity, records, fingerprint, "local-test",
                          time.time()+60, fault_after_acks=100)
            assert not (tmp_path / "relay.json").exists()
            db.close()
            db = connect()
        receipt = publish()
        assert receipt["acknowledged_records"] == 10000 + (relay.BATCH if crash else 0)
        assert receipt["unique_db_marks"] == 10000 and receipt["source_sha256"] == fingerprint
        assert sum(receipt["ending_offsets"][identity["topic"]].values()) == receipt["acknowledged_records"]
        assert receipt["starting_offsets"] == {identity["topic"]: {"0": 0, "1": 0, "2": 0}}
        assert set(receipt) == set(identity) | {"source_sha256","starting_offsets","ending_offsets",
                                                "acknowledged_records","unique_db_marks"}
        assert publish() == receipt
    finally:
        producer.close(timeout=5)
        consumer.close(autocommit=False)
        db.close()
