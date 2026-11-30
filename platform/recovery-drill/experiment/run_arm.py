#!/usr/bin/env python3
"""Run one fault/replay arm on the authorized private observer."""
import argparse
from collections import Counter
from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
DRILL = HERE.parent
HOST = Path("/opt/recovery-drill")
sys.path[:0] = [str(DRILL / p) for p in ("workload", "application", "managed-data", "workload/deploy")]
from common import canonical, digest, load, require, stamp, write_once
from contract import data_outputs, relay_bounds
from cloud_jobs import Managed, freeze
from driver import inspect_arm
from runtime import bind_environment, read_json
from guards import ROOT, REGION, checkout_digest, deadlines, foundation
from control import verify_cloud_timer
from cloud import Cloud
from timing import DIFFERENCES
from bootstrap.fresh_identity import is_fresh
from experiment.assets import HELPER_SHA
from operator_image import approved_pin

PINS = {"raffle_checkpoint_drill.py":"8a2883c5bf387db5d2694cfcaf922655bc488b9c8e5779896925f61d1c06cfb3",
        "helpers.zip": HELPER_SHA}
TOTAL = 10000
DUPLICATES = 100


def check_fault(folder, identity, sha, cluster, rows):
    marker = load(folder / "relay-fault.json")
    expected = dict(**identity, source_sha256=sha, cluster_arn=cluster,
                    acknowledged_records=DUPLICATES, unique_db_marks=0)
    require(all(type(marker.get(k)) is type(v) and marker[k] == v for k,v in expected.items()),
            "unbound relay death marker")
    h = marker["ack_journal_sha256"]
    require(re.fullmatch("[0-9a-f]{64}", h), "bad acknowledgement journal digest")
    raw = (folder / "relay-acks" / (h + ".json")).read_bytes()
    ack = json.loads(raw)
    require(digest(raw) == h and isinstance(ack,list) and len(ack) == DUPLICATES
            and all(isinstance(m,list) and len(m)==3 and type(m[1]) is int and m[1] in (0,1,2)
                    and type(m[2]) is int and m[2]>=0 for m in ack)
            and {m[0] for m in ack} == {r["event_id"] for r in rows[:DUPLICATES]}
            and len({(m[1],m[2]) for m in ack}) == DUPLICATES, "wrong durable relay fault cohort")


def check_redeliveries(folder, rows):
    actual = Counter()
    for path in (folder/"relay-acks").glob("*.json"):
        raw = path.read_bytes()
        require(digest(raw) == path.stem, "damaged acknowledgement page")
        actual.update(record[0] for record in json.loads(raw))
    expected = Counter(row["event_id"] for row in rows)
    expected.update(row["event_id"] for row in rows[:DUPLICATES])
    require(actual == expected, "redelivery multiplicity differs from the first 100 logical entries")


def expected_verdict(v, phase, arm, sha, snapshot, physical, receipt):
    require(v["phase"] == phase and v["manifest_sha256"] == sha and v["source_rows"] == TOTAL
            and v["snapshot_id"] == snapshot, "unbound readback phase, source or snapshot")
    completed = phase == "post_replay"
    cp = v["checkpoint"]
    require(cp["completed"] is completed and cp["receipt_table"] == receipt
            and cp["receipt_snapshot_id"] == (snapshot if completed else None), "wrong range receipt")
    rows = TOTAL if arm == "candidate" else physical * (2 if completed else 1)
    surplus = rows - TOTAL
    counts = v["counts"]
    require(all(type(counts[k]) is int and counts[k] >= 0 for k in (*DIFFERENCES,"fact_count",
                "source_windows","actual_windows")), "invalid reconciliation metrics")
    require(v["status"] == ("corruption_detected" if surplus else "reconciled")
            and counts["fact_count"] == rows and counts["source_windows"] == counts["actual_windows"] > 0,
            "unexpected sink verdict")
    for key in DIFFERENCES:
        if key in ("duplicate_entry_ids","duplicate_event_ids","absolute_window_count_delta"):
            require(counts[key] == surplus, "wrong duplicate multiplicity")
        elif key == "mismatched_windows" and surplus:
            require(0 < counts[key] <= counts["source_windows"] and
                    (not completed or counts[key] == counts["source_windows"]), "wrong grouped counts")
        else:
            require(counts[key] == 0, "unexpected identity, group or payload mismatch")
    return rows


class Arm:
    def __init__(self, c, name, sdk):
        self.c, self.name, self.sdk = c, name, sdk
        self.lane = "B" if name == "baseline" else "C"
        self.cutoff = deadlines(c["start_epoch"])[0]
        run, session = c["run_id"], c["session"]
        self.identity = dict(session_id=session, run_id=run, arm=name, topic=f"raffle.{session}.{run}.{name}")
        self.root = HOST / "evidence"
        self.folder = self.root / run / name
        self.payload = HERE / "payload"
        self.ledger = self.folder.parent / (name+"-progress.jsonl")

    def remaining(self, minimum=0):
        seconds = self.cutoff - time.time()
        require(seconds > minimum, "insufficient time before campaign cleanup")
        return seconds

    def gate(self, minimum=0):
        self.remaining(minimum)
        verify_cloud_timer(self.c, self.sdk)
        self.remaining(minimum)

    def progress(self, stage, state, **fields):
        event = {**self.identity, "stage":stage, "state":state, **stamp(), **fields}
        with self.ledger.open("a", encoding="utf-8") as stream:
            stream.write(canonical(event)+"\n")
            stream.flush()
            os.fsync(stream.fileno())
        projection = {k:event[k] for k in ("session_id","run_id","arm","stage","state","utc",
                                           "mono_ns","job_id","query_id") if k in event}
        write_once(self.ledger.with_suffix(".json"),(canonical(projection)+"\n").encode(),derived=True)
        self.last_stage = stage
        print(canonical(projection), flush=True)

    def child(self, path, args, env=None, expected=0, timeout=1200, output=False):
        self.remaining()
        result = subprocess.run([sys.executable, "-B", str(path), *map(str,args)], cwd=ROOT,
                  stdin=subprocess.DEVNULL, stdout=subprocess.PIPE if output else subprocess.DEVNULL,
                  stderr=subprocess.DEVNULL, env={**os.environ, **(env or {})},
                  timeout=min(timeout, self.remaining()), check=False)
        require(result.returncode == expected, f"{path.name} returned {result.returncode}, expected {expected}")
        return json.loads(result.stdout) if output else None

    def role(self, field):
        import boto3
        self.remaining()
        require(field in ("RelayRoleArn", "CallerRoleArn"), "unexpected role for arm assumption")
        arn = self.out[field]
        require(re.fullmatch(r"arn:aws:iam::"+self.c["account"]+r":role/[a-zA-Z0-9_+=,.@/-]+",arn),
                "unexpected role from managed stack")
        if is_fresh(self.c):
            expected = self.provenance["relay_role_arn" if field == "RelayRoleArn" else "caller_role_arn"]
            require(arn == expected, "workload role differs from preflight")
        session_name = "experiment-" + self.name
        assumed = self.sdk.client("sts").assume_role(RoleArn=arn, RoleSessionName=session_name, DurationSeconds=3600)
        if is_fresh(self.c):
            require(assumed["AssumedRoleUser"]["Arn"] ==
                    f"arn:aws:sts::{self.c['account']}:assumed-role/{arn.rsplit('/', 1)[-1]}/{session_name}",
                    "assumed workload role differs from the bound stack output")
        cred = assumed["Credentials"]
        env = dict(AWS_ACCESS_KEY_ID=cred["AccessKeyId"],AWS_SECRET_ACCESS_KEY=cred["SecretAccessKey"],
                   AWS_SESSION_TOKEN=cred["SessionToken"])
        client = boto3.Session(region_name=REGION, aws_access_key_id=cred["AccessKeyId"],
                               aws_secret_access_key=cred["SecretAccessKey"], aws_session_token=cred["SessionToken"])
        return client, env

    def bind_runtime(self, prior, foundation_outputs):
        require(prior["session_id"] == self.c["session"] and prior["foundation_stack_id"] == self.c["stack_id"]
                and re.fullmatch("sha256:[0-9a-f]{64}",prior["image_digest"]), "foreign runtime receipt")
        if is_fresh(self.c):
            from evidence_export import arm_provenance
            require(prior["image_digest"] == approved_pin(self.c).manifest, "runtime image differs from campaign approval")
            self.provenance = arm_provenance(self.c, self.name, foundation_outputs["RunnerRoleArn"], self.out)

    def preflight(self):
        self.progress("preflight","started")
        require(checkout_digest() == self.c["checkout_sha256"], "unapproved runner checkout")
        self.gate()
        f = foundation(self.c)
        row = self.sdk.client("dynamodb").get_item(TableName="drill-control-"+self.c["session"],
            Key={"session_id":{"S":self.c["session"]}}, ConsistentRead=True)["Item"]
        require(row["foundation_id"]["S"] == self.c["stack_id"] and row["run_id"]["S"] == self.c["run_id"]
                and row["state"]["S"] == "armed", "campaign registration mismatch")
        self.stack_id = row["managed_data_id"]["S"]
        require(self.c.get("managed_data_id",self.stack_id) == self.stack_id, "managed stack generation changed")
        self.out = data_outputs(self.sdk, SimpleNamespace(stack_id=self.stack_id,account=self.c["account"],
                    session_id=self.c["session"],approval_id=self.c["approval"]))
        require(self.out["FoundationStackId"] == self.c["stack_id"] and self.out["RunId"] == self.c["run_id"]
                and self.out["Topic"+self.lane] == self.identity["topic"], "cross-campaign data stack")
        key = digest(json.dumps([self.c["session"],self.c["run_id"],self.name]).encode())[:24]
        self.fact = f"drill_{self.lane.lower()}.{self.out['Database'+self.lane]}.raffle_{key}_{self.name}_facts"
        for name, checksum in PINS.items():
            path = self.payload/name
            require(path.is_file() and not path.is_symlink() and digest(path.read_bytes()) == checksum,
                    "reviewed Spark payload digest mismatch")
        self.payload_digest = digest(canonical(PINS).encode())
        from jar_cache import bundled_jars
        self.jars = bundled_jars()
        runtime_path = HOST/"runtime.json"
        prior = read_json(runtime_path)
        self.bind_runtime(prior, f)
        self.gate()
        self.child(DRILL/"workload/deploy/runtime.py", ["check","--contract",HOST/"contract.json"],
                   {"ECR_IMAGE_DIGEST":prior["image_digest"]})
        self.runtime = read_json(runtime_path)
        require(all(prior[k] == self.runtime[k] for k in ("session_id","foundation_stack_id","image_digest",
                "base_url","ca","db_writer_host","db_name","db_ssl_ca")), "runtime target changed")
        app = Cloud(self.sdk,self.c,f,read_json(HOST/"application-outputs.json"),prior["image_digest"],
                    HOST/"runtime-private"/self.c["stack_id"].split("/")[-1])
        secret = app.secret("workload")
        self.db = dict(DB_WRITER_HOST=self.runtime["db_writer_host"],DB_NAME=self.runtime["db_name"],
                       DB_REQUIRE_TLS="true",DB_SSL_CA=self.runtime["db_ssl_ca"],
                       DB_APP_USER=secret["DB_APP_USER"],DB_APP_PASSWORD=secret["DB_APP_PASSWORD"])
        self.apply_env = {**self.db,"TEST_PASSWORD":secret["TEST_PASSWORD"]}
        self.work_args = ["--session",self.c["session"],"--run-id",self.c["run_id"],"--arm",self.name,
                          "--output-dir", self.root,"--deadline-epoch",self.cutoff,"--deadline-seconds",7200]
        self.web_args = ["--base-url",self.runtime["base_url"],"--ca",self.runtime["ca"]]
        self.progress("preflight","verified")

    def work(self, cmd, args=(), env=None):
        self.progress(cmd,"started")
        obj = self.child(DRILL/"workload/driver.py", [*self.work_args, cmd, *args],env,output=True)
        self.progress(cmd,"completed")
        return obj

    def workload(self):
        if not self.folder.exists():
            self.gate()
            self.work("seed", env={**self.db,"TEST_PASSWORD":self.apply_env["TEST_PASSWORD"]})
        require(load(self.folder/"identity.json") == self.identity and load(self.folder/"seed.json")["items"]==100,
                "incomplete seed, isolate a new matched run")
        if not (self.folder/"apply.json").exists():
            require(not (self.folder/"apply.jsonl").exists(), "partial HTTP submission journal; cannot resubmit")
            self.gate()
            self.work("apply", [*self.web_args,"--workers",4,"--rate",25], self.apply_env)
        require(load(self.folder/"apply.json")["acknowledged"] == TOTAL, "incomplete HTTP cohort")
        self.work("oracle",env=self.db)
        self.oracle, _, rows = inspect_arm(self.folder,self.identity)
        return rows

    def relay(self, rows):
        self.progress("relay","started")
        _, env = self.role("RelayRoleArn")
        env.update(self.db, EXPECTED_ACCOUNT_ID=self.c["account"], SESSION_ID=self.c["session"], AWS_REGION=REGION)
        args = ["--session-id",self.c["session"],"--run-id",self.c["run_id"],"--arm",self.name,
                "--cluster-arn",self.out["ClusterArn"],"--deadline-epoch",self.cutoff,"--evidence-root",self.root]
        marker, final = self.folder/"relay-fault.json", self.folder/"relay.json"
        if not marker.exists():
            require(not (self.folder/"relay-start.json").exists() and not final.exists(),
                    "relay already started without a durable fault marker")
            self.gate()
            self.child(DRILL/"relay/relay.py",args+["--fault-after-acks",100],env,expected=75)
        check_fault(self.folder,self.identity,self.oracle["source_sha256"],self.out["ClusterArn"],rows)
        self.progress("relay","fault_observed",acknowledgements=100)
        self.gate()
        self.child(DRILL/"relay/relay.py",args,env)
        report = self.relay_receipt = load(final)
        self.bounds = relay_bounds(report,self.c["session"],self.c["run_id"],self.name)
        self.physical = sum(self.bounds["end"].values())-sum(self.bounds["start"].values())
        require(report["source_sha256"] == self.oracle["source_sha256"]
                and self.physical == report["acknowledged_records"] == TOTAL+DUPLICATES,
                "transport fault produced unmatched physical load")
        check_redeliveries(self.folder,rows)
        self.range_sha = digest(canonical([self.identity["topic"],self.bounds]).encode())
        freeze(self.folder/"bounds.json", self.bounds)
        self.progress("relay","verified",records=self.physical,unique_db_marks=TOTAL)

    def adapter(self, operation, options, env):
        args = [operation,"--stack-id",self.stack_id,"--account",self.c["account"],"--session-id",
                self.c["session"],"--approval-id",self.c["approval"],"--lane",self.lane,*options]
        timeout = min(1200,self.remaining(1200)-1200) if operation=="submit" else 1200
        return self.child(DRILL/"managed-data/adapter.py",args,env,timeout=timeout,output=True)

    @contextmanager
    def probe(self):
        path = self.folder/"probe.jsonl"
        process = None
        if not path.exists():
            self.progress("probe","started")
            self.gate()
            seconds = min(7100,int(self.remaining())-1)
            require(seconds > 0,"probe window expired")
            args = [*self.work_args,"probe",*self.web_args,"--seconds",seconds,"--interval",3]
            process = subprocess.Popen([sys.executable,"-B",str(DRILL/"workload/driver.py"),*map(str,args)],
                        cwd=ROOT,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL,stdin=subprocess.DEVNULL)
        try:
            if process is not None:
                for _ in range(24):
                    if path.exists() and path.stat().st_size:
                        break
                    require(process.poll() is None, "prefault availability probe exited")
                    time.sleep(0.5)
                require(path.exists() and path.stat().st_size, "no prefault readiness observation")
            yield
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()

    def execute(self):
        self.preflight()
        rows = self.workload()
        self.relay(rows)
        self.progress("stage-manifest","started")
        self.gate()
        _, env = self.role("CallerRoleArn")
        staged = self.adapter("stage-manifest",["--manifest",self.folder/"source.jsonl"],env)
        sha = self.oracle["source_sha256"]
        require(staged == {"uri":self.out["Prefix"+self.lane]+"manifest/source.jsonl","sha256":sha},
                "manifest stage receipt differs from MySQL export")
        freeze(self.folder/"staged.json",staged)
        self.progress("stage-manifest","verified")
        managed = Managed(self)
        with self.probe():
            facts, snapshots = [], []
            for phase in ("post_commit","post_replay"):
                fault = phase == "post_commit"
                stage = "armed" if fault else "replay"
                options = ["--action","ingest"] + (["--fault-after-commit"] if fault else [])
                markers = managed.job(stage, options, "FAILED" if fault else "SUCCESS",
                                      {"COMMIT"} if fault else {"COMMIT","RECEIPT"})
                commit = markers["COMMIT"]
                snapshot = commit["snapshot_id"]
                require(commit["fault_armed"] is fault and commit["epoch"] == 0 and
                        commit["physical_records"] == self.physical, "unexpected sink commit evidence")
                if fault:
                    if not (self.folder/"fault.json").exists():
                        self.work("mark-fault",["--commit",self.folder/"armed-commit.json"])
                    require(load(self.folder/"fault.json")["snapshot_id"] == snapshot, "fault instant mismatch")
                else:
                    require(markers["RECEIPT"]["snapshot_id"] == snapshot and
                            markers["RECEIPT"]["already_committed"] is False, "replacement receipt mismatch")
                    require((snapshot == snapshots[0]) == (self.name == "candidate"), "unexpected fact lineage")
                snapshots.append(snapshot)
                verify = ["--action","readback","--phase",phase,"--snapshot-id",str(snapshot),
                          "--manifest",staged["uri"],"--manifest-sha256",sha]
                v = managed.job(phase+"-readback",verify,"SUCCESS",{"VERDICT"})["VERDICT"]
                facts.append(expected_verdict(v,phase,self.name,sha,snapshot,self.physical,
                                             self.fact.removesuffix("_facts")+"_receipts"))
            freeze(self.folder/"post-replay-verdict.json",v)
            if self.name == "candidate":
                self.child(DRILL/"managed-data/adapter.py",["verify-verdict","--session-id",self.c["session"],
                    "--run-id",self.c["run_id"],"--relay",self.folder/"relay.json","--snapshot-id",snapshots[0],
                    "--verdict",self.folder/"post-replay-verdict.json"])
            if not (self.folder/"data.json").exists():
                self.work("confirm-data",["--readback",self.folder/"post-replay-verdict.json"])
            data = load(self.folder/"data.json")
            require(data["snapshot_id"] == snapshots[-1] and data["counts"] == v["counts"] and data["status"] == v["status"]
                    and data["range_sha256"] == self.range_sha and data["manifest_sha256"] == sha, "stale timing receipt")
            skip = managed.job("completed-retry",["--action","ingest"],"SUCCESS",{"RECEIPT"})["RECEIPT"]
            require(skip["already_committed"] is True and skip["snapshot_id"] == snapshots[-1], "retry wrote a new fact snapshot")
        timeline = self.work("timeline")
        sql = managed.athena(snapshots[-1],facts[-1])
        counts, cp = v["counts"], v["checkpoint"]
        result = dict(**self.identity, source_rows=TOTAL, relay_acks=self.relay_receipt["acknowledged_records"],
            unique_db_marks=self.relay_receipt["unique_db_marks"], transport_duplicates=self.physical-TOTAL,
            relay_fault_acks=DUPLICATES, relay_fault_db_marks=0, post_commit_rows=facts[0],post_replay_rows=facts[1],
            post_commit_snapshot_id=snapshots[0],post_replay_snapshot_id=snapshots[-1], status=v["status"],
            receipt_snapshot_id=cp["receipt_snapshot_id"], receipt_snapshot_matches=cp["receipt_snapshot_id"] == snapshots[0],
            post_commit_checkpoint_completed=False, post_replay_checkpoint_completed=cp["completed"], no_op_retry=True,
            mismatched_groups=counts["mismatched_windows"], source_sha256=sha, range_sha256=self.range_sha,
            readiness_status=timeline["api_readiness"]["status"], application_post_status=timeline["application_post"]["status"],
            canary_gate_status=timeline["canary_gate"]["status"], data_recovery_s=timeline["data"]["recovery_s"],
            verdict_observed_s=timeline["data"]["verdict_observed_s"], athena_query_id=sql["query_id"],
            athena_workgroup=sql["workgroup"], athena_engine=sql["effective_engine"], athena_rows=sql["facts"],
            athena_distinct_events=sql["events"], athena_distinct_entries=sql["entries"])
        if is_fresh(self.c):
            result["provenance"] = self.provenance
        result.update({k:self.relay_receipt[k] for k in ("starting_offsets","ending_offsets")})
        result.update({k:counts[k] for k in (*DIFFERENCES,"source_windows","actual_windows") if k!="mismatched_windows"})
        other = "candidate" if self.name == "baseline" else "baseline"
        if (self.folder.parent/other/"arm-summary.json").exists():
            pair = self.work("compare")
            freeze(self.folder.parent/"matched.json",pair)
        freeze(self.folder/"arm-summary.json", result)
        self.progress("arm","completed",sink_status=v["status"],fact_count=facts[-1])


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--contract",type=Path,required=True)
    cli.add_argument("--arm",choices=["baseline","candidate"],required=True)
    args = cli.parse_args()
    require(args.contract == HOST/"contract.json" and ROOT == (HOST/"checkout").resolve(),
            "expected fixed contract in approved private checkout")
    os.umask(0o077)
    c = read_json(args.contract)
    from common import valid_run
    valid_run(c["run_id"])
    with tempfile.TemporaryDirectory(dir=HOST) as scratch:
        bind_environment(Path(scratch))
        import boto3
        a = Arm(c,args.arm,boto3.Session(region_name=REGION))
        def expired(*_):
            raise TimeoutError("campaign cleanup cutoff reached")
        signal.signal(signal.SIGALRM, expired)
        signal.setitimer(signal.ITIMER_REAL,a.remaining())
        a.folder.parent.mkdir(mode=0o700,parents=True,exist_ok=True)
        with (a.folder.parent/"experiment.lock").open("a") as lock:
            fcntl.flock(lock,fcntl.LOCK_EX | fcntl.LOCK_NB)
            a.progress("arm","started")
            try:
                if (a.folder/"arm-summary.json").exists():
                    from evidence_export import read_summary
                    read_summary(c,args.arm)
                    a.progress("arm","completed")
                    return
                a.execute()
            except Exception as exc:
                a.progress(a.last_stage,"failed",error_type=type(exc).__name__)
                raise
            finally:
                signal.setitimer(signal.ITIMER_REAL,0)


if __name__ == "__main__":
    main()
