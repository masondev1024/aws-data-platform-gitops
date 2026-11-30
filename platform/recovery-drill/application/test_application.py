"""Exercise runner cleanup and authority boundaries without AWS access."""

import json
import sys
from argparse import Namespace
from fnmatch import fnmatchcase
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import appctl
import iam
import session_resources as resources

C = {
    "account": "123456789012",
    "session": "sample-run",
    "approval": "SS0-20261124-example",
    "start_epoch": 1795420800,
    "bucket": "test-control",
    "stack_id": "foundation",
}
F = {"VpcId": "vpc-owned"}


class Missing(Exception):
    pass


def sm_info(suffix, **extra):
    name = f"kyobo-live-lab/{C['session']}/{suffix}"
    return dict(
        Name=name,
        ARN=f"arn:aws:secretsmanager:ap-northeast-2:{C['account']}:secret:{name}-ABC123",
        Tags=[{"Key": k, "Value": v} for k, v in resources.owner(C).items()],
        **extra,
    )


def secret_client():
    return Mock(exceptions=SimpleNamespace(ResourceNotFoundException=Missing))


def test_secret_cleanup_verifies_both_and_resumes_after_accept(monkeypatch):
    client = secret_client()
    workload = sm_info("workload", DeletedDate=1)
    master = sm_info("mysql-master-password")
    client.describe_secret.side_effect = [workload, master, workload, Missing(), Missing()]
    client.delete_secret.return_value = {"ARN": master["ARN"]}
    monkeypatch.setattr(resources.time, "sleep", lambda seconds: None)
    resources.cleanup_secrets(client, C)
    client.delete_secret.assert_called_once_with(SecretId=master["ARN"], ForceDeleteWithoutRecovery=True)
    client.describe_secret.side_effect = [Missing()] * 4
    resources.cleanup_secrets(client, C)
    assert client.delete_secret.call_count == 1


def test_secret_cleanup_denies_foreign_owner_before_mutation():
    client = secret_client()
    foreign = sm_info("mysql-master-password")
    foreign["Tags"][0]["Value"] = "another-project"
    client.describe_secret.side_effect = [sm_info("workload"), foreign]
    with pytest.raises(ValueError, match="ownership"):
        resources.cleanup_secrets(client, C)
    client.delete_secret.assert_not_called()


def test_secret_cleanup_denies_failed_verification():
    client = secret_client()
    client.describe_secret.side_effect = [Missing(), PermissionError()]
    with pytest.raises(PermissionError):
        resources.cleanup_secrets(client, C)
    client.delete_secret.assert_not_called()


def test_prepare_resumes_without_overwriting_existing_master():
    client = secret_client()
    client.describe_secret.return_value = sm_info(
        "mysql-master-password", VersionIdsToStages={"version": ["AWSCURRENT"]}
    )
    resources.ensure_master(client, C)
    client.create_secret.assert_not_called()


def test_db_deletion_accepted_then_absent(monkeypatch):
    name = "kyobo-sample-run-mysql-reader"
    data = {
        "DBInstanceIdentifier": name,
        "DBInstanceArn": f"arn:aws:rds:ap-northeast-2:{C['account']}:db:{name}",
        "DBSubnetGroup": F,
        "TagList": sm_info("workload")["Tags"],
        "DBInstanceStatus": "deleting",
    }
    client = Mock(exceptions=SimpleNamespace(DBInstanceNotFoundFault=Missing))
    client.describe_db_instances.side_effect = [{"DBInstances": [data]}, Missing(), Missing(), Missing()]
    monkeypatch.setattr(resources.time, "sleep", lambda seconds: None)
    resources.reconcile_databases(client, C, F, must_be_absent=True)
    client.delete_db_instance.assert_not_called()
    data["DBInstanceStatus"] = "available"
    client.describe_db_instances.side_effect = [{"DBInstances": [data]}, Missing()]
    with pytest.raises(ValueError, match="still present"):
        resources.reconcile_databases(client, C, F, must_be_absent=True)


@pytest.mark.parametrize("mutation", ["missing-intent", "foundation", "state", "account"])
def test_application_secret_gate_rejects_registry_mismatch(monkeypatch, mutation):
    row = {
        "state": {"S": "armed"},
        "start_epoch": {"N": str(C["start_epoch"])},
        "approval": {"S": C["approval"]},
        "account": {"S": C["account"]},
        "application_intent": {"BOOL": True},
        "foundation_id": {"S": C["stack_id"]},
    }
    monkeypatch.setattr(appctl, "aws", lambda *args: {"Item": row})
    appctl.application_intent(C, cleanup=False)
    if mutation == "missing-intent":
        del row["application_intent"]
    else:
        row[{"foundation": "foundation_id"}.get(mutation, mutation)] = {"S": "wrong"}
    with pytest.raises(ValueError):
        appctl.application_intent(C, cleanup=False)


def test_runner_can_only_read_the_exact_eks_nodegroup_service_linked_role():
    docs = iam.resources(C["account"], C["session"], C["approval"], C["bucket"])["Resources"]
    prefix = f"arn:aws:iam::{C['account']}:role/aws-service-role/"
    target = prefix + "eks-nodegroup.amazonaws.com/AWSServiceRoleForAmazonEKSNodegroup"
    neighbors = [
        prefix + "eks.amazonaws.com/AWSServiceRoleForAmazonEKS",
        prefix + "rds.amazonaws.com/AWSServiceRoleForRDS",
        prefix + "autoscaling.amazonaws.com/AWSServiceRoleForAutoScaling",
        prefix + "elasticloadbalancing.amazonaws.com/AWSServiceRoleForElasticLoadBalancing",
        target.replace(C["account"], "999999999999"),
    ]
    for arn in [target, *neighbors]:
        matches = []
        for policy in ("Identity", "Application", "Control"):
            for stmt in docs[policy]["Properties"]["PolicyDocument"]["Statement"]:
                patterns = stmt["Resource"] if isinstance(stmt["Resource"], list) else [stmt["Resource"]]
                if any(a.startswith("iam:") or a == "*" for a in stmt["Action"]):
                    if any(fnmatchcase(arn, pattern) for pattern in patterns):
                        matches.append((policy, stmt))
        expected = {"Effect": "Allow", "Action": ["iam:GetRole"], "Resource": target}
        assert matches == ([("Identity", expected)] if arn == target else [])


def test_scoped_policy_maximum_identity_and_boundary():
    docs = iam.resources(C["account"], "s" * 28, "SS0-20261124-" + "a" * 40, "b" * 63)["Resources"]
    assert docs.keys() == iam.POLICIES
    statements = [
        s
        for name in ("Control", "Application", "Identity")
        for s in docs[name]["Properties"]["PolicyDocument"]["Statement"]
    ]
    assert "AdministratorAccess" not in json.dumps(statements)
    passed = [s for s in statements if "iam:PassRole" in s["Action"]]
    assert len(passed) == 2
    assert all(
        "*" not in s["Resource"] and "iam:PassedToService" in s["Condition"]["StringEquals"] for s in passed
    )
    (secret,) = [s for s in statements if "secretsmanager:DeleteSecret" in s["Action"]]
    assert len(secret["Resource"]) == 2 and all(arn.endswith("-??????") for arn in secret["Resource"])
    assert "aws:ResourceTag/Approval" in secret["Condition"]["StringEquals"]
    (cert,) = [s for s in statements if "acm:GetCertificate" in s["Action"]]
    assert set(cert["Condition"]["StringEquals"]) == {"aws:ResourceTag/" + k for k in resources.owner(C)}


def test_cleanup_resumes_without_template_or_foundation_role(monkeypatch):
    a = Namespace(
        action="cleanup",
        session=C["session"],
        account=C["account"],
        approval=C["approval"],
        bucket=C["bucket"],
        start_epoch=str(C["start_epoch"]),
        policy_stack_id="policy-stack",
    )
    monkeypatch.setattr(
        iam, "resources", lambda *args: pytest.fail("cleanup tried to render a policy template")
    )
    monkeypatch.setattr(iam, "verify_stack", lambda *args: {"StackStatus": "DELETE_IN_PROGRESS"})
    aws = Mock(side_effect=[{"Account": C["account"]}, {}])
    monkeypatch.setattr(iam, "aws", aws)
    assert iam.command(a) == {"status": "deleted"}
    assert aws.call_args.args == (
        "cloudformation",
        "wait",
        "stack-delete-complete",
        "--stack-name",
        "policy-stack",
    )


@pytest.mark.parametrize(("action", "role"), [
    ("prepare", "denied"), ("plan", "denied"), ("apply", "denied"),
    ("apply", "wrong-account"), ("plan", "expected"),
    ("teardown", "unused"), ("destroy", "unused"),
])
def test_runner_role_probe_precedes_terraform_and_never_blocks_cleanup(tmp_path, monkeypatch, action, role):
    import boto3
    import subprocess

    contract = tmp_path / "contract.json"
    config = {**C, "checkout_sha256": "e" * 64}
    contract.write_text(json.dumps(config))
    contract.chmod(0o600)
    monkeypatch.setattr(appctl, "Path", lambda _: contract)
    monkeypatch.setattr(appctl, "EVIDENCE", tmp_path)
    monkeypatch.setattr(appctl.os, "environ", {})
    monkeypatch.setattr(appctl, "contract_identity", lambda _: None)
    monkeypatch.setattr(appctl, "checkout_digest", lambda: config["checkout_sha256"])
    monkeypatch.setattr(appctl, "paid_gate", lambda _: None)
    monkeypatch.setattr(appctl, "application_intent", lambda *a, **k: None)
    calls = []
    def checked_foundation(*args, **kwargs):
        calls.append("foundation")
        return {}
    monkeypatch.setattr(appctl, "foundation", checked_foundation)
    def get_role(*args):
        assert args == ("iam", "get-role", "--role-name", "AWSServiceRoleForAmazonEKSNodegroup")
        assert appctl.os.environ["AWS_PROFILE"] == "recovery-runner"
        calls.append("probe")
        if role == "denied":
            raise subprocess.CalledProcessError(254, "aws iam get-role")
        account = C["account"] if role == "expected" else "999999999999"
        return {"Role": {"Arn": f"arn:aws:iam::{account}:role/aws-service-role/eks-nodegroup.amazonaws.com/{args[-1]}"}}
    monkeypatch.setattr(appctl, "aws", get_role)
    monkeypatch.setattr(boto3.session, "Session", lambda **kwargs: None)
    class ReachedBackend(Exception):
        pass
    def check_bucket(_):
        calls.append("backend")
        raise ReachedBackend
    monkeypatch.setattr(appctl, "check_bucket", check_bucket)
    expected = {"denied": subprocess.CalledProcessError, "wrong-account": ValueError}.get(role, ReachedBackend)
    with pytest.raises(expected):
        appctl.main(Namespace(action=action, contract=contract))
    assert calls == (["foundation", "backend"] if role == "unused" else
                     ["foundation", "probe", "backend"] if role == "expected" else ["foundation", "probe"])
