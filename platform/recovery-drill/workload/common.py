"""Identity, bounded workload plan, and private evidence files for the drill."""

from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import time

SIZE = 100
TOTAL = SIZE * SIZE
EVENT = "raffle.entry.accepted.v1"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def valid_run(run):
    require(isinstance(run, str) and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,39}", run),
            "run-id must be 1-40 lowercase letters, digits or hyphens")
    return run


def prefix(session, run, arm):
    valid_run(session)
    valid_run(run)
    require(arm in ("baseline", "candidate"), "unknown arm")
    return "rd" + hashlib.sha256((session + "/" + run).encode()).hexdigest()[:20] + arm[0]


def pair(sequence):
    """All 100x100 pairs once; successive users start at different items."""
    turn, user = divmod(sequence, SIZE)
    return user + 1, (turn + user) % SIZE + 1


def logical_id(user, item):
    return (user - 1) * SIZE + item


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest(data):
    return hashlib.sha256(data).hexdigest()


@lru_cache(maxsize=1)
def boot_id():
    if sys.platform == "darwin":
        return subprocess.check_output(["sysctl", "-n", "kern.bootsessionuuid"], text=True).strip()
    return Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def stamp():
    return {"boot_id": boot_id(), "mono_ns": time.monotonic_ns(),
            "utc": datetime.now(timezone.utc).isoformat(timespec="microseconds")}


def write_once(path, data, *, derived=False):
    """Publish complete files atomically. Only regenerable projections can replace a prior file."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as file:
        tmp = Path(file.name)
        try:
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
            if derived:
                os.replace(tmp, path)
            else:
                os.link(tmp, path)
        finally:
            tmp.unlink(missing_ok=True)


def write_matching(path, data):
    try:
        write_once(path, data)
    except FileExistsError:
        require(path.read_bytes() == data, "existing immutable evidence differs")


def save(path, data):
    write_once(path, (canonical(data) + "\n").encode())


def load(path):
    return json.loads(path.read_text())


def journal(path):
    return os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w", buffering=1)
