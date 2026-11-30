"""Exercise the post-probe operator against isolated AWS clients; no credentials or SDK sessions."""
from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import sys
import time
from unittest.mock import MagicMock
from zipfile import ZipFile

import pytest
from boto3.dynamodb.types import TypeSerializer
from botocore.exceptions import ClientError

sys.path.insert(0,str(Path(__file__).parent))
import repair_after_probe as op
from control import expected_schedule

ACCOUNT="123456789012"
GEN="aaaa1111-aaaa-4111-8111-aaaaaaaaaaaa"
NEW="bbbb2222-bbbb-4222-8222-bbbbbbbbbbbb"


class Cloud:
    """Run the real timing, original-template, cleanup-bundle and token checks."""
    def __init__(self):
        session=op.APPROVED["session_id"]
        def arn(name,gen):
            return f"arn:aws:cloudformation:{op.guard.REGION}:{ACCOUNT}:stack/drill-{name}-{session}/{gen}"
        fid,old,bs=arn("foundation",GEN),arn("managed-data",op.OLD_GENERATION),arn("bootstrap",NEW)
        self.c=dict(account=ACCOUNT,session=session,approval="SS0-20261124-review",run_id="pair01",stack_id=fid,
                    managed_data_id=old,bootstrap_id=bs,bucket="test-session-storage",bundle_version="rotate-v2",
                    start_epoch=int(time.time())-20,usdkrw=1600)
        self.proof=dict(op.APPROVED,foundation_id=fid,bootstrap_id=bs,document_name="drill-bootstrap-"+session)
        self.proof["history_sha256"]=op.signed_fields(self.proof,"history_sha256")
        self.history=deepcopy(self.proof)
        self.proof.update(old_data_id=old,root_volume_id="vol-12345678")
        self.proof["evidence_sha256"]=op.signed_fields(self.proof,"evidence_sha256")
        cleanup_name="drill-cleanup-"+session
        fence=dict(phase="stopped",foundation_id=fid,instance_id=op.APPROVED["runner_id"],root_volume_id="vol-12345678",
                   history_sha256=self.history["history_sha256"],install_command_id=op.APPROVED["install_command_id"],
                   probe_command_id=op.APPROVED["probe_command_id"],eni_id="eni-123")
        self.row=dict(session_id=session,account=ACCOUNT,approval=self.c["approval"],start_epoch=self.c["start_epoch"],
            run_id="pair01",foundation_id=fid,foundation_intent=True,children_admitted=True,state="armed",
            managed_data_intent=True,managed_data_id=old,managed_data_template_sha256=op.repair.PINS[op.COMPONENT][1],
            bootstrap_id=bs,bootstrap_template_sha256=op.repair.PINS["bootstrap"][2],bootstrap_repair=dict(phase="bound",new_id=bs),
            prior_bundle_version="v1",bundle_version="rotate-v2",scheduler_smoke=cleanup_name+":"+GEN,runner_fence=fence)
        self.services={name:MagicMock() for name in ("sts","s3","cloudformation","ec2","dynamodb","scheduler","codebuild")}
        self.aws=MagicMock()
        self.aws.client.side_effect=self.services.__getitem__
        self.table=self.aws.resource.return_value.Table.return_value
        self.table.get_item.side_effect=lambda **kw:{"Item":deepcopy(self.row)}
        self.table.update_item.side_effect=self.update
        self.services["sts"].get_caller_identity.return_value={"Account":ACCOUNT}
        self.services["dynamodb"].get_item.side_effect=lambda **kw:{"Item":{k:TypeSerializer().serialize(v) for k,v in self.row.items()}}
        project=dict(arn=f"arn:aws:codebuild:{op.guard.REGION}:{ACCOUNT}:project/{cleanup_name}",
            sourceVersion=self.row["bundle_version"],source=dict(type="S3",location=self.c["bucket"]+"/control/cleanup.zip",
                buildspec="buildspec.yml"),timeoutInMinutes=120,concurrentBuildLimit=1)
        self.services["codebuild"].batch_get_projects.return_value={"projects":[project]}
        self.services["codebuild"].batch_get_builds.return_value={"builds":[dict(id=self.row["scheduler_smoke"],
            projectName=cleanup_name,sourceVersion=self.c["bundle_version"],source=project["source"],buildStatus="SUCCEEDED")]}
        self.services["scheduler"].get_schedule.return_value=dict(State="ENABLED",Name=cleanup_name,
            ScheduleExpression=expected_schedule(self.c["start_epoch"]),ScheduleExpressionTimezone="UTC",
            FlexibleTimeWindow={"Mode":"OFF"},Target=dict(Arn="arn:aws:scheduler:::aws-sdk:codebuild:startBuild",
                                                       Input=json.dumps({"ProjectName":cleanup_name})))
        buf=BytesIO()
        with ZipFile(buf,"w") as z:
            for path in ("coordinator/cleanup.py","coordinator/repair_bootstrap.py",*(v[0] for v in op.repair.PINS.values())):
                z.write(op.repair.ROOT/path,"platform/recovery-drill/"+path)
        archive=buf.getvalue()
        self.row["bundle_sha256"]=op.sha(archive)
        self.services["s3"].get_object.side_effect=lambda **kw:dict(Body=BytesIO(archive),ContentLength=len(archive),
                                                                    VersionId=self.row["bundle_version"])
        base=dict(SessionId=session,ApprovalId=self.c["approval"],ExpectedAccountId=ACCOUNT)
        out={k:k for k in ("VpcId","WorkloadSubnetAId","WorkloadSubnetBId","MskSubnetCId","RunnerSecurityGroupId","KmsKeyArn")}
        out.update(FoundationStackId=fid,RunnerRoleArn=f"arn:aws:iam::{ACCOUNT}:role/runner")
        params=dict(base,**out,RunId="pair01")
        def stack(sid,component,status):
            tags=dict(Project=op.guard.PROJECT,Session=session,Approval=self.c['approval'],Component=component,
                      SessionStartedEpoch=str(self.c['start_epoch']))
            return dict(StackId=sid, StackName=sid.split('/')[-2], StackStatus=status,Tags=[dict(Key=k,Value=v) for k,v in tags.items()],
                        Parameters=[dict(ParameterKey=k,ParameterValue=v) for k,v in params.items()])
        self.old=stack(old,"managed-data","DELETE_COMPLETE")
        self.foundation=stack(fid,"foundation","CREATE_COMPLETE")
        self.foundation["Outputs"]=[dict(OutputKey=k,OutputValue=v) for k,v in out.items()]
        self.new_id=arn("managed-data",NEW)
        self.new=None
        self.cf=self.services["cloudformation"]
        self.cf.describe_stacks.side_effect=self.describe
        path,_,_=op.repair.PINS[op.COMPONENT]
        body=(op.repair.ROOT/path).read_text()
        past=body.replace("QueueTimeoutMinutes: 15","QueueTimeoutMinutes: 5").replace(
            "Type: AWS::MSK::Cluster\n    DependsOn: Application","Type: AWS::MSK::Cluster")
        self.cf.get_template.side_effect=lambda StackName,TemplateStage:{"TemplateBody":past if StackName==old else body}
        self.cf.get_paginator.side_effect=self.paginator
        self.cf.describe_stack_resource.return_value={"StackResourceDetail":dict(StackId=fid,LogicalResourceId="RunnerInstance",
                                     ResourceType="AWS::EC2::Instance",PhysicalResourceId=fence["instance_id"])}
        self.cf.create_stack.side_effect=self.create
        self.ec2_state="stopped"
        self.services["ec2"].describe_instances.side_effect=lambda **kw:{"Reservations":[dict(OwnerId=ACCOUNT,Instances=[
            dict(InstanceId=fence["instance_id"],State={"Name":self.ec2_state},RootDeviceName="/dev/xvda",
                 BlockDeviceMappings=[dict(DeviceName="/dev/xvda",Ebs={"VolumeId":"vol-12345678"})])])]}
        self.actions=[]
        self.mode=None
        self.audits=0

    def describe(self,StackName):
        for st in (self.old,self.foundation,self.new):
            if st and (StackName==st["StackId"] or (StackName==st["StackName"] and st["StackStatus"]!="DELETE_COMPLETE")):
                return {"Stacks":[deepcopy(st)]}
        raise ClientError({"Error":{"Code":"ValidationError","Message":f"Stack with id {StackName} does not exist"}},"DescribeStacks")

    def paginator(self,name):
        pg=MagicMock()
        if name=="list_stack_resources":
            pg.paginate.return_value=[{"StackResourceSummaries":[dict(LogicalResourceId="Application",ResourceType="AWS::EMRServerless::Application",
                ResourceStatus="DELETE_COMPLETE")]}]
        else:
            assert name=="describe_stack_events"
            def history(StackName):
                events=[dict(StackId=StackName,ResourceType="AWS::CloudFormation::Stack",LogicalResourceId="Root",
                             PhysicalResourceId=StackName,ResourceStatus=st,EventId=st) for st in
                        ("CREATE_IN_PROGRESS","ROLLBACK_FAILED","DELETE_COMPLETE")]
                if StackName==self.old["StackId"]:
                    events.append(dict(StackId=StackName,ResourceType="AWS::EMRServerless::Application",LogicalResourceId="Application",
                                      ResourceStatus="CREATE_FAILED",EventId="queue",ResourceStatusReason="QueueTimeoutMinutes range 15 - 1440"))
                else:
                    events=events[:1]
                    events[0]["ClientRequestToken"]=self.row[op.RECORD]["token"] if self.mode!="wrong token" else "foreign"
                return [{"StackEvents":events}]
            pg.paginate.side_effect=history
        return pg

    def create(self,**req):
        assert self.new is None and self.row[op.RECORD]["phase"]=="dispatch" and req["ClientRequestToken"]==self.row[op.RECORD]["token"]
        self.actions.append("create")
        self.new=dict(self.old,StackId=self.new_id,StackStatus="CREATE_IN_PROGRESS")
        if self.mode=="lost":
            raise TimeoutError("CreateStack response lost")
        if self.mode=="cleanup after send":
            self.row["state"]="cleaning"
        return {"StackId":self.new_id}

    def update(self,**kw):
        v=kw["ExpressionAttributeValues"]
        if ":ret" in v:
            assert self.row[op.RECORD]==v[":dis"]
            self.row[op.RECORD]=deepcopy(v[":ret"])
            self.actions.append("cancel unsent")
        elif ":clean" in v and ":bound" in v:
            assert self.row[op.RECORD]==v[":prev"] and self.row["state"]=="cleaning"
            self.row.update(managed_data_repair=deepcopy(v[":bound"]),managed_data_id=v[":new"],managed_data_template_sha256=v[":newsha"])
        else:
            cond=kw["ConditionExpression"]
            assert all(term in cond for term in ("runner_fence=:fence","attribute_not_exists(runner_dispatch)",
                       "scheduler_smoke=:smoke","attribute_not_exists(application_intent)","managed_data_template_sha256=:oldsha"))
            assert v[":fence"]==self.row["runner_fence"] and self.row["state"]=="armed" and "runner_dispatch" not in self.row
            assert self.row.get(op.RECORD)==v.get(":previous")
            self.row[op.RECORD]=deepcopy(v[":record"])
            phase=v[":record"]["phase"]
            self.actions.append(phase)
            if phase=="bound":
                self.row.update(managed_data_id=v[":new"],managed_data_template_sha256=v[":newsha"])
            if phase=="dispatch" and self.mode=="cleanup before send":
                self.row["state"]="cleaning"
        return {"Attributes":deepcopy(self.row)}

    def audit(self,aws,c,row,proof_dir):
        self.audits+=1
        self.actions.append("audit")
        result=deepcopy(self.proof)
        if self.audits==2:
            if self.mode=="proof change":
                result["probe_version_id"]="different"
            if self.mode=="restart":
                self.ec2_state="running"
            if self.mode=="dispatch reservation":
                self.row["runner_dispatch"]={"op":"racing"}
            if self.mode=="fence replaced":
                self.row["runner_fence"]["eni_id"]="changed"
        return result

    def run(self):
        return op.recover(self.aws,self.c,"a"*64,Path("private"),self.audit,lambda *args:deepcopy(self.history))


def test_exactly_two_audits_create_and_return_before_service_ready():
    h=Cloud()
    record=h.run()
    assert h.actions==["audit","retiring","audit","dispatch","create","bound"]
    assert record["new_id"]==h.new_id and record["post_probe_evidence"]==h.proof and record["prior_receipt_sha256"]=="a"*64
    assert h.new["StackStatus"]=="CREATE_IN_PROGRESS"
    prior=deepcopy(h.actions)
    assert h.run()==record and h.actions==prior
    h.cf.get_waiter.assert_not_called()


@pytest.mark.parametrize("change",["proof change","restart","fence replaced","dispatch reservation"])
def test_second_check_fails_before_dispatch(change):
    h=Cloud();h.mode=change
    with pytest.raises(RuntimeError):h.run()
    assert h.row[op.RECORD]["phase"]=="retiring" and "create" not in h.actions


def test_lost_reply_adopts_one_token_without_requiring_old_absence_again():
    h=Cloud();h.mode="lost"
    with pytest.raises(TimeoutError):h.run()
    assert h.row[op.RECORD]["phase"]=="dispatch"
    assert h.run()["new_id"]==h.new_id and h.audits==2 and h.actions.count("create")==1


def test_foreign_token_after_lost_reply_denies_adoption():
    h=Cloud();h.mode="lost"
    with pytest.raises(TimeoutError):h.run()
    h.mode="wrong token"
    with pytest.raises(RuntimeError,match="token mismatch"):h.run()
    assert h.row["managed_data_id"]==h.old["StackId"]


def test_cleanup_claim_pre_send_has_terminal_old_receipt_and_no_create():
    h=Cloud();h.mode="cleanup before send"
    with pytest.raises(RuntimeError):h.run()
    assert h.row[op.RECORD]["phase"]=="retiring" and h.actions[-1]=="cancel unsent" and "create" not in h.actions


def test_cleanup_after_send_can_adopt_using_frozen_resolver():
    h=Cloud();h.mode="cleanup after send"
    with pytest.raises(RuntimeError):h.run()
    c=dict(h.c,start=h.c["start_epoch"])
    new=op.repair.cleanup_resolve(h.cf,c,op.guard.Journal(h.table,c),h.row,"managed_data")
    assert new["StackId"]==h.new_id and h.row[op.RECORD]["post_probe_evidence"]==h.proof


@pytest.mark.parametrize("field,val", [("phase","running"),("instance_id","i-other"),("root_volume_id","vol-other"),
                                      ("history_sha256","f"*64),("probe_command_id",GEN)])
def test_wrong_fence_cannot_claim_initial_record(field,val):
    h=Cloud();h.row["runner_fence"][field]=val
    with pytest.raises(RuntimeError):h.run()
    assert op.RECORD not in h.row and h.new is None


def test_original_local_receipt_bytes_survive_refresh_and_retry():
    original=b'{ "managed_data_id":"old", "other": true }\n'
    old={"managed_data_id":"old","other":True}
    assert op.prior_receipt(old,original)==original
    current=dict(post_probe_prior_receipt_json=original.decode(),managed_data_id="replacement",
                 managed_data_repair={"old_id":"old","prior_receipt_sha256":op.sha(original)})
    assert op.prior_receipt(current,json.dumps(current).encode())==original
    current["post_probe_prior_receipt_json"]+=" "
    with pytest.raises(RuntimeError):op.prior_receipt(current,b"irrelevant")


def test_normal_receipt_entry_point_refreshes_bound_arn_and_preserves_proof_directory(tmp_path):
    h=Cloud()
    path=tmp_path/"receipt.json"
    raw=(json.dumps(h.c,indent=3)+"\n").encode()
    path.write_bytes(raw)
    path.chmod(0o600)
    proofs=tmp_path/"proofs"
    proofs.mkdir(mode=0o700)
    read_history=lambda *args:deepcopy(h.history)
    assert op.run_from_receipt(h.aws,path,proofs,h.audit,read_history)==h.new_id
    result=op.read_receipt(path)
    assert result["managed_data_id"]==h.new_id and result["post_probe_prior_receipt_json"].encode()==raw
    assert result[op.RECORD]["prior_receipt_sha256"]==op.sha(raw)
    assert result[op.RECORD]==h.row[op.RECORD] and not list(proofs.iterdir())
    bound_bytes=path.read_bytes()
    assert op.run_from_receipt(h.aws,path,proofs,h.audit,read_history)==h.new_id
    assert path.read_bytes()==bound_bytes and h.actions.count("create")==1


def test_prior_source_proof_cannot_silently_change_between_admissions():
    h=Cloud()
    def race(aws,c,row,d):
        proof=h.audit(aws,c,row,d)
        if h.audits==2:
            h.row["scheduler_smoke"]="different-build"
        return proof
    with pytest.raises(RuntimeError,match="admission changed"):
        op.recover(h.aws,h.c,"a"*64,Path("readonly"),race,lambda *args:h.history)
    assert h.row[op.RECORD]["phase"]=="retiring" and h.new is None
