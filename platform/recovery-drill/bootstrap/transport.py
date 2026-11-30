"""Prepare the bootstrap stack, provision its runner, or dispatch one fixed action."""
import argparse
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
from uuid import uuid4

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.config import Config
from botocore.exceptions import ClientError
import yaml

from actions import ACTIONS, APP, RUN, SHA, UUID, check_request, request, version
from host import ERROR_CODES
from bundle import make_bundle, need

HERE = Path(__file__).resolve().parent
DRILL = HERE.parent
ROOT = DRILL.parents[1]
sys.path[:0] = [str(DRILL), str(DRILL / "application")]
from bootstrap.fresh_identity import FRESH_CAMPAIGN, R2_CAMPAIGN, R3_CAMPAIGN, is_fresh
from campaign import owned, owned_tags, read_receipt, read_runner_contract
from control import REGION, validate_identity, verify_cloud_timer
from guards import contract_identity
from budget import deadlines

TEMPLATE = HERE / "transport.yaml"
R2_START_EPOCH = 1795996800
R1_APPROVAL = "SS0-20261130-example-r1"
FRESH_ABSENT = ("bootstrap_repair", "managed_data_repair", "runner_fence", "post_probe_evidence",
                "application_cleanup_token", "application_cleanup_completed")
FRESH_PINS = ("bundle_version", "bundle_sha256", "cleanup_smoke", "scheduler_smoke", "bootstrap_template_sha256",
              "managed_data_template_sha256", "application_policy_template_sha256")
COMPONENT_INTENTS = ("foundation_intent", "children_admitted", "bootstrap_intent", "managed_data_intent",
                     "application_policy_intent")
BOOTSTRAP_COMMANDS = {"provision": "fresh_provision_command_id", "probe": "fresh_probe_command_id"}


def stack_arn(c, component, value):
    prefix = f"arn:aws:cloudformation:{REGION}:{c['account']}:stack/drill-{component}-{c['session']}/"
    need(isinstance(value, str) and re.fullmatch(re.escape(prefix) + UUID, value), "foreign " + component + " ID")
    return value


def installed_contract(c, row):
    fields = ("account", "session", "approval", "bucket", "stack_id", "start_epoch", "usdkrw", "run_id", "checkout_sha256")
    result = {k: c[k] for k in fields}
    contract_identity(result)
    need(re.fullmatch(RUN, c["run_id"]), "invalid run ID")
    for key, field in (("run_id", "run_id"), ("stack_id", "foundation_id")):
        need(row.get(field) == {"S": c[key]}, "foreign registry " + field)
    if "managed_data_id" in c:
        data_id = stack_arn(c, "managed-data", c["managed_data_id"])
        need(row.get("managed_data_id") == {"S": data_id}, "managed-data ARN differs from registry")
        result["managed_data_id"] = data_id
    if c["session"] == R3_CAMPAIGN[0]:
        validate_identity(c)
        result["control_id"] = stack_arn(c, "control", c.get("control_id"))
        result["timer_id"] = stack_arn(c, "timer", c.get("timer_id"))
        result["bundle_version"] = version(c.get("bundle_version"))
    return result


def registration(sdk, c):
    row = sdk.client("dynamodb").get_item(TableName="drill-control-" + c["session"],
        Key={"session_id": {"S": c["session"]}}, ConsistentRead=True)["Item"]
    need(row.get("approval") == {"S": c["approval"]} and row.get("account") == {"S": c["account"]}
         and row.get("start_epoch") == {"N": str(c["start_epoch"])}, "unexpected durable campaign")
    if is_fresh(c):
        need(row.get("session_id") == {"S": c["session"]} and row.get("run_id") == {"S": c["run_id"]}
             and row.get("foundation_id") == {"S": c["stack_id"]}, "foreign fresh campaign registration")
    return row


def provision_contract(sdk, c, out, row):
    binding = installed_contract(c, row)
    need(row.get("state") == {"S": "armed"}, "provision requires an armed campaign")
    intent = row.get("managed_data_intent", {"BOOL": False})
    need(type(intent.get("BOOL")) is bool, "invalid managed-data intent")
    if not intent["BOOL"]:
        # children_admitted is shared with bootstrap. Only data-specific fields
        # distinguish a partial data admission from the supported data-later path.
        need(not {"managed_data_id", "managed_data_template_sha256", "managed_data_repair"}.intersection(row),
             "managed-data registration without admission intent")
        return binding

    sid = stack_arn(c, "managed-data", row.get("managed_data_id", {}).get("S"))
    if "managed_data_repair" in row:
        repair = row["managed_data_repair"].get("M", {})
        need(repair.get("phase") == {"S": "bound"}, "managed-data repair pending or malformed")
        old = stack_arn(c, "managed-data", repair.get("old_id", {}).get("S"))
        new_sha = repair.get("new_sha", {}).get("S")
        need(old != sid and repair.get("new_id") == {"S": sid}
             and repair.get("foundation_id") == {"S": c["stack_id"]}
             and isinstance(new_sha, str) and re.fullmatch(SHA, new_sha)
             and row.get("managed_data_template_sha256") == {"S": new_sha},
             "managed-data repair binding differs from registration")

    check_data_stack(sdk, c, out, sid, {"CREATE_COMPLETE"})
    binding["managed_data_id"] = sid
    return binding


def check_data_stack(sdk, c, out, sid, states):
    st = owned(sdk.client("cloudformation"), sid, c, "managed-data")
    need(st["StackId"] == sid and st["StackName"] == "drill-managed-data-" + c["session"],
         "managed-data stack identity differs from registration")
    need(st["StackStatus"] in states,
         f"registered managed-data stack {sid} has status {st['StackStatus']}, expected {sorted(states)}")
    # owned() checks each required tag value. Require the exact campaign tag set.
    need(len(st["Tags"]) == len(owned_tags(c, "managed-data")), "unexpected managed-data tags")
    expected = {k: out[k] for k in ("VpcId", "WorkloadSubnetAId", "WorkloadSubnetBId", "MskSubnetCId",
                                     "RunnerSecurityGroupId", "RunnerRoleArn", "KmsKeyArn")}
    expected.update(FoundationStackId=c["stack_id"], SessionId=c["session"], ApprovalId=c["approval"],
                    ExpectedAccountId=c["account"], RunId=c["run_id"])
    params = st["Parameters"]
    need(len(params) == len(expected) and {p["ParameterKey"]: p["ParameterValue"] for p in params} == expected,
         "managed-data parameters differ from campaign or verified foundation")


def recheck_provision(sdk, c, out, binding):
    current = provision_contract(sdk, c, out, registration(sdk, c))
    need(current == binding, "managed-data admission changed during provision")


def parameters(c, out):
    return {"SessionId": c["session"], "ApprovalId": c["approval"], "ExpectedAccountId": c["account"],
            "CoordinatorBucket": c["bucket"], "RunnerInstanceId": out["RunnerInstanceId"], "RunnerRoleName": out["RunnerRoleName"]}


def prepare(c, out):
    return {"StackName": "drill-bootstrap-" + c["session"], "TemplateBody": TEMPLATE.read_text(),
            "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in parameters(c, out).items()],
            "Tags": [{"Key": k, "Value": v} for k, v in owned_tags(c, "bootstrap").items()],
            "Capabilities": ["CAPABILITY_NAMED_IAM"], "OnFailure": "ROLLBACK",
            "ClientRequestToken": f"bootstrap-{c['session']}-{c['start_epoch']}"}


def runner_instance(sdk, c, states):
    cf = sdk.client("cloudformation")
    st = owned(cf, stack_arn(c, "foundation", c["stack_id"]), c, "foundation")
    out = {p["OutputKey"]: p["OutputValue"] for p in st["Outputs"]}
    need(st["StackId"] == c["stack_id"] and st["StackStatus"] == "CREATE_COMPLETE"
         and (out["SessionId"], out["ApprovalId"], out["ExpectedAccountId"], out["FoundationStackId"]) ==
         (c["session"], c["approval"], c["account"], c["stack_id"]), "foreign foundation outputs")
    found = {}
    for page in cf.get_paginator("list_stack_resources").paginate(StackName=c["stack_id"]):
        found.update({r["LogicalResourceId"]: r["PhysicalResourceId"] for r in page["StackResourceSummaries"]})
    node = out["RunnerInstanceId"]
    need(node == found["RunnerInstance"] and re.fullmatch(r"i-[a-f0-9]{17}", node)
         and found["RunnerRole"] == out["RunnerRoleName"] and out["RunnerRoleArn"] ==
         f"arn:aws:iam::{c['account']}:role/{out['RunnerRoleName']}", "unexpected runner or role")
    reservation, = sdk.client("ec2").describe_instances(InstanceIds=[node])["Reservations"]
    host, = reservation["Instances"]
    profile_arn = f"arn:aws:iam::{c['account']}:instance-profile/{found['RunnerProfile']}"
    need(reservation["OwnerId"] == c["account"] and host["InstanceId"] == node and host["State"]["Name"] in states
         and host["VpcId"] == out["VpcId"] and host["SubnetId"] == out["WorkloadSubnetAId"]
         and {g["GroupId"] for g in host["SecurityGroups"]} == {out["RunnerSecurityGroupId"]}
         and host["IamInstanceProfile"]["Arn"] == profile_arn and host["MetadataOptions"]["HttpTokens"] == "required"
         and not host.get("PublicIpAddress") and host["PrivateIpAddress"] + "/32" == out["RunnerPrivateCidr"],
         "unexpected runner network or instance profile")
    return out, host


def ssm_online(sdk, node, since=0):
    infos = sdk.client("ssm").describe_instance_information(Filters=[{"Key": "InstanceIds", "Values": [node]}])["InstanceInformationList"]
    if not infos:
        return False
    info, = infos
    need(info["InstanceId"] == node and info["PlatformType"] == "Linux"
         and tuple(int(i) for i in info["AgentVersion"].split(".")) >= (3, 3, 2746, 0),
         "Linux SSM agent with ENV_VAR support required")
    return info["PingStatus"] == "Online" and (not since or info["LastPingDateTime"].timestamp() >= since)


def runner(sdk, c):
    out, _ = runner_instance(sdk, c, {"running"})
    need(ssm_online(sdk, out["RunnerInstanceId"]), "runner is offline")
    return out


def document(sdk, c, out, row):
    cf, ssm = sdk.client("cloudformation"), sdk.client("ssm")
    name = "drill-bootstrap-" + c["session"]
    sid = stack_arn(c, "bootstrap", c["bootstrap_id"])
    need(row.get("bootstrap_id") == {"S": sid}, "bootstrap ID differs from registration")
    st = owned(cf, sid, c, "bootstrap")
    params = parameters(c, out)
    need(st["StackStatus"] == "CREATE_COMPLETE" and st["StackId"] == sid and st["StackName"] == name
         and {p["ParameterKey"]: p["ParameterValue"] for p in st["Parameters"]} == params,
         "bootstrap stack target differs from runner")
    original = cf.get_template(StackName=sid, TemplateStage="Original")["TemplateBody"]
    raw = TEMPLATE.read_text()
    need(isinstance(original, str) and original.strip() == raw.strip(), "unexpected bootstrap template")
    need(row.get("bootstrap_template_sha256") == {"S": hashlib.sha256(raw.encode()).hexdigest()},
         "bootstrap template digest differs from registry")
    resource = cf.describe_stack_resource(StackName=sid, LogicalResourceId="BootstrapDocument")["StackResourceDetail"]
    need(resource["PhysicalResourceId"] == name and resource["ResourceType"] == "AWS::SSM::Document", "foreign command document")
    expected = yaml.load(raw, Loader=yaml.BaseLoader)["Resources"]["BootstrapDocument"]["Properties"]["Content"]
    command = expected["mainSteps"][0]["inputs"]["runCommand"]
    command[0] = re.sub(r'\$\{([A-Za-z]+)\}', lambda m: params[m[1]], command[0])
    meta = ssm.describe_document(Name=name, DocumentVersion="1")["Document"]
    need(meta["Owner"] == c["account"] and meta["Status"] == "Active" and meta["DocumentType"] == "Command"
         and meta["DocumentVersion"] == meta["DefaultVersion"] == meta["LatestVersion"] == "1"
         and meta["HashType"] == "Sha256" and re.fullmatch(SHA, meta["Hash"]), "unverified SSM document version")
    doc = ssm.get_document(Name=name, DocumentVersion="1", DocumentFormat="JSON")
    need(doc["Name"] == name and doc["DocumentVersion"] == "1" and json.loads(doc["Content"]) == expected,
         "installed SSM content differs from packaged document")
    return name, meta["Hash"]


def bucket(s3, c):
    params = {"Bucket": c["bucket"], "ExpectedBucketOwner": c["account"]}
    need(s3.get_bucket_versioning(**params).get("Status") == "Enabled", "coordinator bucket must be versioned")
    public = s3.get_public_access_block(**params)["PublicAccessBlockConfiguration"]
    need(all(public.get(k) is True for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")),
         "coordinator public access block incomplete")
    return params


def upload(s3, c, kind, stream):
    loc = bucket(s3, c)
    hashed = hashlib.file_digest(stream, "sha256")
    stream.seek(0)
    sha = hashed.hexdigest()
    key = f"runs/{c['session']}/bootstrap/{kind}/{sha}." + {"bundle": "tgz", "request": "json"}[kind]
    checksum = base64.b64encode(hashed.digest()).decode("ascii")
    try:
        response = s3.put_object(**loc, Key=key, Body=stream, IfNoneMatch="*", ChecksumSHA256=checksum,
                                 ServerSideEncryption="AES256")
        version(response.get("VersionId"))
    except ClientError as exc:
        if exc.response["Error"]["Code"] not in ("PreconditionFailed", "412"):
            raise
        response = s3.head_object(**loc, Key=key, ChecksumMode="ENABLED")
    need(response.get("ChecksumSHA256") == checksum, "stored object checksum mismatch")
    return {"Kind": [kind], "Version": [version(response.get("VersionId"))], "Digest": [sha]}


def send(sdk, document_name, document_hash, node, params, *, token):
    ssm = sdk.client("ssm", config=Config(retries={"total_max_attempts": 1}))
    reply = ssm.send_command(DocumentName=document_name, DocumentVersion="1", DocumentHashType="Sha256",
                             DocumentHash=document_hash, InstanceIds=[node], Parameters=params, Comment=token,
                             TimeoutSeconds=60, MaxConcurrency="1", MaxErrors="0", CloudWatchOutputConfig={"CloudWatchOutputEnabled": False})
    return reply["Command"]["CommandId"]


def fresh_generation(c, row):
    # Receipt and row agreeing on an ARN is insufficient if both were copied from R1.
    if c["session"] in (R2_CAMPAIGN[0], R3_CAMPAIGN[0]):
        for key, component in (("stack_id", "foundation"), ("control_id", "control"), ("timer_id", "timer"),
                               ("bootstrap_id", "bootstrap"), ("managed_data_id", "managed-data"),
                               ("application_policy_id", "app-iam")):
            stack_arn(c, component, c.get(key))
    need(is_fresh(c) and not set(FRESH_ABSENT).intersection(row),
         "fresh campaign contains a foreign run, repair, fence or cleanup marker")
    need(all(row.get(k) == {"BOOL": True} for k in COMPONENT_INTENTS)
         and "bundle_version" in c and row.get("bundle_version") == {"S": c["bundle_version"]}
         and all(k in c and row.get(k) == {"S": c[k]} for k in ("bootstrap_id", "managed_data_id", "application_policy_id")),
         "fresh runner requires all bound components")


def fresh_application(c, row, node, doc, doc_hash):
    need(row.get("application_intent") == row.get("runner_provisioned") == {"BOOL": True}
         and row.get("checkout_sha256") == {"S": c["checkout_sha256"]} and "application_steps" in row,
         "fresh runner awaits verified application admission")
    journal = TypeDeserializer().deserialize(row["application_steps"])
    binding = journal["binding"]
    history = binding["history"]
    need(binding.get("mode") == "fresh" and binding["stack_id"] == c["stack_id"]
         and all(binding[k] == c[k] for k in ("bootstrap_id", "managed_data_id", "application_policy_id", "control_id", "timer_id")),
         "fresh application component generations changed")
    need(binding["registry"] == {k: row[k]["S"] for k in FRESH_PINS}, "fresh control or template pins changed")
    expected = dict(session_id=c["session"], run_id=c["run_id"], foundation_id=c["stack_id"],
                    bootstrap_id=c["bootstrap_id"], runner_id=node, checkout_sha256=c["checkout_sha256"],
                    document_name=doc, document_version="1", document_sha256=doc_hash)
    need(expected.items() <= history.items(), "fresh runner or document differs from install and probe")
    need(history["history_sha256"] == canonical_sha({k: v for k, v in history.items() if k != "history_sha256"})
         and all(re.fullmatch(UUID, history[k]) and row.get(field) == {"S": history[k]}
                 for k, field in (("install_command_id", BOOTSTRAP_COMMANDS["provision"]),
                                  ("probe_command_id", BOOTSTRAP_COMMANDS["probe"])))
         and history["install_command_id"] != history["probe_command_id"], "incomplete fresh command history")
    contract = json.dumps(installed_contract(c, row), sort_keys=True).encode()
    need(binding["installed_contract_sha256"] == hashlib.sha256(contract).hexdigest(),
         "fresh application contract differs from installation")
    return journal


def canonical_sha(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()).hexdigest()


def fresh_completed(c, binding, stages):
    required = APP - {"app-teardown"}
    need(set(stages) == required and all(e["phase"] == "completed" and e["status"] == "Success"
         and re.fullmatch(UUID, e["command_id"]) for e in stages.values()), "fresh workload awaits completed application")
    commands = {k: e["command_id"] for k, e in stages.items()}
    need(len(set(commands.values())) == len(commands), "duplicate application commands")
    done = {k: c[k] for k in ("account", "session", "approval", "run_id", "stack_id", "bootstrap_id",
                              "managed_data_id", "application_policy_id")}
    return dict(done, status="completed", mode="fresh", binding_sha256=canonical_sha(binding),
                checkout_sha256=binding["history"]["checkout_sha256"], runner_id=binding["history"]["runner_id"],
                installed_contract_sha256=binding["installed_contract_sha256"], plan_sha256=stages["app-plan"]["plan_sha256"],
                outputs_version=version(stages["app-deploy"]["outputs_version"]), commands=commands)


def recheck_fresh_runner(sdk, c, row, node):
    binding = row["application_steps"]["M"]["binding"]["M"]
    out, host = runner_instance(sdk, c, {"running"})
    roots = [m.get("Ebs", {}) for m in host["BlockDeviceMappings"] if m["DeviceName"] == host["RootDeviceName"]]
    need(out["RunnerInstanceId"] == node and binding.get("vpc_id") == {"S": out["VpcId"]}
         and len(roots) == 1 and roots[0].get("Status") == "attached"
         and binding.get("root_volume_id") == {"S": roots[0]["VolumeId"]}, "fresh runner root or network changed")


def fresh_claim(c, row, journal, action, digest, token, options):
    attempt_key(token)
    if action in APP:
        entry = journal["stages"].get(action, {})
        need(entry.get("phase") == "dispatching" and entry.get("attempt_token") == token
             and entry.get("request_sha256") == digest, "request differs from journaled application stage")
        return "application_steps"
    need(action in ("runtime-deploy", "runtime-check", "run-arm"), "unsupported fresh workload dispatch")
    from operator_image import approved_pin
    done = fresh_completed(c, journal["binding"], journal["stages"])
    manifest = approved_pin(c).manifest
    if action == "run-arm":
        field = "workload_run_arm_" + options["arm"]
    else:
        need(options["image_digest"] == manifest, "unapproved workload image")
        field = "workload_" + action.replace("-", "_")
    entry = row.get(field, {}).get("M", {})
    expected = dict(phase="claimed", attempt_token=token, request_sha256=digest, image_digest=manifest,
                    binding_sha256=canonical_sha(done), application_binding_sha256=done["binding_sha256"])
    need(all(entry.get(k) == {"S": v} for k, v in expected.items()), "request differs from journaled workload claim")
    return field


def allow_dispatch(c, row, node, action, *, doc=None, doc_hash=None, digest=None, token=None, options=None):
    need("runner_dispatch" not in row, "another runner dispatch needs reconciliation")
    cleanup = action == "app-teardown"
    need(row.get("state") == {"S": "cleaning" if cleanup else "armed"}, "wrong campaign phase for dispatch")
    if cleanup:
        need(row.get("application_intent") == {"BOOL": True}, "teardown requires application intent")
        return
    if is_fresh(c):
        fresh_generation(c, row)
        if action in ("provision", "probe"):
            if c["session"] in (R2_CAMPAIGN[0], R3_CAMPAIGN[0]):
                need(not any(k.startswith(("runner_attempt_", "workload_", "diagnostic_")) for k in row)
                     and BOOTSTRAP_COMMANDS["probe"] not in row,
                     "fresh bootstrap already bound or contains prior runner work")
            need(not {"application_steps", "runner_provisioned", "application_intent"}.intersection(row),
                 "install and probe must precede application admission")
            need(token is None and BOOTSTRAP_COMMANDS[action] not in row, "bootstrap command already bound or token supplied")
            return
        journal = fresh_application(c, row, node, doc, doc_hash)
        if action == "arm-status":
            fresh_completed(c, journal["binding"], journal["stages"])
            return
        return fresh_claim(c, row, journal, action, digest, token, options)
    if "runner_fence" not in row:
        repair = row.get("managed_data_repair", {}).get("M", {})
        need("post_probe_evidence" not in repair and "post_probe_evidence" not in row,
             "post-probe repair requires a resumed runner fence")
        if action not in ("provision", "probe", "arm-status"):
            need(row.get("application_intent") == {"BOOL":True}, "application admission required")
        return
    fence = row["runner_fence"].get("M", {})
    need(fence.get("phase") == {"S": "resumed"} and fence.get("instance_id") == {"S": node}
         and fence.get("foundation_id") == {"S": c["stack_id"]} and fence.get("checkout_sha256") == {"S": c["checkout_sha256"]},
         "runner fence is active or belongs to another installation")
    for comp in ("bootstrap", "managed_data"):
        sid = row.get(comp+"_id")
        repair = row.get(comp+"_repair", {}).get("M", {})
        need(sid and fence.get(comp+"_id") == sid and repair.get("phase") == {"S":"bound"}
             and repair.get("new_id") == sid and repair.get("foundation_id") == fence["foundation_id"],
             "resumed runner component generation changed")
    proof = row["managed_data_repair"]["M"].get("post_probe_evidence", {}).get("M", {})
    need(all(field in fence and proof.get(field) == fence[field]
             for field in ("install_command_id", "probe_command_id", "history_sha256", "checkout_sha256",
                           "bootstrap_id", "foundation_id", "root_volume_id"))
         and proof.get("runner_id") == {"S": node},
         "resumed fence differs from post-probe evidence")
    need(row.get("runner_provisioned") == {"BOOL":True} and row.get("application_intent") == {"BOOL":True}
         and row.get("checkout_sha256") == fence["checkout_sha256"], "resumed runner awaits journaled application admission")
    need(action != "provision", "resumed runner already has its verified installation")


def dispatch_cas(sdk, c, row, prior, new, *, attempt=None, claim_field=None):
    # Stop claims runner_fence only with runner_dispatch absent. Both sides compare
    # the entire observed fence so a stale process cannot send through a stop.
    fields = ("account", "approval", "state", "start_epoch", "run_id", "foundation_id", "bootstrap_id",
              "managed_data_id", "managed_data_repair", "bootstrap_repair", "application_intent", "runner_provisioned",
              "checkout_sha256", "runner_fence", "post_probe_evidence")
    if is_fresh(c):
        fields = tuple(dict.fromkeys((*fields, "application_steps", "application_policy_id",
                                     *COMPONENT_INTENTS, *FRESH_ABSENT, *FRESH_PINS, *BOOTSTRAP_COMMANDS.values())))
    if claim_field and claim_field not in fields:
        fields += (claim_field,)
    names, values, tests = {"#d": "runner_dispatch"}, {}, []
    for i, field in enumerate(fields if new is not None or prior is None or claim_field else ()):
        key, val = f"#f{i}", f":v{i}"
        names[key] = field
        if field in row:
            values[val] = row[field]
            tests.append(key+"="+val)
        else:
            tests.append("attribute_not_exists("+key+")")
    if prior is None:
        tests.append("attribute_not_exists(#d)")
    else:
        values[":prior"] = prior
        tests.append("#d=:prior")
    update = "REMOVE #d"
    if new is not None:
        update = "SET #d=:new"
        values[":new"] = new
    if attempt:
        key, before, after = attempt
        names["#attempt"] = key
        if before is None:
            tests.append("attribute_not_exists(#attempt)")
        else:
            tests.append("#attempt=:previous")
            values[":previous"] = before
        values[":witness"] = after
        update = ("SET #attempt=:witness REMOVE #d" if new is None
                  else "SET #d=:new, #attempt=:witness")
    sdk.client("dynamodb").update_item(TableName="drill-control-"+c["session"],
        Key={"session_id":{"S":c["session"]}}, UpdateExpression=update, ConditionExpression=" AND ".join(tests),
        ExpressionAttributeNames=names, ExpressionAttributeValues=values)


def attempt_key(token):
    need(isinstance(token, str) and re.fullmatch("[a-f0-9]{32}", token), "expected a 32-character lowercase attempt token")
    return "runner_attempt_"+token


def witness(c, row, node, action, sha, token, phase):
    for field, contract_field in (("foundation_id", "stack_id"), ("bootstrap_id", "bootstrap_id"), ("run_id", "run_id")):
        need(row.get(field) == {"S": c[contract_field]}, "attempt belongs to another " + field)
    if "managed_data_id" in c:
        need(row.get("managed_data_id") == {"S": c["managed_data_id"]}, "attempt data generation changed")
    values = dict(attempt_token=token, action=action, request_sha256=sha, runner_id=node, foundation_id=c["stack_id"],
                  bootstrap_id=c["bootstrap_id"], checkout_sha256=c["checkout_sha256"], phase=phase)
    if "managed_data_id" in row:
        values["managed_data_id"] = stack_arn(c, "managed-data", row["managed_data_id"]["S"])
    return {"M": {k:{"S":v} for k,v in values.items()}}


def change_phase(record, phase, **fields):
    return {"M":{**record["M"], "phase":{"S":phase}, **{k:{"S":v} for k,v in fields.items()}}}


def abort_receipt(record):
    return {"status":"not-sent", **{k:record["M"][k]["S"] for k in ("action","request_sha256","runner_id","attempt_token")}}


class NotSent(Exception):
    def __init__(self, record):
        self.receipt = abort_receipt(record)
        super().__init__("attempt was durably revoked before send")


def cancel_staging(sdk, c, row, node, action, digest, token, *, doc, doc_hash, options):
    key = attempt_key(token)
    base = witness(c, row, node, action, digest, token, "staging")
    aborted = change_phase(base, "not-sent")
    prior = row.get(key)
    if prior == aborted:
        return abort_receipt(aborted)
    need(prior in (None, base), "attempt already promoted or differently bound")
    claim_field = None
    if is_fresh(c) and action != "app-teardown":
        fresh_generation(c, row)
        journal = fresh_application(c, row, node, doc, doc_hash)
        claim_field = fresh_claim(c, row, journal, action, digest, token, options)
    lease = row.get("runner_dispatch")
    if prior is None:
        need(lease is None, "another dispatch is reserved")
    else:
        need(lease and lease["M"].get("phase") == {"S":"staging"} and lease["M"].get("attempt_token") == {"S":token}
             and lease["M"].get("digest") == {"S":digest} and lease["M"].get("instance_id") == {"S":node}
             and lease["M"].get("action") == {"S":action}, "staging reservation does not match attempt")
    # A tombstone for an unused token prevents a late original submitter from acquiring it.
    dispatch_cas(sdk, c, row, lease, None, attempt=(key, prior, aborted), claim_field=claim_field)
    return abort_receipt(aborted)


def bootstrap_acceptance(c, action, command_id):
    if is_fresh(c) and action in BOOTSTRAP_COMMANDS:
        return BOOTSTRAP_COMMANDS[action], None, {"S": command_id}


def dispatch(sdk, c, out, doc, doc_hash, action, kind, stream, binding, *, attempt_token=None, options=None):
    node = out["RunnerInstanceId"]
    row = registration(sdk, c)
    key = attempt_key(attempt_token) if attempt_token is not None else None
    sha = None
    if key:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
        stream.seek(0)
    claim_field = allow_dispatch(c, row, node, action, doc=doc, doc_hash=doc_hash, digest=sha,
                                 token=attempt_token, options=options)
    if is_fresh(c) and action == "probe":
        install_id = row.get(BOOTSTRAP_COMMANDS["provision"], {}).get("S", "")
        need(re.fullmatch(UUID, install_id), "fresh probe requires an accepted provision")
        install = inspect(sdk, c, install_id, doc, node, wait=False, until=time.time()+60)
        need(install == dict(command_id=install_id, runner_id=node, status="Success", action="provision",
                             checkout_sha256=c["checkout_sha256"]), "fresh probe requires successful provision")
    if kind == "bundle":
        need(provision_contract(sdk, c, out, row) == binding, "data admission changed before bundle upload")
    token = "rd-dispatch-" + (attempt_token if key else uuid4().hex)
    base = {"token": {"S":token}, "instance_id":{"S":node}, "document":{"S":doc}, "action":{"S":action}}
    allocated = promoting = None
    if key:
        allocated = witness(c, row, node, action, sha, attempt_token, "staging")
        promoting = change_phase(allocated,"sending")
        base.update(attempt_token={"S":attempt_token}, digest={"S":sha})
    staging = {"M":{**base, "phase":{"S":"staging"}}}
    dispatch_cas(sdk, c, row, None, staging, attempt=(key, None, allocated) if key else None, claim_field=claim_field)
    try:
        params = upload(sdk.client("s3"), c, kind, stream)
        if action not in ("arm-status", "app-teardown"):
            verify_cloud_timer(c, sdk)
        if kind == "bundle":
            recheck_provision(sdk, c, out, binding)
        if is_fresh(c) and action not in ("provision", "probe", "app-teardown"):
            recheck_fresh_runner(sdk, c, row, node)
        if (row.get("runner_fence") or is_fresh(c)) and (
                action == "run-arm" or action.startswith(("runtime-", "workload-"))):
            provision_contract(sdk, c, out, row)
        sending = {"M":{**base, "phase":{"S":"sending"}, "kind":{"S":kind},
                        "digest":{"S":params["Digest"][0]}, "version":{"S":params["Version"][0]}}}
        if key:
            need(sending["M"]["digest"] == allocated["M"]["request_sha256"], "staged payload changed")
        dispatch_cas(sdk, c, row, staging, sending, attempt=(key, allocated, promoting) if key else None, claim_field=claim_field)
    except Exception:
        # Even if the promotion response was lost, only a successful conditional
        # revocation of the exact staging state can produce the positive receipt.
        if key:
            aborted = change_phase(allocated, "not-sent")
            dispatch_cas(sdk, c, row, staging, None, attempt=(key, allocated, aborted))
            raise NotSent(aborted) from None
        dispatch_cas(sdk, c, row, staging, None)
        raise
    command_id = send(sdk, doc, doc_hash, node, params, token=token)
    need(re.fullmatch(UUID, command_id), "SSM acceptance ambiguous")
    print(json.dumps({"command_id": command_id, "runner_id": node}), file=sys.stderr, flush=True)
    accepted = bootstrap_acceptance(c, action, command_id)
    if key:
        accepted = (key, promoting, change_phase(promoting,"sent",command_id=command_id))
    dispatch_cas(sdk, c, row, sending, None, attempt=accepted)
    return command_id


def reconcile_dispatch(sdk, c, row, node, doc, command_id):
    need(re.fullmatch(UUID, command_id), "invalid command ID")
    current = row["runner_dispatch"]
    rec = current["M"]
    need(rec["phase"] == {"S":"sending"} and rec["instance_id"] == {"S":node}
         and rec["document"] == {"S":doc}, "wrong dispatch reservation")
    cmd, = sdk.client("ssm").list_commands(CommandId=command_id)["Commands"]
    expected = {key:[rec[key.lower()]["S"]] for key in ("Kind","Version","Digest")}
    need(cmd["CommandId"] == command_id and cmd["Comment"] == rec["token"]["S"]
         and cmd["InstanceIds"] == [node] and not cmd.get("Targets") and cmd["DocumentName"] == doc
         and cmd["DocumentVersion"] == "1" and cmd["Parameters"] == expected, "command differs from reserved dispatch")
    accepted = bootstrap_acceptance(c, rec["action"]["S"], command_id)
    if "attempt_token" in rec:
        token = rec["attempt_token"]["S"]
        key = attempt_key(token)
        previous = row[key]
        installation = {**c, "checkout_sha256": c.get("checkout_sha256") or row["checkout_sha256"]["S"]}
        expected_witness = witness(installation, row, node, rec["action"]["S"], rec["digest"]["S"], token, "sending")
        need(rec["token"] == {"S": "rd-dispatch-" + token} and previous == expected_witness,
             "command differs from journaled attempt")
        accepted = (key, previous, change_phase(previous,"sent",command_id=command_id))
    dispatch_cas(sdk, c, row, current, None, attempt=accepted)
    return {"command_id": command_id, "runner_id": node, "status": "dispatch-reconciled"}


def expected_action(s3, c, params):
    need(set(params) == {"Kind", "Version", "Digest"} and all(isinstance(v, list) and len(v) == 1 for v in params.values()),
         "unexpected SSM parameter envelope")
    kind, vid, sha = (params[k][0] for k in ("Kind", "Version", "Digest"))
    version(vid)
    need(re.fullmatch(SHA, sha) and kind in ("bundle", "request"), "invalid pinned command")
    if kind == "bundle":
        return {"action": "provision"}
    obj = s3.get_object(Bucket=c["bucket"], ExpectedBucketOwner=c["account"], VersionId=vid,
                        Key=f"runs/{c['session']}/bootstrap/request/{sha}.json")
    with obj["Body"] as stream:
        raw = stream.read(8193)
    need(obj["VersionId"] == vid and len(raw) == obj["ContentLength"] <= 8192
         and hashlib.sha256(raw).hexdigest() == sha, "request version or digest mismatch")
    value = json.loads(raw)
    need(re.fullmatch(SHA, value["checkout_sha256"]), "invalid checkout in request")
    return check_request({"checkout_sha256": value["checkout_sha256"], **c}, value)


def extract_output(c, req, result, node):
    action = req["action"]
    raw = result["StandardOutputContent"]
    # A failure before dispatch may have no structured child diagnostic.
    if result["Status"] != "Success":
        failure = {"action": action}
        try:
            row = json.loads(raw.strip().splitlines()[-1])
        except (ValueError, IndexError):
            return failure
        if isinstance(row, dict) and row.get("status") == "failed" and row.get("action") == action:
            if type(row.get("exit_code")) is int and -127 <= row["exit_code"] <= 255:
                failure["exit_code"] = row["exit_code"]
            if row.get("error_code") in ERROR_CODES:
                failure["error_code"] = row["error_code"]
        return failure
    row = json.loads(raw.strip().splitlines()[-1])
    summary = {"action": action}
    if action == "provision" or action == "probe":
        need(row.get("runner_id") == node and re.fullmatch(SHA, row["checkout_sha256"])
             and row["checkout_sha256"] == c.get("checkout_sha256", row["checkout_sha256"]), "invalid checkout receipt")
        summary["checkout_sha256"] = row["checkout_sha256"]
    if action == "provision":
        need(row.get("status") == "provisioned", "missing install receipt")
        return summary
    need(row.get("status") == "completed" and row.get("action") == action, "wrong action result")
    if action == "app-plan":
        need(re.fullmatch(SHA, row["plan_sha256"]), "missing plan digest")
        summary["plan_sha256"] = row["plan_sha256"]
    if action == "app-teardown":
        summary["application_receipt_version"] = version(row["application_receipt_version"])
    if action in ("arm-status", "run-arm"):
        from experiment.evidence_export import validate_progress, validate_summary
        field, project = ("progress", validate_progress) if action == "arm-status" else ("summary", validate_summary)
        need(len(json.dumps(row[field]).encode()) <= 12288, "oversize arm evidence")
        summary[field] = project(c, req["options"]["arm"], row[field])
    return summary


def inspect(sdk, c, command_id, name, node, *, wait, until):
    ssm = sdk.client("ssm")
    need(re.fullmatch(UUID, command_id), "invalid SSM command ID")
    while time.time() < until:
        rows = ssm.list_commands(CommandId=command_id)["Commands"]
        if rows:
            row, = rows
            need(row["CommandId"] == command_id and row["DocumentName"] == name and row["DocumentVersion"] == "1"
                 and row["InstanceIds"] == [node] and not row.get("Targets"), "command belongs to a different target")
            try:
                result = ssm.get_command_invocation(CommandId=command_id, InstanceId=node)
            except ssm.exceptions.InvocationDoesNotExist:
                result = None
            if result:
                need(result["DocumentName"] == name and result["InstanceId"] == node and result["CommandId"] == command_id
                     and result["DocumentVersion"] == "1", "invocation identity mismatch")
                status = result["Status"]
                summary = {"command_id": command_id, "status": status, "runner_id": node}
                if status not in ("Pending", "InProgress", "Delayed", "Cancelling"):
                    req = expected_action(sdk.client("s3"), c, row["Parameters"])
                    return {**summary, **extract_output(c, req, result, node)}
                if not wait:
                    return summary
        if not wait:
            return {"command_id": command_id, "status": "awaiting-invocation"}
        time.sleep(min(2, max(0, until - time.time())))
    raise TimeoutError("reconcile SSM command " + command_id)


def main(args):
    c = read_receipt(args.contract) if args.verb == "prepare" else read_runner_contract(args.contract)
    if c["session"] == R3_CAMPAIGN[0]:
        validate_identity(c)
    if is_fresh(c) and c["session"] == R2_CAMPAIGN[0]:
        need(c["start_epoch"] == R2_START_EPOCH and c["approval"] != R1_APPROVAL,
             "R2 requires a new approval and the original funded window")
    sdk = boto3.Session(profile_name=args.profile, region_name=REGION)
    need(sdk.client("sts").get_caller_identity()["Account"] == c["account"], "operator account mismatch")
    observing = args.verb in ("status", "wait", "reconcile-dispatch")
    cleanup = args.verb == "run" and args.action == "app-teardown"
    arm_status = args.verb == "run" and args.action == "arm-status"
    if not observing and not cleanup and not arm_status:
        verify_cloud_timer(c, sdk)
    out = runner_instance(sdk, c, {"running","pending","stopping","stopped"})[0] if observing else runner(sdk, c)
    if args.verb == "prepare":
        return prepare(c, out)
    row = registration(sdk, c)
    doc, doc_hash = document(sdk, c, out, row)
    node = out["RunnerInstanceId"]
    cutoff, hard_end = deadlines(c["start_epoch"])
    if args.verb == "reconcile-dispatch":
        return reconcile_dispatch(sdk, c, row, node, doc, args.command_id)
    if observing:
        return inspect(sdk, c, args.command_id, doc, node, wait=args.verb == "wait", until=max(time.time()+2, hard_end))
    if cleanup:
        need(row.get("state") == {"S": "cleaning"}, "teardown requires cleaning state")
    if args.checkout_sha256:
        need("checkout_sha256" not in c or c["checkout_sha256"] == args.checkout_sha256, "conflicting checkout approval")
        c["checkout_sha256"] = args.checkout_sha256
    action_name = "provision" if args.verb == "provision" else args.action
    if args.verb == "provision":
        allow_dispatch(c, row, node, action_name)
        binding = provision_contract(sdk, c, out, row)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/"source.tgz"
            make_bundle(ROOT, binding, path)
            with path.open("rb") as stream:
                command_id = dispatch(sdk, c, out, doc, doc_hash, action_name, "bundle", stream, binding)
    else:
        binding = installed_contract(c, row)
        need(args.run_id is None or args.run_id == c["run_id"], "unexpected run-id")
        opt = {k: getattr(args, k) for k in ("plan_sha256", "image_digest", "arm", "seconds", "analysis_uid")}
        action = request(binding, args.action, **opt)
        data = json.dumps(action, sort_keys=True, separators=(",", ":")).encode()
        if args.verb == "cancel-staging":
            return cancel_staging(sdk, c, row, node, action_name, hashlib.sha256(data).hexdigest(), args.attempt_token,
                                  doc=doc, doc_hash=doc_hash, options=action["options"])
        command_id = dispatch(sdk, c, out, doc, doc_hash, action_name, "request", io.BytesIO(data), binding,
                              attempt_token=args.attempt_token, options=action["options"])
    if args.asynchronous:
        return {"command_id": command_id, "runner_id": node, "status": "submitted"}
    return inspect(sdk, c, command_id, doc, node, wait=True, until=max(time.time()+60, hard_end) if cleanup or arm_status else cutoff)


def token_arg(value):
    if not re.fullmatch("[a-f0-9]{32}", value):
        raise argparse.ArgumentTypeError("expected UUID hex without hyphens")
    return value


def parser():
    root = argparse.ArgumentParser(description=__doc__)
    subs = root.add_subparsers(dest="verb", required=True)
    for verb in ("prepare", "provision", "run", "status", "wait", "reconcile-dispatch", "cancel-staging"):
        sub = subs.add_parser(verb)
        sub.add_argument("--contract", required=True, type=Path)
        sub.add_argument("--profile", default="recovery-example")
        if verb != "prepare":
            sub.add_argument("--output", type=Path, help="atomically write a private operator result")
        if verb in ("provision", "run", "cancel-staging"):
            sub.add_argument("--async", dest="asynchronous", action="store_true")
            sub.add_argument("--checkout-sha256", help="reviewed application checkout digest if absent from receipt")
        if verb in ("status", "wait", "reconcile-dispatch"):
            sub.add_argument("--command-id", required=True)
        if verb in ("run", "cancel-staging"):
            sub.add_argument("--attempt-token", required=verb=="cancel-staging", type=token_arg)
            sub.add_argument("action", choices=sorted(ACTIONS))
            sub.add_argument("--arm", choices=("baseline", "candidate"))
            for field in ("plan-sha256", "image-digest", "run-id", "analysis-uid"):
                sub.add_argument("--" + field)
            sub.add_argument("--seconds", type=int)
    return root


def cli(argv=None):
    try:
        args = parser().parse_args(argv)
        answer = main(args)
        if answer.get("status") == "not-sent":
            print(json.dumps(answer, sort_keys=True))
            sys.exit(75)
        target = getattr(args, "output", None)
        if "summary" in answer and target is None:
            row = answer["summary"]
            target = args.contract.parent / f"{row['session_id']}-{row['run_id']}-{row['arm']}-summary.json"
        if target is not None:
            need(target.parent.resolve() != ROOT and not target.parent.resolve().is_relative_to(ROOT),
                 "store receipts outside approved checkout")
            need(target.resolve() != args.contract.resolve(), "result path collides with the contract")
            data = (json.dumps(answer, sort_keys=True) + "\n").encode()
            with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as handle:
                pending = Path(handle.name)
                try:
                    handle.write(data)
                    handle.flush()
                    os.fsync(handle.fileno())
                    os.replace(pending, target)
                finally:
                    pending.unlink(missing_ok=True)
        print(json.dumps(answer, sort_keys=True))
        if answer.get("status") in ("Cancelled", "Failed", "TimedOut", "Undeliverable", "Terminated"):
            sys.exit(1)
    except NotSent as exc:
        print(json.dumps(exc.receipt, sort_keys=True))
        sys.exit(75)
    except ClientError as exc:
        sys.exit("transport stopped at " + exc.operation_name + " (" + exc.response["Error"]["Code"] + ")")


if __name__ == "__main__":
    os.umask(0o077)
    cli()
