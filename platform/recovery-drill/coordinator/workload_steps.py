#!/usr/bin/env python3
"""Operate the two private recovery arms after verified application deployment."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import time
from uuid import uuid4
import sys

import boto3

DRILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(DRILL))
from botocore.exceptions import ClientError

import application_steps as application
from bootstrap.fresh_identity import is_fresh
from budget import deadlines
from campaign import read_receipt
from control import REGION, verify_cloud_timer
from experiment.evidence_export import arm_provenance, validate_summary
import operator_image

ARMS = ("baseline", "candidate")
MAX_ATTEMPTS = 3
IDENTITY = ("account", "session", "approval", "run_id", "stack_id", "bootstrap_id",
            "managed_data_id", "application_policy_id")


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def canonical(obj):
    return json.dumps(obj,sort_keys=True,separators=(",",":"),allow_nan=False).encode()


def image_receipt(c, result):
    pin = operator_image.approved_pin(c)
    uri = f"{c['account']}.dkr.ecr.{REGION}.amazonaws.com/kyobo-{c['session']}/data-pipeline-app"
    require((result["session_id"], result["run_id"], result["image_digest"]) ==
            (c["session"], c["run_id"], pin.manifest) and
            result["config_digest"] == pin.config and
            result["image_ref"] == uri + "@" + pin.manifest and
            result["status"] in ("published","already_present") and
            result["application_outputs_version"] not in ("","null",None), "image or application output binding differs")
    return result


def arm_result(c, arm, summary):
    s = validate_summary(c,arm,summary)
    start, end = (s[k][s["topic"]] for k in ("starting_offsets","ending_offsets"))
    physical = sum(end[p] - n for p,n in start.items())
    candidate = arm == "candidate"
    first, last = (10000,10000) if candidate else (10100,20200)
    surplus = last - 10000
    require(physical == s["relay_acks"] == 10100 and s["unique_db_marks"] == s["source_rows"] == 10000
            and s["transport_duplicates"] == s["relay_fault_acks"] == 100 and s["relay_fault_db_marks"] == 0,
            "relay marks, acknowledgements or partition range differ from the drill")
    require((s["post_commit_rows"], s["post_replay_rows"], s["athena_rows"]) == (first,last,last)
            and s["athena_distinct_events"] == s["athena_distinct_entries"] == 10000 and
            s["receipt_snapshot_matches"] == candidate, "unexpected replay count or snapshot lineage")
    require(s["source_windows"] == s["actual_windows"] > 0 and
            s["mismatched_groups"] == (0 if candidate else s["source_windows"])
            and s["absolute_window_count_delta"] == s["duplicate_entry_ids"] == s["duplicate_event_ids"] == surplus
            and all(s[k] == 0 for k in ("missing_entry_ids","missing_event_ids","extra_entry_ids","extra_event_ids",
                        "payload_mismatches","invalid_envelopes","missing_windows","extra_windows")),
            "independent source reconciliation differs from the expected failure/recovery")
    require(s["canary_gate_status"] == "unobserved" and s["verdict_observed_s"] is not None and
            s["data_recovery_s"] == (s["verdict_observed_s"] if candidate else None), "unbound recovery or canary timing")
    return s


def athena_evidence(service, c, arm, s):
    # Re-read the operator-visible query and its result by ID. The two queries were issued on the runner.
    database = "rd_" + c["session"].replace("-","_") + "_" + arm
    suffix = digest(json.dumps([c["session"],c["run_id"],arm]).encode())[:24]
    table = f"raffle_{suffix}_{arm}_facts"
    snapshot, query_id = s["post_replay_snapshot_id"], s["athena_query_id"]
    sql = (f'SELECT count(*) AS facts, count(DISTINCT event_id) AS events, '
           f'count(DISTINCT entry_id) AS entries FROM "{database}"."{table}" FOR VERSION AS OF {snapshot}')
    query = service.get_query_execution(QueryExecutionId=query_id)["QueryExecution"]
    require(query["QueryExecutionId"] == query_id and query["WorkGroup"] == s["athena_workgroup"]
            and query["Query"] == sql and query["QueryExecutionContext"]["Catalog"] == "AwsDataCatalog"
            and query["QueryExecutionContext"]["Database"] == database and query["Status"]["State"] == "SUCCEEDED"
            and query["EngineVersion"]["EffectiveEngineVersion"] == s["athena_engine"], "Athena execution identity or SQL differs")
    page = service.get_query_results(QueryExecutionId=query_id,MaxResults=3)
    rows = [[cell.get("VarCharValue") for cell in row["Data"]] for row in page["ResultSet"]["Rows"]]
    require(not page.get("NextToken") and rows == [["facts","events","entries"],
            [str(s[k]) for k in ("athena_rows","athena_distinct_events","athena_distinct_entries")]],
            "Athena readback differs from the runner evidence")
    return dict(query_id=query_id, database=database, table=table, snapshot_id=snapshot,
                workgroup=query["WorkGroup"], effective_engine=s["athena_engine"], sql_sha256=digest(sql.encode()),
                facts=int(rows[1][0]), distinct_events=int(rows[1][1]), distinct_entries=int(rows[1][2]),
                scanned_bytes=query["Statistics"]["DataScannedInBytes"])


def compare(c, arms, queries, cohort):
    b, k = (arms[a] for a in ARMS)
    require(b["source_sha256"] != k["source_sha256"] and b["range_sha256"] != k["range_sha256"] and
            b["athena_query_id"] != k["athena_query_id"], "reused source, Kafka range or Athena query across arms")
    for a in ARMS:
        s, q = arms[a], queries[a]
        require(q["query_id"] == s["athena_query_id"] and q["snapshot_id"] == s["receipt_snapshot_id"]
                and q["facts"] == s["post_replay_rows"], "comparison contains unrelated Athena or snapshot evidence")
    return dict(session_id=c["session"],run_id=c["run_id"],checkout_sha256=c["checkout_sha256"],
                image_digest=operator_image.approved_pin(c).manifest,baseline=b,candidate=k,athena=queries,paired_cohort=cohort)


def read_proof(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), "rb") as stream:
        st = os.fstat(stream.fileno())
        require(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600
                and st.st_uid == os.getuid() and 0 < st.st_size <= 65536,
                "expected small private operator-owned evidence file")
        return json.loads(stream.read(65537))


def check_handoff(c, installed, done, binding, stages, folder):
    require(done["status"] == "completed" and all(done[key] == c[key] for key in IDENTITY)
            and done["checkout_sha256"] == installed["checkout_sha256"] == binding["history"]["checkout_sha256"]
            and done["runner_id"] == binding["history"]["runner_id"]
            and done["installed_contract_sha256"] == binding["installed_contract_sha256"],
            "completed application and installed runner identities differ")
    if is_fresh(c):
        require(binding.get("mode") == done.get("mode") == "fresh"
                and done == application.transport.fresh_completed(c, binding, stages),
                "application receipt differs from the fresh admission binding")
    require(set(done["commands"]) == set(stages) == set(application.STEPS)
            and len(set(done["commands"].values())) == len(application.STEPS), "incomplete application command set")
    for name in application.STEPS:
        stage = stages[name]
        options = {"plan_sha256": done["plan_sha256"]} if name == "app-apply" else {}
        require(stage == read_proof(folder / (name + ".json"))
                and stage["phase"] == "completed" and stage["status"] == "Success"
                and stage["command_id"] == done["commands"][name] and re.fullmatch(application.UUID, stage["command_id"])
                and stage["request_sha256"] == application.request_digest(installed, name, options),
                "application stage differs from its registered request")
    require(done["plan_sha256"] == stages["app-plan"]["plan_sha256"]
            and done["outputs_version"] == stages["app-deploy"]["outputs_version"], "application outputs or plan changed")


class WorkloadSteps:
    def __init__(self, sdk, campaign, proof_dir, profile):
        self.sdk, self.c = sdk, campaign
        self.app = application.ApplicationSteps(sdk, campaign, proof_dir, profile)
        self.folder = proof_dir / "workload-steps"
        self.folder.mkdir(mode=0o700, exist_ok=True)
        application.private_dir(self.folder)

    def admit(self):
        row = self.app.read()
        binding = self.app.admission(row, existing_only=True)
        done = read_proof(self.app.local / "completed.json")
        check_handoff(self.c, self.app.installed, done, binding, row[application.JOURNAL]["stages"], self.app.local)
        if is_fresh(self.c):
            for name, stage in row[application.JOURNAL]["stages"].items():
                self.check_sent(row, name, stage)
        cf = self.sdk.client("cloudformation")
        stack, = cf.describe_stacks(StackName=done["managed_data_id"])["Stacks"]
        require(stack["StackId"] == done["managed_data_id"] and stack["StackStatus"] == "CREATE_COMPLETE",
                "workload requires the registered managed-data generation at CREATE_COMPLETE")
        require(self.app.output_version(final=True, vpc=binding["vpc_id"]) == done["outputs_version"],
                "application output object version differs from deploy")
        if is_fresh(self.c):
            outputs = application.cleanup.fields(stack["Outputs"], "OutputKey", "OutputValue")
            params = application.cleanup.fields(stack["Parameters"], "ParameterKey", "ParameterValue")
            roles = {r["LogicalResourceId"]: r["PhysicalResourceId"]
                     for page in cf.get_paginator("list_stack_resources").paginate(StackName=stack["StackId"])
                     for r in page["StackResourceSummaries"] if r["ResourceType"] == "AWS::IAM::Role"}
            for role in ("CallerRole", "RelayRole", "SparkRoleB", "SparkRoleC", "ReadbackRoleB", "ReadbackRoleC"):
                require(outputs[role + "Arn"] == f"arn:aws:iam::{self.c['account']}:role/{roles[role]}",
                        "managed-data role differs from its stack resource")
            self.provenance = {arm: arm_provenance(self.c, arm, params["RunnerRoleArn"], outputs)
                               for arm in ARMS}
        self.done, self.history, self.admitted = done, binding["history"], row
        self.binding_sha = digest(canonical(done))

    def image(self):
        registry, repo, version = operator_image.destination(self.c, self.sdk)
        require(version == self.done["outputs_version"], "image destination uses another application outputs version")
        path = self.folder / "image.json"
        if path.exists():
            image = image_receipt(self.c, read_proof(path))
            require(image["application_outputs_version"] == version
                    and image["image_ref"] == registry + "/" + repo + "@" + image["image_digest"]
                    and operator_image.remote(self.sdk.client("ecr"), self.c["account"], repo,
                                              "recovery-" + self.c["run_id"], operator_image.approved_pin(self.c)),
                    "saved image receipt differs from the immutable ECR image")
        else:
            image = image_receipt(self.c, operator_image.publish(self.c, self.sdk, expected_version=version))
            require(image["application_outputs_version"] == version, "application outputs changed during image publishing")
            application.persist(path, image)
        return image

    def store_claim(self, key, prior, new, *, dispatch=False):
        # Serialize operators on the campaign, including operators on different machines.
        journal = self.admitted[application.JOURNAL]
        names = {"#stage": key, "#journal": application.JOURNAL, "#checkout": "checkout_sha256"}
        values = {":new": new, ":journal": journal, ":yes": True, ":checkout": self.app.installed["checkout_sha256"]}
        clauses = application.generation_conditions(self.admitted, journal["binding"], names, values)
        clauses.extend(("#journal=:journal", "application_intent=:yes", "runner_provisioned=:yes",
                        "#checkout=:checkout"))
        if prior is None:
            clauses.append("attribute_not_exists(#stage)")
        else:
            clauses.append("#stage=:prior")
            values[":prior"] = prior
        if dispatch:
            clauses.append("attribute_not_exists(runner_dispatch)")
        self.app.table.update_item(Key=self.app.key, UpdateExpression="SET #stage=:new",
                ConditionExpression=" AND ".join(clauses), ExpressionAttributeNames=names,
                ExpressionAttributeValues=values)

    def mark_unsent(self, key, claim, reason):
        require(reason in ("local_prelaunch", "staging_revoked"), "unexpected dispatch exception")
        self.store_claim(key, claim, {**claim, "phase": "not-sent", "reason": reason})
        return {**claim, "phase": "not-sent", "reason": reason}

    def submit(self, key, prior, binding, action, options):
        # Only a new operator invocation can spend a new token after a proven non-send.
        verify_cloud_timer(self.c, self.sdk)
        require(not self.app.matching(self.history, binding["request_sha256"]), "command exists before new attempt")
        history = []
        if prior is not None:
            require(prior["reason"] in ("local_prelaunch", "staging_revoked"), "unproven previous attempt")
            if prior["reason"] == "staging_revoked":
                require(self.app.not_sent(self.app.read(), action, binding["request_sha256"], prior["attempt_token"]),
                        "revoked attempt lost its transport witness")
            history = [*prior["unsent_attempts"], {"attempt_token": prior["attempt_token"], "reason": prior["reason"]}]
        require(len(history) < MAX_ATTEMPTS, "confirmed unsent attempt limit reached")
        token = uuid4().hex
        claim = {**binding, "phase": "claimed", "attempt_token": token, "unsent_attempts": history}
        self.store_claim(key, prior, claim, dispatch=True)
        flags = [arg for k, v in options.items() for arg in ("--" + k.replace("_", "-"), v)]
        try:
            sent = self.app.cli("run", action, "--async", "--attempt-token", token, *flags,
                                expected_request_sha256=binding["request_sha256"])
        except application.DispatchNotSent as exc:
            self.mark_unsent(key, claim, exc.code)
            raise RuntimeError(f"{action} confirmed unsent ({exc.code}); rerun for a fresh attempt") from None
        require(sent["status"] == "submitted" and sent["runner_id"] == self.done["runner_id"],
                "unexpected transport acceptance")
        return claim, sent["command_id"]

    def actions(self):
        pin = operator_image.approved_pin(self.c)
        return {"runtime-deploy": ("runtime-deploy", {"image_digest": pin.manifest}),
                "runtime-check": ("runtime-check", {"image_digest": pin.manifest}),
                **{"run-arm-" + arm: ("run-arm", {"arm": arm}) for arm in ARMS}}

    def command(self, label, action, options):
        require(self.actions().get(label) == (action, options), "request exceeds approved workload scope")
        sha = application.request_digest(self.app.installed, action, options)
        binding = dict(binding_sha256=self.binding_sha, image_digest=operator_image.approved_pin(self.c).manifest, request_sha256=sha)
        if is_fresh(self.c):
            binding["application_binding_sha256"] = self.done["binding_sha256"]
        key = "workload_" + label.replace("-", "_")
        row = self.app.read()
        claim = row.get(key)
        if claim is not None:
            require(all(claim.get(k) == v for k, v in binding.items())
                    and re.fullmatch(r"[0-9a-f]{32}", claim.get("attempt_token", ""))
                    and claim["phase"] in ("claimed", "not-sent", "submitted"), "workload claim identity changed")
        if claim is None or claim["phase"] == "not-sent":
            claim, command_id = self.submit(key, claim, binding, action, options)
        elif claim["phase"] == "submitted":
            self.check_sent(row, action, claim)
            return claim
        else:
            token = claim["attempt_token"]
            if self.app.not_sent(row, action, sha, token):
                self.mark_unsent(key, claim, "staging_revoked")
                raise RuntimeError(f"{label} confirmed unsent (staging_revoked); rerun for a fresh attempt")
            ids = self.app.matching(self.history, sha, attempt_token=token)
            require(len(ids) == 1, f"{label} dispatch unresolved, token {token}; rejoin or use --cancel-staging {label}")
            command_id, = ids
            pending = row.get("runner_dispatch", {})
            if pending.get("token") == "rd-dispatch-" + token:
                require(pending.get("phase") == "sending" and pending.get("digest") == sha
                        and pending.get("action") == action, "foreign runner dispatch")
                proof = self.app.cli("reconcile-dispatch", "--command-id", command_id)
                require((proof["status"], proof["command_id"], proof["runner_id"]) ==
                        ("dispatch-reconciled", command_id, self.done["runner_id"]), "dispatch reconciliation differs")
        require(isinstance(command_id, str) and re.fullmatch(application.UUID, command_id), "invalid SSM command ID")
        bound = {**claim, "phase": "submitted", "command_id": command_id}
        self.check_sent(self.app.read(), action, bound)
        self.store_claim(key, claim, bound)
        return bound

    def check_sent(self, row, action, bound):
        token = bound["attempt_token"]
        # not_sent validates all generation, target, request and checkout fields on an existing witness.
        require(not self.app.not_sent(row, action, bound["request_sha256"], token), "accepted token was revoked")
        record = row.get("runner_attempt_" + token, {})
        require(record.get("phase") == "sent" and record.get("command_id") == bound["command_id"],
                "command lacks a matching durable sent witness")

    def cancel_staging(self, label):
        self.admit()
        actions = self.actions()
        require(label in actions, "invalid workload action")
        action, options = actions[label]
        key = "workload_" + label.replace("-", "_")
        row = self.app.read()
        claim = row.get(key)
        sha = application.request_digest(self.app.installed, action, options)
        require(claim and claim["phase"] == "claimed" and claim["request_sha256"] == sha
                and claim["binding_sha256"] == self.binding_sha and claim["image_digest"] == operator_image.approved_pin(self.c).manifest
                and (not is_fresh(self.c) or claim.get("application_binding_sha256") == self.done["binding_sha256"]),
                "no cancellable claim for this application deployment")
        token = claim["attempt_token"]
        require(not self.app.matching(self.history, sha, attempt_token=token), "command already visible; rejoin it")
        if self.app.not_sent(row, action, sha, token):
            return self.mark_unsent(key, claim, "staging_revoked")
        flags = [arg for k, v in options.items() for arg in ("--" + k.replace("_", "-"), v)]
        try:
            self.app.cli("cancel-staging", action, "--attempt-token", token, *flags, expected_request_sha256=sha)
        except application.DispatchNotSent as exc:
            require(exc.code == "staging_revoked", "staging cancellation lacked a durable witness")
            return self.mark_unsent(key, claim, exc.code)
        raise RuntimeError("transport did not confirm staging revocation")

    def stage(self, label, action, options):
        bound = self.command(label, action, options)
        command_id = bound["command_id"]
        cutoff = deadlines(self.c["start_epoch"])[0]
        while time.time() < cutoff:
            result = self.app.cli("status", "--command-id", command_id)
            require(result["command_id"] == command_id and
                    result.get("runner_id", self.done["runner_id"]) == self.done["runner_id"], "foreign SSM invocation")
            if result["status"] not in application.PENDING:
                break
            time.sleep(min(10, max(0, cutoff - time.time())))
        else:
            raise TimeoutError("cleanup cutoff reached observing " + label + " " + command_id)
        require(self.app.matching(self.history, bound["request_sha256"], attempt_token=bound["attempt_token"]) == [command_id]
                and result["runner_id"] == self.done["runner_id"] and result["action"] == action,
                "terminal SSM command differs from pinned request")
        record = {**bound, "action": action, "status": result["status"], "runner_id": result["runner_id"]}
        if result["status"] == "Success" and action == "run-arm":
            record["summary"] = arm_result(self.c, options["arm"], result["summary"])
            if is_fresh(self.c):
                require(record["summary"].get("provenance") == self.provenance[options["arm"]],
                        "arm evidence differs from the admitted image or roles")
        if result["status"] != "Success":
            record.update({k: result[k] for k in ("error_code", "exit_code") if k in result})
        path = self.folder / (label + ".json")
        if path.exists():
            require(read_proof(path) == record, "terminal stage evidence changed")
        else:
            application.persist(path, record)
        require(result["status"] == "Success", f"{label} ended {result['status']}, command {command_id}")
        return record

    def run(self, through):
        require(through in ("runtime-check", "compare"), "unexpected final stage")
        self.admit()
        image = self.image()
        commands = {}
        for action in ("runtime-deploy", "runtime-check"):
            commands[action] = self.stage(action, action, {"image_digest": image["image_digest"]})["command_id"]
        binding = {**self.done, "application_commands": self.done["commands"], "application_receipt_sha256": self.binding_sha,
                   "image_digest": image["image_digest"], "commands": commands}
        if is_fresh(self.c):
            binding.update(image_ref=image["image_ref"], config_digest=image["config_digest"],
                           application_outputs_version=image["application_outputs_version"])
        if through == "runtime-check":
            return {**binding, "status": "runtime-checked"}
        arms, queries = {}, {}
        for arm in ARMS:
            label = "run-arm-" + arm
            record = self.stage(label, "run-arm", {"arm": arm})
            commands[label] = record["command_id"]
            arms[arm] = record["summary"]
            queries[arm] = athena_evidence(self.sdk.client("athena"), self.c, arm, arms[arm])
        from paired_cohort import verify_paired_cohort
        cohort = verify_paired_cohort(self.sdk, self.c, arms["baseline"], arms["candidate"])
        pair = compare(self.app.installed, arms, queries, cohort)
        result = {**binding, "status": "completed", "comparison": pair, "comparison_sha256": digest(canonical(pair))}
        output = self.folder / "completed.json"
        if output.exists():
            require(read_proof(output) == result, "completed comparison differs from verified readback")
        else:
            application.persist(output, result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt", required=True, type=Path)
    parser.add_argument("--proof-dir", required=True, type=Path)
    parser.add_argument("--profile", choices=("recovery-example",), default="recovery-example")
    endpoint = parser.add_mutually_exclusive_group()
    endpoint.add_argument("--cancel-staging", choices=("runtime-deploy", "runtime-check", "run-arm-baseline", "run-arm-candidate"),
                          help="revoke one proven pre-send claim and exit")
    endpoint.add_argument("--through", choices=("runtime-check", "compare"), default="runtime-check",
                        help="compare runs both cohorts after runtime-check; default stops at runtime-check")
    args = parser.parse_args(argv)
    os.umask(0o077)
    os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"
    sdk = boto3.Session(profile_name=args.profile, region_name=REGION)
    try:
        operator = WorkloadSteps(sdk, read_receipt(args.receipt), args.proof_dir, args.profile)
        result = operator.cancel_staging(args.cancel_staging) if args.cancel_staging else operator.run(args.through)
    except ClientError as exc:
        sys.exit(f"workload operator stopped at {exc.operation_name} ({exc.response['Error']['Code']})")
    except (ValueError, RuntimeError, KeyError, OSError, subprocess.TimeoutExpired) as exc:
        sys.exit("workload operator stopped: " + str(exc))
    print(json.dumps(result, sort_keys=True, allow_nan=False))


if __name__ == "__main__":
    main()
