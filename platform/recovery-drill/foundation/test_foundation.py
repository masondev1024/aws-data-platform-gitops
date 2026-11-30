"""Offline contract and refusal tests for the paid foundation."""
import argparse
import base64
import gzip
import json
from pathlib import Path
import sys
import time

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import guard


class TemplateLoader(yaml.SafeLoader):
    pass


def intrinsic(loader, name, node):
    value = loader.construct_sequence(node) if isinstance(node, yaml.SequenceNode) else loader.construct_scalar(node)
    return {name: value}


TemplateLoader.add_multi_constructor("!", intrinsic)
ROOT = Path(__file__).resolve().parent
TEMPLATE = yaml.load((ROOT / "template.yaml").read_text(), Loader=TemplateLoader)
R = TEMPLATE["Resources"]
ACCOUNT = "123456789012"
SESSION = "recovery-test"
APPROVAL = "SS0-20261124-dryrun"
START = 1795450000
STACK = f"arn:aws:cloudformation:{guard.REGION}:{ACCOUNT}:stack/drill-foundation-{SESSION}/12345678-1234-4234-8234-123456789abc"
TAGS = {**guard.BASE_TAGS, "Session": SESSION, "Approval": APPROVAL}
AZ = ["ap-northeast-2" + c for c in "acb"]
AMI = "ami-0123456789abcdef0"
ARGS = argparse.Namespace(account=ACCOUNT, session_id=SESSION, approval_id=APPROVAL, stack_id=STACK,
                          session_start_epoch=START, az_a=AZ[0], az_b=AZ[1], az_c=AZ[2])


def props(r):
    return R[r]["Properties"]


def test_resource_contract_and_costed_topology():
    assert {k: v["Type"] for k, v in R.items()} == guard.resource_types()
    assert set(TEMPLATE["Outputs"]) == guard.OUTPUT_KEYS
    for z in "AB":
        assert props("NatGateway" + z)["SubnetId"] == {"Ref": "PublicSubnet" + z}
        assert props("WorkerDefaultRoute" + z)["NatGatewayId"] == {"Ref": "NatGateway" + z}
        assert props("WorkloadSubnet" + z + "Association")["RouteTableId"] == {"Ref": "WorkerRouteTable" + z}
        assert props("DbSubnet" + z + "Association")["RouteTableId"] == {"Ref": "IsolatedRouteTable"}
    assert props("MskSubnetCAssociation")["RouteTableId"] == {"Ref": "IsolatedRouteTable"}
    assert all(props("WorkloadSubnet" + z)["AvailabilityZone"] == {"Ref": "AvailabilityZone" + z} for z in "AB")
    assert props("MskSubnetC")["AvailabilityZone"] == {"Ref": "AvailabilityZoneC"}
    assert len({props(s)["CidrBlock"] for s in guard.SUBNETS}) == 7
    assert all(props(s)["MapPublicIpOnLaunch"] is False for s in guard.SUBNETS)
    defaults = [p["Properties"] for p in R.values() if p["Type"] == "AWS::EC2::Route"]
    assert len(defaults) == 3 and {"Ref": "IsolatedRouteTable"} not in [p["RouteTableId"] for p in defaults]
    assert not any(v["Type"] == "AWS::EC2::VPCEndpoint" for v in R.values())


def test_private_instances_key_and_creation_signals():
    launch = props("HostLaunchTemplate")["LaunchTemplateData"]
    assert launch["InstanceType"] == guard.HOST_TYPE and launch["ImageId"] == {"Ref": "ImageId"}
    assert launch["MetadataOptions"]["HttpTokens"] == "required"
    assert launch["CreditSpecification"]["CpuCredits"] == "standard"
    assert launch["BlockDeviceMappings"][0]["Ebs"] == {
        "Encrypted": True, "VolumeType": "gp3", "VolumeSize": 8, "DeleteOnTermination": True}
    for host in guard.HOSTS:
        nic, = props(host)["NetworkInterfaces"]
        assert nic["AssociatePublicIpAddress"] is False and nic["DeleteOnTermination"] is True
        assert R[host]["CreationPolicy"]["ResourceSignal"]["Count"] == 1
    assert props("RunnerInstance")["NetworkInterfaces"][0]["PrivateIpAddress"] + "/32" == props("ProbeSecurityGroup")["SecurityGroupIngress"][0]["CidrIp"]
    assert "SecurityGroupIngress" not in props("RunnerSecurityGroup") and "IamInstanceProfile" not in props("ProbeInstance")
    assert "ProbeInstance" in R["RunnerInstance"]["DependsOn"]
    assert R["FoundationKey"]["DeletionPolicy"] == "Delete" and props("FoundationKey")["PendingWindowInDays"] == 7
    assert props("FoundationKey")["KeySpec"] == "SYMMETRIC_DEFAULT" and props("FoundationKey")["EnableKeyRotation"]


def fake_inputs():
    return {"describe-availability-zones": {"AvailabilityZones": [dict(RegionName=guard.REGION, ZoneName=z,
                State="available", ZoneType="availability-zone", OptInStatus="opt-in-not-required") for z in AZ]},
            "describe-instance-type-offerings": {"InstanceTypeOfferings": [dict(InstanceType=guard.HOST_TYPE,
                LocationType="availability-zone", Location=z) for z in AZ[:2]]},
            "describe-instance-types": {"InstanceTypes": [dict(InstanceType=guard.HOST_TYPE,
                ProcessorInfo=dict(SupportedArchitectures=["x86_64"]), SupportedRootDeviceTypes=["ebs"],
                SupportedVirtualizationTypes=["hvm"])]},
            "get-parameter": {"Parameter": {"Value": AMI}},
            "describe-images": {"Images": [dict(ImageId=AMI, State="available", Public=True, Architecture="x86_64",
                VirtualizationType="hvm", RootDeviceType="ebs", RootDeviceName="/dev/xvda",
                Name="al2023-ami-2023.test-kernel-6.18-x86_64",
                BlockDeviceMappings=[dict(DeviceName="/dev/xvda", Ebs={"VolumeSize": 8})])]}}


def test_pinned_prepare_packages_local_guard_and_source_without_mutating():
    replies = fake_inputs()
    request = guard.prepare(lambda service, op, *args: replies[op], ARGS, TAGS, START + 60)
    assert request["StackName"] == guard.stack_name(SESSION)
    assert {p["ParameterKey"]: p["ParameterValue"] for p in request["Parameters"]}["ImageId"] == AMI
    assert request["TimeoutInMinutes"] == 45 and request["OnFailure"] == "ROLLBACK"
    t = yaml.load(request["TemplateBody"], Loader=TemplateLoader)
    user_data = t["Resources"]["RunnerInstance"]["Properties"]["UserData"]["Fn::Base64"]["Sub"]
    import re
    packed = re.findall(r"printf %s '([A-Za-z0-9+/=]+)'", user_data)
    assert [gzip.decompress(base64.b64decode(data)) for data in packed] == [
        (ROOT / "guard.py").read_bytes(), (ROOT / "template.yaml").read_bytes()]
    assert len(user_data.encode()) < 16384
    assert "source_address=('10.84.16.10', 0)" in user_data


@pytest.mark.parametrize("fault", ["cutoff", "future", "duplicate-az", "offering", "arch", "image-arch", "image-size", "ami-name"])
def test_no_paid_request_for_bad_window_or_host(fault):
    f, args, now = fake_inputs(), argparse.Namespace(**vars(ARGS)), START
    if fault == "cutoff":
        now += 6 * 3600
    elif fault == "future":
        now -= 1
    elif fault == "duplicate-az":
        args.az_c = args.az_a
    elif fault == "offering":
        f["describe-instance-type-offerings"]["InstanceTypeOfferings"].pop()
    elif fault == "arch":
        f["describe-instance-types"]["InstanceTypes"][0]["ProcessorInfo"]["SupportedArchitectures"] = ["arm64"]
    elif fault == "image-arch":
        f["describe-images"]["Images"][0]["Architecture"] = "arm64"
    elif fault == "image-size":
        f["describe-images"]["Images"][0]["BlockDeviceMappings"][0]["Ebs"]["VolumeSize"] = 20
    else:
        f["describe-images"]["Images"][0]["Name"] = "al2023-ami-minimal-2023.test-x86_64"
    with pytest.raises(ValueError):
        guard.prepare(lambda service, op, *args: f[op], args, TAGS, now)


def test_foundation_creation_timeout_uses_remaining_r3_work_minutes():
    f = fake_inputs()
    request = guard.prepare(lambda service, op, *args: f[op], ARGS, TAGS, START + 6*3600 - 125)
    assert request["TimeoutInMinutes"] == 2
    with pytest.raises(ValueError, match="insufficient time"):
        guard.prepare(None, ARGS, TAGS, START + 6*3600 - 59)


def stack():
    return {"StackId": STACK, "StackName": guard.stack_name(SESSION), "StackStatus": "CREATE_COMPLETE",
            "Tags": [{"Key": k, "Value": v} for k,v in {**TAGS, "SessionStartedEpoch": str(START)}.items()]}


def test_stack_name_is_not_an_identity():
    srv = stack()
    aws = lambda *args: {"Stacks": [srv]}
    assert guard.checked_stack(aws, ARGS, TAGS)["StackId"] == STACK
    for wrong in (guard.stack_name(SESSION), STACK.replace(ACCOUNT, "999999999999"), STACK.replace(SESSION, "other")):
        with pytest.raises(ValueError):
            guard.stack_arn(wrong, ACCOUNT, SESSION)
    srv["Tags"][0]["Value"] = "foreign"
    with pytest.raises(ValueError):
        guard.checked_stack(aws, ARGS, TAGS)


def cleanup_replies():
    rows = [dict(LogicalResourceId=k, ResourceType=t, ResourceStatus="CREATE_COMPLETE", PhysicalResourceId=k)
            for k,t in guard.resource_types().items()]
    return {"list-stack-resources": {"StackResourceSummaries": rows}, "describe-security-groups": {"SecurityGroups": [
            {"VpcId":"Vpc", "GroupId":"default-sg", "GroupName":"default"}]},
            "describe-subnets": {"Subnets":[{"VpcId":"Vpc", "SubnetId":"DbSubnetA"}]},
            "describe-nat-gateways": {"NatGateways":[{"VpcId":"Vpc", "State":"available", "NatGatewayId":"NatGatewayA",
                                                       "NatGatewayAddresses":[{"NetworkInterfaceId":"eni-nat"}]}]},
            "describe-instances": {"Reservations":[{"Instances":[{"InstanceId":"RunnerInstance","VpcId":"Vpc",
                "NetworkInterfaces":[{"NetworkInterfaceId":"eni-runner","Attachment":{"DeviceIndex":0,"DeleteOnTermination":True}}]}]}]},
            "describe-network-interfaces": {"NetworkInterfaces":[{"VpcId":"Vpc","NetworkInterfaceId":"eni-nat"},
                                                                  {"VpcId":"Vpc","NetworkInterfaceId":"eni-runner"}]},
            "list-grants":{"Grants":[]}, "list-attached-role-policies":{"AttachedPolicies":[]},
            "list-role-policies":{"PolicyNames":["AgentChannels","InspectFoundation"]}}


@pytest.mark.parametrize("fault", [None,"foreign-eni","foreign-sg","foreign-subnet","foreign-nat","key-grant",
                                   "managed-policy","inline-policy","new-resource","missing-resource","busy"])
def test_cleanup_handoff_is_read_only_and_refuses_live_dependencies(fault):
    f, srv = cleanup_replies(), stack()
    if fault == "foreign-eni":
        f["describe-network-interfaces"]["NetworkInterfaces"].append(dict(VpcId="Vpc", NetworkInterfaceId="eni-rds"))
    elif fault == "foreign-sg":
        f["describe-security-groups"]["SecurityGroups"].append(dict(VpcId="Vpc", GroupId="sg-msk", GroupName="broker"))
    elif fault == "foreign-subnet":
        f["describe-subnets"]["Subnets"][0]["SubnetId"] = "not-foundation"
    elif fault == "foreign-nat":
        f["describe-nat-gateways"]["NatGateways"][0]["NatGatewayId"] = "nat-other"
    elif fault == "key-grant":
        f["list-grants"]["Grants"].append({"GrantId":"eks"})
    elif fault == "managed-policy":
        f["list-attached-role-policies"]["AttachedPolicies"].append({"PolicyArn":"foreign"})
    elif fault == "inline-policy":
        f["list-role-policies"]["PolicyNames"].append("workload")
    elif fault == "new-resource":
        f["list-stack-resources"]["StackResourceSummaries"][0]["ResourceType"] = "AWS::S3::Bucket"
    elif fault == "missing-resource":
        f["list-stack-resources"]["StackResourceSummaries"].pop()
    elif fault == "busy":
        srv["StackStatus"] = "CREATE_IN_PROGRESS"
    aws = lambda service, op, *args, **kwargs: f[op]
    if fault:
        with pytest.raises(ValueError):
            guard.cleanup_check(aws, srv, ARGS)
    else:
        assert guard.cleanup_check(aws, srv, ARGS) == {"StackId":STACK}


def test_failed_creation_and_kms_deletion_are_recoverable():
    srv = stack()
    srv["StackStatus"] = "ROLLBACK_COMPLETE"
    rows = [{"LogicalResourceId":"FoundationKey","ResourceType":"AWS::KMS::Key",
             "ResourceStatus":"DELETE_COMPLETE","PhysicalResourceId":"12345678-1234-4234-8234-123456789abc"}]
    f = {"list-stack-resources":{"StackResourceSummaries":rows}}
    aws = lambda service, op, *args, **kwargs: f[op]
    assert guard.cleanup_check(aws, srv, ARGS) == {"StackId":STACK}
    srv["StackStatus"] = "DELETE_COMPLETE"
    f["describe-key"] = {"KeyMetadata":dict(AWSAccountId=ACCOUNT, KeyState="PendingDeletion", DeletionDate="2026-12-01",
                                             Arn=f"arn:aws:kms:{guard.REGION}:{ACCOUNT}:key/12345678-1234-4234-8234-123456789abc")}
    assert guard.cleanup_result(aws, srv, ARGS)["KeyState"] == "PendingDeletion"
    f["describe-key"]["KeyMetadata"]["KeyState"] = "Enabled"
    with pytest.raises(ValueError):
        guard.cleanup_result(aws, srv, ARGS)


@pytest.mark.parametrize("fault", [None, "missing-output", "foreign-runner", "foreign-key", "offline", "foreign-role"])
def test_outputs_are_bound_to_physical_resources_and_online_ssm(fault):
    f, srv = cleanup_replies(), stack()
    key = "12345678-1234-4234-8234-123456789abc"
    for row in f["list-stack-resources"]["StackResourceSummaries"]:
        if row["LogicalResourceId"] == "FoundationKey":
            row["PhysicalResourceId"] = key
    values = dict.fromkeys(guard.OUTPUT_KEYS, "fixture")
    values.update({name + "Id": name for name in (*guard.HOSTS, *guard.NATS, *guard.SUBNETS, *guard.GROUPS,
                  "Vpc", "InternetGateway", "WorkerRouteTableA", "WorkerRouteTableB")})
    values.update(SessionId=SESSION, ApprovalId=APPROVAL, ExpectedAccountId=ACCOUNT, FoundationStackId=STACK,
                  RunnerPrivateCidr="10.84.16.10/32", ProbePrivateIp="10.84.17.10", VpcCidr="10.84.0.0/16",
                  KmsKeyArn=guard.key_arn(ACCOUNT, key), RunnerRoleArn=f"arn:aws:iam::{ACCOUNT}:role/RunnerRole",
                  RunnerRoleName="RunnerRole")
    agent = {"InstanceId":"RunnerInstance", "PingStatus":"Online", "PlatformType":"Linux"}
    f["describe-instance-information"] = {"InstanceInformationList":[agent]}
    if fault == "missing-output":
        del values["DbSubnetBId"]
    elif fault == "foreign-runner":
        values["RunnerInstanceId"] = "another-instance"
    elif fault == "foreign-key":
        values["KmsKeyArn"] = guard.key_arn(ACCOUNT, "11111111-2222-4333-8444-555555555555")
    elif fault == "offline":
        agent["PingStatus"] = "ConnectionLost"
    elif fault == "foreign-role":
        values["RunnerRoleArn"] += "-other"
    srv["Outputs"] = [{"OutputKey":k,"OutputValue":v} for k,v in values.items()]
    aws = lambda service, op, *args: f[op]
    if fault:
        with pytest.raises(ValueError):
            guard.output_map(aws, srv, ARGS)
    else:
        assert guard.output_map(aws, srv, ARGS) == values
