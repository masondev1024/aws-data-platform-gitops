#!/usr/bin/env python3
"""Read-only AWS preflight, foundation output contract and teardown checks."""
import argparse
import base64
import gzip
import json
from pathlib import Path
import re
import subprocess
import sys
import time
from uuid import UUID

REGION = "ap-northeast-2"
PROJECT = "eks-kafka-recovery-drill"
AMI_PARAMETER = "/aws/service/ami-amazon-linux-latest/al2023-ami-kernel-default-x86_64"
HOST_TYPE = "t3.micro"
SESSION_HOURS = 8
CLEANUP_HOURS = 2
ARCHIVED_R1_R2_START = 1795996800
BASE_TAGS = {"Project": PROJECT, "Component": "foundation"}
HOSTS = ("RunnerInstance", "ProbeInstance")
NATS = ("NatGatewayA", "NatGatewayB")
SUBNETS = ("PublicSubnetA", "PublicSubnetB", "WorkloadSubnetA", "WorkloadSubnetB", "MskSubnetC", "DbSubnetA", "DbSubnetB")
GROUPS = ("RunnerSecurityGroup", "ProbeSecurityGroup")
OUTPUT_KEYS = {
    "SessionId", "ApprovalId", "ExpectedAccountId", "AvailabilityZoneA", "AvailabilityZoneB", "AvailabilityZoneC",
    "ImageId", "FoundationStackId", "VpcId", "VpcCidr", "WorkerRouteTableAId", "WorkerRouteTableBId",
    "InternetGatewayId", "RunnerPrivateCidr", "ProbePrivateIp", "KmsKeyArn", "RunnerRoleArn", "RunnerRoleName",
    "NatPublicCidrA", "NatPublicCidrB", *(s + "Id" for s in HOSTS + NATS + SUBNETS + GROUPS),
}
READY = {"CREATE_COMPLETE", "UPDATE_COMPLETE"}
CLEANABLE = READY | {"CREATE_FAILED", "ROLLBACK_COMPLETE", "ROLLBACK_FAILED", "DELETE_FAILED", "UPDATE_ROLLBACK_COMPLETE"}


def require(condition, message):
    if not condition:
        raise ValueError(message)


def one(rows, message):
    require(isinstance(rows, list) and len(rows) == 1, message)
    return rows[0]


class AWS:
    def __init__(self, profile=None):
        self.prefix = ["aws", "--no-cli-pager", "--region", REGION, "--output", "json"]
        if profile:
            self.prefix += ["--profile", profile]

    def __call__(self, service, operation, *args, absent_code=None):
        cmd = self.prefix + [service, operation, *args]
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=90)
        if result.returncode:
            if absent_code and f"({absent_code})" in result.stderr:
                return None
            raise ValueError(f"{service} {operation} failed: {result.stderr.strip()}")
        return json.loads(result.stdout)


def identity(aws, account, session, approval):
    require(re.fullmatch(r"[0-9]{12}", account), "expected a twelve-digit account")
    require(re.fullmatch(r"[a-z][a-z0-9-]{5,27}", session), "invalid SessionId")
    require(re.fullmatch(r"SS0-[0-9]{8}-[A-Za-z0-9._-]{3,40}", approval), "invalid ApprovalId")
    require(aws("sts", "get-caller-identity")["Account"] == account, "unexpected AWS account")
    return {**BASE_TAGS, "Session": session, "Approval": approval}


def stack_name(session):
    return "drill-foundation-" + session


def stack_arn(arn, account, session):
    prefix = f"arn:aws:cloudformation:{REGION}:{account}:stack/{stack_name(session)}/"
    require(arn.startswith(prefix) and str(UUID(arn[len(prefix):])) == arn[len(prefix):],
            "expected the exact session foundation stack ARN")


def check_hosts(aws, azs):
    require(len(azs) == len(set(azs)) == 3, "select three distinct Seoul AZs")
    zones = aws("ec2", "describe-availability-zones", "--zone-names", *azs)["AvailabilityZones"]
    available = {z["ZoneName"] for z in zones if z["RegionName"] == REGION and z["ZoneType"] == "availability-zone"
                 and z["State"] == "available" and z["OptInStatus"] in ("opt-in-not-required", "opted-in")}
    require(available == set(azs), "all three AZs must be available standard Seoul AZs in this account")
    offerings = aws("ec2", "describe-instance-type-offerings", "--location-type", "availability-zone",
                    "--filters", "Name=instance-type,Values=" + HOST_TYPE,
                    "Name=location,Values=" + ",".join(azs[:2]))["InstanceTypeOfferings"]
    require({o["Location"] for o in offerings if o["InstanceType"] == HOST_TYPE and o["LocationType"] == "availability-zone"}
            == set(azs[:2]), "t3.micro must be offered in both host AZs")
    host = one(aws("ec2", "describe-instance-types", "--instance-types", HOST_TYPE)["InstanceTypes"], "missing instance type")
    require(host["InstanceType"] == HOST_TYPE and "x86_64" in host["ProcessorInfo"]["SupportedArchitectures"]
            and "ebs" in host["SupportedRootDeviceTypes"] and "hvm" in host["SupportedVirtualizationTypes"],
            "unexpected runner instance architecture, virtualization or root device")
    image_id = aws("ssm", "get-parameter", "--name", AMI_PARAMETER)["Parameter"]["Value"]
    require(re.fullmatch(r"ami-[0-9a-f]{8,17}", image_id), "invalid public AMI parameter")
    image = one(aws("ec2", "describe-images", "--owners", "amazon", "--image-ids", image_id)["Images"],
                "missing Amazon-owned standard AL2023 image")
    require(image["ImageId"] == image_id and image["State"] == "available" and image["Public"] is True
            and image["Architecture"] == "x86_64" and image["VirtualizationType"] == "hvm" and image["RootDeviceType"] == "ebs"
            and image["RootDeviceName"] == "/dev/xvda" and image["Name"].startswith("al2023-ami-2023.")
            and image["Name"].endswith("-x86_64"), "AMI must be available standard AL2023 x86_64 HVM/EBS")
    root = one([b["Ebs"] for b in image["BlockDeviceMappings"] if b["DeviceName"] == image["RootDeviceName"]],
               "AMI must have one root EBS mapping")
    require(0 < root["VolumeSize"] <= 8, "AMI exceeds the budgeted 8 GiB root volume")
    return image_id


def render_template():
    directory = Path(__file__).resolve().parent
    raw = (directory / "template.yaml").read_text()
    rendered = raw
    for token, content in (("__PACKAGED_GUARD_GZIP_BASE64__", Path(__file__).read_bytes()),
                           ("__PACKAGED_TEMPLATE_GZIP_BASE64__", raw.encode())):
        require(rendered.count(token) == 1, "invalid template packaging marker")
        encoded = base64.b64encode(gzip.compress(content, mtime=0)).decode("ascii")
        rendered = rendered.replace(token, encoded)
    # EC2 limits decoded user data to 16 KiB; CloudFormation limits inline template bodies to 51,200 bytes.
    data = rendered.split("  RunnerInstance:\n", 1)[1].split("Fn::Base64: !Sub |\n", 1)[1].split("      Tags:", 1)[0]
    require(len(data.encode()) + 256 < 16384 and len(rendered.encode()) <= 51200, "packaged template exceeds service limits")
    return rendered


def deadlines(start_epoch):
    # This guard is also installed standalone by foundation user data.
    if type(start_epoch) is not int or start_epoch <= 0:
        raise ValueError("session start must be a positive integer Unix epoch")
    hours = 10 if start_epoch == ARCHIVED_R1_R2_START else SESSION_HOURS
    end = start_epoch + hours * 3600
    return end - CLEANUP_HOURS * 3600, end


def prepare(aws, args, tags, now):
    cutoff, _ = deadlines(args.session_start_epoch)
    require(args.session_start_epoch <= now < cutoff, "outside the original work window; begin cleanup")
    minutes = min(45, int((cutoff - now) // 60))
    require(minutes > 0, "insufficient time before cleanup")
    azs = [args.az_a, args.az_b, args.az_c]
    ami = check_hosts(aws, azs)
    params = {"SessionId": args.session_id, "ApprovalId": args.approval_id, "ExpectedAccountId": args.account,
              "ImageId": ami, **dict(zip(("AvailabilityZoneA", "AvailabilityZoneB", "AvailabilityZoneC"), azs))}
    tags = {**tags, "SessionStartedEpoch": str(args.session_start_epoch)}
    return {
        "StackName": stack_name(args.session_id), "TemplateBody": render_template(),
        "Parameters": [{"ParameterKey": k, "ParameterValue": v} for k, v in params.items()],
        "Tags": [{"Key": k, "Value": v} for k, v in tags.items()],
        "Capabilities": ["CAPABILITY_IAM"], "OnFailure": "ROLLBACK", "TimeoutInMinutes": minutes,
        "ClientRequestToken": f"foundation-{args.session_id}-{args.session_start_epoch}",
        "StackPolicyBody": json.dumps({"Statement": [{"Effect": "Deny", "Action": "Update:*", "Principal": "*",
                                                      "Resource": "*"}]}),
    }


def checked_stack(aws, args, tags):
    stack_arn(args.stack_id, args.account, args.session_id)
    s = one(aws("cloudformation", "describe-stacks", "--stack-name", args.stack_id)["Stacks"], "unexpected stack count")
    require(s["StackId"] == args.stack_id and s["StackName"] == stack_name(args.session_id), "stack identity mismatch")
    actual = {t["Key"]: t["Value"] for t in s["Tags"]}
    require(all(actual.get(k) == v for k, v in tags.items()) and re.fullmatch(r"[1-9][0-9]{9}", actual.get("SessionStartedEpoch", "")),
            "stack ownership or original start tag mismatch")
    return s


def output_map(aws, stack, args):
    require(stack["StackStatus"] in READY, "foundation is not ready")
    values = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}
    require(OUTPUT_KEYS <= values.keys() and all(values[key] for key in OUTPUT_KEYS), "incomplete foundation output contract")
    require((values["FoundationStackId"], values["ExpectedAccountId"], values["SessionId"], values["ApprovalId"]) ==
            (args.stack_id, args.account, args.session_id, args.approval_id), "output ownership mismatch")
    require(values["RunnerPrivateCidr"] == "10.84.16.10/32" and values["ProbePrivateIp"] == "10.84.17.10"
            and values["VpcCidr"] == "10.84.0.0/16", "unexpected foundation addresses")
    require(values["KmsKeyArn"].startswith(f"arn:aws:kms:{REGION}:{args.account}:key/"), "key outside approved account/region")
    found = resources(aws, args.stack_id)
    require(set(found) == set(resource_types()), "incomplete foundation physical inventory")
    for logical in (*HOSTS, *SUBNETS, *GROUPS, *NATS, "InternetGateway", "Vpc", "WorkerRouteTableA", "WorkerRouteTableB"):
        require(values[logical + "Id"] == found[logical]["PhysicalResourceId"], "output disagrees with physical " + logical)
    require(values["KmsKeyArn"] == key_arn(args.account, found["FoundationKey"]["PhysicalResourceId"]),
            "output references another encryption key")
    role = found["RunnerRole"]["PhysicalResourceId"]
    require(values["RunnerRoleName"] == role and values["RunnerRoleArn"] == f"arn:aws:iam::{args.account}:role/{role}",
            "output references another instance role")
    row = one(aws("ssm", "describe-instance-information", "--filters",
                  "Key=InstanceIds,Values=" + values["RunnerInstanceId"])["InstanceInformationList"], "runner not registered in SSM")
    require(row["InstanceId"] == values["RunnerInstanceId"] and row["PingStatus"] == "Online" and row["PlatformType"] == "Linux",
            "runner must be online in SSM")
    return values


def resource_types():
    types = {"Vpc": "EC2::VPC", "InternetGateway": "EC2::InternetGateway", "GatewayAttachment": "EC2::VPCGatewayAttachment",
             "PublicDefaultRoute": "EC2::Route", "WorkerDefaultRouteA": "EC2::Route", "WorkerDefaultRouteB": "EC2::Route",
             "FoundationKey": "KMS::Key", "RunnerRole": "IAM::Role", "RunnerProfile": "IAM::InstanceProfile",
             "HostLaunchTemplate": "EC2::LaunchTemplate"}
    for names, kind in [(SUBNETS, "Subnet"), ([s + "Association" for s in SUBNETS], "SubnetRouteTableAssociation"),
                        (("PublicRouteTable", "WorkerRouteTableA", "WorkerRouteTableB", "IsolatedRouteTable"), "RouteTable"),
                        (("NatAddressA", "NatAddressB"), "EIP"), (NATS, "NatGateway"), (GROUPS, "SecurityGroup"),
                        (HOSTS, "Instance")]:
        types.update(dict.fromkeys(names, "EC2::" + kind))
    return {k: "AWS::" + v for k, v in types.items()}


def resources(aws, stack_id):
    rows = aws("cloudformation", "list-stack-resources", "--stack-name", stack_id)["StackResourceSummaries"]
    expected = resource_types()
    found = {}
    for row in rows:
        logical = row["LogicalResourceId"]
        require(expected.get(logical) == row["ResourceType"] and logical not in found,
                f"unrecognized or duplicate foundation resource: {logical}")
        found[logical] = row
    return found


def remaining(found, names):
    return {r["PhysicalResourceId"] for name in names for r in [found.get(name, {})]
            if r.get("PhysicalResourceId") and r["ResourceStatus"] != "DELETE_COMPLETE"}


def inspect_network(aws, vpc, found):
    vpc_filter = "Name=vpc-id,Values=" + vpc
    # Describe via filters so retries after partially completed deletion can return an empty set.
    groups = aws("ec2", "describe-security-groups", "--filters", vpc_filter)["SecurityGroups"]
    foreign_groups = [g["GroupId"] for g in groups if g["VpcId"] != vpc or
                      (g["GroupName"] != "default" and g["GroupId"] not in remaining(found, GROUPS))]
    require(not foreign_groups, f"remove foreign security groups before foundation cleanup: {foreign_groups}")
    subnets = aws("ec2", "describe-subnets", "--filters", vpc_filter)["Subnets"]
    require(all(s["VpcId"] == vpc and s["SubnetId"] in remaining(found, SUBNETS) for s in subnets),
            "foreign subnet remains in foundation VPC")
    nats = aws("ec2", "describe-nat-gateways", "--filter", vpc_filter)["NatGateways"]
    active = [n for n in nats if n["State"] != "deleted"]
    require(all(n["VpcId"] == vpc and n["NatGatewayId"] in remaining(found, NATS) for n in active),
            "foreign NAT remains in foundation VPC")
    nat_enis = {a["NetworkInterfaceId"] for n in active for a in n["NatGatewayAddresses"] if a.get("NetworkInterfaceId")}
    host_ids = remaining(found, HOSTS)
    host_enis = set()
    if host_ids:
        reservations = aws("ec2", "describe-instances", "--filters", vpc_filter,
                           "Name=instance-id,Values=" + ",".join(sorted(host_ids)))["Reservations"]
        for reservation in reservations:
            for instance in reservation["Instances"]:
                require(instance["InstanceId"] in host_ids and instance.get("VpcId") == vpc, "host scope mismatch")
                host_enis.update(e["NetworkInterfaceId"] for e in instance["NetworkInterfaces"]
                                 if e["Attachment"]["DeviceIndex"] == 0 and e["Attachment"]["DeleteOnTermination"])
    enis = aws("ec2", "describe-network-interfaces", "--filters", vpc_filter)["NetworkInterfaces"]
    foreign = [e["NetworkInterfaceId"] for e in enis if e["VpcId"] != vpc or e["NetworkInterfaceId"] not in nat_enis | host_enis]
    require(not foreign, f"remove dependent workload interfaces before deleting foundation: {foreign}")


def cleanup_check(aws, stack, args):
    require(stack["StackStatus"] in CLEANABLE, "stack operation in progress or stack cannot be deleted in this state")
    found = resources(aws, args.stack_id)
    if stack["StackStatus"] in READY:
        require(set(found) == set(resource_types()), "incomplete current physical resource inventory")
    for vpc in remaining(found, ("Vpc",)):
        inspect_network(aws, vpc, found)
    for key in remaining(found, ("FoundationKey",)):
        grants = aws("kms", "list-grants", "--key-id", key, absent_code="NotFoundException")
        require(grants is None or not grants["Grants"], "CMK grants remain; finish service cleanup and reconcile grant ownership")
    for role in remaining(found, ("RunnerRole",)):
        attached = aws("iam", "list-attached-role-policies", "--role-name", role, absent_code="NoSuchEntity")
        inline = aws("iam", "list-role-policies", "--role-name", role, absent_code="NoSuchEntity")
        require(attached is None or not attached["AttachedPolicies"], "remove workload managed policy attachments from runner")
        require(inline is None or set(inline["PolicyNames"]) <= {"AgentChannels", "InspectFoundation"},
                "remove workload inline policies from runner")
    return {"StackId": args.stack_id}


def key_arn(account, physical):
    prefix = f"arn:aws:kms:{REGION}:{account}:key/"
    key_id = physical[len(prefix):] if physical.startswith(prefix) else physical
    require(str(UUID(key_id)) == key_id, "invalid physical ID for the regional symmetric key")
    return prefix + key_id


def cleanup_result(aws, stack, args):
    require(stack["StackStatus"] == "DELETE_COMPLETE", "foundation deletion has not completed")
    found = resources(aws, args.stack_id)
    require(all(r["ResourceStatus"] == "DELETE_COMPLETE" or not r.get("PhysicalResourceId") for r in found.values()),
            "a foundation physical resource is still retained or unresolved")
    report = {"StackId": args.stack_id, "StackStatus": "DELETE_COMPLETE", "KeyState": "no-physical-key-record"}
    key = found.get("FoundationKey", {}).get("PhysicalResourceId")
    if key:
        result = aws("kms", "describe-key", "--key-id", key_arn(args.account, key), absent_code="NotFoundException")
        if result is None:
            report["KeyState"] = "absent"
        else:
            metadata = result["KeyMetadata"]
            require(metadata["AWSAccountId"] == args.account and metadata["KeyState"] == "PendingDeletion"
                    and metadata["Arn"] == key_arn(args.account, key) and metadata["DeletionDate"],
                    "CMK deletion has not been scheduled for the expected key")
            report.update(KeyState="PendingDeletion", KeyArn=metadata["Arn"], KeyDeletionDate=metadata["DeletionDate"])
    # CloudFormation completion is separate from final billing and the eventual KMS key deletion.
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subs = parser.add_subparsers(dest="action", required=True)
    for cmd in ("prepare", "outputs", "cleanup-check", "cleanup-result"):
        sub = subs.add_parser(cmd)
        for arg in ("account", "session-id", "approval-id"):
            sub.add_argument("--" + arg, required=True)
        sub.add_argument("--profile")
        if cmd == "prepare":
            sub.add_argument("--session-start-epoch", type=int, required=True)
            for az in "abc":
                sub.add_argument("--az-" + az, required=True)
        else:
            sub.add_argument("--stack-id", required=True, help="exact CloudFormation stack ARN")
    args = parser.parse_args()
    try:
        aws = AWS(args.profile)
        tags = identity(aws, args.account, args.session_id, args.approval_id)
        if args.action == "prepare":
            result = prepare(aws, args, tags, time.time())
        else:
            stack = checked_stack(aws, args, tags)
            handler = {"outputs": output_map, "cleanup-check": cleanup_check, "cleanup-result": cleanup_result}
            result = handler[args.action](aws, stack, args)
        print(json.dumps(result, sort_keys=True))
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"BLOCKED: {exc}\n")


if __name__ == "__main__":
    main()
