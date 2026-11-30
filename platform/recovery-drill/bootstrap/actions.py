"""Public action grammar shared by the operator and the root-owned runner."""
import re

from bundle import need

APP = {f"app-{v}" for v in ("prepare", "plan", "apply", "deploy", "teardown")}
RUNTIME = {f"runtime-{v}" for v in ("deploy", "check", "canary")}
WORKLOAD = {f"workload-{v}" for v in ("seed", "apply", "oracle", "compare", "probe", "mark-fault", "confirm-data", "timeline")}
ACTIONS = APP | RUNTIME | WORKLOAD | {"probe", "run-arm", "arm-status"}
RUN = r"[a-z0-9][a-z0-9-]{0,39}"
SHA = r"[0-9a-f]{64}"
IMAGE = "sha256:" + SHA
VERSION = r"[A-Za-z0-9._~+/=-]{1,1024}"
UUID = r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}"


def version(value):
    need(isinstance(value, str) and value != "null" and re.fullmatch(VERSION, value), "invalid object version")
    return value


def request(c, action, **options):
    need(action in ACTIONS, "unsupported runner action")
    supplied = {k: v for k, v in options.items() if v is not None}
    required = set()
    optional = set()
    if action in RUNTIME:
        required.add("image_digest")
    if action == "app-apply":
        required.add("plan_sha256")
    if action in {"run-arm", "arm-status"} or action in WORKLOAD - {"workload-compare"}:
        required.add("arm")
    if action == "workload-probe":
        optional.add("seconds")
    if action == "workload-timeline":
        optional.add("analysis_uid")
    need(required <= supplied.keys() <= required | optional, "missing or unexpected action parameter")
    for key, pattern in (("image_digest", IMAGE), ("plan_sha256", SHA), ("analysis_uid", UUID)):
        if key in supplied:
            need(isinstance(supplied[key], str) and re.fullmatch(pattern, supplied[key]), "invalid " + key)
    if "arm" in supplied:
        need(supplied["arm"] in ("baseline", "candidate"), "invalid arm")
    if "seconds" in supplied:
        need(type(supplied["seconds"]) is int and 1 <= supplied["seconds"] <= 7100, "invalid probe duration")
    need(re.fullmatch(RUN, c["run_id"]), "invalid campaign run ID")
    return {"action": action, "session": c["session"], "run_id": c["run_id"], "stack_id": c["stack_id"],
            "checkout_sha256": c["checkout_sha256"], "approval": c["approval"], "options": supplied}


def check_request(c, value):
    expected = request(c, value["action"], **value["options"])
    need(value == expected, "request differs from installed campaign")
    return expected
