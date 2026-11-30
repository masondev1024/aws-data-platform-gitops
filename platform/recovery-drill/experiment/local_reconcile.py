"""Run the production Spark range and reconciliation checks on a generated 10k fixture."""
import json
from pathlib import Path
import sys
import tempfile

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE / "helpers"), str(HERE / "payload")]
from lakehouse.raffle_recovery import reconcile, validate_manifest
from raffle_checkpoint_drill import check_range


def check_fixture(spark):
    from pyspark.sql import functions as F

    topic = "raffle.local.pair01.baseline"
    # Each user enters every item; one event-time window covers all 100 products.
    source = spark.range(10000).selectExpr(
        "id + 1 AS entry_id", "id % 100 + 1 AS item_id", "id DIV 100 + 1 AS user_id",
        "format_string('00000000-0000-4000-8000-%012x', id) AS event_id",
        "TIMESTAMP '2020-01-01 00:01:00' AS occurred_at",
        "sha2(cast(id as string), 256) AS payload_sha256", "cast(NULL as string) AS _corrupt_record",
    ).cache()
    if validate_manifest(spark, source) != 10000:
        raise ValueError("unexpected oracle population")
    source.createOrReplaceTempView("mysql_source")
    # The first 100 acknowledgements are redelivered before the relay marks the rows.
    deliveries = source.unionByName(source.where("entry_id <= 100")).cache()
    kafka = spark.range(10100).selectExpr(
        f"'{topic}' AS topic", "cast(id % 3 as int) AS partition", "id DIV 3 AS offset",
        "cast((id % 10000) + 1 as string) AS key",
        "to_json(named_struct('data', named_struct('entry_id', (id % 10000) + 1))) AS value",
    )
    bounds = {"start": dict.fromkeys(("0", "1", "2"), 0), "end": {"0": 3367, "1": 3367, "2": 3366}}
    physical = check_range(kafka, topic, bounds)
    kafka.createOrReplaceTempView("kafka_deliveries")
    coordinates = spark.sql((HERE / "sql/kafka_offsets.spark.sql").read_text()).collect()
    if len(coordinates) != 3 or sum(r.deliveries for r in coordinates) != physical or any(
        (r.topic, r.first_offset, r.end_offset, r.distinct_offsets, r.bad_keys)
        != (topic, 0, bounds["end"][str(r.partition)], r.deliveries, 0) for r in coordinates
    ):
        raise ValueError("SQL differs from the Kafka range verifier")

    # These are synthetic snapshot contents for testing the readback logic.
    candidate = deliveries.dropDuplicates(["event_id"])
    baseline_replay = deliveries.unionByName(deliveries)
    result = {}
    for arm, first, replay, expected in (
        ("baseline", deliveries, baseline_replay, (10100, 20200, 10200, 100)),
        ("candidate", candidate, candidate, (10000, 10000, 0, 0)),
    ):
        proof = reconcile(spark, source, replay)
        replay.createOrReplaceTempView("snapshot_facts")
        windows = spark.sql((HERE / "sql/product_windows.spark.sql").read_text())
        n, delta = windows.agg(F.count("*"), F.sum(F.abs("delta"))).first()
        observed = (first.count(), proof["fact_count"], proof["duplicate_event_ids"], proof["mismatched_windows"])
        if (observed != expected or n != 100 or delta != expected[2]
                or proof["duplicate_entry_ids"] != delta or proof["absolute_window_count_delta"] != delta
                or any(proof[k] for k in ("missing_event_ids", "extra_event_ids", "missing_entry_ids",
                       "extra_entry_ids", "payload_mismatches", "missing_windows", "extra_windows"))):
            raise ValueError(f"{arm} reconciliation differs: {proof}")
        result[arm] = dict(post_commit_rows=observed[0], post_replay_rows=observed[1],
                           product_windows=n, mismatched_windows=observed[3], surplus=delta)
    return result


def main():
    from pyspark.sql import SparkSession
    with tempfile.TemporaryDirectory() as warehouse:
        spark = (SparkSession.builder.master("local[2]").appName("local-raffle-readback")
                 .config("spark.sql.warehouse.dir", warehouse).config("spark.sql.session.timeZone", "UTC")
                 .config("spark.sql.shuffle.partitions", "4").config("spark.ui.enabled", "false")
                 .config("spark.ui.showConsoleProgress", "false").getOrCreate())
        try:
            print(json.dumps(check_fixture(spark), sort_keys=True))
        finally:
            spark.stop()


if __name__ == "__main__":
    main()
