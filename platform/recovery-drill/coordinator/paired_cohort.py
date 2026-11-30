"""Compare the two immutable source manifests from the operator's admitted campaign."""
from contextlib import closing
from hashlib import sha256
from io import BytesIO
import json
import re

import cleanup

SIZE = 100
TOTAL = SIZE * SIZE
READ_CAP = 16 * 1024 * 1024  # Per response, including one byte to detect a length mismatch.
EVENT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}")
ARMS = (("baseline", "B"), ("candidate", "C"))


def require(condition, message):
    if not condition:
        raise ValueError(message)


def manifest_locations(aws, c):
    account, session, run = c["account"], c["session"], c["run_id"]
    require(aws.region_name == cleanup.REGION and aws.client("sts").get_caller_identity()["Account"] == account,
            "unexpected operator account or region")
    sid = c["managed_data_id"]
    stack, = aws.client("cloudformation").describe_stacks(StackName=sid)["Stacks"]
    cleanup.verify_stack({**c, "start": c["start_epoch"]}, "managed_data", stack, sid)
    cleanup.validate_parameters(c, {"foundation_id": c["stack_id"], "run_id": run}, "managed_data", stack)
    require(stack["StackStatus"] == "CREATE_COMPLETE", "expected admitted managed-data stack")
    out = cleanup.fields(stack["Outputs"], "OutputKey", "OutputValue")
    bucket = f"rd-{account}-{session}-{cleanup.REGION}"
    prefix = f"sessions/{session}/{sid.rsplit('/', 1)[1]}/"
    expected = dict(BucketName=bucket, SessionPrefix=prefix, FoundationStackId=c["stack_id"],
                    SessionId=session, ApprovalId=c["approval"], RunId=run)
    keys = {}
    for arm, lane in ARMS:
        folder = f"{prefix}{run}/{arm}/"
        expected["Prefix" + lane] = f"s3://{bucket}/{folder}"
        expected["Topic" + lane] = f"raffle.{session}.{run}.{arm}"
        keys[arm] = folder + "manifest/source.jsonl"
    require(expected.items() <= out.items(), "managed-data manifest outputs differ from campaign")
    return bucket, keys


def unique_fields(pairs):
    fields = dict(pairs)
    require(len(fields) == len(pairs), "duplicate source JSON field")
    return fields


def inspect_source(raw):
    users, items = {}, {}
    entries, events, pairs = set(), set(), set()
    for line in BytesIO(raw):
        require(len(pairs) < TOTAL, "excess source rows")
        row = json.loads(line.decode("utf-8"), object_pairs_hook=unique_fields)
        require(isinstance(row, dict), "expected source JSON object")
        u, i, n = (row[k] for k in ("logical_user", "logical_item", "logical_entry"))
        require(all(type(v) is int for v in (u, i, n)) and 1 <= u <= SIZE and 1 <= i <= SIZE
                and n == (u - 1) * SIZE + i and (u, i) not in pairs, "invalid or repeated logical pair")
        user, item, entry = (row[k] for k in ("user_id", "item_id", "entry_id"))
        event = row["event_id"]
        require(all(type(v) is int and 0 < v < 2**63 for v in (user, item, entry))
                and isinstance(event, str) and EVENT_ID.fullmatch(event), "invalid physical identity")
        require(users.setdefault(u, user) == user and items.setdefault(i, item) == item,
                "inconsistent logical to physical mapping")
        require(entry not in entries and event not in events, "repeated entry or event")
        entries.add(entry)
        events.add(event)
        pairs.add((u, i))
    domains = dict(user_id=set(users.values()), item_id=set(items.values()), entry_id=entries, event_id=events)
    require(len(pairs) == TOTAL and len(domains["user_id"]) == len(domains["item_id"]) == SIZE,
            "incomplete cohort or non-bijective mapping")
    # Same canonical logical-pair digest as the runner's source oracle, independent of row order.
    normalized = json.dumps(sorted(pairs), separators=(",", ":")).encode()
    return domains, sha256(normalized).hexdigest()


def verify_paired_cohort(aws, contract, baseline_summary, candidate_summary):
    """Return compact source evidence for an admitted operator receipt and its two arm summaries."""
    bucket, keys = manifest_locations(aws, contract)
    s3 = aws.client("s3")
    summaries = {"baseline": baseline_summary, "candidate": candidate_summary}
    proofs, domains, normalized = {}, {}, {}
    for arm, _ in ARMS:
        summary = summaries[arm]
        session, run = contract["session"], contract["run_id"]
        require((summary["session_id"], summary["run_id"], summary["arm"], summary["topic"]) ==
                (session, run, arm, f"raffle.{session}.{run}.{arm}") and
                type(summary["source_rows"]) is int and summary["source_rows"] == TOTAL and
                re.fullmatch(r"[a-f0-9]{64}", summary["source_sha256"]), "unexpected arm source summary")
        obj = s3.get_object(Bucket=bucket, Key=keys[arm], ExpectedBucketOwner=contract["account"])
        with closing(obj["Body"]) as body:
            length = obj["ContentLength"]
            require(type(length) is int and 0 < length < READ_CAP and "ContentRange" not in obj,
                    "expected one bounded, complete source object")
            version = obj.get("VersionId")
            require(isinstance(version, str) and version not in ("", "null"), "unversioned source object")
            raw = body.read(length + 1)
        require(len(raw) == length and sha256(raw).hexdigest() == summary["source_sha256"],
                "source bytes differ from arm summary")
        domains[arm], normalized[arm] = inspect_source(raw)
        proofs[arm] = dict(source_sha256=summary["source_sha256"], version_id=version, source_rows=TOTAL,
                           distinct={k: len(ids) for k, ids in domains[arm].items()})
        del raw
    require(normalized["baseline"] == normalized["candidate"], "logical cohorts differ")
    overlap = {k: len(ids & domains["candidate"][k]) for k, ids in domains["baseline"].items()}
    require(not any(overlap.values()), "physical cohorts overlap")
    return dict(session_id=contract["session"], run_id=contract["run_id"], managed_data_id=contract["managed_data_id"],
                matched_logical_pairs=TOTAL, normalized_sha256=normalized["baseline"], arms=proofs, overlap=overlap)
