"""CodeBuild teardown for one data-stack generation and its versioned control receipt."""

import json
import time

from botocore.config import Config

from contract import data_outputs, require, stack_identity
from jobs import stage

END_JOBS = {"SUCCESS", "FAILED", "CANCELLED"}
END_QUERIES = {"SUCCEEDED", "FAILED", "CANCELLED"}


def resources(cf, arn):
    rows = []
    for page in cf.get_paginator("list_stack_resources").paginate(StackName=arn):
        rows.extend(page["StackResourceSummaries"])
    return rows


def quiesce(aws, app, group, stop, deadline):
    emr, athena = aws.client("emr-serverless"), aws.client("athena")
    while time.monotonic() < deadline:
        busy = False
        if app:
            active = [job for page in emr.get_paginator("list_job_runs").paginate(applicationId=app)
                      for job in page["jobRuns"] if job["state"] not in END_JOBS]
            state = emr.get_application(applicationId=app)["application"]["state"]
            busy = bool(active) or state not in ("CREATED", "STOPPED", "TERMINATED")
            if stop:
                for job in active:
                    if job["state"] != "CANCELLING":
                        emr.cancel_job_run(applicationId=app, jobRunId=job["id"])
                if not active and state == "STARTED":
                    emr.stop_application(applicationId=app)
        if group:
            for page in athena.get_paginator("list_query_executions").paginate(WorkGroup=group):
                for qid in page["QueryExecutionIds"]:
                    query = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]
                    require(query["WorkGroup"] == group, "foreign query")
                    if query["Status"]["State"] not in END_QUERIES:
                        busy = True
                        if stop:
                            athena.stop_query_execution(QueryExecutionId=qid)
        if not busy:
            return
        require(stop, "stop Spark and Athena activity before the prefix sweep")
        time.sleep(10)
    raise TimeoutError("data services did not quiesce")


def sweep(aws, args, out):
    cf = aws.client("cloudformation")
    actual = {r["LogicalResourceId"]: r.get("PhysicalResourceId") for r in resources(cf, args.stack_id)}
    require(actual.get("Bucket") == out["BucketName"] and actual.get("Application") == out["ApplicationId"]
            and actual.get("WorkGroup") == out["WorkGroup"] and
            out["SweepFunctionArn"] == f"arn:aws:lambda:ap-northeast-2:{args.account}:function:{actual['SweepFunction']}",
            "cleanup outputs differ from stack resources")
    event = dict(stack_id=args.stack_id, approval_id=args.approval_id, session_id=args.session_id)
    fn = aws.client("lambda", config=Config(read_timeout=850, retries={"total_max_attempts": 1}))
    reply = fn.invoke(FunctionName=out["SweepFunctionArn"], Payload=json.dumps(event).encode())
    require(reply["StatusCode"] == 200 and "FunctionError" not in reply and
            json.load(reply["Payload"]) == {"swept": True}, "prefix sweep failed")
    return {"swept": True}


def cleanup(aws, args):
    out = data_outputs(aws, args)
    quiesce(aws, out["ApplicationId"], out["WorkGroup"], False, time.monotonic()+900)
    return sweep(aws, args, out)


def teardown(aws, args):
    cf, s3 = aws.client("cloudformation"), aws.client("s3")
    account = args.account
    _, ftags, _ = stack_identity(aws, args.foundation_stack_id, account, args.session_id, args.approval_id, "foundation")
    require(s3.get_bucket_versioning(Bucket=args.control_bucket, ExpectedBucketOwner=account).get("Status") == "Enabled",
            "control receipt bucket must be versioned")
    row, tags, out = stack_identity(aws, args.stack_id, account, args.session_id, args.approval_id, "managed-data")
    params = {p["ParameterKey"]: p["ParameterValue"] for p in row["Parameters"]}
    require(params["FoundationStackId"] == args.foundation_stack_id and
            tags["SessionStartedEpoch"] == ftags["SessionStartedEpoch"], "data stack belongs to another foundation")
    deadline = time.monotonic() + 5400
    while row["StackStatus"].endswith("_IN_PROGRESS") and row["StackStatus"] != "DELETE_IN_PROGRESS":
        require(time.monotonic() < deadline, "stack failed to stabilize")
        time.sleep(15)
        row, = cf.describe_stacks(StackName=args.stack_id)["Stacks"]
    if row["StackStatus"] not in ("DELETE_COMPLETE", "DELETE_IN_PROGRESS"):
        physical = {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in resources(cf, args.stack_id)
                    if r.get("PhysicalResourceId") and r["ResourceStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "DELETE_FAILED")}
        quiesce(aws, physical.get("Application"), physical.get("WorkGroup"), True, deadline)
        if row["StackStatus"] in ("CREATE_COMPLETE", "UPDATE_COMPLETE", "UPDATE_ROLLBACK_COMPLETE"):
            sweep(aws, args, data_outputs(aws, args))
        cf.delete_stack(StackName=args.stack_id)
    while row["StackStatus"] != "DELETE_COMPLETE":
        require(time.monotonic() < deadline, "data stack deletion timed out")
        row, = cf.describe_stacks(StackName=args.stack_id)["Stacks"]
        require(row["StackStatus"] != "DELETE_FAILED", "data stack deletion failed; inspect stack events")
        if row["StackStatus"] != "DELETE_COMPLETE":
            time.sleep(15)
    require(all(r["ResourceStatus"] != "DELETE_SKIPPED" for r in resources(cf, args.stack_id)),
            "data stack retained resources")
    key = f"runs/{args.session_id}/managed-data/teardown.json"
    receipt = dict(session=args.session_id, approval=args.approval_id, stack_id=args.foundation_stack_id,
                   data_stack_id=args.stack_id, status="completed")
    stage(s3, args.control_bucket, key, account, json.dumps(receipt, sort_keys=True).encode())
    saved = s3.head_object(Bucket=args.control_bucket, Key=key, ExpectedBucketOwner=account)
    require(saved.get("VersionId") not in (None, "", "null"), "receipt has no durable object version")
    return receipt
