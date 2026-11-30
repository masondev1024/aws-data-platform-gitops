#!/usr/bin/env python3
"""Prove delivery through the campaign's Scheduler role before admitting paid resources."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys
import time
from uuid import uuid4

import boto3
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from budget import deadlines
from campaign import owned_tags, read_receipt
from control import REGION, check_timer

UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
WINDOW = 600
TARGET = "arn:aws:scheduler:::aws-sdk:codebuild:startBuild"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def arn(c, name):
    return f"arn:aws:scheduler:{REGION}:{c['account']}:schedule/default/{name}"


def get_schedule(scheduler, name):
    try:
        return scheduler.get_schedule(Name=name, GroupName="default")
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
        return None


def identity(aws, c, row):
    require((row.get("session_id"), row.get("account"), row.get("approval"), row.get("start_epoch"),
             row.get("bundle_version")) ==
            (c["session"], c["account"], c["approval"], c["start_epoch"], c["bundle_version"]),
            "wrong registry identity or source version")
    name = "drill-timer-"+c["session"]
    head = f"arn:aws:cloudformation:{REGION}:{c['account']}:stack/{name}/"
    require(re.fullmatch(re.escape(head)+UUID, c["timer_id"]), "exact timer stack ARN required")
    cf = aws.client("cloudformation")
    stack, = cf.describe_stacks(StackName=c["timer_id"])["Stacks"]
    tags = {item["Key"]:item["Value"] for item in stack["Tags"]}
    require(stack["StackId"] == c["timer_id"] and stack["StackName"] == name and
            owned_tags(c, "timer").items() <= tags.items(), "timer stack ownership mismatch")
    detail = cf.describe_stack_resource(StackName=c["timer_id"], LogicalResourceId="TimerRole")["StackResourceDetail"]
    require(detail["StackId"] == c["timer_id"] and detail["LogicalResourceId"] == "TimerRole" and
            detail["ResourceType"] == "AWS::IAM::Role" and re.fullmatch(r"[\w+=,.@-]{1,64}",detail["PhysicalResourceId"]),
            "timer role identity mismatch")
    return f"arn:aws:iam::{c['account']}:role/{detail['PhysicalResourceId']}"


def probe_request(c, attempt, role):
    nonce = attempt["nonce"]
    at = int(attempt["epoch"])
    require(re.fullmatch(r"[a-f0-9]{32}", nonce) and c["start_epoch"] <= at < deadlines(c["start_epoch"])[0],
            "invalid scheduled probe intent")
    stamp = datetime.fromtimestamp(at, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    variables = dict(DRILL_PROBE_ONLY="yes", DRILL_PROBE_NONCE=nonce,
                     DRILL_PROBE_SCHEDULE="<aws.scheduler.schedule-arn>",
                     DRILL_PROBE_EXECUTION="<aws.scheduler.execution-id>")
    payload = dict(ProjectName="drill-cleanup-"+c["session"], SourceVersion=c["bundle_version"],
                   IdempotencyToken="probe-"+nonce, TimeoutInMinutesOverride=5,
                   EnvironmentVariablesOverride=[dict(Name=k,Value=v,Type="PLAINTEXT") for k,v in variables.items()])
    return dict(Name="drill-probe-"+c["session"], GroupName="default", ActionAfterCompletion="DELETE",
                Description="Delivery probe "+c["approval"]+" "+nonce, State="ENABLED",
                FlexibleTimeWindow={"Mode":"OFF"}, ScheduleExpression=f"at({stamp})", ScheduleExpressionTimezone="UTC",
                Target=dict(Arn=TARGET, RoleArn=role, Input=json.dumps(payload, separators=(",",":")),
                            RetryPolicy=dict(MaximumEventAgeInSeconds=60, MaximumRetryAttempts=0)))


def verify_schedule(actual, req, c):
    require(actual["Arn"] == arn(c, req["Name"]) and all(actual.get(k) == v for k,v in req.items() if k != "Target"),
            "foreign or modified probe schedule")
    target = actual["Target"].copy()
    payload = json.loads(target.pop("Input"))
    expected = req["Target"].copy()
    require(payload == json.loads(expected.pop("Input")) and target == expected, "modified probe target")


def remove_owned(scheduler, req, c):
    found = get_schedule(scheduler, req["Name"])
    if found:
        verify_schedule(found, req, c)
        try:
            scheduler.delete_schedule(Name=req["Name"], GroupName="default")
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                raise


def project_and_timer(aws, c, row, role, now):
    name = "drill-cleanup-"+c["session"]
    real = get_schedule(aws.client("scheduler"), name)
    require(real and real["Arn"] == arn(c,name) and real["Target"]["RoleArn"] == role, "deadline route mismatch")
    project, = aws.client("codebuild").batch_get_projects(names=[name])["projects"]
    typed = {k:TypeSerializer().serialize(v) for k,v in row.items()}
    check_timer(c, real, project, typed, now)
    return project


def find_build(cb, c, project, req, attempt):
    name = "drill-cleanup-"+c["session"]
    matches = []
    for page in cb.get_paginator("list_builds_for_project").paginate(projectName=name):
        ids = page.get("ids", [])
        if not ids:
            continue
        batch = cb.batch_get_builds(ids=ids)
        for build in batch["builds"]:
            env = build["environment"].get("environmentVariables", [])
            values = {v["name"]:v.get("value") for v in env}
            if values.get("DRILL_PROBE_NONCE") != attempt["nonce"]:
                continue
            ident = build["id"]
            expected_arn = f"arn:aws:codebuild:{REGION}:{c['account']}:build/{ident}"
            require(re.fullmatch(re.escape(name)+":"+UUID, ident) and build["arn"] == expected_arn and
                    build["projectName"] == name and build["serviceRole"] == project["serviceRole"] and
                    build["sourceVersion"] == c["bundle_version"] and
                    all(build["source"][k] == project["source"][k] for k in ("location","type","buildspec")),
                    "scheduler probe build identity/source mismatch")
            require(len(values) == len(env) and values.get("DRILL_PROBE_ONLY") == "yes" and
                    values.get("DRILL_PROBE_SCHEDULE") == arn(c,req["Name"]) and
                    re.fullmatch(r"[A-Za-z0-9_-]{1,128}",values.get("DRILL_PROBE_EXECUTION", "")),
                    "missing Scheduler delivery context or safe probe override")
            matches.append(build)
    require(len(matches) <= 1, "duplicate nonce-matched builds")
    return matches[0] if matches else None


def change(table, c, expression, condition, values):
    return table.update_item(Key={"session_id":c["session"]}, UpdateExpression=expression,
        ConditionExpression=("#state=:armed AND #account=:account AND approval=:approval AND "
                             "start_epoch=:start AND bundle_version=:version AND "+condition),
        ExpressionAttributeNames={"#state":"state", "#account":"account"},
        ExpressionAttributeValues={":armed":"armed", ":account":c["account"], ":approval":c["approval"],
                                   ":start":c["start_epoch"], ":version":c["bundle_version"], **values})


def run(aws, c, *, now=time.time, sleep=time.sleep):
    require(aws.client("sts").get_caller_identity()["Account"] == c["account"], "unexpected operator account")
    scheduler, cb = aws.client("scheduler"), aws.client("codebuild")
    table = aws.resource("dynamodb").Table("drill-control-"+c["session"])
    row = table.get_item(Key={"session_id":c["session"]}, ConsistentRead=True)["Item"]
    role = identity(aws, c, row)
    attempt = row.get("scheduler_probe_attempt")
    if attempt and row["state"] != "armed":
        remove_owned(scheduler, probe_request(c, attempt, role), c)
    project = project_and_timer(aws, c, row, role, int(now()))
    if row.get("scheduler_smoke"):
        require(attempt is not None, "scheduler proof has no recorded delivery intent")
        req = probe_request(c, attempt, role)
        remove_owned(scheduler, req, c)
        build = find_build(cb, c, project, req, attempt)
        require(build and build["id"] == row["scheduler_smoke"] and build["buildStatus"] == "SUCCEEDED",
                "stored delivery proof differs from actual build")
        return build["id"]
    if not attempt:
        at = int(now())+90
        require(at+WINDOW < deadlines(c["start_epoch"])[0], "insufficient time for delivery proof before cleanup")
        attempt = dict(nonce=uuid4().hex, epoch=at)
        change(table, c, "SET scheduler_probe_attempt=:a",
               "attribute_not_exists(scheduler_probe_attempt) AND attribute_not_exists(scheduler_smoke)", {":a":attempt})
    req = probe_request(c, attempt, role)
    until = min(int(attempt["epoch"])+WINDOW, deadlines(c["start_epoch"])[0])
    completed = None
    terminal_failure = False
    invalid_evidence = False
    try:
        found = get_schedule(scheduler, req["Name"])
        if found:
            verify_schedule(found, req, c)
        elif now() < int(attempt["epoch"]):
            result = scheduler.create_schedule(**req, ClientToken=attempt["nonce"])
            require(result["ScheduleArn"] == arn(c,req["Name"]), "unexpected probe schedule ARN")
        # Even after a client crash or automatic schedule removal, search for the
        # delivered build before deciding whether this attempt timed out.
        while True:
            build = find_build(cb, c, project, req, attempt)
            if build and build["buildStatus"] != "IN_PROGRESS":
                terminal_failure = build["buildStatus"] != "SUCCEEDED"
                require(not terminal_failure, "scheduled probe build ended "+build["buildStatus"])
                completed = build["id"]
                break
            if now() >= until:
                terminal_failure = True
                raise TimeoutError("no successful scheduled probe before polling deadline")
            sleep(max(0,min(10, until-now())))
    except ValueError:
        # Invalid delivery/ownership evidence must not leave an armed probe.
        invalid_evidence = True
        raise
    finally:
        # A transient API failure before delivery leaves the one-shot schedule
        # intact. Rejoining the same nonce can still observe the actual build.
        if completed or terminal_failure or invalid_evidence:
            remove_owned(scheduler, req, c)
        if terminal_failure:
            change(table, c, "REMOVE scheduler_probe_attempt",
                   "scheduler_probe_attempt=:a AND attribute_not_exists(scheduler_smoke)", {":a":attempt})
    # Recheck the actual paid cleanup route and immutable project after delivery.
    project_and_timer(aws, c, row, role, int(now()))
    change(table, c, "SET scheduler_smoke=:id",
           "scheduler_probe_attempt=:a AND (attribute_not_exists(scheduler_smoke) OR scheduler_smoke=:id)",
           {":a":attempt, ":id":completed})
    return completed


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--profile", required=True)
    options = parser.parse_args()
    contract = read_receipt(options.receipt)
    print(run(boto3.Session(profile_name=options.profile, region_name=REGION), contract))
