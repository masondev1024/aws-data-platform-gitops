"""Execute a version-pinned private action on its verified foundation instance."""
import argparse
import contextlib
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import stat
import subprocess
import sys
import tempfile
import time
import threading

from actions import APP, IMAGE, RUNTIME, SHA, UUID, check_request, request, version
from bundle import need

BASE = Path("/opt/recovery-drill")
CONTRACT = BASE / "contract.json"
CHECKOUT = BASE / "checkout"
DRILL = CHECKOUT / "platform/recovery-drill"
REGION = "ap-northeast-2"


def private_json(path):
    info = path.lstat()
    need(stat.S_ISREG(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o600
         and info.st_uid == os.geteuid(), "expected private owned regular file")
    return json.loads(path.read_bytes())


def environment():
    return {"HOME": "/root", "LANG": "C.UTF-8", "PATH": f"{BASE}/venv/bin:{BASE}/bin:/usr/local/bin:/usr/bin:/bin",
            "KUBECONFIG": str(BASE / "kubeconfig"), "PYTHONDONTWRITEBYTECODE": "1",
            "AWS_REGION": REGION, "AWS_DEFAULT_REGION": REGION, "AWS_CONFIG_FILE": "/dev/null",
            "AWS_SHARED_CREDENTIALS_FILE": "/dev/null", "AWS_EC2_METADATA_DISABLED": "false",
            "AWS_IGNORE_CONFIGURED_ENDPOINT_URLS": "true", "AWS_PAGER": ""}


def command(req):
    action, opt = req["action"], req["options"]
    if action == "run-arm":
        return [sys.executable, DRILL / "experiment/run_arm.py", "--contract", CONTRACT, "--arm", opt["arm"]]
    if action in APP:
        args = [sys.executable, DRILL / "application/appctl.py", action.removeprefix("app-"), "--contract", CONTRACT]
        if action == "app-apply":
            args.extend(["--plan-sha256", opt["plan_sha256"]])
        return args
    need(action in RUNTIME, "expected bound runtime verb")
    return [sys.executable, DRILL / "workload/deploy/runtime.py", action.removeprefix("runtime-"), "--contract", CONTRACT]


class ChildFailure(Exception):
    def __init__(self, exit_code, safe_code):
        super().__init__("runner child failed")
        self.exit_code = exit_code
        self.safe_code = safe_code


# Only selected public service error codes may leave the host.
ERROR_CODES = ("AccessDeniedException", "AccessDenied", "UnauthorizedOperation", "ThrottlingException",
               "LimitExceededException", "InsufficientInstanceCapacity", "ResourceInUseException",
               "ResourceNotFoundException", "InvalidParameterException", "RequestLimitExceeded")


def capture_tail(stream, tail):
    with stream:
        while block := stream.read(8192):
            tail.extend(block)
            del tail[:-65536]


def preserve_error(tail, action):
    with tempfile.NamedTemporaryFile(mode="wb", dir=BASE / "bootstrap-state", prefix=action+"-", suffix=".stderr",
                                     delete=False) as log:
        log.write(tail)
        log.flush()
        os.fsync(log.fileno())
    return next((code for code in ERROR_CODES if re.search(rb"\b" + code.encode() + rb"\b", tail)), None)


def funded_time(until):
    remaining = until - time.time()
    need(remaining > 0 and not (BASE / "bootstrap-state/cleaning").exists(), "work window closed")
    return remaining


def execute(argv, env, until, *, action, plan=False):
    if until:
        funded_time(until)
    with tempfile.TemporaryFile(dir=BASE / "bootstrap-state") if plan else open(os.devnull, "w+b") as output:
        with subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.PIPE,
                              env=env, cwd=CHECKOUT, start_new_session=True) as process:
            tail = bytearray()
            reader = threading.Thread(target=capture_tail, args=(process.stderr, tail), daemon=True)
            reader.start()
            try:
                while True:
                    try:
                        code = process.wait(timeout=min(2, funded_time(until)) if until else None)
                        break
                    except subprocess.TimeoutExpired:
                        continue
            except BaseException:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    pass
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                reader.join(timeout=2)
                preserve_error(bytes(tail), action)
                raise
            reader.join(timeout=2)
            if code:
                raise ChildFailure(code, preserve_error(bytes(tail), action))
        if plan:
            output.seek(max(0, output.tell() - 256))
            last = output.read().strip().splitlines()[-1].decode("ascii")
            need(re.fullmatch(SHA, last), "missing saved plan SHA")
            return last


def receipt(s3, c):
    # GetObject returns the version of the bytes in this very response; runner IAM
    # needs only GetObject on application/, while CodeBuild independently re-reads that version.
    response = s3.get_object(Bucket=c["bucket"], ExpectedBucketOwner=c["account"],
                             Key=f"runs/{c['session']}/application/teardown.json")
    vid = version(response.get("VersionId"))
    with response["Body"] as stream:
        raw = stream.read(8193)
    need(len(raw) == response["ContentLength"] <= 8192, "invalid application receipt length")
    data = json.loads(raw)
    need(all(data.get(k) == c[k] for k in ("session", "approval", "stack_id"))
         and data.get("state_empty") is True and data.get("inventory_verified") is True
         and data.get("status") == "completed" and type(data.get("completed_epoch")) is int
         and c["start_epoch"] <= data["completed_epoch"] <= time.time(), "incomplete application receipt")
    return vid


def workload(req, c, sdk, outputs, until):
    from budget import deadlines
    action, opt = req["action"].removeprefix("workload-"), req["options"]
    root = BASE / "evidence"
    argv = [sys.executable, DRILL / "workload/driver.py", "--session", c["session"], "--run-id", c["run_id"],
            "--output-dir", root, "--deadline-epoch", str(deadlines(c["start_epoch"])[0]), "--deadline-seconds", "7200"]
    folder = root / c["run_id"]
    if "arm" in opt:
        argv += ["--arm", opt["arm"]]
        folder /= opt["arm"]
    argv.append(action)
    env = environment()
    if action in ("apply", "probe", "oracle", "seed"):
        path = BASE / "runtime.json"
        runtime = private_json(path)
        digest = runtime["image_digest"]
        need(re.fullmatch(IMAGE, digest) and (runtime["session_id"], runtime["foundation_stack_id"]) ==
             (c["session"], c["stack_id"]), "foreign runtime binding")
        execute(command(request(c, "runtime-check", image_digest=digest)), {**env, "ECR_IMAGE_DIGEST": digest}, until, action="runtime-check")
        runtime = private_json(path)
        need((runtime["session_id"], runtime["foundation_stack_id"], runtime["image_digest"]) ==
             (c["session"], c["stack_id"], digest), "runtime binding changed")
        if action in ("apply", "probe"):
            argv += ["--base-url", runtime["base_url"], "--ca", runtime["ca"]]
        if action == "probe":
            argv += ["--seconds", str(opt.get("seconds", 300))]
        else:
            from cloud import Cloud
            session_cloud = Cloud(sdk, c, outputs, private_json(BASE/"application-outputs.json"), digest,
                                  BASE / "runtime-private" / c["stack_id"].split("/")[-1])
            secret = session_cloud.secret("workload")
            if action in ("apply", "seed"):
                env["TEST_PASSWORD"] = secret["TEST_PASSWORD"]
            env.update(DB_WRITER_HOST=runtime["db_writer_host"], DB_NAME=runtime["db_name"],
                       DB_REQUIRE_TLS="true", DB_SSL_CA=runtime["db_ssl_ca"],
                       DB_APP_USER=secret["DB_APP_USER"], DB_APP_PASSWORD=secret["DB_APP_PASSWORD"])
    if action == "mark-fault":
        argv += ["--commit", folder / "armed-commit.json"]
    if action == "confirm-data":
        argv += ["--readback", folder / "post-replay-verdict.json"]
    if action == "timeline" and "analysis_uid" in opt:
        argv += ["--analysis-run", folder / "analysis-run.json", "--analysis-uid", opt["analysis_uid"]]
    execute(argv, env, until, action=req["action"])


def run(c, req):
    from budget import deadlines
    from control import verify_cloud_timer
    from guards import checkout_digest, foundation
    import boto3
    sdk = boto3.Session(region_name=REGION)
    cred = sdk.get_credentials()
    need(cred and cred.method == "iam-role", "runner instance profile required")
    need(checkout_digest() == c["checkout_sha256"], "installed checkout changed")
    action = req["action"]
    teardown = action == "app-teardown"
    outputs = foundation(c, cleanup=teardown)
    until = None
    if not teardown and action != "arm-status":
        verify_cloud_timer(c, sdk)
        until = deadlines(c["start_epoch"])[0]
    answer = {"status": "completed", "action": action}
    if action == "arm-status":
        from experiment.evidence_export import read_progress
        return {**answer, "progress": read_progress(c, req["options"]["arm"])}
    if action == "probe":
        return {**answer, "runner_id": outputs["RunnerInstanceId"], "checkout_sha256": c["checkout_sha256"]}
    if action in APP or action in RUNTIME or action == "run-arm":
        env = environment()
        if action in RUNTIME:
            env["ECR_IMAGE_DIGEST"] = req["options"]["image_digest"]
        result = execute(command(req), env, until, action=action, plan=action == "app-plan")
        if action == "run-arm":
            from experiment.evidence_export import read_summary
            answer["summary"] = read_summary(c, req["options"]["arm"])
        if action == "app-plan":
            answer["plan_sha256"] = result
        if teardown:
            answer["application_receipt_version"] = receipt(sdk.client("s3"), c)
    else:
        workload(req, c, sdk, outputs, until)
    return answer


def main(args):
    os.umask(0o077)
    os.environ.clear()
    os.environ.update(environment())
    sys.path[:0] = [str(DRILL), str(DRILL/"application"), str(DRILL/"workload"), str(DRILL/"workload/deploy")]
    c = private_json(CONTRACT)
    if args[:1] == ["cleanup"]:
        cli = argparse.ArgumentParser()
        cli.add_argument("--session", required=True)
        cli.add_argument("--approval", required=True)
        cli.add_argument("--start", type=int, required=True)
        parsed = cli.parse_args(args[1:])
        need((parsed.session, parsed.approval, parsed.start) == (c["session"], c["approval"], c["start_epoch"]),
             "cleanup arguments differ from contract")
        req = request(c, "app-teardown")
    else:
        need(len(args) == 1, "expected one verified action envelope")
        req = check_request(c, private_json(Path(args[0])))
    def interrupted(*_):
        raise InterruptedError("runner invocation stopped")
    signal.signal(signal.SIGTERM, interrupted)
    # Keep application IaC and arm mutations serialized; independent availability
    # probes sample while the experiment is running.
    action = req["action"]
    if action == "app-teardown":
        from guards import foundation
        import boto3
        foundation(c, cleanup=True)
        registration = boto3.client("dynamodb", region_name=REGION).get_item(
            TableName="drill-control-" + c["session"], Key={"session_id": {"S": c["session"]}}, ConsistentRead=True)["Item"]
        need(registration.get("state") == {"S": "cleaning"} and registration.get("foundation_id") == {"S": c["stack_id"]}
             and registration.get("approval") == {"S": c["approval"]} and registration.get("application_intent") == {"BOOL": True}
             and registration.get("account") == {"S": c["account"]} and registration.get("start_epoch") == {"N": str(c["start_epoch"])},
             "cleanup lease differs from installed campaign")
        (BASE / "bootstrap-state/cleaning").touch(mode=0o600, exist_ok=True)
    lockname = "probe-" + req["options"]["arm"] if action == "workload-probe" else "action"
    if action == "arm-status":
        print(json.dumps(run(c, req), separators=(",", ":")))
    elif action == "workload-timeline":
        with (BASE / "bootstrap-state" / ("probe-" + req["options"]["arm"] + ".lock")).open("a") as probe:
            fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            print(json.dumps(locked_run(c, req, lockname)))
    else:
        print(json.dumps(locked_run(c, req, lockname)))


def locked_run(c, req, name):
    state = BASE / "bootstrap-state"
    teardown = req["action"] == "app-teardown"
    with (state / "funded.lock").open("a") as gate, (state / (name + ".lock")).open("a") as lock:
        fcntl.flock(gate, fcntl.LOCK_EX if teardown else fcntl.LOCK_SH | fcntl.LOCK_NB)
        need(teardown or not (state / "cleaning").exists(), "cleanup has claimed the runner")
        fcntl.flock(lock, fcntl.LOCK_EX if teardown else fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            return run(c, req)
        except ChildFailure as exc:
            print(json.dumps({"status": "failed", "action": req["action"], "exit_code": exc.exit_code,
                              "error_code": exc.safe_code}), flush=True)
            raise


if __name__ == "__main__":
    try:
        main(sys.argv[1:])
    except Exception as exc:
        # Never relay a service response, arbitrary subprocess text, secret or data row.
        sys.exit("private runner action failed (" + type(exc).__name__ + ")")
