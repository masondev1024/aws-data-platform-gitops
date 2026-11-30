"""Single-writer raffle fault drill. Ingest has no access dependency on the MySQL oracle."""

import argparse
from dataclasses import replace
from datetime import datetime, timezone
import hashlib
import json
import os
import re

from lakehouse import raffle_athena_mart as mart
from lakehouse import raffle_iceberg as sink
from lakehouse import raffle_recovery as recovery
from raffle_contract import TOPIC, is_canonical_uuid

PARTS = {"0", "1", "2"}
FAULT_EXIT = 86


def require(value, message):
    if not value:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def bounds(raw):
    obj = json.loads(raw, object_pairs_hook=mart.unique_fields)
    require(isinstance(obj, dict) and set(obj) == {"start", "end"}, "expected start/end maps")
    for side in obj.values():
        require(isinstance(side, dict) and set(side) == PARTS, "expected exactly partitions 0..2")
        require(all(type(v) is int and 0 <= v < 2**63 for v in side.values()), "invalid offset")
    require(all(obj["end"][p] >= obj["start"][p] for p in PARTS), "reversed interval")
    require(sum(obj["end"].values()) > sum(obj["start"].values()), "empty interval")
    return obj


def marker(name, data):
    print(name + "=" + json.dumps(data, separators=(",", ":"), sort_keys=True), flush=True)


def arguments():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--engine", choices=["local", "local-batch", "managed"], required=True)
    cli.add_argument("--action", choices=["ingest", "readback"], required=True)
    cli.add_argument("--session-id", required=True)
    cli.add_argument("--run-id", required=True)
    cli.add_argument("--arm", choices=["baseline", "candidate"], required=True)
    cli.add_argument("--offsets-json", required=True)
    cli.add_argument("--fault-after-commit", action="store_true")
    cli.add_argument("--phase", choices=["post_commit", "post_replay"])
    cli.add_argument("--snapshot-id", type=int)
    cli.add_argument("--manifest")
    cli.add_argument("--manifest-sha256")
    a = cli.parse_args()
    for value in (a.session_id, a.run_id):
        require(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value), "invalid session or run ID")
    verify_args = (a.phase, a.snapshot_id, a.manifest, a.manifest_sha256)
    if a.action == "ingest":
        require(all(v is None for v in verify_args), "ingest accepts no readback inputs")
    else:
        require(all(v is not None for v in verify_args) and not a.fault_after_commit,
                "readback requires phase, snapshot ID, manifest and digest")
        require(re.fullmatch("[0-9a-f]{64}", a.manifest_sha256), "invalid manifest digest")
    return a


def job_context(spark, a):
    topic = f"raffle.{a.session_id}.{a.run_id}.{a.arm}"
    identity = dict(session_id=a.session_id, run_id=a.run_id, arm=a.arm, topic=topic)
    database, catalog = "checkpoint_drill", "drill"
    interval = bounds(a.offsets_json)
    if a.engine == "managed":
        for field, conf in [("session_id", "session"), ("run_id", "runId"),
                            ("arm", "arm"), ("topic", "topic")]:
            require(spark.conf.get("spark.drill." + conf) == identity[field], "lane identity mismatch")
        database = spark.conf.get("spark.drill.database")
        catalog = spark.conf.get("spark.drill.catalog")
        require(catalog == {"baseline": "drill_b", "candidate": "drill_c"}[a.arm], "wrong lane catalog")
        require(re.fullmatch("[a-zA-Z_][a-zA-Z0-9_]*", database), "invalid Glue database")
        if a.action == "readback":
            prefix = spark.conf.get("spark.drill.prefix").rstrip("/") + "/"
            require(prefix.startswith("s3://") and a.manifest.startswith(prefix), "wrong oracle prefix")
    key = sha(json.dumps([a.session_id, a.run_id, a.arm]).encode())[:24]
    base = f"{catalog}.{database}.raffle_{key}_{a.arm}"
    identity.update(table=base + "_facts", range_sha256=sha(json.dumps(
        [topic, interval], sort_keys=True, separators=(",", ":")).encode()))
    return identity, interval, base + "_receipts", f"file:///warehouse/drill-checkpoints/{key}"


def check_range(batch, topic, interval):
    from pyspark.sql import functions as F

    # Count all deliveries, including duplicate values. Validate their physical positions and keys.
    groups = batch.groupBy("topic", "partition").agg(
        F.count("*").alias("n"), F.countDistinct("offset").alias("unique_offsets"),
        F.min("offset").alias("lo"), F.max("offset").alias("hi"),
        F.count_if(~F.col("key").cast("string").eqNullSafe(
            F.get_json_object(F.col("value").cast("string"), "$.data.entry_id"))
            | F.col("key").isNull()).alias("bad_keys"),
    ).collect()
    seen = {}
    for row in groups:
        p = str(row.partition)
        require(row.topic == topic and p in PARTS and row.bad_keys == 0, "unexpected topic, partition or key")
        lo, hi = interval["start"][p], interval["end"][p]
        require((row.n, row.unique_offsets, row.lo, row.hi) == (hi-lo, hi-lo, lo, hi-1),
                "Kafka offsets differ from frozen range")
        seen[p] = row.n
    require(all(seen.get(p, 0) == interval["end"][p]-interval["start"][p] for p in PARTS),
            "missing Kafka partition")
    return sum(seen.values())


def ingest_batch(spark, a, identity, interval, batch, epoch):
    from pyspark.sql import functions as F

    table = identity["table"]
    batch = batch.persist()
    try:
        physical = check_range(batch, identity["topic"], interval)
        if a.arm == "baseline":
            # Only the run-derived baseline table is reachable from this branch.
            rows = sink.parsed_deliveries(batch, identity["topic"]).select("event.*", "origin.*").persist()
            try:
                require(rows.where(F.col("event_id").isNull()).isEmpty(), "invalid raffle event")
                sink.ensure_fact_table(spark, table)
                rows.writeTo(table).append()
            finally:
                rows.unpersist()
        else:
            settings = replace(sink.raffle_settings({}), topic=identity["topic"])
            sink.write_facts(batch, settings, target_table=table)
        snapshot, _ = recovery.current_snapshot(spark, table)
        commit = dict(**identity, epoch=int(epoch), snapshot_id=snapshot,
                      physical_records=physical, fault_armed=a.fault_after_commit)
        marker("RAFFLE_SINK_COMMIT", commit)
        if a.fault_after_commit:
            # Do not return from foreachBatch or advance the managed application receipt.
            os._exit(FAULT_EXIT)
        return snapshot
    finally:
        batch.unpersist()


def receipt_state(spark, receipt, identity):
    rows = spark.table(receipt).limit(3).collect()
    require(len(rows) <= 2 and all(r.range_sha256 == identity["range_sha256"] for r in rows),
            "range receipt mismatch")
    state = {r.state: r.snapshot_id for r in rows}
    require(len(state) == len(rows) and set(state) <= {"planned", "committed"},
            "invalid receipt transitions")
    require(not state or ("planned" in state and state["planned"] is None), "missing range admission")
    require("committed" not in state or state["committed"] is not None, "empty completion receipt")
    return state


def kafka_reader(spark, a, identity, interval, streaming):
    if a.engine == "managed":
        from managed_runtime import kafka_options
        options = kafka_options(spark)
    else:
        options = {"kafka.bootstrap.servers": "kafka:9092"}
    topic = identity["topic"]
    reader = (spark.readStream if streaming else spark.read).format("kafka").options(**options)
    reader = (reader.option("assign", json.dumps({topic: [0, 1, 2]}))
              .option("startingOffsets", json.dumps({topic: interval["start"]}))
              .option("failOnDataLoss", "true"))
    if not streaming:
        reader = reader.option("endingOffsets", json.dumps({topic: interval["end"]}))
    return reader.load()


def ingest(spark, a, identity, interval, receipt, checkpoint):
    table = identity["table"]
    if a.engine != "managed":
        spark.sql("CREATE NAMESPACE IF NOT EXISTS drill.checkpoint_drill")
    if a.fault_after_commit:
        require(not spark.catalog.tableExists(table), "fault injection needs a fresh run table")
    streaming = a.engine == "local"
    batch = kafka_reader(spark, a, identity, interval, streaming)
    if streaming:
        def consume(frame, epoch):
            require(epoch == 0, "expected one frozen microbatch")
            ingest_batch(frame.sparkSession, a, identity, interval, frame, epoch)
        query = (batch.writeStream.option("checkpointLocation", checkpoint)
                 .foreachBatch(consume).trigger(availableNow=True).start())
        query.awaitTermination()
        return
    spark.sql(f"CREATE TABLE IF NOT EXISTS {receipt} "
              "(state STRING, range_sha256 STRING, snapshot_id BIGINT) USING iceberg")
    state = receipt_state(spark, receipt, identity)
    if "committed" in state:
        snapshot, _ = recovery.current_snapshot(spark, table)
        require(snapshot == state["committed"], "completion receipt points to stale snapshot")
        marker("RAFFLE_SINK_RECEIPT", dict(**identity, snapshot_id=snapshot, already_committed=True))
        return
    if not state:
        require(not spark.catalog.tableExists(table), "pre-existing sink without range admission")
        spark.sql(f"INSERT INTO {receipt} VALUES ('planned','{identity['range_sha256']}',NULL)")
    snapshot = ingest_batch(spark, a, identity, interval, batch, 0)
    spark.sql(f"INSERT INTO {receipt} VALUES ('committed','{identity['range_sha256']}',{snapshot})")
    require(receipt_state(spark, receipt, identity)["committed"] == snapshot, "receipt not visible")
    marker("RAFFLE_SINK_RECEIPT", dict(**identity, snapshot_id=snapshot, already_committed=False))


def source_frame(spark, path, digest):
    from pyspark.sql import functions as F

    # Hash and decode the very same bytes so a subsequent GET cannot change the oracle.
    files = spark.read.format("binaryFile").load(path)
    size = files.select("length").take(2)
    require(len(size) == 1 and 0 < size[0].length <= 16*1024*1024, "expected one bounded manifest")
    raw = bytes(files.select("content").first().content)
    require(sha(raw) == digest, "source manifest SHA-256 mismatch")
    lines = raw.decode("utf-8").splitlines()
    require(len(lines) == 10000, "expected 10000 oracle rows")
    users, items, logical = {}, {}, set()
    for line in lines:
        r = json.loads(line, object_pairs_hook=mart.unique_fields)
        u, i, n = (r[k] for k in ("logical_user", "logical_item", "logical_entry"))
        require(all(type(x) is int for x in (u, i, n)) and 1 <= u <= 100 and 1 <= i <= 100
                and n == (u-1)*100+i and n not in logical and is_canonical_uuid(r["event_id"]),
                "invalid logical cohort or event UUID")
        require(users.setdefault(u, r["user_id"]) == r["user_id"]
                and items.setdefault(i, r["item_id"]) == r["item_id"], "inconsistent logical mapping")
        logical.add(n)
    require(len(set(users.values())) == len(set(items.values())) == 100, "non-bijective cohort mapping")
    frame = spark.read.schema(recovery.MANIFEST_SCHEMA).json(spark.sparkContext.parallelize(lines, 2))
    return frame.withColumn("occurred_at", F.expr("try_cast(occurred_at AS TIMESTAMP)")).persist()


def stream_receipt(spark, checkpoint, identity, interval):
    jvm = spark.sparkContext._jvm
    path = jvm.org.apache.hadoop.fs.Path(checkpoint)
    fs = path.getFileSystem(spark.sparkContext._jsc.hadoopConfiguration())
    def log(name):
        return [r.value for r in spark.read.text(checkpoint + "/" + name).collect()]
    planned = log("offsets/0")
    initial = log("sources/0/0")
    require(json.loads(planned[-1]) == {identity["topic"]: interval["end"]} and
            json.loads(initial[-1]) == {identity["topic"]: interval["start"]}, "checkpoint range mismatch")
    completed = fs.exists(jvm.org.apache.hadoop.fs.Path(path, "commits/0"))
    if completed:
        require(log("commits/0")[0] == "v1", "invalid Spark batch commit log")
    return dict(completed=completed, query_id=json.loads(log("metadata")[0])["id"], epoch=0)


def readback(spark, a, identity, interval, receipt, checkpoint):
    snapshot, facts = recovery.current_snapshot(spark, identity["table"])
    require(snapshot == a.snapshot_id, "requested fact snapshot differs from main")
    if a.engine == "local":
        progress = stream_receipt(spark, checkpoint, identity, interval)
    else:
        state = receipt_state(spark, receipt, identity)
        require("planned" in state, "no range admission")
        progress = dict(completed="committed" in state, receipt_table=receipt,
                        receipt_snapshot_id=state.get("committed"))
        if progress["completed"]:
            require(snapshot == state["committed"], "receipt differs from pinned snapshot")
    require(progress["completed"] == (a.phase == "post_replay"), "phase differs from durable progress")
    source = source_frame(spark, a.manifest, a.manifest_sha256)
    try:
        expected = recovery.validate_manifest(spark, source)
        counts = recovery.reconcile(spark, source, facts)
        counts["invalid_envelopes"] = facts.where(
            f"event_type <> '{TOPIC}' OR event_version <> 1 OR kafka_topic <> '{identity['topic']}'"
        ).count()
    finally:
        source.unpersist()
    fields = ("missing_event_ids", "extra_event_ids", "duplicate_event_ids", "missing_entry_ids",
              "extra_entry_ids", "duplicate_entry_ids", "payload_mismatches", "missing_windows",
              "extra_windows", "mismatched_windows", "absolute_window_count_delta", "invalid_envelopes")
    clean = counts["fact_count"] == expected and all(counts[k] == 0 for k in fields)
    marker("RAFFLE_SINK_VERDICT", dict(**identity, phase=a.phase, snapshot_id=snapshot,
           manifest_sha256=a.manifest_sha256, checkpoint=progress, counts=counts, source_rows=expected,
           status="reconciled" if clean else "corruption_detected",
           verified_at_utc=datetime.now(timezone.utc).isoformat()))


def main():
    from pyspark.sql import SparkSession

    a = arguments()
    if a.engine == "managed":
        spark = SparkSession.builder.appName("raffle-checkpoint-drill").getOrCreate()
    else:
        spark = mart.spark_session("drill", "hadoop", "file:///warehouse")
    try:
        spark.conf.set("spark.sql.session.timeZone", "UTC")
        context = job_context(spark, a)
        (ingest if a.action == "ingest" else readback)(spark, a, *context)
    finally:
        spark.stop()


if __name__ == "__main__":
    main()
