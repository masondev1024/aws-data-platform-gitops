"""Offline admission, dispatch, restart and handoff tests for fresh and repaired generations."""

from copy import deepcopy
from decimal import Decimal
from datetime import datetime, timedelta, timezone
import hashlib
from io import BytesIO
import json
from pathlib import Path
import sys
import tarfile
import time
from unittest.mock import MagicMock
from uuid import UUID

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import application_steps as app
import repair_after_probe as data

PLAN = "b" * 64


class Operator:
    def __init__(self, root, patch, *, repaired=True):
        self.root = root
        root.chmod(0o700)
        c = self.c = dict(
            session=data.APPROVED["session_id"],
            account="123456789012",
            approval="SS0-20261124-dry",
            stack_id="foundation",
            bootstrap_id="bootstrap",
            managed_data_id="new-data",
            application_policy_id="policy",
            start_epoch=int(time.time()) - 15,
            usdkrw=1600,
            bucket="drill-test",
            run_id=data.APPROVED["run_id"],
            bundle_version="watchdog-v2",
        )
        c["stack_id"] = (
            f"arn:aws:cloudformation:ap-northeast-2:{c['account']}:stack/drill-foundation-{c['session']}/{UUID(int=17)}"
        )
        self.history = dict(
            data.APPROVED,
            foundation_id=c["stack_id"],
            bootstrap_id=c["bootstrap_id"],
            document_name="drill-bootstrap-" + c["session"],
        )
        self.history["history_sha256"] = data.signed_fields(self.history, "history_sha256")
        stopped = dict(self.history, old_data_id="old-data", root_volume_id="vol-runner")
        stopped["evidence_sha256"] = data.signed_fields(stopped, "evidence_sha256")
        self.disk = dict(VolumeId=stopped["root_volume_id"], Status="attached")
        self.fence = dict(
            phase="resumed",
            root_volume_id=self.disk["VolumeId"],
            instance_id=self.history["runner_id"],
            foundation_id=c["stack_id"],
            managed_data_id=c["managed_data_id"],
            bootstrap_id=c["bootstrap_id"],
            checkout_sha256=self.history["checkout_sha256"],
            **{k: self.history[k] for k in ("install_command_id", "probe_command_id", "history_sha256")},
        )
        self.row = dict(
            account=c["account"],
            approval=c["approval"],
            run_id=c["run_id"],
            start_epoch=c["start_epoch"],
            session_id=c["session"],
            state="armed",
            foundation_id=c["stack_id"],
            bootstrap_id=c["bootstrap_id"],
            managed_data_id=c["managed_data_id"],
            application_policy_id=c["application_policy_id"],
            bootstrap_repair=dict(phase="bound", new_id="bootstrap"),
            managed_data_repair=dict(
                phase="bound", new_id="new-data", old_id="old-data", post_probe_evidence=stopped
            ),
            bootstrap_template_sha256="c" * 64,
            managed_data_template_sha256="d" * 64,
            runner_fence=self.fence,
            bundle_version=c["bundle_version"],
            children_admitted=True,
            bootstrap_intent=True,
            managed_data_intent=True,
            foundation_intent=True,
            application_policy_intent=True,
        )
        self.installed = {k: v for k, v in c.items() if k not in ("application_policy_id", "managed_data_id")}
        self.installed["checkout_sha256"] = self.history["checkout_sha256"]
        self.contract = root / "runner-contract.json"
        self.contract.write_text(json.dumps(self.installed))
        self.contract.chmod(0o600)
        self.sdk = MagicMock()
        self.clients = {name: MagicMock() for name in ("ec2", "ssm", "s3", "cloudformation")}
        self.sdk.client.side_effect = self.clients.__getitem__
        self.table = self.sdk.resource.return_value.Table.return_value
        self.table.get_item.side_effect = lambda Key, ConsistentRead: (
            {"Item": deepcopy(self.row)} if ConsistentRead else {}
        )
        self.table.update_item.side_effect = self.update
        self.events = []
        self.commands = []
        self.objects = {}
        self.stacks = {k: {"StackStatus": "CREATE_COMPLETE"} for k in ("bootstrap", "new-data", "policy")}
        self.stacks["new-data"]["StackStatus"] = "CREATE_IN_PROGRESS"
        if repaired:
            patch.setattr(app.cleanup, "describe", lambda cf, sid: self.stacks[sid])
            patch.setattr(app.cleanup, "verify_stack", MagicMock())
            for name in ("verify_record", "verify_replacement", "check_parent"):
                patch.setattr(app.repair, name, MagicMock())
        patch.setattr(app, "verify_cloud_timer", lambda c, sdk: self.events.append("timer-read"))
        patch.setattr(app, "verify_history", self.history_read)
        patch.setattr(app.transport, "runner", self.online)
        patch.setattr(
            app.transport,
            "document",
            lambda *args: (self.history["document_name"], self.history["document_sha256"]),
        )
        self.clients["ec2"].describe_instances.side_effect = lambda **kw: {
            "Reservations": [
                {
                    "Instances": [
                        {
                            "RootDeviceName": "/dev/xvda",
                            "BlockDeviceMappings": [{"DeviceName": "/dev/xvda", "Ebs": self.disk}],
                        }
                    ]
                }
            ]
        }
        self.clients["ssm"].get_paginator.return_value.paginate.side_effect = lambda **kw: [
            {"Commands": self.commands}
        ]
        self.clients["s3"].get_object.side_effect = self.get_object
        self.version = "before"
        self.clients["s3"].head_object.side_effect = lambda **kw: {"VersionId": self.version}
        self.fault = None
        self.response_code = None
        self.calls = []
        self.controller = app.ApplicationSteps(self.sdk, c, root, "fake")
        self.controller.cli = self.cli

    def update(self, **args):
        cond = args["ConditionExpression"]
        vals = args["ExpressionAttributeValues"]
        names = args["ExpressionAttributeNames"]
        assert args["Key"] == {"session_id": self.c["session"]}
        for n, k in names.items():
            if n.startswith("#gen"):
                assert n + "=:gen" + n[4:] in cond and vals[":gen" + n[4:]] == self.row[k]
        if app.fresh(self.c):
            for field in app.FRESH_ABSENT:
                assert "attribute_not_exists(" + field + ")" in cond and field not in self.row
        assert self.row.get(app.JOURNAL) == vals.get(":prior")
        if "attribute_not_exists(runner_dispatch)" in cond:
            assert "runner_dispatch" not in self.row
        if self.fault == "cas":
            raise RuntimeError("condition failed")
        if app.JOURNAL not in self.row:
            assert "attribute_not_exists(application_intent)" in cond
            assert "application_intent=:yes, runner_provisioned=:yes, #sha=:sha" in args["UpdateExpression"]
            self.row.update(application_intent=True, runner_provisioned=True, checkout_sha256=vals[":sha"])
            self.events.append("initial-cas")
        self.row[app.JOURNAL] = deepcopy(vals[":new"])

    def history_read(self, *args):
        assert not self.commands and not self.objects
        self.events.append("two-command-history")
        return deepcopy(self.history)

    def online(self, *args):
        self.events.append("ssm-online")
        return dict(RunnerInstanceId=self.fence["instance_id"], VpcId="vpc-owned")

    def get_object(self, **loc):
        assert loc["ExpectedBucketOwner"] == self.c["account"] and loc["Bucket"] == self.c["bucket"]
        if "VersionId" in loc:
            raw = self.objects[loc["VersionId"]]
            return dict(Body=BytesIO(raw), VersionId=loc["VersionId"], ContentLength=len(raw))
        assert loc["Key"] == f"runs/{self.c['session']}/application/outputs.json"
        doc = dict(
            foundation_stack_id=self.c["stack_id"],
            session_id=self.c["session"],
            approval_id=self.c["approval"],
            vpc_id="vpc-foreign" if self.fault == "foreign outputs" else "vpc-owned",
            cluster_name="kyobo-" + self.c["session"],
            db_name="raffle_db",
        )
        raw = json.dumps(doc).encode()
        return dict(
            Body=BytesIO(raw), VersionId=self.version, ContentLength=len(raw), ServerSideEncryption="AES256"
        )

    def witness(self, action, digest, token, phase):
        return dict(
            action=action,
            request_sha256=digest,
            attempt_token=token,
            phase=phase,
            runner_id=self.fence["instance_id"],
            foundation_id=self.c["stack_id"],
            bootstrap_id=self.c["bootstrap_id"],
            managed_data_id=self.c["managed_data_id"],
            checkout_sha256=self.installed["checkout_sha256"],
        )

    def cli(self, verb, *args, expected_request_sha256=None):
        assert self.row["runner_provisioned"] and self.row["application_intent"]
        if verb == "cancel-staging":
            token = args[2]
            assert args[1] == "--attempt-token" and not self.commands
            self.row["runner_attempt_" + token] = self.witness(
                args[0], expected_request_sha256, token, "not-sent"
            )
            raise app.DispatchNotSent("staging_revoked")
        if verb == "run":
            action = args[0]
            assert args[2] == "--attempt-token"
            token = args[3]
            assert token == self.row[app.JOURNAL]["stages"][action]["attempt_token"]
            assert args[1] == "--async" and self.row[app.JOURNAL]["stages"][action]["phase"] == "dispatching"
            assert self.stacks[self.c["managed_data_id"]]["StackStatus"] in (
                "CREATE_IN_PROGRESS",
                "CREATE_COMPLETE",
            )
            self.calls.append(action)
            self.events.append(action)
            if self.fault in ("local_prelaunch", "staging_revoked"):
                if self.fault == "staging_revoked":
                    self.row["runner_attempt_" + token] = self.witness(
                        action, expected_request_sha256, token, "not-sent"
                    )
                raise app.DispatchNotSent(self.fault)
            if self.fault == "unsent":
                raise RuntimeError("transport run failed before reply")
            options = {}
            if action == "app-apply":
                assert args[4:] == ("--plan-sha256", PLAN)
                options["plan_sha256"] = PLAN
            raw = json.dumps(
                app.request(self.installed, action, **options), sort_keys=True, separators=(",", ":")
            ).encode()
            assert expected_request_sha256 == app.sha(raw)
            version = f"request-{len(self.commands) + 1}"
            self.objects[version] = raw
            cid = str(UUID(int=len(self.commands) + 1))
            cmd = dict(
                CommandId=cid,
                InstanceIds=[self.history["runner_id"]],
                DocumentName=self.history["document_name"],
                Comment="rd-dispatch-" + token,
                DocumentVersion="1",
                Parameters=dict(Kind=["request"], Version=[version], Digest=[app.sha(raw)]),
            )
            self.commands.append(cmd)
            witness = self.witness(action, app.sha(raw), token, "sending")
            self.row["runner_attempt_" + token] = witness
            if self.fault == "lost":
                self.row["runner_dispatch"] = dict(
                    action=action, phase="sending", digest=app.sha(raw), token="rd-dispatch-" + token
                )
                raise RuntimeError("lost send reply")
            witness.update(phase="sent", command_id=cid)
            return dict(command_id=cid, runner_id=self.history["runner_id"], status="submitted")
        cid = args[1]
        cmd = next(x for x in self.commands if x["CommandId"] == cid)
        action = json.loads(self.objects[cmd["Parameters"]["Version"][0]])["action"]
        if verb == "reconcile-dispatch":
            lease = self.row.pop("runner_dispatch")
            assert lease["action"] == action
            self.row["runner_attempt_" + lease["token"].removeprefix("rd-dispatch-")].update(
                phase="sent", command_id=cid
            )
            self.events.append("reconcile")
            return dict(command_id=cid, runner_id=self.history["runner_id"], status="dispatch-reconciled")
        assert verb == "status"
        if action == "app-deploy" and self.fault != "stale outputs":
            self.version = "deploy-v1"
        result = dict(command_id=cid, action=action, runner_id=self.history["runner_id"], status="Success")
        if action == "app-plan":
            result["plan_sha256"] = PLAN
        if self.fault == "failed":
            result.update(
                status="Failed",
                exit_code=7,
                StandardErrorContent="private debug body",
                error_code="secret raw payload",
            )
        return result


@pytest.fixture
def op(tmp_path, monkeypatch):
    return Operator(tmp_path, monkeypatch)


def test_first_cas_precedes_every_send_and_resume_is_read_only(op):
    contract_before = op.contract.read_bytes()
    summary = op.controller.run()
    assert (
        op.events.index("two-command-history") < op.events.index("initial-cas") < op.events.index("app-prepare")
    )
    assert op.calls == list(app.STEPS)
    assert len(set(summary["commands"].values())) == 4
    assert summary["outputs_version"] == "deploy-v1" and summary["plan_sha256"] == PLAN
    projection = {
        k: op.installed[k]
        for k in (
            "session",
            "approval",
            "stack_id",
            "start_epoch",
            "usdkrw",
            "bucket",
            "account",
            "run_id",
            "checkout_sha256",
        )
    }
    assert summary["installed_contract_sha256"] == app.sha(json.dumps(projection, sort_keys=True).encode())
    assert "managed_data_id" not in projection and contract_before == op.contract.read_bytes()
    assert op.controller.run() == summary and op.calls == list(app.STEPS)
    assert op.events.count("two-command-history") == 1
    for path in op.controller.local.iterdir():
        assert path.stat().st_mode & 0o777 == 0o600
        doc = json.loads(path.read_text())
        assert doc["status"] in ("completed", "Success")


@pytest.mark.parametrize("fault", ["lost", "unsent"])
def test_ambiguous_send_rejoins_or_stops_without_replay(op, fault):
    op.fault = fault
    with pytest.raises(RuntimeError):
        op.controller.run()
    assert json.loads((op.controller.local / "app-prepare.json").read_text())["phase"] == "dispatching"
    op.fault = None
    if fault == "lost":
        op.controller.run()
        assert op.events.count("reconcile") == 1 and op.calls == list(app.STEPS)
    else:
        with pytest.raises(RuntimeError, match="ambiguous"):
            op.controller.run()
        assert op.calls == ["app-prepare"]


@pytest.mark.parametrize("fault", ["duplicate", "target", "version", "comment"])
def test_no_adoption_of_ambiguous_or_changed_requests(op, fault):
    op.fault = "lost"
    with pytest.raises(RuntimeError):
        op.controller.run()
    cmd = op.commands[0]
    if fault == "duplicate":
        op.commands.append(dict(cmd, CommandId=str(UUID(int=42))))
    elif fault == "target":
        cmd["InstanceIds"] = ["another-runner"]
    elif fault == "comment":
        cmd["Comment"] = "rd-dispatch-" + "0" * 32
    else:
        op.objects[cmd["Parameters"]["Version"][0]] = b"{}"
    with pytest.raises((RuntimeError, ValueError)):
        op.controller.run()
    assert op.calls == ["app-prepare"]


@pytest.mark.parametrize(
    "fault",
    [
        "unbound",
        "replacing bootstrap",
        "data rollback",
        "stopped",
        "root",
        "evidence",
        "cas",
        "changed contract",
    ],
)
def test_reject_before_first_send(op, fault):
    if fault == "unbound":
        op.row["managed_data_repair"]["phase"] = "dispatch"
    elif fault == "replacing bootstrap":
        op.stacks["bootstrap"]["StackStatus"] = "CREATE_IN_PROGRESS"
    elif fault == "data rollback":
        op.stacks["new-data"]["StackStatus"] = "ROLLBACK_IN_PROGRESS"
    elif fault == "stopped":
        op.fence["phase"] = "stopped"
    elif fault == "root":
        op.disk["VolumeId"] = "foreign"
    elif fault == "evidence":
        op.row["managed_data_repair"]["post_probe_evidence"]["probe_sha256"] = "e" * 64
    elif fault == "changed contract":
        op.controller.installed["managed_data_id"] = "new-data"
    else:
        op.fault = "cas"
    with pytest.raises((RuntimeError, ValueError)):
        op.controller.run()
    assert op.calls == [] and "application_intent" not in op.row and "initial-cas" not in op.events


def test_existing_only_admission_and_durable_safe_failure(op):
    with pytest.raises(RuntimeError, match="absent"):
        op.controller.admission(op.row, existing_only=True)
    op.fault = "failed"
    with pytest.raises(RuntimeError, match="app-prepare Failed.*exit 7"):
        op.controller.run()
    terminal = op.row[app.JOURNAL]["stages"]["app-prepare"]
    assert "StandardErrorContent" not in terminal and "error_code" not in terminal
    terminal["exit_code"] = Decimal(7)  # Native DynamoDB resource representation on restart.
    with pytest.raises(RuntimeError, match="exit 7"):
        op.controller.run()
    assert op.calls == ["app-prepare"] and not (op.controller.local / "completed.json").exists()


@pytest.mark.parametrize("fault", ["stale outputs", "foreign outputs"])
def test_deploy_requires_new_owned_output_version(op, fault):
    op.fault = fault
    with pytest.raises(RuntimeError, match="outputs|output binding"):
        op.controller.run()
    with pytest.raises(RuntimeError):
        op.controller.run()
    assert op.calls == list(app.STEPS) and not (op.controller.local / "completed.json").exists()


@pytest.mark.parametrize(
    ("reason", "concurrent_cancel"),
    [
        ("local_prelaunch", False),
        ("local_prelaunch", True),
        ("staging_revoked", False),
    ],
)
def test_new_token_only_on_explicit_rerun_after_positive_unsent(op, reason, concurrent_cancel):
    op.fault = reason
    with pytest.raises(RuntimeError, match="was not sent"):
        op.controller.run()
    prior = op.row[app.JOURNAL]["stages"]["app-prepare"]
    assert prior["phase"] == "not_sent" and prior["reason"] == reason and not op.commands
    assert op.calls == ["app-prepare"]
    if concurrent_cancel:
        token = prior["attempt_token"]
        op.row["runner_attempt_" + token] = op.witness(
            "app-prepare", prior["request_sha256"], token, "not-sent"
        )
    op.fault = None
    assert op.controller.run()["status"] == "completed"
    saved = op.row[app.JOURNAL]["stages"]["app-prepare"]
    assert saved["prior_attempts"] == [dict(token=prior["attempt_token"], reason=reason)]
    assert saved["attempt_token"] != prior["attempt_token"]


@pytest.mark.parametrize(
    "phase,foreign", [("staging", False), ("sending", False), ("sent", False), ("not-sent", True)]
)
def test_prelaunch_retry_rejects_conflicting_transport_witness(op, phase, foreign):
    op.fault = "local_prelaunch"
    with pytest.raises(RuntimeError, match="was not sent"):
        op.controller.run()
    prior = op.row[app.JOURNAL]["stages"]["app-prepare"]
    token = prior["attempt_token"]
    record = op.witness("app-prepare", prior["request_sha256"], token, phase)
    if phase == "sent":
        record["command_id"] = str(UUID(int=17))
    if foreign:
        record["managed_data_id"] = "different-generation"
    op.row["runner_attempt_" + token] = record
    op.fault = None
    with pytest.raises(RuntimeError, match="prelaunch failure|foreign binding"):
        op.controller.run()
    assert op.calls == ["app-prepare"] and not op.commands
    assert op.row[app.JOURNAL]["stages"]["app-prepare"] == prior


def test_three_unsent_attempts_exhaust_manual_retry_budget(op):
    op.fault = "local_prelaunch"
    for _ in range(3):
        with pytest.raises(RuntimeError, match="not sent"):
            op.controller.run()
    with pytest.raises(RuntimeError, match="exhausted"):
        op.controller.run()
    assert len(op.calls) == 3 and not op.commands


def test_cancellation_exits_before_replacement_and_rejoins_durable_witness(op):
    op.fault = "unsent"
    with pytest.raises(RuntimeError, match="before reply"):
        op.controller.run()
    entry = deepcopy(op.row[app.JOURNAL]["stages"]["app-prepare"])
    b = op.controller.admission(op.row, existing_only=True)
    cancelled = op.controller.stage(b, "app-prepare", cancel_staging=True)
    assert cancelled["reason"] == "staging_revoked" and len(op.calls) == 1
    # Crash between transport's cancellation and the operator CAS.
    op.row[app.JOURNAL]["stages"]["app-prepare"] = entry
    with pytest.raises(RuntimeError, match="staging was revoked"):
        op.controller.run()
    assert len(op.calls) == 1
    op.fault = None
    assert op.controller.run()["status"] == "completed"


def test_cannot_cancel_a_command_already_sent(op):
    op.fault = "lost"
    with pytest.raises(RuntimeError, match="lost send"):
        op.controller.run()
    b = op.controller.admission(op.row, existing_only=True)
    with pytest.raises(RuntimeError, match="already visible"):
        op.controller.stage(b, "app-prepare", cancel_staging=True)
    assert len(op.calls) == 1 and op.row[app.JOURNAL]["stages"]["app-prepare"]["phase"] == "dispatching"


@pytest.mark.parametrize(
    "failure",
    [
        "valid",
        "false status",
        "wrong token",
        "wrong action",
        "wrong digest",
        "wrong node",
        "missing witness",
        "wrong foundation",
        "promoted",
        "conflicting command",
        "active reservation",
        "different exit",
        "stderr only",
    ],
)
def test_shared_cli_requires_exact_positive_receipt_and_native_witness(op, monkeypatch, failure):
    token = "1" * 32
    action = "app-prepare"
    digest = app.request_digest(op.installed, action, {})
    marker = dict(
        status="not-sent",
        action=action,
        request_sha256=digest,
        runner_id=op.history["runner_id"],
        attempt_token=token,
    )
    record = op.witness(action, digest, token, "not-sent")
    op.row["runner_attempt_" + token] = record
    changes = {
        "false status": "status",
        "wrong token": "attempt_token",
        "wrong action": "action",
        "wrong digest": "request_sha256",
        "wrong node": "runner_id",
    }
    if failure in changes:
        marker[changes[failure]] = "changed"
    if failure == "missing witness":
        del op.row["runner_attempt_" + token]
    if failure == "wrong foundation":
        record["foundation_id"] = "foreign"
    if failure == "promoted":
        record["phase"] = "sending"
    if failure == "conflicting command":
        record["command_id"] = str(UUID(int=17))
    if failure == "active reservation":
        op.row["runner_dispatch"] = {"token": "rd-dispatch-" + token, "phase": "sending"}
    proc = MagicMock(returncode=1 if failure == "different exit" else 75)
    payload = json.dumps(marker)
    proc.communicate.return_value = ("", payload) if failure == "stderr only" else (payload, "")
    monkeypatch.setattr(app.subprocess, "Popen", lambda *args, **kwargs: proc)

    def call():
        return app.ApplicationSteps.cli(
            op.controller, "run", action, "--async", "--attempt-token", token, expected_request_sha256=digest
        )

    if failure == "valid":
        with pytest.raises(app.DispatchNotSent) as error:
            call()
        assert error.value.code == "staging_revoked"
    else:
        with pytest.raises(RuntimeError) as error:
            call()
        assert not isinstance(error.value, app.DispatchNotSent)


def test_process_creation_failure_only_counts_for_fresh_run(op, monkeypatch):
    # Exercise the real POSIX exec failure without starting a child or contacting AWS.
    monkeypatch.setattr(sys, "executable", str(op.root / "missing-python"))

    def call(verb):
        return app.ApplicationSteps.cli(
            op.controller,
            verb,
            "app-prepare",
            "--attempt-token",
            "a" * 32,
            expected_request_sha256=app.request_digest(op.installed, "app-prepare", {}),
        )

    with pytest.raises(app.DispatchNotSent) as caught:
        call("run")
    assert caught.value.code == "local_prelaunch"
    with pytest.raises(FileNotFoundError):
        call("cancel-staging")


def source_archive(projected, template, head):
    data = BytesIO()
    path = "tree/platform/recovery-drill/bootstrap/transport.yaml"
    members = {
        path: template,
        "head": head,
        "contract.json": json.dumps(projected, sort_keys=True).encode(),
        "index": b"",
        "objects.pack": b"",
    }
    with tarfile.open(fileobj=data, mode="w:gz") as archive:
        for name, content in members.items():
            info = tarfile.TarInfo(name)
            info.size = len(content)
            archive.addfile(info, BytesIO(content))
    return data.getvalue()


class FreshOperator(Operator):
    """Real history/stack/registry validators with private files and in-memory AWS service responses."""

    def __init__(self, root, patch, campaign=app.FRESH_CAMPAIGN):
        r2 = campaign == app.transport.R2_CAMPAIGN
        if r2:
            patch.setattr(time, "time", lambda: app.transport.R2_START_EPOCH + 15)
        super().__init__(root, patch, repaired=False)
        self.sdk.region_name = app.REGION
        c = self.c
        c.update(
            session=campaign[0],
            run_id=campaign[1],
            approval="SS0-20261130-example-r2" if r2 else app.transport.R1_APPROVAL,
            bundle_sha256="6" * 64,
            initial_bundle_sha256="6" * 64,
            fresh_data_sha256=app.sha(app.fresh_template()),
        )
        if r2:
            from control import R1_CONTROL, R1_RECEIPT_SHA
            c["account"] = self.row["account"] = "000000000000"
            c.update(
                predecessor_control_id=R1_CONTROL,
                predecessor_receipt_sha256=R1_RECEIPT_SHA,
                predecessor_receipt=str(root / "archived-first.json"),
                retained_receipt=str(root / "archived-retained.json"),
                initial_timer_sha256="7" * 64,
            )
        for key, name in (
            ("stack_id", "foundation"),
            ("control_id", "control"),
            ("timer_id", "timer"),
            ("bootstrap_id", "bootstrap"),
            ("managed_data_id", "managed-data"),
            ("application_policy_id", "app-iam"),
        ):
            c[key] = (
                f"arn:aws:cloudformation:{app.REGION}:{c['account']}:stack/drill-{name}-{c['session']}/{UUID(int=30)}"
            )
        node = "i-22223333444455556" if r2 else "i-11112222333344445"
        self.fence["instance_id"] = node  # Used only by the simulated transport.
        self.history = dict(
            runner_id=node, document_name="drill-bootstrap-" + c["session"], document_sha256="9" * 64
        )
        template = app.transport.TEMPLATE.read_bytes()
        head = (b"2" if r2 else b"1") * 40
        path = b"platform/recovery-drill/bootstrap/transport.yaml"
        c["checkout_sha256"] = app.sha(head + path + b"\0-" + hashlib.sha256(template).digest() + b"\0")
        self.contract.unlink()
        app.prepare_fresh_proof(c, root, c["checkout_sha256"])
        self.installed = app.read_runner_contract(self.contract)
        self.controller = app.ApplicationSteps(self.sdk, c, root, "fake")
        self.controller.cli = self.cli

        self.configure_stacks(node, template)
        self.configure_runner(patch, node)
        self.configure_history(node, template, head, first_command_id=201 if r2 else 101)

    def configure_stacks(self, node, template):
        c = self.c
        row = self.row
        for k in app.REPAIR_FIELDS:
            del row[k]
        cleanup_name = "drill-cleanup-" + c["session"]
        row.update(
            session_id=c["session"],
            approval=c["approval"],
            foundation_id=c["stack_id"],
            bootstrap_id=c["bootstrap_id"],
            managed_data_id=c["managed_data_id"],
            application_policy_id=c["application_policy_id"],
            bundle_sha256="6" * 64,
            scheduler_smoke=cleanup_name + ":" + str(UUID(int=60)),
            cleanup_smoke=cleanup_name + ":" + str(UUID(int=61)),
        )
        self.clients.update({k: MagicMock() for k in ("codebuild", "iam", "cloudtrail")})
        cf = self.clients["cloudformation"]
        self.stacks = {}
        out = self.out = dict(
            RunnerInstanceId=node,
            RunnerRoleName="runner",
            VpcId="vpc-owned",
            FoundationStackId=c["stack_id"],
            RunnerRoleArn=f"arn:aws:iam::{c['account']}:role/runner",
            KmsKeyArn="owned-key",
            WorkloadSubnetAId="subnet-a",
            WorkloadSubnetBId="subnet-b",
            MskSubnetCId="subnet-c",
            RunnerSecurityGroupId="sg-owned",
        )
        self.templates = {}
        base = dict(SessionId=c["session"], ApprovalId=c["approval"], ExpectedAccountId=c["account"])
        for component, field, params in (
            ("control", "control_id", {}),
            ("foundation", "stack_id", {}),
            ("bootstrap", "bootstrap_id", app.transport.parameters(c, out)),
            (
                "managed-data",
                "managed_data_id",
                dict(
                    base,
                    RunId=c["run_id"],
                    **{k: v for k, v in out.items() if k not in ("RunnerInstanceId", "RunnerRoleName")},
                ),
            ),
            ("application-iam", "application_policy_id", {}),
        ):
            sid = c[field]
            self.stacks[sid] = dict(
                StackId=sid,
                StackName=sid.split("/")[-2],
                StackStatus="CREATE_COMPLETE",
                Parameters=[dict(ParameterKey=k, ParameterValue=v) for k, v in params.items()],
                Tags=[dict(Key=k, Value=v) for k, v in app.transport.owned_tags(c, component).items()],
            )
        self.stacks[c["stack_id"]]["Outputs"] = [dict(OutputKey=k, OutputValue=v) for k, v in out.items()]
        policy = app.iam.resources(c["account"], c["session"], c["approval"], c["bucket"])
        for field, body in (
            ("bootstrap", template.decode()),
            ("managed_data", app.fresh_template().decode("utf-8")),
            ("application_policy", json.dumps(policy, sort_keys=True) + "\n"),
        ):
            row[field + "_template_sha256"] = app.sha(body.encode())
            self.templates[c[field + "_id"]] = policy if field == "application_policy" else body
        cf.describe_stacks.side_effect = lambda StackName: {"Stacks": [self.stacks[StackName]]}
        cf.get_template.side_effect = lambda StackName, TemplateStage: {
            "TemplateBody": self.templates[StackName]
        }
        physical = {
            "StateBucket": ("AWS::S3::Bucket", c["bucket"]),
            "Registry": ("AWS::DynamoDB::Table", "drill-control-" + c["session"]),
            "RunnerInstance": ("AWS::EC2::Instance", node),
            "RunnerRole": ("AWS::IAM::Role", out["RunnerRoleName"]),
            "CleanupRole": ("AWS::IAM::Role", "cleanup-role"),
        }
        cf.describe_stack_resource.side_effect = lambda StackName, LogicalResourceId: {
            "StackResourceDetail": dict(
                StackId=StackName,
                LogicalResourceId=LogicalResourceId,
                ResourceType=physical[LogicalResourceId][0],
                PhysicalResourceId=physical[LogicalResourceId][1],
            )
        }

    def configure_runner(self, patch, node):
        c, row, out = self.c, self.row, self.out
        cleanup_name = "drill-cleanup-" + c["session"]
        project = dict(
            serviceRole=f"arn:aws:iam::{c['account']}:role/cleanup-role",
            source=dict(location=c["bucket"] + "/control/cleanup.zip"),
        )
        patch.setattr(app.schedule_probe, "identity", lambda *args: "timer-role")
        patch.setattr(app.schedule_probe, "project_and_timer", lambda *args: project)
        self.builds = [
            dict(
                project,
                id=bid,
                projectName=cleanup_name,
                sourceVersion=c["bundle_version"],
                buildStatus="SUCCEEDED",
            )
            for bid in (row["cleanup_smoke"], row["scheduler_smoke"])
        ]
        self.clients["codebuild"].batch_get_builds.return_value = {"builds": self.builds}
        self.machine = dict(
            instance_id=node,
            root_volume_id="vol-11111111111111111",
            instance_profile_id="AIPATEST",
            instance_profile_arn=f"arn:aws:iam::{c['account']}:instance-profile/drill-profile",
        )
        self.profile = dict(
            Arn=self.machine["instance_profile_arn"],
            InstanceProfileId=self.machine["instance_profile_id"],
            Roles=[dict(Arn=out["RunnerRoleArn"])],
        )
        self.clients["iam"].get_instance_profile.return_value = {"InstanceProfile": self.profile}
        patch.setattr(app.runner_fence, "machine", lambda *args: (out, self.machine.copy(), "running"))
        patch.setattr(app.transport, "ssm_online", lambda sdk, observed: observed == node)
        self.attachments = [
            dict(PolicyArn=f"arn:aws:iam::{c['account']}:policy/drill-{c['session']}-{label}")
            for label in ("Application", "Identity", "Control")
        ]
        self.clients["iam"].get_paginator.return_value.paginate.return_value = [
            {"AttachedPolicies": self.attachments}
        ]

    def configure_history(self, node, template, head, *, first_command_id):
        c, row = self.c, self.row
        self.projected = {k: self.installed[k] for k in (*app.evidence.INSTALLED, "managed_data_id")}
        bundle = source_archive(self.projected, template, head)
        probe = json.dumps(app.request(self.installed, "probe"), sort_keys=True, separators=(",", ":")).encode()
        s3 = self.clients["s3"]
        s3.get_bucket_versioning.return_value = {"Status": "Enabled"}
        s3.get_public_access_block.return_value = {
            "PublicAccessBlockConfiguration": dict.fromkeys(
                ("BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"), True
            )
        }
        self.bootstrap_objects = {}
        self.bootstrap_commands, self.invocations, self.trail = [], {}, []
        self.versions = {}
        for i, (kind, raw) in enumerate((("bundle", bundle), ("request", probe))):
            filename, action = app.BOOTSTRAP_RECEIPTS[kind]
            digest, version, cid = app.sha(raw), kind + "-v1", str(UUID(int=first_command_id + i))
            self.versions[kind] = version
            key = f"runs/{c['session']}/bootstrap/{kind}/{digest}." + ("tgz" if i == 0 else "json")
            self.bootstrap_objects[version] = (key, raw)
            row["fresh_" + action + "_command_id"] = cid
            when = datetime.fromtimestamp(c["start_epoch"] + 1 + 3 * i, timezone.utc)
            ident = dict(CommandId=cid, DocumentName=self.history["document_name"], DocumentVersion="1")
            self.bootstrap_commands.append(
                dict(
                    ident,
                    InstanceIds=[node],
                    MaxErrors="0",
                    MaxConcurrency="1",
                    TargetCount=1,
                    CompletedCount=1,
                    ErrorCount=0,
                    DeliveryTimedOutCount=0,
                    TimeoutSeconds=60,
                    Status="Success",
                    StatusDetails="Success",
                    RequestedDateTime=when,
                    Parameters=dict(Kind=[kind], Version=[version], Digest=[digest]),
                )
            )
            result = dict(runner_id=node, checkout_sha256=c["checkout_sha256"])
            output = (
                dict(result, status="provisioned")
                if i == 0
                else dict(result, status="completed", action="probe")
            )
            self.invocations[cid] = dict(
                ident,
                InstanceId=node,
                Status="Success",
                StatusDetails="Success",
                PluginName="recovery",
                ResponseCode=0,
                ExecutionStartDateTime=when.isoformat(),
                ExecutionEndDateTime=(when + timedelta(seconds=1)).isoformat(),
                StandardOutputContent=json.dumps(output),
            )
            self.trail.append(
                dict(
                    eventSource="ssm.amazonaws.com",
                    recipientAccountId=c["account"],
                    awsRegion=app.REGION,
                    responseElements=dict(command=dict(commandId=cid)),
                    requestParameters=dict(
                        instanceIds=[node],
                        documentName=ident["DocumentName"],
                        documentVersion="1",
                        documentHashType="Sha256",
                        documentHash=self.history["document_sha256"],
                    ),
                )
            )
            app.persist(self.root / filename, dict(result, command_id=cid, status="Success", action=action))

        def get_object(**kw):
            if kw.get("VersionId") not in self.bootstrap_objects:
                return self.get_object(**kw)
            key, raw = self.bootstrap_objects[kw["VersionId"]]
            assert (
                kw["Key"] == key and kw["ExpectedBucketOwner"] == c["account"] and kw["Bucket"] == c["bucket"]
            )
            return dict(
                VersionId=kw["VersionId"],
                ContentLength=len(raw),
                Body=BytesIO(raw),
                ServerSideEncryption="AES256",
            )

        s3.get_object.side_effect = get_object
        ssm = self.clients["ssm"]
        ssm.list_commands.side_effect = lambda CommandId: {
            "Commands": [cmd for cmd in self.bootstrap_commands if cmd["CommandId"] == CommandId]
        }
        ssm.get_command_invocation.side_effect = lambda CommandId, InstanceId: self.invocations[CommandId]

        def paginate(method):
            page = {
                "list_commands": ("Commands", self.bootstrap_commands + self.commands),
                "list_command_invocations": ("CommandInvocations", list(self.invocations.values())),
                "describe_sessions": ("Sessions", []),
            }[method]
            client = MagicMock()
            client.paginate.return_value = [dict([page])]
            return client

        ssm.get_paginator.side_effect = paginate
        self.clients["cloudtrail"].get_paginator.return_value.paginate.side_effect = lambda **kw: [
            {"Events": [dict(CloudTrailEvent=json.dumps(v)) for v in self.trail]}
        ]


@pytest.fixture(params=[app.FRESH_CAMPAIGN, app.transport.R2_CAMPAIGN], ids=["r1", "r2"])
def fresh_op(tmp_path, monkeypatch, request):
    return FreshOperator(tmp_path, monkeypatch, request.param)


def test_r2_cli_routes_by_operation_without_predecessor_files(tmp_path, monkeypatch):
    import operator_image

    op = FreshOperator(tmp_path, monkeypatch, app.transport.R2_CAMPAIGN)
    for key in ("predecessor_receipt", "retained_receipt"):
        assert not Path(op.c[key]).exists()
        assert key not in op.installed and key not in op.projected
    assert set(op.projected) == {*app.evidence.INSTALLED, "managed_data_id"}
    assert app.transport.installed_contract(op.installed, {
        key: {"S": op.row[key]} for key in ("run_id", "foundation_id", "managed_data_id")
    }) == op.projected

    # Stop at SDK construction, after the real file reader and before any service call.
    sdk = MagicMock(side_effect=AssertionError("validated input reached SDK"))
    monkeypatch.setattr(app.boto3, "Session", sdk)
    monkeypatch.setattr(app.os, "umask", lambda mask: None)
    monkeypatch.setenv("AWS_IGNORE_CONFIGURED_ENDPOINT_URLS", "true")
    path = tmp_path / "input.json"

    def transport_cli(*args):
        return app.transport.main(app.transport.parser().parse_args([*args, "--contract", str(path)]))

    for cli, operator_input in (
        (lambda: transport_cli("prepare"), True),
        (lambda: transport_cli("provision"), False),
        (lambda: transport_cli("run", "probe"), False),
        (lambda: operator_image.main(["--contract", str(path), "--profile", "recovery-example"]), False),
    ):
        good, wrong = (op.c, op.installed) if operator_input else (op.installed, op.c)
        app.persist(path, wrong)
        sdk.reset_mock()
        with pytest.raises(ValueError, match="operator source|mixed R2 runner"):
            cli()
        sdk.assert_not_called()
        app.persist(path, good)
        with pytest.raises(AssertionError, match="validated input reached SDK"):
            cli()
        sdk.assert_called_once()

    launch = MagicMock(side_effect=AssertionError("validated contract reached dispatch"))
    monkeypatch.setattr(app.subprocess, "Popen", launch)
    with pytest.raises(AssertionError, match="validated contract reached dispatch"):
        app.ApplicationSteps.cli(op.controller, "status", "--command-id", op.row["fresh_probe_command_id"])
    launch.assert_called_once()
    app.persist(op.contract, op.c)
    with pytest.raises(ValueError, match="mixed R2 runner"):
        app.ApplicationSteps.cli(op.controller, "status", "--command-id", op.row["fresh_probe_command_id"])
    launch.assert_called_once()


@pytest.mark.parametrize("session", ["example-r2-261130", "example-ab-261130"])
@pytest.mark.parametrize("run", [{}, {"run_id": "pair02"}])
def test_reserved_campaign_cannot_fall_back_to_repair(session, run):
    row = {"session_id": session, **run, "runner_fence": {"instance_id": "retired"}}
    with pytest.raises(ValueError, match="reserved"):
        app.fresh({"session": session, **run})
    with pytest.raises(ValueError, match="reserved"):
        app.generation_conditions(row, {}, {}, {})
    with pytest.raises(ValueError, match="reserved"):
        app.admitted_node(row)
    assert not app.fresh({"session": session + "-copy", "run_id": "pair01"})


def test_r2_proof_requires_original_clock_new_approval_and_new_checkout(tmp_path, monkeypatch):
    op = FreshOperator(tmp_path, monkeypatch, ("example-r2-261130", "pair01"))
    assert op.installed["start_epoch"] == 1795996800
    for key, value, reason in (
        ("start_epoch", 1795996801, "original funded window"),
        ("approval", app.transport.R1_APPROVAL, "new approval"),
        ("checkout_sha256", app.R1_CHECKOUT_SHA256, "newly reviewed checkout"),
    ):
        drifted = dict(op.c, **{key: value})
        with pytest.raises(RuntimeError, match=reason):
            app.prepare_fresh_proof(drifted, tmp_path, drifted["checkout_sha256"])
    monkeypatch.setattr(time, "time", lambda: app.deadlines(1795996800)[0])
    with pytest.raises(RuntimeError, match="admission window"):
        op.controller.admission(op.controller.read())
    assert op.table.update_item.call_count == 0 and not op.calls


def test_r2_rejects_r1_proof_journal_and_stage(tmp_path, monkeypatch):
    old, current = tmp_path / "r1", tmp_path / "r2"
    for root in (old, current):
        root.mkdir(mode=0o700)
    with monkeypatch.context() as first:
        r1 = FreshOperator(old, first)
        r1.controller.run()
    r2 = FreshOperator(current, monkeypatch, ("example-r2-261130", "pair01"))
    assert r1.installed["checkout_sha256"] != r2.installed["checkout_sha256"]
    for filename, _ in app.BOOTSTRAP_RECEIPTS.values():
        receipt = app.evidence.private_json(current, filename)
        app.persist(current / filename, app.evidence.private_json(old, filename))
        with pytest.raises(RuntimeError, match="bootstrap receipt"):
            r2.controller.admission(r2.controller.read())
        app.persist(current / filename, receipt)
    r2.row[app.JOURNAL] = deepcopy(r1.row[app.JOURNAL])
    with pytest.raises(RuntimeError, match="binding|admission"):
        r2.controller.admission(r2.controller.read(), existing_only=True)
    del r2.row[app.JOURNAL]
    assert r2.table.update_item.call_count == 0
    binding = r2.controller.admission(r2.controller.read())
    assert r2.row[app.JOURNAL] == {"binding": binding, "stages": {}}
    for key, field in app.BOOTSTRAP_IDS.items():
        assert binding["history"][field] == r2.row[key] != r1.row[key]
    r2.row[app.JOURNAL]["stages"]["app-prepare"] = r1.row[app.JOURNAL]["stages"]["app-prepare"]
    with pytest.raises(RuntimeError, match="journaled action differs"):
        r2.controller.run()
    assert not r2.calls and r2.table.update_item.call_count == 1


@pytest.mark.parametrize("first", ["complete", "lost", "staging_revoked"])
def test_fresh_admission_restart_and_completed_handoff(fresh_op, first):
    op = fresh_op
    if first != "complete":
        op.fault = first
        with pytest.raises(RuntimeError, match="lost send|was not sent"):
            op.controller.run()
        op.fault = None
    done = op.controller.run()
    binding = op.row[app.JOURNAL]["binding"]
    history = binding["history"]
    assert done["mode"] == "fresh" and done["binding_sha256"] == app.binding_sha256(binding)
    assert op.events.index("initial-cas") < op.events.index("app-prepare")
    assert done["installed_contract_sha256"] == app.sha(json.dumps(op.projected, sort_keys=True).encode())
    assert history["history_sha256"] == app.binding_sha256(
        {k: v for k, v in history.items() if k != "history_sha256"}
    )
    assert history["install_command_id"] == op.row["fresh_provision_command_id"]
    assert history["probe_command_id"] == op.row["fresh_probe_command_id"]
    assert (
        history["bundle_version_id"] == op.versions["bundle"]
        and history["probe_version_id"] == op.versions["request"]
    )
    assert all(k not in op.row for k in app.FRESH_ABSENT)
    calls = op.calls.copy()
    assert op.controller.run() == done and op.calls == calls
    assert json.loads((op.controller.local / "completed.json").read_text()) == done


@pytest.mark.parametrize("field", app.FRESH_ABSENT)
def test_present_even_empty_repair_or_cleanup_marker_blocks_fresh_admission(fresh_op, field):
    fresh_op.row[field] = {}
    with pytest.raises(RuntimeError, match="markers"):
        fresh_op.controller.run()
    assert app.JOURNAL not in fresh_op.row and not fresh_op.calls


@pytest.mark.parametrize(
    "fault",
    [
        "target",
        "doc",
        "version",
        "list status",
        "install failed",
        "wrong checkout",
        "wrong probe checkout",
        "wrong provision status",
        "missing actual provision",
        "extra command",
        "cloudtrail hash",
        "cloudtrail missing",
        "stale receipt",
        "source tamper",
        "wrong bundled contract",
        "bad probe",
        "in-progress generation",
        "foreign stack",
        "wrong data parent",
        "wrong IAM template",
        "wrong data template hash",
        "missing application policy attachment",
        "cleanup role",
        "missing provision witness",
        "wrong probe witness",
        "dispatch in progress",
        "data contract differs",
        "profile role",
    ],
)
def test_fresh_admission_rejects_unsupported_evidence_before_journal(fresh_op, fault):
    op = fresh_op
    install, probe = op.bootstrap_commands
    inv = op.invocations[install["CommandId"]]
    change = {
        "target": ("InstanceIds", ["other"]),
        "doc": ("DocumentName", "other"),
        "version": ("DocumentVersion", "2"),
        "list status": ("Status", "Failed"),
    }
    if fault in change:
        k, v = change[fault]
        install[k] = v
    elif fault == "install failed":
        inv["ResponseCode"] = 1
    elif fault == "wrong probe checkout":
        result = op.invocations[probe["CommandId"]]
        output = json.loads(result["StandardOutputContent"])
        result["StandardOutputContent"] = json.dumps(dict(output, checkout_sha256="e" * 64))
    elif fault in ("wrong checkout", "wrong provision status"):
        value = json.loads(inv["StandardOutputContent"])
        value["checkout_sha256" if fault == "wrong checkout" else "status"] = "wrong"
        inv["StandardOutputContent"] = json.dumps(value)
    elif fault == "missing actual provision":
        op.bootstrap_commands.remove(install)
    elif fault == "extra command":
        op.bootstrap_commands.append(dict(install, CommandId=str(UUID(int=300))))
    elif fault == "cloudtrail hash":
        op.trail[0]["requestParameters"]["documentHash"] = "0" * 64
    elif fault == "cloudtrail missing":
        op.trail.pop()
    elif fault == "stale receipt":
        doc = json.loads((op.root / "provision.json").read_text())
        app.persist(op.root / "provision.json", dict(doc, checkout_sha256="0" * 64))
    elif fault == "wrong bundled contract":
        private = dict(op.projected, managed_data_id="another-generation")
        raw = source_archive(private, app.transport.TEMPLATE.read_bytes(), b"1" * 40)
        digest = app.sha(raw)
        install["Parameters"]["Digest"] = [digest]
        op.bootstrap_objects[op.versions["bundle"]] = (
            f"runs/{op.c['session']}/bootstrap/bundle/{digest}.tgz",
            raw,
        )
    elif fault in ("source tamper", "bad probe"):
        vid = op.versions["bundle" if fault == "source tamper" else "request"]
        op.bootstrap_objects[vid] = op.bootstrap_objects[vid][0], b"{}"
    elif fault == "in-progress generation":
        op.stacks[op.c["managed_data_id"]]["StackStatus"] = "CREATE_IN_PROGRESS"
    elif fault == "foreign stack":
        op.stacks[op.c["bootstrap_id"]]["Tags"][0]["Value"] = "another-session"
    elif fault == "wrong data parent":
        op.stacks[op.c["managed_data_id"]]["Parameters"][0]["ParameterValue"] = "another-parent"
    elif fault == "wrong IAM template":
        op.templates[op.c["application_policy_id"]] = {}
    elif fault == "wrong data template hash":
        op.row["managed_data_template_sha256"] = "0" * 64
    elif fault == "missing application policy attachment":
        op.attachments.pop()
    elif fault == "cleanup role":
        op.builds[0]["serviceRole"] = "foreign"
    elif fault == "profile role":
        op.profile["Roles"] = [dict(Arn="foreign")]
    elif fault == "missing provision witness":
        del op.row["fresh_provision_command_id"]
    elif fault == "wrong probe witness":
        op.row["fresh_probe_command_id"] = install["CommandId"]
    elif fault == "dispatch in progress":
        op.row["runner_dispatch"] = {"phase": "sending"}
    else:
        op.controller.installed.pop("managed_data_id")
    with pytest.raises((RuntimeError, ValueError)):
        op.controller.run()
    assert not op.calls and app.JOURNAL not in op.row and "application_intent" not in op.row


def test_fresh_proof_initialization_is_local_and_non_clobbering(fresh_op, monkeypatch):
    op = fresh_op
    campaign_path = op.root / "campaign.json"
    app.persist(campaign_path, {k: v for k, v in op.c.items() if k != "checkout_sha256"})
    before = op.contract.stat()
    monkeypatch.setattr(app.os, "umask", lambda mask: None)
    monkeypatch.setattr(app.boto3, "Session", lambda **kw: pytest.fail("local setup attempted to load AWS"))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "application_steps.py",
            "--receipt",
            str(campaign_path),
            "--proof-dir",
            str(op.root),
            "--prepare-proof",
            op.c["checkout_sha256"],
        ],
    )
    app.main()
    assert op.contract.stat().st_ino == before.st_ino and before.st_mode & 0o777 == 0o600
    new_c = dict(op.c, checkout_sha256="d" * 64)
    with pytest.raises(RuntimeError, match="existing private runner contract differs"):
        app.prepare_fresh_proof(new_c, op.root, new_c["checkout_sha256"])
    assert app.read_runner_contract(op.contract) == op.installed


def test_cli_admit_only_rejoins_without_dispatch(fresh_op, monkeypatch, capsys):
    op = fresh_op
    path = op.root / "campaign.json"
    app.persist(path, op.c)
    monkeypatch.setattr(app.os, "umask", lambda mask: None)
    monkeypatch.setattr(app.boto3, "Session", lambda **kw: op.sdk)
    monkeypatch.setattr(
        sys,
        "argv",
        ["application_steps.py", "--receipt", str(path), "--proof-dir", str(op.root), "--admit-only"],
    )
    for _ in range(2):
        app.main()
        assert json.loads(capsys.readouterr().out) == op.row[app.JOURNAL]["binding"]
    assert op.events.count("initial-cas") == 1 and op.row[app.JOURNAL]["stages"] == {} and not op.calls


def test_fresh_cas_rejects_racing_repair(fresh_op):
    op = fresh_op

    def racing_update(**kwargs):
        assert "attribute_not_exists(runner_fence)" in kwargs["ConditionExpression"]
        op.row["runner_fence"] = {}
        raise RuntimeError("condition failed")

    op.table.update_item.side_effect = racing_update
    with pytest.raises(RuntimeError, match="condition failed"):
        op.controller.run()
    assert not op.calls and app.JOURNAL not in op.row


def test_fresh_existing_only_rechecks_actual_provision_and_live_root(fresh_op):
    op = fresh_op
    first = op.controller.admission(op.controller.read())
    op.machine["root_volume_id"] = "vol-another-root"
    with pytest.raises(RuntimeError, match="binding|admission"):
        op.controller.admission(op.controller.read(), existing_only=True)
    op.machine["root_volume_id"] = first["root_volume_id"]
    op.invocations[first["history"]["install_command_id"]]["Status"] = "Failed"
    with pytest.raises(RuntimeError, match="bootstrap invocation differs"):
        op.controller.admission(op.controller.read(), existing_only=True)
    assert not op.calls


def test_fresh_terminal_stage_requires_accepted_transport_witness(fresh_op):
    op = fresh_op
    binding = op.controller.admission(op.controller.read())
    entry = op.controller.stage(binding, "app-prepare")
    del op.row["runner_attempt_" + entry["attempt_token"]]
    with pytest.raises(RuntimeError, match="acceptance witness"):
        op.controller.stage(binding, "app-prepare")
    assert op.calls == ["app-prepare"]


def test_managed_data_create_request_through_get_template_and_admission(fresh_op, monkeypatch):
    from types import SimpleNamespace
    from botocore.handlers import json_decode_template_body
    from coordinator.tagged_job_template import FROZEN_TEMPLATE, RENDERED_SHA256

    monkeypatch.syspath_prepend(str(app.DRILL / "managed-data"))
    import adapter

    op, c = fresh_op, fresh_op.c
    args = SimpleNamespace(
        account=c["account"],
        session_id=c["session"],
        approval_id=c["approval"],
        foundation_stack_id=c["stack_id"],
        run_id=c["run_id"],
    )
    outputs = dict(
        op.out,
        SessionId=c["session"],
        ApprovalId=c["approval"],
        AvailabilityZoneA=app.REGION + "a",
        AvailabilityZoneB=app.REGION + "b",
        AvailabilityZoneC=app.REGION + "c",
    )
    tags = app.transport.owned_tags(c, "foundation")
    monkeypatch.setattr(adapter, "stack_identity", lambda *args: (op.stacks[c["stack_id"]], tags, outputs))
    create = adapter.prepare(op.sdk, args)
    response = {"TemplateBody": create["TemplateBody"]}
    json_decode_template_body(response)
    assert isinstance(response["TemplateBody"], str)
    assert app.sha(response["TemplateBody"].encode()) == c["fresh_data_sha256"] == RENDERED_SHA256
    sid = c["managed_data_id"]
    op.templates[sid] = response["TemplateBody"]
    op.stacks[sid]["Parameters"] = create["Parameters"]
    op.stacks[sid]["Tags"] = create["Tags"]
    binding = op.controller.admission(op.controller.read())
    assert binding["registry"]["managed_data_template_sha256"] == RENDERED_SHA256

    # Matching the obsolete source in both registry and live service cannot approve a fresh stack.
    op.templates[sid] = FROZEN_TEMPLATE.read_text()
    op.row["managed_data_template_sha256"] = app.sha(FROZEN_TEMPLATE.read_bytes())
    with pytest.raises(RuntimeError, match="original template SHA mismatch"):
        op.controller.admission(op.controller.read(), existing_only=True)
    assert not op.calls
