"""Exercise power transitions, identity binding and crash recovery without AWS."""
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
import sys
import time

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parent))
import runner_fence as f
from post_probe_evidence import seal
from repair_after_probe import APPROVED

OLD = "11111111-1111-4111-8111-111111111111"
NEW = "22222222-2222-4222-8222-222222222222"


class Sim:
    def __init__(self, monkeypatch):
        tag = APPROVED["session_id"]
        account = "123456789012"
        prefix = f"arn:aws:cloudformation:ap-northeast-2:{account}:stack/drill-"
        sid = lambda comp,gen: prefix+comp+"-"+tag+"/"+gen
        c = self.c = dict(account=account, session=tag, approval="SS0-20261124-local", run_id=APPROVED["run_id"],
                          stack_id=sid("foundation", OLD), bootstrap_id=sid("bootstrap", NEW),
                          start_epoch=int(time.time())-300, usdkrw=1600, bucket="test", bundle_version="v2")
        self.r = dict(session_id=tag, account=account, approval=c["approval"], run_id=c["run_id"], start_epoch=c["start_epoch"],
                      state="armed", bootstrap_id=c["bootstrap_id"], foundation_id=c["stack_id"], bundle_version="v2",
                      foundation_intent=True, bootstrap_intent=True, managed_data_intent=True, children_admitted=True,
                      managed_data_id=sid("managed-data",OLD))
        self.history = seal(dict(**APPROVED, foundation_id=c["stack_id"],bootstrap_id=c["bootstrap_id"],
                                 document_name="drill-bootstrap-"+tag),"history_sha256")
        self.identity = dict(instance_id=APPROVED["runner_id"],root_volume_id="vol-"+"a"*17,foundation_id=c["stack_id"],
                             eni_id="eni-original",image_id="ami-original",instance_profile_id="profile-original")
        self.state = "running"
        self.online = True
        self.sdk = Mock()
        self.ec2 = self.sdk.client.return_value
        self.ec2.stop_instances.side_effect=lambda **kw:self.transition(kw,"stopped","StoppingInstances")
        self.ec2.start_instances.side_effect=lambda **kw:self.transition(kw,"running","StartingInstances")
        self.table = self.sdk.resource.return_value.Table.return_value
        self.table.get_item.side_effect=lambda **kw: {"Item":deepcopy(self.r)}
        self.table.update_item.side_effect=self.cas
        self.archive=Mock(side_effect=lambda *args:deepcopy(self.history))
        self.timer=Mock()
        monkeypatch.setattr(f,"verify_history",self.archive)
        monkeypatch.setattr(f,"verify_cloud_timer",self.timer)
        monkeypatch.setattr(f,"machine",lambda *args: ({},dict(self.identity),self.state))
        monkeypatch.setattr(f.transport,"ssm_online",lambda *args: self.online)
        self.data=Mock()
        monkeypatch.setattr(f.transport,"check_data_stack",self.data)
        monkeypatch.setattr(f.transport,"document",Mock())
        self.f=f.Fence(self.sdk,c,Path("/private/proofs"))
        self.bind("bootstrap",sid("bootstrap", OLD),c["bootstrap_id"])

    def cas(self, Key, ConditionExpression, UpdateExpression, ExpressionAttributeNames, ExpressionAttributeValues):
        assert Key=={"session_id":self.c["session"]}
        names,vals=ExpressionAttributeNames,ExpressionAttributeValues
        for clause in ConditionExpression.split(" AND "):
            if clause.startswith("attribute_not_exists("):
                assert names[clause[21:-1]] not in self.r
            else:
                k,v=clause.split("=")
                assert self.r[names[k]]==vals[v]
        assert names[UpdateExpression.split()[1].split("=")[0]]=="runner_fence"
        self.r["runner_fence"]=deepcopy(vals[":new"])

    def transition(self, kwargs, state, field):
        node=self.identity["instance_id"]
        assert kwargs=={"InstanceIds":[node]}
        self.state=state
        return {field:[dict(InstanceId=node,CurrentState={"Name":state})]}

    def bind(self, comp, old, new):
        _,a,b=f.repair.PINS[comp]
        rec=dict(phase="bound",old_id=old,new_id=new,old_sha=a,new_sha=b,foundation_id=self.c["stack_id"],
                 token=f.repair.token(old,b),failure={"event_id":"failure"},delete_event="deleted")
        self.r.update({comp+"_repair":rec,comp+"_template_sha256":b,comp+"_id":new})
        if comp=="managed_data":
            rec["post_probe_evidence"]=seal(dict(self.history,old_data_id=old,root_volume_id=self.identity["root_volume_id"]),
                                            "evidence_sha256")

    def replacement(self):
        old=self.r["managed_data_id"]
        self.bind("managed_data",old,old.removesuffix(OLD)+NEW)


@pytest.fixture
def sim(monkeypatch): return Sim(monkeypatch)


def test_lifecycle_and_read_only_rejoin_after_application_admission(sim):
    r=sim.f.run("stop")
    assert r["phase"]=="stopped" and r["root_volume_id"]==sim.identity["root_volume_id"]
    assert sim.f.run("stop")==r
    sim.ec2.stop_instances.assert_called_once()
    sim.replacement()
    ready=sim.f.run("resume")
    assert ready["phase"]=="resumed" and ready["managed_data_id"]==sim.r["managed_data_id"]
    assert sim.data.call_args.args[-1]=={"CREATE_COMPLETE","CREATE_IN_PROGRESS"}
    sim.r["application_intent"]=True
    sim.archive.reset_mock()
    assert sim.f.run("resume")==ready
    sim.archive.assert_not_called()
    sim.ec2.start_instances.assert_called_once()
    sim.ec2.send_command.assert_not_called()


@pytest.mark.parametrize("action",["stop","resume"])
def test_lost_ec2_response_rejoins_same_host(sim,action):
    if action=="resume":
        sim.f.run("stop")
        sim.replacement()
    name="stop_instances" if action=="stop" else "start_instances"
    call=getattr(sim.ec2,name)
    submit=call.side_effect
    def lost(**kw):
        submit(**kw)
        raise TimeoutError("lost EC2 response")
    call.side_effect=lost
    with pytest.raises(TimeoutError):
        sim.f.run(action)
    assert sim.r["runner_fence"]["phase"]==("stopping" if action=="stop" else "resuming")
    sim.f.run(action)
    call.assert_called_once()


@pytest.mark.parametrize("problem",["intent","dispatch","history","timer","not online","prior repair"])
def test_stop_refuses_before_power_change(sim,problem):
    if problem=="intent": sim.r["application_intent"]=True
    if problem=="dispatch": sim.r["runner_dispatch"]={"phase":"sending"}
    if problem=="history": sim.archive.side_effect=ValueError("unexpected third command")
    if problem=="timer": sim.timer.side_effect=ValueError("timer disabled")
    if problem=="not online": sim.online=False
    if problem=="prior repair": sim.r["managed_data_repair"]={}
    with pytest.raises(ValueError):
        sim.f.run("stop")
    assert "runner_fence" not in sim.r
    sim.ec2.stop_instances.assert_not_called()


@pytest.mark.parametrize("problem",["not bound","stack rolled back","wrong root","wrong eni","history changed","wrong generation","missing proof"])
def test_resume_refuses_before_start(sim,problem):
    sim.f.run("stop")
    sim.replacement()
    rec=sim.r["managed_data_repair"]
    if problem=="not bound": rec["phase"]="dispatch"
    if problem=="stack rolled back": sim.data.side_effect=ValueError("rollback")
    if problem=="wrong root": sim.identity["root_volume_id"]="vol-other"
    if problem=="wrong eni": sim.identity["eni_id"]="eni-other"
    if problem=="history changed": sim.history["history_sha256"]="0"*64
    if problem=="wrong generation": sim.r["managed_data_id"]=rec["old_id"]
    if problem=="missing proof": del rec["post_probe_evidence"]
    with pytest.raises((ValueError, RuntimeError, KeyError)):
        sim.f.run("resume")
    assert sim.r["runner_fence"]["phase"]=="stopped"
    sim.ec2.start_instances.assert_not_called()


def test_fence_cas_excludes_concurrent_transport(sim):
    before=sim.f.row()
    sim.r["runner_dispatch"]={"phase":"staging"}
    with pytest.raises(AssertionError):
        sim.f.cas(before,{"phase":"stopping"})
    assert "runner_fence" not in sim.r
    sim.ec2.stop_instances.assert_not_called()


@pytest.fixture
def physical(monkeypatch):
    c = dict(account="123456789012", session="drill-example", approval="local", stack_id="foundation")
    tags = [{"Key":k, "Value":v} for k,v in dict(Project="eks-kafka-recovery-drill", Component="foundation",
                                                  Session=c["session"], Approval=c["approval"]).items()]
    node, root = "i-"+"a"*17, "vol-"+"b"*17
    out = dict(ImageId="ami-source", VpcId="vpc-one", WorkloadSubnetAId="subnet-private", RunnerSecurityGroupId="sg-runner")
    host = dict(InstanceId=node, Tags=tags, RootDeviceType="ebs", ImageId=out["ImageId"],
                MetadataOptions={"HttpEndpoint":"enabled"}, RootDeviceName="/dev/xvda", State={"Name":"stopped"},
                BlockDeviceMappings=[{"DeviceName":"/dev/xvda", "Ebs":{"Status":"attached", "VolumeId":root}}],
                NetworkInterfaces=[{"NetworkInterfaceId":"eni-primary", "Attachment":{"AttachmentId":"attach-one"}}],
                PrivateIpAddress="10.1.2.3", IamInstanceProfile={"Id":"profile-id", "Arn":"profile-arn"})
    volume = dict(VolumeId=root, Encrypted=True, State="in-use", Tags=tags,
                  Attachments=[{"Device":"/dev/xvda", "State":"attached", "InstanceId":node}])
    eni = dict(NetworkInterfaceId="eni-primary", OwnerId=c["account"], Status="in-use", TagSet=tags,
               VpcId=out["VpcId"], SubnetId=out["WorkloadSubnetAId"], PrivateIpAddress=host["PrivateIpAddress"],
               Groups=[{"GroupId":out["RunnerSecurityGroupId"]}],
               Attachment=dict(InstanceId=node, DeviceIndex=0, Status="attached", AttachmentId="attach-one"))
    sdk = Mock()
    client = sdk.client.return_value
    client.describe_volumes.return_value = {"Volumes":[volume]}
    client.describe_network_interfaces.return_value = {"NetworkInterfaces":[eni]}
    monkeypatch.setattr(f.transport, "runner_instance", lambda *args: (out, host))
    return SimpleNamespace(sdk=sdk, c=c, host=host, volume=volume, eni=eni, node=node, root=root)


def test_physical_binding_includes_persistent_root_eni_and_profile(physical):
    p = physical
    _, evidence, state = f.machine(p.sdk, p.c)
    assert state == "stopped"
    assert evidence == dict(foundation_id="foundation", instance_id=p.node, root_volume_id=p.root, image_id="ami-source",
                            eni_id="eni-primary", eni_attachment_id="attach-one", private_ip="10.1.2.3",
                            instance_profile_id="profile-id", instance_profile_arn="profile-arn")
    p.sdk.client.return_value.describe_volumes.assert_called_once_with(VolumeIds=[p.root])


@pytest.mark.parametrize("drift", ["root device", "root owner", "volume", "encryption", "attached host", "eni attachment",
                                   "eni owner", "public eni", "eni sg", "image"])
def test_physical_binding_rejects_drift(physical, drift):
    p = physical
    if drift == "root device": p.host["RootDeviceType"] = "instance-store"
    if drift == "root owner": p.volume["Tags"] = []
    if drift == "volume": p.volume["VolumeId"] = "vol-"+"c"*17
    if drift == "encryption": p.volume["Encrypted"] = False
    if drift == "attached host": p.volume["Attachments"][0]["InstanceId"] = "foreign-node"
    if drift == "eni attachment": p.eni["Attachment"]["AttachmentId"] = "foreign-attachment"
    if drift == "eni owner": p.eni["OwnerId"] = "000000000000"
    if drift == "public eni": p.eni["Association"] = {"PublicIp":"192.0.2.1"}
    if drift == "eni sg": p.eni["Groups"] = [{"GroupId":"foreign"}]
    if drift == "image": p.host["ImageId"] = "foreign-image"
    with pytest.raises(ValueError):
        f.machine(p.sdk,p.c)


def test_recovery_uses_fresh_ssm_heartbeat_without_a_probe():
    from datetime import datetime, timezone
    sdk = Mock()
    client = sdk.client.return_value
    node = "i-"+"c"*17
    info = dict(InstanceId=node, PlatformType="Linux", AgentVersion="3.3.2746.0", PingStatus="Online",
                LastPingDateTime=datetime.fromtimestamp(101, timezone.utc))
    client.describe_instance_information.return_value = {"InstanceInformationList":[info]}
    assert not f.transport.ssm_online(sdk,node,102)
    assert f.transport.ssm_online(sdk,node,101)
    info["PingStatus"] = "ConnectionLost"
    assert not f.transport.ssm_online(sdk,node,101)
    info["PlatformType"] = "Windows"
    with pytest.raises(ValueError):
        f.transport.ssm_online(sdk,node,101)
    client.send_command.assert_not_called()
