"""App-owned resources that also require authoritative service checks outside Terraform."""

import re
import secrets
import time

from guards import REGION, require


def owner(c):
    return {"Project": "kyobo-platform-live-lab", "Session": c["session"], "Approval": c["approval"]}


def owned(c, pairs):
    tags = {item["Key"]: item["Value"] for item in pairs}
    require(owner(c).items() <= tags.items(), "application resource ownership mismatch")


def secret_info(client, c, suffix):
    name = f"kyobo-live-lab/{c['session']}/{suffix}"
    try:
        info = client.describe_secret(SecretId=name)
    except client.exceptions.ResourceNotFoundException:
        return None
    arn = f"arn:aws:secretsmanager:{REGION}:{c['account']}:secret:{name}-"
    require(
        info["Name"] == name and re.fullmatch(re.escape(arn) + "[a-zA-Z0-9]{6}", info["ARN"]),
        "unexpected session secret ARN",
    )
    owned(c, info["Tags"])
    return info


def ensure_master(client, c):
    suffix = "mysql-master-password"
    info = secret_info(client, c, suffix)
    if info is None:
        client.create_secret(
            Name=f"kyobo-live-lab/{c['session']}/{suffix}",
            SecretString=secrets.token_hex(20),
            Tags=[{"Key": k, "Value": v} for k, v in owner(c).items()],
        )
        info = secret_info(client, c, suffix)
    require(
        info
        and not info.get("DeletedDate")
        and sum("AWSCURRENT" in stages for stages in info["VersionIdsToStages"].values()) == 1,
        "master secret does not have a single current version",
    )


def cleanup_secrets(client, c):
    # Check both owners before the first mutation. A resumed delete may already
    # be pending, or the exact secret may have disappeared since the last read.
    pending = {s: secret_info(client, c, s) for s in ("workload", "mysql-master-password")}
    for suffix, info in pending.items():
        if info and not info.get("DeletedDate"):
            try:
                result = client.delete_secret(SecretId=info["ARN"], ForceDeleteWithoutRecovery=True)
            except client.exceptions.ResourceNotFoundException:
                continue
            require(result["ARN"] == info["ARN"], "unexpected deleted secret ARN")
    for attempt in range(31):
        for suffix, original in list(pending.items()):
            observed = secret_info(client, c, suffix)
            if observed is None:
                del pending[suffix]
            else:
                require(original and observed["ARN"] == original["ARN"], "secret changed during teardown")
        if not pending:
            return
        if attempt < 30:
            time.sleep(5)
    raise ValueError("session secret deletion still pending; retry teardown")


def database(client, c, o, role):
    name = f"kyobo-{c['session']}-mysql-{role}"
    try:
        (db,) = client.describe_db_instances(DBInstanceIdentifier=name)["DBInstances"]
    except client.exceptions.DBInstanceNotFoundFault:
        return None
    arn = f"arn:aws:rds:{REGION}:{c['account']}:db:{name}"
    require(
        db["DBInstanceIdentifier"] == name
        and db["DBInstanceArn"] == arn
        and db["DBSubnetGroup"]["VpcId"] == o["VpcId"],
        "unexpected RDS identity",
    )
    owned(c, db["TagList"])
    return db


def reconcile_databases(client, c, o, *, must_be_absent):
    # Terraform owns deletion. If a previous invocation lost its response while
    # AWS was deleting the replica/writer, wait before asking Terraform to refresh.
    for attempt in range(61):
        remaining = [db for role in ("reader", "primary") if (db := database(client, c, o, role))]
        deleting = [db for db in remaining if db["DBInstanceStatus"] == "deleting"]
        if must_be_absent:
            require(len(remaining) == len(deleting), "RDS still present after Terraform destroy")
        if not deleting:
            return
        if attempt < 60:
            time.sleep(15)
    raise ValueError("RDS deletion remains in progress; preserve state and retry")


def verify_alb_absent(client, c):
    import hashlib

    name = "rd-" + hashlib.sha256(c["stack_id"].encode()).hexdigest()[:20]
    try:
        client.describe_load_balancers(Names=[name])
    except client.exceptions.LoadBalancerNotFoundException:
        return
    raise ValueError("session ALB still exists; keep its Kubernetes controller running")


def wait_cluster_transition(client, c, o):
    name = "kyobo-" + c["session"]
    for attempt in range(61):
        try:
            cluster = client.describe_cluster(name=name)["cluster"]
        except client.exceptions.ResourceNotFoundException:
            return
        require(
            cluster["arn"] == f"arn:aws:eks:{REGION}:{c['account']}:cluster/{name}"
            and owner(c).items() <= cluster["tags"].items()
            and cluster["resourcesVpcConfig"]["vpcId"] == o["VpcId"],
            "unexpected EKS cleanup target",
        )
        if cluster["status"] == "ACTIVE":
            return
        require(
            cluster["status"] in ("CREATING", "DELETING"), "unexpected EKS transition; inspect before cleanup"
        )
        if attempt < 60:
            time.sleep(15)
    raise ValueError("EKS transition still pending; preserve state and retry teardown")


def cleanup_certificates(sdk, c, directory):
    stack = c["stack_id"].rsplit("/", 1)[1]
    cache = directory / "runtime-private" / stack
    purpose_arns = {"initial": set(), "endpoint": set()}
    filters = [{"Key": k, "Values": [v]} for k, v in owner(c).items()]
    pages = (
        sdk.client("resourcegroupstaggingapi")
        .get_paginator("get_resources")
        .paginate(TagFilters=filters, ResourceTypeFilters=["acm:certificate"])
    )
    for page in pages:
        for row in page["ResourceTagMappingList"]:
            tags = {item["Key"]: item["Value"] for item in row["Tags"]}
            purpose = tags.get("DrillCertificate")
            require(
                purpose in purpose_arns and tags.get("DrillStack") == stack, "unexpected tagged certificate"
            )
            purpose_arns[purpose].add(row["ResourceARN"])
    acm = sdk.client("acm")
    for purpose, arns in purpose_arns.items():
        path = cache / (purpose + ".arn")
        if path.exists():
            arns.add(path.read_text().strip())
        require(
            len(arns) <= 1 and (arns or not (cache / (purpose + ".importing")).exists()),
            "unresolved certificate import; preserve runner for reconciliation",
        )
        for arn in arns:
            pattern = f"arn:aws:acm:{REGION}:{c['account']}:certificate/"
            require(
                re.fullmatch(re.escape(pattern) + r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", arn),
                "unexpected certificate ARN",
            )
            pages = acm.get_paginator("list_certificates").paginate(Includes={"keyTypes": ["RSA_2048"]})
            if not any(r["CertificateArn"] == arn for page in pages for r in page["CertificateSummaryList"]):
                continue
            pairs = acm.list_tags_for_certificate(CertificateArn=arn)["Tags"]
            owned(c, pairs)
            tags = {t["Key"]: t["Value"] for t in pairs}
            cert = acm.describe_certificate(CertificateArn=arn)["Certificate"]
            require(
                tags.get("DrillStack") == stack
                and tags.get("DrillCertificate") == purpose
                and cert["CertificateArn"] == arn
                and cert["Type"] == "IMPORTED"
                and not cert["InUseBy"],
                "certificate belongs to another stack or is in use",
            )
            # Persist an ARN recovered by tags before deleting it, so an earlier
            # ambiguous import can be reconciled again after an interrupted cleanup.
            cache.mkdir(mode=0o700, parents=True, exist_ok=True)
            if not path.exists():
                with path.open("x") as f:
                    f.write(arn)
            acm.delete_certificate(CertificateArn=arn)

    candidates = set.union(*purpose_arns.values())
    if candidates:
        for attempt in range(13):
            pages = acm.get_paginator("list_certificates").paginate(Includes={"keyTypes": ["RSA_2048"]})
            if not any(
                r["CertificateArn"] in candidates for page in pages for r in page["CertificateSummaryList"]
            ):
                return
            if attempt < 12:
                time.sleep(5)
        raise ValueError("ACM deletion still pending; preserve runner and retry")
