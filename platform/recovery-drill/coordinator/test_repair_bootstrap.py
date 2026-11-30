"""Model conditional retirement, replacement, adoption and cleaning races without AWS."""
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock

import sys
import pytest
from botocore.exceptions import ClientError

HERE = Path(__file__).parent
sys.path[:0] = [str(HERE),str(HERE.parent)]
import repair_bootstrap as r
import control
from test_cleanup import Simulation, cloud, GEN, COMMAND, ACCOUNT, ROLE, NODE, SESSION, START, BUCKET, APPROVAL


def error(code):
    return ClientError({"Error":{"Code":code,"Message":"provider test response"}},"test")


def previous(component):
    raw = (r.ROOT/r.PINS[component][0]).read_text()
    if component == "bootstrap":
        return raw.replace("{1,1000}[A-Za-z0-9._~+/=-]{0,24}","{1,1024}")
    return raw.replace("QueueTimeoutMinutes: 15","QueueTimeoutMinutes: 5").replace(
        "Type: AWS::MSK::Cluster\n    DependsOn: Application","Type: AWS::MSK::Cluster")


class Repair:
    def __init__(self,component,cloud,mp,deleted=False):
        self.component = component
        self.sim = Simulation(cloud,mp,["foundation",component])
        sim = self.sim
        self.aws = MagicMock()
        self.aws.client.side_effect = sim.services.__getitem__
        self.aws.resource.return_value.Table.return_value = sim.table
        sim.row.update(state="armed",bundle_sha256="rotated",bundle_version="rotated-v",prior_bundle_version="orig-v",
                       scheduler_smoke="drill-cleanup-"+SESSION+":"+COMMAND)
        self.old = sim.stacks[component]
        self.old_id = self.old["StackId"]
        self.new_id = self.old_id.replace(GEN,COMMAND)
        self.new = None
        self.old["StackStatus"] = "DELETE_COMPLETE" if deleted else "ROLLBACK_COMPLETE"
        self.stage = "normal"
        self.ops = []
        oldhash,newhash = r.PINS[component][1:]
        sim.row[component+"_template_sha256"] = oldhash
        self.c = dict(sim.c,start_epoch=START,stack_id=sim.row["foundation_id"],bundle_version="rotated-v",run_id="run-1")
        self.c[component+"_id"] = self.old_id
        self.history = [self.event("CREATE_IN_PROGRESS"),self.event("ROLLBACK_FAILED" if deleted else "ROLLBACK_COMPLETE")]
        key = "BootstrapDocument" if component=="bootstrap" else "Application"
        kind = "AWS::SSM::Document" if component=="bootstrap" else "AWS::EMRServerless::Application"
        failure = self.event("CREATE_FAILED",key,kind)
        failure["ResourceStatusReason"] = ("invalid repeat count: {1,1024}" if component=="bootstrap" else
            "Invalid request provided: QueueTimeoutMinutes contained a value outside of the expected range of 15 - 1440 minutes.")
        self.history.append(failure)
        if deleted:
            self.history.append(self.event("DELETE_COMPLETE"))
        self.resources = [dict(LogicalResourceId=key,ResourceType=kind,ResourceStatus="DELETE_COMPLETE")]
        if component=="managed_data":
            out = {k:k+"-test" for k in ("VpcId","WorkloadSubnetAId","WorkloadSubnetBId","MskSubnetCId",
                                          "RunnerSecurityGroupId","KmsKeyArn")}
            out.update(RunnerRoleArn=f"arn:aws:iam::{ACCOUNT}:role/{ROLE}",FoundationStackId=self.c["stack_id"])
            sim.stacks["foundation"]["Outputs"].extend(dict(OutputKey=k,OutputValue=v) for k,v in out.items())
            self.old["Parameters"].extend(dict(ParameterKey=k,ParameterValue=v) for k,v in out.items() if k!="FoundationStackId")
        sim.cfn.describe_stacks.side_effect = self.describe
        sim.cfn.get_template.side_effect = lambda StackName,TemplateStage: {"TemplateBody":previous(component)
            if StackName == self.old_id else (r.ROOT/r.PINS[component][0]).read_text()}
        sim.cfn.get_paginator.side_effect = self.paginator
        sim.cfn.create_stack.side_effect = self.create
        sim.cfn.delete_stack.side_effect = self.delete
        sim.table.update_item.side_effect = self.update
        for service in ("iam","ssm","kafka","emr-serverless","athena","lambda","glue","ec2"):
            sim.services[service] = MagicMock()
        svc = sim.services
        svc["iam"].get_role.return_value = {"Role":{"Arn":f"arn:aws:iam::{ACCOUNT}:role/{ROLE}"}}
        svc["iam"].get_role_policy.side_effect=error("NoSuchEntity")
        svc["ssm"].get_paginator.return_value.paginate.return_value=[{"DocumentIdentifiers":[]}]
        svc["kafka"].get_paginator.return_value.paginate.return_value=[{"ClusterInfoList":[]}]
        svc["emr-serverless"].get_paginator.return_value.paginate.return_value=[{"applications":[]}]
        svc["athena"].list_work_groups.return_value={"WorkGroups":[]}
        svc["lambda"].get_function.side_effect=error("ResourceNotFoundException")
        svc["s3"].head_bucket.side_effect=error("404")
        svc["s3"].get_paginator.return_value.paginate.side_effect=lambda **kw:[{}]
        svc["glue"].get_database.side_effect=error("EntityNotFoundException")
        mp.setattr(r,"bundle_proof",lambda *args:None)
        mp.setattr(control,"verify_cloud_timer",lambda *args:None)
        mp.setattr(r.time,"time",lambda:START+400)

    def event(self,status,logical="Stack",kind="AWS::CloudFormation::Stack"):
        return dict(StackId=self.old_id,PhysicalResourceId=self.old_id if logical=="Stack" else None,
                    ResourceType=kind,LogicalResourceId=logical,ResourceStatus=status,EventId=logical+"-"+status)

    def describe(self,StackName):
        if self.new and StackName in (self.new_id,self.new["StackName"]):
            return {"Stacks":[deepcopy(self.new)]}
        return self.sim.describe(StackName)

    def paginator(self,name):
        pg = MagicMock()
        if name == "describe_stack_events":
            pg.paginate.side_effect=lambda StackName:[{"StackEvents":(self.history if StackName==self.old_id else [
                dict(self.event("CREATE_IN_PROGRESS"),StackId=self.new_id,PhysicalResourceId=self.new_id,
                     ClientRequestToken=self.sim.row[self.component+"_repair"]["token"])])}]
        else:
            assert name=="list_stack_resources"
            pg.paginate.return_value=[{"StackResourceSummaries":self.resources}]
        return pg

    def update(self,**kw):
        names,values=kw["ExpressionAttributeNames"],kw["ExpressionAttributeValues"]
        row=self.sim.row
        k=names["#r"]
        if ":ret" in values:
            assert row["state"]=="cleaning"
            row[k]=values[":ret"]
        elif ":bound" in values:
            assert row["state"]=="cleaning" and row[k]==values[":prev"]
            row[k]=values[":bound"]
            row[names["#id"]]=values[":new"]
            row[names["#sha"]]=values[":newsha"]
        else:
            assert row["state"]=="armed" and row.get(k)==values.get(":prev")
            assert row[names["#id"]]==values[":old"] and row[names["#sha"]]==values[":oldsha"]
            assert "attribute_not_exists(application_intent)" in kw["ConditionExpression"]
            row[k]=values[":rec"]
            if ":new" in values:
                row[names["#id"]]=values[":new"]
                row[names["#sha"]]=values[":newsha"]
            if row[k]["phase"]=="dispatch" and self.stage=="before create":
                row["state"]="cleaning"
        return {"Attributes":deepcopy(row)}

    def create(self,**req):
        assert self.new is None and req["TemplateBody"]==(r.ROOT/r.PINS[self.component][0]).read_text()
        self.ops.append("create")
        self.new=dict(self.old,StackId=self.new_id,StackStatus="CREATE_COMPLETE")
        if self.stage=="after create":
            self.sim.row["state"]="cleaning"
        if self.stage=="lost response":
            raise TimeoutError("create response lost")
        return {"StackId":self.new_id}

    def delete(self,StackName,ClientRequestToken):
        assert self.old["StackStatus"]=="ROLLBACK_COMPLETE" and StackName==self.old_id
        self.ops.append("delete")
        self.old["StackStatus"]="DELETE_COMPLETE"
        self.history.append(self.event("DELETE_COMPLETE"))

    def run(self):
        return r.run(self.aws,self.c,self.component,self.old_id,*r.PINS[self.component][1:])


@pytest.mark.parametrize("component",r.PINS)
@pytest.mark.parametrize("deleted",[True,False])
def test_replace_only_verified_old_and_repeat(component,deleted,cloud,monkeypatch):
    h=Repair(component,cloud,monkeypatch,deleted)
    result=h.run()
    assert result["old_id"]==h.old_id and result["new_id"]==h.new_id and result["delete_event"]=="Stack-DELETE_COMPLETE"
    assert h.run()==result and h.ops==(["create"] if deleted else ["delete","create"])
    assert h.sim.row["start_epoch"]==START and h.sim.row["state"]=="armed"


@pytest.mark.parametrize("component",r.PINS)
def test_lost_response_and_adopt(component,cloud,monkeypatch):
    h=Repair(component,cloud,monkeypatch)
    h.stage="lost response"
    with pytest.raises(TimeoutError):h.run()
    assert h.sim.row[component+"_id"]==h.old_id and h.sim.row[component+"_repair"]["phase"]=="dispatch"
    assert h.run()["new_id"]==h.new_id and h.ops.count("create")==1


@pytest.mark.parametrize("when",["before create","after create"])
def test_cleaning_race(when,cloud,monkeypatch):
    h=Repair("bootstrap",cloud,monkeypatch)
    h.stage=when
    with pytest.raises(RuntimeError):h.run()
    row=h.sim.row
    stack=r.cleanup_resolve(h.sim.cfn,h.sim.c,r.guard.Journal(h.sim.table,h.sim.c),row,"bootstrap")
    if when=="before create":
        assert stack["StackId"]==h.old_id and stack["StackStatus"]=="DELETE_COMPLETE" and h.ops==["delete"]
    else:
        assert stack["StackId"]==row["bootstrap_id"]==h.new_id and row["bootstrap_repair"]["phase"]=="bound"


@pytest.mark.parametrize("issue",["foreign id","hash","failure","workload","runner","retained","survivor","denied","prior receipt","rollback failed"])
def test_repair_fails_closed(issue,cloud,monkeypatch):
    h=Repair("managed_data",cloud,monkeypatch)
    if issue=="foreign id":h.sim.row["managed_data_id"]=h.new_id
    if issue=="hash":h.sim.cfn.get_template.side_effect=lambda **kw:{"TemplateBody":"other"}
    if issue=="failure":h.history[-1]["ResourceStatusReason"]="cancelled for another reason"
    if issue=="workload":h.sim.row["application_intent"]=True
    if issue=="runner":h.sim.row["runner_provisioned"]=True
    if issue=="retained":h.resources[0].update(ResourceStatus="DELETE_SKIPPED",PhysicalResourceId="retained")
    if issue=="survivor":h.sim.services["kafka"].get_paginator.return_value.paginate.return_value=[
        {"ClusterInfoList":[{"ClusterName":"rd-"+SESSION,"State":"DELETING"}]}]
    if issue=="denied":h.sim.services["s3"].head_bucket.side_effect=error("403")
    if issue=="prior receipt":h.sim.services["s3"].get_paginator.return_value.paginate.side_effect=lambda **kw:[
        {"DeleteMarkers":[{"Key":f"runs/{SESSION}/managed-data/teardown.json"}]}]
    if issue=="rollback failed":h.old["StackStatus"]="ROLLBACK_FAILED"
    with pytest.raises((RuntimeError,ClientError)):h.run()
    assert not h.ops and "managed_data_repair" not in h.sim.row


def test_rotated_cleanup_accepts_bound_old_bootstrap_only(cloud,monkeypatch):
    h=Repair("bootstrap",cloud,monkeypatch)
    parent=h.sim.stacks["foundation"]
    r.guard.require_bootstrap(h.sim.cfn,h.sim.c,h.old,parent,h.sim.row)
    h.sim.row["bootstrap_template_sha256"]="0"*64
    with pytest.raises(RuntimeError,match="differs from reviewed"):
        r.guard.require_bootstrap(h.sim.cfn,h.sim.c,h.old,parent,h.sim.row)


def test_rejected_data_cleanup_never_generates_teardown_receipt(cloud,monkeypatch):
    h=Repair("managed_data",cloud,monkeypatch,deleted=True)
    h.sim.row["state"]="cleaning"
    original_paginator=h.paginator
    def paginate(name):
        if name=="list_stack_resources":
            p=MagicMock()
            p.paginate.side_effect=lambda StackName:[{"StackResourceSummaries":h.resources if StackName==h.old_id else []}]
            return p
        return original_paginator(name)
    h.sim.cfn.get_paginator.side_effect=paginate
    h.sim.cfn.delete_stack.side_effect=h.sim.delete
    monkeypatch.setattr(r.guard,"helper",h.sim.helper)
    r.guard.clean(h.aws,h.sim.c,r.guard.Journal(h.sim.table,h.sim.c),h.sim.row)
    assert "teardown" not in h.sim.events and "delete managed_data" not in h.sim.events
    assert not h.sim.objects and "delete foundation" in h.sim.events


def test_named_replacement_with_wrong_create_token_not_adopted(cloud,monkeypatch):
    h=Repair("bootstrap",cloud,monkeypatch)
    h.stage="lost response"
    with pytest.raises(TimeoutError):h.run()
    h.sim.row["state"]="cleaning"
    def paginate(name):
        pg=h.paginator(name)
        if name=="describe_stack_events":
            pg.paginate.side_effect=lambda StackName:[{"StackEvents":h.history if StackName==h.old_id else [
                dict(h.event("CREATE_IN_PROGRESS"),StackId=h.new_id,PhysicalResourceId=h.new_id,ClientRequestToken="unrelated")]}]
        return pg
    h.sim.cfn.get_paginator.side_effect=paginate
    with pytest.raises(RuntimeError,match="token mismatch"):
        r.cleanup_resolve(h.sim.cfn,h.sim.c,r.guard.Journal(h.sim.table,h.sim.c),h.sim.row,"bootstrap")
    assert h.sim.row["bootstrap_id"]==h.old_id


def test_cleaning_ambiguous_dispatch_cannot_assume_absence(cloud,monkeypatch):
    h=Repair("managed_data",cloud,monkeypatch)
    h.stage="lost response"
    with pytest.raises(TimeoutError):h.run()
    h.new=None
    h.sim.row["state"]="cleaning"
    with pytest.raises(RuntimeError,match="unresolved replacement dispatch"):
        r.cleanup_resolve(h.sim.cfn,h.sim.c,r.guard.Journal(h.sim.table,h.sim.c),h.sim.row,"managed_data")
    assert h.sim.row["managed_data_repair"]["phase"]=="dispatch"


def test_rotated_actual_source_requires_scheduler_proof_for_same_version(cloud,monkeypatch):
    import io
    from campaign import cleanup_archive
    aws=MagicMock()
    sts,s3,cb=MagicMock(),MagicMock(),MagicMock()
    aws.client.side_effect={"sts":sts,"s3":s3,"codebuild":cb}.__getitem__
    raw=cleanup_archive()
    c=dict(session=SESSION,account=ACCOUNT,bucket=BUCKET,bundle_version="new-v")
    smoke="drill-cleanup-"+SESSION+":"+COMMAND
    row=dict(bundle_sha256=r.digest(raw),scheduler_smoke=smoke)
    s3.get_object.side_effect=lambda **kw:dict(Body=io.BytesIO(raw),VersionId="new-v",ContentLength=len(raw))
    build=dict(id=smoke,projectName="drill-cleanup-"+SESSION,sourceVersion="new-v",buildStatus="SUCCEEDED",
               source={"location":BUCKET+"/control/cleanup.zip"})
    cb.batch_get_builds.return_value={"builds":[build]}
    monkeypatch.setattr(control,"verify_cloud_timer",lambda *args:None)
    r.bundle_proof(aws,c,row)
    build["sourceVersion"]="previous-v"
    with pytest.raises(RuntimeError,match="another bundle"):r.bundle_proof(aws,c,row)
