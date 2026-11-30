"""Bounded Kubernetes operations on the authenticated, dedicated session cluster."""
import base64
import hashlib
import json
from pathlib import Path
import secrets
import subprocess
import time

import requests

from common import require
from manifests import ALB, CANARY, INGRESS, NS, ROLLOUT, STABLE, app_resources, base, config, initial_action, labels, namespace, resource

ARGO_URL = "https://github.com/argoproj/argo-rollouts/releases/download/v1.10.0/install.yaml"
ARGO_SHA = "ca8a1785391026023627c8a12db5422e227d7a7a6ec7c01f99f7d5b1726ed53c"
LBC_URL = "https://aws.github.io/eks-charts/aws-load-balancer-controller-3.5.0.tgz"
LBC_SHA = "45051f634b33e10baccb3354d0681b7de787c60445e599fa276e0c9aedd4ccd5"
RDS_CA_URL = "https://truststore.pki.rds.amazonaws.com/ap-northeast-2/ap-northeast-2-bundle.pem"


def fetch(url, checksum=None):
    with requests.Session() as http:
        http.trust_env = False
        with http.get(url, timeout=(5, 30)) as response:
            response.raise_for_status()
            data = response.content
    require(len(data) < 10_000_000 and (not checksum or hashlib.sha256(data).hexdigest() == checksum),
            "unexpected download size or SHA-256")
    return data


def run(args, stdin=None, timeout=60):
    # Secret manifests go over stdin only. CLI diagnostics can echo object contents.
    result = subprocess.run(args, input=stdin, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError(f"{Path(args[0]).name} operation failed (exit {result.returncode})")
    return result.stdout


def until(query, seconds, reason):
    end = time.monotonic() + seconds
    while True:
        result = query()
        if result:
            return result
        if time.monotonic() >= end:
            raise TimeoutError(reason)
        time.sleep(3)


def failed_job(status):
    return any(condition["type"] == "Failed" and condition["status"] == "True"
               for condition in status.get("conditions", []))


class Cluster:
    def __init__(self, cloud, eks, scratch):
        self.cloud, self.c, self.tmp = cloud, cloud.c, scratch
        self.context = cloud.cluster
        from check_private_kube import verify
        connection = json.loads(self.k("config", "view", "--minify", "--raw", "-o", "json"))["clusters"][0]["cluster"]
        verify(eks, connection)
        require(self.k("get", "--raw=/readyz").strip() == b"ok", "private EKS API unavailable")

    def k(self, *args, stdin=None, timeout=60):
        return run(["kubectl", "--context", self.context, *args], stdin, timeout)

    def obj(self, kind, name, ns=NS):
        data = self.k(*(["-n", ns] if ns else []), "get", kind, name, "--ignore-not-found", "-o", "json")
        return json.loads(data) if data.strip() else None

    def owned(self, doc):
        actual = doc["metadata"].get("labels", {})
        require(all(actual.get(k) == v for k, v in labels(self.c).items()), "foreign Kubernetes object")
        return doc

    def apply(self, obj):
        meta = obj["metadata"]
        old = self.obj(obj["kind"], meta["name"], meta.get("namespace"))
        if old:
            self.owned(old)
        self.k("apply", "--server-side", "--field-manager=recovery-runtime", "-f", "-", stdin=json.dumps(obj).encode())

    def controllers(self):
        self.apply(namespace(self.c, "argo-rollouts"))
        argo, chart = self.tmp / "argo.yaml", self.tmp / "aws-load-balancer-controller.tgz"
        argo.write_bytes(fetch(ARGO_URL, ARGO_SHA))
        chart.write_bytes(fetch(LBC_URL, LBC_SHA))
        self.k("-n", "argo-rollouts", "apply", "--server-side", "--field-manager=recovery-runtime", "-f", str(argo),
               timeout=180)
        self.k("-n", "argo-rollouts", "set", "env", "deployment/argo-rollouts", "AWS_REGION="+self.cloud.region)
        self.k("-n", "argo-rollouts", "rollout", "status", "deployment/argo-rollouts", "--timeout=240s", timeout=250)
        role = f"arn:aws:iam::{self.c['account']}:role/{self.context}-aws-load-balancer-controller"
        release = "aws-load-balancer-controller"
        run(["helm", "--kube-context", self.context, "upgrade", "--install", release, str(chart),
             "-n", "kube-system", "--set-string", "clusterName="+self.context, "--set-string",
             "vpcId="+self.cloud.o["VpcId"], "--set-string", "region="+self.cloud.region,
             "--set-string", r"serviceAccount.annotations.eks\.amazonaws\.com/role-arn="+role,
             "--set", "enableShield=false,enableWaf=false,enableWafv2=false", "--wait", "--timeout", "5m"], timeout=325)
        self.apply(namespace(self.c, NS))

    def secret(self, name, values, signing=False):
        old = self.obj("secret", name)
        if old:
            self.owned(old)
            actual = {k: base64.b64decode(v, validate=True).decode() for k, v in old["data"].items()}
            require(all(actual.get(k) == v for k, v in values.items()) and set(actual) ==
                    (set(values) | ({"SECRET_KEY"} if signing else set())), "existing Kubernetes Secret differs")
            if signing:
                require(len(actual["SECRET_KEY"]) >= 32, "weak application signing key")
            return
        if signing:
            values = {**values, "SECRET_KEY": secrets.token_hex(32)}
        doc = resource(self.c, "Secret", name)
        doc.update(type="Opaque", immutable=True, data={k: base64.b64encode(v.encode()).decode() for k,v in values.items()})
        self.k("create", "-f", "-", stdin=json.dumps(doc).encode())

    def services(self):
        for name in ("service-canary.yaml", "service-stable.yaml"):
            self.apply(base(self.c, name))

    def ensure_ingress(self, desired):
        old = self.obj("ingress", INGRESS)
        if old:
            self.owned(old)
            # Rollouts owns the forward action; preserve its active revision/weights.
            annotations = old["metadata"]["annotations"]
            require(old["spec"]["rules"] == desired["spec"]["rules"] and
                    old["spec"]["ingressClassName"] == "alb" and
                    all(annotations.get(k) == v for k,v in desired["metadata"]["annotations"].items()
                        if k != ALB+"certificate-arn"), "drifted session ingress")
            if annotations[ALB+"certificate-arn"] != desired["metadata"]["annotations"][ALB+"certificate-arn"]:
                self.k("-n", NS, "annotate", "ingress", INGRESS,
                       ALB+"certificate-arn="+desired["metadata"]["annotations"][ALB+"certificate-arn"], "--overwrite")
        else:
            desired["metadata"]["annotations"][ALB+"actions."+STABLE] = initial_action()
            self.k("create", "-f", "-", stdin=json.dumps(desired).encode())

    def host(self):
        doc = self.obj("ingress", INGRESS)
        if not doc:
            return None
        entries = self.owned(doc).get("status", {}).get("loadBalancer", {}).get("ingress", [])
        return entries[0]["hostname"] if entries else None

    def migrate(self, job, app_values):
        old = self.obj("job", job["metadata"]["name"])
        if old:
            self.owned(old)
            require(old["spec"]["template"]["spec"]["containers"][0]["image"] == self.cloud.image,
                    "migration image differs from approved digest")
            if old.get("status", {}).get("succeeded") == 1:
                self.remove_migration_secret()
                return
            if failed_job(old.get("status", {})):
                self.k("-n", NS, "delete", "job", job["metadata"]["name"], "--cascade=foreground", "--timeout=60s",
                       timeout=70)
        admin = self.cloud.secret("mysql-master-password")
        self.secret("raffle-migration-secret", {**app_values, "DB_ADMIN_USER": "raffle_admin", "DB_ADMIN_PASSWORD": admin})
        self.apply(job)
        def complete():
            status = self.owned(self.obj("job", job["metadata"]["name"])).get("status", {})
            if failed_job(status):
                self.remove_migration_secret()
                raise RuntimeError("migration Job failed; inspect the owned Job before retrying deploy")
            return status.get("succeeded") == 1
        until(complete, 250, "migration did not finish")
        self.remove_migration_secret()

    def remove_migration_secret(self):
        old = self.obj("secret", "raffle-migration-secret")
        if old:
            self.owned(old)
            self.k("-n", NS, "delete", "secret", "raffle-migration-secret")

    def deploy_app(self, hostname, bundle, workload):
        ca = resource(self.c, "ConfigMap", "rds-ca-bundle")
        ca["data"] = {"global-bundle.pem": bundle.decode("ascii")}
        self.apply(ca)
        self.apply(config(self.c, self.cloud.out["db_writer_endpoint"], self.cloud.out["db_reader_endpoint"], hostname))
        app_values = {k:workload[k] for k in ("DB_APP_USER", "DB_APP_PASSWORD")}
        self.secret("raffle-secret", app_values, signing=True)
        job, gate, rollout = app_resources(self.c, self.cloud.image)
        self.migrate(job, app_values)
        self.apply(gate)
        self.apply(rollout)

    def check_app(self, host, db_bundle, workload, rollout):
        settings = self.owned(self.obj("configmap", "raffle-config"))
        require(settings["data"] == config(self.c, self.cloud.out["db_writer_endpoint"],
                self.cloud.out["db_reader_endpoint"], host)["data"], "runtime database/host config drift")
        ca = self.owned(self.obj("configmap", "rds-ca-bundle"))
        require(ca["data"] == {"global-bundle.pem": db_bundle.decode("ascii")}, "pod RDS CA mismatch")
        values = self.owned(self.obj("secret", "raffle-secret"))["data"]
        require(set(values) == {"DB_APP_USER", "DB_APP_PASSWORD", "SECRET_KEY"} and all(
            base64.b64decode(values[k], validate=True).decode() == workload[k]
            for k in ("DB_APP_USER", "DB_APP_PASSWORD")), "pod/runner DB credentials differ")
        selector = self.owned(self.obj("service", STABLE))["spec"]["selector"]
        pod_hash = rollout["status"]["stableRS"]
        require(selector == {"app": "data-pipeline-app", "rollouts-pod-template-hash": pod_hash},
                "stable Service does not select the verified revision")
        action = self.owned(self.obj("ingress", INGRESS))["metadata"]["annotations"][ALB+"actions."+STABLE]
        forward = json.loads(action)
        groups = forward["ForwardConfig"]["TargetGroups"]
        require(forward["Type"] == "forward" and len(groups) == 2 and
                {g["ServiceName"]: g["Weight"] for g in groups} == {STABLE: 100, CANARY: 0},
                "Rollouts has not restored stable routing")

    def target_groups(self):
        items = json.loads(self.k("-n", NS, "get", "targetgroupbindings.elbv2.k8s.aws", "-o", "json"))["items"]
        result = {}
        for item in items:
            service = item["spec"]["serviceRef"]
            require(service["name"] in (STABLE, CANARY) and service["name"] not in result
                    and str(service["port"]) == "80" and item["spec"]["targetType"] == "ip",
                    "unexpected ALB target group binding")
            result[service["name"]] = item["spec"]["targetGroupARN"]
        require(set(result) == {STABLE, CANARY}, "incomplete ALB service bindings")
        return result

    def healthy(self):
        doc = self.owned(self.obj("rollout", ROLLOUT))
        s = doc.get("status", {})
        require(doc["spec"]["template"]["spec"]["containers"][0]["image"] == self.cloud.image,
                "unexpected Rollout image")
        if (str(s.get("observedGeneration")) == str(doc["metadata"]["generation"]) and s.get("phase") == "Healthy"
            and s.get("stableRS") and s["stableRS"] == s.get("currentPodHash") and s.get("readyReplicas", 0) >= 2):
            return doc
        return None

    def canary(self, record):
        doc = self.owned(self.obj("rollout", ROLLOUT))
        key = "recovery-drill/rehearsal"
        token = self.c["checkout_sha256"][:24]
        stamped = doc["spec"]["template"]["metadata"].get("annotations", {}).get(key)
        if stamped != token:
            require(stamped is None and self.healthy(), "initial stable revision required for canary")
            patch = {"metadata": {"resourceVersion": doc["metadata"]["resourceVersion"]}, "spec": {"template":
                     {"metadata": {"annotations": {key: token}}}}}
            self.k("-n", NS, "patch", "rollout", ROLLOUT, "--type=merge", "-p", json.dumps(patch))
        owner = doc["metadata"]["uid"]
        def analysis():
            current = self.owned(self.obj("rollout", ROLLOUT))
            status = current.get("status", {})
            if str(status.get("observedGeneration")) != str(current["metadata"]["generation"]):
                return None
            rs = status.get("currentPodHash")
            runs = json.loads(self.k("-n", NS, "get", "analysisruns", "-o", "json"))["items"]
            matches = [r for r in runs if rs and r["metadata"].get("labels", {}).get("rollouts-pod-template-hash") == rs
                       and any(ref["uid"] == owner and ref["kind"] == "Rollout" and ref.get("controller")
                               for ref in r["metadata"].get("ownerReferences", []))]
            require(len(matches) <= 1, "ambiguous canary AnalysisRun")
            if matches and matches[0].get("status", {}).get("phase") in ("Successful", "Failed", "Error", "Inconclusive"):
                return matches[0]
        result = until(analysis, 420, "controlled canary has no terminal AnalysisRun")
        record(result)
        require(result["status"]["phase"] == "Successful", "controlled readiness canary failed")
        metric, = result["status"]["metricResults"]
        require(metric["name"] == "canary-writer-readiness" and metric["phase"] == "Successful"
                and metric.get("successful") == 3 and len(metric.get("measurements", [])) == 3
                and all(m["phase"] == "Successful" for m in metric["measurements"]),
                "missing successful canary writer measurements")
        return until(self.healthy, 180, "canary did not become stable")
