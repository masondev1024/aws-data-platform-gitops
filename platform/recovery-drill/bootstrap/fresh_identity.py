"""Exact fresh recovery campaigns. This module has no runner or cloud dependencies."""

FRESH_CAMPAIGN = ("example-ab-261130", "pair01")
R2_CAMPAIGN = ("example-r2-261130", "pair01")
R3_CAMPAIGN = ("example-r3-261130", "pair01")
FRESH_CAMPAIGNS = (FRESH_CAMPAIGN, R2_CAMPAIGN, R3_CAMPAIGN)


def is_fresh(c):
    session = c["session"]
    if session not in {name for name, _ in FRESH_CAMPAIGNS}:
        return False
    if (session, c.get("run_id")) not in FRESH_CAMPAIGNS:
        raise ValueError("unexpected run in reserved fresh campaign")
    return True
