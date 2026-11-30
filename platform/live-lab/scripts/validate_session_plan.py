#!/usr/bin/env python3
"""Reject a Terraform plan that escapes the approved two-node Seoul live-lab shape."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path
import re
import sys

from estimate_session_cost import estimate
from private_network import SESSION_AWS_TYPES, SLOTS, ipv4_network, require


EXPECTED = {
    "aws_eks_cluster.lab",
    "aws_eks_node_group.lab",
    "aws_db_instance.mysql_primary",
    "aws_db_instance.mysql_reader",
    "aws_wafv2_web_acl.lab",
    "aws_ecr_repository.app",
}
FORBIDDEN_TYPES = {
    "aws_vpc", "aws_internet_gateway", "aws_kms_key",
    "aws_nat_gateway",
    "aws_eip",
    "aws_instance",
    "aws_cloudwatch_log_group",
    "aws_vpc_endpoint",
    "aws_lb",
    "aws_lb_target_group",
}


def walk(module: dict):
    for resource in module.get("resources", []):
        yield resource
    for child in module.get("child_modules", []):
        yield from walk(child)


def check_network_plan(by_address, variables, configuration, foundation=None):
    def values(address):
        return by_address.get(address, {}).get("values", {})

    cluster = values("aws_eks_cluster.lab")
    vpc, = cluster["vpc_config"]
    require(vpc.get("endpoint_public_access") is False and vpc.get("endpoint_private_access") is True,
            "EKS API must be private only")
    require(cluster.get("encryption_config") == [{"resources": ["secrets"],
            "provider": [{"key_arn": variables["eks_secrets_key_arn"]}]}], "EKS secrets must use the approved key")
    vpc_id = variables["lab_vpc_id"]
    operator = values("aws_security_group.private_operator_api")
    rules = operator.get("ingress") or []
    require(operator.get("vpc_id") == vpc_id and len(rules) == 1, "expected dedicated private API SG")
    rule = rules[0]
    require((rule.get("from_port"), rule.get("to_port"), rule.get("protocol"), rule.get("cidr_blocks")) ==
            (443, 443, "tcp", [variables["private_operator_cidr"]]) and
            not any(rule.get(k) for k in ("ipv6_cidr_blocks", "prefix_list_ids", "security_groups", "self")),
            "only the approved private operator /32 may reach the API SG")
    if foundation is not None:
        workers = {foundation["WorkloadSubnetAId"], foundation["WorkloadSubnetBId"]}
        dbs = {foundation["DbSubnetAId"], foundation["DbSubnetBId"]}
        require(len(workers) == len(dbs) == 2 and not workers & dbs, "invalid foundation subnet pairs")
        require(set(vpc["subnet_ids"]) == workers and set(values("aws_eks_node_group.lab")["subnet_ids"]) == workers,
                "EKS must use the exact foundation workload subnets")
        require(set(values("aws_db_subnet_group.mysql")["subnet_ids"]) == dbs, "unexpected DB subnets")
        configs = {r["address"]: r.get("expressions", {}) for r in configuration}
        addr = "aws_vpc_security_group_ingress_rule.db_mysql_from_runner"
        ingress = values(addr)
        require((ingress.get("from_port"), ingress.get("to_port"), ingress.get("ip_protocol"),
                 ingress.get("referenced_security_group_id")) == (3306, 3306, "tcp", foundation["RunnerSecurityGroupId"])
                and not any(ingress.get(k) for k in ("cidr_ipv4", "cidr_ipv6", "prefix_list_id"))
                and "aws_security_group.db.id" in configs[addr]["security_group_id"].get("references", [])
                and (not ingress.get("security_group_id") or ingress["security_group_id"] == values("aws_security_group.db").get("id")),
                "MySQL runner ingress must use the exact session security groups")
        require(cluster["access_config"][0]["bootstrap_cluster_creator_admin_permissions"] is True,
                "runner requires EKS creator administration")
        for name, boundary in (("aws_load_balancer_controller", "ControllerLimit"), ("argo_rollouts_cloudwatch", "MetricsLimit")):
            arn = f"arn:aws:iam::{variables['aws_account_id']}:policy/drill-{variables['session_id']}-{boundary}"
            require(values("aws_iam_role." + name).get("permissions_boundary") == arn, "unexpected controller boundary")
        sg = configs["aws_eks_cluster.lab"]["vpc_config"][0]["security_group_ids"]
        require("aws_security_group.private_operator_api.id" in sg.get("references", []), "missing API SG")
        if vpc.get("security_group_ids") is not None:
            require(set(vpc["security_group_ids"]) == {operator.get("id")}, "unexpected API SG")
        return
    network = ipv4_network(variables["session_subnet_cidr"], 20)
    ranges = list(network.subnets(new_prefix=24))
    expected = {f"aws_subnet.{group}[{i}]": (str(ranges[slot]), variables["availability_zones"][i])
                for group, slots in SLOTS.items() for i, slot in enumerate(slots)}
    require({a for a, r in by_address.items() if r["type"] == "aws_subnet"} == set(expected),
            "expected exactly the six session subnets")
    for address, (cidr, az) in expected.items():
        subnet = values(address)
        require(subnet.get("map_public_ip_on_launch") is False and
                (subnet.get("vpc_id"), subnet.get("cidr_block"), subnet.get("availability_zone")) == (vpc_id, cidr, az),
                f"subnet outside approved topology: {address}")

    assoc = {f"aws_route_table_association.{g}[{i}]" for g in SLOTS for i in range(2)}
    require(assoc == {a for a, r in by_address.items() if r["type"] == "aws_route_table_association"},
            "expected exact session subnet associations")
    for i in range(2):
        require(values(f"aws_route_table_association.workers[{i}]").get("route_table_id") ==
                variables["worker_route_table_id"], "worker subnets must use approved private routes")
    require(not values("aws_route_table.private_db").get("route") and
            values("aws_route_table.private_db").get("vpc_id") == vpc_id, "DB routes must stay local")
    # New subnet IDs are unknown at plan time. Check the node group's resource
    # expression, and check concrete control-plane IDs on resumed plans.
    configs = {r["address"]: r.get("expressions", {}) for r in configuration}
    require("aws_subnet.workers" in configs.get("aws_eks_node_group.lab", {}).get("subnet_ids", {}).get("references", []),
            "node group must reference the session's worker subnets")
    cluster_expr, = configs["aws_eks_cluster.lab"]["vpc_config"]
    require("aws_subnet.workers" in cluster_expr["subnet_ids"].get("references", []) and
            "aws_security_group.private_operator_api.id" in cluster_expr["security_group_ids"].get("references", []),
            "control plane must use the worker subnets and dedicated operator SG")
    for group in SLOTS:
        expr = configs[f"aws_route_table_association.{group}"]
        target = "data.aws_route_table.workers.id" if group == "workers" else f"aws_route_table.{group}.id"
        require(f"aws_subnet.{group}" in expr["subnet_id"].get("references", []) and
                target in expr["route_table_id"].get("references", []), "route association outside approved subnets")
    known_workers = {values(f"aws_subnet.workers[{i}]").get("id") for i in range(2)}
    if vpc.get("subnet_ids") is not None:
        require(set(vpc["subnet_ids"]) == known_workers, "control plane outside private worker subnets")
    if vpc.get("security_group_ids") is not None:
        require(set(vpc["security_group_ids"]) == {operator.get("id")}, "incorrect control-plane operator SG")


def validate(path: str, account: str, region: str, session: str, approval: str, budget: float,
             hours: float = 2.5, reserve: float = 1, requests: int = 200_000, tfvars=None, *, recovery=None) -> list[str]:
    if recovery is None:
        cost = estimate(hours, requests, budget, reserve)
        if not cost["within_budget"]:
            raise ValueError("estimated session including reserve exceeds approved budget")
        if not math.isfinite(hours) or not 1 <= hours <= 3:
            raise ValueError("approved hours must be between one and three")
    else:
        # Keep the admission bound aligned with application/terraform/recovery.tf.
        require(tfvars and hours == 8 and math.isfinite(budget) and budget > 0,
                "expected the bounded recovery profile")
    plan = json.loads(Path(path).read_text(encoding="utf-8"))
    format_version = plan.get("format_version")
    if not isinstance(format_version, str) or not re.fullmatch(r"1\.[0-9]+", format_version):
        raise ValueError("Terraform plan JSON format is missing or has an unsupported major version")
    if plan.get("errored") is not False:
        raise ValueError("Terraform plan is errored or does not explicitly report errored=false")
    if plan.get("applyable") is not True:
        raise ValueError("Terraform plan is not applyable")
    if plan.get("complete") is not True:
        raise ValueError("Terraform plan is incomplete")
    variables = {key: item.get("value") for key, item in plan.get("variables", {}).items()}
    protected = json.loads(Path(tfvars).read_text()) if tfvars else variables
    network_keys = ("lab_vpc_id", "worker_route_table_id", "nat_gateway_id",
        "eks_secrets_key_arn", "private_operator_cidr", "operator_cidr", "management_probe_ip",
        "availability_zones", "session_started_epoch")
    expected_variables = {k: protected[k] for k in (*network_keys, "session_subnet_cidr" if recovery is None else "foundation_stack_id")}
    if recovery is not None:
        require(protected["foundation_stack_id"] == recovery["FoundationStackId"], "wrong recovery foundation")
        expected_variables.update(protected)
    else:
        require("foundation_stack_id" not in variables, "use the recovery operator for recovery plans")
    expected_variables.update({
        "aws_account_id": account,
        "aws_region": region,
        "session_id": session,
        "approval_id": approval,
        "cost_budget_usd": budget,
        "max_session_hours": hours,
        "apply_approval_phrase": "APPROVED_FOR_EPHEMERAL_APPLY",
        "eks_node_instance_type": "m7i.xlarge",
        "eks_node_min_size": 2,
        "eks_node_desired_size": 2,
        "eks_node_max_size": 2,
    })
    mismatch = {key: (value, variables.get(key)) for key, value in expected_variables.items() if variables.get(key) != value}
    if mismatch:
        raise ValueError(f"plan input mismatch: {mismatch}")
    if region != "ap-northeast-2" or (recovery is None and not 0 < budget <= 5.5):
        raise ValueError("plan is outside the approved Seoul region or USD 5.50 ceiling")

    resources = list(walk(plan.get("planned_values", {}).get("root_module", {})))
    managed = [item for item in resources if item.get("mode") == "managed" and item.get("type", "").startswith("aws_")]
    by_address = {item.get("address"): item for item in managed}
    missing = sorted(address for address in EXPECTED if address not in by_address)
    if missing:
        raise ValueError(f"required approved resources are missing from plan: {missing}")
    resource_types = [item.get("type") for item in managed]
    forbidden = sorted(set(resource_types) & FORBIDDEN_TYPES)
    if forbidden:
        raise ValueError(f"unexpected cost/network resources in plan: {forbidden}")
    unknown = sorted({kind for kind in resource_types if kind not in SESSION_AWS_TYPES})
    if unknown:
        raise ValueError(f"unreviewed AWS resource types in plan: {unknown}")
    if resource_types.count("aws_eks_cluster") != 1 or resource_types.count("aws_eks_node_group") != 1:
        raise ValueError("the plan must contain exactly one EKS cluster and one managed node group")
    if resource_types.count("aws_db_instance") != 2:
        raise ValueError("the plan must contain exactly one writer and one asynchronous reader")
    if resource_types.count("aws_wafv2_web_acl") != 1 or resource_types.count("aws_ecr_repository") != 1:
        raise ValueError("the plan must contain exactly one session WAF ACL and one ECR repository")

    node_values = by_address["aws_eks_node_group.lab"].get("values") or {}
    scaling = node_values.get("scaling_config") or []
    if len(scaling) != 1 or any(scaling[0].get(key) != 2 for key in ("min_size", "desired_size", "max_size")):
        raise ValueError("managed node group must be fixed at exactly two nodes")
    if node_values.get("instance_types") != ["m7i.xlarge"]:
        raise ValueError("managed node instance type must match the approved cost estimate")
    if node_values.get("disk_size") != 20:
        raise ValueError("worker disk size must match the 20 GB per node cost estimate")

    writer = by_address["aws_db_instance.mysql_primary"].get("values") or {}
    reader = by_address["aws_db_instance.mysql_reader"].get("values") or {}
    if writer.get("engine") != "mysql" or not re.fullmatch(r"8\.4(?:\.[0-9]+)?", str(writer.get("engine_version"))):
        raise ValueError("new writer must use standard-support MySQL 8.4")
    for db in (writer, reader):
        if db.get("engine_lifecycle_support") != "open-source-rds-extended-support-disabled":
            raise ValueError("paid RDS extended support must be explicitly disabled")
    configuration = plan.get("configuration", {}).get("root_module", {}).get("resources", [])
    check_network_plan(by_address, variables, configuration, recovery)
    replica_config = next((r for r in configuration if r.get("address") == "aws_db_instance.mysql_reader"), {})
    references = replica_config.get("expressions", {}).get("replicate_source_db", {}).get("references", [])
    if "aws_db_instance.mysql_primary.arn" not in references:
        raise ValueError("reader must inherit its engine/version from the approved writer ARN")
    if reader.get("engine_version") is not None and not re.fullmatch(r"8\.4(?:\.[0-9]+)?", str(reader["engine_version"])):
        raise ValueError("reader engine version does not match the approved writer")
    if (writer.get("instance_class"), writer.get("multi_az"), writer.get("publicly_accessible"), writer.get("allocated_storage"), writer.get("storage_type")) != (
        "db.t3.small", True, False, 20, "gp3"
    ):
        raise ValueError("writer must be private MySQL db.t3.small, Multi-AZ, gp3, 20 GB")
    if (reader.get("instance_class"), reader.get("multi_az"), reader.get("publicly_accessible")) != (
        "db.t3.small", False, False
    ):
        raise ValueError("reader must be private Single-AZ MySQL db.t3.small")

    expected_tags = {"Project": "kyobo-platform-live-lab", "Session": session, "Approval": approval}
    for resource in managed:
        values = resource.get("values") or {}
        tags = values.get("tags_all") or values.get("tags") or {}
        if tags and any(tags.get(key) != value for key, value in expected_tags.items()):
            raise ValueError(f"planned resource tag mismatch: {resource.get('address')}")

    changes = plan.get("resource_changes", [])
    aws_changes = {
        item.get("address"): item
        for item in changes
        if item.get("mode") == "managed" and item.get("type", "").startswith("aws_")
    }
    prior = plan.get("prior_state", {}).get("values", {}).get("root_module", {})
    for resource in [*walk(prior), *aws_changes.values()]:
        if resource.get("mode") == "managed" and resource["type"].startswith("aws_"):
            if resource["type"] not in SESSION_AWS_TYPES:
                raise ValueError("legacy or unreviewed managed resource in state/changes; use original checkout")
            before = resource.get("values") or resource.get("change", {}).get("before") or {}
            if before.get("id") == variables["worker_route_table_id"]:
                raise ValueError("existing worker route table must remain read-only")
    missing_actions = sorted(set(by_address) - set(aws_changes))
    if missing_actions:
        raise ValueError(f"plan omits explicit actions for managed AWS resources: {missing_actions}")

    expected_attachments = {
        "aws_iam_role_policy_attachment.ecr_readonly": (
            f"kyobo-{session}-node", "arn:aws:iam::aws:policy/AmazonEC2ContainerRegistryReadOnly"
        ),
        "aws_iam_role_policy_attachment.eks_cluster": (
            f"kyobo-{session}-eks-cluster", "arn:aws:iam::aws:policy/AmazonEKSClusterPolicy"
        ),
        "aws_iam_role_policy_attachment.eks_cni": (
            f"kyobo-{session}-node", "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
        ),
        "aws_iam_role_policy_attachment.eks_worker_node": (
            f"kyobo-{session}-node", "arn:aws:iam::aws:policy/AmazonEKSWorkerNodePolicy"
        ),
    }
    for name in ("aws_load_balancer_controller", "argo_rollouts_cloudwatch"):
        role = by_address.get(f"aws_iam_role.{name}", {}).get("values", {}).get("name")
        policy = by_address.get(f"aws_iam_policy.{name}", {}).get("values", {}).get("arn")
        if role and policy:
            expected_attachments[f"aws_iam_role_policy_attachment.{name}"] = (role, policy)
    expected_tags = {"Project": "kyobo-platform-live-lab", "Session": session, "Approval": approval}
    unsupported_actions = []
    for address, item in aws_changes.items():
        change = item.get("change", {})
        actions = change.get("actions", [])
        if actions == ["create"]:
            continue
        if actions != ["no-op"]:
            unsupported_actions.append(address)
            continue

        before = change.get("before")
        after = change.get("after")
        planned = by_address.get(address, {}).get("values")
        if not isinstance(before, dict) or not isinstance(after, dict) or before != after or after != planned:
            raise ValueError(f"pre-existing AWS resource does not match refreshed, unchanged plan state: {address}")

        tags = before.get("tags_all") or before.get("tags") or {}
        if tags:
            if any(tags.get(key) != value for key, value in expected_tags.items()):
                raise ValueError(f"pre-existing AWS resource is outside the approved session tags: {address}")
            continue

        if item.get("type") == "aws_iam_role_policy_attachment":
            expected_attachment = expected_attachments.get(address)
            if expected_attachment is None or (before.get("role"), before.get("policy_arn")) != expected_attachment:
                raise ValueError(f"untagged IAM attachment is outside the approved session roles: {address}")
            continue

        if address == "aws_vpc_security_group_ingress_rule.db_mysql_from_eks_nodes":
            db = by_address.get("aws_security_group.db", {}).get("values", {}).get("id")
            cluster = by_address["aws_eks_cluster.lab"]["values"]["vpc_config"][0].get("cluster_security_group_id")
            if not db or not cluster or (before.get("security_group_id"), before.get("referenced_security_group_id")) != (db, cluster):
                raise ValueError("untagged MySQL ingress rule outside the approved session security groups")
            continue

        association = re.fullmatch(r"aws_route_table_association\.(private_db|public|workers)\[([01])\]", address)
        if item.get("type") == "aws_route_table_association" and association:
            subnet_group, index = association.groups()
            route_table = by_address.get(f"aws_route_table.{subnet_group}", {}).get("values") or {}
            subnet = by_address.get(f"aws_subnet.{subnet_group}[{index}]", {}).get("values") or {}
            expected_rt = variables["worker_route_table_id"] if subnet_group == "workers" else route_table.get("id")
            if not expected_rt or not subnet.get("id") or before.get("route_table_id") != expected_rt or before.get("subnet_id") != subnet.get("id"):
                raise ValueError(f"untagged route-table association is outside the approved VPC subnets: {address}")
            continue

        raise ValueError(f"pre-existing untagged AWS resource has no approved ownership proof: {address}")

    if unsupported_actions:
        raise ValueError(f"plan contains AWS actions other than create/no-op: {sorted(unsupported_actions)}")
    return sorted(item.get("address", "") for item in managed)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("plan_json")
    parser.add_argument("--account", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--session", required=True)
    parser.add_argument("--approval", required=True)
    parser.add_argument("--budget", type=float, default=5.5)
    parser.add_argument("--tfvars", required=True, help="protected session inputs")
    parser.add_argument("--hours", type=float, default=2.5)
    parser.add_argument("--reserve", type=float, default=1)
    parser.add_argument("--requests", type=int, default=200_000)
    args = parser.parse_args()
    try:
        resources = validate(args.plan_json, args.account, args.region, args.session, args.approval,
                             args.budget, args.hours, args.reserve, args.requests, args.tfvars)
    except (OSError, json.JSONDecodeError, ValueError, TypeError, KeyError) as exc:
        print(f"BLOCKED: {exc}", file=sys.stderr)
        return 2
    print(f"Validated {len(resources)} AWS plan resources for {args.session} in {args.region}.")
    for address in resources:
        print(f"  {address}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
