#!/usr/bin/env python3
"""Check the approved lab network from the operator/watchdog host before apply."""
import argparse
import ipaddress
import json
from pathlib import Path
import socket
import subprocess
import sys

PRIVATE = tuple(ipaddress.ip_network(c) for c in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
SLOTS = {"public": (0, 1), "workers": (4, 5), "private_db": (8, 9)}


SESSION_AWS_TYPES = {
    "aws_db_instance",
    "aws_db_subnet_group",
    "aws_ecr_repository",
    "aws_eks_cluster",
    "aws_eks_node_group",
    "aws_iam_openid_connect_provider",
    "aws_iam_policy",
    "aws_iam_role",
    "aws_iam_role_policy_attachment",
    "aws_route_table",
    "aws_route_table_association",
    "aws_security_group",
    "aws_subnet",
    "aws_vpc_security_group_ingress_rule",
    "aws_wafv2_web_acl",
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def ipv4_network(text, prefix):
    net = ipaddress.ip_network(text, strict=True)
    require(net.version == 4 and net.prefixlen == prefix and any(net.subnet_of(c) for c in PRIVATE),
            f"expected an aligned RFC1918 IPv4 /{prefix}")
    return net


def effective_table(tables, subnet):
    explicit = [t for t in tables if any(a.get("SubnetId") == subnet for a in t["Associations"])]
    matches = explicit or [t for t in tables if any(a.get("Main") for a in t["Associations"])]
    require(len(matches) == 1, "cannot establish the effective route table for a subnet")
    return matches[0]


def active_default(table, target, identifier):
    return any(r.get("DestinationCidrBlock") == "0.0.0.0/0" and r.get("State") == "active" and
               r.get(target) == identifier for r in table["Routes"])


def check_topology(cfg, vpc, subnets, tables, nat, igw, probe_eni):
    block = ipv4_network(cfg["session_subnet_cidr"], 20)
    source = ipv4_network(cfg["private_operator_cidr"], 32).network_address
    probe = ipv4_network(cfg["management_probe_ip"] + "/32", 32).network_address
    account, vpc_id = cfg["aws_account_id"], cfg["lab_vpc_id"]
    require(vpc["OwnerId"] == account and vpc["VpcId"] == vpc_id and not vpc["IsDefault"],
            "expected the approved dedicated non-default VPC")
    cidrs = [ipaddress.ip_network(a["CidrBlock"]) for a in vpc["CidrBlockAssociationSet"]
             if a["CidrBlockState"]["State"] == "associated"]
    require(any(block.subnet_of(c) for c in cidrs), "reserved /20 outside the VPC")
    require(source not in block and probe not in block, "operator and probe must be outside the reserved /20")
    expected = list(block.subnets(new_prefix=24))
    slots = {expected[n]: cfg["availability_zones"][i] for pair in SLOTS.values() for i, n in enumerate(pair)}
    tags = {"Project": "kyobo-platform-live-lab", "Approval": cfg["approval_id"], "Session": cfg["session_id"]}
    for subnet in subnets:
        network = ipaddress.ip_network(subnet["CidrBlock"])
        t = {item["Key"]: item["Value"] for item in subnet.get("Tags", [])}
        owned = all(t.get(k) == v for k, v in tags.items())
        if network.overlaps(block):
            require(owned and slots.get(network) == subnet["AvailabilityZone"], "reserved /20 overlaps existing subnet")
        if not owned:
            require(t.get("kubernetes.io/role/elb") not in ("", "1"), "competing ALB discovery subnet in dedicated VPC")
    require(nat["VpcId"] == vpc_id and nat["NatGatewayId"] == cfg["nat_gateway_id"] and
            nat["State"] == "available" and nat["ConnectivityType"] == "public", "expected available same-VPC public NAT")
    require(igw["OwnerId"] == account and any(a["VpcId"] == vpc_id and a["State"] == "available"
            for a in igw["Attachments"]), "expected attached same-account IGW")
    nat_table = effective_table(tables, nat["SubnetId"])
    require(active_default(nat_table, "GatewayId", igw["InternetGatewayId"]), "NAT subnet lacks active IGW default")
    require(probe_eni["VpcId"] == vpc_id and probe_eni["OwnerId"] == account and
            any(p["PrivateIpAddress"] == str(probe) for p in probe_eni["PrivateIpAddresses"]),
            "probe must be on the approved VPC ENI")
    worker = effective_table(tables, probe_eni["SubnetId"])
    require(worker["RouteTableId"] == cfg["worker_route_table_id"] and worker["OwnerId"] == account and
            worker["VpcId"] == vpc_id and active_default(worker, "NatGatewayId", nat["NatGatewayId"]),
            "probe and workers must share the approved private route table with active NAT default")
    matches = [(ipaddress.ip_network(r["DestinationCidrBlock"]), r) for r in worker["Routes"]
               if "DestinationCidrBlock" in r and source in ipaddress.ip_network(r["DestinationCidrBlock"])]
    require(matches, "missing operator return route")
    route = max(matches, key=lambda pair: pair[0].prefixlen)[1]
    gw = route.get("GatewayId", "")
    require(route.get("State") == "active" and (gw == "local" or gw.startswith("vgw-") or
            any(route.get(k) for k in ("TransitGatewayId", "VpcPeeringConnectionId", "NetworkInterfaceId",
                                       "InstanceId"))), "operator return route must use active private connectivity")


def check_probe_ingress(groups, expected_cidr):
    """Every security group on the probe ENI contributes to its effective allow list."""
    allowed = set()
    for group in groups:
        for rule in group["IpPermissions"]:
            protocol = rule["IpProtocol"]
            if protocol not in ("-1", "6", "tcp"):
                continue
            if protocol != "-1" and not rule["FromPort"] <= 443 <= rule["ToPort"]:
                continue
            require(not any(rule.get(k) for k in ("UserIdGroupPairs", "PrefixListIds")),
                    "probe TCP/443 must be restricted to the approved source")
            allowed.update(item["CidrIp"] for item in rule.get("IpRanges", []))
    require(allowed == {expected_cidr}, "probe IPv4 TCP/443 must allow only the private operator /32")


def preflight(cfg, profile):
    def aws(service, operation, *args):
        result = subprocess.run(["aws", "--profile", profile, "--region", cfg["aws_region"], "--no-cli-pager",
                                 service, operation, *args, "--output", "json"],
                                capture_output=True, text=True, check=True, timeout=30)
        return json.loads(result.stdout)

    require(cfg["aws_region"] == "ap-northeast-2" and
            aws("sts", "get-caller-identity")["Account"] == cfg["aws_account_id"], "unexpected region/account")
    vpc_id = cfg["lab_vpc_id"]
    vpc, = aws("ec2", "describe-vpcs", "--vpc-ids", vpc_id)["Vpcs"]
    filters = ("--filters", f"Name=vpc-id,Values={vpc_id}")
    subnets = aws("ec2", "describe-subnets", *filters)["Subnets"]
    tables = aws("ec2", "describe-route-tables", *filters)["RouteTables"]
    nat, = aws("ec2", "describe-nat-gateways", "--nat-gateway-ids", cfg["nat_gateway_id"])["NatGateways"]
    igw, = aws("ec2", "describe-internet-gateways", "--filters", f"Name=attachment.vpc-id,Values={vpc_id}")["InternetGateways"]
    dhcp, = aws("ec2", "describe-dhcp-options", "--dhcp-options-ids", vpc["DhcpOptionsId"])["DhcpOptions"]
    require(any(c["Key"] == "domain-name-servers" and any(v["Value"] == "AmazonProvidedDNS" for v in c["Values"])
                for c in dhcp["DhcpConfigurations"]), "private EKS DNS needs AmazonProvidedDNS")
    probe = cfg["management_probe_ip"]
    eni, = aws("ec2", "describe-network-interfaces", *filters,
               f"Name=addresses.private-ip-address,Values={probe}")["NetworkInterfaces"]
    check_topology(cfg, vpc, subnets, tables, nat, igw, eni)
    ids = {g["GroupId"] for g in eni["Groups"]}
    groups = aws("ec2", "describe-security-groups", "--group-ids", *sorted(ids))["SecurityGroups"]
    require(ids and {g["GroupId"] for g in groups} == ids, "incomplete probe security groups")
    check_probe_ingress(groups, cfg["private_operator_cidr"])
    source = str(ipv4_network(cfg["private_operator_cidr"], 32).network_address)
    # Normal kubectl/Helm clients do not bind a source address. Check the OS
    # route for each prospective API subnet as well as the known listener.
    worker_subnets = list(ipv4_network(cfg["session_subnet_cidr"], 20).subnets(new_prefix=24))
    for target in (probe, *(str(worker_subnets[n][5]) for n in SLOTS["workers"])):
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as route:
            route.connect((target, 443))  # UDP connect selects a route without sending a packet.
            require(route.getsockname()[0] == source, "OS route does not select the approved private source")
    with socket.create_connection((probe, 443), timeout=5, source_address=(source, 0)):
        pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tfvars", type=Path)
    parser.add_argument("--profile", required=True)
    args = parser.parse_args()
    try:
        preflight(json.loads(args.tfvars.read_text()), args.profile)
    except (KeyError, ValueError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"BLOCKED: private network prerequisite failed: {exc}")
    print("Approved VPC, active NAT/IGW and private TCP/443 probe verified.")
