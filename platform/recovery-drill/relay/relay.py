"""Publish a single completed RDS cohort to its private MSK IAM topic."""

import argparse
from contextlib import ExitStack, closing
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import ssl
import stat
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "workload"))
from common import EVENT, TOTAL, canonical, digest, load, prefix, require, save, write_once
from source import connection, placeholders

REGION = "ap-northeast-2"
BATCH = 100
PARTITIONS = {0, 1, 2}
FAULT_EXIT = 75
CONTRACT = Path("/opt/recovery-drill/contract.json")


def scope(session, run, arm):
    require(re.fullmatch(r"[a-z][a-z0-9-]{5,27}", session), "invalid session")
    prefix(session, run, arm)  # Validate the workload's database namespace.
    return dict(session_id=session, run_id=run, arm=arm, topic=f"raffle.{session}.{run}.{arm}")


def read_source(folder, identity):
    oracle = load(folder / "oracle.json")
    require(all(oracle.get(k) == v for k, v in identity.items()), "oracle belongs to another cohort")
    raw = (folder / "source.jsonl").read_bytes()
    fingerprint = digest(raw)
    require(fingerprint == oracle["source_sha256"] and oracle["unique_entries"] == TOTAL, "invalid oracle receipt")
    records = [json.loads(line) for line in raw.splitlines()]
    require(len(records) == TOTAL and len({r["event_id"] for r in records}) == TOTAL
            and len({r["entry_id"] for r in records}) == TOTAL, "missing or duplicate source identities")
    require({(r["logical_user"], r["logical_item"]) for r in records}
            == {(u, i) for u in range(1, 101) for i in range(1, 101)}, "incomplete fixture grid")
    return records, fingerprint


def deadline_check(deadline):
    require(time.time() < deadline, "relay reached its absolute cutoff")


def broker_options(bootstrap):
    from kafka.net.sasl.oauth import AbstractTokenProvider

    class TokenProvider(AbstractTokenProvider):
        def token(self):
            from aws_msk_iam_sasl_signer import MSKAuthTokenProvider
            return MSKAuthTokenProvider.generate_auth_token(REGION)[0]

    return dict(bootstrap_servers=bootstrap, security_protocol="SASL_SSL", sasl_mechanism="OAUTHBEARER",
                sasl_oauth_token_provider=TokenProvider(), ssl_context=ssl.create_default_context(),
                ssl_check_hostname=True, allow_auto_create_topics=False, bootstrap_timeout_ms=10000)


def scoped_bootstrap(cluster_arn, session, *, approval=None):
    import boto3
    match = re.fullmatch(r"arn:aws:kafka:ap-northeast-2:([0-9]{12}):cluster/[^/]+/[^/]+", cluster_arn)
    require(match and match[1] == os.environ["EXPECTED_ACCOUNT_ID"], "cluster account or region mismatch")
    client = boto3.client("kafka", region_name=REGION)
    cluster = client.describe_cluster_v2(ClusterArn=cluster_arn)["ClusterInfo"]
    require(cluster["ClusterArn"] == cluster_arn and cluster["ClusterName"] == f"rd-{session}" and cluster["State"] == "ACTIVE"
            and cluster["Tags"].get("Session") == session, "cluster is outside the active session")
    if approval is not None:
        require(cluster["Tags"].get("Approval") == approval and
                cluster["Tags"].get("Project") == "eks-kafka-recovery-drill", "foreign funded cluster")
    endpoints = client.get_bootstrap_brokers(ClusterArn=cluster_arn)["BootstrapBrokerStringSaslIam"].split(",")
    require(all(re.fullmatch(r"[a-zA-Z0-9.-]+\.kafka\.ap-northeast-2\.amazonaws\.com:9098", e)
                for e in endpoints), "expected private Seoul MSK IAM broker endpoints")
    return endpoints


def topic_partitions(consumer, topic):
    from kafka import TopicPartition
    require(consumer.partitions_for_topic(topic) == PARTITIONS, "expected a precreated three-partition topic")
    return [TopicPartition(topic, i) for i in sorted(PARTITIONS)]


def offsets(consumer, partitions, beginning=False):
    get = consumer.beginning_offsets if beginning else consumer.end_offsets
    result = get(partitions, timeout_ms=10000)
    require(set(result) == set(partitions), "missing Kafka partition offsets")
    return {partitions[0].topic: {str(p.partition): result[p] for p in partitions}}


def sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def fault_contract(identity, folder, cutoff):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from budget import deadlines
    from control import validate_identity
    st = CONTRACT.lstat()
    require(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_uid == os.geteuid(),
            "fault requires installed owner-only campaign contract")
    c = load(CONTRACT)
    validate_identity(c)
    require((c["account"], c["session"], c["run_id"]) ==
            (os.environ["EXPECTED_ACCOUNT_ID"], identity["session_id"], identity["run_id"])
            and 0 < cutoff <= deadlines(c["start_epoch"])[0], "fault scope differs from funded campaign")
    expected = CONTRACT.parent / "evidence" / c["run_id"] / identity["arm"]
    require(folder.resolve() == expected and load(folder / "identity.json") == identity,
            "fault requires the installed arm evidence")
    return c["approval"]


def publish_batch(db, producer, cohort, topic, records, journal, deadline, *, fault_binding=None):
    by_event = {r["event_id"]: r for r in records}
    # Limit locking to this oracle page. Fixture names and foreign keys independently
    # bind its UUIDs to the source run/arm before any send or mark.
    db.begin()
    try:
        with db.cursor() as cur:
            cur.execute(f"""
                SELECT o.event_id, o.aggregate_id, e.user_id, e.item_id, u.username, i.title,
                       o.payload, o.published_at
                FROM raffle_outbox_events o JOIN raffle_entries e ON e.id = o.aggregate_id
                JOIN users u ON u.id = e.user_id JOIN raffle_items i ON i.id = e.item_id
                WHERE o.event_type = %s AND o.aggregate_type = 'raffle_entry' AND o.event_version = 1
                  AND o.event_id IN ({placeholders(by_event)})
                ORDER BY o.event_id FOR UPDATE OF o
            """, (EVENT, *by_event))
            rows = cur.fetchall()
            require(len(rows) == len(records), "source event missing from session writer")
            pending = []
            for eid, entry, user, item, username, title, raw, published_at in rows:
                ref = by_event[eid]
                require((entry, user, item) == (ref["entry_id"], ref["user_id"], ref["item_id"])
                        and username == f"{cohort}-u{ref['logical_user']:03d}"
                        and title == f"{cohort}-i{ref['logical_item']:03d}", "cross-cohort outbox event")
                event = json.loads(raw)
                require(event["event_id"] == eid and event["data"] == dict(entry_id=entry, user_id=user, item_id=item)
                        and digest(canonical(event).encode()) == ref["payload_sha256"], "outbox payload changed")
                if published_at is None:
                    pending.append((eid, str(entry).encode("ascii"), raw.encode("utf-8")))
            if fault_binding is not None:
                require(len(records) == len(pending) == BATCH, "fault requires first 100 unmarked records")
            if pending:
                futures = []
                for eid, key, value in pending:
                    deadline_check(deadline)
                    futures.append((eid, producer.send(topic, key=key, value=value)))
                acks = []
                try:
                    for eid, future in futures:
                        deadline_check(deadline)
                        meta = future.get(timeout=min(15, max(0, deadline - time.time())))
                        require(meta.topic == topic and type(meta.partition) is int and meta.partition in PARTITIONS
                                and type(meta.offset) is int and meta.offset >= 0, "unexpected Kafka acknowledgement")
                        acks.append([eid, meta.partition, meta.offset])
                finally:
                    # Keep even a partial batch's observed acknowledgements. Only a fully
                    # acknowledged batch reaches the DB update below.
                    if acks:
                        data = canonical(acks).encode()
                        ack_hash = digest(data)
                        path = journal / (ack_hash + ".json")
                        if fault_binding is not None:
                            write_once(path, data)
                        else:
                            save(path, acks)
                        sync_directory(journal)
                if fault_binding is not None:
                    save(journal.parent / "relay-fault.json", dict(**fault_binding, acknowledged_records=BATCH,
                         unique_db_marks=0, ack_journal_sha256=ack_hash))
                    sync_directory(journal.parent)
                    # Deliberately cross the process boundary. Connection loss releases the
                    # row and advisory locks. No cleanup handler can advance a DB mark.
                    os._exit(FAULT_EXIT)
                args = [eid for eid, _, _ in pending]
                cur.execute(f"""UPDATE raffle_outbox_events SET published_at=UTC_TIMESTAMP(6),
                                publish_attempts=publish_attempts+1, last_error=NULL
                                WHERE published_at IS NULL AND event_id IN ({placeholders(args)})""", args)
                require(cur.rowcount == len(args), "failed to mark every locked, acknowledged event")
        db.commit()
    except BaseException:
        db.rollback()
        raise


def verify_range(consumer, partitions, start, end, records, journal, deadline):
    """Read back a frozen range without committing consumer offsets, including ambiguous sends."""
    topic = partitions[0].topic
    expected = {str(r["entry_id"]).encode("ascii"): r for r in records}
    acknowledgements = {}
    for path in journal.glob("*.json"):
        batch = load(path)
        require(path.stem in (digest(path.read_bytes()), digest(canonical(batch).encode())),
                "damaged acknowledgement journal")
        for eid, partition, offset in batch:
            coordinate = (partition, offset)
            require(coordinate not in acknowledgements, "repeated acknowledgement coordinate")
            acknowledgements[coordinate] = eid
    require(set(acknowledgements.values()) == {r["event_id"] for r in records}, "missing acknowledged source identity")
    consumer.assign(partitions)
    positions = {}
    for p in partitions:
        positions[p] = start[topic][str(p.partition)]
        consumer.seek(p, positions[p])
    seen = set()
    verified_acks = 0
    last_progress = time.monotonic()
    while any(positions[p] < end[topic][str(p.partition)] for p in partitions):
        deadline_check(deadline)
        require(time.monotonic() - last_progress < 30, "no Kafka readback progress for 30 seconds")
        for p, messages in consumer.poll(timeout_ms=1000, max_records=500).items():
            for m in messages:
                require(m.offset == positions[p] and m.offset < end[topic][str(p.partition)],
                        "Kafka range changed or contains an offset gap")
                r = expected.get(m.key)
                require(r and digest(canonical(json.loads(m.value)).encode()) == r["payload_sha256"],
                        "foreign key or payload in arm topic")
                positions[p] += 1
                last_progress = time.monotonic()
                seen.add(m.key)
                eid = acknowledgements.get((p.partition, m.offset))
                if eid is not None:
                    require(eid == r["event_id"], "acknowledgement points to another record")
                    verified_acks += 1
    require(seen == set(expected) and verified_acks == len(acknowledgements), "incomplete Kafka delivery")
    require(offsets(consumer, partitions) == end, "concurrent writes to arm topic")
    return verified_acks


def run(db, producer, consumer, folder, identity, records, fingerprint, cluster_arn, deadline, *, fault_after_acks=None):
    topic = identity["topic"]
    deadline_check(deadline)
    with db.cursor() as cur:
        cur.execute("SELECT GET_LOCK(%s, 0)", (sha256(topic.encode()).hexdigest(),))
        require(cur.fetchone() == (1,), "another relay owns this arm")
    parts = topic_partitions(consumer, topic)
    initial_path = folder / "relay-start.json"
    binding = dict(**identity, source_sha256=fingerprint, cluster_arn=cluster_arn)
    zero = {topic: {str(i): 0 for i in sorted(PARTITIONS)}}
    if fault_after_acks is not None:
        require(type(fault_after_acks) is int and fault_after_acks == BATCH and not initial_path.exists()
                and not (folder / "relay-fault.json").exists() and not (folder / "relay.json").exists()
                and not (folder / "relay-acks").exists(), "fault can only arm a pristine relay")
    if not initial_path.exists():
        require(offsets(consumer, parts) == zero, "new run requires an empty dedicated topic")
        save(initial_path, dict(**binding, starting_offsets=zero))
    require(load(initial_path) == dict(**binding, starting_offsets=zero), "relay restart scope mismatch")
    require(offsets(consumer, parts, beginning=True) == zero, "topic retention removed required history")
    journal = folder / "relay-acks"
    journal.mkdir(mode=0o700, exist_ok=True)
    require(not journal.is_symlink() and journal.stat().st_mode & 0o077 == 0, "expected private ack journal")
    sync_directory(folder)
    cohort = prefix(identity["session_id"], identity["run_id"], identity["arm"])
    for index in range(0, len(records), BATCH):
        deadline_check(deadline)
        publish_batch(db, producer, cohort, topic, records[index:index+BATCH], journal, deadline,
                      fault_binding=binding if fault_after_acks and index == 0 else None)
    # Every source row was locked, validated and observed already marked or committed above.
    end = offsets(consumer, parts)
    count = verify_range(consumer, parts, zero, end, records, journal, deadline)
    report = dict(**identity, starting_offsets=zero, ending_offsets=end, unique_db_marks=len(records),
                  acknowledged_records=count, source_sha256=fingerprint)
    receipt = folder / "relay.json"
    if receipt.exists():
        require(load(receipt) == report, "existing relay receipt differs from verified data")
    else:
        save(receipt, report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for flag in ("session-id", "run-id", "arm", "cluster-arn", "evidence-root"):
        parser.add_argument("--" + flag, required=True)
    parser.add_argument("--deadline-epoch", type=int, required=True)
    parser.add_argument("--fault-after-acks", type=int, choices=[BATCH])
    args = parser.parse_args()
    deadline_check(args.deadline_epoch)
    identity = scope(args.session_id, args.run_id, args.arm)
    require(os.environ["SESSION_ID"] == args.session_id and os.environ["AWS_REGION"] == REGION,
            "operator session or region mismatch")
    host = os.environ["DB_WRITER_HOST"]
    require(re.fullmatch(r"kyobo-" + re.escape(args.session_id) + r"-mysql-primary\.[a-z0-9-]+\.ap-northeast-2\.rds\.amazonaws\.com", host),
            "expected this Seoul session's RDS writer endpoint")
    require(os.environ.get("DB_REQUIRE_TLS", "").lower() == "true", "DB_REQUIRE_TLS=true required")
    folder = Path(args.evidence_root) / args.run_id / args.arm
    require(folder.is_dir() and not folder.is_symlink() and folder.stat().st_uid == os.getuid()
            and folder.stat().st_mode & 0o077 == 0, "expected private arm evidence directory")
    approval = fault_contract(identity, folder, args.deadline_epoch) if args.fault_after_acks else None
    records, fingerprint = read_source(folder, identity)
    from kafka import KafkaConsumer, KafkaProducer
    options = broker_options(scoped_bootstrap(args.cluster_arn, args.session_id, approval=approval))
    with ExitStack() as stack:
        db = stack.enter_context(closing(connection()))
        consumer = KafkaConsumer(group_id=identity["topic"] + ".relay", enable_auto_commit=False,
                                 auto_offset_reset="none", **options)
        stack.callback(consumer.close, autocommit=False, timeout_ms=5000)
        producer = KafkaProducer(acks="all", enable_idempotence=True, max_block_ms=5000,
                                 delivery_timeout_ms=15000, request_timeout_ms=10000, **options)
        stack.callback(producer.close, timeout=5)
        run(db, producer, consumer, folder, identity, records, fingerprint, args.cluster_arn, args.deadline_epoch,
            fault_after_acks=args.fault_after_acks)
    print(folder / "relay.json")


if __name__ == "__main__":
    main()
