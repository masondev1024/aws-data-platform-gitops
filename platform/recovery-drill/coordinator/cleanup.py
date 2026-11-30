"""CodeBuild cleanup for one journaled Seoul drill. All deletes use physical stack ARNs."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from budget import deadlines

REGION = "ap-northeast-2"
PROJECT = "eks-kafka-recovery-drill"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"
# Journal key, stack name prefix and Component tag are separate contracts.
COMPONENTS = {
    "foundation": ("foundation", "foundation"),
    "bootstrap": ("bootstrap", "bootstrap"),
    "application_policy": ("app-iam", "application-iam"),
    "managed_data": ("managed-data", "managed-data"),
}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def configuration():
    c = {k.lower(): os.environ["DRILL_"+k] for k in ("ACCOUNT","SESSION","APPROVAL","START","BUCKET")}
    patterns = dict(account=r"[0-9]{12}", session=r"[a-z][a-z0-9-]{5,27}",
                    approval=r"SS0-[0-9]{8}-[A-Za-z0-9._-]{3,40}", start=r"[1-9][0-9]{9}",
                    bucket=r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]")
    require(all(re.fullmatch(pattern, c[key]) for key, pattern in patterns.items()), "invalid campaign configuration")
    c["start"] = int(c["start"])
    return c


def verify_row(c, row):
    require((row.get("session_id"), row.get("account"), row.get("approval"), row.get("start_epoch")) ==
            (c["session"], c["account"], c["approval"], c["start"]), "campaign identity mismatch")


def checked_journal(row):
    for component in COMPONENTS:
        intent = component+"_intent"
        require(type(row.get(intent, False)) is bool, "invalid "+intent)
        require(component+"_id" not in row or row.get(intent), "stack ID without "+intent)
    for flag in ("children_admitted", "runner_provisioned", "application_intent"):
        require(type(row.get(flag, False)) is bool, "invalid "+flag)
    if row.get("managed_data_intent") or row.get("bootstrap_intent") or row.get("application_intent"):
        require(row.get("children_admitted") and row.get("foundation_intent"), "missing child admission or foundation intent")
    if row.get("application_intent"):
        require(row.get("runner_provisioned") and row.get("application_policy_intent") and row.get("bootstrap_intent"),
                "application intent requires installed runner and policies")


def describe(cf, identity):
    try:
        row, = cf.describe_stacks(StackName=identity)["Stacks"]
        return row
    except ClientError as exc:
        err = exc.response["Error"]
        if err["Code"] == "ValidationError" and err["Message"] == f"Stack with id {identity} does not exist":
            return None
        raise


def fields(pairs, key, value):
    result = {item[key]: item[value] for item in pairs}
    require(len(result) == len(pairs), "duplicate identity field")
    return result


def verify_stack(c, component, stack, pinned=None):
    prefix, tag = COMPONENTS[component]
    name = f"drill-{prefix}-{c['session']}"
    arn = f"arn:aws:cloudformation:{REGION}:{c['account']}:stack/{name}/"
    sid = stack["StackId"]
    require(stack["StackName"] == name and re.fullmatch(re.escape(arn)+UUID, sid)
            and (pinned is None or sid == pinned), f"{component} stack generation mismatch")
    tags = fields(stack["Tags"], "Key", "Value")
    expected = dict(Project=PROJECT, Component=tag, Session=c["session"], Approval=c["approval"],
                    SessionStartedEpoch=str(c["start"]))
    require(expected.items() <= tags.items(), f"{component} ownership mismatch")
    return sid


class Journal:
    """All bindings and completion receipts belong to the same claimed registry record."""
    def __init__(self, table, c):
        self.table = table
        self.c = c
        self.key = {"session_id": c["session"]}

    def update(self, update, condition, names, values):
        c = self.c
        result = self.table.update_item(Key=self.key, UpdateExpression=update,
            ConditionExpression="approval=:approval AND #account=:account AND start_epoch=:start AND ("+condition+")",
            ExpressionAttributeNames={"#s":"state", "#account":"account", **names},
            ExpressionAttributeValues={":approval":c["approval"], ":account":c["account"], ":start":c["start"], **values},
            ReturnValues="ALL_NEW")
        row = result["Attributes"]
        verify_row(c, row)
        return row

    def claim(self):
        return self.update("SET #s=:clean", "#s IN (:armed,:clean)", {}, {":armed":"armed", ":clean":"cleaning"})

    def bind(self, attr, value):
        return self.update("SET #k=:v", "#s=:clean AND (attribute_not_exists(#k) OR #k=:v)",
                           {"#k":attr}, {":v":value, ":clean":"cleaning"})

    def forget(self, attr, value):
        return self.update("REMOVE #k", "#s=:clean AND #k=:v", {"#k":attr},
                           {":v":value, ":clean":"cleaning"})

    def finish(self):
        self.update("SET #s=:done, completed_epoch=:now", "#s=:clean", {},
                    {":done":"completed", ":now":int(time.time()), ":clean":"cleaning"})


def execute():
    c = configuration()
    aws = boto3.session.Session(region_name=REGION)
    require(aws.client("sts").get_caller_identity()["Account"] == c["account"], "unexpected cleanup account")
    journal = Journal(aws.resource("dynamodb").Table("drill-control-"+c["session"]), c)
    row = journal.table.get_item(Key=journal.key, ConsistentRead=True)["Item"]
    verify_row(c, row)
    probe = os.environ.get("DRILL_PROBE_ONLY", "no")
    require(probe in ("yes", "no"), "invalid DRILL_PROBE_ONLY")
    if probe == "yes":
        print("Cleanup probe verified STS account and campaign registry identity.")
        return
    if row["state"] == "completed":
        return
    require(time.time() >= deadlines(c["start"])[0] or row["state"] == "cleaning",
            "early cleanup requires an explicit scoped close")
    # ALL_NEW includes admitted operations that raced the first consistent read.
    row = journal.claim()
    checked_journal(row)
    clean(aws, c, journal, row)
    journal.finish()
    print("Session workload cleanup completed.")


def resolve(cf, c, journal, row, component):
    key = component+"_id"
    name = "drill-"+COMPONENTS[component][0]+"-"+c["session"]
    known = row.get(key)
    named = describe(cf, name)
    if not row.get(component+"_intent"):
        require(not known and named is None, f"unjournaled {component} stack")
        return None
    if named:
        sid = verify_stack(c, component, named, known)
        if not known:
            # Validate the child/parent relationship before recording an ambiguous response.
            validate_parameters(c, row, component, named)
            journal.bind(key, sid)
            row[key] = sid
        return named
    require(known, f"unresolved {component} create intent; reconcile the original request")
    require(re.fullmatch(re.escape(f"arn:aws:cloudformation:{REGION}:{c['account']}:stack/{name}/")+UUID, known),
            "invalid recorded "+component+" stack ARN")
    old = describe(cf, known)
    if old is not None:
        verify_stack(c, component, old, known)
    elif component != "managed_data":
        raise RuntimeError(f"missing historical {component} stack record")
    return old


def validate_parameters(c, row, component, stack):
    if component == "application_policy":
        return  # This stack is rendered without template parameters.
    params = fields(stack["Parameters"], "ParameterKey", "ParameterValue")
    expected = dict(SessionId=c["session"], ApprovalId=c["approval"], ExpectedAccountId=c["account"])
    if component == "managed_data":
        expected["FoundationStackId"] = row["foundation_id"]
        require(re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", row.get("run_id", "")), "missing managed data run ID")
        expected["RunId"] = row["run_id"]
    if component == "bootstrap":
        expected["CoordinatorBucket"] = c["bucket"]
    require(expected.items() <= params.items(), f"{component} parameters mismatch")


def physical(cf, sid, logical, expected_type):
    detail = cf.describe_stack_resource(StackName=sid, LogicalResourceId=logical)["StackResourceDetail"]
    require(detail["StackId"] == sid and detail["LogicalResourceId"] == logical and
            detail["ResourceType"] == expected_type, "physical resource identity mismatch for "+logical)
    return detail["PhysicalResourceId"]


def stack_resources(cf, sid):
    return [r for page in cf.get_paginator("list_stack_resources").paginate(StackName=sid)
            for r in page["StackResourceSummaries"]]


def latest_json(s3, c, relative, limit=65536, *, allow_unlocked=False):
    key = f"runs/{c['session']}/{relative}"
    loc = dict(Bucket=c["bucket"], ExpectedBucketOwner=c["account"])
    current = []
    seen = False
    deleted = False
    for page in s3.get_paginator("list_object_versions").paginate(**loc, Prefix=key):
        for row in page.get("DeleteMarkers", []):
            if row["Key"] == key:
                seen = True
                if row["IsLatest"]:
                    require(allow_unlocked and relative == "application/terraform.tfstate.tflock",
                            "deleted evidence/state: "+relative)
                    deleted = True
        for row in page.get("Versions", []):
            if row["Key"] == key:
                seen = True
                if row["IsLatest"]:
                    current.append(row["VersionId"])
    if deleted:
        require(not current, "conflicting current lock versions")
        return None
    if not seen:
        return None
    require(len(current) == 1 and current[0] not in ("", "null"), "missing unique version: "+relative)
    obj = s3.get_object(**loc, Key=key, VersionId=current[0])
    require(obj["VersionId"] == current[0] and obj["ContentLength"] <= limit, "invalid object: "+relative)
    with obj["Body"] as body:
        data = body.read(limit+1)
    require(len(data) == obj["ContentLength"] and len(data) <= limit, "truncated object: "+relative)
    result = json.loads(data)
    require(isinstance(result, dict), "expected a JSON object: "+relative)
    return result


def empty_state(s3, c):
    require(latest_json(s3, c, "application/terraform.tfstate.tflock", allow_unlocked=True) is None,
            "application state is locked")
    state = latest_json(s3, c, "application/terraform.tfstate", limit=16*1024*1024)
    if state is None:
        return
    require(type(state.get("version")) is int and state["version"] == 4 and
            isinstance(state.get("resources"), list) and
            all(r.get("mode") == "data" or (r.get("mode") == "managed" and r.get("instances") == [])
                for r in state["resources"]), "application state contains resources or has unknown format")


def receipt(s3, c, owner, sid, data_id=None):
    rec = latest_json(s3, c, owner+"/teardown.json")
    if rec is None:
        return False
    expected = dict(session=c["session"], approval=c["approval"], stack_id=sid, status="completed")
    if owner == "managed-data":
        expected["data_stack_id"] = data_id
    else:
        require(rec.get("state_empty") is True and rec.get("inventory_verified") is True and
                type(rec.get("completed_epoch")) is int and c["start"] <= rec["completed_epoch"] <= time.time(),
                "application evidence is not terminal")
    require(expected.items() <= rec.items(), "teardown receipt identity mismatch: "+owner)
    return True


def helper(script, args):
    output = subprocess.check_output([sys.executable, str(ROOT/script), *args])
    return json.loads(output)


def wait_stack(cf, c, component, stack, until):
    sid = stack["StackId"]
    while stack["StackStatus"].endswith("_IN_PROGRESS"):
        require(time.monotonic() < until, "timed out waiting for "+component)
        time.sleep(15)
        stack = describe(cf, sid)
        require(stack is not None, "missing stack during waiter")
        verify_stack(c, component, stack, sid)
    return stack


def require_deleted(cf, c, component, sid, until):
    stack = describe(cf, sid)
    require(stack is not None, f"{component} delete receipt unavailable")
    verify_stack(c, component, stack, sid)
    stack = wait_stack(cf, c, component, stack, until)
    require(stack["StackStatus"] == "DELETE_COMPLETE", component+" delete incomplete: "+stack["StackStatus"])
    require(all(r["ResourceStatus"] == "DELETE_COMPLETE" or not r.get("PhysicalResourceId")
                for r in stack_resources(cf, sid)), component+" retained a physical resource")


def require_bootstrap(cf, c, stack, foundation, row=None):
    sid, fid = stack["StackId"], foundation["StackId"]
    params = fields(stack["Parameters"], "ParameterKey", "ParameterValue")
    require(set(params) == {"SessionId","ApprovalId","ExpectedAccountId","CoordinatorBucket","RunnerInstanceId",
                            "RunnerRoleName"}, "unexpected bootstrap parameters")
    require(params["RunnerRoleName"] == physical(cf, fid, "RunnerRole", "AWS::IAM::Role") and
            params["RunnerInstanceId"] == physical(cf, fid, "RunnerInstance", "AWS::EC2::Instance"),
            "bootstrap targets another runner")
    original = cf.get_template(StackName=sid, TemplateStage="Original")["TemplateBody"]
    historical = False
    if row and row.get("bootstrap_template_sha256") and stack["StackStatus"] in (
            "ROLLBACK_COMPLETE","DELETE_IN_PROGRESS","DELETE_COMPLETE"):
        from repair_bootstrap import PINS, digest
        historical = (row.get("bootstrap_id") == sid and row["bootstrap_template_sha256"] == PINS["bootstrap"][1]
                      and not row.get("runner_provisioned") and not row.get("application_intent")
                      and isinstance(original,str) and digest(original.encode()) == PINS["bootstrap"][1])
    require(historical or (isinstance(original, str) and original.strip() == (ROOT/"bootstrap/transport.yaml").read_text().strip()),
            "bootstrap template differs from reviewed runner policy and document")
    allowed = {"BootstrapRead":"AWS::IAM::Policy", "BootstrapDocument":"AWS::SSM::Document"}
    for r in stack_resources(cf, sid):
        logical = r["LogicalResourceId"]
        require(allowed.get(logical) == r["ResourceType"], "unknown bootstrap resource")
        if logical == "BootstrapDocument" and r.get("PhysicalResourceId"):
            require(r["PhysicalResourceId"] == "drill-bootstrap-"+c["session"], "foreign bootstrap document")


def await_application(ssm, c, node, journal, row, until):
    # The journal marker survives a lost SendCommand response. Adoption checks the
    # unique marker, instance and document before polling or dispatching a retry.
    doc = "drill-cleanup-"+c["session"]
    token = row.get("application_cleanup_token")
    if token:
        require(re.fullmatch(UUID, token), "invalid journaled command token")
        commands = [cmd for page in ssm.get_paginator("list_commands").paginate(InstanceId=node,
                    Filters=[{"key":"DocumentName","value":doc}]) for cmd in page["Commands"]
                    if cmd.get("Comment") == token and cmd["DocumentName"] == doc and cmd["InstanceIds"] == [node]]
        require(len(commands) == 1, "ambiguous application teardown dispatch; reconcile the journaled SSM token")
        cmd = commands[0]["CommandId"]
    else:
        token = str(uuid4())
        journal.bind("application_cleanup_token", token)
        cmd = ssm.send_command(InstanceIds=[node], DocumentName=doc, DocumentVersion="1",
                               TimeoutSeconds=300, Comment=token)["Command"]["CommandId"]
    require(re.fullmatch(UUID, cmd), "invalid SSM command ID")
    while time.monotonic() < until:
        try:
            inv = ssm.get_command_invocation(CommandId=cmd, InstanceId=node)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "InvocationDoesNotExist":
                raise
            time.sleep(3)
            continue
        require((inv["CommandId"], inv["DocumentName"], inv["InstanceId"]) == (cmd, doc, node),
                "SSM invocation identity mismatch")
        if inv["Status"] == "Success":
            require(inv["ResponseCode"] == 0, "unsuccessful SSM teardown exit")
            return cmd, token
        if inv["Status"] not in ("Pending","InProgress","Delayed","Cancelling"):
            journal.forget("application_cleanup_token", token)
            raise RuntimeError("application teardown command "+cmd+" ended "+inv["Status"])
        time.sleep(10)
    raise RuntimeError("timed out waiting for application teardown")


def clean(aws, c, journal, row):
    cf, s3 = aws.client("cloudformation"), aws.client("s3")
    require(s3.get_bucket_versioning(Bucket=c["bucket"], ExpectedBucketOwner=c["account"]).get("Status") == "Enabled",
            "cleanup requires a versioned control bucket")
    # A late recovery build must still be able to clean after the original deadline.
    until = time.monotonic()+6900
    stacks = {}
    for component in COMPONENTS:
        if component in ("bootstrap","managed_data") and component+"_repair" in row:
            from repair_bootstrap import cleanup_resolve
            stack = cleanup_resolve(cf,c,journal,row,component)
        else:
            stack = resolve(cf, c, journal, row, component)
        if stack:
            validate_parameters(c, row, component, stack)
        stacks[component] = stack
    foundation = stacks["foundation"]
    fid = row.get("foundation_id")
    bootstrap = stacks["bootstrap"]
    if bootstrap:
        require(foundation is not None, "bootstrap has no foundation record")
        require_bootstrap(cf, c, bootstrap, foundation, row)

    if row.get("application_intent"):
        require(fid and row.get("bootstrap_id") and row.get("application_policy_id"), "application ownership incomplete")
        done = row.get("application_cleanup_completed")
        if done is not None:
            require(isinstance(done, str) and re.fullmatch(UUID, done) and row.get("application_cleanup_token")
                    and receipt(s3, c, "application", fid), "journaled application teardown is unverified")
        else:
            require(foundation["StackStatus"] == "CREATE_COMPLETE" and bootstrap["StackStatus"] == "CREATE_COMPLETE",
                    "installed application teardown requires a live runner")
            node = physical(cf, fid, "RunnerInstance", "AWS::EC2::Instance")
            outputs = fields(foundation["Outputs"], "OutputKey", "OutputValue")
            require(node == outputs["RunnerInstanceId"] and re.fullmatch(r"i-[0-9a-f]{8}(?:[0-9a-f]{9})?", node),
                    "foundation runner output mismatch")
            cmd, token = await_application(aws.client("ssm"), c, node, journal, row, until)
            if not receipt(s3, c, "application", fid):
                journal.forget("application_cleanup_token", token)
                raise RuntimeError("successful SSM invocation has no terminal application receipt")
            journal.bind("application_cleanup_completed", cmd)
    else:
        empty_state(s3, c)

    identity = ["--account",c["account"],"--session-id",c["session"],"--approval-id",c["approval"]]
    data = stacks["managed_data"]
    rejected = False
    if data and row.get("managed_data_template_sha256"):
        from repair_bootstrap import retired_data
        rejected = retired_data(cf,c,row,data)
    if rejected:
        require(not receipt(s3,c,"managed-data",fid,data["StackId"]), "rejected data generation has a workload receipt")
        if data["StackStatus"] == "ROLLBACK_COMPLETE":
            cf.delete_stack(StackName=data["StackId"])
        require_deleted(cf,c,"managed_data",data["StackId"],until)
    elif row.get("managed_data_intent"):
        did = row["managed_data_id"]
        terminal = receipt(s3, c, "managed-data", fid, did)
        if data:
            if terminal:
                require(data["StackStatus"] == "DELETE_COMPLETE", "data receipt conflicts with live stack")
            else:
                helper("managed-data/adapter.py", ["teardown",*identity,"--stack-id",did,
                       "--foundation-stack-id",fid,"--control-bucket",c["bucket"]])
            require_deleted(cf, c, "managed_data", did, until)
        require(receipt(s3, c, "managed-data", fid, did), "missing terminal data receipt")

    if bootstrap:
        bid = bootstrap["StackId"]
        stable = wait_stack(cf, c, "bootstrap", bootstrap, until)
        if stable["StackStatus"] != "DELETE_COMPLETE":
            require_bootstrap(cf, c, stable, foundation, row)
            cf.delete_stack(StackName=bid)
        require_deleted(cf, c, "bootstrap", bid, until)

    policy = stacks["application_policy"]
    if policy:
        pid = policy["StackId"]
        args = ["--account",c["account"],"--session",c["session"],"--approval",c["approval"],
                "--bucket",c["bucket"],"--start-epoch",str(c["start"]),"--policy-stack-id",pid]
        policy = wait_stack(cf, c, "application_policy", policy, until)
        if policy["StackStatus"] != "DELETE_COMPLETE":
            if policy["StackStatus"] == "CREATE_COMPLETE" and foundation and foundation.get("Outputs"):
                result = helper("application/iam.py", ["detach",*args,"--stack-id",fid])
                require(result["attached_application_policies"] == [], "application policy detach incomplete")
            require(helper("application/iam.py", ["cleanup",*args]) == {"status":"deleted"},
                    "application policy stack delete incomplete")
        require_deleted(cf, c, "application_policy", pid, until)

    if foundation:
        args = [*identity,"--stack-id",fid]
        foundation = wait_stack(cf, c, "foundation", foundation, until)
        if foundation["StackStatus"] != "DELETE_COMPLETE":
            result = helper("foundation/guard.py", ["cleanup-check",*args])
            require(result == {"StackId":fid}, "foundation ownership guard rejected deletion")
            cf.delete_stack(StackName=fid)
        require_deleted(cf, c, "foundation", fid, until)
        result = helper("foundation/guard.py", ["cleanup-result",*args])
        require(result["StackId"] == fid and result["StackStatus"] == "DELETE_COMPLETE" and
                result["KeyState"] in ("absent","PendingDeletion","no-physical-key-record"),
                "foundation physical deletion unverified")
        print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    execute()
