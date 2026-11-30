"""Offline contract checks for CloudFormation, native Spark, admission and cleanup."""

from copy import deepcopy
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

import yaml
from botocore.exceptions import ClientError
from botocore.session import Session
from botocore.validate import validate_parameters

import adapter
from coordinator.tagged_job_template import RENDERED_SHA256
import contract
import jobs
import teardown
from managed_runtime import kafka_options

SESSION, RUN, ACCOUNT, APPROVAL = "test-drill", "run-1", "123456789012", "SS0-20261124-test"
STACK = f"arn:aws:cloudformation:ap-northeast-2:{ACCOUNT}:stack/drill-managed-data-{SESSION}/00000000-abcd-abcd-abcd-000000000000"
FOUNDATION = STACK.replace("managed-data", "foundation")
REG = contract.REGION
BOOT = "b-1.example.kafka.ap-northeast-2.amazonaws.com:9098"
STACK_TEXT = (jobs.HERE/"stack.yaml").read_text()
CF = yaml.load(STACK_TEXT, Loader=yaml.BaseLoader)
RES = CF["Resources"]
BUCKET = "example-session-bucket"
PREFIX = "sessions/"+SESSION+"/"+STACK.rsplit("/", 1)[1]+"/"
SNAP = 9223372036854775783


def outputs():
    out = dict(ApplicationId="00fakesessionapp001", SessionPrefix=PREFIX, BucketName=BUCKET, RunId=RUN,
               SessionId=SESSION, ApprovalId=APPROVAL)
    for lane, arm in contract.ARMS.items():
        out["Topic"+lane] = f"raffle.{SESSION}.{RUN}.{arm}"
        out["Database"+lane] = "rd_"+SESSION.replace("-","_")+"_"+arm
        out["Prefix"+lane] = f"s3://{BUCKET}/{PREFIX}{RUN}/{arm}/"
        for role in ("Spark", "Readback"):
            out[role+"Role"+lane+"Arn"] = f"arn:aws:iam::{ACCOUNT}:role/{role}{lane}"
    return out


def relay(lane):
    arm = contract.ARMS[lane]
    topic = outputs()["Topic"+lane]
    return dict(session_id=SESSION, run_id=RUN, arm=arm, topic=topic,
                starting_offsets={topic: {"0": 11, "1": 0, "2": 51}},
                ending_offsets={topic: {"0": 3411, "1": 3300, "2": 3451}},
                unique_db_marks=10000, acknowledged_records=10010, source_sha256="a"*64)


def arguments(lane, action):
    o = outputs()
    arm = contract.ARMS[lane]
    bounds = contract.relay_bounds(relay(lane), SESSION, RUN, arm)
    argv = ["--engine", "managed", "--action", action, "--session-id", SESSION, "--run-id", RUN,
            "--arm", arm, "--offsets-json", json.dumps(bounds)]
    if action == "readback":
        argv.extend(["--phase", "post_replay", "--snapshot-id", str(SNAP), "--manifest-sha256", "a"*64,
                     "--manifest", o["Prefix"+lane]+"manifest/source.jsonl"])
    return SimpleNamespace(session_id=SESSION, run_key=action, stack_id=STACK, lane=lane, account=ACCOUNT,
                           approval_id=APPROVAL, args_json=json.dumps(argv))


class Contracts(unittest.TestCase):
    def test_relay_accepts_transport_duplicates_and_nonzero_starts(self):
        r = relay("C")
        b = contract.relay_bounds(r, SESSION, RUN, "candidate")
        self.assertEqual(set(b), {"start", "end"})
        self.assertEqual(b["start"]["2"], 51)
        self.assertNotIn(r["source_sha256"], json.dumps(b))

    def test_reject_alias_cross_arm_boolean_offset_reversed_or_short_range(self):
        base = relay("C")
        for transform in [lambda r: r.update(start=r["starting_offsets"]), lambda r: r.update(arm="baseline"),
                          lambda r: r["ending_offsets"][r["topic"]].update({"0": True}),
                          lambda r: r["ending_offsets"][r["topic"]].update({"0": 2}),
                          lambda r: r.update(acknowledged_records=11000),
                          lambda r: r.update(unique_db_marks=9999)]:
            r = deepcopy(base)
            transform(r)
            with self.assertRaises(ValueError):
                contract.relay_bounds(r, SESSION, RUN, "candidate")

    def test_all_lane_job_payloads_against_sdk_and_java17(self):
        o = outputs()
        model = Session().get_service_model("emr-serverless").operation_model("StartJobRun").input_shape
        for lane in contract.ARMS:
            for action in ("ingest", "readback"):
                args = arguments(lane, action)
                j, argv = jobs.sink_args(args, o)
                req = jobs.build_job(args, o, j.action, argv, BOOT,
                                     ("s3://b/job.py", ["s3://b/helpers.zip", "s3://b/managed_runtime.py"], ["s3://b/kafka.jar"]))
                validate_parameters(req, model)
                self.assertEqual(req["tags"], {"Project": contract.PROJECT, "Component": "managed-data",
                                               "Session": SESSION, "Approval": APPROVAL})
                self.assertEqual((req["mode"], req["executionTimeoutMinutes"], req["retryPolicy"]["maxAttempts"]),
                                 ("BATCH",20,1))
                params = req["jobDriver"]["sparkSubmit"]["sparkSubmitParameters"]
                for who in ("spark.emr-serverless.driverEnv", "spark.executorEnv"):
                    self.assertIn(who+".JAVA_HOME=/usr/lib/jvm/java-17-amazon-corretto.x86_64/", params)
                self.assertIn("spark.jars="+jobs.ICEBERG, params)
                self.assertIn("--py-files s3://b/helpers.zip,s3://b/managed_runtime.py", params)
                self.assertEqual(req["executionRoleArn"], o[("Readback" if action=="readback" else "Spark")+"Role"+lane+"Arn"])
                self.assertEqual(len(req["clientToken"]), 64)
                if action == "ingest":
                    self.assertNotIn("manifest", json.dumps(req))
                else:
                    self.assertIn(str(SNAP), argv)

    def test_ingest_rejects_oracle_or_wrong_lane(self):
        args = arguments("B", "ingest")
        args.args_json = json.dumps(json.loads(args.args_json)+["--manifest","s3://other/data"])
        with self.assertRaises(ValueError):
            jobs.sink_args(args, outputs())
        args = arguments("C","readback")
        args.lane = "B"
        with self.assertRaises(ValueError):
            jobs.sink_args(args, outputs())

    def test_broker_helper_options(self):
        spark = MagicMock()
        spark.conf.get.side_effect = {"spark.drill.arm":"candidate", "spark.drill.bootstrap":BOOT}.__getitem__
        opts = kafka_options(spark)
        self.assertEqual(opts["groupIdPrefix"], "rd-candidate")
        self.assertEqual(opts["kafka.sasl.mechanism"], "AWS_MSK_IAM")
        with self.assertRaises(ValueError):
            jobs.validate_bootstrap(BOOT.replace(":9098", ":9092"))

    def test_manifest_put_retry_matches_s3_checksum(self):
        s3 = MagicMock()
        data = b"private bytes\n"
        old = jobs.stage(s3, BUCKET,"manifest/source.jsonl",ACCOUNT,data)
        params = s3.put_object.call_args.kwargs
        self.assertEqual(params["IfNoneMatch"], "*")
        s3.put_object.side_effect = ClientError({"Error":{"Code":"PreconditionFailed"},
            "ResponseMetadata":{"HTTPStatusCode":412}}, "PutObject")
        s3.head_object.return_value = {"ChecksumSHA256":params["ChecksumSHA256"],"ContentLength":len(data)}
        self.assertEqual(old, jobs.stage(s3,BUCKET,"manifest/source.jsonl",ACCOUNT,data))
        with self.assertRaises(ValueError):
            jobs.stage(s3,BUCKET,"manifest/source.jsonl",ACCOUNT,b"different bytes")

    def test_verdict_large_snapshot_and_forged_receipts(self):
        r = relay("C")
        bounds = contract.relay_bounds(r, SESSION, RUN, "candidate")
        base = "drill_c.rd_test_drill_candidate.raffle_"+contract.digest(
            json.dumps([SESSION,RUN,"candidate"]).encode())[:24]+"_candidate"
        verdict = dict(session_id=SESSION, run_id=RUN, arm="candidate", topic=r["topic"], phase="post_replay",
                       manifest_sha256=r["source_sha256"], status="reconciled", table=base+"_facts",
                       snapshot_id=SNAP, source_rows=10000, range_sha256=contract.digest(json.dumps(
                       [r["topic"],bounds],sort_keys=True,separators=(",",":")).encode()),
                       counts=dict.fromkeys(adapter.ZERO_COUNTS,0)|{"fact_count":10000},
                       checkpoint={"completed":True,"receipt_table":base+"_receipts","receipt_snapshot_id":SNAP})
        with TemporaryDirectory() as d:
            path = Path(d)/"verdict.json"
            args = SimpleNamespace(verdict=path, snapshot_id=SNAP, run_id=RUN, session_id=SESSION)
            path.write_text(json.dumps(verdict))
            self.assertEqual(adapter.verify_verdict(args,r)["snapshot_id"],SNAP)
            for update in ({"snapshot_id":float(SNAP)}, {"phase":"post_commit"}, {"arm":"baseline"},
                           {"counts":verdict["counts"]|{"missing_windows":1}},
                           {"checkpoint":verdict["checkpoint"]|{"receipt_snapshot_id":SNAP-1}}):
                path.write_text(json.dumps(verdict|update))
                with self.assertRaises(ValueError):
                    adapter.verify_verdict(args,r)


class Infrastructure(unittest.TestCase):
    def test_fresh_create_request_uses_reviewed_inline_template(self):
        args = SimpleNamespace(account=ACCOUNT, session_id=SESSION, approval_id=APPROVAL,
                               run_id=RUN, foundation_stack_id=FOUNDATION)
        tags = dict(Project=contract.PROJECT, Session=SESSION, Approval=APPROVAL, SessionStartedEpoch="1795478400")
        out = dict(FoundationStackId=FOUNDATION, SessionId=SESSION, ApprovalId=APPROVAL, VpcId="vpc-test",
                   WorkloadSubnetAId="subnet-a", WorkloadSubnetBId="subnet-b", MskSubnetCId="subnet-c",
                   RunnerSecurityGroupId="sg-test", KmsKeyArn="key-arn", RunnerRoleName="runner",
                   RunnerRoleArn=f"arn:aws:iam::{ACCOUNT}:role/runner",
                   AvailabilityZoneA=REG+"a", AvailabilityZoneB=REG+"b", AvailabilityZoneC=REG+"c")
        with patch.object(adapter, "stack_identity", return_value=({"StackStatus": "CREATE_COMPLETE"}, tags, out)):
            request = adapter.prepare(MagicMock(), args)
        validate_parameters(request, Session().get_service_model("cloudformation").operation_model("CreateStack").input_shape)
        body = request["TemplateBody"].encode("utf-8")
        self.assertEqual(contract.digest(body), RENDERED_SHA256)
        self.assertLessEqual(len(body), 51_200)
        self.assertEqual(request["StackName"], "drill-managed-data-"+SESSION)

    def test_msk_creation_waits_for_emr_application(self):
        self.assertEqual(RES["Cluster"].get("DependsOn"), "Application")

    def test_application_uses_minimum_emr_queue_timeout(self):
        scheduler = RES["Application"]["Properties"]["SchedulerConfiguration"]
        payload = {"maxConcurrentRuns": int(scheduler["MaxConcurrentRuns"]),
                   "queueTimeoutMinutes": int(scheduler["QueueTimeoutMinutes"])}
        model = Session().get_service_model("emr-serverless").operation_model("CreateApplication")
        validate_parameters(payload, model.input_shape.members["schedulerConfiguration"])
        # The SDK models this field as an integer without a machine-enforced minimum.
        self.assertEqual(payload, {"maxConcurrentRuns": 1, "queueTimeoutMinutes": 15})

    def test_runner_discovers_roles_from_its_managed_stack(self):
        statements = RES["RunnerDelegation"]["Properties"]["PolicyDocument"]["Statement"]
        self.assertCountEqual(statements, [
            {"Effect": "Allow", "Action": "cloudformation:DescribeStacks", "Resource": "AWS::StackId"},
            {"Effect": "Allow", "Action": "sts:AssumeRole", "Resource": ["CallerRole.Arn", "RelayRole.Arn"]},
        ])

    def test_fixed_cluster_and_native_emr(self):
        cluster = RES["Cluster"]["Properties"]
        self.assertEqual(cluster["BrokerNodeGroupInfo"]["ClientSubnets"], ["WorkloadSubnetAId","WorkloadSubnetBId","MskSubnetCId"])
        self.assertEqual(cluster["NumberOfBrokerNodes"], "3")
        self.assertEqual(cluster["BrokerNodeGroupInfo"]["InstanceType"], "kafka.m7g.large")
        self.assertEqual(cluster["BrokerNodeGroupInfo"]["StorageInfo"]["EBSStorageInfo"]["VolumeSize"], "100")
        self.assertEqual(cluster["EncryptionInfo"]["EncryptionInTransit"], {"ClientBroker":"TLS","InCluster":"true"})
        app = RES["Application"]["Properties"]
        self.assertEqual(app["ReleaseLabel"],"emr-7.14.0")
        self.assertEqual(app["MaximumCapacity"]["Cpu"],"4 vCPU")
        for lane in "BC":
            self.assertEqual(RES["KafkaTopic"+lane]["Properties"]["PartitionCount"],"3")

    def test_writer_readback_and_relay_policy_isolation(self):
        for lane,arm in contract.ARMS.items():
            writer = str(RES["SparkRole"+lane]["Properties"]["Policies"])
            reader = str(RES["ReadbackRole"+lane]["Properties"]["Policies"])
            self.assertNotIn("manifest/",writer)
            self.assertIn(arm+"/manifest/*",reader)
            self.assertNotIn("glue:UpdateTable", reader)
            other = {"B":"candidate","C":"baseline"}[lane]
            self.assertNotIn(other+"/", writer+reader)
        policy = str(RES["RelayRole"]["Properties"]["Policies"])
        for arm in contract.ARMS.values():
            self.assertIn("/raffle.${SessionId}.${RunId}."+arm+".relay",policy)
        self.assertNotIn("rd-candidate-*",policy)

    def test_sweep_deletes_only_versions_markers_and_uploads_under_prefix(self):
        import sys
        code = RES["SweepFunction"]["Properties"]["Code"]["ZipFile"]
        scope = {}
        with patch.dict(sys.modules, {"cfnresponse": MagicMock()}):
            exec(code, scope)
        env = {"BUCKET":BUCKET,"STACK":STACK,"OWNER":ACCOUNT,"SESSION":SESSION,"APPROVAL":APPROVAL}
        s3 = MagicMock()
        s3.list_multipart_uploads.side_effect = [{"Uploads":[{"Key":PREFIX+"part","UploadId":"x"}]},{}]
        s3.list_object_versions.side_effect = [
            {"Versions":[{"Key":PREFIX+"v","VersionId":"1"}],"DeleteMarkers":[{"Key":PREFIX+"m","VersionId":"2"}]},{}]
        s3.delete_objects.return_value = {}
        with patch.dict(os.environ,env), patch("boto3.client",return_value=s3):
            with self.assertRaises(ValueError):
                scope["handler"]({"stack_id":STACK},None)
            s3.list_multipart_uploads.assert_not_called()
            self.assertEqual(scope["handler"]({"stack_id":STACK,"approval_id":APPROVAL,"session_id":SESSION},None),{"swept":True})
        self.assertTrue(all(p.kwargs["Prefix"]==PREFIX for p in s3.list_object_versions.call_args_list))
        self.assertEqual(len(s3.delete_objects.call_args.kwargs["Delete"]["Objects"]),2)
        self.assertEqual(s3.abort_multipart_upload.call_args.kwargs["ExpectedBucketOwner"],ACCOUNT)

    def test_query_budget_slots_conflict_or_replay(self):
        import boto3
        scope = {}
        exec(RES["QueryFunction"]["Properties"]["Code"]["ZipFile"],scope)
        s3,athena = MagicMock(),MagicMock()
        athena.start_query_execution.return_value={"QueryExecutionId":"one"}
        with patch.dict(os.environ,{"PREFIX":PREFIX,"BUCKET":BUCKET,"OWNER":ACCOUNT,"CANDIDATE":"db","GROUP":"group"}), \
             patch.object(boto3,"client",side_effect={"s3":s3,"athena":athena}.__getitem__):
            event = {"slot":59,"arm":"candidate","sql":"SELECT 1"}
            self.assertEqual(scope["handler"](event,None),"one")
            token = athena.start_query_execution.call_args.kwargs["ClientRequestToken"]
            data = s3.put_object.call_args.kwargs["Body"]
            s3.put_object.side_effect=ClientError({"Error":{"Code":"PreconditionFailed"},"ResponseMetadata":{"HTTPStatusCode":412}},"PutObject")
            s3.get_object.side_effect=lambda **kw: {"Body":io.BytesIO(data)}
            self.assertEqual(scope["handler"](event,None),"one")
            self.assertEqual(athena.start_query_execution.call_args.kwargs["ClientRequestToken"],token)
            for bad in (event|{"sql":"SELECT 2"},event|{"slot":60},event|{"slot":False},event|{"sql":"DROP TABLE t"}):
                with self.assertRaises(ValueError):
                    scope["handler"](bad,None)
            self.assertEqual(athena.start_query_execution.call_count,2)

    def test_teardown_recovers_partial_create_failed_delete_and_lost_receipt(self):
        args = SimpleNamespace(stack_id=STACK, foundation_stack_id=FOUNDATION, account=ACCOUNT,
                               session_id=SESSION, approval_id=APPROVAL, control_bucket="control-bucket")
        tags = {"SessionStartedEpoch":"1795478400"}
        params = [{"ParameterKey":"FoundationStackId","ParameterValue":FOUNDATION}]
        for status, deletes in [("ROLLBACK_COMPLETE",1), ("DELETE_FAILED",1), ("DELETE_IN_PROGRESS",0),
                                ("DELETE_COMPLETE",0)]:
            with self.subTest(status=status):
                aws,cf,s3 = MagicMock(),MagicMock(),MagicMock()
                aws.client.side_effect={"cloudformation":cf,"s3":s3}.__getitem__
                s3.get_bucket_versioning.return_value={"Status":"Enabled"}
                cf.describe_stacks.return_value={"Stacks":[{"StackStatus":"DELETE_COMPLETE"}]}
                with patch.object(teardown,"stack_identity",side_effect=[({},tags,{}),(
                        {"StackStatus":status,"Parameters":params},tags,{})]), \
                     patch.object(teardown,"resources",return_value=[]), patch.object(teardown,"quiesce"), \
                     patch.object(teardown,"stage") as stage:
                    s3.head_object.return_value={"VersionId":"version-1"}
                    receipt=teardown.teardown(aws,args)
                self.assertEqual(cf.delete_stack.call_count,deletes)
                self.assertEqual(receipt["stack_id"],FOUNDATION)
                self.assertEqual(receipt["data_stack_id"],STACK)
                self.assertEqual(stage.call_args.args[2],f"runs/{SESSION}/managed-data/teardown.json")

    def test_teardown_rejects_changed_foundation_and_retained_resource(self):
        args = SimpleNamespace(stack_id=STACK, foundation_stack_id=FOUNDATION, account=ACCOUNT,
                               session_id=SESSION, approval_id=APPROVAL, control_bucket="control-bucket")
        aws=MagicMock()
        aws.client.return_value.get_bucket_versioning.return_value={"Status":"Enabled"}
        tags={"SessionStartedEpoch":"1795478400"}
        for claim in (STACK,FOUNDATION):
            row={"StackStatus":"DELETE_COMPLETE","Parameters":[{"ParameterKey":"FoundationStackId","ParameterValue":claim}]}
            with patch.object(teardown,"stack_identity",side_effect=[({},tags,{}),(row,tags,{})]), \
                 patch.object(teardown,"resources",return_value=[{"ResourceStatus":"DELETE_SKIPPED"}]), \
                 patch.object(teardown,"stage") as stage, self.assertRaises(ValueError):
                teardown.teardown(aws,args)
            stage.assert_not_called()

    def test_stack_arn_is_checked_before_api_calls(self):
        aws=MagicMock()
        with self.assertRaises(ValueError):
            contract.stack_identity(aws,FOUNDATION,ACCOUNT,SESSION,APPROVAL,"managed-data")
        aws.client.assert_not_called()

    def test_cleanup_is_fail_closed_with_active_query(self):
        aws,emr,athena=MagicMock(),MagicMock(),MagicMock()
        aws.client.side_effect={"athena":athena,"emr-serverless":emr}.__getitem__
        emr.get_application.return_value={"application":{"state":"STOPPED"}}
        emr.get_paginator.return_value.paginate.return_value=[{"jobRuns":[]}]
        athena.get_paginator.return_value.paginate.return_value=[{"QueryExecutionIds":["id"]}]
        athena.get_query_execution.return_value={"QueryExecution":{"WorkGroup":"group","Status":{"State":"RUNNING"}}}
        with self.assertRaises(ValueError):
            teardown.quiesce(aws,"app","group",False,float("inf"))
        athena.stop_query_execution.assert_not_called()


if __name__ == "__main__":
    unittest.main()
