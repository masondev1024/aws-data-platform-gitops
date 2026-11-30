"""Render the reviewed fresh-stack job tagging grant from the frozen managed-data template.

The CLI writes only to stdout. Use 'render' for raw YAML, 'sha256' for
its digest, or 'revert' with raw candidate bytes on stdin for the original.
"""
import argparse
from hashlib import sha256
from pathlib import Path
import sys


FROZEN_TEMPLATE = Path(__file__).resolve().parents[1] / "managed-data" / "stack.yaml"
FROZEN_SHA256 = "002835519f73fc9d458468e4d89545b66617c6eaef7c87b438b97886873581be"
RENDERED_SHA256 = "fd98f321d23db79664e340869965c84b5bff82057290dd8388ef4e1d3f5378ea"

# Insert immediately before the CallerRole job observation statement.
_ANCHOR = b"""              - Effect: Allow
                Action: ['emr-serverless:GetJobRun', 'emr-serverless:CancelJobRun']
"""
_GRANT = b"""              - Effect: Allow
                Action: 'emr-serverless:TagResource'
                Resource: !Sub '${Application.Arn}/jobruns/*'
                Condition:
                  StringEquals:
                    'aws:RequestTag/Project': eks-kafka-recovery-drill
                    'aws:RequestTag/Component': managed-data
                    'aws:RequestTag/Session': !Ref SessionId
                    'aws:RequestTag/Approval': !Ref ApprovalId
                  'ForAllValues:StringEquals':
                    'aws:TagKeys': [Project, Component, Session, Approval]
"""


def _check_digest(template: bytes, expected: str) -> bytes:
    if sha256(template).hexdigest() != expected:
        raise ValueError(f"template SHA-256 differs from expected {expected}")
    return template


def render(frozen: bytes) -> bytes:
    """Produce the pinned fresh template, preserving every byte of the original."""
    _check_digest(frozen, FROZEN_SHA256)
    return _check_digest(frozen.replace(_ANCHOR, _GRANT + _ANCHOR, 1), RENDERED_SHA256)


def fresh_template() -> bytes:
    """Read the frozen source and verify the exact bytes for a new stack."""
    return render(FROZEN_TEMPLATE.read_bytes())


def revert(rendered: bytes) -> bytes:
    """Recover the pinned original only from the exact reviewed candidate."""
    _check_digest(rendered, RENDERED_SHA256)
    return _check_digest(rendered.replace(_GRANT, b"", 1), FROZEN_SHA256)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("render", "sha256", "revert"))
    action = parser.parse_args().action
    try:
        if action == "revert":
            sys.stdout.buffer.write(revert(sys.stdin.buffer.read()))
        else:
            candidate = fresh_template()
            if action == "sha256":
                print(sha256(candidate).hexdigest())
            else:
                sys.stdout.buffer.write(candidate)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
