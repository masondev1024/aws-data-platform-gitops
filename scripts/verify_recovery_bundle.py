#!/usr/bin/env python3
"""Build, install and admit the current recovery checkout against synthetic offline services."""
import argparse
from contextlib import ExitStack
import hashlib
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
from unittest.mock import Mock, patch
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
DRILL = Path("platform/recovery-drill")
ACCOUNT = "000000000000"
NODE = "i-00000000000000001"
PINS = ("control_id", "timer_id", "bundle_version")


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def offline():
    # The installer runs local Git and the restored Python entry points. SDK/HTTP traffic is a test failure.
    def audit(event, args):
        if event in {"socket.connect", "socket.getaddrinfo"}:
            raise RuntimeError("network access during offline recovery gate")
        if event == "subprocess.Popen" and Path(os.fsdecode(args[0])).name == "aws":
            raise RuntimeError("AWS CLI during offline recovery gate")
    sys.addaudithook(audit)
    os.environ.pop("PYTHONPATH", None)
    for key in list(os.environ):
        if key.startswith("AWS_"):
            del os.environ[key]
    os.environ.update(AWS_EC2_METADATA_DISABLED="true", AWS_CONFIG_FILE=os.devnull,
                      AWS_SHARED_CREDENTIALS_FILE=os.devnull, PYTHONDONTWRITEBYTECODE="1",
                      GIT_OPTIONAL_LOCKS="0", GIT_NO_LAZY_FETCH="1", GIT_ALLOW_PROTOCOL="")


def campaign(control):
    session = control.R3_SESSION
    require(control.R2_ACCOUNT == ACCOUNT, "offline gate requires the synthetic example account")
    record = dict(account=ACCOUNT, approval=control.R3_APPROVAL, session=session, run_id="pair01",
                  start_epoch=control.R2_ARCHIVE_OBSERVED + 3600, usdkrw=1600, bundle_version="example-cleanup-v1",
                  bucket=f"drill-control-active-{ACCOUNT}-{control.REGION}")
    for number, (field, component) in enumerate((
        ("stack_id", "foundation"), ("control_id", "control"), ("timer_id", "timer"),
        ("bootstrap_id", "bootstrap"), ("managed_data_id", "managed-data"), ("application_policy_id", "app-iam"),
    ), start=1):
        record[field] = f"arn:aws:cloudformation:{control.REGION}:{ACCOUNT}:stack/drill-{component}-{session}/{UUID(int=number)}"
    return record


def registration(control, c):
    iam = f"arn:aws:iam::{ACCOUNT}:role/"
    return dict(session_id=c["session"], run_id=c["run_id"], account=ACCOUNT, approval=c["approval"],
                start_epoch=c["start_epoch"], state="armed", foundation_id=c["stack_id"],
                managed_data_intent=True, managed_data_id=c["managed_data_id"], control_id=c["control_id"],
                bundle_version=c["bundle_version"], bundle_sha256="1" * 64, initial_timer_sha256="2" * 64,
                fresh_data_sha256="3" * 64, predecessor_control_id=control.R2_CONTROL,
                predecessor_receipt_sha256=control.R2_RECEIPT_SHA,
                r3_timer=dict(id=c["timer_id"], cleanup_role=iam + "example-cleanup", scheduler_role=iam + "example-scheduler"))


def typed(row):
    from boto3.dynamodb.types import TypeSerializer
    return {key: TypeSerializer().serialize(value) for key, value in row.items()}


def timer_services(control, c, row):
    name = "drill-cleanup-" + c["session"]
    region_account = f"{control.REGION}:{ACCOUNT}"
    env = dict(DRILL_ACCOUNT=ACCOUNT, DRILL_SESSION=c["session"], DRILL_APPROVAL=c["approval"],
               DRILL_START=str(c["start_epoch"]), DRILL_BUCKET=c["bucket"])
    schedule = dict(Name=name, Arn=f"arn:aws:scheduler:{region_account}:schedule/default/{name}",
                    State="ENABLED", ScheduleExpression=control.expected_schedule(c["start_epoch"]),
                    ScheduleExpressionTimezone="UTC", FlexibleTimeWindow={"Mode": "OFF"},
                    Target=dict(Arn="arn:aws:scheduler:::aws-sdk:codebuild:startBuild",
                                RoleArn=row["r3_timer"]["scheduler_role"], Input=json.dumps({"ProjectName": name}),
                                RetryPolicy=dict(MaximumEventAgeInSeconds=600, MaximumRetryAttempts=3)))
    project = dict(arn=f"arn:aws:codebuild:{region_account}:project/{name}", sourceVersion=c["bundle_version"],
                   serviceRole=row["r3_timer"]["cleanup_role"], timeoutInMinutes=120, concurrentBuildLimit=1,
                   source=dict(type="S3", location=c["bucket"] + "/control/cleanup.zip", buildspec="buildspec.yml"),
                   environment=dict(environmentVariables=[dict(name=k, value=v) for k, v in env.items()]))
    clients = {name: Mock() for name in ("sts", "scheduler", "codebuild", "dynamodb")}
    clients["sts"].get_caller_identity.return_value = {"Account": ACCOUNT}
    clients["dynamodb"].get_item.return_value = {"Item": typed(row)}
    clients["scheduler"].get_schedule.return_value = schedule
    clients["codebuild"].batch_get_projects.return_value = {"projects": [project]}
    return Mock(client=clients.__getitem__)


def producer(transport, c, row):
    keys = ("VpcId", "WorkloadSubnetAId", "WorkloadSubnetBId", "MskSubnetCId", "RunnerSecurityGroupId",
            "RunnerRoleArn", "KmsKeyArn")
    out = {key: "example-" + key for key in keys}
    params = dict(out, FoundationStackId=c["stack_id"], SessionId=c["session"], ApprovalId=c["approval"],
                  ExpectedAccountId=ACCOUNT, RunId=c["run_id"])
    stack = dict(StackName="drill-managed-data-" + c["session"], StackId=c["managed_data_id"],
                 StackStatus="CREATE_COMPLETE",
                 Parameters=[dict(ParameterKey=k, ParameterValue=v) for k, v in params.items()],
                 Tags=[dict(Key=k, Value=v) for k, v in transport.owned_tags(c, "managed-data").items()])
    cf = Mock()
    cf.describe_stacks.return_value = {"Stacks": [stack]}
    sdk = Mock(client={"cloudformation": cf}.__getitem__)
    return transport.provision_contract(sdk, c, out, typed(row))


def install_fixture(archive, prefix, negative):
    # Match install.sh's initial Python environment: only the bootstrap files extracted from this object.
    bootstrap = prefix / "bootstrap"
    bootstrap.mkdir(parents=True)
    with tarfile.open(archive) as package:
        for name in ("install.py", "bundle.py", "requirements.lock"):
            member = package.getmember(f"tree/{DRILL}/bootstrap/{name}")
            require(member.isfile(), "invalid installer member")
            (bootstrap / name).write_bytes(package.extractfile(member).read())
    sys.path.insert(0, str(bootstrap))
    import install
    actual_restore = install.restore
    (prefix / "releases").mkdir()
    with ExitStack() as scope:
        def restore(path, checkout):
            inner = actual_restore(path, checkout)
            sys.path[:0] = [str(checkout / DRILL / "application"), str(checkout / DRILL)]
            guards = importlib.import_module("guards")
            control = importlib.import_module("control")
            require(all(Path(m.__file__).resolve().is_relative_to(checkout) for m in (guards, control)),
                    "installer imported controls outside the restored release")
            c = campaign(control)
            # Only host discovery, remote service responses, wall clock and binary downloads are simulated.
            scope.enter_context(patch.object(guards, "foundation", return_value=dict(RunnerInstanceId=NODE)))
            sdk = timer_services(control, c, registration(control, c))
            scope.enter_context(patch.object(control.boto3.session, "Session", return_value=sdk))
            scope.enter_context(patch.object(control.time, "time", return_value=c["start_epoch"] + 60))
            return inner

        scope.enter_context(patch.object(install, "BASE", prefix))
        scope.enter_context(patch.object(install, "restore", restore))
        downloads = scope.enter_context(patch.object(install, "install_tools"))
        # The shell normally supplies these parameters from its stack. Keep them independent of contract.json.
        params = json.loads((prefix.parent / "stack-parameters.json").read_bytes())
        try:
            install.main(str(archive), *params, NODE)
        except ValueError as error:
            if not negative or str(error) != "R3 timer, control or bundle generation is unbound":
                raise
            downloads.assert_not_called()
            require(not (prefix / "contract.json").exists(), "failed install published a contract")
            return
        require(not negative, "installer accepted missing generation pins")
        downloads.assert_called_once()
    restored = prefix / "checkout"
    subprocess.run([sys.executable, "-B", str(restored / DRILL / "experiment/assets.py"), "verify"],
                   cwd=restored, check=True)


def admit(app, archive, c, expected):
    with archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    version = "example-provision-v1"
    loc = dict(Bucket=c["bucket"], ExpectedBucketOwner=ACCOUNT)
    def get_object(**query):
        key = f"runs/{c['session']}/bootstrap/bundle/{digest}.tgz"
        require(query == dict(**loc, Key=key, VersionId=version), "unexpected provision object lookup")
        return dict(Body=archive.open("rb"), VersionId=version, ServerSideEncryption="AES256",
                    ContentLength=archive.stat().st_size)
    app.verify_fresh_bundle(Mock(get_object=get_object), loc, c["session"], version, digest, expected)
    return digest


def run():
    sys.path[:0] = [str(ROOT / DRILL / name) for name in ("coordinator", "bootstrap", "application", "")]
    import application_steps as app
    import bundle
    import control
    import guards
    import transport
    from experiment.assets import runner_asset_names

    assets = runner_asset_names(ROOT)
    tracked = bundle.git(ROOT, "ls-files", "-z", "--", *map(os.fsdecode, assets))
    require(not tracked, "generated runner assets must stay outside the Git index")
    ignored = bundle.git(ROOT, "check-ignore", "-z", "--stdin", data=b"\0".join(assets) + b"\0")
    require(set(ignored.split(b"\0")[:-1]) == set(assets), "generated runner assets must be ignored")
    c = campaign(control)
    row = registration(control, c)
    with tempfile.TemporaryDirectory(prefix="recovery-bundle-") as directory:
        tmp = Path(directory).resolve()
        require(not tmp.is_relative_to(ROOT), "place temporary files outside the source checkout")
        receipt = app.prepare_fresh_proof(c, tmp / "proof", guards.checkout_digest())
        runner = app.read_runner_contract(receipt)
        projected = producer(transport, runner, row)
        (tmp / "stack-parameters.json").write_text(json.dumps([ACCOUNT, c["bucket"], c["session"], c["approval"]]))
        archive = tmp / "provision.tgz"
        bundle.make_bundle(ROOT, projected, archive)
        prefix = tmp / "installed"
        cli = [sys.executable, "-I", "-B", str(Path(__file__).resolve()), "--install-fixture"]
        subprocess.run([*cli, str(archive), str(prefix)], cwd=tmp, check=True)
        installed = json.loads((prefix / "contract.json").read_bytes())
        require(all(installed.get(k) == c[k] for k in PINS), "published contract lost an approved generation")
        expected = app.project_installed_contract(runner, row)
        require(installed == expected, "installer and application coordinator disagree about the projection")
        digest = admit(app, archive, runner, expected)
        missing = {k: v for k, v in projected.items() if k not in PINS}
        damaged = tmp / "missing-pins.tgz"
        # Keep the negative control on the same source snapshot even during local development.
        bundle.make_bundle((prefix / "checkout").resolve(), missing, damaged)
        subprocess.run([*cli, str(damaged), str(tmp / "rejected"), "--negative"], cwd=tmp, check=True)
        try:
            admit(app, damaged, runner, expected)
        except ValueError as error:
            require(str(error) == "installed bundle contract differs", "unexpected rejection: " + str(error))
        else:
            raise ValueError("application admitted a provision bundle missing generation pins")
        return dict(result="PASS", checkout_sha256=runner["checkout_sha256"], bundle_sha256=digest,
                    compressed_bytes=archive.stat().st_size)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--install-fixture", type=Path, nargs=2, metavar=("ARCHIVE", "PREFIX"), help=argparse.SUPPRESS)
    parser.add_argument("--negative", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    offline()
    if args.install_fixture:
        install_fixture(*args.install_fixture, args.negative)
    else:
        print(json.dumps(run(), sort_keys=True))
