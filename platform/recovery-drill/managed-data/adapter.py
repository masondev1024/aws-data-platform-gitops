#!/usr/bin/env python3
"""Session-scoped managed recovery drill operator. Prints one JSON result."""

import argparse
import json
import os
from pathlib import Path
import re
import sys

import boto3

from contract import ARMS, REGION, RUN, data_outputs, digest, parse_json, relay_bounds, require, stack_identity
from jobs import fetch_jars, stage, submit
from teardown import cleanup, teardown

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from coordinator.tagged_job_template import fresh_template

ZERO_COUNTS = ("missing_event_ids", "extra_event_ids", "duplicate_event_ids", "missing_entry_ids",
               "extra_entry_ids", "duplicate_entry_ids", "payload_mismatches", "missing_windows",
               "extra_windows", "mismatched_windows", "absolute_window_count_delta", "invalid_envelopes")


def prepare(aws, args):
    row, tags, out = stack_identity(aws, args.foundation_stack_id, args.account, args.session_id,
                                    args.approval_id, "foundation")
    require(row["StackStatus"] == "CREATE_COMPLETE" and out["FoundationStackId"] == args.foundation_stack_id,
            "expected a completed foundation generation")
    require(re.fullmatch(RUN, args.run_id) and len({out["AvailabilityZone"+n] for n in "ABC"}) == 3 and
            all(re.fullmatch(REGION+"[a-z]", out["AvailabilityZone"+n]) for n in "ABC"), "invalid run or zones")
    values = {k: out[k] for k in ("FoundationStackId", "VpcId", "WorkloadSubnetAId", "WorkloadSubnetBId",
              "MskSubnetCId", "RunnerSecurityGroupId", "RunnerRoleArn", "KmsKeyArn", "SessionId", "ApprovalId")}
    require(out["RunnerRoleArn"] == f"arn:aws:iam::{args.account}:role/{out['RunnerRoleName']}",
            "runner role name and ARN mismatch")
    values.update(ExpectedAccountId=args.account, RunId=args.run_id)
    tags = {k: tags[k] for k in ("Project", "Session", "Approval", "SessionStartedEpoch")}
    tags["Component"] = "managed-data"
    return dict(StackName="drill-managed-data-"+args.session_id, TemplateBody=fresh_template().decode("utf-8"),
                ClientRequestToken="managed-"+digest((args.foundation_stack_id+"/"+args.run_id).encode()),
                Capabilities=["CAPABILITY_IAM"], OnFailure="ROLLBACK",
                StackPolicyBody=json.dumps({"Statement":[{"Effect":"Deny","Action":"Update:*",
                                            "Principal":"*","Resource":"*"}]}),
                Parameters=[dict(ParameterKey=k, ParameterValue=v)
                for k, v in values.items()], Tags=[dict(Key=k, Value=v) for k,v in tags.items()])


def verify_verdict(args, relay):
    bounds = relay_bounds(relay, args.session_id, args.run_id, "candidate")
    verdict = parse_json(args.verdict.read_bytes())
    table_hash = digest(json.dumps([args.session_id, args.run_id, "candidate"]).encode())[:24]
    base = f"drill_c.rd_{args.session_id.replace('-', '_')}_candidate.raffle_{table_hash}_candidate"
    topic = relay["topic"]
    expected = dict(session_id=args.session_id, run_id=args.run_id, arm="candidate", topic=topic,
                    range_sha256=digest(json.dumps([topic, bounds], sort_keys=True, separators=(",", ":")).encode()),
                    manifest_sha256=relay["source_sha256"], status="reconciled", phase="post_replay",
                    table=base+"_facts", snapshot_id=args.snapshot_id, source_rows=10000)
    require(args.snapshot_id > 0 and all(type(verdict.get(k)) is type(v) and verdict[k] == v
            for k,v in expected.items()), "candidate verdict identity or result mismatch")
    receipt = verdict["checkpoint"]
    require(receipt["completed"] is True and type(receipt["receipt_snapshot_id"]) is int and
            receipt["receipt_snapshot_id"] == args.snapshot_id and receipt["receipt_table"] == base+"_receipts",
            "no committed receipt for this fact snapshot")
    counts = verdict["counts"]
    for k in ZERO_COUNTS:
        require(type(counts.get(k)) is int and counts[k] == 0, "failed reconciliation: "+k)
    require(type(counts["fact_count"]) is int and counts["fact_count"] == 10000, "unexpected fact count")
    return {"status": "reconciled", "arm": "candidate", "phase": "post_replay", "fact_count": 10000,
            "snapshot_id": args.snapshot_id, "receipt_completed": True}


def main():
    os.umask(0o077)
    cli = argparse.ArgumentParser(description=__doc__)
    cmds = cli.add_subparsers(dest="cmd", required=True)
    for cmd in ("prepare", "cleanup", "teardown", "stage-manifest", "submit", "fetch-jars", "bounds", "verify-verdict"):
        p = cmds.add_parser(cmd)
        if cmd != "fetch-jars":
            p.add_argument("--session-id", required=True)
        if cmd in ("bounds", "verify-verdict", "prepare"):
            p.add_argument("--run-id", required=True)
        if cmd in ("bounds", "verify-verdict"):
            p.add_argument("--relay", type=Path, required=True)
        if cmd == "bounds":
            p.add_argument("--arm", choices=ARMS.values(), required=True)
        if cmd == "verify-verdict":
            p.add_argument("--snapshot-id", type=int, required=True)
            p.add_argument("--verdict", type=Path, required=True)
        if cmd in ("prepare", "cleanup", "teardown", "stage-manifest", "submit"):
            p.add_argument("--account", required=True)
            p.add_argument("--approval-id", required=True)
            if cmd != "prepare":
                p.add_argument("--stack-id", required=True)
        if cmd in ("prepare", "teardown"):
            p.add_argument("--foundation-stack-id", required=True)
        if cmd == "teardown":
            p.add_argument("--control-bucket", required=True)
        if cmd in ("submit", "stage-manifest"):
            p.add_argument("--lane", choices=ARMS, required=True)
        if cmd in ("fetch-jars", "submit"):
            p.add_argument("--jars-dir", type=Path, required=True)
        if cmd == "stage-manifest":
            p.add_argument("--manifest", type=Path, required=True)
        if cmd == "submit":
            p.add_argument("--entry", type=Path, required=True)
            p.add_argument("--py-file", type=Path, required=True)
            p.add_argument("--args-json", required=True)
            p.add_argument("--run-key", required=True)
    a = cli.parse_args()
    if a.cmd == "fetch-jars":
        return fetch_jars(a.jars_dir)
    if a.cmd in ("bounds", "verify-verdict"):
        relay = parse_json(a.relay.read_bytes())
        if a.cmd == "bounds":
            return relay_bounds(relay, a.session_id, a.run_id, a.arm)
        return verify_verdict(a, relay)

    aws = boto3.Session(region_name=REGION)
    if a.cmd == "prepare":
        return prepare(aws, a)
    if a.cmd == "teardown":
        return teardown(aws, a)
    if a.cmd == "cleanup":
        return cleanup(aws, a)
    out = data_outputs(aws, a)
    if a.cmd == "submit":
        return submit(aws, out, a)
    require(0 < a.manifest.stat().st_size <= 16*1024*1024, "manifest exceeds sink limit")
    data = a.manifest.read_bytes()
    key = out["SessionPrefix"] + out["RunId"] + "/" + ARMS[a.lane] + "/manifest/source.jsonl"
    return stage(aws.client("s3"), out["BucketName"], key, a.account, data)


if __name__ == "__main__":
    print(json.dumps(main(), separators=(",", ":")))
