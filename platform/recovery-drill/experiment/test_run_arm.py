"""Offline contract fixtures. No cloud clients, processes, persisted campaign receipts or credentials."""
from contextlib import nullcontext
import gzip
import io
import json
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

import run_arm as app
import cloud_jobs
import evidence_export


class Orchestration(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.host = Path(tmp.name)
        for mod, key, value in [(app, "HOST", self.host), (evidence_export,"ROOT",self.host/"evidence")]:
            handle = patch.object(mod,key,value)
            handle.start()
            self.addCleanup(handle.stop)
        self.c = dict(run_id="offline",session="test-arm",account="111111111111",
                      approval="SS0-20261124-off", start_epoch=int(time.time()))

    def arm(self, name):
        a = app.Arm(self.c,name,Mock())
        a.folder.mkdir(parents=True,mode=0o700)
        a.out = {"Prefix"+a.lane:"s3://offline/lane/", "ClusterArn":"unit"}
        a.oracle = {"source_sha256":"a"*64}
        a.cluster = "unit"
        a.fact = "drill." + name + ".unit_facts"
        a.bounds = {"start":{"0":0,"1":0,"2":0},"end":{"0":3400,"1":3300,"2":3400}}
        a.range_sha = app.digest(app.canonical([a.identity["topic"],a.bounds]).encode())
        a.physical = 10100
        topic = a.identity["topic"]
        a.relay_receipt = {"acknowledged_records":10100,"unique_db_marks":10000,
            "starting_offsets":{topic:a.bounds["start"]},"ending_offsets":{topic:a.bounds["end"]}}
        return a

    def test_fresh_arm_requires_verified_runtime_digest_and_exact_roles(self):
        self.assert_fresh_arm_guards("example-ab-261130")

    def test_r2_arm_requires_verified_runtime_digest_and_exact_roles(self):
        self.assert_fresh_arm_guards("example-r2-261130")

    def test_r3_arm_requires_verified_runtime_digest_and_exact_roles(self):
        self.assert_fresh_arm_guards("example-r3-261130")

    def test_r3_runner_bundle_verifies_all_locked_jars_offline(self):
        import jar_cache
        folder = self.host / "jars"
        folder.mkdir()
        jar = folder / "connector.jar"
        locked = [{"name": jar.name, "sha256": app.digest(b"connector fixture")}]
        (self.host / "jars.lock.json").write_text(json.dumps(locked))
        with patch.object(jar_cache, "ADAPTER", self.host / "adapter.py"):
            with self.assertRaisesRegex(ValueError, "inventory"):
                jar_cache.bundled_jars(folder)
            jar.write_bytes(b"connector fixture")
            self.assertEqual(jar_cache.bundled_jars(folder), folder)
            jar.write_bytes(b"incorrect bytes")
            with self.assertRaisesRegex(ValueError, "digest"):
                jar_cache.bundled_jars(folder)

    def assert_fresh_arm_guards(self, session):
        self.c.update(session=session, run_id="pair01", stack_id="foundation", managed_data_id="data")
        from operator_image import FRESH, LEGACY
        role = "arn:aws:iam::111111111111:role/"
        for arm, lane in (("baseline", "B"), ("candidate", "C")):
            a = self.arm(arm)
            a.out.update({name+"Arn":role+name for name in ("RelayRole", "CallerRole", "SparkRole"+lane, "ReadbackRole"+lane)})
            prior = dict(session_id=self.c["session"], foundation_stack_id="foundation", image_digest=LEGACY.manifest)
            with self.assertRaisesRegex(ValueError, "runtime image"):
                a.bind_runtime(prior, {"RunnerRoleArn":role+"Runner"})
            prior["image_digest"] = FRESH.manifest
            a.bind_runtime(prior, {"RunnerRoleArn":role+"Runner"})
            self.assertEqual(a.provenance["spark_role_arn"], role+"SparkRole"+lane)
            sts = a.sdk.client.return_value
            with patch.dict(a.out, CallerRoleArn=role+"Other"), self.assertRaisesRegex(ValueError, "differs from preflight"):
                a.role("CallerRoleArn")
            sts.assume_role.assert_not_called()
            sts.assume_role.return_value = {"AssumedRoleUser":{"Arn": "foreign"}}
            with self.assertRaisesRegex(ValueError, "assumed workload role"):
                a.role("CallerRoleArn")
            sts.assume_role.assert_called_once_with(RoleArn=role+"CallerRole", RoleSessionName="experiment-"+arm,
                                                   DurationSeconds=3600)

    def test_both_state_machines_and_export(self):
        for name in ("baseline","candidate"):
            with self.subTest(name=name):
                a = self.arm(name)
                self.drive(a)
                result = evidence_export.read_summary(self.c,name)
                self.assertEqual(result["post_commit_rows"],10100 if name=="baseline" else 10000)
                self.assertEqual(result["post_replay_rows"],20200 if name=="baseline" else 10000)
                self.assertEqual(result["receipt_snapshot_matches"],name=="candidate")
                self.assertGreater(result["post_replay_snapshot_id"], 2**53)
        self.assertTrue((a.folder.parent/"matched.json").exists())

    def drive(self,a, *, wrong_receipt=False):
        first = 2**62+1
        second = first + (a.name=="baseline")
        a.preflight, a.workload, a.relay, a.gate = Mock(), Mock(), Mock(), Mock()
        a.role, a.probe = Mock(return_value=(None,{})), Mock(return_value=nullcontext())
        a.adapter = Mock(return_value={"uri":"s3://offline/lane/manifest/source.jsonl","sha256":"a"*64})
        a.progress = Mock()
        a.child = Mock()
        managed = Mock()
        stages = []
        def job(stage, args, expected, markers):
            stages.append(stage)
            phase = "post_commit" if stage.startswith("post_commit") else "post_replay"
            fault = stage == "armed"
            snap = first if fault or phase=="post_commit" else second
            if stage in ("replay","armed","completed-retry"):
                self.assertNotIn("--manifest",args)
                self.assertEqual("--fault-after-commit" in args,fault)
                self.assertEqual(expected,"FAILED" if fault else "SUCCESS")
                return {"COMMIT":{"snapshot_id":snap,"physical_records":10100,"fault_armed":fault,"epoch":0},
                        "RECEIPT":{"snapshot_id":snap,"already_committed":stage=="completed-retry"}}
            self.assertEqual(args[args.index("--snapshot-id")+1],str(snap))
            self.assertEqual(args[args.index("--manifest-sha256")+1],"a"*64)
            n = (10100 if phase=="post_commit" else 20200) if a.name=="baseline" else 10000
            counts = dict.fromkeys(app.DIFFERENCES,0)
            counts.update(fact_count=n,source_windows=100,actual_windows=100)
            for k in ("duplicate_entry_ids","duplicate_event_ids","absolute_window_count_delta"):
                counts[k] = n-10000
            counts["mismatched_windows"] = (1 if phase=="post_commit" else 100) if n>10000 else 0
            done = phase=="post_replay"
            return {"VERDICT":dict(snapshot_id=snap,source_rows=10000,phase=phase,manifest_sha256="a"*64,
                counts=counts,status="corruption_detected" if n>10000 else "reconciled",
                checkpoint=dict(completed=done,receipt_table=a.fact.removesuffix("_facts")+"_receipts",
                                receipt_snapshot_id=(snap+wrong_receipt) if done else None))}
        managed.job.side_effect = job
        managed.athena.side_effect = lambda snap,n: dict(query_id="00000000-0000-4000-8000-000000000011",
            effective_engine="Athena engine version 3",workgroup="rd-test-arm",facts=n,entries=10000,events=10000)
        def work(command,args=(),env=None):
            if command=="mark-fault":
                app.freeze(a.folder/"fault.json",{"snapshot_id":first})
            elif command=="confirm-data":
                v=app.load(a.folder/"post-replay-verdict.json")
                app.freeze(a.folder/"data.json",dict(snapshot_id=second,counts=v["counts"],status=v["status"],
                                                     range_sha256=a.range_sha,manifest_sha256="a"*64))
            elif command=="timeline":
                return {"data":{"recovery_s":1.2 if a.name=="candidate" else None,"verdict_observed_s":1.2},
                        **{k:{"status":"unobserved"} for k in ("api_readiness","application_post","canary_gate")}}
            return {}
        a.work = Mock(side_effect=work)
        with patch.object(app,"Managed",return_value=managed):
            a.execute()
        self.assertEqual(stages,["armed","post_commit-readback","replay","post_replay-readback","completed-retry"])
        if a.name=="candidate":
            a.child.assert_called_once()
        return managed

    def test_wrong_receipt_never_confirms_or_exports(self):
        a = self.arm("candidate")
        with self.assertRaisesRegex(ValueError,"receipt"):
            self.drive(a,wrong_receipt=True)
        self.assertFalse((a.folder/"data.json").exists())
        self.assertFalse((a.folder/"arm-summary.json").exists())

    def test_real_relay_journal_hash_and_logical_cohort(self):
        a = self.arm("baseline")
        ids = [{"event_id":str(i)} for i in range(200)]
        folder = a.folder/"relay-acks"
        folder.mkdir()
        def page(records,start):
            raw = (app.canonical([[r["event_id"],0,start+i] for i,r in enumerate(records)])+"\n").encode()
            sha = app.digest(raw)
            (folder/(sha+".json")).write_bytes(raw)
            return sha
        h = page(ids[:100],0)
        app.freeze(a.folder/"relay-fault.json",dict(**a.identity,source_sha256="a"*64,cluster_arn="unit",
                   acknowledged_records=100,unique_db_marks=0,ack_journal_sha256=h))
        app.check_fault(a.folder,a.identity,"a"*64,"unit",ids)
        page(ids,100)
        app.check_redeliveries(a.folder,ids)
        with self.assertRaisesRegex(ValueError,"cohort"):
            app.check_fault(a.folder,a.identity,"a"*64,"unit",list(reversed(ids)))
        page(ids[150:],400)
        with self.assertRaisesRegex(ValueError,"multiplicity"):
            app.check_redeliveries(a.folder,ids)

    def test_cutoff_prevents_timer_and_commands(self):
        a = self.arm("candidate")
        a.cutoff = time.time()-1
        with patch.object(app,"verify_cloud_timer") as timer, patch.object(app.subprocess,"run") as proc:
            for fn in [a.gate,lambda: a.child(Path("unused"),[]),lambda:a.role("CallerRoleArn")]:
                with self.assertRaisesRegex(ValueError,"cleanup"):
                    fn()
            timer.assert_not_called()
            proc.assert_not_called()
            a.sdk.client.assert_not_called()

    def test_ambiguous_http_journal_cannot_be_replayed(self):
        a = self.arm("baseline")
        app.freeze(a.folder/"identity.json",a.identity)
        app.freeze(a.folder/"seed.json",{"items":100})
        (a.folder/"apply.jsonl").touch()
        with patch.object(a,"work") as work, self.assertRaisesRegex(ValueError,"partial HTTP"):
            a.workload()
        work.assert_not_called()

    def test_driver_owned_markers_and_lossless_id(self):
        raw=b'noise RAFFLE_SINK_COMMIT={}\nRAFFLE_SINK_COMMIT={"snapshot_id":9007199254740993}\n'
        self.assertEqual(cloud_jobs.driver_markers(gzip.compress(raw),True)["COMMIT"]["snapshot_id"],9007199254740993)
        with self.assertRaisesRegex(ValueError,"duplicate"):
            cloud_jobs.driver_markers(raw+raw)
        self.assertTrue(cloud_jobs.fault_exit(b"User application exited with status 86"))
        self.assertFalse(cloud_jobs.fault_exit(b"unrelated event 86"))

    def test_operator_progress_excludes_child_data(self):
        a = self.arm("baseline")
        with patch("builtins.print"):
            a.progress("armed","FAILED",job_id="00unit",internal="not for export")
        event = evidence_export.read_progress(self.c,"baseline")
        self.assertEqual(event["job_id"],"00unit")
        self.assertNotIn("internal",event)
        self.assertNotIn("internal",app.load(a.ledger.with_suffix(".json")))

    def test_pinned_athena_query_and_terminal_failure(self):
        for state in ("SUCCEEDED","FAILED"):
            a = self.arm("candidate" if state=="SUCCEEDED" else "baseline")
            a.progress, a.gate = Mock(), Mock()
            group, qid = "rd-test-arm","00000000-0000-4000-8000-000000000010"
            a.out.update(WorkGroup=group,QueryFunctionArn="scoped-function")
            aws, athena, function = Mock(), Mock(), Mock()
            a.role = Mock(return_value=(aws,{}))
            aws.client.side_effect = {"athena":athena,"lambda":function}.__getitem__
            loaded = {}
            def invoke(**kwargs):
                loaded.update(json.loads(kwargs["Payload"]))
                self.assertEqual(kwargs["FunctionName"],"scoped-function")
                return dict(StatusCode=200,Payload=io.BytesIO(json.dumps(qid).encode()))
            function.invoke.side_effect = invoke
            athena.get_work_group.return_value = {"WorkGroup":{"Name":group,"State":"ENABLED",
                "Configuration":{"EnforceWorkGroupConfiguration":True,"BytesScannedCutoffPerQuery":64000000}}}
            athena.get_query_execution.side_effect = lambda **kw: {"QueryExecution":{
                "QueryExecutionId":kw["QueryExecutionId"],"Query":loaded["sql"],"WorkGroup":group,
                "QueryExecutionContext":{"Database":a.name,"Catalog":"AwsDataCatalog"},
                "Status":{"State":state},"EngineVersion":{"EffectiveEngineVersion":"Athena engine version 3"}}}
            athena.get_query_results.return_value = {"ResultSet":{"Rows":[
                {"Data":[{"VarCharValue":v} for v in row]} for row in (
                    ["facts","events","entries"],["10000","10000","10000"])]}}
            snap = 2**62+3
            if state=="FAILED":
                with self.assertRaisesRegex(ValueError,"Athena failed"):
                    cloud_jobs.Managed(a).athena(snap,20200)
                athena.get_query_results.assert_not_called()
                self.assertFalse((a.folder/"athena.json").exists())
            else:
                self.assertEqual(cloud_jobs.Managed(a).athena(snap,10000)["facts"],10000)
            self.assertEqual(loaded["slot"],1 if a.name=="candidate" else 0)
            self.assertIn(f"FOR VERSION AS OF {snap}",loaded["sql"])
            self.assertEqual(app.load(a.folder/"athena-terminal.json")["state"],state)

    def test_observe_existing_job_without_a_second_submission(self):
        a = self.arm("candidate")
        stage, sid = "completed-retry",2**62+5
        a.stack_id, a.payload_digest = "unit-stack","b"*64
        appid, jid = "abc1","abc2"
        a.out.update(ApplicationId=appid,SparkRoleCArn="candidate-writer")
        a.progress = Mock()
        opts = ["--action","ingest"]
        args = ["--engine","managed","--session-id",a.c["session"],"--run-id",a.c["run_id"],
                "--arm",a.name,"--offsets-json",app.canonical(a.bounds),*opts]
        bind = app.digest(app.canonical([a.stack_id,a.lane,stage,args,a.payload_digest]).encode())
        token = app.digest(json.dumps([a.stack_id,a.lane,stage]).encode())
        app.freeze(a.folder/(stage+"-submission.json"),dict(applicationId=appid,jobRunId=jid,
                   clientToken=token,request_sha256=bind))
        emr, aws = Mock(), Mock()
        aws.client.return_value = emr
        a.adapter = Mock()
        a.role = Mock(return_value=(aws,{}))
        emr.get_job_run.return_value = {"jobRun":{"jobRunId":jid,"applicationId":appid,"name":"raffle-C-"+stage,
                "state":"SUCCESS","releaseLabel":"emr-7.14.0","executionRole":"candidate-writer","mode":"BATCH",
                "jobDriver":{"sparkSubmit":{"entryPointArguments":args}}}}
        marker = dict(**a.identity,table=a.fact,range_sha256=a.range_sha,snapshot_id=sid,already_committed=True)
        with patch.object(cloud_jobs,"collect_markers",return_value=({"RECEIPT":marker},[],None)):
            result = cloud_jobs.Managed(a).job(stage,opts,"SUCCESS",{"RECEIPT"})
            self.assertEqual(result["RECEIPT"]["snapshot_id"],sid)
            emr.get_job_run.return_value["jobRun"]["executionRole"] = "wrong-lane"
            with self.assertRaisesRegex(ValueError,"identity"):
                cloud_jobs.Managed(a).job(stage,opts,"SUCCESS",{"RECEIPT"})
        a.adapter.assert_not_called()

    def test_scoped_driver_logs_exclude_executor_and_foreign_job(self):
        a = self.arm("candidate")
        a.out.update(BucketName="offline",ApplicationId="abc")
        s3 = Mock()
        requested = []
        def listing(**kw):
            requested.append(kw["Prefix"])
            k = kw["Prefix"]+"stdout.gz"
            return {"Contents":[{"Key":k,"Size":110}]} if "attempts/1" in k else {}
        s3.list_objects_v2.side_effect = listing
        s3.get_object.return_value = {"Body":io.BytesIO(gzip.compress(b'RAFFLE_SINK_COMMIT={"n":1}\n'))}
        found, logs, code = cloud_jobs.collect_markers(s3,a.out,a.lane,a.c["account"],"xyz",{"COMMIT"},
                    a.remaining,check_exit=True,details="ExitCode: 86")
        self.assertEqual((found,code),({"COMMIT":{"n":1}},86))
        self.assertEqual(len(logs),1)
        self.assertTrue(all(p.startswith("lane/logs/applications/abc/jobs/xyz/") and p.endswith("SPARK_DRIVER/")
                            for p in requested))


if __name__ == "__main__":
    unittest.main()
