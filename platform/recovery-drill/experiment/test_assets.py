"""Source-only asset checks. The release CI additionally runs the real installer bundle."""
import hashlib
import io
from pathlib import Path
import shutil
import zipfile

import pytest

import assets


def test_helper_zip_reproduces_reviewed_sources():
    root = assets.ROOT
    data = assets.build_helpers(root)
    assert hashlib.sha256(data).hexdigest() == assets.HELPER_SHA
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        assert archive.namelist() == list(assets.HELPERS)
        for name in assets.HELPERS:
            assert archive.read(name) == (root / assets.DRILL / "experiment/helpers" / name).read_bytes()


def test_offline_materialization_and_tampering(tmp_path, monkeypatch):
    root = tmp_path.resolve() / "source"
    base = root / assets.DRILL / "experiment"
    (base / "payload").mkdir(parents=True)
    shutil.copytree(assets.ROOT / assets.DRILL / "experiment/helpers", base / "helpers")
    cache = tmp_path.resolve() / "cache"
    cache.mkdir()
    data = b"locked test connector"
    pin = {"name": "fixture.jar", "sha256": hashlib.sha256(data).hexdigest()}
    monkeypatch.setattr(assets, "pins", lambda root: [pin])
    monkeypatch.setattr(assets, "urlopen", lambda *a, **kw: pytest.fail("offline materializer used network"))
    with pytest.raises(ValueError, match="missing offline JAR"):
        assets.materialize(root, cache, offline=True)
    (cache / pin["name"]).write_bytes(data)
    names = assets.materialize(root, cache, offline=True)
    assert len(names) == 2 and assets.runner_asset_names(root) == names
    jar = base / "payload/jars" / pin["name"]
    jar.write_bytes(b"wrong")
    with pytest.raises(ValueError, match="SHA-256"):
        assets.runner_assets(root)
    jar.unlink()
    jar.symlink_to(cache / pin["name"])
    with pytest.raises(ValueError, match="symlink"):
        assets.runner_assets(root)
    jar.unlink()
    with pytest.raises(ValueError, match="inventory"):
        assets.runner_assets(root)
    assets.materialize(root, cache, offline=True)
    (base / "helpers/raffle_contract.py").write_text("# Different source\n")
    with pytest.raises(ValueError, match="helpers.zip"):
        assets.runner_assets(root)
