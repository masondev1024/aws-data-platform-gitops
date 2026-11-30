#!/usr/bin/env python3
"""Admit an evidenced fresh or restored SSM runner and drive the application infrastructure actions."""

import argparse
import copy
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile
import time
from uuid import uuid4

import boto3
from botocore.exceptions import ClientError

HERE = Path(__file__).resolve().parent
DRILL = HERE.parent
sys.path[:0] = [str(DRILL), str(DRILL / "bootstrap"), str(HERE)]

import cleanup
import post_probe_evidence as evidence
import repair_bootstrap as repair
import runner_fence
import schedule_probe
from repair_after_probe import validated_evidence
from post_probe_evidence import verify_history
import transport
from application import iam
from actions import SHA, UUID, request
from budget import deadlines
from campaign import read_receipt, read_runner_contract
from coordinator.tagged_job_template import fresh_template
from control import REGION, validate_identity, verify_cloud_timer

STEPS = ("app-prepare", "app-plan", "app-apply", "app-deploy")
PENDING = {"awaiting-invocation", "Pending", "InProgress", "Delayed", "Cancelling"}
JOURNAL = "application_steps"
require = cleanup.require
MAX_ATTEMPTS = 3
FRESH_CAMPAIGN = transport.FRESH_CAMPAIGN
fresh = transport.is_fresh
R1_CHECKOUT_SHA256 = "ffa764c954adba3da71b07683b9c938c976d89d62a8842409351ccfe096acb3f"
REPAIR_FIELDS = ("bootstrap_repair", "managed_data_repair", "runner_fence")
FRESH_ABSENT = transport.FRESH_ABSENT
GENERATION_FIELDS = (
    "account",
    "approval",
    "run_id",
    "start_epoch",
    "state",
    "bundle_version",
    "foundation_id",
    "bootstrap_id",
    "managed_data_id",
    "application_policy_id",
    "children_admitted",
    "foundation_intent",
    "bootstrap_intent",
    "managed_data_intent",
    "application_policy_intent",
    "bootstrap_template_sha256",
    "managed_data_template_sha256",
)
FRESH_PINS = transport.FRESH_PINS
binding_sha256 = transport.canonical_sha
CONTRACT_FILE = "runner-contract.json"
BOOTSTRAP_RECEIPTS = {"bundle": ("provision.json", "provision"), "request": ("runner-probe.json", "probe")}
BOOTSTRAP_IDS = {
    transport.BOOTSTRAP_COMMANDS["provision"]: "install_command_id",
    transport.BOOTSTRAP_COMMANDS["probe"]: "probe_command_id",
}


def fresh_row(row):
    return fresh({"session": row["session_id"], "run_id": row.get("run_id")})


def generation_conditions(row, binding, names, values):
    """Append names/values for a native DynamoDB CAS using the admitted generation snapshot."""
    is_fresh = fresh_row(row)
    require(is_fresh == (binding.get("mode") == "fresh"), "application admission mode differs")
    if is_fresh:
        require(
            not set(FRESH_ABSENT).intersection(row)
            and binding["registry"] == {k: row[k] for k in FRESH_PINS},
            "fresh generation changed",
        )
        require(
            all(row.get(key) == binding["history"][field] for key, field in BOOTSTRAP_IDS.items()),
            "bootstrap dispatch witnesses differ from verified commands",
        )
    mode_fields = (*FRESH_PINS, *BOOTSTRAP_IDS) if is_fresh else REPAIR_FIELDS
    fields = dict.fromkeys((*GENERATION_FIELDS, *mode_fields))
    clauses = []
    for i, field in enumerate(fields):
        name, value = "#gen" + str(i), ":gen" + str(i)
        names[name], values[value] = field, row[field]
        clauses.append(name + "=" + value)
    if is_fresh:
        clauses.extend("attribute_not_exists(" + field + ")" for field in FRESH_ABSENT)
    return clauses


def admitted_node(row):
    if fresh_row(row):
        binding = row[JOURNAL]["binding"]
        require(
            binding.get("mode") == "fresh" and not set(FRESH_ABSENT).intersection(row), "missing runner binding"
        )
        return binding["history"]["runner_id"]
    require(row.get(JOURNAL, {}).get("binding", {}).get("mode") != "fresh", "application admission mode differs")
    return row["runner_fence"]["instance_id"]


class DispatchNotSent(RuntimeError):
    def __init__(self, code):
        require(code in ("local_prelaunch", "staging_revoked"), "unknown unsent disposition")
        self.code = code
        super().__init__(code)


def sha(data):
    return hashlib.sha256(data).hexdigest()


def private_dir(path):
    mode = path.lstat()
    require(
        stat.S_ISDIR(mode.st_mode) and stat.S_IMODE(mode.st_mode) == 0o700 and mode.st_uid == os.getuid(),
        "expected a private operator-owned proof directory",
    )


def persist(path, value, *, exclusive=False):
    data = (json.dumps(value, sort_keys=True) + "\n").encode()
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        pending = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
            if exclusive:
                os.link(pending, path)
            else:
                os.replace(pending, path)
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        finally:
            pending.unlink(missing_ok=True)


def request_digest(contract, action, options):
    envelope = request(contract, action, **options)
    return sha(json.dumps(envelope, sort_keys=True, separators=(",", ":")).encode())


def fresh_contract(c, checkout_sha256):
    require(fresh(c) and not set(FRESH_ABSENT).intersection(c), "expected fresh campaign receipt")
    if c["session"] == transport.R3_CAMPAIGN[0]:
        validate_identity(c)
        require(checkout_sha256 not in (R1_CHECKOUT_SHA256, "925723978bb0ed88d496af37000cede4b90ed533848d553af74de47bb190e089"),
                "R3 requires a newly reviewed checkout")
    if c["session"] == transport.R2_CAMPAIGN[0]:
        require(
            c["start_epoch"] == transport.R2_START_EPOCH and c["approval"] != transport.R1_APPROVAL,
            "R2 requires a new approval and the original funded window",
        )
        require(checkout_sha256 != R1_CHECKOUT_SHA256, "R2 requires a newly reviewed checkout")
    require(c.get("checkout_sha256", checkout_sha256) == checkout_sha256, "approved checkout mismatch")
    approved = {**c, "checkout_sha256": checkout_sha256}
    contract = {
        k: approved[k]
        for k in (
            *evidence.INSTALLED,
            "control_id",
            "timer_id",
            "bootstrap_id",
            "managed_data_id",
            "application_policy_id",
            "bundle_version",
        )
    }
    transport.contract_identity(contract)
    transport.version(contract["bundle_version"])
    for key, component in (
        ("control_id", "control"),
        ("timer_id", "timer"),
        ("bootstrap_id", "bootstrap"),
        ("managed_data_id", "managed-data"),
        ("application_policy_id", "app-iam"),
    ):
        transport.stack_arn(c, component, contract[key])
    return contract


def prepare_fresh_proof(c, proof_dir, checkout_sha256):
    """Local bootstrap handoff. An existing proof directory may only rejoin the identical contract."""
    contract = fresh_contract(c, checkout_sha256)
    root = Path(proof_dir)
    require(not root.resolve().is_relative_to(transport.ROOT), "store bootstrap evidence outside the checkout")
    root.mkdir(mode=0o700, exist_ok=True)
    private_dir(root)
    path = root / CONTRACT_FILE
    try:
        persist(path, contract, exclusive=True)
    except FileExistsError:
        require(read_runner_contract(path) == contract, "existing private runner contract differs")
    return path


def project_installed_contract(runner, row):
    """Reproduce the host contract from the operator contract and a native registry row."""
    typed = {key: {"S": row[key]} for key in ("run_id", "foundation_id", "managed_data_id")}
    return transport.installed_contract(runner, typed)


def verify_fresh_bundle(s3, loc, session, version, digest, projected):
    key = f"runs/{session}/bootstrap/bundle/{digest}.tgz"
    obj = s3.get_object(**loc, Key=key, VersionId=version)
    with obj["Body"] as stream:
        if session == transport.R3_CAMPAIGN[0]:
            from coordinator import fresh_bundle

            transport.version(version)
            require(obj["VersionId"] == version and obj["ServerSideEncryption"] == "AES256",
                    "invalid provision bundle version")
            fresh_bundle.verify(stream, obj["ContentLength"], digest, projected, transport.TEMPLATE.read_bytes())
            return
        require(
            obj["VersionId"] == version
            and obj["ServerSideEncryption"] == "AES256"
            and 0 < obj["ContentLength"] <= evidence.MAX_BUNDLE,
            "invalid provision bundle version",
        )
        raw = stream.read(obj["ContentLength"] + 1)
    require(
        len(raw) == obj["ContentLength"]
        and sha(raw) == digest
        and evidence.source_bundle(raw, projected) == transport.TEMPLATE.read_bytes(),
        "provision source differs from approved checkout or bootstrap document",
    )


def fresh_history(sdk, c, projected, root, node, name, doc_sha, *, initial):
    """Derive the roster from two private transport receipts and independently verify their AWS evidence."""
    s3, ssm = sdk.client("s3"), sdk.client("ssm")
    loc = transport.bucket(s3, c)
    roster = {}
    for kind, (filename, action) in BOOTSTRAP_RECEIPTS.items():
        local = evidence.private_json(root, filename)
        cid = local["command_id"]
        require(
            re.fullmatch(UUID, cid)
            and local
            == dict(
                command_id=cid,
                runner_id=node,
                status="Success",
                action=action,
                checkout_sha256=c["checkout_sha256"],
            ),
            "invalid bootstrap receipt " + filename,
        )
        (cmd,) = ssm.list_commands(CommandId=cid)["Commands"]
        params = cmd["Parameters"]
        require(
            cmd["CommandId"] == cid
            and cmd["InstanceIds"] == [node]
            and not cmd.get("Targets")
            and cmd["DocumentName"] == name
            and cmd["DocumentVersion"] == "1"
            and cmd["Status"] == "Success"
            and params.get("Kind") == [kind],
            "bootstrap command identity differs",
        )
        req = transport.expected_action(s3, c, params)
        require(
            req == ({"action": "provision"} if kind == "bundle" else request(c, "probe")),
            "bootstrap payload differs",
        )
        version, digest = params["Version"][0], params["Digest"][0]
        roster[kind] = dict(command_id=cid, document=name, version="1", object_version=version, sha256=digest)
        if kind == "bundle":
            verify_fresh_bundle(s3, loc, c["session"], version, digest, projected)
        if not initial:
            # Other journaled commands legitimately exist now. Recheck these immutable commands by ID.
            inv = ssm.get_command_invocation(CommandId=cid, InstanceId=node)
            require(
                inv["CommandId"] == cid
                and inv["InstanceId"] == node
                and inv["DocumentName"] == name
                and inv["DocumentVersion"] == "1"
                and inv["PluginName"] == "recovery"
                and inv["ResponseCode"] == 0
                and inv["Status"] == inv["StatusDetails"] == "Success"
                and transport.extract_output(c, req, inv, node)
                == dict(action=action, checkout_sha256=local["checkout_sha256"]),
                "journaled bootstrap invocation differs",
            )
    bundle, probe = roster["bundle"], roster["request"]
    require(bundle["command_id"] != probe["command_id"], "provision and probe need separate commands")
    if initial:
        evidence.command_history(sdk, c, node, roster, name, doc_sha, c["checkout_sha256"])
    return evidence.seal(
        dict(
            session_id=c["session"],
            run_id=c["run_id"],
            foundation_id=c["stack_id"],
            bootstrap_id=c["bootstrap_id"],
            runner_id=node,
            checkout_sha256=c["checkout_sha256"],
            document_name=name,
            document_version="1",
            document_sha256=doc_sha,
            install_command_id=bundle["command_id"],
            probe_command_id=probe["command_id"],
            bundle_version_id=bundle["object_version"],
            probe_version_id=probe["object_version"],
            bundle_sha256=bundle["sha256"],
            probe_sha256=probe["sha256"],
        ),
        "history_sha256",
    )


def fresh_component(cf, c, row, component, live):
    if component == "application_policy":
        reviewed = iam.resources(c["account"], c["session"], c["approval"], c["bucket"])
        raw = json.dumps(reviewed, sort_keys=True) + "\n"  # components.py records the render CLI stdout.
        original = cf.get_template(StackName=live["StackId"], TemplateStage="Original")["TemplateBody"]
        require(
            (json.loads(original) if isinstance(original, str) else original) == reviewed
            and not live.get("Parameters"),
            "application IAM template or parameters differ",
        )
    else:
        raw = transport.TEMPLATE.read_text() if component == "bootstrap" else fresh_template().decode("utf-8")
        if component == "managed_data":
            require(sha(raw.encode()) == c["fresh_data_sha256"], "approved fresh managed-data template differs")
        repair.original(cf, live, sha(raw.encode()))
        repair.check_parent(cf, c, row, component, live)
    require(sha(raw.encode()) == row[component + "_template_sha256"], "registered component template differs")


def generation_guard(sdk, c, row):
    cf = sdk.client("cloudformation")
    require(
        row["state"] == "armed"
        and row["session_id"] == c["session"]
        and row["account"] == c["account"]
        and row["approval"] == c["approval"]
        and row["run_id"] == c["run_id"]
        and row["start_epoch"] == c["start_epoch"]
        and row["bundle_version"] == c["bundle_version"]
        and row["foundation_id"] == c["stack_id"],
        "campaign registry identity differs",
    )
    require(
        all(
            row.get(k) is True
            for k in (
                "children_admitted",
                "foundation_intent",
                "bootstrap_intent",
                "managed_data_intent",
                "application_policy_intent",
            )
        ),
        "campaign components have not been admitted",
    )
    ctx = {**c, "start": c["start_epoch"]}
    is_fresh = fresh(c)
    if is_fresh:
        require(
            not set(FRESH_ABSENT).intersection(row), "fresh campaign contains repair, fence or cleanup markers"
        )
    for component in ("bootstrap", "managed_data", "application_policy"):
        sid = c[component + "_id"]
        require(row[component + "_id"] == sid, "receipt and registry generation differ")
        live = cleanup.describe(cf, sid)
        require(live is not None, "registered stack is absent")
        cleanup.verify_stack(ctx, component, live, sid)
        statuses = ("CREATE_COMPLETE",)
        if component == "managed_data" and not is_fresh:
            statuses = ("CREATE_IN_PROGRESS", "CREATE_COMPLETE")
        require(
            live["StackStatus"] in statuses, component + " generation is not admitted for infrastructure work"
        )
        if is_fresh:
            fresh_component(cf, ctx, row, component, live)
        elif component != "application_policy":
            record = row[component + "_repair"]
            require(record["phase"] == "bound" and record["new_id"] == sid, "replacement is not bound")
            repair.verify_record(ctx, row, component, record)
            repair.verify_replacement(cf, ctx, row, component, live, record)
            repair.check_parent(cf, ctx, row, component, live)


def fresh_controls(sdk, c, row):
    """Read the owned control stack, timer role, immutable cleanup project and delivery evidence."""
    cf = sdk.client("cloudformation")
    st = transport.owned(cf, c["control_id"], c, "control")
    require(
        st["StackId"] == c["control_id"]
        and st["StackStatus"] == "CREATE_COMPLETE"
        and cleanup.physical(cf, c["control_id"], "StateBucket", "AWS::S3::Bucket") == c["bucket"]
        and cleanup.physical(cf, c["control_id"], "Registry", "AWS::DynamoDB::Table")
        == "drill-control-" + c["session"],
        "control bucket or registry belongs to another generation",
    )
    role = schedule_probe.identity(sdk, c, row)
    project = schedule_probe.project_and_timer(sdk, c, row, role, int(time.time()))
    cleanup_role = cleanup.physical(cf, c["timer_id"], "CleanupRole", "AWS::IAM::Role")
    require(
        project["serviceRole"] == f"arn:aws:iam::{c['account']}:role/{cleanup_role}"
        and re.fullmatch(SHA, row["bundle_sha256"])
        and row["bundle_sha256"] == c["bundle_sha256"] == c["initial_bundle_sha256"],
        "cleanup project role or bundle pin differs",
    )
    name = "drill-cleanup-" + c["session"]
    ids = [row["cleanup_smoke"], row["scheduler_smoke"]]
    require(
        len(set(ids)) == 2 and all(re.fullmatch(re.escape(name) + ":" + UUID, i) for i in ids),
        "missing cleanup or scheduler delivery proof",
    )
    builds = sdk.client("codebuild").batch_get_builds(ids=ids)["builds"]
    require(
        {b["id"] for b in builds} == set(ids)
        and all(
            b["projectName"] == name
            and b["sourceVersion"] == c["bundle_version"]
            and b["buildStatus"] == "SUCCEEDED"
            and b["serviceRole"] == project["serviceRole"]
            and b["source"]["location"] == project["source"]["location"]
            for b in builds
        ),
        "cleanup smoke or scheduler build differs",
    )


def fresh_runner(sdk, c, row):
    out, machine, state = runner_fence.machine(sdk, c)
    require(state == "running" and transport.ssm_online(sdk, machine["instance_id"]), "fresh runner is offline")
    typed = {k: {"S": row[k]} for k in ("bootstrap_id", "bootstrap_template_sha256")}
    name, doc_sha = transport.document(sdk, c, out, typed)
    role = out["RunnerRoleName"]
    iam_client = sdk.client("iam")
    profile_arn = machine["instance_profile_arn"]
    profile = iam_client.get_instance_profile(InstanceProfileName=profile_arn.rsplit("/", 1)[1])[
        "InstanceProfile"
    ]
    require(
        profile["Arn"] == profile_arn
        and profile["InstanceProfileId"] == machine["instance_profile_id"]
        and [r["Arn"] for r in profile["Roles"]] == [out["RunnerRoleArn"]],
        "instance profile runner role differs",
    )
    attached = {
        p["PolicyArn"]
        for p in evidence.rows(iam_client, "list_attached_role_policies", "AttachedPolicies", RoleName=role)
    }
    expected = {
        f"arn:aws:iam::{c['account']}:policy/drill-{c['session']}-{k}"
        for k in ("Application", "Identity", "Control")
    }
    require(attached == expected, "fresh foundation runner application policy attachments differ")
    return out, machine, name, doc_sha


def verify_runner(sdk, c, row, installed, proof):
    fence = row["runner_fence"]
    require(
        fence["phase"] == "resumed"
        and fence["foundation_id"] == proof["foundation_id"] == c["stack_id"]
        and fence["instance_id"] == proof["runner_id"]
        and proof["bootstrap_id"] == c["bootstrap_id"]
        and fence["bootstrap_id"] == c["bootstrap_id"]
        and fence["managed_data_id"] == c["managed_data_id"]
        and fence["checkout_sha256"] == proof["checkout_sha256"]
        and proof["session_id"] == c["session"]
        and proof["run_id"] == c["run_id"]
        and proof["checkout_sha256"] == installed["checkout_sha256"]
        and all(fence[k] == proof[k] for k in ("install_command_id", "probe_command_id", "history_sha256")),
        "historical proof differs from resumed runner",
    )
    record = row["managed_data_repair"]
    require(
        validated_evidence(c, row, record["post_probe_evidence"], record["old_id"]) == proof,
        "admitted history differs from the stopped repair evidence",
    )
    out = transport.runner(sdk, c)
    require(out["RunnerInstanceId"] == proof["runner_id"], "restored instance differs from proof")
    (inst,) = sdk.client("ec2").describe_instances(InstanceIds=[out["RunnerInstanceId"]])["Reservations"][0][
        "Instances"
    ]
    (disk,) = [v["Ebs"] for v in inst["BlockDeviceMappings"] if v["DeviceName"] == inst["RootDeviceName"]]
    require(
        disk["VolumeId"] == fence["root_volume_id"] and disk["Status"] == "attached",
        "restored root volume differs from fence",
    )
    typed = {k: {"S": row[k]} for k in ("bootstrap_id", "bootstrap_template_sha256")}
    name, digest = transport.document(sdk, c, out, typed)
    require(
        (name, digest, proof["document_version"]) == (proof["document_name"], proof["document_sha256"], "1"),
        "restored document differs from history",
    )
    return out


class ApplicationSteps:
    def __init__(self, sdk, campaign, proof_dir, profile):
        self.sdk, self.c, self.proof_dir, self.profile = sdk, campaign, proof_dir, profile
        private_dir(proof_dir)
        self.contract_path = proof_dir / CONTRACT_FILE
        self.installed = read_runner_contract(self.contract_path)
        self.local = proof_dir / "application-steps"
        self.local.mkdir(mode=0o700, exist_ok=True)
        private_dir(self.local)
        self.table = sdk.resource("dynamodb", region_name=REGION).Table("drill-control-" + campaign["session"])
        self.key = {"session_id": campaign["session"]}

    def read(self):
        return self.table.get_item(Key=self.key, ConsistentRead=True)["Item"]

    def admission(self, row, *, existing_only=False):
        saved = row.get(JOURNAL)
        require(saved is not None or not existing_only, "application journal is absent")
        is_fresh = fresh(self.c)
        require(fresh_row(row) == is_fresh, "campaign registry identity differs")
        if is_fresh:
            require(self.sdk.region_name == REGION, "foreign fresh campaign region")
            require(
                read_runner_contract(self.contract_path)
                == self.installed
                == fresh_contract(self.c, self.installed["checkout_sha256"]),
                "fresh runner contract differs from current generations",
            )
            if saved is None:
                require(
                    not {"application_intent", "runner_provisioned", "runner_dispatch"}.intersection(row),
                    "fresh admission requires an unused runner journal",
                )
        else:
            require(row.get("runner_fence", {}).get("phase") == "resumed", "runner has not resumed")
            require(
                "managed_data_id" not in self.installed, "installed contract must omit the replacement data ID"
            )
        verify_cloud_timer(self.c, self.sdk)
        generation_guard(self.sdk, self.c, row)
        for k in (
            "account",
            "session",
            "approval",
            "bucket",
            "stack_id",
            "run_id",
            "start_epoch",
            "usdkrw",
            "bootstrap_id",
            "bundle_version",
        ):
            require(self.installed[k] == self.c[k], "installed contract differs from campaign")
        if "checkout_sha256" in self.c:
            require(
                self.c["checkout_sha256"] == self.installed["checkout_sha256"], "approved checkout mismatch"
            )
        projected = project_installed_contract(self.installed, row)
        extra = {}
        if is_fresh:
            fresh_controls(self.sdk, self.c, row)
            out, machine, name, doc_sha = fresh_runner(self.sdk, self.c, row)
            history = fresh_history(
                self.sdk,
                self.installed,
                projected,
                self.proof_dir,
                machine["instance_id"],
                name,
                doc_sha,
                initial=saved is None,
            )
            root_volume = machine["root_volume_id"]
            extra = dict(
                mode="fresh",
                registry={k: row[k] for k in FRESH_PINS},
                machine=machine,
                control_id=self.c["control_id"],
                timer_id=self.c["timer_id"],
            )
        else:
            history = (
                verify_history(self.sdk, self.c, row, self.proof_dir)
                if saved is None
                else saved["binding"]["history"]
            )
            out = verify_runner(self.sdk, self.c, row, self.installed, history)
            root_volume = row["runner_fence"]["root_volume_id"]
        binding = {
            **extra,
            "history": history,
            "installed_contract_sha256": sha(json.dumps(projected, sort_keys=True).encode()),
            "root_volume_id": root_volume,
            "vpc_id": out["VpcId"],
            **{k: self.c[k] for k in ("stack_id", "bootstrap_id", "managed_data_id", "application_policy_id")},
        }
        if saved is None:
            self.cas(row, {"binding": binding, "stages": {}}, admit=True)
        else:
            self.check_binding(row, binding)
            require(
                saved["binding"] == binding
                and row["runner_provisioned"] is True
                and row["application_intent"] is True
                and row["checkout_sha256"] == history["checkout_sha256"],
                "existing application admission differs",
            )
        return binding

    def cas(self, row, new, *, admit=False, dispatch=False):
        # A different operator, cleanup claim, or generation/fence change must
        # invalidate this entire transition, even after an AWS read succeeded.
        self.check_binding(row, new["binding"])
        names = {"#j": JOURNAL, "#sha": "checkout_sha256"}
        values = {":new": new, ":yes": True, ":sha": self.installed["checkout_sha256"]}
        clauses = generation_conditions(row, new["binding"], names, values)
        update = "SET #j=:new"
        if admit:
            clauses += [
                "attribute_not_exists(#j)",
                "attribute_not_exists(application_intent)",
                "attribute_not_exists(runner_provisioned)",
                "(attribute_not_exists(#sha) OR #sha=:sha)",
            ]
            update += ", application_intent=:yes, runner_provisioned=:yes, #sha=:sha"
        else:
            clauses += ["#j=:prior", "application_intent=:yes", "runner_provisioned=:yes", "#sha=:sha"]
            values[":prior"] = row[JOURNAL]
        if admit or dispatch:
            clauses.append("attribute_not_exists(runner_dispatch)")
        self.table.update_item(
            Key=self.key,
            UpdateExpression=update,
            ConditionExpression=" AND ".join(clauses),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )

    def check_binding(self, row, binding):
        h = binding["history"]
        require(
            row["state"] == "armed"
            and row["foundation_id"] == binding["stack_id"]
            and all(row[k] == binding[k] for k in ("bootstrap_id", "managed_data_id", "application_policy_id"))
            and self.c["start_epoch"] <= time.time() < deadlines(self.c["start_epoch"])[0],
            "application generation or admission window changed",
        )
        if fresh(self.c):
            require(
                binding.get("mode") == "fresh"
                and not set(FRESH_ABSENT).intersection(row)
                and all(
                    row[k] == self.c[k]
                    for k in ("account", "approval", "run_id", "start_epoch", "bundle_version")
                )
                and row["session_id"] == self.c["session"]
                and all(row.get(k) is True for k in transport.COMPONENT_INTENTS)
                and binding["registry"] == {k: row[k] for k in FRESH_PINS}
                and all(row.get(key) == h[field] for key, field in BOOTSTRAP_IDS.items())
                and (
                    JOURNAL not in row
                    or (
                        row[JOURNAL]["binding"] == binding
                        and row.get("runner_provisioned") is True
                        and row.get("application_intent") is True
                        and row.get("checkout_sha256") == h["checkout_sha256"]
                    )
                ),
                "fresh application binding or registry changed",
            )
            return
        fence = row["runner_fence"]
        require(
            fence["phase"] == "resumed"
            and fence["foundation_id"] == binding["stack_id"]
            and fence["instance_id"] == h["runner_id"]
            and fence["root_volume_id"] == binding["root_volume_id"]
            and all(fence[k] == h[k] for k in ("install_command_id", "probe_command_id", "history_sha256")),
            "application runner fence changed",
        )

    def transition(self, row, action, entry, *, dispatch=False):
        journal = copy.deepcopy(row[JOURNAL])
        journal["stages"][action] = entry
        self.cas(row, journal, dispatch=dispatch)

    def not_sent(self, row, action, digest, token):
        require(re.fullmatch("[0-9a-f]{32}", token) and re.fullmatch(SHA, digest), "invalid dispatch binding")
        record = row.get("runner_attempt_" + token)
        if record is None:
            return False
        expected = dict(
            attempt_token=token,
            action=action,
            request_sha256=digest,
            runner_id=admitted_node(row),
            foundation_id=self.c["stack_id"],
            bootstrap_id=self.c["bootstrap_id"],
            managed_data_id=self.c["managed_data_id"],
            checkout_sha256=self.installed["checkout_sha256"],
        )
        require(
            expected.items() <= record.items()
            and record["phase"] in ("staging", "sending", "sent", "not-sent"),
            "transport attempt has a foreign binding",
        )
        if record["phase"] != "not-sent":
            return False
        lease = row.get("runner_dispatch", {})
        require(
            record == {**expected, "phase": "not-sent"} and lease.get("token") != "rd-dispatch-" + token,
            "revoked attempt conflicts with a dispatch reservation or command",
        )
        return True

    def cli(self, verb, *args, expected_request_sha256=None):
        token = None
        if expected_request_sha256 is not None:
            require(
                verb in ("run", "cancel-staging")
                and len(args) > 1
                and args.count("--attempt-token") == 1
                and re.fullmatch(SHA, expected_request_sha256),
                "invalid tokenized transport request",
            )
            token = args[args.index("--attempt-token") + 1]
            require(re.fullmatch("[0-9a-f]{32}", token), "invalid transport attempt token")
        argv = [
            sys.executable,
            str(DRILL / "bootstrap/transport.py"),
            verb,
            *args,
            "--contract",
            str(self.contract_path),
            "--profile",
            self.profile,
        ]
        if token or fresh(self.c):
            require(read_runner_contract(self.contract_path) == self.installed, "installed transport contract changed")
        if token:
            parsed = transport.parser().parse_args(argv[2:])
            options = {
                k: getattr(parsed, k) for k in ("plan_sha256", "image_digest", "arm", "seconds", "analysis_uid")
            }
            require(
                request_digest(self.installed, parsed.action, options) == expected_request_sha256
                and parsed.run_id in (None, self.installed["run_id"])
                and parsed.checkout_sha256 in (None, self.installed["checkout_sha256"]),
                "transport argv differs from the journaled request",
            )
        try:
            proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        except FileNotFoundError:
            if verb == "run" and token:
                raise DispatchNotSent("local_prelaunch") from None
            raise
        with proc:
            try:
                stdout, stderr = proc.communicate(timeout=150)
            except BaseException:
                proc.kill()
                proc.communicate()
                raise
        try:
            row = json.loads(stdout)
        except ValueError:
            # Transport stderr may include provider text. Preserve only a known code.
            code = next(
                (code for code in transport.ERROR_CODES if re.search(r"\b" + code + r"\b", stderr)), None
            )
            raise RuntimeError(
                f"transport {verb} exited {proc.returncode}" + (f" ({code})" if code else "")
            ) from None
        if proc.returncode == 75 and token:
            durable = self.read()
            expected = dict(
                status="not-sent",
                action=args[0],
                request_sha256=expected_request_sha256,
                runner_id=admitted_node(durable),
                attempt_token=token,
            )
            require(
                row == expected and self.not_sent(durable, args[0], expected_request_sha256, token),
                "unproven transport rejection; rejoin the original attempt",
            )
            raise DispatchNotSent("staging_revoked")
        require(
            isinstance(row, dict)
            and (
                proc.returncode == 0
                or (
                    verb == "status"
                    and proc.returncode == 1
                    and row.get("status") in ("Failed", "Cancelled", "TimedOut", "Undeliverable", "Terminated")
                )
            ),
            "transport returned conflicting exit status",
        )
        return row

    def matching(self, history, digest, *, attempt_token=None):
        sdk, c = self.sdk, self.installed
        pages = (
            sdk.client("ssm")
            .get_paginator("list_commands")
            .paginate(Filters=[{"key": "DocumentName", "value": history["document_name"]}])
        )
        ids = []
        for page in pages:
            for cmd in page["Commands"]:
                params = cmd.get("Parameters", {})
                if params.get("Digest") != [digest]:
                    continue
                require(
                    cmd["InstanceIds"] == [history["runner_id"]]
                    and not cmd.get("Targets")
                    and cmd["DocumentName"] == history["document_name"]
                    and cmd["DocumentVersion"] == "1"
                    and re.fullmatch(UUID, cmd["CommandId"]),
                    "matching request has a foreign SSM target",
                )
                if attempt_token is not None:
                    require(
                        re.fullmatch("[0-9a-f]{32}", attempt_token)
                        and cmd.get("Comment") == "rd-dispatch-" + attempt_token,
                        "matching SSM request belongs to another attempt",
                    )
                req = transport.expected_action(sdk.client("s3"), c, params)
                require(
                    sha(json.dumps(req, sort_keys=True, separators=(",", ":")).encode()) == digest,
                    "SSM command does not reference the approved request",
                )
                ids.append(cmd["CommandId"])
        require(len(ids) <= 1, "multiple SSM commands match one application stage")
        return ids

    def output_version(self, *, final=False, vpc=None):
        loc = dict(
            Bucket=self.c["bucket"],
            ExpectedBucketOwner=self.c["account"],
            Key=f"runs/{self.c['session']}/application/outputs.json",
        )
        s3 = self.sdk.client("s3")
        try:
            obj = s3.get_object(**loc) if final else s3.head_object(**loc)
        except ClientError as exc:
            if not final and exc.response["Error"]["Code"] in ("404", "NoSuchKey"):
                return None
            raise
        version = transport.version(obj["VersionId"])
        if final:
            with obj["Body"] as stream:
                raw = stream.read(65537)
            require(
                0 < len(raw) == obj["ContentLength"] <= 65536 and obj["ServerSideEncryption"] == "AES256",
                "invalid application outputs object",
            )
            doc = json.loads(raw)
            require(
                (
                    doc["foundation_stack_id"],
                    doc["session_id"],
                    doc["approval_id"],
                    doc["vpc_id"],
                    doc["cluster_name"],
                    doc["db_name"],
                )
                == (
                    self.c["stack_id"],
                    self.c["session"],
                    self.c["approval"],
                    vpc,
                    "kyobo-" + self.c["session"],
                    "raffle_db",
                ),
                "application output binding differs",
            )
        return version

    def stage(self, binding, action, *, cancel_staging=False):
        require(action in STEPS, "unknown application stage")
        row = self.read()
        self.check_binding(row, binding)
        require(row[JOURNAL]["binding"] == binding, "admission changed")
        stages = row[JOURNAL]["stages"]
        require(
            all(stages.get(k, {}).get("phase") == "completed" for k in STEPS[: STEPS.index(action)]),
            "prior application stage is incomplete",
        )
        options = {"plan_sha256": stages["app-plan"]["plan_sha256"]} if action == "app-apply" else {}
        digest = request_digest(self.installed, action, options)
        h = binding["history"]
        entry = stages.get(action)
        if binding.get("mode") == "fresh" and entry is not None:
            require(
                re.fullmatch("[0-9a-f]{32}", entry.get("attempt_token", "")),
                "fresh stage lacks a dispatch attempt",
            )
        args = ["--plan-sha256", options["plan_sha256"]] if options else []
        if cancel_staging:
            require(
                entry
                and entry["phase"] == "dispatching"
                and entry["request_sha256"] == digest
                and entry.get("attempt_token"),
                "no cancellable tokenized claim",
            )
            token = entry["attempt_token"]
            require(not self.matching(h, digest, attempt_token=token), "command already visible; rejoin it")
            if self.not_sent(row, action, digest, token):
                return self.record_unsent(action, entry, "staging_revoked")
            attempt = row.get("runner_attempt_" + token)
            require(
                attempt is None or attempt["phase"] == "staging",
                "transport already promoted this attempt; rejoin its original command",
            )
            try:
                self.cli(
                    "cancel-staging", action, "--attempt-token", token, *args, expected_request_sha256=digest
                )
            except DispatchNotSent as exc:
                return self.record_unsent(action, entry, exc.code)
            raise RuntimeError("staging cancellation lacks positive acknowledgement")
        if entry is None or entry["phase"] == "not_sent":
            prior_attempts = []
            if entry:
                require(
                    entry["request_sha256"] == digest
                    and entry["reason"] in ("local_prelaunch", "staging_revoked"),
                    "unproven previous attempt",
                )
                if entry["reason"] == "staging_revoked":
                    require(
                        self.not_sent(row, action, digest, entry["attempt_token"]),
                        "revoked attempt lost its transport witness",
                    )
                else:
                    require(
                        "runner_attempt_" + entry["attempt_token"] not in row
                        or self.not_sent(row, action, digest, entry["attempt_token"]),
                        "transport attempt conflicts with the journaled local prelaunch failure",
                    )
                prior_attempts = [
                    *entry["prior_attempts"],
                    dict(token=entry["attempt_token"], reason=entry["reason"]),
                ]
                require(len(prior_attempts) < MAX_ATTEMPTS, "application stage exhausted its dispatch attempts")
            verify_cloud_timer(self.c, self.sdk)
            generation_guard(self.sdk, self.c, row)
            if binding.get("mode") == "fresh":
                fresh_controls(self.sdk, self.c, row)
                out, machine, name, doc_sha = fresh_runner(self.sdk, self.c, row)
                require(
                    machine == binding["machine"]
                    and out["VpcId"] == binding["vpc_id"]
                    and (name, doc_sha) == (h["document_name"], h["document_sha256"]),
                    "fresh runner or document changed after admission",
                )
            else:
                verify_runner(self.sdk, self.c, row, self.installed, h)
            require(not self.matching(h, digest), "application command already exists without a journal entry")
            token = uuid4().hex
            entry = {
                "phase": "dispatching",
                "request_sha256": digest,
                "attempt_token": token,
                "prior_attempts": prior_attempts,
            }
            if action == "app-deploy":
                entry["previous_outputs_version"] = self.output_version()
            self.transition(row, action, entry, dispatch=True)
            # Once the CAS succeeds, a lost reply is ambiguous. No retry sends again.
            try:
                persist(self.local / (action + ".json"), entry)
            except OSError:
                self.record_unsent(action, entry, "local_prelaunch")
                raise
            try:
                sent = self.cli(
                    "run", action, "--async", "--attempt-token", token, *args, expected_request_sha256=digest
                )
            except DispatchNotSent as exc:
                self.record_unsent(action, entry, exc.code)
                raise RuntimeError(
                    f"{action} was not sent ({exc.code}); rerun for a new guarded attempt"
                ) from None
            require(
                sent.get("status") == "submitted"
                and sent.get("runner_id") == h["runner_id"]
                and re.fullmatch(UUID, sent.get("command_id", "")),
                "invalid transport dispatch response",
            )
            entry = self.bind_command(action, entry, sent["command_id"])
        else:
            require(entry["request_sha256"] == digest, "journaled action differs from approved request")
            if entry["phase"] == "dispatching":
                token = entry.get("attempt_token")
                if token and self.not_sent(row, action, digest, token):
                    self.record_unsent(action, entry, "staging_revoked")
                    raise RuntimeError(f"{action} staging was revoked; rerun for a new guarded attempt")
                match = self.matching(h, digest, attempt_token=token)
                require(
                    match, "ambiguous " + action + " dispatch; no matching command visible; rerun to rejoin"
                )
                entry = self.bind_command(action, entry, match[0])
        if entry["phase"] == "submitted":
            entry = self.observe(h, binding, action, entry)
        require(entry["phase"] in ("completed", "failed"), "invalid application stage phase")
        require(
            re.fullmatch(UUID, entry["command_id"])
            and (entry["status"] == "Success") == (entry["phase"] == "completed"),
            "invalid terminal stage receipt",
        )
        if "exit_code" in entry:
            entry = {**entry, "exit_code": int(entry["exit_code"])}
        if entry["phase"] == "completed" and action == "app-plan":
            require(re.fullmatch(SHA, entry["plan_sha256"]), "invalid saved plan digest")
        if entry["phase"] == "completed" and action == "app-deploy":
            transport.version(entry["outputs_version"])
        if binding.get("mode") == "fresh":
            durable = self.read()
            self.check_binding(durable, binding)
            token = entry["attempt_token"]
            require(
                durable[JOURNAL]["stages"][action] == entry
                and not self.not_sent(durable, action, digest, token)
                and durable.get("runner_attempt_" + token, {}).get("phase") == "sent"
                and durable["runner_attempt_" + token].get("command_id") == entry["command_id"]
                and self.matching(h, digest, attempt_token=token) == [entry["command_id"]],
                "fresh terminal stage lacks its exact acceptance witness",
            )
        persist(self.local / (action + ".json"), entry)
        if entry["phase"] == "failed":
            raise RuntimeError(
                f"{action} {entry['status']} command {entry['command_id']}"
                + (f" ({entry['error_code']})" if "error_code" in entry else "")
                + (f" exit {entry['exit_code']}" if "exit_code" in entry else "")
            )
        return entry

    def record_unsent(self, action, entry, reason):
        row = self.read()
        require(
            entry["phase"] == "dispatching"
            and row[JOURNAL]["stages"][action] == entry
            and reason in ("local_prelaunch", "staging_revoked"),
            "dispatch claim changed before cancellation",
        )
        if reason == "staging_revoked":
            require(
                self.not_sent(row, action, entry["request_sha256"], entry["attempt_token"]),
                "missing durable cancellation",
            )
        saved = {**entry, "phase": "not_sent", "reason": reason}
        self.transition(row, action, saved)
        persist(self.local / (action + ".json"), saved)
        return saved

    def bind_command(self, action, prior, command_id):
        row = self.read()
        reservation = row.get("runner_dispatch")
        token = prior.get("attempt_token")
        if reservation is not None:
            require(
                reservation.get("action") == action
                and reservation.get("phase") == "sending"
                and reservation.get("digest") == prior["request_sha256"]
                and (not token or reservation.get("token") == "rd-dispatch-" + token),
                "unrelated dispatch reservation",
            )
            reply = self.cli("reconcile-dispatch", "--command-id", command_id)
            require(
                reply
                == {
                    "command_id": command_id,
                    "runner_id": admitted_node(row),
                    "status": "dispatch-reconciled",
                },
                "dispatch reconciliation mismatch",
            )
            row = self.read()
        if token:
            require(
                not self.not_sent(row, action, prior["request_sha256"], token)
                and row.get("runner_attempt_" + token, {}).get("phase") == "sent"
                and row["runner_attempt_" + token].get("command_id") == command_id,
                "missing bound acceptance witness",
            )
        current = row[JOURNAL]["stages"][action]
        if current != prior:
            require(
                current.get("command_id") == command_id
                and current["request_sha256"] == prior["request_sha256"],
                "conflicting command registration",
            )
            return current
        entry = {**prior, "phase": "submitted", "command_id": command_id}
        self.transition(row, action, entry)
        persist(self.local / (action + ".json"), entry)
        return entry

    def observe(self, h, binding, action, entry):
        cid = entry["command_id"]
        cutoff = deadlines(self.c["start_epoch"])[0]
        next_check = 0
        while time.time() < cutoff:
            if time.monotonic() >= next_check:
                self.check_binding(self.read(), binding)
                verify_cloud_timer(self.c, self.sdk)
                next_check = time.monotonic() + 60
            result = self.cli("status", "--command-id", cid)
            require(
                result.get("command_id") == cid and result.get("runner_id", h["runner_id"]) == h["runner_id"],
                "transport result identity mismatch",
            )
            if result["status"] not in PENDING:
                break
            time.sleep(min(12, max(0, cutoff - time.time())))
        else:
            raise RuntimeError(f"application deadline reached while observing {action} {cid}")
        require(
            self.matching(h, entry["request_sha256"], attempt_token=entry.get("attempt_token")) == [cid]
            and result.get("action") == action
            and result.get("runner_id") == h["runner_id"],
            "terminal command envelope mismatch",
        )
        ok = result["status"] == "Success"
        status = result["status"]
        require(
            ok or status in ("Failed", "Cancelled", "TimedOut", "Undeliverable", "Terminated"),
            "unrecognized SSM terminal status",
        )
        terminal = {**entry, "phase": "completed" if ok else "failed", "status": status}
        if not ok:
            if result.get("error_code") in transport.ERROR_CODES:
                terminal["error_code"] = result["error_code"]
            if type(result.get("exit_code")) is int and -127 <= result["exit_code"] <= 255:
                terminal["exit_code"] = result["exit_code"]
        elif action == "app-plan":
            require(re.fullmatch(SHA, result.get("plan_sha256", "")), "successful plan missing its digest")
            terminal["plan_sha256"] = result["plan_sha256"]
        elif action == "app-deploy":
            vid = self.output_version(final=True, vpc=binding["vpc_id"])
            require(vid != entry["previous_outputs_version"], "deploy did not publish fresh outputs")
            terminal["outputs_version"] = vid
        row = self.read()
        current = row[JOURNAL]["stages"][action]
        if current != terminal:
            require(current == entry, "application stage changed while observing command")
            self.transition(row, action, terminal)
        return terminal

    def run(self):
        binding = self.admission(self.read())
        stages = {action: self.stage(binding, action) for action in STEPS}
        if binding.get("mode") == "fresh":
            row = self.read()
            self.check_binding(row, binding)
            require(row[JOURNAL]["stages"] == stages, "application journal changed before handoff")
            done = transport.fresh_completed(self.c, binding, stages)
            persist(self.local / "completed.json", done)
            return done
        require(
            len({e["command_id"] for e in stages.values()}) == len(STEPS), "duplicate application command ID"
        )
        h = binding["history"]
        done = {
            k: self.c[k]
            for k in (
                "account",
                "session",
                "approval",
                "run_id",
                "stack_id",
                "bootstrap_id",
                "managed_data_id",
                "application_policy_id",
            )
        }
        done.update(
            status="completed",
            checkout_sha256=h["checkout_sha256"],
            runner_id=h["runner_id"],
            installed_contract_sha256=binding["installed_contract_sha256"],
            plan_sha256=stages["app-plan"]["plan_sha256"],
            outputs_version=stages["app-deploy"]["outputs_version"],
            commands={k: v["command_id"] for k, v in stages.items()},
        )
        persist(self.local / "completed.json", done)
        return done


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--receipt", required=True, type=Path)
    p.add_argument("--proof-dir", required=True, type=Path)
    p.add_argument("--profile", default="recovery-example")
    modes = p.add_mutually_exclusive_group()
    modes.add_argument(
        "--prepare-proof",
        metavar="CHECKOUT_SHA256",
        help="initialize the private fresh runner contract locally",
    )
    modes.add_argument(
        "--admit-only",
        action="store_true",
        help="verify and journal admission, then exit before application dispatch",
    )
    modes.add_argument("--cancel-staging", choices=STEPS, help="revoke one unpromoted claim and exit")
    args = p.parse_args()
    os.umask(0o077)
    try:
        campaign = read_receipt(args.receipt)
        if args.prepare_proof is not None:
            path = prepare_fresh_proof(campaign, args.proof_dir, args.prepare_proof)
            print(json.dumps({"runner_contract": str(path)}))
            return
        sdk = boto3.Session(profile_name=args.profile, region_name=REGION)
        operator = ApplicationSteps(sdk, campaign, args.proof_dir, args.profile)
        if args.admit_only:
            result = operator.admission(operator.read())
        elif args.cancel_staging:
            binding = operator.admission(operator.read(), existing_only=True)
            result = operator.stage(binding, args.cancel_staging, cancel_staging=True)
        else:
            result = operator.run()
    except ClientError as exc:
        sys.exit(f"application operator stopped at {exc.operation_name} ({exc.response['Error']['Code']})")
    except (ValueError, RuntimeError, subprocess.TimeoutExpired, OSError, KeyError) as exc:
        sys.exit("application operator stopped: " + str(exc))
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
