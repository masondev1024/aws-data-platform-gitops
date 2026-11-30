"""Budget planning is conservative validation, not an AWS billing hard cap."""
import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import time

import pytest

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location("cost", ROOT / "platform/live-lab/scripts/estimate_session_cost.py")
cost = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(cost)


def test_approved_short_session_fits_with_fx_tax_and_reserve():
    result = cost.estimate(2.5, 200_000, 5.5, 1)
    assert result["planning_total_usd"] == 5.2616
    assert result["planning_total_usd"] * 1600 * 1.1 < 10_000
    assert result["billed_rds_hours"] == 2.5
    items = result["line_items_usd"]
    assert items["Existing NAT gateway processing, 8 GB"] == 0.56
    assert items["Inter-AZ transfer for NAT egress, 8 GB"] == 0.16
    assert items["KMS request allowance"] == 0.03
    assert result["uncertainty_reserve_usd"] == 1
    assert result["price_list_snapshot_date"] == "2026-10-04"


def test_cost_estimator_defaults_to_the_full_session_request_ceiling():
    output = subprocess.run(
        ["python3", str(ROOT / "platform/live-lab/scripts/estimate_session_cost.py")],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    report = json.loads(output)
    assert (report["hours"], report["requests_estimated"]) == (2.5, 200_000)
    assert report["within_budget"]
    assert not cost.estimate(3, 200_000, 5.5, 1)["within_budget"]


@pytest.mark.parametrize("arguments", [(6, 40_000, 5.5, 1), (3, 40_000, 10, 1),
                                        (3, 40_000, 5.5, 0), (float("nan"), 1, 5.5, 1),
                                        (3, 1, float("inf"), 1), (3, True, 5.5, 1)])
def test_unapproved_or_nonfinite_budget_is_rejected(arguments):
    with pytest.raises(ValueError):
        cost.estimate(*arguments)


def test_tiny_run_does_not_escape_rds_minimum_billable_time():
    result = cost.estimate(0.01, 0, 5.5, 1)
    assert result["billed_rds_hours"] == pytest.approx(1 / 6)
    assert result["billed_alb_hours"] == 1


def test_prepare_records_current_plan_and_checks_cost_before_aws():
    source = (ROOT / "platform/live-lab/scripts/prepare_session.sh").read_text()
    assert source.index("estimate_session_cost.py") < source.index("sts get-caller-identity")
    assert 'SESSION_REQUESTS="${SESSION_REQUESTS:-200000}"' in source
    assert '"max_session_hours": float(os.environ["LIVE_LAB_HOURS"])' in source
    assert '"cost_budget_usd": float(os.environ["LIVE_LAB_BUDGET"])' in source
    assert 'SESSION_HOURS="${SESSION_HOURS:-2.5}"' in source
    assert '"session_started_epoch": int(' in source


START = 1_800_000_000
DEADLINE = START + 5400


def test_session_deadline_is_absolute_and_rounds_fractional_seconds_down():
    assert cost.session_deadline({"session_started_epoch": START, "max_session_hours": 2.5}) == DEADLINE
    assert cost.session_deadline({"session_started_epoch": START, "max_session_hours": 1.0001}) == START


@pytest.mark.parametrize("values", [
    {}, {"max_session_hours": 2.5}, {"session_started_epoch": START},
    *({"session_started_epoch": value, "max_session_hours": 2.5} for value in (True, 0, -1, "123", 1.5)),
    *({"session_started_epoch": START, "max_session_hours": value}
      for value in (True, "2.5", 0.9, 3.1, float("nan"), float("inf"))),
])
def test_invalid_deadline_inputs_fail_closed(values):
    with pytest.raises(ValueError):
        cost.session_deadline(values)


@pytest.fixture
def watchdog(tmp_path):
    """Exercise the actual foreground shell and status writer; all external calls are stubs."""
    scripts = tmp_path / "platform/live-lab/scripts"
    evidence = scripts.parent / "evidence"
    bin_dir = tmp_path / "bin"
    for directory in (scripts, evidence, bin_dir):
        directory.mkdir(parents=True)
    for name in ("deadline_watchdog.sh", "live_lab_lifecycle.py", "estimate_session_cost.py", "check_apply_watchdog.py"):
        shutil.copy(ROOT / "platform/live-lab/scripts" / name, scripts / name)
    stubs = {
        "git": 'echo "$LAB_TEST_ROOT"',
        "aws": 'echo "$EXPECTED_ACCOUNT_ID"',
        "date": 'cat "$LAB_TEST_ROOT/clock"',
        "caffeinate": 'exec /bin/sleep 30',
        "sleep": '''
            printf '%s\\n' "$1" >> "$LAB_TEST_ROOT/sleeps"
            while [ -f "$LAB_TEST_ROOT/pause" ]; do /bin/sleep 0.02; done
            echo "$(( $(cat "$LAB_TEST_ROOT/clock") + $1 ))" > "$LAB_TEST_ROOT/clock"
        ''',
    }
    for name, body in stubs.items():
        path = bin_dir / name
        path.write_text("#!/bin/sh\n" + body + "\n")
        path.chmod(0o700)
    (scripts / "teardown_live_lab.sh").write_text(
        'set -eu\n'
        'test "$TEARDOWN_CONFIRM" = "destroy-${SESSION_ID}-${AWS_REGION}"\n'
        'echo "$(cat "$LAB_TEST_ROOT/clock")" >> "$LAB_TEST_ROOT/attempts"\n'
        'test ! -f "$LAB_TEST_ROOT/fail"\n'
    )
    values = dict(aws_account_id="123456789012", aws_region="ap-northeast-2", session_id="budget-test",
                  approval_id="SS0-20261123-test", cost_budget_usd=5.5, max_session_hours=2.5,
                  session_started_epoch=START)
    source = evidence / "session.tfvars.json"
    source.write_text(json.dumps(values))
    source.chmod(0o600)
    env = dict(os.environ, PATH=f"{bin_dir}:{os.environ['PATH']}", LAB_TEST_ROOT=str(tmp_path),
               AWS_PROFILE="mock", AWS_REGION=values["aws_region"], EXPECTED_ACCOUNT_ID=values["aws_account_id"],
               SESSION_ID=values["session_id"], APPROVAL_ID=values["approval_id"], LIVE_LAB_RUN_ID="run1",
               KUBE_CONTEXT="mock", LIVE_LAB_TFVARS=str(source))
    env.pop("SESSION_DEADLINE_EPOCH", None)
    (tmp_path / "clock").write_text(str(DEADLINE - 7))
    return (["bash", str(scripts / "deadline_watchdog.sh")], env,
            evidence / "deadline-watchdog-budget-test-run1-status.json")


def test_foreground_watchdog_publishes_matching_process_after_arming(watchdog, tmp_path):
    command, env, status = watchdog
    env["SESSION_DEADLINE_EPOCH"] = str(DEADLINE + 5000)
    pause = tmp_path / "pause"
    pause.touch()
    with subprocess.Popen(command, env=env, cwd=tmp_path, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as process:
        try:
            timeout = time.monotonic() + 8
            while not (tmp_path / "sleeps").exists():
                assert process.poll() is None and time.monotonic() < timeout
                time.sleep(0.02)
            report = json.loads(status.read_text())
            pid = int(status.with_name("deadline-watchdog-budget-test-run1.pid").read_text())
            assert report["status"] == "active" and report["session_id"] == env["SESSION_ID"]
            assert report["region"] == env["AWS_REGION"]
            assert type(report["watchdog_pid"]) is type(report["cleanup_deadline_epoch"]) is int
            assert report["watchdog_pid"] == process.pid == pid
            assert report["cleanup_deadline_epoch"] == DEADLINE
            assert status.stat().st_mode & 0o777 == 0o600
            argv = subprocess.check_output(["ps", "-ww", "-p", str(pid), "-o", "command="], text=True)
            assert argv.strip().endswith(f"{command[1]} --armed budget-test run1 start")
            # Use the apply-side verifier against the real process and protected files.
            subprocess.run(["python3", "-c", """
import json, os
from pathlib import Path
from check_apply_watchdog import verify
path = Path(os.environ["LIVE_LAB_TFVARS"])
verify(json.loads(path.read_text()), path.parent, os.environ["LIVE_LAB_RUN_ID"],
       os.environ["SESSION_DEADLINE_EPOCH"], now=int(Path(os.environ["LAB_TEST_ROOT"], "clock").read_text()))
"""], cwd=Path(command[1]).parent, env=env, check=True, timeout=8)
            other = subprocess.run(command + ["--wait"], env=env, cwd=tmp_path, capture_output=True,
                                   text=True, timeout=8)
            assert other.returncode and "already running" in other.stderr
            assert json.loads(status.read_text()) == report
        finally:
            pause.unlink(missing_ok=True)
            _, stderr = process.communicate(timeout=8)
        assert process.returncode == 0, stderr
    assert (tmp_path / "sleeps").read_text().splitlines() == ["7"]
    assert (tmp_path / "attempts").read_text().splitlines() == [str(DEADLINE)]
    assert json.loads(status.read_text())["status"] == "completed"


@pytest.mark.parametrize(("elapsed", "sleeps"), [(0, [300] * 12), (3597, [3]), (4000, [])])
def test_due_watchdog_attempts_cleanup_and_bounds_failed_retries(watchdog, tmp_path, elapsed, sleeps):
    command, env, status = watchdog
    (tmp_path / "clock").write_text(str(DEADLINE + elapsed))
    (tmp_path / "fail").touch()
    result = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, text=True, timeout=8)
    assert result.returncode == 2 and "CRITICAL" in result.stderr
    assert json.loads(status.read_text())["status"] == "incomplete"
    assert [int(x) for x in (tmp_path / "attempts").read_text().splitlines()] == (
        list(range(DEADLINE + elapsed, DEADLINE + 3600, 300)) or [DEADLINE + elapsed])
    log = tmp_path / "sleeps"
    assert ([int(x) for x in log.read_text().splitlines()] if log.exists() else []) == sleeps


def test_wait_recovery_preserves_earlier_cutoff_without_new_apply_readiness(watchdog, tmp_path):
    command, env, status = watchdog
    earlier = DEADLINE - 5
    status.write_text(json.dumps(dict(status="active", session_id=env["SESSION_ID"], region=env["AWS_REGION"],
                                      cleanup_deadline_epoch=earlier, watchdog_pid=1)))
    pause = tmp_path / "pause"
    pause.touch()
    with subprocess.Popen(command + ["--wait"], env=env, cwd=tmp_path) as process:
        try:
            timeout = time.monotonic() + 8
            while not (tmp_path / "sleeps").exists():
                assert process.poll() is None and time.monotonic() < timeout
                time.sleep(0.02)
            report = json.loads(status.read_text())
            assert report["status"] == "waiting" and report["cleanup_deadline_epoch"] == earlier
        finally:
            pause.unlink(missing_ok=True)
            process.wait(timeout=8)
    assert process.returncode == 0 and (tmp_path / "attempts").read_text().strip() == str(earlier)


@pytest.mark.parametrize(("overrides", "arguments", "error"), [
    ({"session_started_epoch": DEADLINE + 1}, [], "in the future"),
    ({"cost_budget_usd": 4.5}, [], "exceeds the approved budget"),
    ({"max_session_hours": 3}, [], "exceeds the approved budget"),
    ({"session_id": "another-session"}, [], "scope"),
    ({}, ["--armed", "budget-test", "another-run", "start"], "arguments"),
])
def test_invalid_watchdog_cannot_publish_readiness_or_teardown(watchdog, tmp_path, overrides, arguments, error):
    command, env, status = watchdog
    source = Path(env["LIVE_LAB_TFVARS"])
    source.write_text(json.dumps({**json.loads(source.read_text()), **overrides}))
    result = subprocess.run(command + arguments, cwd=tmp_path, env=env, capture_output=True, text=True, timeout=8)
    assert result.returncode and error in result.stderr
    assert not status.exists() and not (tmp_path / "attempts").exists()


def test_failed_atomic_status_publication_keeps_previous_record(tmp_path, monkeypatch):
    spec = importlib.util.spec_from_file_location("lifecycle", ROOT / "platform/live-lab/scripts/live_lab_lifecycle.py")
    lifecycle = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(lifecycle)
    path = tmp_path / "status.json"
    lifecycle.write_status(str(path), "incomplete", "previous", "budget-test", "ap-northeast-2")
    previous = path.read_bytes()

    def fail_before_rename(temp, destination):
        assert destination == path and path.read_bytes() == previous
        pending = json.loads(temp.read_text())
        assert (pending["status"], pending["watchdog_pid"], pending["cleanup_deadline_epoch"]) == ("active", 321, DEADLINE)
        assert temp.parent == path.parent and temp.stat().st_mode & 0o777 == 0o600
        raise OSError("injected status replacement failure")

    monkeypatch.setattr(lifecycle.os, "replace", fail_before_rename)
    with pytest.raises(OSError, match="injected"):
        lifecycle.write_status(str(path), "active", "armed", "budget-test", "ap-northeast-2", DEADLINE, 321)
    assert path.read_bytes() == previous and list(tmp_path.iterdir()) == [path]
