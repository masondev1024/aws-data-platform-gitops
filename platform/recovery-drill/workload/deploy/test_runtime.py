"""Offline tests for resource ownership, TLS trust, secret handling and re-entry."""
import json
from pathlib import Path
import ssl
import tempfile
import unittest
from unittest.mock import Mock, patch

import runtime
from cloud import Cloud, check_sg, issue_certificate
from cluster import Cluster
from manifests import ALB, CANARY, INGRESS, NS, ROLLOUT, STABLE, app_resources, config, ingress, initial_action, labels

C = dict(account="123456789012", session="sample-run", approval="SS0-20261124-example",
         stack_id="arn:aws:cloudformation:ap-northeast-2:123456789012:stack/drill-foundation-sample-run/"
                  "ab123456-2345-4523-8326-123456789abc", checkout_sha256="a"*64)
O = dict(WorkloadSubnetAId="subnet-a", WorkloadSubnetBId="subnet-b", RunnerPrivateCidr="10.84.1.9/32", VpcId="vpc-id")
IMG = "123456789012.dkr.ecr.ap-northeast-2.amazonaws.com/kyobo-sample-run/data-pipeline-app@sha256:"+"a"*64


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)
        self.cloud = Cloud(Mock(), C, O, {"ecr_repository_url":IMG.split("@")[0]}, IMG.split("@")[1], self.folder)
        self.cluster = Cluster.__new__(Cluster)
        self.cluster.cloud, self.cluster.c = self.cloud, C
        self.cluster.k = Mock()
        self.cluster.obj = Mock(return_value=None)

    def test_manifests_use_real_image_migration_and_canary(self):
        job, gate, rollout = app_resources(C, IMG)
        self.assertEqual(job["spec"]["template"]["spec"]["containers"][0]["command"], ["/usr/bin/python3", "/app/migrate.py"])
        app = rollout["spec"]["template"]["spec"]
        self.assertEqual(app["containers"][0]["image"], IMG)
        self.assertFalse(app["automountServiceAccountToken"])
        self.assertEqual(gate["spec"]["metrics"][0]["provider"]["web"]["url"],
                         f"http://{CANARY}.{NS}.svc.cluster.local/readyz")
        self.assertIn({"setCanaryScale":{"replicas":1}}, rollout["spec"]["strategy"]["canary"]["steps"])
        self.assertEqual(rollout["spec"]["strategy"]["canary"]["trafficRouting"]["alb"]["ingress"], INGRESS)
        self.assertFalse(job["metadata"].get("annotations"))

    def test_internal_only_ingress_and_preserved_controller_action(self):
        doc = ingress(C, O, "arn:cert", "rd-name")
        ann = doc["metadata"]["annotations"]
        self.assertEqual(ann[ALB+"listen-ports"], '[{"HTTPS":443}]')
        self.assertEqual(ann[ALB+"scheme"], "internal")
        self.assertEqual(ann[ALB+"subnets"], "subnet-a,subnet-b")
        self.assertEqual(ann[ALB+"inbound-cidrs"], O["RunnerPrivateCidr"])
        self.cluster.ensure_ingress(doc)
        self.assertEqual(json.loads(ann[ALB+"actions."+STABLE])["ForwardConfig"]["TargetGroups"][0]["Weight"],100)
        ann[ALB+"actions."+STABLE] = "active-controller-weights"
        self.cluster.obj.return_value = doc
        self.cluster.k.reset_mock()
        self.cluster.ensure_ingress(ingress(C, O, "arn:cert", "rd-name"))
        self.cluster.k.assert_not_called()
        ann[ALB+"scheme"] = "internet-facing"
        with self.assertRaisesRegex(ValueError, "drifted"):
            self.cluster.ensure_ingress(ingress(C, O, "arn:cert", "rd-name"))

    def test_no_adoption_or_secret_rewrite(self):
        values = {"DB_APP_PASSWORD":"example-private", "DB_APP_USER":"raffle_app"}
        self.cluster.secret("raffle-secret", values, signing=True)
        args, kwargs = self.cluster.k.call_args
        self.assertNotIn(values["DB_APP_PASSWORD"], str(args))
        doc = json.loads(kwargs["stdin"])
        self.assertTrue(doc["immutable"])
        self.assertEqual(set(doc["data"]), {"DB_APP_USER","DB_APP_PASSWORD","SECRET_KEY"})
        self.cluster.obj.return_value = doc
        self.cluster.k.reset_mock()
        self.cluster.secret("raffle-secret", values, signing=True)
        self.cluster.k.assert_not_called()
        with self.assertRaisesRegex(ValueError, "differs"):
            self.cluster.secret("raffle-secret", {**values,"DB_APP_PASSWORD":"other"}, signing=True)
        doc["metadata"]["labels"]["live-lab-session"] = "another"
        with self.assertRaisesRegex(ValueError, "foreign"):
            self.cluster.secret("raffle-secret", values, signing=True)

    def test_completed_migration_retry_does_not_read_master_or_rerun(self):
        job = app_resources(C, IMG)[0]
        self.cluster.obj.side_effect = [{**job, "status":{"succeeded":1}}, None]
        self.cloud.secret = Mock(side_effect=AssertionError)
        self.cluster.migrate(job, {})
        self.cluster.k.assert_not_called()

    def test_secret_tags_precede_value_read(self):
        sm = self.cloud.sdk.client.return_value
        name = "kyobo-live-lab/sample-run/workload"
        sm.describe_secret.return_value = {"Name":name, "Tags":[{"Key":"Session","Value":"other"}],
                "ARN":"arn:aws:secretsmanager:ap-northeast-2:123456789012:secret:"+name+"-ABCabc"}
        with self.assertRaises(ValueError):
            self.cloud.secret("workload", create=True)
        sm.create_secret.assert_not_called()
        sm.get_secret_value.assert_not_called()

    def test_ip_source_union_includes_every_attached_security_group(self):
        rule = dict(IpProtocol="tcp", FromPort=443, ToPort=443, IpRanges=[{"CidrIp":O["RunnerPrivateCidr"]}])
        group = dict(VpcId=O["VpcId"], OwnerId=C["account"], IpPermissions=[rule])
        check_sg([group,{**group,"IpPermissions":[]}], C["account"], O["VpcId"], O["RunnerPrivateCidr"])
        for extra in ({"IpRanges":[{"CidrIp":"0.0.0.0/0"}]}, {"FromPort":80},
                      {"UserIdGroupPairs":[{"GroupId":"sg-x"}]}, {"Ipv6Ranges":[{"CidrIpv6":"::/0"}]}):
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                check_sg([group,{**group,"IpPermissions":[{**rule,**extra}]}], C["account"], O["VpcId"], O["RunnerPrivateCidr"])

    def test_ambiguous_import_does_not_repeat(self):
        self.cloud.sdk.client.return_value.get_paginator.return_value.paginate.return_value = []
        (self.folder/"endpoint.importing").write_text("previous intent")
        with self.assertRaisesRegex(ValueError, "pending discovery"):
            self.cloud.certificate("endpoint","sample.invalid",create=True)
        self.cloud.sdk.client.return_value.import_certificate.assert_not_called()

    def test_real_tls_leaf_is_signed_and_host_bound(self):
        host = "internal-rd-broken-1234.ap-northeast-2.elb.amazonaws.com"
        cert, key, ca = issue_certificate(self.folder, host)
        self.assertIn(b"PRIVATE KEY", key)
        self.assertNotEqual(cert, ca)
        ctx = runtime.tls_client_context(ca)
        self.assertGreaterEqual(ctx.minimum_version, ssl.TLSVersion.TLSv1_2)
        self.assertEqual(ctx.verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(ctx.check_hostname)
        import socket
        import threading
        server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.minimum_version = ssl.TLSVersion.TLSv1_2
        server.load_cert_chain(self.folder/"leaf.pem", self.folder/"leaf.key")
        def handshake(name):
            left, right = socket.socketpair()
            def serve():
                try:
                    with left, server.wrap_socket(left, server_side=True):
                        pass
                except ssl.SSLError:
                    pass
            thread = threading.Thread(target=serve)
            thread.start()
            try:
                with right, ctx.wrap_socket(right, server_hostname=name) as channel:
                    return channel.getpeercert(binary_form=True)
            finally:
                thread.join(timeout=3)
        self.assertEqual(handshake(host), ssl.PEM_cert_to_DER_cert(cert.decode()))
        with self.assertRaises(ssl.SSLCertVerificationError):
            handshake("foreign.invalid")

    def test_no_runtime_receipt_on_failed_data_plane_verification(self):
        self.cloud.out.update(db_writer_endpoint="writer", db_reader_endpoint="reader", db_name="raffle_db", waf_web_acl_arn="waf")
        self.cloud.load_balancer = Mock(return_value="alb")
        self.cloud.certificate = Mock(return_value=("arn:cert", "trusted-ca", "leaf"))
        self.cloud.listener = Mock(return_value=True)
        self.cloud.waf = Mock(return_value=True)
        self.cloud.secret = Mock(return_value={})
        k = Mock()
        k.host.return_value = "host"
        doc = ingress(C,O,"arn:cert",self.cloud.alb_name)
        k.owned.return_value = doc
        k.healthy.return_value = {"metadata":{"uid":"uid"}, "status":{"stableRS":"rs"}}
        self.cloud.stable_path = Mock(return_value=True)
        with patch.object(runtime, "HOST", self.folder), patch("runtime.fetch", return_value=b"ca"), \
             patch("runtime.tls_client_context"), patch("runtime.db_check", side_effect=ValueError("writer TLS failed")):
            with self.assertRaisesRegex(ValueError, "writer TLS"):
                runtime.operate("deploy", self.cloud, k, self.folder, C)
            self.assertFalse((self.folder/"runtime.json").exists())

    def test_live_listener_must_forward_to_the_stable_service(self):
        alb = "owned-alb"
        bindings = {k:"arn:aws:elasticloadbalancing:ap-northeast-2:123456789012:targetgroup/"+k+"/"+("a"*16)
                    for k in (STABLE, CANARY)}
        elb = self.cloud.sdk.client.return_value
        elb.describe_target_groups.return_value = {"TargetGroups":[
            {"LoadBalancerArns":[alb],"TargetType":"ip","VpcId":O["VpcId"]} for _ in bindings]}
        elb.describe_listeners.return_value = {"Listeners":[{"ListenerArn":"owned-listener"}]}
        weights = [{"TargetGroupArn":arn,"Weight":weight} for arn,weight in zip(bindings.values(), [100,0])]
        elb.describe_rules.return_value = {"Rules":[{"Conditions":[{"PathPatternConfig":{"Values":["/*"]}}],
            "Actions":[{"Type":"forward","ForwardConfig":{"TargetGroups":weights}}]}]}
        elb.describe_target_health.return_value = {"TargetHealthDescriptions":[{"TargetHealth":{"State":"healthy"}}]}
        self.assertTrue(self.cloud.stable_path(alb, bindings))
        weights[0]["Weight"] = 90
        self.assertFalse(self.cloud.stable_path(alb, bindings))

    def test_canary_retry_binds_terminal_measurements_to_its_revision(self):
        rollout = {"metadata":{"uid":"rollout-uid","generation":2,"labels":labels(C)},
                   "status":{"observedGeneration":"2","currentPodHash":"new"},
                   "spec":{"template":{"metadata":{"annotations":{"recovery-drill/rehearsal":C["checkout_sha256"][:24]}}}}}
        self.cluster.obj.return_value = rollout
        run = {"metadata":{"uid":"analysis-uid","labels":{"rollouts-pod-template-hash":"new"},
                           "ownerReferences":[{"kind":"Rollout","uid":"rollout-uid","controller":True}]},
               "status":{"phase":"Successful","metricResults":[{"name":"canary-writer-readiness","phase":"Successful",
                          "successful":3,"measurements":[{"phase":"Successful"} for _ in range(3)]}]}}
        self.cluster.k.return_value = json.dumps({"items":[run]}).encode()
        self.cluster.healthy = Mock(return_value=rollout)
        record = Mock()
        self.cluster.canary(record)
        self.assertEqual(record.call_args.args[0]["metadata"]["uid"],"analysis-uid")
        self.assertTrue(all("patch" not in args.args for args in self.cluster.k.call_args_list))
        run["status"]["metricResults"][0]["successful"] = 2
        self.cluster.k.return_value = json.dumps({"items":[run]}).encode()
        with self.assertRaisesRegex(ValueError,"measurements"):
            self.cluster.canary(record)

    def test_contract_path_and_digest_fail_before_cloud(self):
        with self.assertRaisesRegex(ValueError, "fixed private contract"):
            runtime.main(["deploy", "--contract", str(self.folder/"contract.json")])
        with self.assertRaisesRegex(ValueError, "immutable ECR digest"):
            Cloud(Mock(), C, O, {}, "latest", self.folder)
        bad = self.folder/"world-readable"
        bad.touch(mode=0o644)
        bad.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "owner-only"):
            runtime.private_file(bad)


if __name__ == "__main__":
    unittest.main()
