"""Offline operator tests. All service responses and SSM execution are fixtures."""
import copy
import hashlib
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import MagicMock, Mock, patch
from uuid import UUID

import workload_steps as op
import paired_cohort


def uid(n):
    return str(UUID(int=n))


def summary(c, arm):
    b = arm == "baseline"
    topic = f"raffle.{c['session']}.{c['run_id']}.{arm}"
    start = {"0": 30, "1": 10, "2": 6}
    end = {"0": 3430, "1": 3310, "2": 3406}
    last = 20200 if b else 10000
    snap = 2**62 + 303
    row = dict(session_id=c["session"], run_id=c["run_id"], arm=arm, source_rows=10000,
               unique_db_marks=10000, relay_acks=10100, relay_fault_acks=100, relay_fault_db_marks=0,
               transport_duplicates=100, topic=topic, starting_offsets={topic: start}, ending_offsets={topic: end},
               range_sha256=op.digest(op.canonical([topic, {"start": start, "end": end}])),
               source_sha256=("a" if b else "b") * 64, post_commit_rows=10100 if b else 10000,
               post_replay_rows=last, post_commit_snapshot_id=snap - b, post_replay_snapshot_id=snap,
               receipt_snapshot_id=snap, receipt_snapshot_matches=not b, no_op_retry=True,
               post_commit_checkpoint_completed=False, post_replay_checkpoint_completed=True,
               source_windows=100, actual_windows=100, mismatched_groups=100 if b else 0,
               duplicate_entry_ids=last-10000, duplicate_event_ids=last-10000, absolute_window_count_delta=last-10000,
               athena_rows=last, athena_distinct_events=10000, athena_distinct_entries=10000,
               athena_query_id=uid(30 + b), athena_engine="Athena engine version 3", athena_workgroup="rd-"+c["session"],
               readiness_status="no_interruption_observed", application_post_status="unobserved",
               canary_gate_status="unobserved", verdict_observed_s=3.25, data_recovery_s=None if b else 3.25,
               status="corruption_detected" if b else "reconciled")
    row.update(dict.fromkeys(("missing_event_ids", "missing_entry_ids", "extra_event_ids", "extra_entry_ids",
                              "invalid_envelopes", "missing_windows", "extra_windows", "payload_mismatches"), 0))
    return row


class WorkloadFixture(unittest.TestCase):
    session, run_id = "sample-abc", "offline"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.c = dict(account="111111111111", session=self.session, approval="SS0-20261124-off",
                      run_id=self.run_id, usdkrw=1600, stack_id="foundation", bootstrap_id="bootstrap", managed_data_id="data",
                      application_policy_id="policy", checkout_sha256="0"*64, start_epoch=int(time.time()))
        self.pin = op.operator_image.approved_pin(self.c)
        self.op = op.WorkloadSteps.__new__(op.WorkloadSteps)
        self.op.c, self.op.sdk = self.c, Mock()
        self.op.folder = self.folder
        self.app = self.op.app = Mock()
        self.app.installed, self.app.c = self.c, self.c
        self.app.local = self.folder / "application-steps"
        self.app.local.mkdir(mode=0o700)
        self.h = dict(runner_id="i-offline", checkout_sha256=self.c["checkout_sha256"])
        plan = "9" * 64
        self.done = dict(status="completed", **{k:self.c[k] for k in op.IDENTITY}, **self.h,
                         installed_contract_sha256="1"*64, plan_sha256=plan, outputs_version="rev.1", commands={})
        self.stages = {}
        for i, name in enumerate(op.application.STEPS, 1):
            options = {"plan_sha256":plan} if name == "app-apply" else {}
            self.done["commands"][name] = uid(i)
            entry = dict(phase="completed", status="Success", command_id=uid(i),
                         request_sha256=op.application.request_digest(self.c, name, options))
            if name == "app-plan":
                entry["plan_sha256"] = plan
            if name == "app-deploy":
                entry["outputs_version"] = "rev.1"
            self.stages[name] = entry
            op.application.persist(self.app.local/(name+".json"), entry)

        op.application.persist(self.app.local / "completed.json", self.done)
        self.binding = dict(history=self.h, installed_contract_sha256="1"*64, vpc_id="vpc")
        self.row = {"session_id": self.session, "run_id": self.run_id, op.application.JOURNAL: {"stages": self.stages},
                    "runner_fence": {"phase": "resumed", "instance_id": self.h["runner_id"]}}
        self.app.read.side_effect = lambda: copy.deepcopy(self.row)
        self.app.admission.return_value = self.binding
        self.app.output_version.return_value = "rev.1"
        self.cf, self.athena = Mock(), Mock()
        self.op.sdk.client.side_effect = {"cloudformation":self.cf, "athena":self.athena, "ecr":Mock()}.__getitem__
        self.cf.describe_stacks.return_value = {"Stacks":[{"StackId":"data","StackStatus":"CREATE_COMPLETE"}]}
        self.queries = {}
        self.summaries = {a: summary(self.c, a) for a in op.ARMS}
        for arm, s in self.summaries.items():
            db = "rd_" + self.session.replace("-", "_") + "_" + arm
            key = hashlib.sha256(json.dumps([self.session, self.run_id, arm]).encode()).hexdigest()[:24]
            sql = ('SELECT count(*) AS facts, count(DISTINCT event_id) AS events, '
                   f'count(DISTINCT entry_id) AS entries FROM "{db}"."raffle_{key}_{arm}_facts" '
                   f'FOR VERSION AS OF {s["receipt_snapshot_id"]}')
            self.queries[s["athena_query_id"]] = dict(QueryExecutionId=s["athena_query_id"], Query=sql,
                WorkGroup="rd-" + self.session, Status={"State":"SUCCEEDED"}, Statistics={"DataScannedInBytes":3000},
                QueryExecutionContext={"Catalog":"AwsDataCatalog","Database":db},
                EngineVersion={"EffectiveEngineVersion":"Athena engine version 3"})
        self.athena.get_query_execution.side_effect = lambda QueryExecutionId: {"QueryExecution":self.queries[QueryExecutionId]}
        def results(QueryExecutionId, MaxResults):
            self.assertEqual(MaxResults, 3)
            facts = "20200" if QueryExecutionId == uid(31) else "10000"
            return {"ResultSet":{"Rows":[{"Data":[{"VarCharValue":v} for v in values]}
                    for values in (("facts","events","entries"),(facts,"10000","10000"))]}}
        self.athena.get_query_results.side_effect = results
        self.sent, self.history, self.tokens = [], {}, {}
        self.app.matching.side_effect = lambda h, sha, attempt_token=None: [
            cid for cid in self.history.get(sha, []) if attempt_token is None or self.tokens.get(cid)==attempt_token]
        self.app.not_sent.side_effect = lambda *args: op.application.ApplicationSteps.not_sent(self.app, *args)
        self.pair = self.enterContext(patch.object(paired_cohort, "verify_paired_cohort", return_value={
            "matched_logical_pairs":10000, "normalized_sha256":"6"*64}))
        self.app.cli.side_effect = self.cli
        def cas(key, old, new, *, dispatch=False):
            self.assertEqual(self.row.get(key), old)
            self.row[key] = copy.deepcopy(new)
        self.op.store_claim = Mock(side_effect=cas)
        self.enterContext(patch.object(op, "verify_cloud_timer"))
        registry = self.c["account"] + ".dkr.ecr." + op.REGION + ".amazonaws.com"
        repo = "kyobo-" + self.session + "/data-pipeline-app"
        self.dest = self.enterContext(patch.object(op.operator_image, "destination",return_value=(registry,repo,"rev.1")))
        self.publish = self.enterContext(patch.object(op.operator_image, "publish", return_value=dict(
            session_id=self.c["session"], run_id=self.c["run_id"], image_ref=registry+"/"+repo+"@"+self.pin.manifest,
            image_digest=self.pin.manifest, config_digest=self.pin.config, status="published",
            application_outputs_version="rev.1")))
        self.enterContext(patch.object(op.operator_image, "remote",return_value=True))

    def witness(self, token, phase, action, sha, **fields):
        self.row["runner_attempt_"+token] = dict(phase=phase, attempt_token=token, action=action,
                request_sha256=sha, runner_id=self.h["runner_id"], foundation_id=self.c["stack_id"],
                bootstrap_id=self.c["bootstrap_id"], managed_data_id=self.c["managed_data_id"],
                checkout_sha256=self.c["checkout_sha256"], **fields)

    def revoke(self, verb, action, *args, expected_request_sha256):
        token = args[args.index("--attempt-token")+1]
        self.witness(token, "not-sent", action, expected_request_sha256)
        raise op.application.DispatchNotSent("staging_revoked")

    def cli(self, verb, *args, expected_request_sha256=None):
        if verb == "reconcile-dispatch":
            lease = self.row.pop("runner_dispatch")
            self.witness(self.tokens[args[1]], "sent", lease["action"], lease["digest"], command_id=args[1])
            return {"status":"dispatch-reconciled", "command_id":args[1], "runner_id":self.h["runner_id"]}
        if verb == "run":
            action, flag, token_flag, token, option, value = args
            self.assertEqual(token_flag, "--attempt-token")
            self.assertRegex(token, "^[0-9a-f]{32}$")
            self.assertEqual(flag, "--async")
            options = {option[2:].replace("-","_"):value}
            sha = op.application.request_digest(self.c, action, options)
            command = uid(100 + len(self.sent))
            self.assertEqual(sha, expected_request_sha256)
            self.witness(token, "sent", action, sha, command_id=command)
            self.tokens[command] = token
            self.sent.append((command, action, options))
            self.history.setdefault(sha, []).append(command)
            return {"status":"submitted", "runner_id":self.h["runner_id"], "command_id":command}
        self.assertEqual((verb,args[0]), ("status","--command-id"))
        cid, action, options = next(row for row in self.sent if row[0]==args[1])
        result = dict(status="Success", command_id=cid, runner_id=self.h["runner_id"], action=action)
        if action == "run-arm":
            result["summary"] = self.summaries[options["arm"]]
        return result


class OperatorTest(WorkloadFixture):
    def test_staged_run_and_resume_verify_exact_requests_and_queries(self):
        early = self.op.run("runtime-check")
        self.assertEqual(early["status"], "runtime-checked")
        self.athena.get_query_execution.assert_not_called()
        self.assertFalse((self.folder/"completed.json").exists())
        result = self.op.run("compare")
        self.assertEqual(result["status"], "completed")
        self.assertEqual([(a, opt) for _,a,opt in self.sent],
                [("runtime-deploy", {"image_digest":self.pin.manifest}),
                 ("runtime-check", {"image_digest":self.pin.manifest}),
                 ("run-arm", {"arm":"baseline"}), ("run-arm", {"arm":"candidate"})])
        self.assertEqual(self.op.run("compare"), result)
        self.assertEqual(len(self.sent), 4)
        self.assertEqual(self.publish.call_count, 1)
        self.assertEqual(self.athena.get_query_results.call_count, 4)
        self.athena.start_query_execution.assert_not_called()
        self.pair.assert_called_with(self.op.sdk, self.c, *[self.summaries[a] for a in op.ARMS])
        self.assertEqual(result["comparison"]["paired_cohort"], self.pair.return_value)
        self.assertEqual(op.read_proof(self.folder/"completed.json"), result)
        self.assertEqual(result["comparison_sha256"], op.digest(op.canonical(result["comparison"])))

    def test_handoff_or_output_drift_stops_before_publish(self):
        for change in ("request","version","generation","file_mode"):
            with self.subTest(change=change):
                stage = self.app.local/"app-apply.json"
                if change=="request":
                    op.application.persist(stage,{**self.stages["app-apply"],"command_id":uid(98)})
                if change=="version":
                    self.app.output_version.return_value = "unrelated"
                if change=="generation":
                    self.cf.describe_stacks.return_value["Stacks"][0]["StackStatus"] = "CREATE_IN_PROGRESS"
                if change=="file_mode":
                    stage.chmod(0o644)
                with self.assertRaises(ValueError):
                    self.op.run("compare")
                op.application.persist(stage,self.stages["app-apply"])
                self.app.output_version.return_value = "rev.1"
                self.cf.describe_stacks.return_value["Stacks"][0]["StackStatus"] = "CREATE_COMPLETE"
        self.publish.assert_not_called()
        self.assertFalse(self.sent)

    def test_changed_image_receipt_or_destination(self):
        self.op.admit()
        self.dest.return_value = (*self.dest.return_value[:2],"alien")
        with self.assertRaisesRegex(ValueError,"another application outputs"):
            self.op.image()
        self.publish.assert_not_called()
        self.dest.return_value = (*self.dest.return_value[:2],"rev.1")
        self.publish.return_value["image_digest"] = "sha256:"+"a"*64
        with self.assertRaisesRegex(ValueError,"image or application"):
            self.op.image()

    def test_lost_send_reply_recovers_single_original_and_releases_transport(self):
        self.op.admit()
        args = ("runtime-deploy","runtime-deploy",{"image_digest":self.pin.manifest})
        def lose(verb, *options, **kw):
            self.cli(verb, *options, **kw)
            sha, = self.history
            self.witness(options[3], "sending", args[1], sha)
            self.row["runner_dispatch"] = {"token":"rd-dispatch-"+options[3], "digest":sha, "phase":"sending", "action":args[1]}
            raise TimeoutError("lost SSM response")
        self.app.cli.side_effect = lose
        with self.assertRaises(TimeoutError):
            self.op.stage(*args)
        self.app.cli.side_effect = self.cli
        result = self.op.stage(*args)
        self.assertEqual(result["command_id"], self.sent[0][0])
        self.assertNotIn("runner_dispatch", self.row)
        self.assertEqual(len(self.sent), 1)

    def test_missing_or_multiple_matches_never_resends(self):
        self.op.admit()
        args = ("run-arm-baseline","run-arm",{"arm":"baseline"})
        self.app.cli.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.op.command(*args)
        sha = op.application.request_digest(self.c,args[1],args[2])
        for ids in ([],[uid(1),uid(2)]):
            self.history[sha] = ids
            self.tokens.update({cid:self.row["workload_run_arm_baseline"]["attempt_token"] for cid in ids})
            with self.assertRaisesRegex(ValueError,"dispatch unresolved"):
                self.op.command(*args)
        self.assertEqual(self.app.cli.call_count, 1)

    def test_wrong_sql_or_result_stops_before_candidate(self):
        self.queries[uid(31)]["Query"] = self.queries[uid(31)]["Query"].split(" FOR VERSION")[0]
        with self.assertRaisesRegex(ValueError,"Athena execution"):
            self.op.run("compare")
        self.assertEqual(len(self.sent), 3)
        self.athena.get_query_results.assert_not_called()
        with self.assertRaisesRegex(ValueError,"Athena readback"):
            self.athena.get_query_results.side_effect = lambda **kw: {"ResultSet":{"Rows":[]}}
            op.athena_evidence(self.athena, self.c, "candidate", self.summaries["candidate"])
        self.assertFalse((self.folder/"completed.json").exists())

    def test_unbound_receipt_and_invalid_counters_fail(self):
        for arm, fields in (("candidate", {"receipt_snapshot_id": 27}), ("baseline", {"duplicate_event_ids":100}),
                            ("baseline", {"data_recovery_s":1}), ("candidate", {"relay_acks":10000}),
                            ("candidate", {"canary_gate_status":"Successful"})):
            with self.subTest(arm=arm, fields=fields), self.assertRaises(ValueError):
                op.arm_result(self.c,arm,{**self.summaries[arm], **fields})

    def test_actual_transport_cli_marker_join_for_each_request_shape(self):
        self.app.contract_path, self.app.profile = self.folder/"runner-contract.json", "recovery-example"
        for action, options in (("run-arm", {"arm":"baseline"}),
                                ("runtime-check", {"image_digest": self.pin.manifest})):
            sha = op.application.request_digest(self.c,action,options)
            token = "3"*32
            argv = [action,"--async","--attempt-token",token,
                    *[v for k,value in options.items() for v in ("--"+k.replace("_","-"),value)]]
            op.application.persist(self.app.contract_path, self.app.installed)
            self.witness(token, "not-sent", action, sha)
            marker = dict(status="not-sent", action=action, request_sha256=sha,
                          runner_id=self.h["runner_id"], attempt_token=token)
            proc = MagicMock(returncode=75)
            proc.communicate.return_value = (json.dumps(marker), "")
            with patch.object(op.application.subprocess,"Popen",return_value=proc):
                with self.assertRaises(op.application.DispatchNotSent) as caught:
                    op.application.ApplicationSteps.cli(self.app, "run", *argv, expected_request_sha256=sha)
                self.assertEqual(caught.exception.code, "staging_revoked")
                self.row["runner_attempt_"+token]["phase"] = "sending"
                with self.assertRaisesRegex(RuntimeError, "unproven"):
                    op.application.ApplicationSteps.cli(self.app, "run", *argv, expected_request_sha256=sha)

    def test_local_prelaunch_retries_only_on_next_invocation(self):
        self.app.cli.side_effect = op.application.DispatchNotSent("local_prelaunch")
        with self.assertRaisesRegex(RuntimeError, "confirmed unsent"):
            self.op.run("runtime-check")
        key = "workload_runtime_deploy"
        token = self.row[key]["attempt_token"]
        self.assertEqual(self.row[key]["phase"], "not-sent")
        self.assertEqual(self.app.cli.call_count, 1)
        self.app.cli.side_effect = self.cli
        self.op.run("runtime-check")
        self.assertEqual(len(self.sent), 2)
        self.assertNotEqual(token, self.row[key]["attempt_token"])
        self.assertEqual(self.row[key]["unsent_attempts"], [{"attempt_token":token,"reason":"local_prelaunch"}])
        self.assertEqual(self.app.admission.call_count, 2)

    def test_staging_revoked_after_lost_reply_requires_matching_witness(self):
        self.op.admit()
        args = ("run-arm-baseline","run-arm",{"arm":"baseline"})
        self.app.cli.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.op.command(*args)
        claim = self.row["workload_run_arm_baseline"]
        token = claim["attempt_token"]
        witness = {"action":"run-arm","runner_id":self.h["runner_id"],"attempt_token":token,
                   "request_sha256":claim["request_sha256"],"phase":"not-sent","bootstrap_id":self.c["bootstrap_id"],
                   "foundation_id":self.c["stack_id"],"managed_data_id":"foreign","checkout_sha256":self.c["checkout_sha256"]}
        self.row["runner_attempt_"+token] = witness
        with self.assertRaisesRegex((RuntimeError,ValueError),"foreign binding"):
            self.op.command(*args)
        witness["managed_data_id"] = self.c["managed_data_id"]
        with self.assertRaisesRegex(RuntimeError,"staging_revoked"):
            self.op.command(*args)
        self.assertEqual(self.app.cli.call_count, 1)
        self.app.cli.side_effect = self.cli
        self.op.stage(*args)
        self.assertEqual(len(self.sent),1)
        self.assertNotEqual(token,self.tokens[self.sent[0][0]])

    def test_confirmed_unsent_budget_and_ambiguous_exception(self):
        self.op.admit()
        args = ("runtime-deploy","runtime-deploy",{"image_digest":self.pin.manifest})
        self.app.cli.side_effect = self.revoke
        for _ in range(op.MAX_ATTEMPTS):
            with self.assertRaisesRegex(RuntimeError,"confirmed unsent"):
                self.op.command(*args)
        with self.assertRaisesRegex(ValueError,"attempt limit"):
            self.op.command(*args)
        self.assertEqual(self.app.cli.call_count,op.MAX_ATTEMPTS)
        self.app.cli.side_effect = FileNotFoundError("an arbitrary later read")
        with self.assertRaises(FileNotFoundError):
            self.op.command("runtime-check","runtime-check",args[2])
        self.assertEqual(self.row["workload_runtime_check"]["phase"], "claimed")

    def test_cancel_prelaunch_gap_stops_without_dispatching_a_replacement(self):
        self.op.admit()
        key = "workload_runtime_deploy"
        args = ("runtime-deploy","runtime-deploy",{"image_digest":self.pin.manifest})
        self.app.cli.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.op.command(*args)
        token = self.row[key]["attempt_token"]
        self.app.cli.side_effect = self.revoke
        self.assertEqual(self.op.cancel_staging(args[0])["phase"], "not-sent")
        self.assertEqual(self.sent, [])
        self.assertEqual(self.row["runner_attempt_"+token]["phase"], "not-sent")
        self.app.cli.side_effect = self.cli
        self.op.run("runtime-check")
        self.assertNotEqual(self.row[key]["attempt_token"], token)

    def test_missing_revocation_witness_and_ambiguous_cancel(self):
        self.op.admit()
        args = ("runtime-deploy","runtime-deploy",{"image_digest":self.pin.manifest})
        self.app.cli.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.op.command(*args)
        with self.assertRaises(TimeoutError):
            self.op.cancel_staging(args[0])
        self.assertEqual(self.row["workload_runtime_deploy"]["phase"], "claimed")
        self.app.cli.side_effect = self.revoke
        self.op.cancel_staging(args[0])
        del self.row["runner_attempt_"+self.row["workload_runtime_deploy"]["attempt_token"]]
        with self.assertRaisesRegex(ValueError, "lost its transport witness"):
            self.op.command(*args)
        self.assertFalse(self.sent)

    def test_claim_cas_pins_original_generation_and_fence(self):
        self.op.admitted = {k:self.c.get(k, True) for k in (*op.application.GENERATION_FIELDS,
                    *op.application.REPAIR_FIELDS)}
        self.op.admitted["session_id"] = self.session
        self.op.admitted[op.application.JOURNAL] = {"binding": self.binding, "stages": self.stages}
        del self.op.store_claim
        self.app.key = {"session_id":self.c["session"]}
        self.op.store_claim("workload_runtime_deploy", None, {"phase":"claimed"}, dispatch=True)
        kw = self.app.table.update_item.call_args.kwargs
        self.assertIn("attribute_not_exists(runner_dispatch)",kw["ConditionExpression"])
        self.assertEqual(kw["Key"], {"session_id": self.session})
        for k in self.op.admitted.keys() - {"session_id"}:
            name, = [n for n,v in kw["ExpressionAttributeNames"].items() if v==k]
            self.assertIn(name+"=", kw["ConditionExpression"])
        self.op.store_claim("workload_runtime_deploy", {"phase":"claimed"}, {"phase":"not-sent"})
        kw = self.app.table.update_item.call_args.kwargs
        self.assertIn("#stage=:prior",kw["ConditionExpression"])
        self.assertEqual(kw["ExpressionAttributeValues"][":prior"], {"phase":"claimed"})

    def test_pair_verification_failure_never_creates_completed(self):
        self.pair.side_effect = ValueError("overlapping physical IDs")
        with self.assertRaisesRegex(ValueError, "overlapping"):
            self.op.run("compare")
        self.assertFalse((self.folder/"completed.json").exists())
        self.assertEqual(self.athena.get_query_results.call_count,2)

    def test_terminal_ssm_success_requires_same_durable_sent_command(self):
        self.op.run("runtime-check")
        token = self.row["workload_runtime_deploy"]["attempt_token"]
        self.row["runner_attempt_"+token]["command_id"] = uid(999)
        with self.assertRaisesRegex(ValueError,"durable sent witness"):
            self.op.run("compare")
        self.assertEqual(len(self.sent), 2)

    def test_same_source_across_arms_rejected(self):
        self.summaries["candidate"]["source_sha256"] = self.summaries["baseline"]["source_sha256"]
        with self.assertRaisesRegex(ValueError,"reused source"):
            self.op.run("compare")
        self.assertFalse((self.folder/"completed.json").exists())


class FreshOperatorTest(WorkloadFixture):
    session, run_id = op.application.FRESH_CAMPAIGN

    def setUp(self):
        super().setUp()
        del self.row["runner_fence"]
        self.row.update({k:self.c.get(k, "pin-" + k) for k in (*op.application.GENERATION_FIELDS,
                                                               *op.application.FRESH_PINS)})
        self.row.update(state="armed", session_id=self.session, foundation_id=self.c["stack_id"],
                        checkout_sha256=self.c["checkout_sha256"], runner_provisioned=True, application_intent=True)
        for i, (key, field) in enumerate(op.application.BOOTSTRAP_IDS.items(), 90):
            self.row[key] = self.h[field] = uid(i)
        self.binding.update(mode="fresh", registry={k:self.row[k] for k in op.application.FRESH_PINS})
        self.row[op.application.JOURNAL]["binding"] = self.binding
        self.done.update(mode="fresh", binding_sha256=op.application.binding_sha256(self.binding))
        op.application.persist(self.app.local / "completed.json", self.done)
        for i, (name, stage) in enumerate(self.stages.items(), 1):
            token = f"{i:032x}"
            stage["attempt_token"] = token
            self.witness(token, "sent", name, stage["request_sha256"], command_id=stage["command_id"])
            op.application.persist(self.app.local / (name+".json"), stage)
        self.outputs = {role + "Arn": f"arn:aws:iam::{self.c['account']}:role/{role}"
                        for role in ("RelayRole", "CallerRole", "SparkRoleB", "SparkRoleC", "ReadbackRoleB", "ReadbackRoleC")}
        runner = f"arn:aws:iam::{self.c['account']}:role/RunnerRole"
        stack, = self.cf.describe_stacks.return_value["Stacks"]
        stack.update(Outputs=[{"OutputKey":k, "OutputValue":v} for k,v in self.outputs.items()],
                     Parameters=[{"ParameterKey":"RunnerRoleArn", "ParameterValue":runner}])
        self.cf.get_paginator.return_value.paginate.return_value = [{"StackResourceSummaries":[
            {"LogicalResourceId":k[:-3], "PhysicalResourceId":v.split("/")[-1], "ResourceType":"AWS::IAM::Role"}
            for k,v in self.outputs.items()]}]
        for arm in op.ARMS:
            self.summaries[arm]["provenance"] = op.arm_provenance(self.c, arm, runner, self.outputs)

    def test_complete_and_rejoin_share_verified_digest_and_roles(self):
        result = self.op.run("compare")
        self.assertEqual(self.op.run("compare"), result)
        self.assertEqual(len(self.sent), 4)
        self.assertEqual((result["image_digest"], result["config_digest"]), (self.pin.manifest, self.pin.config))
        for arm in op.ARMS:
            proof = result["comparison"][arm]["provenance"]
            self.assertEqual(proof["image_digest"], self.pin.manifest)
            lane = "B" if arm == "baseline" else "C"
            self.assertEqual(proof["spark_role_arn"], self.outputs["SparkRole" + lane + "Arn"])
        for label in self.op.actions():
            claim = self.row["workload_" + label.replace("-", "_")]
            self.assertEqual(claim["binding_sha256"], op.digest(op.canonical(self.done)))
            self.assertEqual(claim["application_binding_sha256"], self.done["binding_sha256"])

    def test_cas_pins_fresh_ownership_and_absence(self):
        self.op.admit()
        del self.op.store_claim
        self.op.store_claim("workload_runtime_check", None, {"phase":"claimed"}, dispatch=True)
        kw = self.app.table.update_item.call_args.kwargs
        guard = kw["ConditionExpression"]
        for field in (*op.application.FRESH_ABSENT, "runner_dispatch"):
            self.assertIn("attribute_not_exists(" + field + ")", guard)
        for name, field in kw["ExpressionAttributeNames"].items():
            if field in (*op.application.GENERATION_FIELDS, *op.application.FRESH_PINS, *op.application.BOOTSTRAP_IDS):
                self.assertIn(name + "=", guard)
        self.assertIn("#journal=:journal", guard)
        self.assertEqual(kw["ExpressionAttributeValues"][":journal"], self.row[op.application.JOURNAL])

    def test_foreign_request_binding_or_role_stops(self):
        self.op.admit()
        for args in (("runtime-check", "runtime-check", {"image_digest":op.operator_image.LEGACY.manifest}),
                     ("run-arm-baseline", "run-arm", {"arm":"candidate"}), ("other", "app-teardown", {})):
            with self.assertRaisesRegex(ValueError, "scope"):
                self.op.command(*args)
        self.assertFalse(self.sent)
        self.summaries["baseline"]["provenance"]["spark_role_arn"] = self.outputs["SparkRoleCArn"]
        with self.assertRaisesRegex(ValueError, "image or roles"):
            self.op.run("compare")
        self.assertEqual(len(self.sent), 3)
        self.assertFalse((self.folder / "completed.json").exists())

    def test_missing_application_witness_or_changed_binding_stops_before_image(self):
        token = self.stages["app-deploy"]["attempt_token"]
        del self.row["runner_attempt_" + token]
        with self.assertRaisesRegex(ValueError, "durable sent witness"):
            self.op.run("compare")
        self.binding["vpc_id"] = "foreign"
        with self.assertRaisesRegex(ValueError, "fresh admission binding"):
            self.op.run("compare")
        self.publish.assert_not_called()


class R2FreshOperatorTest(FreshOperatorTest):
    session, run_id = "example-r2-261130", "pair01"

    def test_shared_image_does_not_authorize_r1_repository_or_receipt(self):
        expected = self.publish.return_value
        self.assertIs(self.pin, op.operator_image.FRESH)
        self.assertEqual(op.image_receipt(self.c, expected), expected)
        for drift in ({"session_id": "example-ab-261130"},
                      {"image_ref": expected["image_ref"].replace(self.session, "example-ab-261130")}):
            with self.subTest(drift=drift), self.assertRaisesRegex(ValueError, "image or application"):
                op.image_receipt(self.c, {**expected, **drift})


class R3FreshOperatorTest(FreshOperatorTest):
    session, run_id = "example-r3-261130", "pair01"

    def test_r3_verdict_cannot_consume_cleanup_reserve(self):
        cutoff, hard_end = op.deadlines(self.c["start_epoch"])
        self.assertEqual((cutoff - self.c["start_epoch"], hard_end - cutoff), (21600, 7200))
        with self.assertRaisesRegex(ValueError, "verdict_observed_s"):
            op.arm_result(self.c, "baseline", {**self.summaries["baseline"], "verdict_observed_s": 21601})

    def test_previous_generation_image_receipt_is_rejected(self):
        self.assertIs(self.pin, op.operator_image.FRESH)
        receipt = self.publish.return_value.copy()
        receipt["image_ref"] = receipt["image_ref"].replace(self.session, "example-r2-261130")
        with self.assertRaisesRegex(ValueError, "image or application"):
            op.image_receipt(self.c, receipt)


if __name__ == "__main__":
    unittest.main()
