#!/usr/bin/env python3
"""Stop and resume the same privately installed runner for the approved post-probe repair."""
import argparse
import json
from pathlib import Path
import re
import sys
import time

import boto3
from botocore.config import Config

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent), str(HERE.parent / "bootstrap")]
import transport
from budget import deadlines
from campaign import read_receipt, table_for
from control import REGION, verify_cloud_timer
from post_probe_evidence import verify_history
import repair_bootstrap as repair
from repair_after_probe import validated_evidence

GUARD_FIELDS = ("account", "approval", "session_id", "start_epoch", "run_id", "state", "foundation_id",
                "children_admitted", "foundation_intent", "bootstrap_intent", "managed_data_intent",
                "bootstrap_id", "managed_data_id", "bootstrap_repair", "managed_data_repair",
                "bootstrap_template_sha256", "managed_data_template_sha256", "bundle_version", "bundle_sha256",
                "scheduler_smoke", "application_intent", "runner_provisioned", "application_steps",
                "runner_dispatch", "runner_fence")
HISTORY_KEYS = ("install_command_id", "probe_command_id", "history_sha256", "checkout_sha256", "bootstrap_id")
POWER_STATES = {"running", "stopping", "stopped", "pending"}
need = transport.need


def owned_resource(c, tags):
    actual = {t["Key"]: t["Value"] for t in tags}
    expected = dict(Project="eks-kafka-recovery-drill", Component="foundation", Session=c["session"], Approval=c["approval"])
    need(expected.items() <= actual.items(), "EC2 resource ownership mismatch")


def machine(aws, c):
    """Pin instance generation using its CF physical ID and persistent EBS / ENI, independent of boot time."""
    out, host = transport.runner_instance(aws, c, POWER_STATES)
    node = host["InstanceId"]
    owned_resource(c, host["Tags"])
    need(host["RootDeviceType"] == "ebs" and host["ImageId"] == out["ImageId"]
         and host["MetadataOptions"]["HttpEndpoint"] == "enabled", "unexpected runner boot configuration")
    root, = host["BlockDeviceMappings"]
    need(root["DeviceName"] == host["RootDeviceName"] and root["Ebs"]["Status"] == "attached",
         "runner root EBS attachment changed")
    ec2 = aws.client("ec2")
    vol_id = root["Ebs"]["VolumeId"]
    need(re.fullmatch("vol-[0-9a-f]{17}", vol_id), "invalid root volume ID")
    vol, = ec2.describe_volumes(VolumeIds=[vol_id])["Volumes"]
    attachment, = vol["Attachments"]
    need(vol["VolumeId"] == vol_id and vol["Encrypted"] is True and vol["State"] == "in-use"
         and attachment["Device"] == root["DeviceName"] and attachment["State"] == "attached"
         and attachment["InstanceId"] == node, "foreign or detached root volume")
    owned_resource(c, vol["Tags"])
    iface, = host["NetworkInterfaces"]
    eni_id = iface["NetworkInterfaceId"]
    eni, = ec2.describe_network_interfaces(NetworkInterfaceIds=[eni_id])["NetworkInterfaces"]
    attach = eni["Attachment"]
    need(eni["NetworkInterfaceId"] == eni_id and eni["OwnerId"] == c["account"] and eni["Status"] == "in-use"
         and attach["InstanceId"] == node and attach["DeviceIndex"] == 0 and attach["Status"] == "attached"
         and attach["AttachmentId"] == iface["Attachment"]["AttachmentId"] and not eni.get("Association")
         and eni["VpcId"] == out["VpcId"] and eni["SubnetId"] == out["WorkloadSubnetAId"]
         and eni["PrivateIpAddress"] == host["PrivateIpAddress"]
         and {g["GroupId"] for g in eni["Groups"]} == {out["RunnerSecurityGroupId"]}, "runner ENI mismatch")
    owned_resource(c, eni["TagSet"])
    identity = dict(foundation_id=c["stack_id"], instance_id=node, root_volume_id=vol_id, image_id=host["ImageId"],
                    eni_id=eni_id, eni_attachment_id=attach["AttachmentId"], private_ip=eni["PrivateIpAddress"],
                    instance_profile_id=host["IamInstanceProfile"]["Id"], instance_profile_arn=host["IamInstanceProfile"]["Arn"])
    return out, identity, host["State"]["Name"]


class Fence:
    def __init__(self, aws, c, proof_dir):
        self.aws, self.c, self.proof_dir = aws, c, proof_dir
        self.table = table_for(c, aws)
        self.key = {"session_id": c["session"]}
        self.until = min(deadlines(c["start_epoch"])[0], time.time()+900)

    def remaining(self):
        left = self.until-time.time()
        need(left > 0, "fence operation timed out or funded window closed")
        return left

    def row(self):
        self.remaining()
        row = self.table.get_item(Key=self.key, ConsistentRead=True)["Item"]
        c = self.c
        expected = dict(account=c["account"], approval=c["approval"], session_id=c["session"], start_epoch=c["start_epoch"],
                        run_id=c["run_id"], foundation_id=c["stack_id"], bootstrap_id=c["bootstrap_id"],
                        state="armed", bundle_version=c["bundle_version"])
        need(expected.items() <= row.items() and "runner_dispatch" not in row, "campaign or dispatch ownership changed")
        need(all(row.get(k) is True for k in ("children_admitted","foundation_intent","bootstrap_intent","managed_data_intent")),
             "missing component admission")
        return row

    def cas(self, row, target):
        self.remaining()
        names, vals, tests = {}, {":new":target}, []
        for i, field in enumerate(GUARD_FIELDS):
            name, val = f"#f{i}", f":v{i}"
            names[name] = field
            if field in row:
                vals[val] = row[field]
                tests.append(name+"="+val)
            else:
                tests.append("attribute_not_exists("+name+")")
        field = "#f"+str(GUARD_FIELDS.index("runner_fence"))
        self.table.update_item(Key=self.key, ConditionExpression=" AND ".join(tests),
                               UpdateExpression="SET "+field+"=:new", ExpressionAttributeNames=names,
                               ExpressionAttributeValues=vals)

    def unchanged(self, before):
        after = self.row()
        need(all(after.get(k) == before.get(k) and (k in after) == (k in before) for k in GUARD_FIELDS),
             "fence admission changed, rejoin from registry")

    def inspect(self, *, history=True):
        self.remaining()
        verify_cloud_timer(self.c, self.aws)
        row = self.row()
        if history:
            need(not any(k in row for k in ("application_intent","runner_provisioned","application_steps")),
                 "runner already admitted application work")
            proof = verify_history(self.aws, self.c, row, self.proof_dir)
        else:
            proof = None
        out, identity, state = machine(self.aws, self.c)
        if proof:
            need(proof["runner_id"] == identity["instance_id"] and proof["foundation_id"] == identity["foundation_id"]
                 and proof["bootstrap_id"] == row["bootstrap_id"], "history belongs to another runner")
            identity.update({k:proof[k] for k in HISTORY_KEYS})
        if "runner_fence" in row:
            need(identity.items() <= row["runner_fence"].items(), "runner installation, root EBS or ENI changed")
        return row, out, identity, state, proof

    def repairs(self, row, out, proof):
        for component in ("bootstrap", "managed_data"):
            rec = row[component+"_repair"]
            repair.verify_record(self.c, row, component, rec)
            need(rec["phase"] == "bound", "both repaired stack generations must be bound")
        data = row["managed_data_repair"]
        need(row["runner_fence"]["old_data_id"] == data["old_id"], "repair replaced another data generation")
        saved = validated_evidence(self.c, row, data["post_probe_evidence"], data["old_id"])
        need(all(row["runner_fence"][k] == saved[k] for k in HISTORY_KEYS) and (proof is None or saved == proof),
             "repair proof differs from installed runner")
        sid = transport.stack_arn(self.c, "managed-data", row["managed_data_id"])
        transport.check_data_stack(self.aws, self.c, out, sid, {"CREATE_IN_PROGRESS", "CREATE_COMPLETE"})
        # verify_history has already inspected the exact bootstrap document in the fresh path.
        # On post-admission rejoin only the registry and saved history may replace the old command roster.
        if proof is None:
            transport.document(self.aws, self.c, out, {k:{"S":row[k]} for k in ("bootstrap_id","bootstrap_template_sha256")})

    def power(self, row, action, allowed):
        # Re-observe the admitted generation and timer immediately before the EC2 call.
        verify_cloud_timer(self.c, self.aws)
        _, identity, state = machine(self.aws, self.c)
        fence = row["runner_fence"]
        need(identity.items() <= fence.items() and state in allowed, "power target or phase changed")
        self.unchanged(row)
        ec2 = self.aws.client("ec2", config=Config(retries={"total_max_attempts":1}))
        if action == "stop" and state == "running":
            change, = ec2.stop_instances(InstanceIds=[identity["instance_id"]])["StoppingInstances"]
            expected = {"stopping", "stopped"}
        elif action == "resume" and state == "stopped":
            change, = ec2.start_instances(InstanceIds=[identity["instance_id"]])["StartingInstances"]
            expected = {"pending", "running"}
        else:
            return
        need(change["InstanceId"] == identity["instance_id"] and change["CurrentState"]["Name"] in expected,
             "unexpected EC2 transition result")

    def wait(self, row, action):
        fence = row["runner_fence"]
        target = "stopped" if action == "stop" else "running"
        while True:
            self.unchanged(row)
            _, identity, state = machine(self.aws, self.c)
            need(identity.items() <= fence.items(), "runner identity changed while waiting")
            if state == target and (action == "stop" or
                    transport.ssm_online(self.aws, identity["instance_id"], fence["resume_epoch"])):
                return
            time.sleep(min(5, self.remaining()))

    def run(self, action):
        row = self.row()
        phase = row.get("runner_fence", {}).get("phase")
        if action == "resume" and phase == "resumed":
            row, out, _, state, _ = self.inspect(history=False)
            fence = row["runner_fence"]
            self.repairs(row, out, None)
            need(fence["phase"] == "resumed" and fence["managed_data_id"] == row["managed_data_id"]
                 and state == "running" and transport.ssm_online(self.aws, fence["instance_id"], fence["resume_epoch"]),
                 "resumed host is not ready")
            return fence
        row, out, identity, state, proof = self.inspect()
        fence = row.get("runner_fence", {})
        phase = fence.get("phase")
        if action == "stop":
            need(phase in (None, "stopping", "stopped"), "stop is single use for this recovery")
            if phase == "stopped":
                need(state == "stopped", "fenced runner started unexpectedly")
                return fence
            if not fence:
                need(state == "running" and transport.ssm_online(self.aws, identity["instance_id"]),
                     "initial stop requires online approved runner")
                need("managed_data_repair" not in row, "data repair already admitted")
                old = transport.stack_arn(self.c, "managed-data", row["managed_data_id"])
                self.cas(row, dict(**identity, phase="stopping", old_data_id=old))
        else:
            need(phase in ("stopped","resuming"), "resume requires a durably stopped runner")
            self.repairs(row, out, proof)
            if phase == "stopped":
                need(state == "stopped", "resume requires the original stopped instance")
                self.cas(row, dict(fence, phase="resuming", managed_data_id=row["managed_data_id"],
                                   resume_epoch=int(time.time())))
        # Rejoin either side of a lost CAS/EC2 response. Never infer completion from a request acknowledgement.
        row, out, _, state, proof = self.inspect()
        fence = row["runner_fence"]
        if action == "resume":
            self.repairs(row, out, proof)
            need(fence["managed_data_id"] == row["managed_data_id"], "replacement changed during resume")
        need(fence["phase"] == ("stopping" if action == "stop" else "resuming"), "power intent superseded")
        self.power(row, action, {"running","stopping","stopped"} if action == "stop" else {"stopped","pending","running"})
        self.wait(row, action)
        final, out, _, state, proof = self.inspect()
        need(final["runner_fence"] == fence, "power intent changed before completion")
        if action == "resume":
            self.repairs(final, out, proof)
            need(state == "running" and transport.ssm_online(self.aws, fence["instance_id"], fence["resume_epoch"]),
                 "fresh SSM heartbeat required")
        else:
            need(state == "stopped", "runner is not stopped")
        terminal = dict(fence, phase="resumed" if action == "resume" else "stopped")
        self.cas(final, terminal)
        return terminal


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("action", choices=("stop","resume"))
    cli.add_argument("--receipt", type=Path, required=True)
    cli.add_argument("--proof-dir", type=Path, required=True)
    cli.add_argument("--profile", default="recovery-example")
    args = cli.parse_args()
    c = read_receipt(args.receipt)
    aws = boto3.Session(profile_name=args.profile, region_name=REGION)
    result = Fence(aws, c, args.proof_dir).run(args.action)
    print(json.dumps({k:result[k] for k in ("phase","instance_id","root_volume_id","history_sha256")}, sort_keys=True))


if __name__ == "__main__":
    main()
