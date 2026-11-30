#!/usr/bin/env python3
"""Coordinator-only IAM stack. Provision unattached policies before the paid foundation."""

import argparse
import json
import re
import subprocess
import tempfile
import time
from pathlib import Path

REGION = "ap-northeast-2"
POLICIES = {"Control", "Application", "Identity", "ControllerLimit", "MetricsLimit"}
TF = Path(__file__).resolve().parent / "terraform"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def aws(*args):
    output = subprocess.check_output(["aws", "--region", REGION, "--no-cli-pager", "--output", "json", *args])
    return json.loads(output) if output.strip() else {}


def statement(actions, resources, **condition):
    return {
        "Effect": "Allow",
        "Action": actions.split(),
        "Resource": resources,
        **({"Condition": condition} if condition else {}),
    }


def document(statements):
    return {"Version": "2012-10-17", "Statement": statements}


def validate_identity(account, session, approval, bucket):
    require(
        re.fullmatch(r"[0-9]{12}", account)
        and re.fullmatch(r"[a-z][a-z0-9-]{5,27}", session)
        and re.fullmatch(r"SS0-[0-9]{8}-[A-Za-z0-9._-]{3,40}", approval)
        and re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket),
        "invalid campaign identity",
    )


def resources(account, session, approval, bucket):
    validate_identity(account, session, approval, bucket)
    prefix = f"kyobo-{session}"
    iam = f"arn:aws:iam::{account}:"
    region = f"{REGION}:{account}:"
    s3 = "arn:aws:s3:::" + bucket
    tag = lambda scope: {
        f"aws:{scope}Tag/{k}": v
        for k, v in {"Session": session, "Approval": approval, "Project": "kyobo-platform-live-lab"}.items()
    }
    req, owned = tag("Request"), tag("Resource")
    regional = {"aws:RequestedRegion": REGION}
    st = statement
    control = [
        st("scheduler:GetSchedule", f"arn:aws:scheduler:{region}schedule/default/drill-cleanup-{session}"),
        st("codebuild:BatchGetProjects", f"arn:aws:codebuild:{region}project/drill-cleanup-{session}"),
        st(
            "dynamodb:GetItem",
            f"arn:aws:dynamodb:{region}table/drill-control-{session}",
            **{"ForAllValues:StringEquals": {"dynamodb:LeadingKeys": [session]}},
        ),
        st("s3:GetBucketVersioning s3:GetBucketLocation s3:GetBucketPublicAccessBlock", s3),
        st("s3:ListBucket", s3),  # The session bucket also needs unconditioned HEAD for absent state.
        st("s3:ListBucketVersions", s3, StringLike={"s3:prefix": ["runs/" + session + "/application/*"]}),
        st("s3:GetObject s3:GetObjectVersion s3:PutObject", s3 + "/runs/" + session + "/application/*"),
        st("s3:DeleteObject", s3 + "/runs/" + session + "/application/terraform.tfstate.tflock"),
        st("s3:GetObject s3:GetObjectVersion", s3 + "/control/*"),
        st(
            "cloudformation:DescribeStacks cloudformation:GetTemplate cloudformation:ListStackResources",
            f"arn:aws:cloudformation:{region}stack/drill-foundation-{session}/*",
        ),
        st(
            "ec2:Describe* rds:Describe* elasticloadbalancing:Describe* acm:ListCertificates "
            "tag:GetResources ssm:DescribeInstanceInformation cloudwatch:GetMetricData cloudwatch:GetMetricStatistics "
            "cloudwatch:ListMetrics ecr:GetAuthorizationToken",
            "*",
            StringEquals=regional,
        ),
    ]
    ec2 = "arn:aws:ec2:" + region
    sg = ec2 + "security-group/*"
    eks = "arn:aws:eks:" + region
    rds = "arn:aws:rds:" + region
    waf = "arn:aws:wafv2:" + region + "regional/webacl/" + prefix + "-web-acl/*"
    cert = "arn:aws:acm:" + region + "certificate/*"
    db_arn = [rds + "db:" + prefix + "-mysql-" + kind for kind in ("primary", "reader")]
    key = "arn:aws:kms:" + region + "key/*"
    foundation_tags = {
        **owned,
        "aws:ResourceTag/Project": "eks-kafka-recovery-drill",
        "aws:ResourceTag/Component": "foundation",
    }
    secrets = [
        "arn:aws:secretsmanager:" + region + "secret:kyobo-live-lab/" + session + "/" + name + "-??????"
        for name in ("mysql-master-password", "workload")
    ]
    control += [
        st("secretsmanager:DescribeSecret", secrets),
        st(
            "secretsmanager:CreateSecret secretsmanager:TagResource",
            secrets,
            StringEquals=req,
            StringEqualsIfExists=owned,
        ),
        st("secretsmanager:GetSecretValue secretsmanager:DeleteSecret", secrets, StringEquals=owned),
        st(
            "acm:ImportCertificate acm:AddTagsToCertificate",
            cert,
            StringEquals=req,
            StringEqualsIfExists=owned,
        ),
        st(
            "acm:ImportCertificate acm:GetCertificate acm:DescribeCertificate acm:DeleteCertificate acm:ListTagsForCertificate",
            cert,
            StringEquals=owned,
        ),
    ]
    control += [st("rds:DeleteDBInstance rds:ModifyDBInstance", db_arn, StringEquals=owned)]
    control.append(st("rds:AddTagsToResource", db_arn, StringEquals=req))
    app = [
        st("rds:ListTagsForResource", db_arn),
        st(
            "eks:CreateCluster",
            "*",
            StringEquals={**req, **regional, "eks:supportType": "STANDARD"},
            Bool={
                "eks:endpointPrivateAccess": "true",
                "eks:endpointPublicAccess": "false",
                "eks:bootstrapClusterCreatorAdminPermissions": "true",
            },
        ),
        st(
            "eks:DescribeCluster eks:DeleteCluster eks:TagResource eks:ListTagsForResource",
            eks + "cluster/" + prefix,
        ),
        st("eks:CreateNodegroup", eks + "cluster/" + prefix, StringEquals=req),
        st(
            "eks:DescribeNodegroup eks:DeleteNodegroup eks:TagResource eks:ListTagsForResource",
            eks + "nodegroup/" + prefix + "/" + prefix + "-managed/*",
        ),
        st(
            "rds:CreateDBInstance rds:CreateDBInstanceReadReplica",
            db_arn
            + [
                rds + "subgrp:" + prefix + "-mysql",
                rds + "pg:default.mysql8.4",
                rds + "og:default:mysql-8-4",
            ],
        ),
        st(
            "rds:CreateDBSubnetGroup rds:DeleteDBSubnetGroup rds:ListTagsForResource rds:AddTagsToResource",
            rds + "subgrp:" + prefix + "-mysql",
        ),
        st("ec2:CreateSecurityGroup", ec2 + "vpc/*", StringEquals=foundation_tags),
        st("ec2:CreateSecurityGroup", sg, StringEquals=req),
        st("ec2:CreateTags", sg, StringEquals={**req, "ec2:CreateAction": "CreateSecurityGroup"}),
        st(
            "ec2:AuthorizeSecurityGroupIngress ec2:AuthorizeSecurityGroupEgress ec2:RevokeSecurityGroupIngress "
            "ec2:RevokeSecurityGroupEgress ec2:DeleteSecurityGroup",
            sg,
            StringEquals=owned,
        ),
        st("ec2:AuthorizeSecurityGroupIngress", ec2 + "security-group-rule/*", StringEquals=req),
        st(
            "ec2:CreateTags",
            ec2 + "security-group-rule/*",
            StringEquals={**req, "ec2:CreateAction": "AuthorizeSecurityGroupIngress"},
        ),
        st(
            "ecr:CreateRepository ecr:DescribeRepositories ecr:DeleteRepository ecr:ListTagsForResource ecr:TagResource "
            "ecr:BatchCheckLayerAvailability ecr:InitiateLayerUpload ecr:UploadLayerPart ecr:CompleteLayerUpload "
            "ecr:PutImage ecr:DescribeImages ecr:BatchGetImage ecr:GetDownloadUrlForLayer",
            "arn:aws:ecr:" + region + "repository/" + prefix + "/data-pipeline-app",
        ),
        st(
            "wafv2:CreateWebACL wafv2:GetWebACL wafv2:DeleteWebACL wafv2:ListTagsForResource wafv2:TagResource "
            "wafv2:GetWebACLForResource wafv2:AssociateWebACL wafv2:ListResourcesForWebACL",
            waf,
        ),
        st(
            "wafv2:GetWebACLForResource wafv2:AssociateWebACL elasticloadbalancing:CreateWebACLAssociation elasticloadbalancing:SetWebAcl elasticloadbalancing:GetLoadBalancerWebACL",
            "arn:aws:elasticloadbalancing:" + region + "loadbalancer/app/*/*",
            StringEquals=owned,
        ),
    ]
    cluster, node, lbc, rollouts = [
        iam + "role/" + prefix + "-" + n
        for n in ("eks-cluster", "node", "aws-load-balancer-controller", "rollouts-cw")
    ]
    custom = [
        iam + "policy/" + prefix + "-" + n
        for n in ("aws-load-balancer-controller", "argo-rollouts-cloudwatch")
    ]
    roles = [cluster, node, lbc, rollouts]
    paths = [iam + f"policy/drill-{session}-{n}" for n in ("ControllerLimit", "MetricsLimit")]
    idp = iam + "oidc-provider/oidc.eks." + REGION + ".amazonaws.com/id/*"
    identity = [
        st("iam:CreateRole", [cluster, node], StringEquals=req),
        st("iam:TagRole", roles, StringEquals=req),
        st(
            "iam:GetRole iam:DeleteRole iam:ListRolePolicies iam:ListInstanceProfilesForRole iam:ListAttachedRolePolicies",
            roles,
        ),
        st("iam:GetRole", iam + "role/aws-service-role/eks-nodegroup.amazonaws.com/AWSServiceRoleForAmazonEKSNodegroup"),
        st("iam:PassRole", cluster, StringEquals={"iam:PassedToService": "eks.amazonaws.com"}),
        st(
            "iam:PassRole",
            node,
            StringEquals={"iam:PassedToService": ["ec2.amazonaws.com", "eks.amazonaws.com"]},
        ),
        st(
            "iam:CreatePolicy iam:TagPolicy iam:GetPolicy iam:GetPolicyVersion iam:ListPolicyVersions "
            "iam:DeletePolicyVersion iam:DeletePolicy",
            custom,
        ),
        st("iam:CreateOpenIDConnectProvider iam:TagOpenIDConnectProvider", idp, StringEquals=req),
        st("iam:GetOpenIDConnectProvider iam:DeleteOpenIDConnectProvider", idp, StringEquals=owned),
    ]
    identity += [st("kms:CreateGrant", key, StringEquals=foundation_tags)]
    for role, bound in zip((lbc, rollouts), paths):
        identity.append(st("iam:CreateRole", role, StringEquals={**req, "iam:PermissionsBoundary": bound}))
    managed = "arn:aws:iam::aws:policy/"
    for role, policies in [
        (cluster, [managed + "AmazonEKSClusterPolicy"]),
        (
            node,
            [
                managed + n
                for n in (
                    "AmazonEKSWorkerNodePolicy",
                    "AmazonEKS_CNI_Policy",
                    "AmazonEC2ContainerRegistryReadOnly",
                )
            ],
        ),
        (lbc, [custom[0]]),
        (rollouts, [custom[1]]),
    ]:
        identity.append(
            st("iam:AttachRolePolicy iam:DetachRolePolicy", role, ArnEquals={"iam:PolicyARN": policies})
        )
    # The coordinator owns these boundaries. The runner cannot edit them or attach arbitrary AWS policies.
    text = (TF / "policies/aws-load-balancer-controller-policy.json").read_text()
    for k, v in {
        "region": REGION,
        "account": account,
        "cluster_name": prefix,
        "vpc_arn": ec2 + "vpc/*",
    }.items():
        text = text.replace("${" + k + "}", v)
    controller = json.loads(text)["Statement"]
    extra_rules = []
    for s in controller:
        cond = s.get("Condition", {})
        if "ArnEquals" in cond:
            cond["ArnLike"] = cond.pop("ArnEquals")
        if s["Action"] == ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]:
            # These are the controller SG and the EKS cluster SG used by nodes.
            for key in ("aws:eks:cluster-name", "elbv2.k8s.aws/cluster"):
                extra_rules.append({**s, "Condition": {"StringEquals": {"aws:ResourceTag/" + key: prefix}}})
            continue
        if s["Resource"] == ec2 + "vpc/*":
            s["Condition"] = {"StringEquals": foundation_tags}
    controller = [
        s
        for s in controller
        if s["Action"] != ["ec2:AuthorizeSecurityGroupIngress", "ec2:RevokeSecurityGroupIngress"]
    ] + extra_rules
    docs = {
        "Control": control,
        "Application": app,
        "Identity": identity,
        "ControllerLimit": controller,
        "MetricsLimit": [st("cloudwatch:GetMetricData", "*", StringEquals=regional)],
    }
    template = {"Resources": {}, "Outputs": {}}
    for name, stmts in docs.items():
        policy = document(stmts)
        require(len(json.dumps(policy, separators=(",", ":"))) <= 6144, "IAM policy size exceeded: " + name)
        template["Resources"][name] = {
            "Type": "AWS::IAM::ManagedPolicy",
            "Properties": {"ManagedPolicyName": f"drill-{session}-{name}", "PolicyDocument": policy},
        }
        template["Outputs"][name] = {"Value": {"Ref": name}}
    return template


def verify_stack(arn, name, args, component):
    head = f"arn:aws:cloudformation:{REGION}:{args.account}:stack/{name}/"
    require(
        re.fullmatch(re.escape(head) + r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", arn or ""),
        "exact stack ARN required",
    )
    (stack,) = aws("cloudformation", "describe-stacks", "--stack-name", arn)["Stacks"]
    tags = {v["Key"]: v["Value"] for v in stack["Tags"]}
    require(
        stack["StackId"] == arn
        and all(
            tags.get(k) == v
            for k, v in {
                "Project": "eks-kafka-recovery-drill",
                "Session": args.session,
                "Approval": args.approval,
                "Component": component,
            }.items()
        ),
        "stack ownership mismatch",
    )
    epoch = tags.get("SessionStartedEpoch", "")
    require(
        re.fullmatch(r"[1-9][0-9]{9}", epoch) and (not args.start_epoch or epoch == args.start_epoch),
        "stack start epoch mismatch",
    )
    return stack


def command(a):
    validate_identity(a.account, a.session, a.approval, a.bucket)
    if a.action in ("provision", "attach", "render"):
        tpl = resources(a.account, a.session, a.approval, a.bucket)
    if a.action == "render":
        return tpl
    require(aws("sts", "get-caller-identity")["Account"] == a.account, "wrong coordinator account")
    name = "drill-app-iam-" + a.session
    if a.action == "provision":
        require(
            re.fullmatch(r"[1-9][0-9]{9}", a.start_epoch or ""), "provision requires canonical --start-epoch"
        )
        with tempfile.NamedTemporaryFile("w") as f:
            json.dump(tpl, f)
            f.flush()
            stack = aws(
                "cloudformation",
                "create-stack",
                "--stack-name",
                name,
                "--template-body",
                "file://" + f.name,
                "--capabilities",
                "CAPABILITY_NAMED_IAM",
                "--on-failure",
                "ROLLBACK",
                "--tags",
                "Key=Project,Value=eks-kafka-recovery-drill",
                "Key=Component,Value=application-iam",
                "Key=Session,Value=" + a.session,
                "Key=Approval,Value=" + a.approval,
                "Key=SessionStartedEpoch,Value=" + a.start_epoch,
            )["StackId"]
            aws("cloudformation", "wait", "stack-create-complete", "--stack-name", stack)
            return {"policy_stack_id": stack}
    stack = verify_stack(a.policy_stack_id, name, a, "application-iam")
    if a.action == "cleanup" and stack["StackStatus"] == "DELETE_IN_PROGRESS":
        aws("cloudformation", "wait", "stack-delete-complete", "--stack-name", a.policy_stack_id)
        return {"status": "deleted"}
    if a.action == "cleanup" and stack["StackStatus"] == "DELETE_COMPLETE":
        return {"status": "deleted"}
    require(
        stack["StackStatus"] == "CREATE_COMPLETE"
        or (
            a.action == "cleanup"
            and stack["StackStatus"] in ("ROLLBACK_COMPLETE", "CREATE_FAILED", "DELETE_FAILED")
        ),
        "policy stack status is not ready",
    )
    observed = aws("cloudformation", "list-stack-resources", "--stack-name", a.policy_stack_id)[
        "StackResourceSummaries"
    ]
    policies = {}
    for r in observed:
        label = r["LogicalResourceId"]
        require(
            label in POLICIES and r["ResourceType"] == "AWS::IAM::ManagedPolicy", "foreign IAM stack resource"
        )
        if r["ResourceStatus"] == "DELETE_COMPLETE" or not r.get("PhysicalResourceId"):
            continue
        arn = f"arn:aws:iam::{a.account}:policy/drill-{a.session}-{label}"
        require(r["PhysicalResourceId"] == arn, "foreign policy ARN")
        policies[label] = arn
    if a.action == "cleanup":
        for arn in policies.values():
            p = aws("iam", "get-policy", "--policy-arn", arn)["Policy"]
            require(
                p["AttachmentCount"] == 0 and p["PermissionsBoundaryUsageCount"] == 0, "policy still in use"
            )
        aws("cloudformation", "delete-stack", "--stack-name", a.policy_stack_id)
        aws("cloudformation", "wait", "stack-delete-complete", "--stack-name", a.policy_stack_id)
        return {"status": "deleted"}
    require(policies.keys() == POLICIES, "incomplete policy inventory")
    f = verify_stack(a.stack_id, "drill-foundation-" + a.session, a, "foundation")

    def start_epoch(stack):
        return next(t["Value"] for t in stack["Tags"] if t["Key"] == "SessionStartedEpoch")

    require(
        start_epoch(f) == start_epoch(stack) and f["StackStatus"] == "CREATE_COMPLETE",
        "runner foundation mismatch",
    )
    o = {item["OutputKey"]: item["OutputValue"] for item in f["Outputs"]}
    name = o["RunnerRoleName"]
    physical = aws(
        "cloudformation",
        "describe-stack-resource",
        "--stack-name",
        a.stack_id,
        "--logical-resource-id",
        "RunnerRole",
    )["StackResourceDetail"]
    role = aws("iam", "get-role", "--role-name", name)["Role"]
    require(
        physical["StackId"] == a.stack_id
        and physical["PhysicalResourceId"] == name
        and physical["ResourceType"] == "AWS::IAM::Role"
        and role["Arn"] == o["RunnerRoleArn"]
        and role["Arn"] == f"arn:aws:iam::{a.account}:role/{name}",
        "foundation runner role mismatch",
    )
    tags = {t["Key"]: t["Value"] for t in role["Tags"]}
    require(
        all(
            tags.get(k) == v
            for k, v in {
                "Session": a.session,
                "Approval": a.approval,
                "Component": "foundation",
                "Project": "eks-kafka-recovery-drill",
            }.items()
        ),
        "runner role ownership mismatch",
    )
    targets = {policies[k] for k in ("Control", "Identity", "Application")}

    def attached():
        return {
            p["PolicyArn"]
            for p in aws("iam", "list-attached-role-policies", "--role-name", name)["AttachedPolicies"]
        }

    if a.action == "attach":
        require(attached() <= targets, "unexpected existing runner managed policy")
        inline = set(aws("iam", "list-role-policies", "--role-name", name)["PolicyNames"])
        base = {"AgentChannels", "InspectFoundation"}
        require(
            base <= inline <= base | {"drill-bootstrap-" + a.session, "managed-data-" + a.session},
            "unexpected existing runner inline policies",
        )
        for label, arn in policies.items():
            version = aws("iam", "get-policy", "--policy-arn", arn)["Policy"]["DefaultVersionId"]
            doc = aws("iam", "get-policy-version", "--policy-arn", arn, "--version-id", version)[
                "PolicyVersion"
            ]["Document"]
            require(
                doc == tpl["Resources"][label]["Properties"]["PolicyDocument"],
                "policy differs from reviewed document",
            )
    for arn in sorted(targets - attached() if a.action == "attach" else targets & attached()):
        aws("iam", a.action + "-role-policy", "--policy-arn", arn, "--role-name", name)
    for delay in (1, 2, 4, 8, 16):
        present = attached() & targets
        if present == (targets if a.action == "attach" else set()):
            return {"runner_role_arn": role["Arn"], "attached_application_policies": sorted(present)}
        time.sleep(delay)
    raise ValueError("IAM attachment convergence unverified; retry same operation")


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("action", choices=["render", "provision", "attach", "detach", "cleanup"])
    for name in ("account", "session", "approval", "bucket"):
        p.add_argument("--" + name, required=True)
    p.add_argument("--start-epoch")
    p.add_argument("--stack-id")
    p.add_argument("--policy-stack-id")
    print(json.dumps(command(p.parse_args()), sort_keys=True))
