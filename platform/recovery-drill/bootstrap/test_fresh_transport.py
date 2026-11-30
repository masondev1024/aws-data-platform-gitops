"""Exercise the fresh campaign CLI with an isolated registry and SSM/S3 clients."""
import hashlib
import io
import json
from pathlib import Path
import sys
import time

import pytest
from boto3.dynamodb.types import TypeSerializer

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bootstrap import ID, NODE, provision
from test_dispatch import ACTION, TOKEN, Dispatch
import transport


pytestmark = pytest.mark.parametrize("provision", [transport.FRESH_CAMPAIGN, transport.R2_CAMPAIGN], indirect=True)
av = TypeSerializer().serialize


@pytest.fixture
def fresh(provision, monkeypatch):
    d = Dispatch(provision)
    if d.c["session"] == transport.R2_CAMPAIGN[0]:
        d.c["start_epoch"] = transport.R2_START_EPOCH
        d.row["start_epoch"] = av(transport.R2_START_EPOCH)
        for tag in provision.stack["Tags"]:
            if tag["Key"] == "SessionStartedEpoch":
                tag["Value"] = str(transport.R2_START_EPOCH)
    del d.row["application_intent"]
    policy = d.c["bootstrap_id"].replace("/drill-bootstrap-", "/drill-app-iam-")
    d.c.update(managed_data_id=provision.data_id, application_policy_id=policy, bundle_version="cleanup-v1")
    for component in ("control", "timer"):
        d.c[component+"_id"] = policy.replace("/drill-app-iam-", "/drill-"+component+"-")
    d.row.update({k: av(True) for k in transport.COMPONENT_INTENTS}, application_policy_id=av(policy))
    d.pins = {k: ("c"*64 if k.endswith("sha256") else k+"-proof") for k in transport.FRESH_PINS}
    d.pins["bundle_version"] = d.c["bundle_version"]
    d.row.update({k: av(v) for k, v in d.pins.items()})
    d.root = dict(Status="attached", VolumeId="vol-"+"9"*17)
    host = dict(RootDeviceName="/dev/root", BlockDeviceMappings=[dict(DeviceName="/dev/root", Ebs=d.root)])
    monkeypatch.setattr(transport, "runner_instance", lambda *args: (dict(RunnerInstanceId=NODE, VpcId="vpc-1"), host))
    monkeypatch.setattr(transport, "deadlines", lambda start: (time.time()+90, time.time()+180))
    return d


@pytest.fixture
def admitted(fresh):
    d = fresh
    history = dict(session_id=d.c["session"], run_id=d.c["run_id"], foundation_id=d.c["stack_id"],
                   bootstrap_id=d.c["bootstrap_id"], runner_id=NODE, checkout_sha256=d.c["checkout_sha256"],
                   document_name="drill-bootstrap-"+d.c["session"], document_version="1", document_sha256="c"*64,
                   install_command_id=ID[:-1]+"1", probe_command_id=ID[:-1]+"2",
                   bundle_version_id="bundle-v1", probe_version_id="probe-v1", bundle_sha256="b"*64, probe_sha256="d"*64)
    history["history_sha256"] = hashlib.sha256(json.dumps(history, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    installed = transport.installed_contract(d.c, d.row)
    binding = dict(mode="fresh", history=history, registry=d.pins, root_volume_id=d.root["VolumeId"], vpc_id="vpc-1",
                   installed_contract_sha256=hashlib.sha256(json.dumps(installed, sort_keys=True).encode()).hexdigest(),
                   **{k: d.c[k] for k in ("stack_id", "bootstrap_id", "managed_data_id", "application_policy_id", "control_id", "timer_id")})
    entry = dict(phase="dispatching", attempt_token=TOKEN, request_sha256=d.digest)
    d.journal = dict(binding=binding, stages={ACTION: entry})
    d.row.update(application_steps=av(d.journal), fresh_provision_command_id=av(history["install_command_id"]),
                 fresh_probe_command_id=av(history["probe_command_id"]),
                 checkout_sha256=av(d.c["checkout_sha256"]), application_intent=av(True), runner_provisioned=av(True))
    return d


def test_synchronous_provision_and_probe_write_exact_private_application_inputs(fresh, tmp_path):
    d = fresh
    commands, objects = {}, {}
    def put(**kw):
        objects[kw["Key"]] = kw["Body"].read()
        return dict(VersionId="version-1", ChecksumSHA256=kw["ChecksumSHA256"])
    def get(**kw):
        raw = objects[kw["Key"]]
        return dict(VersionId=kw["VersionId"], ContentLength=len(raw), Body=io.BytesIO(raw))
    def send(**kw):
        cid = ID[:-1]+str(len(commands)+1)
        commands[cid] = dict(CommandId=cid, **kw)
        return {"Command": {"CommandId": cid}}
    def invocation(CommandId, InstanceId):
        command = commands[CommandId]
        output = dict(runner_id=NODE, checkout_sha256=d.c["checkout_sha256"])
        if command["Parameters"]["Kind"] == ["bundle"]:
            output.update(status="provisioned")
        else:
            output.update(status="completed", action="probe")
        return dict(Status="Success", StandardOutputContent=json.dumps(output), CommandId=CommandId, InstanceId=NODE,
                    DocumentName=command["DocumentName"], DocumentVersion="1")
    d.put.side_effect = put
    d.clients["s3"].get_object.side_effect = get
    d.send.side_effect = send
    d.clients["ssm"].list_commands.side_effect = lambda CommandId: {"Commands": [commands[CommandId]]}
    d.clients["ssm"].get_command_invocation.side_effect = invocation
    for action, argv, filename in (("provision", ["provision"], "provision.json"),
                                   ("probe", ["run", "probe"], "runner-probe.json")):
        target = tmp_path / filename
        transport.cli([*argv, "--contract", str(tmp_path/"runner-contract.json"), "--profile", "recovery-example",
                       "--output", str(target)])
        assert json.loads(target.read_bytes()) == dict(command_id=list(commands)[-1], runner_id=NODE,
            status="Success", action=action, checkout_sha256=d.c["checkout_sha256"])
        assert target.stat().st_mode & 0o777 == 0o600
        assert d.row[transport.BOOTSTRAP_COMMANDS[action]] == av(list(commands)[-1])
        with pytest.raises(ValueError, match="already bound"):
            transport.cli([*argv, "--contract", str(tmp_path/"runner-contract.json")])
    assert len(commands) == 2 and "runner_dispatch" not in d.row and "application_intent" not in d.row


@pytest.mark.parametrize("action", ["app-prepare", "app-plan", "app-deploy", "arm-status"])
def test_fresh_paid_or_extra_command_cannot_precede_admission(fresh, action):
    d = fresh
    d.row["application_intent"] = av(True)
    with pytest.raises(ValueError, match="admission"):
        d.invoke("run", action=action, flags=["--arm","baseline"] if action == "arm-status" else [])
    d.put.assert_not_called()
    d.send.assert_not_called()


@pytest.mark.parametrize("marker", transport.FRESH_ABSENT)
def test_fresh_bootstrap_cannot_fall_through_to_repair_path(fresh, marker):
    d = fresh
    d.row[marker] = av({})
    with pytest.raises(ValueError, match="marker"):
        transport.main(transport.parser().parse_args(["provision", "--contract", "runner-contract.json"]))
    d.put.assert_not_called()
    d.send.assert_not_called()


@pytest.mark.parametrize("verb", ["run", "cancel-staging"])
def test_fresh_claim_requires_the_application_token(admitted, verb):
    d = admitted
    with pytest.raises(ValueError, match="journaled"):
        d.invoke(verb, token="e"*32)
    with pytest.raises(ValueError, match="journaled"):
        d.invoke(verb, action="app-plan")
    d.update.assert_not_called()
    d.send.assert_not_called()


@pytest.mark.parametrize("drift", ["request", "history", "node", "root", "template", "journal"])
def test_fresh_proof_and_claim_must_hold_through_promotion(admitted, drift):
    d = admitted
    journal = d.row["application_steps"]["M"]
    history = journal["binding"]["M"]["history"]["M"]
    if drift == "request":
        journal["stages"]["M"][ACTION]["M"]["request_sha256"] = av("f"*64)
    elif drift == "history":
        history["probe_command_id"] = history["install_command_id"]
    elif drift == "node":
        history["runner_id"] = av("i-"+"0"*17)
    elif drift == "root":
        d.root["VolumeId"] = "vol-"+"7"*17
    elif drift == "template":
        d.row["bootstrap_template_sha256"] = av("f"*64)
    else:
        original = d.put.side_effect
        def racing(**kw):
            d.row["application_steps"] = av({})
            return original(**kw)
        d.put.side_effect = racing
    if drift in ("root", "journal"):
        with pytest.raises(transport.NotSent) as denied:
            d.invoke("run")
        assert denied.value.receipt == d.receipt and d.attempt()["phase"] == "not-sent"
    else:
        with pytest.raises(ValueError):
            d.invoke("run")
        d.put.assert_not_called()
    d.send.assert_not_called()


def test_fresh_reconcile_after_cleanup_claim_does_not_resend(admitted, monkeypatch):
    d = admitted
    d.send.side_effect = TimeoutError("SSM accepted but reply lost")
    with pytest.raises(TimeoutError):
        d.invoke("run")
    assert d.attempt()["phase"] == "sending"
    command = dict(d.send.call_args.kwargs, CommandId=ID)
    assert command["Comment"] == "rd-dispatch-"+TOKEN
    d.clients["ssm"].list_commands.return_value = {"Commands": [command]}
    d.row["state"] = av("cleaning")
    assert d.invoke("reconcile-dispatch", flags=["--command-id", ID]) == dict(
        command_id=ID, runner_id=NODE, status="dispatch-reconciled")
    assert d.attempt() == dict(d.base, phase="sent", command_id=ID)
    with pytest.raises(ValueError, match="phase"):
        d.invoke("run")
    d.send.assert_called_once()
    d.send.side_effect = None
    monkeypatch.setattr(transport, "verify_cloud_timer", lambda *args: pytest.fail("cleanup requested funded timer"))
    assert d.invoke("run", action="app-teardown", token="e"*32)["status"] == "submitted"


def test_fresh_probe_requires_success_on_original_command(fresh, monkeypatch):
    args = transport.parser().parse_args(["run", "probe", "--contract", "runner-contract.json"])
    with pytest.raises(ValueError, match="accepted provision"):
        transport.main(args)
    fresh.row["fresh_provision_command_id"] = av(ID)
    monkeypatch.setattr(transport, "inspect", lambda *args, **kw: dict(status="InProgress", command_id=ID))
    with pytest.raises(ValueError, match="successful provision"):
        transport.main(args)
    fresh.send.assert_not_called()


def test_ambiguous_fresh_install_reconciles_into_the_original_slot(fresh):
    d = fresh
    args = transport.parser().parse_args(["provision", "--contract", "runner-contract.json", "--async"])
    d.send.side_effect = TimeoutError("lost reply")
    with pytest.raises(TimeoutError):
        transport.main(args)
    d.clients["ssm"].list_commands.return_value = {"Commands": [dict(d.send.call_args.kwargs, CommandId=ID)]}
    assert d.invoke("reconcile-dispatch", flags=["--command-id", ID])["status"] == "dispatch-reconciled"
    assert d.row["fresh_provision_command_id"] == av(ID)
    with pytest.raises(ValueError, match="already bound"):
        transport.main(args)
    d.send.assert_called_once()


@pytest.fixture
def deployed(admitted):
    d = admitted
    names = ("app-prepare", "app-plan", "app-apply", "app-deploy")
    d.journal["stages"] = {name: dict(phase="completed", status="Success", command_id=ID[:-1]+str(i))
                           for i, name in enumerate(names, start=3)}
    d.journal["stages"]["app-plan"]["plan_sha256"] = "8"*64
    d.journal["stages"]["app-deploy"]["outputs_version"] = "outputs-v1"
    d.row["application_steps"] = av(d.journal)
    d.done = transport.fresh_completed(d.c, d.journal["binding"], d.journal["stages"])
    return d


def workload_claim(d, action, options):
    from operator_image import approved_pin
    request = transport.request(d.c, action, **options)
    key = "workload_" + action.replace("-", "_") + ("_"+options["arm"] if action == "run-arm" else "")
    claim = dict(phase="claimed", attempt_token=TOKEN, request_sha256=transport.canonical_sha(request),
                 application_binding_sha256=d.done["binding_sha256"], binding_sha256=transport.canonical_sha(d.done),
                 image_digest=approved_pin(d.c).manifest)
    d.row[key] = av(claim)
    return key, claim


@pytest.mark.parametrize("action,arm", [("runtime-deploy", None), ("runtime-check", None), ("run-arm", "baseline"), ("run-arm", "candidate")])
def test_fresh_workload_pins_the_exact_claim(deployed, action, arm):
    from operator_image import approved_pin
    d = deployed
    options = {"arm": arm} if arm else {"image_digest": approved_pin(d.c).manifest}
    flags = ["--arm", arm] if arm else ["--image-digest", options["image_digest"]]
    key, claim = workload_claim(d, action, options)
    assert d.invoke("run", action=action, flags=flags)["command_id"] == ID
    assert d.attempt()["request_sha256"] == claim["request_sha256"]
    for call in d.update.call_args_list[:2]:
        assert key in call.kwargs["ExpressionAttributeNames"].values()


@pytest.mark.parametrize("drift", ["phase", "attempt_token", "image_digest", "binding_sha256", "application_binding_sha256",
                                   "request_sha256", "arm", "claim after upload"])
def test_fresh_workload_refuses_unbound_send_or_cancellation(deployed, drift):
    d = deployed
    key, claim = workload_claim(d, "run-arm", {"arm": "candidate"})
    args = dict(action="run-arm", flags=["--arm", "baseline" if drift == "arm" else "candidate"])
    if drift == "claim after upload":
        original = d.put.side_effect
        def racing(**kw):
            d.row[key] = av({**claim, "attempt_token": "e"*32})
            return original(**kw)
        d.put.side_effect = racing
        with pytest.raises(transport.NotSent):
            d.invoke("run", **args)
    else:
        if drift != "arm":
            d.row[key] = av({**claim, drift: "foreign"})
        for verb in ("run", "cancel-staging"):
            with pytest.raises(ValueError, match="claim"):
                d.invoke(verb, **args)
        d.update.assert_not_called()
    d.send.assert_not_called()


def test_fresh_workload_staging_can_be_cancelled_without_resending(deployed):
    d = deployed
    key, claim = workload_claim(d, "run-arm", {"arm": "candidate"})
    def cancel(**kw):
        acknowledgement = d.invoke("cancel-staging", action="run-arm", flags=["--arm", "candidate"])
        assert acknowledgement["status"] == "not-sent" and acknowledgement["request_sha256"] == claim["request_sha256"]
        assert key in d.update.call_args.kwargs["ExpressionAttributeNames"].values()
        return dict(VersionId="v", ChecksumSHA256=kw["ChecksumSHA256"])
    d.put.side_effect = cancel
    from botocore.exceptions import ClientError
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        d.invoke("run", action="run-arm", flags=["--arm", "candidate"])
    assert d.attempt()["phase"] == "not-sent" and "runner_dispatch" not in d.row
    d.send.assert_not_called()
