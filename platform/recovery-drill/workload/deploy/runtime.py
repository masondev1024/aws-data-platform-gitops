#!/usr/bin/env python3
"""Deploy or verify the real application from the session's private SSM runner."""
import argparse
import contextlib
import fcntl
import ipaddress
import json
import os
from pathlib import Path
import signal
import socket
import ssl
import stat
import sys
import tempfile
import time

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE.parent), str(HERE.parents[1] / "application")]
from common import require, write_matching, write_once
from guards import REGION, ROOT, checkout_digest, contract_identity, deadlines, foundation
from appctl import paid_gate
from cloud import Cloud
from cluster import Cluster, RDS_CA_URL, fetch, until
from manifests import INGRESS, NS, ingress

HOST = Path("/opt/recovery-drill")


def private_file(path):
    info = path.lstat()
    require(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600 and
            info.st_uid == os.geteuid(), "expected private owner-only session file")
    return path


def read_json(path):
    return json.loads(private_file(path).read_bytes())


def expire(*_):
    raise TimeoutError("runtime exceeded its work deadline")


def bind_environment(scratch):
    blocked = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "AWS_ROLE_ARN",
               "AWS_WEB_IDENTITY_TOKEN_FILE", "AWS_CONTAINER_CREDENTIALS_FULL_URI", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
               "AWS_EC2_METADATA_SERVICE_ENDPOINT", "AWS_CA_BUNDLE", "KUBERNETES_MASTER")
    require(not any(os.environ.get(k) for k in blocked) and not any(k.startswith("AWS_ENDPOINT_URL") for k in os.environ),
            "unexpected AWS credentials or network overrides")
    cfg, creds = scratch / "aws-config", scratch / "empty-credentials"
    cfg.write_text("[profile recovery-runner]\nregion = "+REGION+"\n")
    creds.write_text("")
    os.environ.update(AWS_CONFIG_FILE=str(cfg), AWS_SHARED_CREDENTIALS_FILE=str(creds), AWS_PROFILE="recovery-runner",
                      AWS_IGNORE_CONFIGURED_ENDPOINT_URLS="true", AWS_REGION=REGION, AWS_DEFAULT_REGION=REGION,
                      AWS_EC2_METADATA_DISABLED="false", KUBECONFIG=str(private_file(HOST / "kubeconfig")))


def tls_client_context(ca_pem):
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_verify_locations(cadata=ca_pem.decode("ascii"))
    return context


def tls_api(host, ca, leaf, subnets):
    # Both AWS resource identity and the certificate served by the actual listener must agree.
    answers = {ipaddress.ip_address(v[4][0]) for v in socket.getaddrinfo(host, 443, socket.AF_INET)}
    require(answers and all(any(a in subnet for subnet in subnets) for a in answers), "ALB DNS outside owned subnets")
    ctx = tls_client_context(Path(ca).read_bytes())
    expected = ssl.PEM_cert_to_DER_cert(leaf)
    for address in answers:
        with socket.create_connection((str(address), 443), timeout=5) as sock, ctx.wrap_socket(sock, server_hostname=host) as tls:
            require(tls.getpeercert(binary_form=True) == expected, "ALB is serving a different certificate")
    from traffic import client
    with client(str(ca)) as http:
        for route in ("/readyz", "/login", "/metrics"):
            with http.get("https://"+host+route, timeout=6, allow_redirects=False) as response:
                if route == "/readyz":
                    if response.status_code != 200:
                        return False
                    require(response.json().get("status") == "ready", "unexpected writer-readiness response")
                elif route == "/login":
                    require(response.status_code == 200 and 'name="csrf-token"' in response.text,
                            "private listener did not serve the real login page")
                else:
                    require(response.status_code == 404, "metrics must be blocked at the listener")
    return True


def db_check(cloud, secret, ca):
    import pymysql
    with contextlib.closing(pymysql.connect(host=cloud.out["db_writer_endpoint"], database=cloud.out["db_name"],
                user=secret["DB_APP_USER"], password=secret["DB_APP_PASSWORD"], ssl_ca=str(ca),
                ssl_verify_cert=True, ssl_verify_identity=True, connect_timeout=5, read_timeout=6,
                write_timeout=5)) as db, db.cursor() as cur:
        cur.execute("SELECT @@read_only, DATABASE()")
        require(cur.fetchone() == (0, "raffle_db"), "runner DB connection is not the application writer")
        cur.execute("SHOW SESSION STATUS LIKE 'Ssl_cipher'")
        require(cur.fetchone()[1], "runner DB TLS cipher missing")
        for table in ("users", "raffle_items", "raffle_entries", "raffle_outbox_events"):
            cur.execute("SELECT 1 FROM " + table + " LIMIT 0")


def operate(action, cloud, cluster, private, contract):
    deploy = action == "deploy"
    ca = private / "alb-ca.pem"
    db_ca = private / "rds-ca.pem"
    prior = HOST / "runtime.json"
    if prior.exists():
        old = read_json(prior)
        require((old["session_id"], old["foundation_stack_id"], old["image_digest"]) ==
                (contract["session"], contract["stack_id"], cloud.digest), "existing runtime binding differs")
    elif not deploy:
        raise ValueError("deploy must complete before checking the runtime")
    if deploy:
        cluster.controllers()
        cluster.services()
    host = cluster.host()
    if not host:
        require(deploy, "missing deployed internal ALB")
        first, _, _ = cloud.certificate("initial", "recovery-bootstrap.invalid", create=True)
        cluster.ensure_ingress(ingress(contract, cloud.o, first, cloud.alb_name))
        host = until(cluster.host, 480, "ALB hostname unavailable")
    alb = cloud.load_balancer(host)
    arn, chain, leaf = cloud.certificate("endpoint", host, create=deploy)
    desired = ingress(contract, cloud.o, arn, cloud.alb_name)
    if deploy:
        cluster.ensure_ingress(desired)
        write_matching(ca, chain.encode())
        if not db_ca.exists():
            bundle = fetch(RDS_CA_URL)
            tls_client_context(bundle)
            write_matching(db_ca, bundle)
    actual = cluster.owned(cluster.obj("ingress", INGRESS))
    require(all(actual["metadata"]["annotations"].get(k) == v for k,v in desired["metadata"]["annotations"].items())
            and actual["spec"]["rules"] == desired["spec"]["rules"], "runtime ingress drift")
    require(private_file(ca).read_bytes() == chain.encode(), "ALB CA mismatch")
    private_file(db_ca)
    until(lambda: cloud.listener(alb, arn), 180, "HTTPS listener certificate did not converge")
    if deploy:
        cloud.waf(alb, attach=True)
    until(lambda: cloud.waf(alb, attach=False), 90, "private ALB WAF association missing")
    secret = cloud.secret("workload", create=deploy)
    if deploy:
        cluster.deploy_app(host, db_ca.read_bytes(), secret)
    if action == "canary":
        doc = cluster.canary(lambda run: write_once(private / "canary-analysis.json",
                             json.dumps(run, sort_keys=True).encode(), derived=True))
    else:
        doc = until(cluster.healthy, 360, "Rollout did not reach its stable image")
    cluster.check_app(host, db_ca.read_bytes(), secret, doc)
    bindings = cluster.target_groups()
    until(lambda: cloud.stable_path(alb, bindings), 120, "live ALB stable route did not converge")
    db_check(cloud, secret, db_ca)
    net = cloud.client("ec2").describe_subnets(SubnetIds=sorted(cloud.subnets))["Subnets"]
    require({n["SubnetId"] for n in net} == cloud.subnets and all(n["VpcId"] == cloud.o["VpcId"] for n in net),
            "unexpected ALB subnet lookup")
    networks = [ipaddress.ip_network(n["CidrBlock"]) for n in net]
    until(lambda: tls_api(host, ca, leaf, networks), 120, "private API/readiness unavailable")
    receipt = dict(session_id=contract["session"], foundation_stack_id=contract["stack_id"], image_digest=cloud.digest,
                   base_url="https://"+host, ca=str(ca), db_writer_host=cloud.out["db_writer_endpoint"],
                   db_name=cloud.out["db_name"], db_ssl_ca=str(db_ca), namespace=NS, ingress=INGRESS, alb_arn=alb,
                   certificate_arn=arn, waf_web_acl_arn=cloud.out["waf_web_acl_arn"], rollout_uid=doc["metadata"]["uid"],
                   stable_rs=doc["status"]["stableRS"], delivery="direct-apply", argo_cd_reconciled=False,
                   checked_at_epoch=int(time.time()))
    write_once(prior, (json.dumps(receipt, sort_keys=True)+"\n").encode(), derived=True)
    return receipt


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("deploy", "check", "canary"))
    parser.add_argument("--contract", type=Path, required=True)
    args = parser.parse_args(argv)
    require(args.contract == HOST / "contract.json" and ROOT == (HOST / "checkout").resolve(),
            "expected reviewed checkout and fixed private contract on runner")
    os.umask(0o077)
    c = read_json(args.contract)
    contract_identity(c)
    cutoff = deadlines(c["start_epoch"])[0]
    remaining = int(cutoff - time.time())
    require(remaining > 0, "cleanup boundary reached")
    signal.signal(signal.SIGALRM, expire)
    signal.alarm(min(remaining, 2100))
    with tempfile.TemporaryDirectory(dir=HOST) as scratch:
        temp = Path(scratch)
        bind_environment(temp)
        require(checkout_digest() == c["checkout_sha256"], "checkout digest differs from approval")
        paid_gate(c)
        o = foundation(c)
        output = read_json(HOST / "application-outputs.json")
        private = HOST / "runtime-private" / c["stack_id"].split("/")[-1]
        private.mkdir(mode=0o700, parents=True, exist_ok=True)
        with (private / "runtime.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            import boto3
            cloud = Cloud(boto3.Session(), c, o, output, os.environ["ECR_IMAGE_DIGEST"], private)
            cluster = Cluster(cloud, cloud.verify_targets(), temp)
            receipt = operate(args.action, cloud, cluster, private, c)
    print(json.dumps({"status": "verified", "action": args.action, "session_id": c["session"],
                      "rollout_uid": receipt["rollout_uid"], "runtime": str(HOST / "runtime.json")}))
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # SDK/service or kubectl responses may include sensitive object data.
        detail = str(exc) if type(exc) in (ValueError, RuntimeError, TimeoutError) else type(exc).__name__
        sys.exit("Runtime action stopped: " + detail)
