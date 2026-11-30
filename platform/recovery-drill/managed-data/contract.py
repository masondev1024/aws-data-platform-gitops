"""Identity checks and frozen Kafka bounds shared by the managed drill commands."""

import hashlib
import json
import re

REGION = "ap-northeast-2"
PROJECT = "eks-kafka-recovery-drill"
ARMS = {"B": "baseline", "C": "candidate"}
SESSION = r"[a-z][a-z0-9-]{5,27}"
APPROVAL = r"SS0-[0-9]{8}-[A-Za-z0-9._-]{3,40}"
RUN = r"[a-z0-9][a-z0-9-]{0,39}"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
SHA = r"[0-9a-f]{64}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        require(key not in result, "duplicate JSON key")
        result[key] = value
    return result


def parse_json(value):
    return json.loads(value, object_pairs_hook=unique_object)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def stack_identity(aws, stack_id, account, session, approval, component):
    require(re.fullmatch(r"[0-9]{12}", account) and re.fullmatch(SESSION, session)
            and re.fullmatch(APPROVAL, approval), "invalid operator identity")
    name = f"drill-{component}-{session}"
    arn = f"arn:aws:cloudformation:{REGION}:{account}:stack/{name}/"
    require(stack_id.startswith(arn) and re.fullmatch(UUID, stack_id[len(arn):]), "exact stack ARN required")
    require(aws.client("sts").get_caller_identity()["Account"] == account, "wrong caller account")
    rows = aws.client("cloudformation").describe_stacks(StackName=stack_id)["Stacks"]
    require(len(rows) == 1 and rows[0]["StackId"] == stack_id and rows[0]["StackName"] == name,
            "stack identity mismatch")
    row = rows[0]
    tags = {t["Key"]: t["Value"] for t in row["Tags"]}
    expected = {"Project": PROJECT, "Session": session, "Approval": approval, "Component": component}
    require(all(tags.get(k) == v for k, v in expected.items()) and
            re.fullmatch("[1-9][0-9]*", tags.get("SessionStartedEpoch", "")), "stack tags mismatch")
    out = {p["OutputKey"]: p["OutputValue"] for p in row.get("Outputs", [])}
    params = {p["ParameterKey"]: p["ParameterValue"] for p in row["Parameters"]}
    require(params["SessionId"] == session and params["ApprovalId"] == approval and
            params["ExpectedAccountId"] == account, "stack parameters mismatch")
    return row, tags, out


def data_outputs(aws, args):
    row, _, out = stack_identity(aws, args.stack_id, args.account, args.session_id, args.approval_id,
                                 "managed-data")
    require(row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"),
            "data stack must be stable")
    prefix = f"sessions/{args.session_id}/{args.stack_id.rsplit('/', 1)[1]}/"
    bucket = out["BucketName"]
    require(out["SessionPrefix"] == prefix and bucket == f"rd-{args.account}-{args.session_id}-{REGION}", "unsafe bucket or prefix")
    require(re.fullmatch(RUN, out["RunId"]), "invalid stack run")
    for lane, arm in ARMS.items():
        require(out["Prefix"+lane] == f"s3://{bucket}/{prefix}{out['RunId']}/{arm}/" and
                out["Topic"+lane] == f"raffle.{args.session_id}.{out['RunId']}.{arm}" and
                out["Database"+lane] == "rd_" + args.session_id.replace("-", "_") + "_" + arm,
                "unexpected lane outputs")
    return out


def validate_bounds(bounds):
    require(isinstance(bounds, dict) and set(bounds) == {"start", "end"}, "expected start/end")
    for offsets in bounds.values():
        require(isinstance(offsets, dict) and set(offsets) == {"0", "1", "2"}
                and all(type(n) is int and 0 <= n < 2**63 for n in offsets.values()), "invalid offsets")
    require(all(bounds["end"][p] >= n for p, n in bounds["start"].items()), "reversed range")
    return bounds


def relay_bounds(report, session, run, arm):
    topic = f"raffle.{session}.{run}.{arm}"
    require(re.fullmatch(SESSION, session) and re.fullmatch(RUN, run) and arm in ARMS.values(),
            "invalid lane")
    identity = dict(session_id=session, run_id=run, arm=arm, topic=topic)
    require(set(report) == set(identity) | {"starting_offsets", "ending_offsets", "unique_db_marks",
            "acknowledged_records", "source_sha256"} and all(report[k] == v for k, v in identity.items()),
            "unexpected relay identity or fields")
    require(all(isinstance(report[k], dict) and set(report[k]) == {topic}
                for k in ("starting_offsets", "ending_offsets")), "unexpected topic bounds")
    bounds = validate_bounds({"start": report["starting_offsets"][topic], "end": report["ending_offsets"][topic]})
    records = sum(bounds["end"][p]-lo for p, lo in bounds["start"].items())
    require(type(report["unique_db_marks"]) is int and report["unique_db_marks"] == 10000 and
            type(report["acknowledged_records"]) is int and 10000 <= report["acknowledged_records"] <= records and
            re.fullmatch(SHA, report["source_sha256"]), "incomplete producer evidence")
    return bounds
