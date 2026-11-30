"""Offline fault injection for source rotation; no AWS sessions are constructed."""
from copy import deepcopy
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import re
import sys
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

sys.path.insert(0,str(Path(__file__).resolve().parent))
import rotate_cleanup as mod
from campaign import owned_tags, read_receipt, write_receipt

GEN = "aaaa1234-aaaa-4444-8888-aaaaaaaaaaaa"
START = 1795478400


class Sim:
    def __init__(self, monkeypatch):
        c = self.c = dict(account="123456789012",session="test-run",approval="SS0-20261124-example",run_id="pair01",
                          start_epoch=START,usdkrw=1600,bucket="private-bucket",bundle_version="v1")
        self.clock = START+500
        self.old_tpl,self.new_tpl,_ = mod.templates()
        self.raw = b"new-approved-source"
        monkeypatch.setattr(mod,"package",lambda:self.raw)
        self.stacks = {}
        self.ids = {k:"physical-"+k for k in self.old_tpl["Resources"]}
        for comp in ("control","timer"):
            name = "drill-"+comp+"-"+c["session"]
            sid = f"arn:aws:cloudformation:{mod.REGION}:{c['account']}:stack/{name}/{GEN}"
            c[comp+"_id"] = sid
            self.stacks[sid] = dict(StackId=sid,StackName=name,StackStatus="CREATE_COMPLETE",
                Tags=[dict(Key=k,Value=v) for k,v in owned_tags(c,comp).items()])
        self.stacks[c["control_id"]]["Outputs"] = [dict(OutputKey=k,OutputValue=v) for k,v in
                         dict(StateBucket=c["bucket"],Registry="drill-control-"+c["session"]).items()]
        self.timer = self.stacks[c["timer_id"]]
        self.params = dict(SessionId=c["session"],ApprovalId=c["approval"],StartEpoch=str(START),
                           ExpectedAccount=c["account"],Bucket=c["bucket"],BundleVersion="v1",
                           ScheduleExpression=mod.expected_schedule(START))
        self.template = deepcopy(self.old_tpl)
        self.row = dict(session_id=c["session"],account=c["account"],approval=c["approval"],run_id=c["run_id"],
            start_epoch=START,state="armed",bundle_version="v1",bundle_sha256=mod.sha(b"old"),cleanup_smoke="old-build",
            scheduler_smoke="old-scheduled-build",scheduler_probe_attempt=dict(epoch=START+150,nonce="a"*32),
            children_admitted=True,bootstrap_intent=True,managed_data_intent=True)
        self.aws = MagicMock()
        self.services = {s:MagicMock() for s in ("sts","dynamodb","s3","cloudformation","codebuild","scheduler")}
        self.aws.client.side_effect = self.services.__getitem__
        self.services["sts"].get_caller_identity.return_value={"Account":c["account"]}
        self.table=self.aws.resource.return_value.Table.return_value
        self.table.get_item.side_effect=lambda **kw:{"Item":deepcopy(self.row)}
        self.table.update_item.side_effect=self.cas
        self.cf=self.services["cloudformation"]
        self.cf.describe_stacks.side_effect=self.stack
        self.cf.get_template.side_effect=lambda **kw:{"TemplateBody":deepcopy(self.new_tpl if "ChangeSetName" in kw else self.template)}
        def physical(StackName,LogicalResourceId):
            return {"StackResourceDetail":dict(StackId=StackName,LogicalResourceId=LogicalResourceId,
                ResourceType=self.new_tpl["Resources"][LogicalResourceId]["Type"],PhysicalResourceId=self.ids[LogicalResourceId])}
        self.cf.describe_stack_resource.side_effect=physical
        self.cf.get_paginator.return_value.paginate.side_effect=lambda **kw:[{"StackResourceSummaries":[
            physical(c["timer_id"],k)["StackResourceDetail"] for k in self.ids]}]
        self.change=None
        self.cf.describe_change_set.side_effect=self.describe
        self.cf.create_change_set.side_effect=self.create
        self.cf.execute_change_set.side_effect=self.execute
        s3=self.services["s3"]
        s3.get_bucket_versioning.return_value={"Status":"Enabled"}
        self.objects={"v1":b"old"}
        self.head={"VersionId":"v1","ETag":'"old"'}
        s3.head_object.side_effect=lambda **kw:deepcopy(self.head)
        s3.get_object.side_effect=self.get_object
        s3.put_object.side_effect=self.put
        self.name="drill-cleanup-"+c["session"]
        self.deadline=dict(Arn=mod.schedule_probe.arn(c,self.name),Name=self.name,State="ENABLED",
            ScheduleExpression=mod.expected_schedule(START),ScheduleExpressionTimezone="UTC",FlexibleTimeWindow={"Mode":"OFF"},
            Target=dict(Arn=mod.schedule_probe.TARGET,Input=json.dumps({"ProjectName":self.name}),
                        RoleArn=self.role("TimerRole"),RetryPolicy=dict(MaximumEventAgeInSeconds=600,MaximumRetryAttempts=3)))
        self.services["scheduler"].get_schedule.side_effect=lambda **kw:deepcopy(self.deadline)
        self.cb=self.services["codebuild"]
        self.project=dict(name=self.name,arn=f"arn:aws:codebuild:{mod.REGION}:{c['account']}:project/{self.name}",
            serviceRole=self.role("CleanupRole"),timeoutInMinutes=120,queuedTimeoutInMinutes=5,concurrentBuildLimit=1,
            artifacts=dict(type="NO_ARTIFACTS"),sourceVersion="v1",source=dict(type="S3",location=c["bucket"]+"/"+mod.KEY,
            buildspec="buildspec.yml"),environment=dict(type="LINUX_CONTAINER",computeType="BUILD_GENERAL1_SMALL",
                image="aws/codebuild/standard:7.0",privilegedMode=False,environmentVariables=[
                    dict(name=k,value=v,type="PLAINTEXT") for k,v in mod.project_env(c).items()]))
        self.cb.batch_get_projects.side_effect=lambda **kw:{"projects":[deepcopy(self.project)]}
        self.probe=None
        self.cb.start_build.side_effect=self.start
        self.cb.get_paginator.return_value.paginate.side_effect=lambda **kw:[{"ids":[self.probe["id"]] if self.probe else []}]
        self.cb.batch_get_builds.side_effect=lambda **kw:{"builds":[deepcopy(self.probe)]}
        self.fail=None
        self.bad_change=None

    def role(self,k):
        return "arn:aws:iam::"+self.c["account"]+":role/"+self.ids[k]

    def stop(self,stage):
        if self.fail==stage:
            self.fail=None
            raise ConnectionError("lost response "+stage)

    def stack(self,StackName):
        self.timer["Parameters"]=[dict(ParameterKey=k,ParameterValue=v) for k,v in self.params.items()]
        return {"Stacks":[deepcopy(self.stacks[StackName])]}

    def cas(self,Key,ConditionExpression,UpdateExpression,ExpressionAttributeValues,ExpressionAttributeNames):
        vals,names=ExpressionAttributeValues,ExpressionAttributeNames
        for term in ConditionExpression.split(" AND "):
            if term.startswith("attribute_not_exists"):
                assert names[term[21:-1]] not in self.row
            else:
                k,v=term.split("=")
                assert self.row[names[k]]==vals[v]
        put,_,remove=UpdateExpression[4:].partition(" REMOVE ")
        for term in put.split(", "):
            k,v=term.split("=")
            self.row[names[k]]=deepcopy(vals[v])
        for k in filter(None,remove.split(", ")):
            self.row.pop(names[k],None)
        self.stop("commit" if "REMOVE" in UpdateExpression else "journal" if "#u0" in names and names["#u0"]=="cleanup_rotation" else "approved")

    def get_object(self,**kw):
        assert kw["ExpectedBucketOwner"]==self.c["account"] and kw["Key"]==mod.KEY
        raw=self.objects[kw["VersionId"]]
        return dict(Body=BytesIO(raw),VersionId=kw["VersionId"],ContentLength=len(raw))

    def put(self,**kw):
        assert kw["IfMatch"]==self.head["ETag"] and kw["ExpectedBucketOwner"]==self.c["account"]
        assert self.row["bundle_version"]=="v1"
        self.objects["v2"]=kw["Body"]
        self.head=dict(VersionId="v2",ETag='"new"',Metadata=kw["Metadata"])
        self.stop("put")
        return {"VersionId":"v2"}

    def describe(self,**kw):
        if not self.change:
            raise ClientError({"Error":{"Code":"ChangeSetNotFound","Message":"missing"}},"DescribeChangeSet")
        return deepcopy(self.change)

    def create(self,**req):
        assert self.row["cleanup_rotation"]["version"]=="v2" and self.row["bundle_version"]=="v1"
        assert json.loads(req["TemplateBody"])==self.new_tpl and "UsePreviousTemplate" not in req
        assert all(p.get("UsePreviousValue") is True for p in req["Parameters"] if p["ParameterKey"]!="BundleVersion")
        resources=[dict(Type="Resource",ResourceChange=dict(LogicalResourceId=k,ResourceType=self.new_tpl["Resources"][k]["Type"],
             Action="Modify",Replacement="False",Scope=["Properties"])) for k in ("CleanupProject",mod.POLICY)]
        def detail(prop, source, evaluation, cause=None):
            d = dict(Target=dict(Attribute="Properties", Name=prop, RequiresRecreation="Never"),
                     ChangeSource=source, Evaluation=evaluation)
            if cause is not None:
                d["CausingEntity"] = cause
            return d

        resources[0]["ResourceChange"]["Details"] = [
            detail("SourceVersion","ParameterReference","Static","BundleVersion"),
            detail("SourceVersion","DirectModification","Dynamic")]
        resources[1]["ResourceChange"]["Details"] = [detail("PolicyDocument","DirectModification","Static")]
        for logical, prop, cause in (("Deadline","Target","TimerRole.Arn"),
                                     ("TimerRole","Policies","CleanupProject.Arn")):
            resources.append(dict(Type="Resource", ResourceChange=dict(LogicalResourceId=logical,
                ResourceType=self.new_tpl["Resources"][logical]["Type"], Action="Modify", Replacement="False",
                Scope=["Properties"], Details=[detail(prop,"ResourceAttribute","Dynamic",cause)])))
        if self.bad_change:
            resources[0]["ResourceChange"].update(self.bad_change)
        arn=f"arn:aws:cloudformation:{mod.REGION}:{self.c['account']}:changeSet/{req['ChangeSetName']}/{GEN}"
        self.change=dict(StackId=req["StackName"],ChangeSetName=req["ChangeSetName"],ChangeSetId=arn,
            Parameters=req["Parameters"],Status="CREATE_COMPLETE",ExecutionStatus="AVAILABLE",Changes=resources)
        self.stop("create")

    def execute(self,**req):
        assert self.row["rotation_change_set"]==req["ChangeSetName"] and self.row["bundle_version"]=="v1"
        self.timer.update(StackStatus="UPDATE_COMPLETE",ChangeSetId=req["ChangeSetName"])
        self.params["BundleVersion"]="v2"
        self.template=deepcopy(self.new_tpl)
        self.project["sourceVersion"]="v2"
        self.change=None  # CF can discard a completed change set
        self.stop("execute")

    def start(self,**kw):
        assert self.params["BundleVersion"]==kw["sourceVersion"]=="v2" and self.row["bundle_version"]=="v1"
        assert dict((v["name"],v["value"]) for v in kw["environmentVariablesOverride"])["DRILL_PROBE_ONLY"]=="yes"
        b=deepcopy(self.project)
        b["environment"]["environmentVariables"]+=kw["environmentVariablesOverride"]
        ident=self.name+":"+GEN
        b.update(id=ident,arn=f"arn:aws:codebuild:{mod.REGION}:{self.c['account']}:build/{ident}",
                 projectName=self.name,buildStatus="SUCCEEDED")
        self.probe=b
        self.stop("probe")
        return {"build":deepcopy(b)}

    def run(self):
        return mod.Rotation(self.aws,self.c,lambda:self.clock,lambda s:setattr(self,"clock",self.clock+s)).run()


@pytest.mark.parametrize("fail",["put","journal","create","approved","execute","probe","commit",None])
def test_rotation_recovers_and_preserves_audit(monkeypatch,fail):
    s=Sim(monkeypatch)
    s.fail=fail
    if fail:
        with pytest.raises(ConnectionError): s.run()
    row=s.run()
    assert row["bundle_version"]=="v2" and row["bundle_sha256"]==mod.sha(s.raw)
    assert row["prior_bundle_version"]=="v1" and row["prior_bundle_sha256"]==mod.sha(b"old")
    assert row["prior_scheduler_smoke"]=="old-scheduled-build" and row["prior_scheduler_probe_attempt"]["nonce"]=="a"*32
    assert "scheduler_smoke" not in row and "scheduler_probe_attempt" not in row
    assert s.cb.start_build.call_count==s.cf.execute_change_set.call_count==s.services["s3"].put_object.call_count==1
    s.row["scheduler_smoke"]="new-scheduled"
    assert s.run()["scheduler_smoke"]=="new-scheduled"
    assert s.deadline["State"]=="ENABLED"
    s.services["scheduler"].update_schedule.assert_not_called()
    s.cf.update_stack.assert_not_called()


@pytest.mark.parametrize("blocker",mod.BLOCKERS)
def test_rejects_runner_or_application_intent(monkeypatch,blocker):
    s=Sim(monkeypatch)
    s.row[blocker]=True
    with pytest.raises(ValueError): s.run()
    s.services["s3"].put_object.assert_not_called()


@pytest.mark.parametrize("change",[{"Replacement":"True"},{"Replacement":"Conditional"},{"LogicalResourceId":"Deadline"},
                                    {"Action":"Add"},{"Details":[{"Target":{"Name":"Environment"}}]}])
def test_refuses_unsafe_plan(monkeypatch,change):
    s=Sim(monkeypatch)
    s.bad_change=change
    with pytest.raises(ValueError): s.run()
    s.cf.execute_change_set.assert_not_called()
    assert s.row["bundle_version"]=="v1"


@pytest.mark.parametrize("tamper",["template","deadline","schedule-role","project-role","project-env","bucket","generation","expired"])
def test_fails_before_any_mutation(monkeypatch,tamper):
    s=Sim(monkeypatch)
    if tamper=="template": s.template["Resources"]["Deadline"]["Properties"]["State"]="DISABLED"
    if tamper=="deadline": s.deadline["ScheduleExpression"]="at(2099-01-01T00:00:00)"
    if tamper=="schedule-role": s.deadline["Target"]["RoleArn"]+="other"
    if tamper=="project-role": s.project["serviceRole"]+="other"
    if tamper=="project-env": s.project["environment"]["environmentVariables"][0]["value"]="other"
    if tamper=="bucket": s.c["bucket"]="different"
    if tamper=="generation": s.timer["StackId"]+="-different"
    if tamper=="expired": s.clock=START+8*3600
    with pytest.raises(ValueError): s.run()
    s.services["s3"].put_object.assert_not_called()


@pytest.mark.parametrize("tamper",["source","scope","failed","physical"])
def test_bad_probe_or_replacement_never_enables_new_generation(monkeypatch,tamper):
    s=Sim(monkeypatch)
    s.fail="probe"
    with pytest.raises(ConnectionError): s.run()
    if tamper=="source": s.probe["sourceVersion"]="v1"
    if tamper=="scope": s.probe["environment"]["environmentVariables"][-2]["value"]="no"
    if tamper=="failed": s.probe["buildStatus"]="FAILED"
    if tamper=="physical": s.ids["Log"]="replaced-physical-id"
    with pytest.raises(ValueError): s.run()
    assert s.row["bundle_version"]=="v1" and s.row["scheduler_smoke"]=="old-scheduled-build"


def test_packaged_templates_and_local_receipt_refresh(monkeypatch,tmp_path):
    raw=mod.package()
    assert raw[:2]==b"PK"
    sim=Sim(monkeypatch)
    row=sim.run()
    row["prior_scheduler_probe_attempt"]["epoch"]=Decimal(START+150)
    path=tmp_path/"receipt.json"
    write_receipt(path,{**sim.c,"another_worker_field":"kept","scheduler_smoke":"old"})
    mod.refresh(path,sim.c,row)
    updated=read_receipt(path)
    assert updated["another_worker_field"]=="kept" and updated["cleanup_smoke"]==row["cleanup_smoke"]
    assert updated["bundle_version"]=="v2" and "scheduler_smoke" not in updated


def pending_change(monkeypatch):
    sim = Sim(monkeypatch)
    sim.fail = "create"
    with pytest.raises(ConnectionError):
        sim.run()
    return sim


def test_observed_four_resource_plan_resumes_existing_change_set(monkeypatch):
    sim = pending_change(monkeypatch)
    existing = sim.change["ChangeSetId"]
    assert sim.run()["rotation_change_set"] == existing
    sim.cf.create_change_set.assert_called_once()
    assert sim.cf.execute_change_set.call_args.kwargs["ChangeSetName"] == existing
    sim.services["s3"].put_object.assert_called_once()


@pytest.mark.parametrize("logical,key,value", [
    ("Deadline","ChangeSource","DirectModification"), ("Deadline","Evaluation","Static"),
    ("Deadline","CausingEntity","CleanupProject.Arn"), ("TimerRole","CausingEntity","CleanupProject.Name"),
    ("TimerRole","Target.Name","AssumeRolePolicyDocument"), ("Deadline","Target.Attribute","Metadata"),
    ("Deadline","Target.RequiresRecreation","Conditionally"), ("TimerRole","Details",[]),
    ("TimerRole","DuplicateDetail",True), ("Deadline","UnexpectedDetail",True)])
def test_rejects_nearby_dependency_edges(monkeypatch,logical,key,value):
    sim = pending_change(monkeypatch)
    resource, = [c["ResourceChange"] for c in sim.change["Changes"] if c["ResourceChange"]["LogicalResourceId"] == logical]
    detail = resource["Details"][0]
    if key.startswith("Target."):
        detail["Target"][key.split(".")[1]] = value
    elif key == "Details":
        resource["Details"] = value
    elif key in ("DuplicateDetail","UnexpectedDetail"):
        extra = deepcopy(detail)
        if key == "UnexpectedDetail":
            extra["CausingEntity"] = "Other.Arn"
        resource["Details"].append(extra)
    else:
        detail[key] = value
    with pytest.raises(ValueError):
        sim.run()
    sim.cf.execute_change_set.assert_not_called()


def test_existing_set_rechecks_physical_inventory_before_execute(monkeypatch):
    sim = pending_change(monkeypatch)
    sim.ids["Deadline"] = "foreign-schedule"
    with pytest.raises(ValueError):
        sim.run()
    sim.cf.execute_change_set.assert_not_called()


@pytest.mark.parametrize("restart", [False, True])
def test_accepted_execution_observes_missing_set_through_update(monkeypatch, restart):
    sim = Sim(monkeypatch)
    steps = iter(["UPDATE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_COMPLETE"])
    history = []

    def accepted(**req):
        assert req["ChangeSetName"] == sim.row["rotation_change_set"]
        sim.change = None
        def observe(StackName):
            if StackName == sim.c["timer_id"] and not history:
                phase = next(steps)
                sim.timer["StackStatus"] = phase
                history.append(dict(StackId=StackName, PhysicalResourceId=StackName,
                                    ResourceType="AWS::CloudFormation::Stack", ResourceStatus=phase,
                                    ClientRequestToken=req["ClientRequestToken"]))
                if phase == "UPDATE_COMPLETE":
                    sim.params["BundleVersion"] = sim.project["sourceVersion"] = "v2"
                    sim.template = deepcopy(sim.new_tpl)
            return sim.stack(StackName)
        sim.cf.describe_stacks.side_effect = observe
        resources = sim.cf.get_paginator.return_value
        events = MagicMock()
        def read_events(StackName):
            assert StackName == sim.c["timer_id"]
            snapshot = deepcopy(history)
            if snapshot[-1]["ResourceStatus"] != "UPDATE_COMPLETE":
                history.clear()
            return [{"StackEvents":snapshot}]
        events.paginate.side_effect = read_events
        sim.cf.get_paginator.side_effect = {"describe_stack_events":events,"list_stack_resources":resources}.__getitem__
        if restart:
            raise ConnectionError("execute response lost")

    sim.cf.execute_change_set.side_effect = accepted
    if restart:
        with pytest.raises(ConnectionError, match="response lost"):
            sim.run()
    assert sim.run()["bundle_version"] == "v2"
    sim.cf.create_change_set.assert_called_once()
    sim.cf.execute_change_set.assert_called_once()
    sim.cb.start_build.assert_called_once()


@pytest.mark.parametrize("wrong", ["change_set","event_token","absent_intent"])
def test_foreign_or_unapproved_update_is_never_resubmitted(monkeypatch, wrong):
    sim = pending_change(monkeypatch)
    approved = sim.change["ChangeSetId"]
    if wrong != "absent_intent":
        sim.row["rotation_change_set"] = approved
    sim.timer["StackStatus"] = "UPDATE_IN_PROGRESS"
    sim.change = None
    if wrong == "change_set":
        sim.timer["ChangeSetId"] = approved+"-other"
    if wrong == "event_token":
        event = dict(StackId=sim.c["timer_id"], PhysicalResourceId=sim.c["timer_id"],
                     ResourceType="AWS::CloudFormation::Stack", ResourceStatus="UPDATE_IN_PROGRESS",
                     ClientRequestToken="foreign")
        sim.cf.get_paginator.return_value.paginate.return_value = [{"StackEvents":[event]}]
        sim.cf.get_paginator.return_value.paginate.side_effect = None
    with pytest.raises(ValueError):
        sim.run()
    sim.cf.create_change_set.assert_called_once()
    sim.cf.execute_change_set.assert_not_called()
    sim.cb.start_build.assert_not_called()
