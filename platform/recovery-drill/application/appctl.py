#!/usr/bin/env python3
"""Private SSM runner. Every paid phase revalidates the pinned source, parent control and stack."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from guards import (
    REGION,
    ROOT,
    SCRIPTS,
    TF,
    aws,
    checkout_digest,
    contract_identity,
    deadlines,
    estimate,
    foundation,
    require,
    topology,
)
from live_lab_lifecycle import validate_state
from session_resources import (
    cleanup_certificates,
    cleanup_secrets,
    ensure_master,
    reconcile_databases,
    verify_alb_absent,
    wait_cluster_transition,
)
from validate_session_plan import validate

EVIDENCE = ROOT / "platform/live-lab/evidence"
APPLICATION = {
    "terraform_data.approval_gate",
    "aws_db_subnet_group.mysql",
    "aws_eks_cluster.lab",
    "aws_eks_node_group.lab",
    "aws_db_instance.mysql_primary",
    "aws_db_instance.mysql_reader",
    "aws_ecr_repository.app",
    "aws_wafv2_web_acl.lab",
    "aws_iam_openid_connect_provider.eks",
    "aws_security_group.db",
    "aws_security_group.db_fenced",
    "aws_security_group.private_operator_api",
    "aws_vpc_security_group_ingress_rule.db_mysql_from_eks_nodes",
    "aws_vpc_security_group_ingress_rule.db_mysql_from_runner",
    *(
        "aws_iam_role." + n
        for n in ("eks_cluster", "eks_node", "aws_load_balancer_controller", "argo_rollouts_cloudwatch")
    ),
    *("aws_iam_policy." + n for n in ("aws_load_balancer_controller", "argo_rollouts_cloudwatch")),
    *(
        "aws_iam_role_policy_attachment." + n
        for n in (
            "eks_cluster",
            "eks_worker_node",
            "eks_cni",
            "ecr_readonly",
            "aws_load_balancer_controller",
            "argo_rollouts_cloudwatch",
        )
    ),
}


def tf(*args, capture=False):
    result = subprocess.run(
        ["terraform", f"-chdir={TF}", *args], stdout=subprocess.PIPE if capture else sys.stderr, check=True
    )
    return result.stdout if capture else None


def managed_state():
    addresses = tf("state", "list", capture=True).decode().splitlines()
    managed = {a for a in addresses if not a.startswith("data.")}
    require(managed <= APPLICATION, "foreign Terraform state")
    return managed


def prefix(c):
    return f"runs/{c['session']}/application/"


def store(c, key, path):
    result = aws(
        "s3api",
        "put-object",
        "--expected-bucket-owner",
        c["account"],
        "--bucket",
        c["bucket"],
        "--key",
        prefix(c) + key,
        "--body",
        str(path),
        "--server-side-encryption",
        "AES256",
    )
    require(result.get("VersionId") not in (None, "", "null"), "durable object write lacks a version ID")
    return result["VersionId"]


def fetch(c, key, path, *, version=None):
    result = aws(
        "s3api",
        "get-object",
        "--expected-bucket-owner",
        c["account"],
        "--bucket",
        c["bucket"],
        "--key",
        prefix(c) + key,
        *(["--version-id", version] if version else []),
        str(path),
    )
    require(version is None or result.get("VersionId") == version, "unexpected S3 object version")


def durable_key(c, relative):
    key = prefix(c) + relative
    listing = aws(
        "s3api",
        "list-object-versions",
        "--expected-bucket-owner",
        c["account"],
        "--bucket",
        c["bucket"],
        "--prefix",
        key,
    )
    require(
        not any(x["Key"] == key and x["IsLatest"] for x in listing.get("DeleteMarkers", [])),
        "durable application evidence/state has been deleted; inspect version history",
    )
    return any(x["Key"] == key and x["IsLatest"] for x in listing.get("Versions", []))


def plan_binding(c, digest):
    return {
        **{k: c[k] for k in ("account", "session", "approval", "stack_id", "checkout_sha256")},
        "plan_sha256": digest,
    }


def session_vars(c, o):
    quote = estimate(c["usdkrw"])
    require(quote["within_budget"], "parent budget exceeds approved ceiling")
    return {
        "aws_region": REGION,
        "aws_account_id": c["account"],
        "session_id": c["session"],
        "approval_id": c["approval"],
        "operator_name": "recovery-ssm",
        "recovery_contact": "recovery-coordinator",
        "foundation_stack_id": c["stack_id"],
        "max_session_hours": quote["total_hours_including_cleanup"],
        "session_started_epoch": c["start_epoch"],
        "cost_budget_usd": round(float(quote["usage_usd"]) + float(quote["reserve_usd"]), 4),
        "availability_zones": [o["AvailabilityZoneA"], o["AvailabilityZoneB"]],
        "db_master_password_secret_id": f"kyobo-live-lab/{c['session']}/mysql-master-password",
        "apply_approval_phrase": "APPROVED_FOR_EPHEMERAL_APPLY",
        "lab_vpc_id": o["VpcId"],
        "worker_route_table_id": o["WorkerRouteTableAId"],
        "nat_gateway_id": o["NatGatewayAId"],
        "operator_cidr": o["RunnerPrivateCidr"],
        "private_operator_cidr": o["RunnerPrivateCidr"],
        "management_probe_ip": o["ProbePrivateIp"],
        "eks_secrets_key_arn": o["KmsKeyArn"],
    }


def check_bucket(c):
    bucket = c["bucket"]
    args = ("--bucket", bucket, "--expected-bucket-owner", c["account"])
    require(
        aws("s3api", "get-bucket-versioning", *args).get("Status") == "Enabled",
        "state bucket must be versioned",
    )
    block = aws("s3api", "get-public-access-block", *args)["PublicAccessBlockConfiguration"]
    require(
        all(
            block.get(k) is True
            for k in ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets")
        ),
        "public state bucket",
    )
    require(
        aws("s3api", "get-bucket-location", *args)["LocationConstraint"] == REGION,
        "state bucket outside Seoul",
    )


def initialize(c):
    bucket = c["bucket"]
    expected = {
        ".terraform.lock.hcl",
        "main.tf",
        "outputs.tf",
        "variables.tf",
        "versions.tf",
        "policies",
        "network_override.tf",
        "recovery.tf",
    }
    require(
        {p.name for p in TF.iterdir()} == expected, "unexpected file in the pinned application Terraform root"
    )
    data = EVIDENCE / c["session"] / "terraform-data"
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.environ["TF_DATA_DIR"] = str(data)
    tf(
        "init",
        "-input=false",
        "-reconfigure",
        "-lockfile=readonly",
        f"-backend-config=bucket={bucket}",
        f"-backend-config=key={prefix(c)}terraform.tfstate",
        f"-backend-config=region={REGION}",
        f'-backend-config=allowed_account_ids=["{c["account"]}"]',
        "-backend-config=encrypt=true",
        "-backend-config=use_lockfile=true",
    )
    require(tf("workspace", "show", capture=True).strip() == b"default", "unexpected Terraform workspace")


def guarded_plan(path, cfg, o, *, destroy=False, state=False):
    doc = json.loads(path.read_bytes())
    root = (doc if state else doc.get("prior_state", {})).get("values", {}).get("root_module", {})
    require(not root.get("child_modules"), "unreviewed nested state")
    existing = {r["address"] for r in root.get("resources", []) if r.get("mode") == "managed"}
    require(existing <= APPLICATION, "unreviewed managed state")
    changes = {r["address"]: r for r in doc.get("resource_changes", []) if r.get("mode") == "managed"}
    require(set(changes) <= APPLICATION, "unreviewed managed action")
    if state or destroy:
        if destroy:
            require(
                doc.get("complete") is True and doc.get("errored") is False and doc.get("applyable") is True,
                "incomplete, errored or inapplicable destroy plan",
            )
            require(
                set(changes) == existing
                and all(r["change"]["actions"] == ["delete"] for r in changes.values()),
                "incomplete destroy actions",
            )
        validate_state(
            str(path),
            cfg["session_id"],
            cfg["approval_id"],
            str(vars_path(cfg)),
            destroy_plan=destroy,
            runner_sg=o["RunnerSecurityGroupId"],
        )
        return
    planned = doc["planned_values"]["root_module"]
    require(
        not planned.get("child_modules")
        and {r["address"] for r in planned["resources"] if r["mode"] == "managed"}
        == set(changes)
        == APPLICATION,
        "incomplete application plan",
    )
    require(
        all(r["change"]["actions"] in (["create"], ["no-op"]) for r in changes.values()),
        "unexpected application action",
    )
    require(
        all(not r["change"].get("importing") and not r.get("previous_address") for r in changes.values()),
        "application import or move is outside this profile",
    )
    validate(
        str(path),
        cfg["aws_account_id"],
        REGION,
        cfg["session_id"],
        cfg["approval_id"],
        cfg["cost_budget_usd"],
        hours=cfg["max_session_hours"],
        tfvars=vars_path(cfg),
        recovery=o,
    )


def vars_path(cfg):
    return EVIDENCE / (cfg["session_id"] + ".recovery.tfvars.json")


def write_json(path, value):
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as f:
        json.dump(value, f, sort_keys=True)
    os.replace(f.name, path)


def paid_gate(c):
    cutoff, _ = deadlines(c["start_epoch"])
    require(c["start_epoch"] <= time.time() < cutoff, "outside paid work window")
    # The coordinator owns timer implementation and target verification.
    from control import verify_application_watchdog

    verify_application_watchdog(c)


def application_intent(c, *, cleanup):
    registration = aws(
        "dynamodb",
        "get-item",
        "--table-name",
        "drill-control-" + c["session"],
        "--consistent-read",
        "--key",
        json.dumps({"session_id": {"S": c["session"]}}),
    )["Item"]
    require(
        registration.get("application_intent") == {"BOOL": True}
        and registration.get("foundation_id") == {"S": c["stack_id"]},
        "application intent must be durable for this foundation before runner operations",
    )
    state = "cleaning" if cleanup else "armed"
    require(
        registration["state"]["S"] == state
        and registration["approval"]["S"] == c["approval"]
        and registration["account"]["S"] == c["account"]
        and int(registration["start_epoch"]["N"]) == c["start_epoch"],
        "registry ownership or execution phase mismatch",
    )


def main(args):
    if args.action == "digest":
        print(checkout_digest())
        return
    os.umask(0o077)
    require(
        args.contract == Path("/opt/recovery-drill/contract.json"), "expected installed private contract path"
    )
    info = args.contract.lstat()
    require(
        stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == os.geteuid(),
        "runner contract must be an owned private 0600 file",
    )
    c = json.loads(args.contract.read_bytes())
    contract_identity(c)
    require(checkout_digest() == c["checkout_sha256"], "reviewed source digest mismatch")
    require(
        not any(k.startswith(("TF_CLI_ARGS", "TF_VAR_", "AWS_ENDPOINT_URL")) for k in os.environ)
        and not any(
            os.getenv(k)
            for k in (
                "TF_WORKSPACE",
                "TF_CLI_CONFIG_FILE",
                "AWS_ACCESS_KEY_ID",
                "AWS_SECRET_ACCESS_KEY",
                "AWS_SESSION_TOKEN",
                "AWS_WEB_IDENTITY_TOKEN_FILE",
                "AWS_ROLE_ARN",
                "AWS_CONTAINER_CREDENTIALS_FULL_URI",
                "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
                "AWS_EC2_METADATA_SERVICE_ENDPOINT",
            )
        ),
        "unexpected Terraform or AWS credential/endpoint override",
    )
    # Named profile for the legacy AWS CLI/kubectl exec calls, backed solely by IMDS.
    directory = EVIDENCE / c["session"]
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    config, credentials = directory / "runner-aws-config", directory / "empty-credentials"
    config.write_text("[profile recovery-runner]\nregion = " + REGION + "\n")
    credentials.write_text("")
    os.environ.update(
        AWS_PROFILE="recovery-runner",
        AWS_CONFIG_FILE=str(config),
        AWS_SHARED_CREDENTIALS_FILE=str(credentials),
        AWS_EC2_METADATA_DISABLED="false",
    )
    os.environ.update(
        AWS_REGION=REGION, AWS_DEFAULT_REGION=REGION, AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true"
    )
    cleanup = args.action in ("teardown", "destroy", "state", "cleanup-secrets", "alb-absent")
    if not cleanup:
        paid_gate(c)
    application_intent(c, cleanup=cleanup)
    o = foundation(c, cleanup=cleanup)
    if args.action in ("prepare", "plan", "apply"):
        role_name = "AWSServiceRoleForAmazonEKSNodegroup"
        role = aws("iam", "get-role", "--role-name", role_name)["Role"]
        expected = f"arn:aws:iam::{c['account']}:role/aws-service-role/eks-nodegroup.amazonaws.com/{role_name}"
        require(role["Arn"] == expected, "unexpected EKS node group service-linked role")
    import boto3

    sdk = boto3.session.Session(region_name=REGION)
    if args.action in ("alb-absent", "cleanup-secrets"):
        verify_alb_absent(sdk.client("elbv2"), c)
    if args.action == "alb-absent":
        return
    if args.action == "cleanup-secrets":
        reconcile_databases(sdk.client("rds"), c, o, must_be_absent=True)
        cleanup_secrets(sdk.client("secretsmanager"), c)
        cleanup_certificates(sdk, c, args.contract.parent)
        return
    check_bucket(c)
    if not cleanup or durable_key(c, "terraform.tfstate"):
        initialize(c)
    with tempfile.TemporaryDirectory(dir=EVIDENCE) as scratch:
        temp = Path(scratch)
        varfile = vars_path({"session_id": c["session"]})
        if args.action == "prepare":
            topology(c, o)
            cfg = session_vars(c, o)
            write_json(varfile, cfg)
            if durable_key(c, "inputs.json"):
                fetch(c, "inputs.json", temp / "prior-inputs")
                require(
                    json.loads((temp / "prior-inputs").read_bytes()) == cfg, "prior application inputs differ"
                )
            else:
                require(not durable_key(c, "terraform.tfstate"), "state exists without durable inputs")
                store(c, "inputs.json", varfile)
            paid_gate(c)
            application_intent(c, cleanup=False)
            ensure_master(sdk.client("secretsmanager"), c)
            print(varfile)
            return
        if cleanup and not durable_key(c, "inputs.json"):
            require(not durable_key(c, "terraform.tfstate"), "state exists without durable inputs")
            cfg = session_vars(c, o)
        else:
            fetch(c, "inputs.json", temp / "inputs")
            cfg = json.loads((temp / "inputs").read_bytes())
        if not cleanup:
            topology(c, o)
        require(cfg == session_vars(c, o), "durable inputs differ from current foundation")
        write_json(varfile, cfg)
        plan, shown = temp / "saved.tfplan", temp / "show.json"
        if args.action == "deploy":
            from deploy import deploy

            output = deploy(c, o, sdk, json.loads(tf("output", "-json", capture=True)), args.contract)
            target = args.contract.parent / "application-outputs.json"
            write_json(target, output)
            version = store(c, "outputs.json", target)
            print(json.dumps({"outputs_version": version, "path": str(target)}))
            return
        if args.action == "teardown":
            wait_cluster_transition(sdk.client("eks"), c, o)
            env = dict(
                os.environ,
                EXPECTED_ACCOUNT_ID=c["account"],
                SESSION_ID=c["session"],
                APPROVAL_ID=c["approval"],
                KUBECONFIG=str(args.contract.parent / "kubeconfig"),
                LIVE_LAB_RUN_ID=c["session"],
                LIVE_LAB_TFVARS=str(varfile),
                KUBE_CONTEXT="kyobo-" + c["session"],
                TEARDOWN_CONFIRM=f"destroy-{c['session']}-{REGION}",
                RECOVERY_DRILL_CONTRACT=str(args.contract.resolve()),
            )
            subprocess.run(["bash", str(SCRIPTS / "teardown_live_lab.sh")], env=env, cwd=ROOT, check=True)
            inventory = EVIDENCE / f"{c['session']}-{c['session']}-residual-inventory.json"
            require(
                json.loads(inventory.read_bytes())["status"] == "no_live_tagged_resources_observed",
                "tagged resource inventory incomplete",
            )
            inventory_version = store(c, "residual-inventory.json", inventory)
            require(
                not durable_key(c, "terraform.tfstate") or not managed_state(),
                "application Terraform state still populated",
            )
            receipt = {
                "inventory_version": inventory_version,
                "session": c["session"],
                "approval": c["approval"],
                "stack_id": c["stack_id"],
                "state_empty": True,
                "inventory_verified": True,
                "status": "completed",
                "completed_epoch": int(time.time()),
            }
            write_json(temp / "receipt", receipt)
            store(c, "teardown.json", temp / "receipt")
            print(json.dumps(receipt))
            return
        if args.action in ("state", "destroy"):
            if not durable_key(c, "terraform.tfstate"):
                print("empty")
                return
            if not managed_state():
                print("empty")
                return
            shown.write_bytes(tf("show", "-json", capture=True))
            guarded_plan(shown, cfg, o, state=True)
            if args.action == "state":
                print("managed")
                return
        if args.action == "destroy":
            verify_alb_absent(sdk.client("elbv2"), c)
            require(
                os.getenv("TEARDOWN_CONFIRM") == f"destroy-{c['session']}-{REGION}",
                "missing scoped destroy confirmation",
            )
            reconcile_databases(sdk.client("rds"), c, o, must_be_absent=False)
            lbs = aws(
                "resourcegroupstaggingapi",
                "get-resources",
                "--resource-type-filters",
                "elasticloadbalancing:loadbalancer",
                "--tag-filters",
                "Key=Project,Values=kyobo-platform-live-lab",
                "Key=Session,Values=" + c["session"],
                "Key=Approval,Values=" + c["approval"],
            )
            require(not lbs["ResourceTagMappingList"], "controller-owned load balancer still present")
        if args.action in ("plan", "destroy"):
            destroy = args.action == "destroy"
            tf(
                "plan",
                *(["-destroy"] if destroy else []),
                "-input=false",
                "-lock-timeout=30s",
                f"-var-file={varfile}",
                f"-out={plan}",
            )
            shown.write_bytes(tf("show", "-json", str(plan), capture=True))
            guarded_plan(shown, cfg, o, destroy=destroy)
            digest = hashlib.sha256(plan.read_bytes()).hexdigest()
            version = store(c, ("destroy/" if destroy else "plans/") + digest + ".tfplan", plan)
            if not destroy:
                write_json(temp / "binding", {**plan_binding(c, digest), "version": version})
                store(c, "plans/" + digest + ".json", temp / "binding")
                print(digest)
                return
        else:
            require(
                args.action == "apply" and re.fullmatch("[a-f0-9]{64}", args.plan_sha256 or ""),
                "exact approved binary plan digest required",
            )
            digest = args.plan_sha256
            fetch(c, "plans/" + digest + ".json", temp / "binding")
            binding = json.loads((temp / "binding").read_bytes())
            version = binding.pop("version")
            require(
                binding == plan_binding(c, digest)
                and isinstance(version, str)
                and version not in ("", "null"),
                "plan binding differs from this source or campaign",
            )
            fetch(c, "plans/" + digest + ".tfplan", plan, version=version)
            require(hashlib.sha256(plan.read_bytes()).hexdigest() == digest, "unapproved binary plan bytes")
            shown.write_bytes(tf("show", "-json", str(plan), capture=True))
            guarded_plan(shown, cfg, o)
            paid_gate(c)
            require(
                time.time() + 90 * 60 < deadlines(c["start_epoch"])[0],
                "less than 90 minutes before cleanup; refuse a new application apply",
            )
        require(hashlib.sha256(plan.read_bytes()).hexdigest() == digest, "saved plan digest changed")
        tf("apply", "-input=false", "-lock-timeout=30s", str(plan))
        if args.action == "destroy":
            require(not managed_state(), "application state still populated")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action",
        choices=[
            "digest",
            "prepare",
            "plan",
            "apply",
            "deploy",
            "teardown",
            "state",
            "destroy",
            "cleanup-secrets",
            "alb-absent",
        ],
    )
    parser.add_argument("--contract", type=Path)
    parser.add_argument("--plan-sha256")
    a = parser.parse_args()
    if a.action != "digest" and not a.contract:
        parser.error("--contract required")
    # SSM can redeliver a command or the cloud timer can start during apply.
    # Hold the runner lock for the whole phase, including writing evidence.
    if a.action in ("prepare", "plan", "apply", "deploy", "teardown"):
        with Path("/opt/recovery-drill/application.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            main(a)
    else:
        main(a)
