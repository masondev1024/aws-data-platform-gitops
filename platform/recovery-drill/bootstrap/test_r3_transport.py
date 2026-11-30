"""Keep the third campaign separate from prior command and component generations."""
import sys
from pathlib import Path
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import transport
from control import R3_APPROVAL, R2_ACCOUNT
from test_fresh_transport import av


def contract():
    session, run = transport.R3_CAMPAIGN
    c = dict(session=session, run_id=run, approval=R3_APPROVAL, account=R2_ACCOUNT,
             start_epoch=1796020000, usdkrw=1600, bundle_version="v3")
    for field, component in (("stack_id", "foundation"), ("control_id", "control"), ("timer_id", "timer"),
                             ("bootstrap_id","bootstrap"), ("managed_data_id","managed-data"),
                             ("application_policy_id","app-iam")):
        c[field] = f"arn:aws:cloudformation:ap-northeast-2:{c['account']}:stack/drill-{component}-{session}/00000001-aaaa-aaaa-aaaa-000000000001"
    return c


def registration(c):
    return {**{k:av(True) for k in transport.COMPONENT_INTENTS}, "state":av("armed"),
            **{k:av(c[k]) for k in ("bootstrap_id","managed_data_id","application_policy_id","bundle_version")}}


def test_only_new_session_and_run_are_admitted():
    c = contract()
    assert transport.is_fresh(c)
    with pytest.raises(ValueError):
        transport.is_fresh({**c,"run_id":"pair02"})
    transport.validate_identity(c)
    for changed in ({"approval":transport.R1_APPROVAL},{"start_epoch":transport.R2_START_EPOCH}):
        with pytest.raises(ValueError):
            transport.validate_identity({**c,**changed})


@pytest.mark.parametrize("key", ["stack_id","managed_data_id","control_id","timer_id","bootstrap_id","application_policy_id"])
def test_mixed_component_blocked(key):
    c = contract()
    transport.fresh_generation(c,registration(c))
    c[key] = c[key].replace(c["session"],transport.R2_CAMPAIGN[0])
    with pytest.raises(ValueError,match="foreign"):
        transport.fresh_generation(c,registration(c))


def test_reused_command_blocks_fresh_bootstrap():
    c=contract()
    row=registration(c)
    transport.allow_dispatch(c,row,"node","provision")
    with pytest.raises(ValueError):
        transport.allow_dispatch(c,{**row,"fresh_probe_command_id":av("prior")},"node","provision")
