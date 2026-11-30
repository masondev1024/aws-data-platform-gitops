"""Isolation between the two funded fresh campaigns; no AWS clients are constructed."""
from copy import deepcopy

import pytest

from test_fresh_transport import ACTION, ID, NODE, admitted, av, fresh, provision, transport
from bootstrap import fresh_identity
from budget import deadlines


@pytest.mark.parametrize("session,run,expected", [
    ("example-ab-261130", "pair01", True), ("example-r2-261130", "pair01", True),
    ("example-ab-261124", "pair01", False), ("example-r2-261130-other", "pair01", False),
    ("example-r2-26113", "pair01", False), ("example-R2-261130", "pair01", False),
])
def test_identity_is_an_exact_shared_classifier(session, run, expected):
    assert transport.FRESH_CAMPAIGN == ("example-ab-261130", "pair01")
    assert transport.is_fresh is fresh_identity.is_fresh
    assert transport.is_fresh({"session": session, "run_id": run}) is expected


@pytest.mark.parametrize("campaign", [transport.FRESH_CAMPAIGN, transport.R2_CAMPAIGN])
@pytest.mark.parametrize("fields", [{}, {"run_id": None}, {"run_id": "pair02"}])
def test_reserved_session_never_falls_back(campaign, fields):
    with pytest.raises(ValueError, match="unexpected run"):
        transport.is_fresh({"session": campaign[0], **fields})


@pytest.mark.parametrize("provision", [transport.R2_CAMPAIGN], indirect=True)
class TestR2:
    def test_deadline_is_inherited_before_any_cloud_access(self, fresh):
        d = fresh
        assert deadlines(d.c["start_epoch"]) == (1796025600, 1796032800)
        for patch in ({"start_epoch": 1795996801}, {"approval": "SS0-20261130-example-r1"},
                      {"run_id": "pair02"}):
            original = d.c.copy()
            d.c.update(patch)
            with pytest.raises(ValueError):
                d.invoke("run")
            d.c.update(original)
        d.clients["sts"].get_caller_identity.assert_not_called()
        d.send.assert_not_called()

    @pytest.mark.parametrize("field", ["session_id", "foundation_id", "run_id"])
    def test_rejects_crossed_registry_identity(self, fresh, field):
        d = fresh
        d.row[field] = av({"session_id": transport.FRESH_CAMPAIGN[0],
                           "foundation_id": d.c["stack_id"].replace(d.c["session"], transport.FRESH_CAMPAIGN[0]),
                           "run_id": "pair02"}[field])
        with pytest.raises(ValueError, match="registration"):
            d.invoke("run")
        get = d.clients["dynamodb"].get_item.call_args.kwargs
        assert get["TableName"] == "drill-control-example-r2-261130" and get["Key"] == {"session_id": av(d.c["session"])}
        d.update.assert_not_called()
        d.send.assert_not_called()

    @pytest.mark.parametrize("field", ["bootstrap_id", "managed_data_id", "application_policy_id", "control_id", "timer_id"])
    def test_r1_component_cannot_be_adopted_even_if_row_agrees(self, fresh, field):
        d = fresh
        d.c[field] = d.c[field].replace(d.c["session"], transport.FRESH_CAMPAIGN[0])
        d.row[field] = av(d.c[field])
        with pytest.raises(ValueError, match="foreign"):
            transport.main(transport.parser().parse_args(["provision", "--contract", "r2.json"]))
        d.put.assert_not_called()
        d.send.assert_not_called()

    @pytest.mark.parametrize("field", ["fresh_probe_command_id", "runner_attempt_"+"a"*32, "workload_run_arm_candidate"])
    def test_provision_refuses_partial_history(self, fresh, field):
        d = fresh
        d.row[field] = av(ID)
        with pytest.raises(ValueError, match="prior runner work"):
            transport.main(transport.parser().parse_args(["provision", "--contract", "r2.json"]))
        d.put.assert_not_called()
        d.send.assert_not_called()

    def test_probe_refuses_an_r1_provision_even_on_same_node(self, fresh):
        d = fresh
        d.row["fresh_provision_command_id"] = av(ID)
        d.clients["ssm"].list_commands.return_value = {"Commands": [
            dict(CommandId=ID, InstanceIds=[NODE], DocumentVersion="1", DocumentName="drill-bootstrap-example-ab-261130")
        ]}
        with pytest.raises(ValueError, match="different target"):
            transport.main(transport.parser().parse_args(["run", "probe", "--contract", "r2.json"]))
        d.put.assert_not_called()
        d.send.assert_not_called()

    def test_app_rejects_genuine_seal_from_other_session(self, admitted):
        d = admitted
        journal = deepcopy(d.journal)
        history = journal["binding"]["history"]
        history["session_id"] = transport.FRESH_CAMPAIGN[0]
        for field in ("foundation_id", "bootstrap_id", "document_name"):
            history[field] = history[field].replace(d.c["session"], history["session_id"])
        del history["history_sha256"]
        history["history_sha256"] = transport.canonical_sha(history)
        d.row["application_steps"] = av(journal)
        with pytest.raises(ValueError, match="install and probe"):
            d.invoke("run", action=ACTION)
        d.update.assert_not_called()
        d.send.assert_not_called()

    def test_reconcile_cannot_bind_r1_command_to_an_r2_lease(self, fresh):
        d = fresh
        d.send.side_effect = TimeoutError("lost acknowledgement")
        with pytest.raises(TimeoutError):
            transport.main(transport.parser().parse_args(["provision", "--contract", "r2.json", "--async"]))
        command = dict(d.send.call_args.kwargs, CommandId=ID, DocumentName="drill-bootstrap-example-ab-261130")
        calls_before_reconcile = d.update.call_count
        d.clients["ssm"].list_commands.return_value = {"Commands": [command]}
        with pytest.raises(ValueError, match="differs"):
            d.invoke("reconcile-dispatch", flags=["--command-id", ID])
        assert d.row["runner_dispatch"]["M"]["phase"] == av("sending")
        assert "fresh_provision_command_id" not in d.row
        assert d.update.call_count == calls_before_reconcile
        d.send.assert_called_once()
