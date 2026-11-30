#!/usr/bin/env python3
"""Publish the approved local linux/amd64 application to the armed session's immutable ECR repository."""
import argparse
import base64
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from typing import NamedTuple

import boto3
from boto3.dynamodb.types import TypeDeserializer
from botocore.exceptions import ClientError

from bootstrap.fresh_identity import is_fresh
from budget import deadlines
from campaign import owned, read_runner_contract
from control import REGION, verify_cloud_timer

class ImagePin(NamedTuple):
    source: str
    manifest: str
    config: str


# Synthetic release pins exercise the manifest/config checks. Recorded registry proofs remain private.
LEGACY = ImagePin("d2c-recovery:example-ab-261124",
                  "sha256:1f7368bc8291ce6bf58f20be9ba869d52137d293ffa769ada78ccd3f9a32c3ce",
                  "sha256:0455364697bfd325da7219594850e3c561f45504db7fe9de6454bf1f43ee5561")
FRESH = ImagePin("docker.io/library/d2c-recovery:example-ab-261130",
                 "sha256:59ac1c216aa4d05e15e7325833106c725f9493b057624450b9ac00e78a3fa4bb",
                 "sha256:0b0f45fd3ca96e133c917bea69f3bf96466ec5fea37e9490424964917b1094f4")


def approved_pin(c):
    return FRESH if is_fresh(c) else LEGACY


MEDIA = "application/vnd.docker.distribution.manifest.v2+json"
DIGEST = r"sha256:[0-9a-f]{64}"


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return "sha256:" + hashlib.sha256(data).hexdigest()


def guard(c, sdk):
    fresh = is_fresh(c)
    verify_cloud_timer(c, sdk)
    row = sdk.client("dynamodb").get_item(TableName="drill-control-"+c["session"],
            Key={"session_id":{"S":c["session"]}}, ConsistentRead=True)["Item"]
    expected = {"session_id": c["session"], "account": c["account"], "approval": c["approval"],
                "foundation_id": c["stack_id"], "run_id": c["run_id"], "state": "armed"}
    require(all(row.get(k) == {"S": v} for k,v in expected.items()) and
            row.get("start_epoch") == {"N":str(c["start_epoch"])} and row.get("application_intent") == {"BOOL":True},
            "missing application intent or mismatched armed campaign")
    deploy_version = None
    if fresh:
        from coordinator.application_steps import fresh_contract, transport
        transport.fresh_generation(c, row)
        journal = TypeDeserializer().deserialize(row["application_steps"])
        binding = journal["binding"]
        history = binding["history"]
        installed = fresh_contract(c, history["checkout_sha256"])
        verified = transport.fresh_application(installed, row, history["runner_id"], history["document_name"],
                                               history["document_sha256"])
        require(c["bundle_version"] == binding["registry"]["bundle_version"], "different cleanup bundle")
        deploy_version = transport.fresh_completed(c, binding, verified["stages"])["outputs_version"]
    prefix = f"arn:aws:cloudformation:{REGION}:{c['account']}:stack/drill-foundation-{c['session']}/"
    require(re.fullmatch(re.escape(prefix) + r"[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}", c["stack_id"])
            and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", c["run_id"]), "unexpected foundation ARN or run ID")
    stack = owned(sdk.client("cloudformation"), c["stack_id"], c, "foundation")
    out = {item["OutputKey"]:item["OutputValue"] for item in stack["Outputs"]}
    require(stack["StackId"] == c["stack_id"] and stack["StackStatus"] == "CREATE_COMPLETE"
            and (out["SessionId"],out["ApprovalId"],out["ExpectedAccountId"],out["FoundationStackId"]) ==
            (c["session"],c["approval"],c["account"],c["stack_id"]), "foundation outputs differ")
    return out["VpcId"], deploy_version


def destination(c, sdk):
    vpc, deploy_version = guard(c, sdk)
    s3 = sdk.client("s3")
    obj = dict(Bucket=c["bucket"], Key=f"runs/{c['session']}/application/outputs.json", ExpectedBucketOwner=c["account"])
    version = s3.head_object(**obj).get("VersionId")
    require(version and version != "null", "application outputs must have an S3 version")
    require(deploy_version in (None, version), "application outputs differ from the journaled deploy")
    response = s3.get_object(**obj, VersionId=version)
    with closing(response["Body"]) as body:
        raw = body.read(65537)
    require(response.get("VersionId") == version and response.get("ServerSideEncryption") == "AES256"
            and 0 < len(raw) <= 65536, "invalid versioned application outputs")
    outputs = json.loads(raw)
    repo = f"kyobo-{c['session']}/data-pipeline-app"
    registry = f"{c['account']}.dkr.ecr.{REGION}.amazonaws.com"
    url = registry + "/" + repo
    require((outputs["foundation_stack_id"],outputs["session_id"],outputs["approval_id"],outputs["vpc_id"],
             outputs["cluster_name"],outputs["ecr_repository_url"]) ==
            (c["stack_id"],c["session"],c["approval"],vpc,"kyobo-"+c["session"],url), "foreign application outputs")
    ecr = sdk.client("ecr")
    actual, = ecr.describe_repositories(registryId=c["account"], repositoryNames=[repo])["repositories"]
    arn = f"arn:aws:ecr:{REGION}:{c['account']}:repository/{repo}"
    require((actual["registryId"],actual["repositoryName"],actual["repositoryArn"],actual["repositoryUri"],
             actual["imageTagMutability"]) == (c["account"], repo, arn, url, "IMMUTABLE")
             and not actual.get("imageTagMutabilityExclusionFilters"), "foreign or mutable ECR repository")
    tags = {t["Key"]:t["Value"] for t in ecr.list_tags_for_resource(resourceArn=arn)["tags"]}
    require(all(tags.get(k) == v for k,v in {"Session":c["session"],"Approval":c["approval"],
            "Project":"kyobo-platform-live-lab"}.items()), "ECR ownership mismatch")
    return registry, repo, version


def manifest_config(raw, pin):
    require(digest(raw) == pin.manifest, "manifest differs from approved local artifact")
    obj = json.loads(raw)
    require(obj["schemaVersion"] == 2 and obj["mediaType"] == MEDIA and obj["config"]["digest"] == pin.config,
            "invalid single-image Docker manifest")
    return obj["config"]["digest"]


def archive_config(stream, pin):
    with tarfile.open(fileobj=stream, mode="r:") as archive:
        def read(name):
            member = archive.getmember(name)
            require(member.isfile() and member.size <= 1_000_000, "invalid image metadata in local archive")
            return archive.extractfile(member).read()
        entry, = json.loads(read("index.json"))["manifests"]
        require((entry["digest"],entry["mediaType"]) == (pin.manifest, MEDIA), "local tag no longer references approved image")
        raw = read("blobs/sha256/" + pin.manifest.split(":")[1])
        cfg = manifest_config(raw, pin)
        for layer in json.loads(raw)["layers"]:
            require(re.fullmatch(DIGEST, layer["digest"]), "invalid image layer descriptor")
            member = archive.getmember("blobs/sha256/" + layer["digest"][7:])
            require(member.isfile() and member.size == layer["size"], "image layer size mismatch")
            with archive.extractfile(member) as stream:
                require("sha256:" + hashlib.file_digest(stream, "sha256").hexdigest() == layer["digest"],
                        "image layer digest mismatch")
        config_bytes = read("blobs/sha256/" + cfg.split(":")[1])
        config = json.loads(config_bytes)
        require(digest(config_bytes) == cfg and (config["os"],config["architecture"]) == ("linux","amd64"),
                "different local image configuration or platform")
        return cfg


def remote(ecr, account, repo, tag, pin):
    result = ecr.batch_get_image(registryId=account, repositoryName=repo,
                 imageIds=[{"imageTag":tag}], acceptedMediaTypes=[MEDIA])
    images, failures = result["images"], result["failures"]
    if not images:
        require(len(failures) == 1 and failures[0]["failureCode"] == "ImageNotFound"
                and failures[0]["imageId"].get("imageTag") == tag, "ECR lookup did not establish absence")
        return False
    require(len(images) == 1 and not failures, "ambiguous ECR image response")
    image, = images
    require(image["registryId"] == account and image["repositoryName"] == repo and
            image["imageId"].get("imageTag") == tag and image["imageId"]["imageDigest"] == pin.manifest and
            manifest_config(image["imageManifest"].encode("utf-8"), pin) == pin.config, "remote image identity mismatch")
    return True


class Docker:
    def __init__(self, config_dir, cutoff):
        self.config_dir, self.cutoff = config_dir, cutoff
        # A fresh config has no desktop context. Preserve the selected local daemon explicitly.
        socket = subprocess.check_output(["docker","context","inspect","--format","{{.Endpoints.docker.Host}}"],
                                         timeout=10, text=True).strip()
        require(re.fullmatch(r"unix:///[^\n]+", socket) and os.environ.get("DOCKER_HOST",socket) == socket,
                "approved image must be on the selected local Docker daemon")
        self.cli = ["docker","--config",str(config_dir),"--host",socket]
        self.env = {k:v for k,v in os.environ.items() if not k.startswith("DOCKER_")}

    def run(self, *args, stdout=subprocess.PIPE, check=True):
        left = self.cutoff - time.time()
        require(left > 0, "cleanup boundary reached")
        result = subprocess.run([*self.cli,*args], stdout=stdout, stderr=subprocess.PIPE, env=self.env,
                                timeout=left)
        if check and result.returncode:
            raise RuntimeError("Docker " + args[0] + " failed")
        return result

    def image_id(self, reference):
        result = self.run("image","inspect","--format","{{.Id}}",reference, check=False)
        if result.returncode:
            require(b"No such image" in result.stderr or b"No such object" in result.stderr,
                    "local image lookup failed")
            return None
        return result.stdout.decode().strip()

    def approved(self, pin):
        local_id = self.image_id(pin.source)
        require(local_id and re.fullmatch(DIGEST, local_id), "approved local image is missing")
        with tempfile.TemporaryFile(dir=self.config_dir) as archive:
            self.run("image","save",pin.source,stdout=archive)
            archive.seek(0)
            config_id = archive_config(archive, pin)
        # Classic stores expose the config hash as .Id; containerd may expose the manifest hash.
        require(local_id in (pin.manifest, config_id), "local Docker image ID changed")
        return local_id, config_id

    @contextmanager
    def alias(self, local_id, target):
        prior = self.image_id(target)
        require(prior in (None, local_id), "local target tag references a different image")
        if prior is None:
            self.run("image","tag",local_id,target)
        try:
            require(self.image_id(target) == local_id, "local image alias changed")
            yield
        finally:
            if prior is None and time.time() < self.cutoff and self.image_id(target) == local_id:
                self.run("image","rm","--no-prune",target)


def credentials(ecr, account, registry, directory):
    token, = ecr.get_authorization_token(registryIds=[account])["authorizationData"]
    require(token["proxyEndpoint"] == "https://"+registry and token["expiresAt"].timestamp() > time.time(),
            "ECR credentials target a different or expired registry")
    value = token["authorizationToken"]
    require(base64.b64decode(value, validate=True).startswith(b"AWS:"), "invalid ECR authorization token")
    path = directory / "config.json"
    with os.fdopen(os.open(path, os.O_WRONLY|os.O_CREAT|os.O_EXCL, 0o600), "w") as f:
        json.dump({"auths":{registry:{"auth":value}}}, f)


def publish(c, sdk, *, expected_version=None):
    pin = approved_pin(c)
    registry, repo, version = destination(c, sdk)
    require(expected_version is None or version == expected_version, "application outputs changed before publish")
    cutoff = deadlines(c["start_epoch"])[0]
    tag = "recovery-" + c["run_id"]
    uri = registry + "/" + repo
    ecr = sdk.client("ecr")
    with tempfile.TemporaryDirectory(prefix="drill-ecr-") as temp:
        directory = Path(temp)
        docker = Docker(directory, cutoff)
        local_id, config_id = docker.approved(pin)
        status = "already_present"
        if not remote(ecr, c["account"], repo, tag, pin):
            # Re-check the entire authorization and target immediately before upload.
            require(destination(c, sdk) == (registry, repo, version), "application outputs changed before publish")
            credentials(ecr, c["account"], registry, directory)
            target = uri + ":" + tag
            with docker.alias(local_id, target):
                result = docker.run("image","push",target,stdout=subprocess.DEVNULL,check=False)
                # A lost response or a concurrent identical push is recoverable only by exact ECR readback.
                require(remote(ecr, c["account"], repo, tag, pin), "ECR did not confirm the approved image")
                status = "published" if result.returncode == 0 else "already_present"
    return {"session_id":c["session"], "run_id":c["run_id"], "status":status, "image_digest":pin.manifest,
            "image_ref":uri+"@"+pin.manifest, "config_digest":config_id, "application_outputs_version":version}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--contract", type=Path, required=True)
    p.add_argument("--profile", choices=("recovery-example",), required=True)
    args = p.parse_args(argv)
    os.umask(0o077)
    os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
    c = read_runner_contract(args.contract)
    result = publish(c, boto3.Session(profile_name=args.profile, region_name=REGION))
    print(json.dumps(result, separators=(",",":")))


if __name__ == "__main__":
    try:
        main()
    except ClientError as exc:
        sys.exit("Image stage stopped: " + exc.response["Error"]["Code"])
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.SubprocessError, tarfile.TarError) as exc:
        sys.exit("Image stage stopped: " + str(exc))
