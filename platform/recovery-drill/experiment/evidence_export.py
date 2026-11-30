"""Read bounded operator-facing receipts. Raw manifests and application logs stay private."""
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from bootstrap.fresh_identity import R3_CAMPAIGN, is_fresh
from budget import deadlines

ROOT = Path("/opt/recovery-drill/evidence")
COUNTS = ("source_rows", "relay_acks", "unique_db_marks", "post_commit_rows", "post_replay_rows",
          "mismatched_groups", "missing_entry_ids", "duplicate_entry_ids", "payload_mismatches")
SNAPSHOTS = ("post_commit_snapshot_id", "post_replay_snapshot_id", "receipt_snapshot_id")
STAGES = set("arm preflight seed apply oracle relay stage-manifest probe armed mark-fault post_commit-readback replay post_replay-readback confirm-data completed-retry timeline athena compare".split())
STATES = set("started completed observing fault_observed verified failed SUBMITTED PENDING SCHEDULED RUNNING SUCCESS FAILED CANCELLING CANCELLED QUEUED".split())


def require(test, message):
    if not test:
        raise ValueError(message)


def read_proof(c, arm, *, progress):
    run = c["run_id"]
    require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", run) and arm in ("baseline", "candidate"),
            "invalid run/arm")
    base = ROOT / run
    path = base / (arm + "-progress.json") if progress else base / arm / "arm-summary.json"
    require(path.parent.resolve().is_relative_to(ROOT.resolve()), "evidence path escapes runner root")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        st = os.fstat(stream.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and not st.st_mode & 0o077
                and 0 < st.st_size <= 12288, "expected small private evidence file")
        value = json.loads(stream.read(12289))
    return value


def check_identity(c, arm, value):
    identity = {"session_id": c["session"], "run_id": c["run_id"], "arm": arm}
    require(isinstance(value,dict) and all(value.get(k) == v for k,v in identity.items()), "foreign evidence")
    return identity


def read_summary(c, arm):
    return validate_summary(c, arm, read_proof(c, arm, progress=False))


def validate_provenance(c, proof):
    from operator_image import approved_pin
    roles = {"runner_role_arn", "relay_role_arn", "caller_role_arn", "spark_role_arn", "readback_role_arn"}
    require(isinstance(proof, dict) and set(proof) == roles | {"image_digest", "managed_data_id"}
            and proof["image_digest"] == approved_pin(c).manifest and proof["managed_data_id"] == c["managed_data_id"],
            "arm provenance differs from the approved campaign")
    pattern = r"arn:aws:iam::" + c["account"] + r":role/[A-Za-z0-9_+=,.@-]{1,64}"
    require(all(isinstance(proof[k], str) and re.fullmatch(pattern, proof[k]) for k in roles)
            and len({proof[k] for k in roles}) == len(roles), "unexpected workload roles")
    return proof


def arm_provenance(c, arm, runner_role, outputs):
    from operator_image import approved_pin
    lane = {"baseline": "B", "candidate": "C"}[arm]
    return validate_provenance(c, dict(image_digest=approved_pin(c).manifest, managed_data_id=c["managed_data_id"],
        runner_role_arn=runner_role, relay_role_arn=outputs["RelayRoleArn"], caller_role_arn=outputs["CallerRoleArn"],
        spark_role_arn=outputs["SparkRole" + lane + "Arn"], readback_role_arn=outputs["ReadbackRole" + lane + "Arn"]))


def validate_summary(c, arm, row):
    result = check_identity(c, arm, row)
    if is_fresh(c):
        result["provenance"] = validate_provenance(c, row.get("provenance"))
    for key in COUNTS + SNAPSHOTS:
        value = row[key]
        require(type(value) is int and int(key in SNAPSHOTS) <= value < 2**63, "invalid "+key)
        result[key] = value
    for key in ("receipt_snapshot_matches", "post_replay_checkpoint_completed", "no_op_retry"):
        require(type(row[key]) is bool, "invalid "+key)
        result[key] = row[key]
    require(row["post_replay_checkpoint_completed"] and row["no_op_retry"]
            and row["receipt_snapshot_id"] == row["post_replay_snapshot_id"]
            and row["receipt_snapshot_matches"] == (row["receipt_snapshot_id"] == row["post_commit_snapshot_id"]),
            "receipt/snapshot mismatch")
    topic = f"raffle.{c['session']}.{c['run_id']}.{arm}"
    require(row["topic"] == topic, "unexpected topic")
    result["topic"] = topic
    bounds = {}
    for key, name in (("starting_offsets","start"),("ending_offsets","end")):
        offsets = row[key]
        require(type(offsets) is dict and set(offsets) == {topic} and
                type(offsets[topic]) is dict and set(offsets[topic]) == {"0","1","2"} and
                all(type(n) is int and 0 <= n < 2**63 for n in offsets[topic].values()), "invalid offsets")
        bounds[name] = offsets[topic]
        result[key] = offsets
    for partition, start in bounds["start"].items():
        require(start <= bounds["end"][partition], "negative offset range")
    bound_hash = hashlib.sha256(json.dumps([topic,bounds],sort_keys=True,separators=(",",":")).encode()).hexdigest()
    require(bound_hash == row["range_sha256"] and re.fullmatch(r"[0-9a-f]{64}", row["source_sha256"]),
            "invalid range or source hash")
    result.update(source_sha256=row["source_sha256"], range_sha256=bound_hash)
    for key in ("transport_duplicates","relay_fault_acks","relay_fault_db_marks","athena_rows",
                "athena_distinct_entries","athena_distinct_events","duplicate_event_ids","extra_event_ids",
                "missing_event_ids","extra_entry_ids","absolute_window_count_delta","invalid_envelopes",
                "missing_windows","extra_windows","source_windows","actual_windows"):
        require(type(row[key]) is int and 0 <= row[key] < 2**63, "invalid "+key)
        result[key] = row[key]
    require(row["post_commit_checkpoint_completed"] is False and
            row["athena_rows"] == row["post_replay_rows"] and row["athena_engine"] == "Athena engine version 3"
            and row["athena_workgroup"] == "rd-"+c["session"]
            and re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", row["athena_query_id"]),
            "Athena or checkpoint proof mismatch")
    states = {"unobserved","no_healthy_prefault_sample","no_interruption_observed","observed_recovery","no_recovery_observed"}
    require(row["readiness_status"] in states and row["application_post_status"] in states and
            row["canary_gate_status"] in {"unobserved","Successful","Failed","Error","Inconclusive"} and
            row["status"] == ("reconciled" if arm == "candidate" else "corruption_detected"), "unexpected verdict")
    max_elapsed = 36000  # Historical receipts used the ten-hour bound.
    if (c["session"], c["run_id"]) == R3_CAMPAIGN:
        max_elapsed = deadlines(c["start_epoch"])[0] - c["start_epoch"]
    for key in ("data_recovery_s","verdict_observed_s"):
        value = row[key]
        require(value is None or type(value) in (int,float) and math.isfinite(value) and 0 <= value <= max_elapsed,
                "invalid "+key)
    for key in ("post_commit_checkpoint_completed","athena_engine","athena_workgroup","athena_query_id",
                "readiness_status","application_post_status","canary_gate_status","status","data_recovery_s",
                "verdict_observed_s"):
        result[key] = row[key]
    return result


def read_progress(c, arm):
    return validate_progress(c, arm, read_proof(c, arm, progress=True))


def validate_progress(c, arm, row):
    result = check_identity(c, arm, row)
    require(row["stage"] in STAGES and row["state"] in STATES, "unknown progress state")
    require(type(row["mono_ns"]) is int and row["mono_ns"] >= 0 and
            re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,9})?(?:Z|\+00:00)", row["utc"]),
            "invalid progress timestamp")
    result.update({key:row[key] for key in ("stage","state","utc","mono_ns")})
    for key, pattern in (("job_id",r"[a-z0-9]{1,64}"), ("query_id",r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}")):
        if key in row:
            require(re.fullmatch(pattern, row[key]), "invalid "+key)
            result[key] = row[key]
    return result
