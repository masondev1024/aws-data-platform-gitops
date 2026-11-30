"""Read-only controls for the CloudFormation-backed application profile."""

import hashlib
import ipaddress
import json
import platform
import re
import socket
import subprocess
import sys
from pathlib import Path
from urllib.request import ProxyHandler, Request, build_opener

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / "platform/live-lab/scripts"))
sys.path.insert(0, str(ROOT / "platform/recovery-drill"))
from budget import deadlines as deadlines
from budget import estimate as estimate
from private_network import (
    active_default,
    check_probe_ingress,
    effective_table,
    ipv4_network,
    require,
)

REGION = "ap-northeast-2"
APP = ROOT / "platform/recovery-drill/application"
TF = APP / "terraform"
SCRIPTS = ROOT / "platform/live-lab/scripts"


def aws(*args):
    output = subprocess.check_output(["aws", "--region", REGION, "--no-cli-pager", "--output", "json", *args])
    return json.loads(output) if output.strip() else {}


def checkout_digest():
    from experiment.assets import runner_assets
    # Same digest for a clean checkout or a reviewed working tree delivered with
    # local changes. Include symlink targets and modes, independent of mtimes.
    def git(*args):
        return subprocess.check_output(["git", "-C", str(ROOT), *args])

    digest = hashlib.sha256(git("rev-parse", "HEAD").strip())
    assets = runner_assets(ROOT)
    names = set(filter(None, git("ls-files", "-z", "--cached", "--others", "--exclude-standard").split(b"\0")))
    if names.intersection(assets):
        raise ValueError("generated runner assets must be Git-ignored and untracked")
    for raw in sorted(names | assets.keys()):
        path = ROOT / raw.decode()
        if raw in assets:
            value = b"-" + hashlib.sha256(assets[raw]).digest()
        elif path.is_symlink():
            value = b"link:" + bytes(path.readlink())
        elif path.is_file():
            value = (b"x" if path.stat().st_mode & 0o111 else b"-") + hashlib.sha256(
                path.read_bytes()
            ).digest()
        else:
            raise ValueError(f"missing source file {path}")
        digest.update(raw + b"\0" + value + b"\0")
    return digest.hexdigest()


def contract_identity(c):
    account, session, approval = (c[k] for k in ("account", "session", "approval"))
    require(
        re.fullmatch(r"\d{12}", account)
        and re.fullmatch(r"[a-z][a-z0-9-]{5,27}", session)
        and re.fullmatch(r"SS0-[0-9]{8}-[A-Za-z0-9._-]{3,40}", approval, re.ASCII),
        "invalid recovery identity",
    )
    prefix = f"arn:aws:cloudformation:{REGION}:{account}:stack/drill-foundation-{session}/"
    require(
        re.fullmatch(re.escape(prefix) + r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", c["stack_id"]),
        "exact session foundation stack ARN required",
    )
    require(re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", c["bucket"]), "invalid state bucket")
    require(re.fullmatch("[0-9a-f]{64}", c["checkout_sha256"]), "invalid checkout digest")
    return account, session, approval


def foundation(c, *, cleanup=False):
    account, session, approval = contract_identity(c)
    (stack,) = aws("cloudformation", "describe-stacks", "--stack-name", c["stack_id"])["Stacks"]
    tags = {t["Key"]: t["Value"] for t in stack["Tags"]}
    expected = {
        "Session": session,
        "Approval": approval,
        "Component": "foundation",
        "Project": "eks-kafka-recovery-drill",
        "SessionStartedEpoch": str(c["start_epoch"]),
    }
    require(
        stack["StackId"] == c["stack_id"]
        and stack["StackStatus"] == "CREATE_COMPLETE"
        and all(tags.get(k) == v for k, v in expected.items()),
        "foundation identity or status mismatch",
    )
    o = {item["OutputKey"]: item["OutputValue"] for item in stack["Outputs"]}
    require(
        [o[k] for k in ("SessionId", "ApprovalId", "FoundationStackId")]
        == [session, approval, c["stack_id"]],
        "foundation outputs mismatch",
    )
    runner = o["RunnerInstanceId"]
    role_prefix = f"arn:aws:iam::{account}:role/"
    identity = aws("sts", "get-caller-identity")
    require(
        o["RunnerRoleArn"].startswith(role_prefix)
        and identity["Account"] == account
        and identity["Arn"]
        == f"arn:aws:sts::{account}:assumed-role/{o['RunnerRoleArn'].split('/')[-1]}/{runner}",
        "the caller must be this runner instance session",
    )
    require(o["RunnerRoleArn"] == role_prefix + o["RunnerRoleName"], "unexpected foundation role path")
    attached = {
        p["PolicyArn"]
        for p in aws("iam", "list-attached-role-policies", "--role-name", o["RunnerRoleName"])[
            "AttachedPolicies"
        ]
    }
    expected = {
        f"arn:aws:iam::{account}:policy/drill-{session}-{label}"
        for label in ("Application", "Identity", "Control")
    }
    require(expected == attached, "unexpected runner managed policies or incomplete application attachment")
    inline = set(aws("iam", "list-role-policies", "--role-name", o["RunnerRoleName"])["PolicyNames"])
    base = {"AgentChannels", "InspectFoundation"}
    require(
        base <= inline <= base | {"drill-bootstrap-" + session, "managed-data-" + session},
        "unexpected runner inline policies",
    )
    require(platform.system() == "Linux", "Linux SSM operator required")
    (instance,) = aws("ec2", "describe-instances", "--instance-ids", runner)["Reservations"][0]["Instances"]
    require(
        instance["SubnetId"] == o["WorkloadSubnetAId"]
        and {g["GroupId"] for g in instance["SecurityGroups"]} == {o["RunnerSecurityGroupId"]},
        "runner outside the foundation subnet or security group",
    )
    require(
        instance["InstanceId"] == runner
        and instance["VpcId"] == o["VpcId"]
        and not instance.get("PublicIpAddress")
        and instance["State"]["Name"] == "running"
        and instance["MetadataOptions"]["HttpTokens"] == "required"
        and instance["PrivateIpAddress"] + "/32" == o["RunnerPrivateCidr"],
        "unexpected operator host",
    )
    (ssm,) = aws("ssm", "describe-instance-information", "--filters", f"Key=InstanceIds,Values={runner}")[
        "InstanceInformationList"
    ]
    require(
        ssm["InstanceId"] == runner and ssm["PingStatus"] == "Online" and ssm["PlatformType"] == "Linux",
        "runner is not online in Systems Manager",
    )
    opener = build_opener(ProxyHandler({}))
    endpoint = "http://169.254.169.254/latest/"
    token = (
        opener.open(
            Request(
                endpoint + "api/token", method="PUT", headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"}
            ),
            timeout=3,
        )
        .read()
        .decode()
    )
    local = json.load(
        opener.open(
            Request(
                endpoint + "dynamic/instance-identity/document", headers={"X-aws-ec2-metadata-token": token}
            ),
            timeout=3,
        )
    )
    require(
        (local["accountId"], local["region"], local["instanceId"]) == (account, REGION, runner),
        "IMDS does not identify the foundation runner",
    )
    return o


def topology(c, o):
    vpc = o["VpcId"]
    filters = ("--filters", f"Name=vpc-id,Values={vpc}")
    (v,) = aws("ec2", "describe-vpcs", "--vpc-ids", vpc)["Vpcs"]
    require(v["OwnerId"] == c["account"] and not v["IsDefault"], "unexpected VPC owner/default")
    for attr, key in [("enableDnsSupport", "EnableDnsSupport"), ("enableDnsHostnames", "EnableDnsHostnames")]:
        require(
            aws("ec2", "describe-vpc-attribute", "--vpc-id", vpc, "--attribute", attr)[key]["Value"],
            "EKS DNS disabled",
        )
    (dhcp,) = aws("ec2", "describe-dhcp-options", "--dhcp-options-ids", v["DhcpOptionsId"])["DhcpOptions"]
    require(
        any(
            d["Key"] == "domain-name-servers"
            and any(val["Value"] == "AmazonProvidedDNS" for val in d["Values"])
            for d in dhcp["DhcpConfigurations"]
        ),
        "AmazonProvidedDNS required",
    )
    tables = aws("ec2", "describe-route-tables", *filters)["RouteTables"]
    subnets = {n["SubnetId"]: n for n in aws("ec2", "describe-subnets", *filters)["Subnets"]}
    (igw,) = aws("ec2", "describe-internet-gateways", "--filters", f"Name=attachment.vpc-id,Values={vpc}")[
        "InternetGateways"
    ]
    require(
        igw["OwnerId"] == c["account"]
        and any(a["VpcId"] == vpc and a["State"] == "available" for a in igw["Attachments"]),
        "detached/foreign IGW",
    )
    require(len({o["AvailabilityZone" + z] for z in "ABC"}) == 3, "three distinct AZs required")
    public = {o["PublicSubnet" + z + "Id"] for z in "AB"}
    discovered = {
        sid
        for sid, n in subnets.items()
        if any(t["Key"] == "kubernetes.io/role/elb" and t["Value"] in ("", "1") for t in n.get("Tags", []))
    }
    require(public == discovered, "ALB discovery does not resolve exactly the foundation public subnets")
    require(
        len(
            {o[p + z + "Id"] for p in ("PublicSubnet", "WorkloadSubnet", "DbSubnet") for z in "AB"}
            | {o["MskSubnetCId"]}
        )
        == 7,
        "expected seven distinct foundation subnets",
    )
    source = str(ipv4_network(o["RunnerPrivateCidr"], 32).network_address)
    nat_eips = {}
    for z in "AB":
        az = o["AvailabilityZone" + z]
        public_id, worker, db = [o[p + z + "Id"] for p in ("PublicSubnet", "WorkloadSubnet", "DbSubnet")]
        require(
            all(
                subnets[k]["AvailabilityZone"] == az and subnets[k]["OwnerId"] == c["account"]
                for k in (public_id, worker, db)
            )
            and not any(subnets[k]["MapPublicIpOnLaunch"] for k in (worker, db)),
            "incorrect private subnet or AZ",
        )
        (nat,) = aws("ec2", "describe-nat-gateways", "--nat-gateway-ids", o["NatGateway" + z + "Id"])[
            "NatGateways"
        ]
        require(
            nat["State"] == "available"
            and nat["ConnectivityType"] == "public"
            and nat["SubnetId"] == public_id
            and nat["VpcId"] == vpc
            and nat["NatGatewayId"] == o["NatGateway" + z + "Id"],
            "unavailable/cross-AZ NAT",
        )
        rt = effective_table(tables, worker)
        require(
            rt["RouteTableId"] == o["WorkerRouteTable" + z + "Id"]
            and rt["OwnerId"] == c["account"]
            and active_default(rt, "NatGatewayId", nat["NatGatewayId"])
            and active_default(effective_table(tables, public_id), "GatewayId", igw["InternetGatewayId"]),
            "incorrect zonal egress",
        )
        require(
            all(
                r.get("GatewayId") == "local" and r["State"] == "active"
                for r in effective_table(tables, db)["Routes"]
            ),
            "DB routes must remain VPC-local",
        )
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((str(ipaddress.ip_network(subnets[worker]["CidrBlock"])[5]), 443))
            require(route.getsockname()[0] == source, "unexpected operator source route")
        (addr,) = nat["NatGatewayAddresses"]
        nat_eips[az] = addr["PublicIp"]
    (eni,) = aws(
        "ec2",
        "describe-network-interfaces",
        *filters,
        "Name=addresses.private-ip-address,Values=" + o["ProbePrivateIp"],
    )["NetworkInterfaces"]
    require(
        eni["OwnerId"] == c["account"]
        and not eni.get("Association")
        and any(a["PrivateIpAddress"] == o["ProbePrivateIp"] for a in eni["PrivateIpAddresses"]),
        "foreign probe ENI",
    )
    ids = {g["GroupId"] for g in eni["Groups"]}
    groups = aws("ec2", "describe-security-groups", "--group-ids", *sorted(ids))["SecurityGroups"]
    require(
        not any(rule.get("Ipv6Ranges") for g in groups for rule in g["IpPermissions"]),
        "unexpected IPv6 probe ingress",
    )
    require(ids and {g["GroupId"] for g in groups} == ids, "incomplete probe SGs")
    check_probe_ingress(groups, o["RunnerPrivateCidr"])
    with socket.create_connection((o["ProbePrivateIp"], 443), 5, source_address=(source, 0)):
        pass
    require(
        eni["Attachment"]["InstanceId"] == o["ProbeInstanceId"]
        and eni["SubnetId"] == o["WorkloadSubnetBId"]
        and ids == {o["ProbeSecurityGroupId"]},
        "probe outside foundation",
    )
    require(
        subnets[o["MskSubnetCId"]]["AvailabilityZone"] == o["AvailabilityZoneC"]
        and all(
            r.get("GatewayId") == "local" and r["State"] == "active"
            for r in effective_table(tables, o["MskSubnetCId"])["Routes"]
        ),
        "MSK third subnet must be isolated",
    )
    (runner_az,) = [
        n["AvailabilityZone"]
        for n in subnets.values()
        if ipaddress.ip_address(source) in ipaddress.ip_network(n["CidrBlock"])
    ]
    public_ip = ipaddress.ip_address(nat_eips[runner_az])
    require(
        public_ip.is_global and str(public_ip) + "/32" == o["NatPublicCidrA"],
        "public runner egress EIP required",
    )
    return o["RunnerPrivateCidr"]
