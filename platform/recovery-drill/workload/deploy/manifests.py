"""Session-specific resources derived from the reviewed application manifests."""
import json
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[4]
BASE = ROOT / "k8s/base"
NS = "platform-validation"
INGRESS = "data-pipeline-ingress"
ROLLOUT = "data-pipeline-rollout"
STABLE = "data-pipeline-svc-stable"
CANARY = "data-pipeline-svc-canary"
GATE = "recovery-writer-ready"
ALB = "alb.ingress.kubernetes.io/"


def labels(c):
    return {"live-lab-session": c["session"], "live-lab-approval": c["approval"],
            "recovery-stack": c["stack_id"].rsplit("/", 1)[1]}


def resource(c, kind, name, version="v1"):
    return {"apiVersion": version, "kind": kind,
            "metadata": {"name": name, "namespace": NS, "labels": labels(c)}}


def base(c, filename):
    doc = yaml.safe_load((BASE / filename).read_bytes())
    doc["metadata"]["namespace"] = NS
    doc["metadata"].setdefault("labels", {}).update(labels(c))
    return doc


def namespace(c, name):
    doc = resource(c, "Namespace", name)
    del doc["metadata"]["namespace"]
    if name == NS:
        doc["metadata"]["labels"].update({"pod-security.kubernetes.io/enforce": "restricted"})
    return doc


def ingress(c, o, certificate, name):
    doc = base(c, "ingress.yaml")
    tags = {"Project": "kyobo-platform-live-lab", "Session": c["session"], "Approval": c["approval"]}
    annotations = {"scheme": "internal", "ip-address-type": "ipv4", "load-balancer-name": name,
                   "listen-ports": '[{"HTTPS":443}]', "inbound-cidrs": o["RunnerPrivateCidr"],
                   "subnets": ",".join(o["WorkloadSubnet" + az + "Id"] for az in "AB"),
                   "certificate-arn": certificate, "ssl-policy": "ELBSecurityPolicy-TLS13-1-2-2021-06",
                   "healthcheck-path": "/readyz", "tags": ",".join(k+"="+v for k,v in tags.items())}
    doc["metadata"]["annotations"].update({ALB+k: v for k,v in annotations.items()})
    return doc


def initial_action():
    return json.dumps({"Type": "forward", "ForwardConfig": {"TargetGroups": [
        {"ServiceName": STABLE, "ServicePort": "80", "Weight": 100},
        {"ServiceName": CANARY, "ServicePort": "80", "Weight": 0}]}})


def app_resources(c, image):
    migration = base(c, "db-migration-job.yaml")
    migration["metadata"].pop("annotations")
    migration["spec"].pop("ttlSecondsAfterFinished")  # retained per digest until namespace teardown
    migration["metadata"]["name"] += "-" + image.rsplit(":", 1)[1][:12]
    container = migration["spec"]["template"]["spec"]["containers"][0]
    container.update(image=image, command=["/usr/bin/python3", "/app/migrate.py"])
    rollout = base(c, "rollout.yaml")
    app = rollout["spec"]["template"]["spec"]["containers"][0]
    app["image"] = image
    app["resources"]["limits"] = {"cpu": "500m", "memory": "512Mi"}
    gate = resource(c, "AnalysisTemplate", GATE, "argoproj.io/v1alpha1")
    gate["spec"] = {"metrics": [{"name": "canary-writer-readiness", "interval": "10s", "count": 3,
        "failureLimit": 0, "successCondition": 'result == "ready"',
        "failureCondition": 'result != "ready"', "provider": {"web": {
            "url": f"http://{CANARY}.{NS}.svc.cluster.local/readyz", "timeoutSeconds": 5,
            "jsonPath": "{$.status}"}}}]}
    rollout["spec"]["strategy"]["canary"]["steps"] = [
        {"setCanaryScale": {"replicas": 1}}, {"setWeight": 10}, {"analysis": {"templates": [{"templateName": GATE}]}}]
    return migration, gate, rollout


def config(c, writer, reader, hostname):
    obj = resource(c, "ConfigMap", "raffle-config")
    obj["data"] = {"DB_WRITER_HOST": writer, "DB_READER_HOST": reader, "DB_NAME": "raffle_db",
                   "DB_REQUIRE_TLS": "true", "DB_SSL_CA": "/etc/rds-ca/global-bundle.pem",
                   "TRUSTED_HOSTS": hostname}
    return obj
