#!/usr/bin/env python3
"""Rotate the source of the existing armed cleanup route before application admission."""
import argparse
import ast
import base64
from contextlib import closing
from copy import deepcopy
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
import zipfile

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
from budget import deadlines
from campaign import cleanup_archive, owned, read_receipt, table_for, write_receipt
from control import REGION, expected_schedule
from coordinator import schedule_probe
from coordinator.render_timer import render

UUID = schedule_probe.UUID
KEY = "control/cleanup.zip"
MAX_TIME = 1200
MAX_ARCHIVE = 32 * 1024 * 1024
MANAGED_SHA = "002835519f73fc9d458468e4d89545b66617c6eaef7c87b438b97886873581be"
BLOCKERS = ("application_intent", "runner_provisioned", "runner_intent", "runner_provision_intent")
PROOFS = ("cleanup_smoke", "scheduler_smoke", "scheduler_probe_attempt")
POLICY = "ScopedCleanup3"
READ = {"Effect":"Allow","Action":"cloudformation:DescribeStackEvents","Resource":[
    {"Fn::Sub":"arn:aws:cloudformation:${AWS::Region}:${AWS::AccountId}:stack/drill-"+name+"-${SessionId}/*"}
    for name in ("bootstrap","managed-data")]}


def need(ok, message):
    if not ok:
        raise ValueError(message)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def parsed(body):
    return json.loads(body) if isinstance(body, str) else body


def templates():
    body = render(HERE)
    new = json.loads(body)
    old = deepcopy(new)
    policy = old["Resources"][POLICY]
    need(policy["Type"] == "AWS::IAM::ManagedPolicy" and policy["Properties"]["Roles"] == [{"Ref":"CleanupRole"}],
         "unexpected cleanup policy attachment")
    statements = policy["Properties"]["PolicyDocument"]["Statement"]
    need(statements.count(READ) == 1, "expected only the two session-scoped stack event reads")
    statements.remove(READ)
    return old, new, body


def package():
    raw = cleanup_archive()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:
        need(len(raw) <= MAX_ARCHIVE and len(archive.namelist()) == len(set(archive.namelist())), "invalid cleanup archive")
        root = HERE.parents[2]
        for name in ("coordinator/cleanup.py","coordinator/repair_bootstrap.py","bootstrap/transport.yaml","managed-data/stack.yaml",
                     "coordinator/cleanup-access.yaml","coordinator/buildspec.yml"):
            member = "platform/recovery-drill/"+name
            value = archive.read(member)
            need(value == (root/member).read_bytes(), "archive differs from current "+name)
            if name == "managed-data/stack.yaml":
                need(sha(value) == MANAGED_SHA, "managed-data template differs from approved recreation")
        # The cleanup path imports this helper to verify an externally deleted generation.
        helper = ast.parse(archive.read("platform/recovery-drill/coordinator/repair_bootstrap.py"))
        binding, = [n for n in helper.body if isinstance(n,ast.Assign) and
                    any(isinstance(t,ast.Name) and t.id == "PINS" for t in n.targets)]
        pins = ast.literal_eval(binding.value)
        for component,name in (("bootstrap","bootstrap/transport.yaml"),("managed_data","managed-data/stack.yaml")):
            need(pins[component][0] == name and pins[component][2] ==
                 sha(archive.read("platform/recovery-drill/"+name)), "repair helper/template pin mismatch")
        need(archive.read("buildspec.yml") == (HERE/"buildspec.yml").read_bytes(), "unexpected buildspec")
    return raw


def project_env(c):
    return {"DRILL_ACCOUNT":c["account"],"DRILL_SESSION":c["session"],"DRILL_APPROVAL":c["approval"],
            "DRILL_START":str(c["start_epoch"]),"DRILL_BUCKET":c["bucket"]}


def verify_env(env, values):
    entries = env["environmentVariables"]
    need(len(entries) == len(values) and {v["name"]:v["value"] for v in entries} == values and
         all(v.get("type", "PLAINTEXT") == "PLAINTEXT" for v in entries) and
         env["type"] == "LINUX_CONTAINER" and env["computeType"] == "BUILD_GENERAL1_SMALL"
         and env["image"] == "aws/codebuild/standard:7.0" and not env.get("privilegedMode"), "unexpected CodeBuild environment")


def version(value):
    need(isinstance(value,str) and 0 < len(value) <= 1024 and value != "null", "missing immutable object version")
    return value


class Rotation:
    def __init__(self, sdk, c, now=time.time, sleep=time.sleep):
        self.c, self.now, self.sleep = c, now, sleep
        self.until = min(now()+MAX_TIME, deadlines(c["start_epoch"])[0])
        self.cf, self.s3, self.cb, self.scheduler = (sdk.client(s) for s in ("cloudformation","s3","codebuild","scheduler"))
        self.sdk = sdk
        self.table = table_for(c, sdk)
        self.loc = dict(Bucket=c["bucket"],ExpectedBucketOwner=c["account"])
        self.key = {"session_id":c["session"]}
        self.name = "drill-cleanup-"+c["session"]
        self.old_tpl, self.new_tpl, self.body = templates()

    def time_left(self):
        need(self.c["start_epoch"] <= self.now() < self.until, "rotation time budget expired")

    def pause(self):
        self.time_left()
        self.sleep(min(5, self.until-self.now()))
        self.time_left()

    def row(self):
        self.time_left()
        r = self.table.get_item(Key=self.key, ConsistentRead=True)["Item"]
        c = self.c
        need((r.get("session_id"),r.get("account"),r.get("approval"),r.get("start_epoch"),r.get("run_id"),r.get("state")) ==
             (c["session"],c["account"],c["approval"],c["start_epoch"],c["run_id"],"armed") and
             all(r.get(k,False) is False for k in BLOCKERS), "campaign identity, phase or runner/application intent changed")
        version(r["bundle_version"])
        need(re.fullmatch("[a-f0-9]{64}",r["bundle_sha256"]), "invalid registry bundle hash")
        return r

    def cas(self, before, changes, remove=()):
        # Snapshot only the identity, admission and proof fields this operation depends on.
        fields = ("state","account","approval","start_epoch","run_id","bundle_version","bundle_sha256","cleanup_rotation",
                  *BLOCKERS,*PROOFS,"prior_bundle_version","prior_bundle_sha256","rotation_change_set")
        names, vals, tests = {}, {}, []
        for i,k in enumerate(fields):
            token = "#f"+str(i)
            names[token] = k
            if k in before:
                val = ":v"+str(i)
                vals[val] = before[k]
                tests.append(token+"="+val)
            else:
                tests.append("attribute_not_exists("+token+")")
        updates = []
        for i,(k,v) in enumerate(changes.items()):
            field, val = "#u"+str(i),":u"+str(i)
            names[field], vals[val] = k,v
            updates.append(field+"="+val)
        expression = "SET "+", ".join(updates)
        if remove:
            for i,k in enumerate(remove):
                names["#r"+str(i)] = k
            expression += " REMOVE "+", ".join("#r"+str(i) for i in range(len(remove)))
        self.time_left()
        self.table.update_item(Key=self.key,ConditionExpression=" AND ".join(tests),UpdateExpression=expression,
                               ExpressionAttributeNames=names,ExpressionAttributeValues=vals)

    def stack(self, component):
        c = self.c
        sid = c[component+"_id"]
        name = "drill-"+component+"-"+c["session"]
        prefix = f"arn:aws:cloudformation:{REGION}:{c['account']}:stack/{name}/"
        need(re.fullmatch(re.escape(prefix)+UUID,sid), "unexpected "+component+" stack generation")
        st = owned(self.cf,sid,c,component)
        need(st["StackId"] == sid and st["StackName"] == name, "foreign "+component+" stack")
        return st

    def control(self):
        c = self.c
        need(self.sdk.client("sts").get_caller_identity()["Account"] == c["account"], "foreign operator identity")
        st = self.stack("control")
        out = {v["OutputKey"]:v["OutputValue"] for v in st["Outputs"]}
        need(st["StackStatus"] in ("CREATE_COMPLETE","UPDATE_COMPLETE") and
             (out["StateBucket"],out["Registry"]) == (c["bucket"],"drill-control-"+c["session"]), "foreign control storage")
        need(self.s3.get_bucket_versioning(**self.loc).get("Status") == "Enabled", "unversioned cleanup storage")

    def route(self, row, allowed):
        c = self.c
        params = {"SessionId":c["session"],"ApprovalId":c["approval"],"StartEpoch":str(c["start_epoch"]),
                  "Bucket":c["bucket"],"ExpectedAccount":c["account"],"ScheduleExpression":expected_schedule(c["start_epoch"])}
        st = self.stack("timer")
        values = {p["ParameterKey"]:p["ParameterValue"] for p in st["Parameters"]}
        need(values.pop("BundleVersion") in allowed and params == values, "timer parameters or deadline drift")
        role = schedule_probe.identity(self.sdk,{**c,"bundle_version":row["bundle_version"]},row)
        real = self.scheduler.get_schedule(Name=self.name, GroupName="default")
        project, = self.cb.batch_get_projects(names=[self.name])["projects"]
        active = project["sourceVersion"]
        need(active in allowed and real["Arn"] == schedule_probe.arn(c,self.name) and real["Target"]["RoleArn"] == role and
             real["Target"].get("RetryPolicy") == {"MaximumEventAgeInSeconds":600,"MaximumRetryAttempts":3},
             "deadline target, retry policy or project source changed")
        from boto3.dynamodb.types import TypeSerializer
        from control import check_timer
        typed = {k:TypeSerializer().serialize(v) for k,v in {**row,"bundle_version":active}.items()}
        check_timer(c,real,project,typed,int(self.now()))
        detail = self.cf.describe_stack_resource(StackName=c["timer_id"],LogicalResourceId="CleanupRole")["StackResourceDetail"]
        need(detail["StackId"] == c["timer_id"] and detail["ResourceType"] == "AWS::IAM::Role" and
             detail["LogicalResourceId"] == "CleanupRole" and project["serviceRole"] ==
             f"arn:aws:iam::{c['account']}:role/{detail['PhysicalResourceId']}", "foreign cleanup execution role")
        verify_env(project["environment"],project_env(c))
        need(project["name"] == self.name and project["artifacts"]["type"] == "NO_ARTIFACTS" and
             project["queuedTimeoutInMinutes"] == 5, "unexpected cleanup project")
        return st, project

    def read_version(self, ver, expected):
        rsp = self.s3.get_object(**self.loc,Key=KEY,VersionId=version(ver))
        with closing(rsp["Body"]) as stream:
            need(rsp["VersionId"] == ver and 0 < rsp["ContentLength"] <= MAX_ARCHIVE and
                 sha(stream.read(MAX_ARCHIVE+1)) == expected, "immutable cleanup source digest mismatch")

    def stack_template(self, change=None):
        args = {"StackName":self.c["timer_id"], "TemplateStage":"Original"}
        if change:
            args["ChangeSetName"] = change
        return parsed(self.cf.get_template(**args)["TemplateBody"])

    def resources(self):
        actual = {}
        for page in self.cf.get_paginator("list_stack_resources").paginate(StackName=self.c["timer_id"]):
            self.time_left()
            for item in page["StackResourceSummaries"]:
                name = item["LogicalResourceId"]
                need(name not in actual and name in self.new_tpl["Resources"] and item["ResourceType"] ==
                     self.new_tpl["Resources"][name]["Type"] and item.get("PhysicalResourceId"), "foreign timer resource")
                actual[name] = item["PhysicalResourceId"]
        need(set(actual) == set(self.new_tpl["Resources"]), "incomplete timer resource inventory")
        return actual

    def stage(self, row):
        st, _ = self.route(row,{row["bundle_version"]})
        need(st["StackStatus"] in ("CREATE_COMPLETE","UPDATE_COMPLETE") and self.stack_template() == self.old_tpl,
             "deployed timer differs beyond the exact two component event reads")
        need(self.c["bundle_version"] == row["bundle_version"] and not row.get("prior_bundle_version"),
             "receipt or predecessor differs from original source")
        raw = package()
        checksum = sha(raw)
        old = row["bundle_version"]
        self.read_version(old,row["bundle_sha256"])
        need(checksum != row["bundle_sha256"], "new archive matches previous generation")
        head = self.s3.head_object(**self.loc,Key=KEY)
        nonce = sha((self.c["timer_id"]+"|"+old+"|"+checksum).encode())
        if head["VersionId"] == old:
            self.row()
            obj = self.s3.put_object(**self.loc,Key=KEY,Body=raw,IfMatch=head["ETag"],
                ChecksumSHA256=base64.b64encode(bytes.fromhex(checksum)).decode(),ServerSideEncryption="AES256",
                Metadata={"rotation":nonce})
            ver = version(obj.get("VersionId"))
        else:
            need(head.get("Metadata",{}).get("rotation") == nonce, "unrelated latest cleanup object")
            ver = version(head["VersionId"])
        self.read_version(ver,checksum)
        j = dict(old_version=old,old_sha=row["bundle_sha256"],version=ver,sha256=checksum,
                 template_sha=sha(self.body.encode()),nonce=nonce,timer_id=self.c["timer_id"],control_id=self.c["control_id"],
                 resources=self.resources(),proofs={k:row[k] for k in PROOFS if k in row})
        self.cas(row,{"cleanup_rotation":j})
        return j

    def change_request(self,j):
        return dict(StackName=self.c["timer_id"], ChangeSetName="cleanup-rotation-"+j["nonce"][:32],
            ChangeSetType="UPDATE",TemplateBody=self.body,Capabilities=["CAPABILITY_NAMED_IAM"],
            Parameters=[dict(ParameterKey=name,UsePreviousValue=True) for name in sorted(self.new_tpl["Parameters"])
                        if name != "BundleVersion"]+[dict(ParameterKey="BundleVersion",ParameterValue=j["version"])],
            ClientToken=j["nonce"])

    def describe_change(self, req):
        try:
            return self.cf.describe_change_set(StackName=req["StackName"],ChangeSetName=req["ChangeSetName"])
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ChangeSetNotFound":
                return None
            raise

    def check_change(self, desc, req, j):
        need(desc["StackId"] == self.c["timer_id"] and desc["ChangeSetName"] == req["ChangeSetName"] and
             desc["Status"] == "CREATE_COMPLETE" and not desc.get("NextToken") and
             self.stack_template(desc["ChangeSetId"]) == self.new_tpl, "change set identity or reviewed template mismatch")
        params = {v["ParameterKey"]:v for v in desc["Parameters"]}
        expected = {p["ParameterKey"] for p in req["Parameters"]}
        need(set(params) == expected and params["BundleVersion"].get("ParameterValue") == j["version"],
             "wrong change set source parameter")
        expected_values = {"SessionId":self.c["session"],"ApprovalId":self.c["approval"],"Bucket":self.c["bucket"],
               "ExpectedAccount":self.c["account"],"StartEpoch":str(self.c["start_epoch"]),
               "ScheduleExpression":expected_schedule(self.c["start_epoch"])}
        need(all(p.get("UsePreviousValue") is True or p.get("ParameterValue") == expected_values[k]
                 for k,p in params.items() if k != "BundleVersion"), "change set changes another parameter")
        direct = {"CleanupProject": "SourceVersion", POLICY: "PolicyDocument"}
        inferred = {"Deadline": ("Target", "TimerRole.Arn"),
                    "TimerRole": ("Policies", "CleanupProject.Arn")}
        seen = set()
        for change in desc["Changes"]:
            r = change["ResourceChange"]
            key = r["LogicalResourceId"]
            need(change["Type"] == "Resource" and (key in direct or key in inferred) and key not in seen
                 and r["Action"] == "Modify" and r["Replacement"] == "False" and r["Scope"] == ["Properties"]
                 and r["ResourceType"] == self.new_tpl["Resources"][key]["Type"], "unapproved resource change or replacement")
            details = r.get("Details", [])
            if key in inferred:
                prop, cause = inferred[key]
                need(self.old_tpl["Resources"][key] == self.new_tpl["Resources"][key] and len(details) == 1,
                     "inferred dependency requires one detail and an unchanged resource definition")
                d = details[0]
                need((d.get("Evaluation"), d.get("ChangeSource"), d.get("CausingEntity")) ==
                     ("Dynamic", "ResourceAttribute", cause), "unexpected inferred dependency")
            else:
                prop = direct[key]
            need(details and all((d["Target"].get("Attribute"), d["Target"].get("Name"),
                                  d["Target"].get("RequiresRecreation")) == ("Properties", prop, "Never")
                                 for d in details), "unexpected change target or recreation requirement")
            seen.add(key)
        need(direct.keys() <= seen, "missing cleanup project or scoped policy update")

    def execution_matches(self, stack, approved, nonce):
        """Correlate the current stack operation when its executed change set has disappeared."""
        if stack.get("ChangeSetId"):
            need(stack["ChangeSetId"] == approved, "timer is executing a different change set")
            return True
        # Events are newest first. An older rotation cannot authorize a later update.
        sid = stack["StackId"]
        for page in self.cf.get_paginator("describe_stack_events").paginate(StackName=sid):
            self.time_left()
            for event in page["StackEvents"]:
                if (event.get("ResourceType") == "AWS::CloudFormation::Stack"
                        and event.get("StackId") == sid and event.get("PhysicalResourceId") == sid):
                    if event["ResourceStatus"] != stack["StackStatus"]:
                        return False  # stack and event observations can converge on different polls
                    need(event.get("ClientRequestToken") == nonce, "timer update event has a different execution token")
                    return True
        return False

    def install(self,j):
        req = self.change_request(j)
        arn_prefix = f"arn:aws:cloudformation:{REGION}:{self.c['account']}:changeSet/{req['ChangeSetName']}/"
        observing = False
        while True:
            row = self.row()
            need(row.get("cleanup_rotation") == j and row["bundle_version"] == j["old_version"], "rotation journal changed")
            st, project = self.route(row,{j["old_version"],j["version"]})
            status = st["StackStatus"]
            need(status in ("CREATE_COMPLETE","UPDATE_IN_PROGRESS","UPDATE_COMPLETE_CLEANUP_IN_PROGRESS","UPDATE_COMPLETE"),
                 "timer stack update did not complete: "+status)
            approved = row.get("rotation_change_set")
            if approved is not None:
                need(re.fullmatch(re.escape(arn_prefix)+UUID,approved), "foreign journaled change set ID")
            if status in ("UPDATE_IN_PROGRESS","UPDATE_COMPLETE_CLEANUP_IN_PROGRESS"):
                need(approved, "timer update has no journaled execution intent")
                self.execution_matches(st, approved, j["nonce"])
                observing = True
            if (status == "UPDATE_COMPLETE" and project["sourceVersion"] == j["version"] and
                    next(p["ParameterValue"] for p in st["Parameters"] if p["ParameterKey"] == "BundleVersion") == j["version"]):
                need(approved, "completed timer update has no journaled execution intent")
                if self.execution_matches(st, approved, j["nonce"]):
                    need(self.stack_template() == self.new_tpl and self.resources() == j["resources"],
                         "unconfirmed change set or replaced timer resource")
                    return project
                observing = True
            if observing:
                self.pause()
                continue
            desc = self.describe_change(req)
            if not desc:
                if approved:
                    # The execution response can be lost before DescribeStacks reflects the update.
                    self.pause()
                    continue
                need(status in ("CREATE_COMPLETE","UPDATE_COMPLETE") and project["sourceVersion"] == j["old_version"]
                     and self.stack_template() == self.old_tpl, "unexpected pre-update timer")
                self.cf.create_change_set(**req)
                self.pause()
                continue
            need(not approved or desc["ChangeSetId"] == approved, "change set differs from journaled ID")
            if desc["Status"] in ("CREATE_PENDING","CREATE_IN_PROGRESS"):
                self.pause()
                continue
            self.check_change(desc,req,j)
            execution = desc["ExecutionStatus"]
            if execution == "AVAILABLE":
                need(status in ("CREATE_COMPLETE","UPDATE_COMPLETE") and self.stack_template() == self.old_tpl
                     and self.resources() == j["resources"], "timer template or physical resources changed before execution")
                approved = desc["ChangeSetId"]
                need(re.fullmatch(re.escape(arn_prefix)+UUID,approved), "foreign change set ID")
                if "rotation_change_set" not in row:
                    self.cas(row,{"rotation_change_set":approved})
                current = self.row()
                need(current.get("rotation_change_set") == approved and current.get("cleanup_rotation") == j and
                     current["bundle_version"] == j["old_version"], "change execution intent differs")
                self.cf.execute_change_set(StackName=self.c["timer_id"],ChangeSetName=approved,
                                           ClientRequestToken=j["nonce"])
                observing = True
            else:
                need(approved and execution in ("EXECUTE_IN_PROGRESS","EXECUTE_COMPLETE"),
                     "change set cannot be resumed: "+execution)
                observing = True
            self.pause()

    def build(self,j,project):
        env = {**project_env(self.c),"DRILL_PROBE_ONLY":"yes","DRILL_ROTATION_NONCE":j["nonce"]}
        def check(b):
            ident = b["id"]
            need(re.fullmatch(re.escape(self.name)+":"+UUID,ident) and b["arn"] ==
                 f"arn:aws:codebuild:{REGION}:{self.c['account']}:build/{ident}" and b["projectName"] == self.name and
                 b["serviceRole"] == project["serviceRole"] and b["sourceVersion"] == j["version"] and
                 all(b["source"][k] == project["source"][k] for k in ("type","location","buildspec")),
                 "wrong cleanup probe source, project or role")
            verify_env(b["environment"],env)
            return ident
        matches = []
        for page in self.cb.get_paginator("list_builds_for_project").paginate(projectName=self.name):
            self.time_left()
            if page["ids"]:
                for b in self.cb.batch_get_builds(ids=page["ids"])["builds"]:
                    if any(v["name"] == "DRILL_ROTATION_NONCE" and v.get("value") == j["nonce"]
                           for v in b["environment"].get("environmentVariables",[])):
                        matches.append(check(b))
        need(len(matches) <= 1, "ambiguous rotation smoke builds")
        if matches:
            ident, = matches
        else:
            self.row()
            rsp = self.cb.start_build(projectName=self.name,sourceVersion=j["version"],idempotencyToken=j["nonce"],timeoutInMinutesOverride=5,
                queuedTimeoutInMinutesOverride=5,environmentVariablesOverride=[
                    dict(name=k,value=env[k],type="PLAINTEXT") for k in ("DRILL_PROBE_ONLY","DRILL_ROTATION_NONCE")])
            ident = check(rsp["build"])
        while True:
            self.time_left()
            b, = self.cb.batch_get_builds(ids=[ident])["builds"]
            need(check(b) == ident,"unexpected build ID")
            if b["buildStatus"] != "IN_PROGRESS":
                need(b["buildStatus"] == "SUCCEEDED", "cleanup smoke failed: "+b["buildStatus"])
                return ident
            self.pause()

    def run(self):
        self.time_left()
        self.control()
        row = self.row()
        j = row.get("cleanup_rotation") or self.stage(row)
        need((j["timer_id"],j["control_id"],j["template_sha"]) ==
             (self.c["timer_id"],self.c["control_id"],sha(self.body.encode())) and
             self.c["bundle_version"] in (j["old_version"],j["version"]), "rotation belongs to a different generation")
        self.read_version(j["version"],j["sha256"])
        row = self.row()
        if row["bundle_version"] == j["version"]:
            self.route(row,{j["version"]})
            need(row["bundle_sha256"] == j["sha256"] and row["prior_bundle_version"] == j["old_version"] and
                 row["prior_bundle_sha256"] == j["old_sha"] and row["cleanup_smoke"] == row["rotation_smoke"]
                 and self.stack_template() == self.new_tpl and self.resources() == j["resources"], "incomplete committed rotation")
            return row
        need(row["bundle_sha256"] == j["old_sha"] and row["bundle_version"] == j["old_version"], "predecessor changed")
        project = self.install(j)
        smoke = self.build(j,project)
        row = self.row()
        need(row.get("cleanup_rotation") == j and row["bundle_version"] == j["old_version"] and
             {k:row[k] for k in PROOFS if k in row} == j["proofs"], "predecessor proof changed")
        st, _ = self.route(row,{j["version"]})
        need(st["StackStatus"] == "UPDATE_COMPLETE" and self.stack_template() == self.new_tpl, "timer not committed")
        self.cas(row,dict(prior_bundle_version=j["old_version"],prior_bundle_sha256=j["old_sha"],
            **{"prior_"+k:v for k,v in j["proofs"].items()}, bundle_version=j["version"],bundle_sha256=j["sha256"],
            cleanup_smoke=smoke,rotation_smoke=smoke),remove=("scheduler_smoke","scheduler_probe_attempt"))
        return self.row()


def refresh(path,c,row):
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        latest = read_receipt(path)
        keys = ("account","session","approval","start_epoch","run_id","bucket","timer_id","control_id")
        need(all(latest[k] == c[k] for k in keys) and latest["bundle_version"] in
             (row["prior_bundle_version"],row["bundle_version"]), "local campaign receipt changed")
        for key in ("bundle_version","bundle_sha256","prior_bundle_version","prior_bundle_sha256","cleanup_smoke",
                    "prior_cleanup_smoke","prior_scheduler_smoke","prior_scheduler_probe_attempt","scheduler_smoke","scheduler_probe_attempt"):
            if key in row:
                latest[key] = json.loads(json.dumps(row[key],default=int))
            else:
                latest.pop(key,None)
        write_receipt(path,latest)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt",type=Path,required=True)
    parser.add_argument("--profile",choices=["recovery-example"],required=True)
    args = parser.parse_args(argv)
    os.umask(0o077)
    os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
    c = read_receipt(args.receipt)
    sdk = boto3.Session(profile_name=args.profile,region_name=REGION)
    def expired(*_):
        raise TimeoutError("cleanup rotation operator deadline reached")
    seconds = min(MAX_TIME, int(deadlines(c["start_epoch"])[0]-time.time()))
    need(seconds > 0, "cleanup has started")
    signal.signal(signal.SIGALRM,expired)
    signal.alarm(seconds)
    try:
        row = Rotation(sdk,c).run()
        refresh(args.receipt,c,row)
    finally:
        signal.alarm(0)
    print(json.dumps({k:row[k] for k in ("prior_bundle_version","bundle_version","bundle_sha256","cleanup_smoke")}))


if __name__ == "__main__":
    main()
