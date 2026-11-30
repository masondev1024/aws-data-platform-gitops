"""Offline delivery simulation. The only build producer is the modeled Scheduler target."""
from copy import deepcopy
from pathlib import Path
import json
import re
import sys
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent))
import schedule_probe as probe
from control import expected_schedule
from render_timer import render

GEN = "aaaa1234-aaaa-4444-8888-aaaaaaaaaaaa"
START = 1795478400


class Harness:
    def __init__(self):
        self.c = dict(session="test-run", account="123456789012", approval="SS0-20261124-offline",
                      start_epoch=START, usdkrw=1600, bucket="drill-controls", bundle_version="version-1")
        c = self.c
        self.project_name = "drill-cleanup-"+c["session"]
        self.probe_name = "drill-probe-"+c["session"]
        self.build_id = self.project_name+":"+GEN
        self.role = "arn:aws:iam::123456789012:role/TimerRolePhysical"
        self.c["timer_id"] = f"arn:aws:cloudformation:{probe.REGION}:{c['account']}:stack/drill-timer-{c['session']}/{GEN}"
        self.aws = MagicMock()
        self.svc = {s:MagicMock() for s in ("sts","cloudformation","scheduler","codebuild")}
        self.aws.client.side_effect = self.svc.__getitem__
        self.svc["sts"].get_caller_identity.return_value = {"Account":c["account"]}
        cf = self.svc["cloudformation"]
        cf.describe_stacks.return_value = {"Stacks":[dict(StackId=c["timer_id"],StackName="drill-timer-"+c["session"],
            Tags=[dict(Key=k,Value=v) for k,v in probe.owned_tags(c,"timer").items()])]}
        cf.describe_stack_resource.return_value = {"StackResourceDetail":dict(StackId=c["timer_id"],
            LogicalResourceId="TimerRole",ResourceType="AWS::IAM::Role",PhysicalResourceId="TimerRolePhysical")}
        self.registry = self.aws.resource.return_value.Table.return_value
        self.row = dict(session_id=c["session"],account=c["account"],approval=c["approval"],start_epoch=START,
                        state="armed",bundle_version=c["bundle_version"])
        self.registry.get_item.side_effect = lambda **kw: {"Item":deepcopy(self.row)}
        self.registry.update_item.side_effect = self.update
        self.deadline = dict(Name=self.project_name,Arn=probe.arn(c,self.project_name),State="ENABLED",
            FlexibleTimeWindow={"Mode":"OFF"},ScheduleExpressionTimezone="UTC",ScheduleExpression=expected_schedule(START),
            Target=dict(Arn=probe.TARGET,RoleArn=self.role,Input=json.dumps({"ProjectName":self.project_name})))
        self.project = dict(arn=f"arn:aws:codebuild:{probe.REGION}:{c['account']}:project/{self.project_name}",
            sourceVersion=c["bundle_version"],source=dict(type="S3",location=c["bucket"]+"/control/cleanup.zip",
            buildspec="buildspec.yml"),serviceRole="arn:aws:iam::123456789012:role/CleanupRole",timeoutInMinutes=120,
            concurrentBuildLimit=1)
        self.probe = None
        self.build = None
        self.ts = START+30
        self.mode = "success"
        self.scheduler = self.svc["scheduler"]
        self.scheduler.get_schedule.side_effect = self.get
        self.scheduler.create_schedule.side_effect = self.create
        self.scheduler.delete_schedule.side_effect = self.delete
        self.cb = self.svc["codebuild"]
        self.cb.batch_get_projects.side_effect = lambda **kw: {"projects":[deepcopy(self.project)]}
        self.cb.get_paginator.return_value.paginate.side_effect = lambda **kw: [{"ids":[self.build_id] if self.build else []}]
        self.cb.batch_get_builds.side_effect = lambda **kw: {"builds":[deepcopy(self.build)]}

    def get(self, Name, GroupName):
        assert GroupName == "default"
        if Name == self.project_name:
            return deepcopy(self.deadline)
        assert Name == self.probe_name
        if not self.probe:
            raise ClientError({"Error":{"Code":"ResourceNotFoundException","Message":"absent"}}, "GetSchedule")
        return deepcopy(self.probe)

    def create(self, ClientToken, **req):
        assert not self.probe and self.row["scheduler_probe_attempt"]["nonce"] == ClientToken
        self.probe = dict(req,Arn=probe.arn(self.c,req["Name"]))
        return {"ScheduleArn":self.probe["Arn"]}

    def delete(self, Name, GroupName):
        assert self.probe and Name == self.probe_name and GroupName == "default"
        self.probe = None

    def update(self, **kw):
        assert "bundle_version=:version" in kw["ConditionExpression"] and "#state=:armed" in kw["ConditionExpression"]
        values = kw["ExpressionAttributeValues"]
        assert values[":version"] == self.row["bundle_version"] and values[":start"] == self.row["start_epoch"]
        if kw["UpdateExpression"].startswith("REMOVE"):
            del self.row["scheduler_probe_attempt"]
        elif ":id" in values:
            assert self.row["state"] == "armed" and values[":a"] == self.row["scheduler_probe_attempt"] and self.probe is None
            self.row["scheduler_smoke"] = values[":id"]
        else:
            assert "scheduler_probe_attempt" not in self.row
            self.row["scheduler_probe_attempt"] = values[":a"]

    def sleep(self, seconds):
        self.ts += seconds
        if self.mode == "timeout" or not self.probe or self.build or self.ts < self.row["scheduler_probe_attempt"]["epoch"]:
            return
        payload = json.loads(self.probe["Target"]["Input"])
        assert payload["ProjectName"] == self.project_name and payload["SourceVersion"] == self.c["bundle_version"]
        env = [dict(name=v["Name"],value=v["Value"].replace("<aws.scheduler.schedule-arn>", self.probe["Arn"])
                    .replace("<aws.scheduler.execution-id>","exec-1"),type="PLAINTEXT") for v in payload["EnvironmentVariablesOverride"]]
        self.build = dict(id=self.build_id,arn=f"arn:aws:codebuild:{probe.REGION}:{self.c['account']}:build/{self.build_id}",
            projectName=self.project_name,serviceRole=self.project["serviceRole"],sourceVersion=self.c["bundle_version"],
            source=self.project["source"].copy(),environment={"environmentVariables":env},buildStatus="SUCCEEDED")
        if self.mode == "failed":
            self.build["buildStatus"] = "FAILED"
        elif self.mode == "different source":
            self.build["sourceVersion"] = "other-version"
        elif self.mode == "unsafe override":
            next(v for v in env if v["name"]=="DRILL_PROBE_ONLY")["value"]="no"
        elif self.mode == "static":
            next(v for v in env if v["name"]=="DRILL_PROBE_EXECUTION")["value"]="<aws.scheduler.execution-id>"
        elif self.mode == "auto-delete":
            self.probe = None
        elif self.mode == "cleanup claimed":
            self.row["state"] = "cleaning"
            self.registry.update_item.side_effect = ClientError({"Error":{"Code":"ConditionalCheckFailedException",
                                                                          "Message":"claimed"}}, "UpdateItem")
    def run(self):
        return probe.run(self.aws,self.c,now=lambda:self.ts,sleep=self.sleep)


def test_actual_route_only_and_success_resume():
    h = Harness()
    assert h.run() == h.build_id
    h.cb.start_build.assert_not_called()
    assert h.row["scheduler_smoke"] == h.build_id and h.probe is None
    assert h.run() == h.build_id
    h.scheduler.create_schedule.assert_called_once()
    assert h.deadline["Target"]["RoleArn"] == h.role


@pytest.mark.parametrize("mode", ["failed","timeout","different source","unsafe override","static","cleanup claimed"])
def test_failure_never_admits_foundation_or_leaves_owned_schedule(mode):
    h = Harness()
    h.mode = mode
    with pytest.raises((ValueError,TimeoutError,ClientError)):
        h.run()
    assert "scheduler_smoke" not in h.row and h.probe is None
    h.cb.start_build.assert_not_called()
    if mode in ("failed","timeout"):
        assert "scheduler_probe_attempt" not in h.row


def test_resume_proves_completed_auto_deleted_delivery_without_creating_schedule():
    h = Harness()
    h.mode = "auto-delete"
    assert h.run() == h.build_id
    del h.row["scheduler_smoke"]  # process stopped before conditional write
    assert h.run() == h.build_id
    h.scheduler.create_schedule.assert_called_once()


def test_foreign_schedule_never_overwritten_or_deleted():
    h = Harness()
    intent = dict(nonce="a"*32,epoch=START+100)
    h.row["scheduler_probe_attempt"] = intent
    req = probe.probe_request(h.c,intent,h.role)
    h.probe = dict(req,Arn=probe.arn(h.c,h.probe_name))
    h.probe["Target"]["Input"] = '{"ProjectName":"another"}'
    with pytest.raises(ValueError,match="modified probe target"):
        h.run()
    h.scheduler.delete_schedule.assert_not_called()
    h.scheduler.create_schedule.assert_not_called()


@pytest.mark.parametrize("bad", ["account","timer","role","bundle"])
def test_mismatched_owner_stops_before_schedule_or_journal(bad):
    h = Harness()
    if bad == "account":
        h.svc["sts"].get_caller_identity.return_value = {"Account":"999999999999"}
    elif bad == "timer":
        h.c["timer_id"] = h.c["timer_id"].replace("ap-northeast-2","us-east-1")
    elif bad == "role":
        h.deadline["Target"]["RoleArn"] += "wrong"
    else:
        h.project["sourceVersion"] = "v2"
    with pytest.raises(ValueError):
        h.run()
    h.scheduler.create_schedule.assert_not_called()
    h.registry.update_item.assert_not_called()


def test_resume_after_cleaning_removes_only_owned_probe():
    h = Harness()
    intent = dict(nonce="b"*32,epoch=START+150)
    h.row.update(scheduler_probe_attempt=intent,state="cleaning")
    h.probe = dict(probe.probe_request(h.c,intent,h.role),Arn=probe.arn(h.c,h.probe_name))
    with pytest.raises(ValueError):
        h.run()
    assert h.probe is None
    h.scheduler.create_schedule.assert_not_called()
    h.registry.update_item.assert_not_called()


def maximum_policy_sizes():
    """Resolve maximum valid campaign strings in the exact deployed timer template."""
    template = json.loads(render(Path(__file__).parent))
    session = "a"+"b"*27
    region = "ap-northeast-2"
    account = "9"*12
    refs = {"AWS::Region":region, "AWS::AccountId":account, "ExpectedAccount":account,
            "SessionId":session, "ApprovalId":"SS0-20261124-"+"x"*40,
            "Bucket":"b"*63, "CleanupDocument":"drill-cleanup-"+session}

    def resolve(obj):
        if isinstance(obj, list):
            return [resolve(v) for v in obj]
        if not isinstance(obj,dict):
            return obj
        if "Ref" in obj:
            return refs[obj["Ref"]]
        if "Fn::Sub" in obj:
            expr = obj["Fn::Sub"]
            string, env = (expr,{}) if isinstance(expr,str) else expr
            known = dict(refs,**resolve(env))
            return re.sub(r"\$\{([^}]+)\}",lambda m:known[m[1]],string)
        if "Fn::Join" in obj:
            sep, items = obj["Fn::Join"]
            return sep.join(resolve(items))
        if "Fn::Split" in obj:
            sep, value = obj["Fn::Split"]
            return resolve(value).split(sep)
        if "Fn::GetAtt" in obj:
            assert obj["Fn::GetAtt"] == ["Log","Arn"]
            return f"arn:aws:logs:{region}:{account}:log-group:/aws/codebuild/drill-cleanup-{session}:*"
        return {k:resolve(v) for k,v in obj.items()}

    def size(document):
        return len(json.dumps(resolve(document),separators=(",",":")))

    resources = template["Resources"]
    inline = sum(size(p["PolicyDocument"]) for p in resources["CleanupRole"]["Properties"]["Policies"])
    managed = {k:size(v["Properties"]["PolicyDocument"]) for k,v in resources.items()
               if v["Type"]=="AWS::IAM::ManagedPolicy" and {"Ref":"CleanupRole"} in v["Properties"]["Roles"]}
    return inline,managed


def test_rendered_iam_size_at_maximum_valid_identity_and_bucket_lengths():
    inline, managed = maximum_policy_sizes()
    assert 0 < inline <= 10240
    assert 0 < len(managed) <= 10
    assert all(0 < n <= 6144 for n in managed.values()), managed


def test_transient_read_failure_preserves_the_scheduled_attempt():
    h=Harness()
    pages=h.cb.get_paginator.return_value
    original=pages.paginate.side_effect
    pages.paginate.side_effect=ClientError({'Error':{'Code':'ThrottlingException','Message':'retry'}},'ListBuildsForProject')
    with pytest.raises(ClientError):
        h.run()
    assert h.probe and 'scheduler_smoke' not in h.row
    h.scheduler.delete_schedule.assert_not_called()
    pages.paginate.side_effect=original
    assert h.run() == h.build_id
    h.scheduler.create_schedule.assert_called_once()
