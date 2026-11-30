"""Observe exact EMR job generations and reserve a single pinned Athena query per arm."""

import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import time

from common import canonical, digest, load, require, write_matching


def freeze(path, obj):
    write_matching(path, (canonical(obj) + "\n").encode())
    return obj


def log_content(blob, compressed):
    limit = 16 * 1024 * 1024
    if compressed:
        with gzip.GzipFile(fileobj=io.BytesIO(blob)) as stream:
            blob = stream.read(limit + 1)
    require(len(blob) <= limit, "driver log exceeds extraction limit")
    return blob


def driver_markers(blob, compressed=False):
    blob = log_content(blob, compressed)
    result = {}
    for line in blob.splitlines():
        for name in ("COMMIT", "RECEIPT", "VERDICT"):
            prefix = f"RAFFLE_SINK_{name}=".encode()
            if line.startswith(prefix):
                require(name not in result, "ambiguous duplicate driver marker")
                result[name] = json.loads(line[len(prefix):])
    return result


def fault_exit(message):
    return bool(re.search(rb"\bexit(?:ed)?(?:\s+with)?(?:\s*(?:code|status))?\s*[:=]?\s*86\b",
                          message, flags=re.IGNORECASE))


def collect_markers(s3, out, lane, account, job_id, expected_names, guard, *, check_exit=False, details=""):
    bucket = out["BucketName"]
    prefix = out["Prefix"+lane].removeprefix(f"s3://{bucket}/")
    root = f"{prefix}logs/applications/{out['ApplicationId']}/jobs/{job_id}/"
    stop = time.monotonic() + 180
    while time.monotonic() < stop:
        guard()
        found = {}
        sources = []
        saw_exit = fault_exit(details.encode())
        for suffix in ("SPARK_DRIVER/", "attempts/1/SPARK_DRIVER/"):
            location = root + suffix
            listing = s3.list_objects_v2(Bucket=bucket, ExpectedBucketOwner=account, Prefix=location, MaxKeys=100)
            require(not listing.get("IsTruncated"), "unexpected number of driver log objects")
            for row in listing.get("Contents", []):
                name = row["Key"].removeprefix(location)
                if not re.fullmatch(r"std(?:out|err)(?:[._-][0-9]+)?(?:\.gz)?", name):
                    continue
                if name.startswith("stderr") and not check_exit:
                    continue
                require(row["Size"] <= 16 * 1024 * 1024, "oversized driver stdout")
                response = s3.get_object(Bucket=bucket, Key=row["Key"], ExpectedBucketOwner=account)
                with response["Body"] as body:
                    raw = body.read(16 * 1024 * 1024 + 1)
                content = log_content(raw, name.endswith(".gz"))
                saw_exit |= fault_exit(content) if check_exit else False
                markers = driver_markers(content) if name.startswith("stdout") else {}
                require(not found.keys() & markers.keys(), "markers span multiple driver attempts or files")
                found.update(markers)
                sources.append({"key":row["Key"], "sha256":hashlib.sha256(raw).hexdigest()})
        if found.keys() >= expected_names:
            require(set(found) == expected_names, "unexpected marker for job stage")
            return found, sources, (86 if saw_exit and check_exit else None)
        time.sleep(4)
    raise RuntimeError("missing required marker in scoped driver stdout")


class Managed:
    def __init__(self, arm):
        self.arm = arm

    def job(self, stage, options, expected_state, marker_names):
        a = self.arm
        scope = ["--engine", "managed", "--session-id", a.c["session"], "--run-id", a.c["run_id"],
                 "--arm", a.name, "--offsets-json", canonical(a.bounds)]
        args = scope + options
        admission = a.folder / (stage + "-submission.json")
        client, env = a.role("CallerRoleArn")
        request_hash = digest(canonical([a.stack_id, a.lane, stage, args, a.payload_digest]).encode())
        if admission.exists():
            entry = load(admission)
            require(entry["request_sha256"] == request_hash, "previous job arguments differ")
        else:
            a.gate(20 * 60 + 60)
            entry = a.adapter("submit", ["--entry", a.payload/"raffle_checkpoint_drill.py",
                "--py-file", a.payload/"helpers.zip", "--jars-dir", a.jars, "--run-key", stage,
                "--args-json", canonical(args)], env)
            entry["request_sha256"] = request_hash
            freeze(admission, entry)
        job_id = entry["jobRunId"]
        token = digest(json.dumps([a.stack_id, a.lane, stage]).encode())
        require(entry["clientToken"] == token and entry["applicationId"] == a.out["ApplicationId"]
                and re.fullmatch("[A-Za-z0-9_-]+", job_id), "unbound EMR submission receipt")
        a.progress(stage, "observing", job_id=job_id)
        emr = client.client("emr-serverless")
        prior = None
        while True:
            a.remaining()
            row = emr.get_job_run(applicationId=entry["applicationId"], jobRunId=job_id)["jobRun"]
            role = ("ReadbackRole" if "readback" in stage else "SparkRole") + a.lane + "Arn"
            require(row["jobRunId"] == job_id and row["applicationId"] == entry["applicationId"]
                    and row["executionRole"] == a.out[role] and row["name"] == f"raffle-{a.lane}-{stage}"
                    and row.get("mode") == "BATCH" and row["releaseLabel"] == "emr-7.14.0"
                    and row["jobDriver"]["sparkSubmit"]["entryPointArguments"] == args
                    and row.get("attempt", 1) == 1, "EMR job identity or runtime mismatch")
            state = row["state"]
            if state != prior:
                a.progress(stage, state, job_id=job_id)
                prior = state
            if state in ("FAILED", "SUCCESS", "CANCELLED"):
                break
            time.sleep(5)
        terminal = {"job_id":job_id, "state":state, "release":row["releaseLabel"],
                    "details":row.get("stateDetails", ""), "billed_resources":row.get("billedResourceUtilization"),
                    "execution_seconds":row.get("totalExecutionDurationSeconds")}
        terminal_path = a.folder/(stage+"-terminal.json")
        if terminal_path.exists():
            first = load(terminal_path)
            require(all(first[k] == terminal[k] for k in ("job_id","state","release")),
                    "terminal job receipt changed")
        else:
            freeze(terminal_path,terminal)
        require(state == expected_state, f"unexpected EMR terminal state for {stage}: {state}")
        markers, logs, exit_code = collect_markers(client.client("s3"), a.out, a.lane, a.c["account"], job_id,
                                        marker_names, a.remaining, check_exit=stage=="armed",
                                        details=terminal["details"])
        for kind, record in markers.items():
            require(all(record.get(k) == v for k,v in a.identity.items())
                    and record.get("table") == a.fact and record.get("range_sha256") == a.range_sha
                    and type(record.get("snapshot_id")) is int and record["snapshot_id"] > 0,
                    "foreign or incomplete sink marker")
            freeze(a.folder/(stage+"-"+kind.lower()+".json"), record)
        origin = a.folder/(stage+"-log-origin.json")
        if not origin.exists():
            freeze(origin, {"job_id":job_id, "objects":logs, "observed_exit_code":exit_code})
        return markers

    def athena(self, snapshot, count):
        a = self.arm
        client, _ = a.role("CallerRoleArn")
        service = client.client("athena")
        database, table = a.fact.split(".")[1:]
        require(all(re.fullmatch(r"[a-z][a-z0-9_]*", v) for v in (database, table))
                and type(snapshot) is int and 0 < snapshot < 2**63, "invalid snapshot query target")
        template = (Path(__file__).parent / "sql/athena_snapshot.sql").read_text()
        sql = " ".join(template.split()).format(database=database, table=table, snapshot=snapshot)
        group = a.out["WorkGroup"]
        a.remaining()
        config = service.get_work_group(WorkGroup=group)["WorkGroup"]
        require(config["Name"] == group and config["State"] == "ENABLED" and
                config["Configuration"]["EnforceWorkGroupConfiguration"] is True and
                0 < config["Configuration"]["BytesScannedCutoffPerQuery"] <= 64000000, "unexpected Athena workgroup")
        slot = 0 if a.lane == "B" else 1
        a.gate(120)
        result = client.client("lambda").invoke(FunctionName=a.out["QueryFunctionArn"],
                InvocationType="RequestResponse", Payload=canonical(dict(slot=slot,arm=a.name,sql=sql)).encode())
        require(result["StatusCode"] == 200 and not result.get("FunctionError"), "Athena reservation failed")
        with result["Payload"] as body:
            qid = json.loads(body.read())
        require(isinstance(qid,str) and re.fullmatch("[0-9a-f-]{36}",qid), "invalid Athena query ID")
        a.progress("athena", "observing", query_id=qid)
        while True:
            a.remaining()
            q = service.get_query_execution(QueryExecutionId=qid)["QueryExecution"]
            require(q["QueryExecutionId"] == qid and q["WorkGroup"] == group and q["Query"] == sql
                    and q["QueryExecutionContext"]["Database"] == database
                    and q["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog", "Athena query binding differs")
            state = q["Status"]["State"]
            if state in ("FAILED","CANCELLED","SUCCEEDED"):
                break
            time.sleep(3)
        evidence = dict(query_id=qid, slot=slot, workgroup=group, state=state,
            effective_engine=q.get("EngineVersion",{}).get("EffectiveEngineVersion"),
            scanned_bytes=q.get("Statistics",{}).get("DataScannedInBytes"),
            reason=q["Status"].get("StateChangeReason"), sql=sql, snapshot_id=snapshot)
        freeze(a.folder/"athena-terminal.json", evidence)
        require(state == "SUCCEEDED" and evidence["effective_engine"] == "Athena engine version 3",
                "Athena failed or used a different engine")
        page = service.get_query_results(QueryExecutionId=qid, MaxResults=3)
        rows = [[x.get("VarCharValue") for x in row["Data"]] for row in page["ResultSet"]["Rows"]]
        require(not page.get("NextToken") and rows == [["facts","events","entries"],
                [str(count),"10000","10000"]], "Athena snapshot counts differ")
        return freeze(a.folder/"athena.json", dict(**evidence, facts=count, events=10000, entries=10000))
