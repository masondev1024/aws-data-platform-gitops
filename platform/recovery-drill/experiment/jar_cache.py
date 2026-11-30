"""Verify the managed Spark connector cache on the private runner before traffic."""
import hashlib
import json
from pathlib import Path

ADAPTER = Path(__file__).resolve().parents[1] / "managed-data" / "adapter.py"


def bundled_jars(directory=None):
    """Check the restored connectors before either arm starts traffic."""
    if directory is None:
        directory = Path(__file__).resolve().parent / "payload" / "jars"
    pins = json.loads(ADAPTER.with_name("jars.lock.json").read_bytes())
    if directory.is_symlink() or {p.name for p in directory.iterdir()} != {p["name"] for p in pins}:
        raise ValueError("runner bundle differs from the managed JAR inventory")
    for pin in pins:
        path = directory / pin["name"]
        if path.is_symlink() or not path.is_file():
            raise ValueError("expected a bundled regular JAR: " + pin["name"])
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != pin["sha256"]:
                raise ValueError("bundled JAR digest differs: " + pin["name"])
    return directory
