"""Build the Spark helper ZIP and verify the runner's generated (Git-ignored) assets."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import stat
import tempfile
from urllib.request import urlopen
import zipfile


DRILL = Path("platform/recovery-drill")
ROOT = Path(__file__).resolve().parents[3]
PAYLOAD = DRILL / "experiment/payload"
LOCK_SHA = "141d515303118291fa70a745806b395d807a0ea4cf52bbac3bdca3b7e513ee84"
HELPER_SHA = "0e53a1b9b3feaf3e3019f36abb671814e5a3b8a1fb602fc0e469b532b257f150"
HELPERS = ("raffle_contract.py", "d2c_contract.py", "lakehouse/__init__.py",
           "lakehouse/d2c_iceberg_stream.py", "lakehouse/raffle_iceberg.py",
           "lakehouse/raffle_recovery.py", "lakehouse/raffle_athena_mart.py")
MAX_BYTES = 32 * 1024 * 1024


def regular_bytes(path):
    if path.resolve() != path:
        raise ValueError(f"unexpected asset symlink: {path.name}")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_BYTES:
            raise ValueError(f"invalid asset type or size: {path.name}")
        return stream.read(MAX_BYTES + 1)


def checked(data, sha, name):
    if hashlib.sha256(data).hexdigest() != sha:
        raise ValueError(f"asset SHA-256 differs: {name}")
    return data


def pins(root):
    path = root / DRILL / "managed-data/jars.lock.json"
    return json.loads(checked(regular_bytes(path), LOCK_SHA, path.name))


def build_helpers(root):
    result = io.BytesIO()
    with zipfile.ZipFile(result, "w") as archive:
        for name in HELPERS:
            info = zipfile.ZipInfo(name, date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            data = regular_bytes(root / DRILL / "experiment/helpers" / name)
            archive.writestr(info, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
    return checked(result.getvalue(), HELPER_SHA, "helpers.zip")


def runner_assets(root):
    """The packer and checkout digest consume the very bytes that passed verification."""
    root = Path(root).resolve()
    lock = pins(root)
    build_helpers(root)
    jars = root / PAYLOAD / "jars"
    if not jars.is_dir() or jars.resolve() != jars or {p.name for p in jars.iterdir()} != {p["name"] for p in lock}:
        raise ValueError("incomplete or unexpected runner JAR inventory; run experiment/assets.py materialize")
    expected = {PAYLOAD / "jars" / p["name"]: p["sha256"] for p in lock}
    expected[PAYLOAD / "helpers.zip"] = HELPER_SHA
    return {os.fsencode(path): checked(regular_bytes(root / path), sha, path.name)
            for path, sha in expected.items()}


def runner_asset_names(root):
    return tuple(sorted(runner_assets(root)))


def materialize(root, cache_dir=None, offline=False):
    root = Path(root).resolve()
    lock = pins(root)
    payload = root / PAYLOAD
    jars = payload / "jars"
    scratch = payload / ".asset-work"
    for directory in (jars, scratch):
        if directory.resolve() != directory:
            raise ValueError("unexpected generated asset directory symlink")
        directory.mkdir(exist_ok=True)

    def publish(path, data):
        with tempfile.NamedTemporaryFile(dir=scratch, delete=False) as stream:
            temp = Path(stream.name)
            try:
                stream.write(data)
                stream.flush()
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)

    for pin in lock:
        dest = jars / pin["name"]
        if dest.is_symlink() or dest.exists():
            checked(regular_bytes(dest), pin["sha256"], dest.name)
            continue
        cached = cache_dir / dest.name if cache_dir is not None else None
        if cached is not None and cached.exists():
            data = regular_bytes(cached)
        elif offline:
            raise ValueError("missing offline JAR: " + dest.name)
        else:
            with urlopen(pin["url"], timeout=60) as response:
                data = response.read(MAX_BYTES + 1)
        publish(dest, checked(data, pin["sha256"], dest.name))
    helper = payload / "helpers.zip"
    data = build_helpers(root)
    if helper.is_symlink() or helper.exists():
        checked(regular_bytes(helper), HELPER_SHA, helper.name)
    else:
        publish(helper, data)
    return runner_asset_names(root)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    actions = cli.add_subparsers(dest="action", required=True)
    build = actions.add_parser("materialize")
    build.add_argument("--cache-dir", type=Path, help="read existing locked JARs from this directory")
    build.add_argument("--offline", action="store_true", help="fail if any JAR is unavailable locally")
    actions.add_parser("verify")
    args = cli.parse_args()
    if args.action == "materialize":
        cache = args.cache_dir.resolve() if args.cache_dir is not None else None
        names = materialize(ROOT, cache, args.offline)
    else:
        names = runner_asset_names(ROOT)
    print("\n".join(os.fsdecode(name) for name in names))


if __name__ == "__main__":
    main()
