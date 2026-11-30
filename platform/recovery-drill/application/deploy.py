"""Publish checked application endpoints for the private cluster."""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

from guards import REGION, SCRIPTS, require
from session_resources import database, owned, owner


def deploy(c, foundation, sdk, terraform_outputs, contract):
    keys = (
        "db_writer_endpoint",
        "db_reader_endpoint",
        "db_name",
        "cluster_name",
        "ecr_repository_url",
        "waf_web_acl_arn",
        "session_id",
        "approval_id",
        "vpc_id",
        "foundation_stack_id",
    )
    out = {
        key: terraform_outputs[key]["value"] for key in keys if terraform_outputs[key]["sensitive"] is False
    }
    name = "kyobo-" + c["session"]
    require(
        (
            out["session_id"],
            out["approval_id"],
            out["cluster_name"],
            out["foundation_stack_id"],
            out["vpc_id"],
            out["db_name"],
        )
        == (c["session"], c["approval"], name, c["stack_id"], foundation["VpcId"], "raffle_db"),
        "application outputs differ from the campaign",
    )
    account_region = REGION + ":" + c["account"]
    eks = sdk.client("eks").describe_cluster(name=name)["cluster"]
    network = eks["resourcesVpcConfig"]
    require(
        eks["arn"] == f"arn:aws:eks:{account_region}:cluster/{name}"
        and eks["status"] == "ACTIVE"
        and owner(c).items() <= eks["tags"].items()
        and network["vpcId"] == foundation["VpcId"]
        and network["endpointPrivateAccess"]
        and not network["endpointPublicAccess"]
        and set(network["subnetIds"]) == {foundation["WorkloadSubnetAId"], foundation["WorkloadSubnetBId"]}
        and any(
            p["provider"]["keyArn"] == foundation["KmsKeyArn"] and "secrets" in p["resources"]
            for p in eks["encryptionConfig"]
        ),
        "unexpected EKS cluster or network",
    )
    ecr = sdk.client("ecr")
    repo_name = name + "/data-pipeline-app"
    (repo,) = ecr.describe_repositories(repositoryNames=[repo_name])["repositories"]
    require(
        repo["repositoryArn"] == f"arn:aws:ecr:{account_region}:repository/{repo_name}"
        and repo["repositoryUri"] == out["ecr_repository_url"]
        and repo["imageTagMutability"] == "IMMUTABLE",
        "unexpected ECR repository",
    )
    owned(c, ecr.list_tags_for_resource(resourceArn=repo["repositoryArn"])["tags"])
    for role, key in (("primary", "db_writer_endpoint"), ("reader", "db_reader_endpoint")):
        db = database(sdk.client("rds"), c, foundation, role)
        require(
            db
            and db["DBInstanceStatus"] == "available"
            and not db["PubliclyAccessible"]
            and (db["Endpoint"]["Address"], db["Endpoint"]["Port"]) == (out[key], 3306)
            and db["StorageEncrypted"]
            and db["Engine"] == "mysql",
            "unexpected RDS endpoint",
        )
        if role == "primary":
            require(db["DBName"] == out["db_name"], "unexpected writer schema")
    waf = out["waf_web_acl_arn"]
    prefix = f"arn:aws:wafv2:{account_region}:regional/webacl/{name}-web-acl/"
    require(
        re.fullmatch(re.escape(prefix) + r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", waf),
        "unexpected WAF ARN",
    )
    owned(c, sdk.client("wafv2").list_tags_for_resource(ResourceARN=waf)["TagInfoForResource"]["TagList"])

    # Generate the kubeconfig directly from this verified cluster. Avoid merging
    # local contexts or credential plugins from another run.
    kubeconfig = contract.parent / "kubeconfig"
    env = dict(
        os.environ,
        KUBE_CONTEXT=name,
        KUBECONFIG=str(kubeconfig),
        EXPECTED_ACCOUNT_ID=c["account"],
        SESSION_ID=c["session"],
        APPROVAL_ID=c["approval"],
        RECOVERY_DRILL_CONTRACT=str(contract),
    )
    with tempfile.TemporaryDirectory(dir=contract.parent) as temp:
        target = Path(temp) / "kubeconfig"
        imds_env = {k: v for k, v in env.items() if k not in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE")}
        subprocess.run(
            [
                "aws",
                "--region",
                REGION,
                "eks",
                "update-kubeconfig",
                "--name",
                name,
                "--alias",
                name,
                "--kubeconfig",
                str(target),
            ],
            env=imds_env,
            check=True,
            stdout=subprocess.DEVNULL,
        )
        target.chmod(0o600)
        os.replace(target, kubeconfig)
    subprocess.run(
        ["python3", str(SCRIPTS / "check_private_kube.py"), name],
        input=json.dumps({"cluster": eks}, default=str),
        text=True,
        env=env,
        check=True,
    )
    subprocess.run(
        ["kubectl", "--context", name, "auth", "can-i", "*", "*", "--all-namespaces", "--quiet"],
        env=env,
        check=True,
    )
    return {**out, "kms_key_arn": foundation["KmsKeyArn"]}
