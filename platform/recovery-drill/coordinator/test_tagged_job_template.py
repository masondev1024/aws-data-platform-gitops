"""Offline checks for the operator's reviewed tagging template and raw CLI."""
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest
import yaml

import tagged_job_template as tpl


class TemplateLoader(yaml.SafeLoader):
    """Keep CloudFormation intrinsics distinct from ordinary YAML strings."""


def intrinsic(loader, name, node):
    if isinstance(node, yaml.ScalarNode):
        value = loader.construct_scalar(node)
    else:
        value = loader.construct_sequence(node, deep=True)
    return {f"!{name}": value}


TemplateLoader.add_multi_constructor("!", intrinsic)


def test_only_caller_role_gains_one_exact_statement():
    frozen = tpl.FROZEN_TEMPLATE.read_bytes()
    original = yaml.load(frozen, Loader=TemplateLoader)
    candidate = yaml.load(tpl.render(frozen), Loader=TemplateLoader)
    policies = candidate["Resources"]["CallerRole"]["Properties"]["Policies"]
    session_policy, = [p for p in policies if p["PolicyName"] == "session-access"]
    statements = session_policy["PolicyDocument"]["Statement"]
    grant, = [s for s in statements if s["Action"] == "emr-serverless:TagResource"]
    assert grant == {
        "Effect": "Allow",
        "Action": "emr-serverless:TagResource",
        "Resource": {"!Sub": "${Application.Arn}/jobruns/*"},
        "Condition": {
            "StringEquals": {
                "aws:RequestTag/Project": "eks-kafka-recovery-drill",
                "aws:RequestTag/Component": "managed-data",
                "aws:RequestTag/Session": {"!Ref": "SessionId"},
                "aws:RequestTag/Approval": {"!Ref": "ApprovalId"},
            },
            "ForAllValues:StringEquals": {"aws:TagKeys": ["Project", "Component", "Session", "Approval"]},
        },
    }
    statements.remove(grant)
    assert candidate == original


def test_exact_bytes_and_digests():
    frozen = tpl.FROZEN_TEMPLATE.read_bytes()
    candidate = tpl.render(frozen)
    assert sha256(frozen).hexdigest() == tpl.FROZEN_SHA256
    assert sha256(candidate).hexdigest() == tpl.RENDERED_SHA256
    assert tpl.revert(candidate) == frozen


def test_drift_or_wrong_generation_is_rejected():
    frozen = tpl.FROZEN_TEMPLATE.read_bytes()
    rendered = tpl.render(frozen)
    for operation, data in [
        (tpl.render, frozen + b"\n"),
        (tpl.render, rendered),
        (tpl.revert, frozen),
        (tpl.revert, rendered.replace(b"aws:RequestTag/Approval", b"aws:RequestTag/Other")),
    ]:
        with pytest.raises(ValueError, match="SHA-256"):
            operation(data)


def test_stdout_exports_and_reversion():
    cli = [sys.executable, "-B", str(Path(tpl.__file__).resolve())]
    frozen = tpl.FROZEN_TEMPLATE.read_bytes()
    candidate = subprocess.check_output([*cli, "render"])
    assert candidate == tpl.render(frozen)
    assert subprocess.check_output([*cli, "sha256"]).decode().strip() == sha256(candidate).hexdigest()
    assert subprocess.check_output([*cli, "revert"], input=candidate) == frozen
    rejected = subprocess.run([*cli, "revert"], input=candidate + b"\n", capture_output=True)
    assert rejected.returncode != 0 and rejected.stdout == b""


def test_fresh_cleanup_archive_contains_the_reviewed_renderer_and_frozen_source(monkeypatch, tmp_path):
    drill = tpl.FROZEN_TEMPLATE.parents[1]
    monkeypatch.syspath_prepend(str(drill))
    from campaign import cleanup_archive

    prefix = Path("platform/recovery-drill")
    renderer = Path("coordinator/tagged_job_template.py")
    with ZipFile(BytesIO(cleanup_archive())) as archive:
        for relative in (renderer, Path("managed-data/stack.yaml"), Path("managed-data/adapter.py")):
            member = (prefix / relative).as_posix()
            assert archive.namelist().count(member) == 1
            assert archive.read(member) == (drill / relative).read_bytes()
            archive.extract(member, tmp_path)
    command = [sys.executable, "-I", "-B", str(tmp_path / prefix / renderer), "render"]
    assert sha256(subprocess.check_output(command)).hexdigest() == tpl.RENDERED_SHA256
