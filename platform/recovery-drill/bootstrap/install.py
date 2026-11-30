"""Private AL2023 installer, invoked only after the S3 version/digest and EC2 role checks."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
from urllib.request import urlopen
import zipfile

from bundle import need, restore

BASE = Path("/opt/recovery-drill")
TOOLS = {
    "terraform": ("https://releases.hashicorp.com/terraform/1.14.8/terraform_1.14.8_linux_amd64.zip",
                  "56a5d12f47cbc1c6bedb8f5426ae7d5df984d1929572c24b56f4c82e9f9bf709", "terraform"),
    "kubectl": ("https://dl.k8s.io/release/v1.36.5/bin/linux/amd64/kubectl",
                "33bc88a24c3b09cf55bfd59e6ca977881b61fc3f25ab65bc80c65b430248648e", None),
    "helm": ("https://get.helm.sh/helm-v3.20.2-linux-amd64.tar.gz",
             "258e830a9e613c8a7a302d6059b4bb3b9758f2f3e1bb8ea0d707ce10a9a72fea", "linux-amd64/helm"),
}


def install_tools(directory):
    for name, (url, expected, member) in TOOLS.items():
        destination = BASE / "bin" / name
        payload = directory / (name + ".download")
        with urlopen(url, timeout=60) as reader, payload.open("xb") as writer:
            shutil.copyfileobj(reader, writer)
        with payload.open("rb") as stream:
            need(hashlib.file_digest(stream, "sha256").hexdigest() == expected, "tool checksum mismatch: " + name)
        binary = directory / name
        if member:
            if url.endswith(".zip"):
                with zipfile.ZipFile(payload) as z, z.open(member) as r, binary.open("xb") as out:
                    shutil.copyfileobj(r, out)
            else:
                with tarfile.open(payload) as t, t.extractfile(member) as r, binary.open("xb") as out:
                    shutil.copyfileobj(r, out)
        else:
            payload.rename(binary)
        binary.chmod(0o700)
        os.replace(binary, destination)
        payload.unlink(missing_ok=True)


def main(archive, account, bucket, session, approval, runner):
    with tempfile.TemporaryDirectory(dir=BASE/"releases") as tmp:
        staging = Path(tmp)
        checkout = staging / "checkout"
        c = restore(archive, checkout)
        need((c["account"],c["bucket"],c["session"],c["approval"]) == (account,bucket,session,approval),
             "bundle identity differs from bootstrap stack")
        ctl = "platform/recovery-drill/application/appctl.py"
        def verify(path):
            digest = subprocess.check_output([sys.executable, str(path/ctl), "digest"], cwd=path).decode().strip()
            need(digest == c["checkout_sha256"], "restored checkout differs from approved digest")
        verify(checkout)
        sys.path.insert(0, str(checkout/"platform/recovery-drill/application"))
        from guards import foundation
        need(foundation(c)["RunnerInstanceId"] == runner, "runner identity mismatch")
        from control import verify_application_watchdog
        verify_application_watchdog(c)
        contract = BASE/"contract.json"
        if contract.exists():
            need(json.loads(contract.read_bytes()) == c, "different campaign contract already installed")
        active = BASE/"checkout"
        release = BASE/"releases"/c["checkout_sha256"]
        if active.is_symlink():
            need(active.resolve() == release, "another release is armed")
        if release.exists():
            verify(release)
        else:
            checkout.rename(release)
        install_tools(staging)
        if not contract.exists():
            pending = staging/"contract.json"
            pending.write_text(json.dumps(c,sort_keys=True))
            pending.chmod(0o600)
            os.replace(pending, contract)
        for name, target in (("checkout", release), ("cleanup", release/"platform/recovery-drill/bootstrap/cleanup")):
            new = staging/(name+".link")
            new.symlink_to(target)
            os.replace(new, BASE/name)
        print(json.dumps({"status":"provisioned","checkout_sha256":c["checkout_sha256"],"runner_id":runner}))


if __name__ == "__main__":
    main(*sys.argv[1:])
