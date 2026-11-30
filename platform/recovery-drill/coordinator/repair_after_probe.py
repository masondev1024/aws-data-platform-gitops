"""Operator-only replacement of the rejected data generation after the approved install/probe pair."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import sys
import time

import boto3

import repair_bootstrap as repair

sys.path.insert(0, str(repair.ROOT))
from budget import deadlines
from campaign import read_receipt, write_receipt
from control import verify_cloud_timer

guard = repair.guard
require = repair.require
COMPONENT = "managed_data"
RECORD = "managed_data_repair"
APPROVED = {
    "session_id": "example-ab-261124",
    "run_id": "pair01",
    "runner_id": "i-00000000000000001",
    "install_command_id": "00000000-0000-4000-8000-000000000006",
    "probe_command_id": "00000000-0000-4000-8000-000000000007",
    "bundle_version_id": "example-bundle-version-01",
    "probe_version_id": "example-probe-version-01",
    "bundle_sha256": "7747f470942b6a225542654c60a78ab3db9137a38889bd2f447d07d0dd21e228",
    "probe_sha256": "beccf03b638333ccc79c0e51fd6dc6f8173b2bf666ed0d645e955ee7cb10c90b",
    "document_version": "1",
    "document_sha256": "4b507941a623005cfece1568ed1f79689dba351a758f61f0186b6ec71860fca7",
    "checkout_sha256": "a8223783ec12f70d7642c33d572dcf937057b68dc23583f229dcdd6d1f5753d0",
}
OLD_GENERATION = "00000000-0000-4000-8000-000000000005"
EXTRA_FIELDS = {"old_data_id", "root_volume_id", "evidence_sha256"}
HISTORY_FIELDS = set(APPROVED) | {"foundation_id","bootstrap_id","document_name","history_sha256"}


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def signed_fields(obj, field):
    other = {k:v for k,v in obj.items() if k != field}
    return sha(json.dumps(other,sort_keys=True,separators=(",",":")).encode())


def validated_evidence(c, row, proof, old_id):
    require(isinstance(proof,dict) and set(proof) == HISTORY_FIELDS | EXTRA_FIELDS and
            all(isinstance(v,str) and v for v in proof.values()), "unexpected post-probe evidence format")
    history = {k:proof[k] for k in HISTORY_FIELDS}
    require(APPROVED.items() <= history.items() and
            history["history_sha256"] == signed_fields(history,"history_sha256") and
            proof["evidence_sha256"] == signed_fields(proof,"evidence_sha256"), "unapproved command pair or proof digest")
    require((proof["session_id"],proof["run_id"],proof["foundation_id"],proof["bootstrap_id"],proof["old_data_id"]) ==
            (c["session"],c["run_id"],c["stack_id"],c["bootstrap_id"],old_id) and
            proof["document_name"] == "drill-bootstrap-"+c["session"], "evidence belongs to another campaign")
    fence = row["runner_fence"]
    require((fence["instance_id"],fence["root_volume_id"],fence["history_sha256"],fence["install_command_id"],
             fence["probe_command_id"]) == (proof["runner_id"],proof["root_volume_id"],proof["history_sha256"],
                                            proof["install_command_id"],proof["probe_command_id"]),
            "stopped fence differs from the approved evidence")
    return history


def eligible(c, row):
    repair.safe_row(c,row)
    require(c["start"] <= time.time() < deadlines(c["start"])[0], "original work window is closed")
    require(c["session"] == APPROVED["session_id"] and c["run_id"] == APPROVED["run_id"] and
            c["bootstrap_id"] == row["bootstrap_id"] and row["bootstrap_repair"]["phase"] == "bound" and
            row["bootstrap_repair"]["new_id"] == c["bootstrap_id"] and
            row["bootstrap_template_sha256"] == repair.PINS["bootstrap"][2] and
            row.get("managed_data_intent") is True, "unexpected bootstrap or data admission")
    fence = row.get("runner_fence",{})
    require(fence.get("phase") == "stopped" and fence.get("foundation_id") == c["stack_id"] and
            fence.get("instance_id") == APPROVED["runner_id"] and "runner_dispatch" not in row,
            "runner must remain fenced and free of an outstanding dispatch")


def stopped(aws,c,fence):
    node = guard.physical(aws.client("cloudformation"),c["stack_id"],"RunnerInstance","AWS::EC2::Instance")
    require(node == fence["instance_id"] == APPROVED["runner_id"], "wrong physical runner")
    reservation, = aws.client("ec2").describe_instances(InstanceIds=[node])["Reservations"]
    host, = reservation["Instances"]
    roots = [v["Ebs"]["VolumeId"] for v in host["BlockDeviceMappings"] if v["DeviceName"] == host["RootDeviceName"]]
    require(reservation["OwnerId"] == c["account"] and host["InstanceId"] == node and
            host["State"]["Name"] == "stopped" and roots == [fence["root_volume_id"]], "runner or root volume not fenced")


def save_phase(table,c,row,previous,record):
    """Same generation and timer guards as the frozen repair, plus exact bootstrap and dispatch fence."""
    names = {"#state":"state","#account":"account","#repair":RECORD}
    values = {":armed":"armed",":account":c["account"],":approval":c["approval"],":session":c["session"],
              ":run":c["run_id"],":start":c["start_epoch"],":fid":c["stack_id"],":ver":c["bundle_version"],
              ":priorver":row["prior_bundle_version"],":smoke":row["scheduler_smoke"],":zip":row["bundle_sha256"],
              ":yes":True,":old":record["old_id"],":oldsha":record["old_sha"],":record":record,
              ":fence":row["runner_fence"],":bootstrap":c["bootstrap_id"],":br":row["bootstrap_repair"],
              ":bsha":repair.PINS["bootstrap"][2]}
    condition = ("#state=:armed AND #account=:account AND approval=:approval AND session_id=:session AND "
                 "run_id=:run AND start_epoch=:start AND foundation_id=:fid AND bundle_version=:ver AND "
                 "prior_bundle_version=:priorver AND bundle_sha256=:zip AND scheduler_smoke=:smoke AND "
                 "children_admitted=:yes AND managed_data_intent=:yes AND attribute_not_exists(application_intent) "
                 "AND attribute_not_exists(runner_provisioned) AND runner_fence=:fence AND attribute_not_exists(runner_dispatch) "
                 "AND bootstrap_id=:bootstrap AND bootstrap_repair=:br AND bootstrap_template_sha256=:bsha "
                 "AND managed_data_id=:old AND managed_data_template_sha256=:oldsha")
    if previous is None:
        condition += " AND attribute_not_exists(#repair)"
    else:
        condition += " AND #repair=:previous"
        values[":previous"] = previous
    update = "SET #repair=:record"
    if record["phase"] == "bound":
        update += ", managed_data_id=:new, managed_data_template_sha256=:newsha"
        values.update({":new":record["new_id"], ":newsha":record["new_sha"]})
    result = table.update_item(Key={"session_id":c["session"]},ConditionExpression=condition,
                               ExpressionAttributeNames=names,ExpressionAttributeValues=values,
                               UpdateExpression=update,ReturnValues="ALL_NEW")
    updated = result["Attributes"]
    require(updated[RECORD] == record, "journal write returned a different repair")
    repair.verify_record(c,updated,COMPONENT,record)
    return updated


def cancel_unsent(table,c,record):
    # Only the writer that won dispatch calls this, and only before invoking CFN.
    # In particular, a CreateStack timeout must never enter this branch.
    guard.Journal(table,c).update("SET #r=:ret", "#s IN (:armed,:clean) AND #r=:dis AND managed_data_id=:old",
        {"#r":RECORD},{":armed":"armed",":clean":"cleaning",":dis":record,":old":record["old_id"],
                       ":ret":dict(record,phase="retiring")})


def old_generation(cf,c,row,old_id):
    old = guard.describe(cf, old_id)
    require(old and old["StackStatus"] == "DELETE_COMPLETE" and old_id.rsplit("/",1)[-1] == OLD_GENERATION,
            "expected the approved, deleted managed-data generation")
    guard.verify_stack(c,COMPONENT,old,old_id)
    repair.original(cf,old,repair.PINS[COMPONENT][1])
    params = repair.check_parent(cf,c,row,COMPONENT,old)
    repair.inventory(cf,old,COMPONENT)
    events = repair.events(cf,old_id)
    return old,params,repair.rejected_events(events,old_id,COMPONENT),repair.deletion_event(events,old_id)


def submitted_stack(cf,c,row,record,original_params,lookup):
    until = time.monotonic()+60
    stack = guard.describe(cf,lookup)
    while stack is None and time.monotonic() < until:
        time.sleep(3)
        stack = guard.describe(cf,lookup)
    require(stack is not None,"replacement dispatch unresolved; preserve the journal and retry adoption")
    sid = repair.verify_replacement(cf,c,row,COMPONENT,stack,record,wait_seconds=30)
    repair.original(cf,stack,record["new_sha"])
    require(guard.fields(stack["Parameters"],"ParameterKey","ParameterValue") == original_params,
            "replacement data parameters changed")
    return sid


def recover(aws,receipt,receipt_sha,proof_dir,full_audit,history_audit):
    c = dict(receipt,start=receipt["start_epoch"])
    require(aws.client("sts").get_caller_identity()["Account"] == c["account"], "wrong operator account")
    cf = aws.client("cloudformation")
    table = aws.resource("dynamodb").Table("drill-control-"+c["session"])
    def read():
        row = table.get_item(Key={"session_id":c["session"]},ConsistentRead=True)["Item"]
        eligible(c,row)
        return row
    row = read()
    repair.bundle_proof(aws,c,row)
    _, old_sha, new_sha = repair.PINS[COMPONENT]
    record = row.get(RECORD)
    old_id = record["old_id"] if record else c["managed_data_id"]
    old, params, failure, deleted = old_generation(cf,c,row,old_id)
    if record:
        repair.verify_record(c,row,COMPONENT,record)
        require(record["prior_receipt_sha256"] == receipt_sha and record["failure"] == failure and
                record["delete_event"] == deleted and c["managed_data_id"] in (old_id,record.get("new_id")),
                "local receipt or historical deletion differs from journal")
        history = validated_evidence(c,row,record["post_probe_evidence"],old_id)
    else:
        require(row["managed_data_id"] == old_id and row["managed_data_template_sha256"] == old_sha,
                "stale local data generation")
    fence = row["runner_fence"]
    controls = {k:row[k] for k in ("bundle_version","prior_bundle_version","bundle_sha256","scheduler_smoke",
                                     "bootstrap_id","bootstrap_template_sha256","bootstrap_repair")}
    def current():
        live = read()
        require(live["runner_fence"] == fence and live.get(RECORD) == record and
                all(live[k] == v for k,v in controls.items()), "repair admission changed")
        return live
    if not record:
        proof = full_audit(aws,receipt,row,proof_dir)
        validated_evidence(c,row,proof,old_id)
        require(guard.describe(cf,old["StackName"]) is None,"data stack name is occupied")
        stopped(aws,c,fence)
        row = current()
        pending = dict(phase="retiring", old_id=old_id, old_sha=old_sha, new_sha=new_sha, foundation_id=c["stack_id"],
                       token=repair.token(old_id,new_sha),failure=failure,delete_event=deleted,
                       post_probe_evidence=proof,prior_receipt_sha256=receipt_sha)
        row = save_phase(table,c,row,None,pending)
        record = pending
    if record["phase"] == "retiring":
        request = repair.creation(c,COMPONENT,old,record)
        verify_cloud_timer(c,aws)
        row = current()
        proof = full_audit(aws,receipt,row,proof_dir)
        validated_evidence(c,row,proof,old_id)
        require(proof == record["post_probe_evidence"], "post-probe evidence changed before dispatch")
        require(guard.describe(cf,old["StackName"]) is None, "another generation occupies the approved name")
        stopped(aws,c,fence)
        row = current()
        dispatch = dict(record,phase="dispatch")
        row = save_phase(table,c,row,record,dispatch)
        record = dispatch
        try:
            stopped(aws,c,fence)
            current()
        except Exception:
            cancel_unsent(table,c,record)
            raise
        # No intervening provisioning, and no replay after a lost CreateStack response.
        lookup = cf.create_stack(**request)["StackId"]
    else:
        # Submitted resources may already exist. Only the immutable history is
        # meaningful now; the pre-create absence check was journaled at dispatch.
        require(history_audit(aws,receipt,row,proof_dir) == history, "runner history changed after dispatch")
        lookup = record.get("new_id",old["StackName"])
    sid = submitted_stack(cf,c,row,record,params,lookup)
    if record["phase"] == "dispatch":
        stopped(aws,c,fence)
        row = current()
        bound = repair.finish_binding(record,sid)
        save_phase(table,c,row,record,bound)
        record = bound
    require(record["new_id"] == sid,"wrong bound generation")
    return record


def prior_receipt(c, raw):
    if "post_probe_prior_receipt_json" in c:
        prior = c["post_probe_prior_receipt_json"].encode()
        require(sha(prior) == c[RECORD]["prior_receipt_sha256"] and json.loads(prior)["managed_data_id"] ==
                c[RECORD]["old_id"], "corrupt preserved receipt")
        return prior
    return raw


def run_from_receipt(aws,path,proof_dir,full_audit,history_audit):
    # Coordinate with the existing receipt writer and preserve every byte of the
    # original locally, including its prior component and cleanup rotation records.
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        c = read_receipt(path)
        raw = path.read_bytes()
        require(json.loads(raw) == c,"receipt changed while opening")
        prior = prior_receipt(c,raw)
        record = recover(aws,c,sha(prior),proof_dir,full_audit,history_audit)
        require(path.read_bytes() == raw,"local receipt changed before binding")
        if c.get(RECORD) != record or c["managed_data_id"] != record["new_id"]:
            c.update(managed_data_id=record["new_id"],managed_data_repair=record,post_probe_prior_receipt_json=prior.decode())
            write_receipt(path,c)
    return record["new_id"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--receipt",type=Path,required=True)
    parser.add_argument("--proof-dir",type=Path,required=True)
    parser.add_argument("--profile",required=True)
    args = parser.parse_args()
    from post_probe_evidence import verify_after_probe, verify_history
    os.umask(0o077)
    aws = boto3.Session(profile_name=args.profile,region_name=guard.REGION)
    print(run_from_receipt(aws,args.receipt,args.proof_dir,verify_after_probe,verify_history), flush=True)


if __name__ == "__main__":
    main()
