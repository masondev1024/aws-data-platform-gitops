"""Focused operator tests with synthetic AWS responses, no live credentials."""
from contextlib import nullcontext
from datetime import datetime, timedelta, timezone
from io import BytesIO
import base64
import json
from pathlib import Path
import stat
import tarfile
import tempfile
import unittest
from unittest.mock import Mock, patch

from campaign import owned_tags
import operator_image as image


def wire(obj):
    return json.dumps(obj, separators=(",", ":")).encode()


class OperatorTests(unittest.TestCase):
    def setUp(self):
        self.cfg = wire({"os":"linux", "architecture":"amd64", "rootfs":{"type":"layers","diff_ids":[]}})
        self.cfg_id = image.digest(self.cfg)
        self.layer = b"synthetic-layer"
        self.raw = wire({"schemaVersion":2, "mediaType":image.MEDIA, "config":{"digest":self.cfg_id},
                         "layers":[{"digest":image.digest(self.layer), "size":len(self.layer)}]})
        self.manifest = image.digest(self.raw)
        self.pin = image.ImagePin("test:approved", self.manifest, self.cfg_id)
        self.enterContext(patch.object(image, "LEGACY", self.pin))
        self.timer = self.enterContext(patch.object(image, "verify_cloud_timer"))
        self.c = dict(account="123456789012", session="example-session", approval="SS0-20261124-sample",
                      bucket="private-session-bucket", run_id="pair01", start_epoch=1234567890,
                      stack_id="arn:aws:cloudformation:ap-northeast-2:123456789012:stack/drill-foundation-example-session/"
                               "12345678-aaaa-bbbb-cccc-123456789abc")
        self.reg = self.c["account"]+".dkr.ecr.ap-northeast-2.amazonaws.com"
        self.repo = "kyobo-example-session/data-pipeline-app"
        self.sdk = Mock()
        self.clients = {s:Mock() for s in ("cloudformation", "s3", "dynamodb", "ecr")}
        self.sdk.client.side_effect = self.clients.__getitem__
        self.row = {k:{"S":v} for k,v in dict(session_id=self.c["session"],account=self.c["account"],
              approval=self.c["approval"],foundation_id=self.c["stack_id"],run_id="pair01",state="armed").items()}
        self.row.update(start_epoch={"N":"1234567890"},application_intent={"BOOL":True})
        self.clients["dynamodb"].get_item.return_value = {"Item":self.row}
        foundation = dict(SessionId=self.c["session"],ApprovalId=self.c["approval"],ExpectedAccountId=self.c["account"],
                          FoundationStackId=self.c["stack_id"],VpcId="vpc-one")
        tags = lambda values: [{"Key":k,"Value":v} for k,v in values.items()]
        self.stack = {"StackId":self.c["stack_id"],"StackStatus":"CREATE_COMPLETE",
            "Tags":tags(owned_tags(self.c,"foundation")),
            "Outputs":[{"OutputKey":k,"OutputValue":v} for k,v in foundation.items()]}
        self.clients["cloudformation"].describe_stacks.return_value = {"Stacks":[self.stack]}
        self.out = dict(session_id=self.c["session"],approval_id=self.c["approval"],foundation_stack_id=self.c["stack_id"],
              vpc_id="vpc-one",cluster_name="kyobo-example-session",ecr_repository_url=self.reg+"/"+self.repo)
        self.s3 = self.clients["s3"]
        self.s3.head_object.return_value = {"VersionId":"V1"}
        self.s3.get_object.side_effect = lambda **args: {"Body":BytesIO(wire(self.out)),"VersionId":"V1",
                                                        "ServerSideEncryption":"AES256"}
        self.ecr = self.clients["ecr"]
        self.repository = dict(registryId=self.c["account"],repositoryName=self.repo,repositoryUri=self.out["ecr_repository_url"],
              repositoryArn="arn:aws:ecr:ap-northeast-2:123456789012:repository/"+self.repo,imageTagMutability="IMMUTABLE")
        self.ecr.describe_repositories.return_value = {"repositories":[self.repository]}
        self.ecr.list_tags_for_resource.return_value = {"tags":tags(dict(Project="kyobo-platform-live-lab",
              Session=self.c["session"],Approval=self.c["approval"]))}
        self.ecr.get_authorization_token.return_value = {"authorizationData":[dict(proxyEndpoint="https://"+self.reg,
            authorizationToken=base64.b64encode(b"AWS:example-short-lived").decode(),
            expiresAt=datetime.now(timezone.utc)+timedelta(hours=1))]}
        self.tag = "recovery-pair01"
        self.present = {"images":[dict(registryId=self.c["account"],repositoryName=self.repo,imageManifest=self.raw.decode(),
                imageId=dict(imageDigest=self.manifest,imageTag=self.tag))],"failures":[]}
        self.missing = {"images":[],"failures":[{"failureCode":"ImageNotFound","imageId":{"imageTag":self.tag}}]}

    def fake_docker(self):
        factory = self.enterContext(patch.object(image, "Docker"))
        docker = factory.return_value
        docker.approved.return_value = (self.manifest,self.cfg_id)
        docker.alias.return_value = nullcontext()
        docker.run.return_value.returncode = 0
        return factory, docker

    def test_fresh_push_and_protected_temporary_credentials(self):
        factory, docker = self.fake_docker()
        self.ecr.batch_get_image.side_effect = [self.missing,self.present]
        def push(*args, **kwargs):
            path = factory.call_args.args[0] / "config.json"
            self.assertEqual(stat.S_IMODE(path.stat().st_mode),0o600)
            self.assertEqual(set(json.loads(path.read_bytes())["auths"]),{self.reg})
            self.assertEqual(args,("image","push",self.reg+"/"+self.repo+":"+self.tag))
            return Mock(returncode=0)
        docker.run.side_effect = push
        receipt = image.publish(self.c,self.sdk)
        self.assertEqual(receipt["image_ref"],self.reg+"/"+self.repo+"@"+self.manifest)
        self.assertEqual(receipt["status"],"published")
        self.assertFalse(factory.call_args.args[0].exists())
        self.assertEqual(self.timer.call_count,2)
        self.s3.get_object.assert_called_with(Bucket=self.c["bucket"],Key="runs/example-session/application/outputs.json",
                                              ExpectedBucketOwner=self.c["account"],VersionId="V1")
        self.assertNotIn("authorizationToken",wire(receipt).decode())

    def test_retry_checks_local_and_remote_bytes_without_login_or_push(self):
        _, docker = self.fake_docker()
        self.ecr.batch_get_image.return_value = self.present
        self.assertEqual(image.publish(self.c,self.sdk)["status"], "already_present")
        docker.approved.assert_called_once()
        self.ecr.get_authorization_token.assert_not_called()
        docker.run.assert_not_called()

    def test_lost_response_accepted_only_after_exact_remote_readback(self):
        _, docker = self.fake_docker()
        docker.run.return_value.returncode = 1
        self.ecr.batch_get_image.side_effect = [self.missing,self.present]
        self.assertEqual(image.publish(self.c,self.sdk)["status"], "already_present")
        self.ecr.batch_get_image.side_effect = [self.missing,self.missing]
        with self.assertRaisesRegex(ValueError,"did not confirm"):
            image.publish(self.c,self.sdk)

    def test_existing_hash_and_config_must_both_match(self):
        self.ecr.batch_get_image.return_value = self.present
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            image.remote(self.ecr,self.c["account"],self.repo,self.tag,self.pin._replace(manifest="sha256:"+"f"*64))
        self.present["images"][0]["imageManifest"] += " "
        with self.assertRaisesRegex(ValueError, "manifest differs"):
            image.remote(self.ecr,self.c["account"],self.repo,self.tag,self.pin)

    def test_read_failure_never_becomes_permission_to_push(self):
        self.ecr.batch_get_image.return_value = {"images":[],"failures":[
            {"failureCode":"UpstreamAccessDenied","imageId":{"imageTag":self.tag}}]}
        _, docker = self.fake_docker()
        with self.assertRaisesRegex(ValueError,"establish absence"):
            image.publish(self.c,self.sdk)
        docker.alias.assert_not_called()
        self.ecr.get_authorization_token.assert_not_called()

    def test_timer_intent_scope_and_storage_guards(self):
        self.timer.side_effect = ValueError("cleanup started")
        with self.assertRaisesRegex(ValueError,"cleanup started"):
            image.destination(self.c,self.sdk)
        self.clients["dynamodb"].get_item.assert_not_called()
        self.timer.side_effect = None
        for target, key, wrong in ((self.row,"application_intent",{"BOOL":False}),
                (self.row,"foundation_id",{"S":"other"}),(self.row,"run_id",{"S":"other"}),
                (self.stack,"StackStatus","DELETE_IN_PROGRESS"),(self.out,"vpc_id","vpc-foreign"),
                (self.out,"ecr_repository_url","foreign.example/repo"),(self.repository,"imageTagMutability","MUTABLE"),
                (self.repository,"repositoryArn","foreign"),(self.s3.head_object.return_value,"VersionId","null"),
                (self.ecr.list_tags_for_resource.return_value,"tags",[])):
            with self.subTest(key=key), patch.dict(target,{key:wrong}), self.assertRaises(ValueError):
                image.destination(self.c,self.sdk)
        self.ecr.get_authorization_token.assert_not_called()

    def test_validated_tar_config_hash_and_platform(self):
        def check(cfg, layer=self.layer):
            stream = BytesIO()
            parts = {"index.json":wire({"manifests":[{"digest":self.manifest,"mediaType":image.MEDIA}]}),
                     "blobs/sha256/"+self.manifest[7:]:self.raw,"blobs/sha256/"+self.cfg_id[7:]:cfg,
                     "blobs/sha256/"+image.digest(self.layer)[7:]:layer}
            with tarfile.open(fileobj=stream,mode="w") as tar:
                for name,content in parts.items():
                    member=tarfile.TarInfo(name)
                    member.size=len(content)
                    tar.addfile(member,BytesIO(content))
            stream.seek(0)
            return image.archive_config(stream, self.pin)
        self.assertEqual(check(self.cfg),self.cfg_id)
        with self.assertRaisesRegex(ValueError, "layer digest mismatch"):
            check(self.cfg, self.layer.upper())
        with self.assertRaisesRegex(ValueError,"local image configuration"):
            check(self.cfg+b" ")

    def test_session_pin_preserves_history_and_rejects_other_fresh_runs(self):
        self.assertIs(image.approved_pin({"session":"example-ab-261124", "run_id":"pair01"}), self.pin)
        for session in ("example-ab-261130", "example-r2-261130", "example-r3-261130"):
            with self.subTest(session=session):
                self.assertIs(image.approved_pin({"session":session, "run_id":"pair01"}), image.FRESH)
                for campaign in ({"session":session}, {"session":session, "run_id":"other"}):
                    with self.assertRaises(ValueError):
                        image.approved_pin(campaign)
        self.assertIs(image.approved_pin({"session":"example-r2-261130-extra", "run_id":"pair01"}), self.pin)
        with self.assertRaisesRegex(ValueError, "before publish"):
            image.publish(self.c,self.sdk,expected_version="stale")
        self.ecr.get_authorization_token.assert_not_called()

    def test_fresh_destination_requires_completed_deploy_and_cleanup_ownership(self):
        self.assert_fresh_destination_ownership("example-ab-261130")

    def test_r2_destination_requires_completed_deploy_and_cleanup_ownership(self):
        self.assert_fresh_destination_ownership("example-r2-261130")

    def test_r3_destination_requires_completed_deploy_and_cleanup_ownership(self):
        self.assert_fresh_destination_ownership("example-r3-261130")

    def assert_fresh_destination_ownership(self, session):
        from boto3.dynamodb.types import TypeSerializer
        from coordinator.application_steps import transport
        from uuid import UUID
        c = self.c.copy()
        c["stack_id"] = c["stack_id"].replace(c["session"], session)
        c.update(session=session, checkout_sha256="0"*64, usdkrw=1600, bundle_version="bundle-v1")
        if (session, c["run_id"]) == transport.R2_CAMPAIGN:
            c.update(start_epoch=transport.R2_START_EPOCH, approval="SS0-20261130-r2-fixture")
        if (session, c["run_id"]) == transport.R3_CAMPAIGN:
            c["stack_id"] = c["stack_id"].replace(c["account"], "000000000000")
            c.update(account="000000000000", approval="SS0-20261130-example-r3",
                     start_epoch=1796018400, bucket="drill-control-active-000000000000-ap-northeast-2")
        for key, name in (("control","control"), ("timer","timer"), ("bootstrap","bootstrap"),
                          ("application_policy","app-iam"), ("managed_data","managed-data")):
            c[key+"_id"] = c["stack_id"].replace("stack/drill-foundation-", "stack/drill-"+name+"-")
        native = dict(session_id=c["session"], state="armed", account=c["account"], approval=c["approval"],
                      start_epoch=c["start_epoch"], run_id=c["run_id"], foundation_id=c["stack_id"],
                      application_intent=True, runner_provisioned=True, checkout_sha256=c["checkout_sha256"])
        native.update({k:True for k in transport.COMPONENT_INTENTS})
        native.update({k:c[k] for k in ("bootstrap_id","managed_data_id","application_policy_id")})
        pins = {k:c.get(k, "pinned-" + k) for k in transport.FRESH_PINS}
        native.update(pins)
        serialize = TypeSerializer().serialize
        typed = {k:serialize(v) for k,v in native.items()}
        history = dict(session_id=c["session"], run_id=c["run_id"], foundation_id=c["stack_id"],
                       bootstrap_id=c["bootstrap_id"], runner_id="i-test", checkout_sha256=c["checkout_sha256"],
                       document_name="doc", document_version="1", document_sha256="1"*64)
        for i, (action, name) in enumerate(transport.BOOTSTRAP_COMMANDS.items(),1):
            field = "install_command_id" if action=="provision" else "probe_command_id"
            history[field] = str(UUID(int=i))
            typed[name] = serialize(history[field])
        history["history_sha256"] = transport.canonical_sha(history)
        installed = json.dumps(transport.installed_contract(c, typed), sort_keys=True).encode()
        binding = dict(mode="fresh", history=history, registry=pins, installed_contract_sha256=image.digest(installed)[7:],
                       **{k:c[k] for k in ("stack_id","control_id","timer_id","bootstrap_id","managed_data_id","application_policy_id")})
        stages = {k:dict(phase="completed", status="Success", command_id=str(UUID(int=i)))
                  for i,k in enumerate(sorted(transport.APP-{"app-teardown"}), 3)}
        stages["app-plan"]["plan_sha256"] = "2"*64
        stages["app-deploy"]["outputs_version"] = "exact-deploy-version"
        typed["application_steps"] = serialize(dict(binding=binding, stages=stages))
        self.clients["dynamodb"].get_item.return_value = {"Item":typed}
        # The source fixture has a different foundation. Bind the mock to this campaign.
        self.stack["StackId"] = c["stack_id"]
        self.stack["Tags"] = [{"Key":k, "Value":v} for k,v in owned_tags(c,"foundation").items()]
        for item in self.stack["Outputs"]:
            if item["OutputKey"] == "ExpectedAccountId": item["OutputValue"] = c["account"]
            if item["OutputKey"] == "ApprovalId": item["OutputValue"] = c["approval"]
            if item["OutputKey"] == "SessionId": item["OutputValue"] = c["session"]
            if item["OutputKey"] == "FoundationStackId": item["OutputValue"] = c["stack_id"]
        self.assertEqual(image.guard(c, self.sdk), ("vpc-one", "exact-deploy-version"))
        if (session, c["run_id"]) == transport.R3_CAMPAIGN:
            with patch.dict(typed, start_epoch=serialize(transport.R2_START_EPOCH)):
                with self.assertRaisesRegex(ValueError, "R3 stage clock"):
                    image.guard({**c, "start_epoch": transport.R2_START_EPOCH}, self.sdk)
        if (session, c["run_id"]) == transport.R2_CAMPAIGN:
            for key, value in (("start_epoch", c["start_epoch"]+1), ("approval", transport.R1_APPROVAL)):
                with self.subTest(key=key), patch.dict(typed, {key: serialize(value)}):
                    with self.assertRaisesRegex(RuntimeError, "original funded window"):
                        image.guard({**c, key: value}, self.sdk)
        with self.assertRaisesRegex(ValueError, "journaled deploy"):
            image.destination(c, self.sdk)
        with patch.dict(typed, application_cleanup_token=serialize("cleanup")), self.assertRaisesRegex(ValueError, "cleanup"):
            image.guard(c, self.sdk)
        self.ecr.get_authorization_token.assert_not_called()

    def test_foreign_token_and_mutable_local_alias_refused(self):
        self.ecr.get_authorization_token.return_value["authorizationData"][0]["proxyEndpoint"]="https://foreign"
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError,"different or expired"):
            image.credentials(self.ecr,self.c["account"],self.reg,Path(tmp))
        docker = image.Docker.__new__(image.Docker)
        docker.image_id=Mock(return_value="sha256:"+"0"*64)
        docker.run=Mock()
        with self.assertRaisesRegex(ValueError,"different image"), docker.alias(self.manifest,"target"):
            self.fail("foreign local alias accepted")
        docker.run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
