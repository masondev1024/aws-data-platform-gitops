"""Exercise the actual transport and conditional writes with no network access."""
import copy
import hashlib
import json
import sys
from pathlib import Path

import pytest
from boto3.dynamodb.types import TypeDeserializer, TypeSerializer
from botocore.exceptions import ClientError

sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_bootstrap import ID, NODE, provision
import transport


TOKEN = "a" * 32
KEY = "runner_attempt_" + TOKEN
ACTION = "app-prepare"


def conditional_write(row, *, ExpressionAttributeNames, ExpressionAttributeValues, ConditionExpression,
                      UpdateExpression, **kwargs):
    """Evaluate the narrow DynamoDB grammar used by dispatch_cas against current state."""
    names, values = ExpressionAttributeNames, ExpressionAttributeValues
    for clause in ConditionExpression.split(" AND "):
        if clause.startswith("attribute_not_exists("):
            key = clause.removeprefix("attribute_not_exists(").removesuffix(")")
            ok = names[key] not in row
        else:
            key, expected = clause.split("=")
            ok = row.get(names[key]) == values[expected]
        if not ok:
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
    if UpdateExpression.startswith("SET "):
        assign, _, remove = UpdateExpression.removeprefix("SET ").partition(" REMOVE ")
        for pair in assign.split(", "):
            key, val = pair.split("=")
            row[names[key]] = copy.deepcopy(values[val])
    else:
        remove = UpdateExpression.removeprefix("REMOVE ")
    if remove:
        row.pop(names[remove], None)


class Dispatch:
    def __init__(self, env):
        self.c, self.row, self.clients = env.c, env.row, env.clients
        self.row.update(application_intent={"BOOL": True}, bootstrap_id={"S": self.c["bootstrap_id"]})
        self.update = self.clients["dynamodb"].update_item
        self.update.side_effect = lambda **kw: conditional_write(self.row, **kw)
        self.send = self.clients["ssm"].send_command
        self.put = self.clients["s3"].put_object
        req = transport.request(self.c, ACTION)
        self.digest = hashlib.sha256(json.dumps(req, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        self.receipt = dict(status="not-sent", action=ACTION, request_sha256=self.digest, runner_id=NODE, attempt_token=TOKEN)
        self.base = dict(attempt_token=TOKEN, action=ACTION, request_sha256=self.digest, runner_id=NODE,
                         foundation_id=self.c["stack_id"], bootstrap_id=self.c["bootstrap_id"],
                         managed_data_id=env.data_id, checkout_sha256=self.c["checkout_sha256"])

    def argv(self, verb, action=ACTION, token=TOKEN, flags=()):
        args = [verb, "--contract", "installed.json"]
        if verb in ("run", "cancel-staging"):
            args.extend([action, "--attempt-token", token])
            if verb == "run":
                args.append("--async")
        return args + list(flags)

    def invoke(self, verb, *args, **kwargs):
        return transport.main(transport.parser().parse_args(self.argv(verb, *args, **kwargs)))

    def attempt(self):
        return TypeDeserializer().deserialize(self.row[KEY])


@pytest.fixture
def dispatch(provision, monkeypatch):
    monkeypatch.setattr(transport, "runner_instance", lambda *args: ({"RunnerInstanceId": NODE}, {}))
    return Dispatch(provision)


def test_cancel_before_acquire_is_single_use_even_if_sender_read_old_row(dispatch, capsys):
    d = dispatch
    stale = copy.deepcopy(d.row)
    for _ in range(2):
        with pytest.raises(SystemExit) as stopped:
            transport.cli(d.argv("cancel-staging"))
        output = capsys.readouterr()
        assert stopped.value.code == 75 and len(output.out.splitlines()) == 1 and json.loads(output.out) == d.receipt
    assert d.attempt() == dict(d.base, phase="not-sent") and "runner_dispatch" not in d.row
    d.clients["dynamodb"].get_item.return_value = {"Item": stale}
    d.clients["dynamodb"].get_item.side_effect = None
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        d.invoke("run")
    d.put.assert_not_called()
    d.send.assert_not_called()


def test_staging_failure_returns_exact_stdout_and_new_attempt_can_run(dispatch, capsys):
    d = dispatch
    put = d.put.side_effect
    d.put.side_effect = TimeoutError("upload may have completed")
    with pytest.raises(SystemExit) as failure:
        transport.cli(d.argv("run"))
    output = capsys.readouterr()
    assert failure.value.code == 75 and len(output.out.splitlines()) == 1 and json.loads(output.out) == d.receipt
    assert d.attempt() == dict(d.base, phase="not-sent") and "runner_dispatch" not in d.row
    d.send.assert_not_called()
    with pytest.raises(ValueError):
        d.invoke("cancel-staging", action="app-plan")
    d.put.side_effect = put
    assert d.invoke("run", token="b"*32)["command_id"] == ID
    assert d.attempt()["phase"] == "not-sent"
    d.send.assert_called_once()


def test_cancel_during_upload_prevents_late_promotion(dispatch):
    d = dispatch
    put = d.put.side_effect
    def racing(**kwargs):
        assert d.attempt() == dict(d.base, phase="staging")
        assert d.invoke("cancel-staging") == d.receipt
        return put(**kwargs)
    d.put.side_effect = racing
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        d.invoke("run")
    assert d.attempt() == dict(d.base, phase="not-sent")
    assert d.invoke("cancel-staging") == d.receipt
    d.send.assert_not_called()


@pytest.mark.parametrize("lost_at", ["promotion", "ssm", "terminal"])
def test_promoted_attempt_never_becomes_not_sent(dispatch, lost_at):
    d = dispatch
    prior = {}
    def writes(**kwargs):
        conditional_write(d.row, **kwargs)
        phase = d.attempt()["phase"]
        if phase == "staging":
            prior.update(copy.deepcopy(d.row))
        if (phase, lost_at) in {("sending", "promotion"), ("sent", "terminal")}:
            raise TimeoutError("lost committed update response")
    d.update.side_effect = writes
    if lost_at == "ssm":
        d.send.side_effect = TimeoutError("ambiguous SSM response")
    with pytest.raises((ClientError, TimeoutError)):
        d.invoke("run")
    assert d.attempt()["phase"] == ("sent" if lost_at == "terminal" else "sending")
    assert d.send.call_count == int(lost_at != "promotion")
    with pytest.raises(ValueError, match="promoted"):
        d.invoke("cancel-staging")
    # A stale read from before promotion may try a cancellation CAS after lease release.
    d.clients["dynamodb"].get_item.side_effect = lambda **kwargs: {"Item": copy.deepcopy(prior)}
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        d.invoke("cancel-staging")
    if lost_at == "terminal":
        assert "runner_dispatch" not in d.row and d.attempt()["command_id"] == ID


def test_adopting_known_command_persists_generation_and_command_after_lease_release(dispatch):
    d = dispatch
    d.send.side_effect = TimeoutError("SSM accepted but caller lost reply")
    with pytest.raises(TimeoutError):
        d.invoke("run")
    ssm_args = d.send.call_args.kwargs
    assert ssm_args["Comment"] == "rd-dispatch-"+TOKEN
    command = {k: ssm_args[k] for k in ("Comment", "InstanceIds", "DocumentName", "DocumentVersion", "Parameters")}
    command["CommandId"] = ID
    listed = d.clients["ssm"].list_commands
    for change in ({"Comment":"rd-dispatch-"+"b"*32}, {"InstanceIds":[]}, {"DocumentVersion":"2"},
                   {"Parameters":{**command["Parameters"], "Version":["other"]}}):
        listed.return_value = {"Commands":[{**command, **change}]}
        with pytest.raises(ValueError, match="differs"):
            d.invoke("reconcile-dispatch", flags=["--command-id", ID])
        assert d.attempt() == dict(d.base, phase="sending")
    listed.return_value = {"Commands":[command]}
    assert d.invoke("reconcile-dispatch", flags=["--command-id", ID]) == {
        "status":"dispatch-reconciled", "command_id":ID, "runner_id":NODE}
    assert d.attempt() == dict(d.base, phase="sent", command_id=ID) and "runner_dispatch" not in d.row
    with pytest.raises(ValueError, match="promoted"):
        d.invoke("cancel-staging")
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        d.invoke("run")
    d.send.assert_called_once()
    d.put.assert_called_once()


def resumed(d):
    av = TypeSerializer().serialize
    data_id = d.base["managed_data_id"]
    fence = dict(phase="resumed", instance_id=NODE, root_volume_id="vol-"+"e"*17, history_sha256="d"*64,
                 checkout_sha256=d.c["checkout_sha256"], install_command_id=ID, probe_command_id=ID[:-1]+"0",
                 foundation_id=d.c["stack_id"], bootstrap_id=d.c["bootstrap_id"], managed_data_id=data_id)
    proof = {k:v for k,v in fence.items() if k not in ("phase","managed_data_id","instance_id")}
    proof["runner_id"] = NODE
    for comp in ("bootstrap", "managed_data"):
        repair = dict(phase="bound", new_id=fence[comp+"_id"], foundation_id=fence["foundation_id"])
        if comp == "managed_data":
            repair["post_probe_evidence"] = proof
        d.row[comp+"_repair"] = av(repair)
    d.row.update(runner_fence=av(fence), runner_provisioned=av(True), checkout_sha256=av(fence["checkout_sha256"]))


@pytest.mark.parametrize("problem", ["stopping", "stopped", "resuming", "missing fence", "provisioned", "intent", "sha",
                                     "generation", "history", "probe id", "root"])
def test_resume_admission_required_even_for_probe(dispatch, problem):
    d = dispatch
    resumed(d)
    if problem in ("stopping", "stopped", "resuming"):
        d.row["runner_fence"]["M"]["phase"] = {"S":problem}
    elif problem == "missing fence":
        del d.row["runner_fence"]
    elif problem == "generation":
        d.row["bootstrap_repair"]["M"]["new_id"] = {"S":"old"}
    elif problem in ("history","probe id","root"):
        key = {"history":"history_sha256", "probe id":"probe_command_id", "root":"root_volume_id"}[problem]
        del d.row["managed_data_repair"]["M"]["post_probe_evidence"]["M"][key]
    else:
        del d.row[{"provisioned":"runner_provisioned","intent":"application_intent","sha":"checkout_sha256"}[problem]]
    with pytest.raises(ValueError):
        d.invoke("run", action="probe")
    d.put.assert_not_called()
    d.send.assert_not_called()


def test_fully_admitted_resumed_app_dispatches_and_data_later_is_supported(dispatch):
    d = dispatch
    resumed(d)
    assert d.invoke("run")["command_id"] == ID
    for key in ("runner_fence","managed_data_id","managed_data_repair","managed_data_intent","managed_data_template_sha256"):
        d.row.pop(key)
    assert d.invoke("run", token="b"*32)["command_id"] == ID
    assert "managed_data_id" not in TypeDeserializer().deserialize(d.row["runner_attempt_"+"b"*32])


def test_cold_cancel_read_before_send_cannot_tombstone_after_acceptance(dispatch):
    d = dispatch
    empty = copy.deepcopy(d.row)
    assert d.invoke("run") == {"status":"submitted", "command_id":ID, "runner_id":NODE}
    assert "runner_dispatch" not in d.row
    d.clients["dynamodb"].get_item.side_effect = lambda **kwargs: {"Item": copy.deepcopy(empty)}
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        d.invoke("cancel-staging")
    assert d.attempt() == dict(d.base, phase="sent", command_id=ID)
    d.send.assert_called_once()


def test_sending_witness_blocks_cancel_even_without_a_lease(dispatch):
    d = dispatch
    d.send.side_effect = TimeoutError("remote outcome unknown")
    with pytest.raises(TimeoutError):
        d.invoke("run")
    del d.row["runner_dispatch"]  # Simulate an independent loss of the lease.
    with pytest.raises(ValueError, match="promoted"):
        d.invoke("cancel-staging")
    with pytest.raises(ClientError, match="ConditionalCheckFailed"):
        d.invoke("run")
    assert d.attempt() == dict(d.base, phase="sending")
    d.send.assert_called_once()


def test_attempts_do_not_cross_replacement_generations(dispatch):
    d = dispatch
    assert d.invoke("cancel-staging") == d.receipt
    d.row["managed_data_id"] = {"S":d.base["managed_data_id"][:-1]+"e"}
    with pytest.raises(ValueError, match="differently bound"):
        d.invoke("cancel-staging")
    assert d.attempt() == dict(d.base, phase="not-sent")
    d.send.assert_not_called()
