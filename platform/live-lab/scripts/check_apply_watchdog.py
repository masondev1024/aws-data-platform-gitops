#!/usr/bin/env python3
"""Confirm the foreground cleanup watchdog is armed for this paid apply."""
import json
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import time

from estimate_session_cost import session_deadline


def private_text(path):
    info = path.lstat()
    if info.st_uid != os.getuid() or not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600:
        raise ValueError(f"expected operator-owned regular 0600 file: {path.name}")
    return path.read_text()


def verify(cfg, directory, run_id, override=None, *, now=None, command=None):
    session = cfg["session_id"]
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,64}", run_id):
        raise ValueError("invalid watchdog run ID")
    prefix = f"deadline-watchdog-{session}-{run_id}"
    record = json.loads(private_text(directory / (prefix + "-status.json")))
    pid = record.get("watchdog_pid")
    if (record.get("status"), record.get("session_id"), record.get("region")) != (
            "active", session, cfg["aws_region"]):
        raise ValueError("watchdog status or identity mismatch")
    if type(pid) is not int or pid <= 1 or private_text(directory / (prefix + ".pid")) != f"{pid}\n":
        raise ValueError("watchdog PID mismatch")
    deadline = record.get("cleanup_deadline_epoch")
    original = session_deadline(cfg)
    now = time.time() if now is None else now
    if (type(deadline) is not int or not cfg["session_started_epoch"] <= now < deadline <= original
            or (override is not None and deadline != min(int(override), original))):
        raise ValueError("watchdog deadline mismatch or cleanup already due")
    if command is None:
        command = subprocess.check_output(["ps", "-ww", "-p", str(pid), "-o", "command="], text=True)
    argv = shlex.split(command)
    script = Path(__file__).with_name("deadline_watchdog.sh").resolve()
    if not (len(argv) == 6 and Path(argv[0]).name == "bash" and argv[1] == str(script) and
            argv[2:5] == ["--armed", session, run_id] and argv[5] == "start"):
        raise ValueError("PID is not the foreground session watchdog")


if __name__ == "__main__":
    try:
        path = Path(sys.argv[1])
        cfg = json.loads(private_text(path))
        verify(cfg, path.parent, os.getenv("LIVE_LAB_RUN_ID", cfg["session_id"]), os.getenv("SESSION_DEADLINE_EPOCH"))
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"BLOCKED: {exc}")
