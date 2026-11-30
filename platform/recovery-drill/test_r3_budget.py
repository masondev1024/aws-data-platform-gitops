from decimal import Decimal as D
import pytest

from budget import BudgetExceeded, deadlines, estimate, r3_cost_bound


def cost(today="0", **overrides):
    args = dict(prior_usd=D("1.50"), r1_allowance_usd=D("4.50"),
                r2_upper_usd=D("1.50"), today_usd=D(today))
    return r3_cost_bound(**{**args, **overrides})


def test_current_and_archived_hard_deadlines():
    start = 1796019999
    assert deadlines(start) == (start+21600, start+28800)
    assert deadlines(1795996800) == (1796025600, 1796032800)
    assert estimate()["total_hours_including_cleanup"] == 8
    assert estimate()["usage_usd"] == "19.7339"
    assert estimate(hours=10)["usage_usd"] == "23.3230"


def test_overlapping_receipts_and_ce_get_one_reserve():
    base = cost()
    assert base["reserve_usd"] == "8.00"
    assert base["cumulative_planning_krw"] == 63252
    assert cost("4")["cumulative_planning_usd"] == base["cumulative_planning_usd"]
    assert D(cost("7")["covered_today_usd"]) == D("7")+D("19.7339")


def test_live_ce_supersedes_the_envelope_without_adding_r3_twice():
    base = cost("7")
    assert cost("19", admitted_today_usd=D("7"))["cumulative_planning_usd"] == base["cumulative_planning_usd"]
    actual = cost("27", admitted_today_usd=D("7"))
    assert D(actual["covered_today_usd"]) == D("27")
    with pytest.raises(BudgetExceeded, match="exceeds") as exc:
        cost("50", admitted_today_usd=D("7"))
    assert exc.value.report["headroom_krw"] < 0


@pytest.mark.parametrize("bad", [0.1, False, D("NaN"), D("Infinity"), D("-1")])
def test_invalid_ce_does_not_open_gate(bad):
    with pytest.raises(ValueError):
        cost(today_usd=bad)
