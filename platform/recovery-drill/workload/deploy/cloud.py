"""Cloud lookups and writes bound to a single verified recovery foundation."""
import hashlib
import json
import re
import secrets
import subprocess
import tempfile
from pathlib import Path

from session_resources import database, owner, secret_info
from common import require, write_matching


def tags(items):
    return {t["Key"]: t["Value"] for t in items}


class Cloud:
    def __init__(self, sdk, c, foundation, outputs, digest, private):
        self.sdk, self.c, self.o, self.out, self.private = sdk, c, foundation, outputs, private
        self.region = "ap-northeast-2"
        self.scope = f"{self.region}:{c['account']}"
        self.cluster = "kyobo-" + c["session"]
        self.owner = owner(c)
        self.alb_name = "rd-" + hashlib.sha256(c["stack_id"].encode()).hexdigest()[:20]
        require(re.fullmatch(r"sha256:[a-f0-9]{64}", digest), "immutable ECR digest required")
        self.digest = digest
        self.image = outputs["ecr_repository_url"] + "@" + digest

    def client(self, service):
        from botocore.config import Config
        return self.sdk.client(service, region_name=self.region,
                               config=Config(connect_timeout=4, read_timeout=15, retries={"total_max_attempts": 1}))

    def owned(self, actual):
        require(all(actual.get(k) == v for k, v in self.owner.items()), "resource ownership mismatch")

    def verify_targets(self):
        require((self.out["cluster_name"], self.out["db_name"], self.out["foundation_stack_id"], self.out["vpc_id"],
                 self.out["session_id"], self.out["approval_id"]) == (self.cluster, "raffle_db", self.c["stack_id"],
                 self.o["VpcId"], self.c["session"], self.c["approval"]),
                "unexpected cluster or database")
        eks = self.client("eks").describe_cluster(name=self.cluster)["cluster"]
        self.owned(eks["tags"])
        network = eks["resourcesVpcConfig"]
        require(eks["arn"] == f"arn:aws:eks:{self.scope}:cluster/{self.cluster}" and eks["status"] == "ACTIVE"
                and network["endpointPrivateAccess"] and not network["endpointPublicAccess"]
                and network["vpcId"] == self.o["VpcId"] and set(network["subnetIds"]) == self.subnets
                and any(p["provider"]["keyArn"] == self.o["KmsKeyArn"] and "secrets" in p["resources"]
                        for p in eks["encryptionConfig"]), "private encrypted EKS identity mismatch")
        repo = self.cluster + "/data-pipeline-app"
        ecr = self.client("ecr")
        row, = ecr.describe_repositories(repositoryNames=[repo])["repositories"]
        require(row["repositoryArn"] == f"arn:aws:ecr:{self.scope}:repository/{repo}" and
                row["repositoryUri"] == self.out["ecr_repository_url"] ==
                f"{self.c['account']}.dkr.ecr.{self.region}.amazonaws.com/{repo}" and
                row["imageTagMutability"] == "IMMUTABLE", "unexpected ECR repository")
        self.owned(tags(ecr.list_tags_for_resource(resourceArn=row["repositoryArn"])["tags"]))
        image, = ecr.describe_images(repositoryName=repo, imageIds=[{"imageDigest": self.digest}])["imageDetails"]
        require(image["imageDigest"] == self.digest, "missing approved ECR image")
        rds = self.client("rds")
        for key, role in (("writer", "primary"), ("reader", "reader")):
            name = self.cluster + "-mysql-" + role
            db = database(rds, self.c, self.o, role)
            require(db, "RDS instance is absent")
            host = self.out["db_" + key + "_endpoint"]
            require(db["DBInstanceArn"] == f"arn:aws:rds:{self.scope}:db:{name}" and
                    db["DBInstanceStatus"] == "available" and db["Engine"] == "mysql" and
                    db["DBSubnetGroup"]["VpcId"] == self.o["VpcId"] and not db["PubliclyAccessible"] and
                    db["StorageEncrypted"] and db["Endpoint"]["Address"] == host and
                    re.fullmatch(re.escape(name) + r"\.[a-z0-9]+\.ap-northeast-2\.rds\.amazonaws\.com", host)
                    and db["Endpoint"]["Port"] == 3306 and db["MasterUsername"] == "raffle_admin",
                    "RDS identity, endpoint or encryption mismatch")
            source = db.get("ReadReplicaSourceDBInstanceIdentifier")
            require((key == "writer" and not source) or
                    (key == "reader" and source in (self.cluster + "-mysql-primary",
                     f"arn:aws:rds:{self.scope}:db:{self.cluster}-mysql-primary")), "RDS role mismatch")
        return eks

    @property
    def subnets(self):
        return {self.o["WorkloadSubnet" + z + "Id"] for z in "AB"}

    def secret(self, suffix, create=False):
        sm = self.client("secretsmanager")
        name = f"kyobo-live-lab/{self.c['session']}/{suffix}"
        info = secret_info(sm, self.c, suffix)
        if not info and create and suffix == "workload":
            values = {"DB_APP_USER": "raffle_app", "DB_APP_PASSWORD": secrets.token_hex(24),
                      "TEST_PASSWORD": secrets.token_hex(24)}
            sm.create_secret(Name=name, SecretString=json.dumps(values),
                             Tags=[{"Key": k, "Value": v} for k, v in self.owner.items()])
            info = secret_info(sm, self.c, suffix)
        require(info and not info.get("DeletedDate"), "missing or deleting session secret")
        arn = info["ARN"]
        value = sm.get_secret_value(SecretId=arn, VersionStage="AWSCURRENT")["SecretString"]
        if suffix == "mysql-master-password":
            require(re.fullmatch("[a-fA-F0-9]{40}", value), "invalid master secret format")
            return value
        data = json.loads(value)
        require(set(data) == {"DB_APP_USER", "DB_APP_PASSWORD", "TEST_PASSWORD"}
                and data["DB_APP_USER"] == "raffle_app" and all(isinstance(data[k], str) and
                12 <= len(data[k]) <= 128 for k in ("DB_APP_PASSWORD", "TEST_PASSWORD")), "invalid workload secret")
        return data

    def certificate(self, purpose, host, create):
        identity = {**self.owner, "DrillCertificate": purpose, "DrillStack": self.c["stack_id"].split("/")[-1]}
        acm = self.client("acm")
        tagger = self.client("resourcegroupstaggingapi")
        matches = [r["ResourceARN"] for page in tagger.get_paginator("get_resources").paginate(
            ResourceTypeFilters=["acm:certificate"], TagFilters=[{"Key": k, "Values": [v]} for k, v in identity.items()])
            for r in page["ResourceTagMappingList"]]
        cache = self.private / (purpose + ".arn")
        if cache.exists():
            matches.append(cache.read_text())
        unique = set(matches)
        require(len(unique) <= 1, "ambiguous owned ACM certificate")
        if unique:
            arn, = unique
        else:
            require(create, "missing owned ACM certificate")
            # Import has no client token. On an ambiguous result, retry discovery; never import twice.
            intent = self.private / (purpose + ".importing")
            require(not intent.exists(), "certificate import pending discovery; retry after ACM tagging converges")
            with tempfile.TemporaryDirectory(dir=self.private) as directory:
                cert, key, chain = issue_certificate(Path(directory), host)
                with intent.open("x") as f:
                    f.write(host)
                arn = acm.import_certificate(Certificate=cert, PrivateKey=key, CertificateChain=chain,
                      Tags=[{"Key": k, "Value": v} for k, v in identity.items()])["CertificateArn"]
            write_matching(cache, arn.encode())
        require(re.fullmatch(re.escape(f"arn:aws:acm:{self.scope}:certificate/") + r"[a-f0-9-]{36}", arn),
                "foreign certificate ARN")
        actual = tags(acm.list_tags_for_certificate(CertificateArn=arn)["Tags"])
        require(all(actual.get(k) == v for k, v in identity.items()), "certificate ownership mismatch")
        desc = acm.describe_certificate(CertificateArn=arn)["Certificate"]
        require(desc["Type"] == "IMPORTED" and desc["Status"] == "ISSUED" and
                desc["SubjectAlternativeNames"] == [host], "unexpected certificate SAN or type")
        material = acm.get_certificate(CertificateArn=arn)
        return arn, material["CertificateChain"], material["Certificate"]

    def load_balancer(self, host):
        require(re.fullmatch(r"internal-[a-zA-Z0-9-]+\.ap-northeast-2\.elb\.amazonaws\.com", host),
                "unexpected ALB DNS")
        elb = self.client("elbv2")
        lb, = elb.describe_load_balancers(Names=[self.alb_name])["LoadBalancers"]
        arn = lb["LoadBalancerArn"]
        require(re.fullmatch(re.escape(f"arn:aws:elasticloadbalancing:{self.scope}:loadbalancer/app/{self.alb_name}/")
                             + "[a-f0-9]{16}", arn) and lb["Type"] == "application" and lb["Scheme"] == "internal"
                and lb["VpcId"] == self.o["VpcId"] and lb["DNSName"] == host and
                {a["SubnetId"] for a in lb["AvailabilityZones"]} == self.subnets, "foreign ALB")
        actual = tags(elb.describe_tags(ResourceArns=[arn])["TagDescriptions"][0]["Tags"])
        self.owned(actual)
        require(actual.get("elbv2.k8s.aws/cluster") == self.cluster and
                actual.get("ingress.k8s.aws/stack") == "platform-validation/data-pipeline-ingress", "foreign ALB controller")
        groups = self.client("ec2").describe_security_groups(GroupIds=lb["SecurityGroups"])["SecurityGroups"]
        check_sg(groups, self.c["account"], self.o["VpcId"], self.o["RunnerPrivateCidr"])
        return arn

    def listener(self, arn, cert):
        elb = self.client("elbv2")
        listeners = elb.describe_listeners(LoadBalancerArn=arn)["Listeners"]
        require(len(listeners) == 1 and listeners[0]["Protocol"] == "HTTPS" and listeners[0]["Port"] == 443,
                "expected one private HTTPS listener")
        listener = listeners[0]
        require(listener["SslPolicy"] == "ELBSecurityPolicy-TLS13-1-2-2021-06", "unexpected TLS policy")
        attached = elb.describe_listener_certificates(ListenerArn=listener["ListenerArn"])
        return ([x["CertificateArn"] for x in listener["Certificates"]] == [cert] and not attached.get("NextMarker")
                and attached["Certificates"] == [{"CertificateArn": cert, "IsDefault": True}])

    def stable_path(self, alb, bindings):
        from manifests import STABLE, CANARY
        elb = self.client("elbv2")
        group_arns = list(bindings.values())
        require(len(set(group_arns)) == 2 and all(re.fullmatch(re.escape(
                f"arn:aws:elasticloadbalancing:{self.scope}:targetgroup/") + "[A-Za-z0-9-]+/[a-f0-9]{16}", arn)
                for arn in group_arns), "foreign or shared target groups")
        groups = elb.describe_target_groups(TargetGroupArns=group_arns)["TargetGroups"]
        require(len(groups) == 2 and all(g["VpcId"] == self.o["VpcId"] and g["TargetType"] == "ip" and
                g["LoadBalancerArns"] == [alb] for g in groups), "target group outside the verified ALB")
        listener, = elb.describe_listeners(LoadBalancerArn=alb)["Listeners"]
        desired = {bindings[STABLE]: 100, bindings[CANARY]: 0}
        rules = elb.describe_rules(ListenerArn=listener["ListenerArn"])["Rules"]
        for rule in rules:
            if not any("/*" in cond.get("PathPatternConfig", {}).get("Values", []) for cond in rule["Conditions"]):
                continue
            action, = rule["Actions"]
            weights = {g["TargetGroupArn"]: g["Weight"] for g in action.get("ForwardConfig", {}).get("TargetGroups", [])}
            if action["Type"] == "forward" and weights == desired:
                targets = elb.describe_target_health(TargetGroupArn=bindings[STABLE])["TargetHealthDescriptions"]
                return any(t["TargetHealth"]["State"] == "healthy" for t in targets)
        return False

    def waf(self, alb, attach):
        client = self.client("wafv2")
        arn = self.out["waf_web_acl_arn"]
        require(re.fullmatch(re.escape(f"arn:aws:wafv2:{self.scope}:regional/webacl/{self.cluster}-web-acl/") +
                             "[a-f0-9-]{36}", arn), "foreign WAF ARN")
        self.owned(tags(client.list_tags_for_resource(ResourceARN=arn)["TagInfoForResource"]["TagList"]))
        try:
            current = client.get_web_acl_for_resource(ResourceArn=alb).get("WebACL", {}).get("ARN")
        except client.exceptions.WAFNonexistentItemException:
            current = None
        if current is None and attach:
            client.associate_web_acl(WebACLArn=arn, ResourceArn=alb)
            return False
        require(current in (None, arn), "foreign WAF association")
        return current == arn


def check_sg(groups, account, vpc, cidr):
    sources = set()
    for g in groups:
        require(g["VpcId"] == vpc and g["OwnerId"] == account, "foreign ALB security group")
        for rule in g["IpPermissions"]:
            require(rule["IpProtocol"] == "tcp" and rule.get("FromPort") == rule.get("ToPort") == 443 and
                    not any(rule.get(k) for k in ("Ipv6Ranges", "UserIdGroupPairs", "PrefixListIds")),
                    "unexpected ALB ingress rule")
            sources.update(x["CidrIp"] for x in rule["IpRanges"])
    require(sources == {cidr}, "ALB ingress must match the private runner /32")


def issue_certificate(directory, host):
    require(re.fullmatch(r"[a-zA-Z0-9.-]{1,253}", host), "invalid certificate hostname")
    def openssl(*args):
        subprocess.run(["openssl", *args], cwd=directory, check=True, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=30)
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "2", "-subj",
            "/CN=Recovery Drill Private CA", "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "subjectKeyIdentifier=hash", "-addext", "keyUsage=critical,keyCertSign,cRLSign", "-keyout", "ca.key", "-out", "ca.pem")
    openssl("req", "-new", "-newkey", "rsa:2048", "-nodes", "-subj", "/CN=recovery-drill.invalid",
            "-keyout", "leaf.key", "-out", "leaf.csr")
    (directory / "extensions").write_text("basicConstraints=critical,CA:FALSE\nextendedKeyUsage=serverAuth\n"
           "keyUsage=critical,digitalSignature,keyEncipherment\nauthorityKeyIdentifier=keyid:always\n"
           "subjectKeyIdentifier=hash\nsubjectAltName=DNS:" + host + "\n")
    openssl("x509", "-req", "-in", "leaf.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial",
            "-sha256", "-days", "2", "-extfile", "extensions", "-out", "leaf.pem")
    return tuple((directory / name).read_bytes() for name in ("leaf.pem", "leaf.key", "ca.pem"))
