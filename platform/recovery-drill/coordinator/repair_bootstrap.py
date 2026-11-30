"""Replace one rejected bootstrap or managed-data generation in an armed campaign."""
import argparse
import fcntl
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import time
from zipfile import ZipFile

import boto3
from botocore.exceptions import ClientError

import cleanup as guard

ROOT = Path(__file__).resolve().parents[1]
PINS = {
    "bootstrap": ("bootstrap/transport.yaml",
        "dc4fdbd9423d4ca97d9a57351152f4befcc67c1c4f0c3a6b53b3153496e8b508",
        "23b15ba609fa94b23f4ea1e45c6ec2763aacf4affcd6cf402884f7ff2297ade9"),
    "managed_data": ("managed-data/stack.yaml",
        "d412da607254df134b9f07bbcf2af7a096a210b3870980fa37b3830ad3b54195",
        "002835519f73fc9d458468e4d89545b66617c6eaef7c87b438b97886873581be"),
}
require = guard.require


def digest(data):
    return hashlib.sha256(data).hexdigest()


def pages(client, operation, key, **args):
    return [obj for page in client.get_paginator(operation).paginate(**args) for obj in page[key]]


def events(cf, sid):
    rows = pages(cf, "describe_stack_events", "StackEvents", StackName=sid)
    require(rows and all(r["StackId"] == sid for r in rows), "missing or foreign stack events")
    return rows


def rejected_events(rows, sid, component):
    """Only the observed SSM pattern or EMR queue constraint may authorize retirement."""
    root = [r for r in rows if r["ResourceType"] == "AWS::CloudFormation::Stack" and r.get("PhysicalResourceId") == sid]
    statuses = {r["ResourceStatus"] for r in root}
    require("CREATE_IN_PROGRESS" in statuses and statuses & {"ROLLBACK_COMPLETE","ROLLBACK_FAILED"} and
            not any(s.startswith(("UPDATE","IMPORT")) or s == "CREATE_COMPLETE" for s in statuses) and
            not any(r["ResourceStatus"] == "DELETE_SKIPPED" for r in rows), "not a rejected initial generation")
    logical = "BootstrapDocument" if component == "bootstrap" else "Application"
    require(all(r["LogicalResourceId"] == logical or "cancel" in r.get("ResourceStatusReason","").lower()
                for r in rows if r["ResourceStatus"] == "CREATE_FAILED" and r["ResourceType"] != "AWS::CloudFormation::Stack"),
            "another child failed independently")
    for r in rows:
        if r["LogicalResourceId"] != logical or r["ResourceStatus"] != "CREATE_FAILED":
            continue
        reason = r.get("ResourceStatusReason", "")
        msg = reason.lower()
        match = ("1024" in msg and ("repeat" in msg or "repetition" in msg)) if component == "bootstrap" else (
            "queue" in msg and "15" in msg and ("timeout" in msg or "time" in msg))
        if component == "managed_data":
            match = match and "1440" in msg
        if match:
            return {"event_id":r["EventId"], "logical_id":logical, "reason":reason}
    raise RuntimeError("original provider validation failure not found")


def inventory(cf, stack, component):
    source, _, reviewed = PINS[component]
    body = (ROOT/source).read_bytes()
    require(digest(body) == reviewed, "unreviewed replacement template")
    # The hash fixes the YAML grammar here. Extract logical IDs/types only from Resources.
    resources = body.decode().split("\nResources:\n",1)[1].split("\nOutputs:\n",1)[0]
    allowed = dict(re.findall(r"^  (\w+):\n    Type: ([\w:]+)$",resources,re.MULTILINE))
    rows = guard.stack_resources(cf, stack["StackId"])
    require(len({r["LogicalResourceId"] for r in rows}) == len(rows) and
            all(allowed.get(r["LogicalResourceId"]) == r["ResourceType"] and
                (r["ResourceStatus"] == "DELETE_COMPLETE" or
                 (not r.get("PhysicalResourceId") and r["ResourceStatus"] == "CREATE_FAILED")) for r in rows),
            "unknown, retained or nonterminal rollback resource")
    require(stack.get("DeletionMode") != "FORCE_DELETE_STACK", "force-deleted stack cannot be repaired")


def original(cf, stack, sha):
    body = cf.get_template(StackName=stack["StackId"], TemplateStage="Original")["TemplateBody"]
    require(isinstance(body,str) and digest(body.encode()) == sha, "original template SHA mismatch")


def verify_record(c, row, component, record):
    _, old_sha, new_sha = PINS[component]
    arn = record["old_id"]
    prefix = f"arn:aws:cloudformation:{guard.REGION}:{c['account']}:stack/drill-{guard.COMPONENTS[component][0]}-{c['session']}/"
    require(re.fullmatch(re.escape(prefix)+guard.UUID, arn) and record["old_sha"] == old_sha and
            record["new_sha"] == new_sha and record["foundation_id"] == row["foundation_id"] and
            record["token"] == token(arn,new_sha), "repair journal identity mismatch")
    phase = record["phase"]
    require(phase in ("retiring","dispatch","bound"), "invalid repair phase")
    if phase != "retiring":
        require(record.get("delete_event") and record["failure"]["event_id"], "missing old generation deletion receipt")
    bound = phase == "bound"
    require(row.get(component+"_template_sha256") == (new_sha if bound else old_sha) and
            row.get(component+"_id") == (record.get("new_id") if bound else arn) and
            (not bound or (row[component+"_id"] and row[component+"_id"] != arn)), "repair binding mismatch")


def token(old, new_sha):
    return "repair-"+digest((old+"/"+new_sha).encode())


def verify_replacement(cf, c, row, component, stack, record, *, wait_seconds=0):
    sid = guard.verify_stack(c,component,stack)
    require(sid != record["old_id"], "old generation reused")
    guard.validate_parameters(c,row,component,stack)
    until = time.monotonic()+wait_seconds
    while True:
        roots = [r for r in pages(cf,"describe_stack_events","StackEvents",StackName=sid)
                 if r["StackId"] == sid and r["ResourceType"] == "AWS::CloudFormation::Stack" and
                 r.get("PhysicalResourceId") == sid and r["ResourceStatus"] == "CREATE_IN_PROGRESS"]
        if roots:
            require(all(r.get("ClientRequestToken") == record["token"] for r in roots), "replacement create token mismatch")
            break
        require(time.monotonic() < until, "replacement create event unavailable")
        time.sleep(3)
    return sid


def finish_binding(record, sid):
    return dict(record, phase="bound", new_id=sid)


def cleanup_resolve(cf, c, journal, row, component):
    """After cleaning claims the record, it is the only writer allowed to adopt a dispatch."""
    record = row[component+"_repair"]
    verify_record(c,row,component,record)
    if record["phase"] != "dispatch":
        return guard.resolve(cf,c,journal,row,component)
    old = guard.describe(cf,record["old_id"])
    require(old and old["StackStatus"] == "DELETE_COMPLETE", "old generation is not deleted")
    guard.verify_stack(c,component,old,record["old_id"])
    history = events(cf,old["StackId"])
    require(rejected_events(history,old["StackId"],component) == record["failure"] and
            deletion_event(history,old["StackId"]) == record["delete_event"], "stale old generation receipt")
    inventory(cf,old,component)
    # The armed writer may have been preempted just before CreateStack reached AWS.
    # A missing name in this phase can never establish completion.
    new = guard.describe(cf,old["StackName"])
    require(new, "unresolved replacement dispatch; reconcile the recorded CreateStack token")
    sid = verify_replacement(cf,c,row,component,new,record)
    require(guard.fields(old["Parameters"],"ParameterKey","ParameterValue") ==
            guard.fields(new["Parameters"],"ParameterKey","ParameterValue"), "replacement parameters changed")
    if component == "bootstrap":
        original(cf,new,record["new_sha"])
    bound = finish_binding(record,sid)
    updated = journal.update("SET #r=:bound, #id=:new, #sha=:newsha",
        "#s=:clean AND #r=:prev AND #id=:old AND #sha=:oldsha",
        {"#r":component+"_repair", "#id":component+"_id", "#sha":component+"_template_sha256"},
        {":clean":"cleaning",":prev":record,":old":record["old_id"],":oldsha":record["old_sha"],
         ":bound":bound,":new":sid,":newsha":record["new_sha"]})
    row.update(updated)
    return new


def deletion_event(rows, sid):
    found = [r["EventId"] for r in rows if r["ResourceType"] == "AWS::CloudFormation::Stack" and
             r.get("PhysicalResourceId") == sid and r["ResourceStatus"] == "DELETE_COMPLETE"]
    require(len(found) == 1, "missing exact terminal deletion event")
    return found[0]


def retired_data(cf,c,row,stack):
    """A rejected original generates no logical workload teardown object."""
    if (not stack or row.get("managed_data_template_sha256") != PINS["managed_data"][1] or
            stack["StackId"] != row.get("managed_data_id")):
        return False
    require(not row.get("application_intent") and not row.get("runner_provisioned"),
            "a rejected generation cannot have installed workloads")
    rows = events(cf,stack["StackId"])
    rejected_events(rows,stack["StackId"],"managed_data")
    inventory(cf,stack,"managed_data")
    return True


def check_unused(s3,c):
    root = "runs/"+c["session"]+"/"
    # Read versions and delete markers so an erased submission cannot count as no activity.
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=c["bucket"],
            ExpectedBucketOwner=c["account"],Prefix=root):
        for item in page.get("Versions",[])+page.get("DeleteMarkers",[]):
            require(not item["Key"].startswith(tuple(root+prefix+"/" for prefix in
                ("application","managed-data","workload","runtime","experiment","bootstrap"))),
                "prior runner provisioning, workload or data evidence exists")


def absent(call, codes, **kwargs):
    try:
        call(**kwargs)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in codes:
            return
        raise
    raise RuntimeError("rejected generation still has a provider resource: "+call.__name__)


def no_services(aws,c,component,params,history):
    session,account = c["session"],c["account"]
    runner = params.get("RunnerRoleName") or params["RunnerRoleArn"].rsplit("/",1)[1]
    iam = aws.client("iam")
    require(iam.get_role(RoleName=runner)["Role"]["Arn"] == f"arn:aws:iam::{account}:role/{runner}", "runner role missing")
    prefix = "drill-bootstrap-" if component == "bootstrap" else "managed-data-"
    absent(iam.get_role_policy,{"NoSuchEntity"},RoleName=runner,PolicyName=prefix+session)
    if component == "bootstrap":
        name = "drill-bootstrap-"+session
        docs = pages(aws.client("ssm"),"list_documents","DocumentIdentifiers",
                     Filters=[{"Key":"Name","Values":[name]},{"Key":"Owner","Values":["Self"]}])
        require(all(d["Name"] != name for d in docs),"bootstrap document still exists")
        return
    name = "rd-"+session
    clusters = pages(aws.client("kafka"),"list_clusters_v2","ClusterInfoList",ClusterNameFilter=name)
    require(all(obj["ClusterName"] != name for obj in clusters),"MSK cluster or its topics remain")
    apps = pages(aws.client("emr-serverless"),"list_applications","applications")
    require(all(app["name"] != name or app["state"] == "TERMINATED" for app in apps),"EMR application remains")
    cursor = {}
    while True:
        result = aws.client("athena").list_work_groups(**cursor)
        require(all(obj["Name"] != name for obj in result["WorkGroups"]), "Athena workgroup remains")
        if not result.get("NextToken"):
            break
        cursor = {"NextToken":result["NextToken"]}
    bucket = f"rd-{account}-{session}-{guard.REGION}"
    absent(aws.client("s3").head_bucket,{"404","NoSuchBucket"},Bucket=bucket,ExpectedBucketOwner=account)
    for suffix in ("sweep","query"):
        absent(aws.client("lambda").get_function,{"ResourceNotFoundException"},
               FunctionName=f"drill-managed-data-{session}-{suffix}")
    for lane in ("baseline","candidate"):
        absent(aws.client("glue").get_database,{"EntityNotFoundException"},CatalogId=account,
               Name=f"rd_{session.replace('-','_')}_{lane}")
    for resource_type, phys in {(r["ResourceType"],r["PhysicalResourceId"]) for r in history if r.get("PhysicalResourceId")}:
        if resource_type == "AWS::IAM::Role":
            absent(iam.get_role,{"NoSuchEntity"},RoleName=phys)
        elif resource_type == "AWS::EC2::SecurityGroup":
            require(re.fullmatch(r"sg-[0-9a-f]+",phys),"invalid old security group ID")
            absent(aws.client("ec2").describe_security_groups,{"InvalidGroup.NotFound"},GroupIds=[phys])
        elif resource_type == "AWS::MSK::Cluster":
            absent(aws.client("kafka").describe_cluster_v2,{"NotFoundException"},ClusterArn=phys)
        elif resource_type == "AWS::EMRServerless::Application":
            try:
                app = aws.client("emr-serverless").get_application(applicationId=phys)["application"]
            except ClientError as exc:
                if exc.response["Error"]["Code"] != "ResourceNotFoundException":
                    raise
            else:
                require(app["id"] == phys and app["state"] == "TERMINATED","old EMR application remains")


def safe_row(c,row):
    guard.verify_row(c,row)
    require(row["state"] == "armed" and row.get("run_id") == c["run_id"] and row.get("foundation_id") == c["stack_id"]
            and row.get("children_admitted") is True and row.get("bundle_version") == c["bundle_version"] and
            row.get("prior_bundle_version") not in (None, "", "null",c["bundle_version"]) and
            not any(k in row for k in ("application_intent","runner_provisioned")),
            "campaign is not armed and unused under the rotated source")


def bundle_proof(aws,c,row):
    from control import verify_cloud_timer
    verify_cloud_timer(c,aws)
    loc = dict(Bucket=c["bucket"],ExpectedBucketOwner=c["account"],Key="control/cleanup.zip",VersionId=c["bundle_version"])
    obj = aws.client("s3").get_object(**loc)
    require(obj["VersionId"] == loc["VersionId"] and 0 < obj["ContentLength"] <= 8*1024*1024, "invalid cleanup source")
    with obj["Body"] as stream:
        data = stream.read(obj["ContentLength"]+1)
    require(len(data) == obj["ContentLength"] and digest(data) == row["bundle_sha256"], "cleanup source hash differs")
    with ZipFile(io.BytesIO(data)) as z:
        for rel in ("coordinator/cleanup.py","coordinator/repair_bootstrap.py",*(p[0] for p in PINS.values())):
            path = "platform/recovery-drill/"+rel
            require(z.namelist().count(path) == 1 and z.read(path) == (ROOT/rel).read_bytes(),
                    "rotated cleanup source lacks reviewed "+rel)
    name = "drill-cleanup-"+c["session"]
    bid = row.get("scheduler_smoke","")
    require(re.fullmatch(re.escape(name)+":"+guard.UUID,bid), "missing rerun of scheduled delivery probe")
    build, = aws.client("codebuild").batch_get_builds(ids=[bid])["builds"]
    require(build["id"] == bid and build["projectName"] == name and build["sourceVersion"] == c["bundle_version"] and
            build["source"]["location"] == c["bucket"]+"/control/cleanup.zip" and build["buildStatus"] == "SUCCEEDED",
            "scheduler proof is from another bundle")


def change(table,c,row,component,prior,record,*,new_id=None):
    old = record["old_id"]
    names = {"#state":"state","#account":"account","#r":component+"_repair","#id":component+"_id",
             "#sha":component+"_template_sha256","#intent":component+"_intent"}
    values = {":armed":"armed",":account":c["account"],":approval":c["approval"],":run":c["run_id"],
              ":start":c["start"],":fid":c["stack_id"],":ver":c["bundle_version"],":priorver":row["prior_bundle_version"],
              ":smoke":row["scheduler_smoke"],":zip":row["bundle_sha256"],":yes":True,":old":old,
              ":oldsha":record["old_sha"],":rec":record}
    condition = ("#state=:armed AND #account=:account AND approval=:approval AND run_id=:run AND "
                 "start_epoch=:start AND foundation_id=:fid AND bundle_version=:ver AND prior_bundle_version=:priorver "
                 "AND bundle_sha256=:zip AND scheduler_smoke=:smoke AND children_admitted=:yes AND #intent=:yes "
                 "AND attribute_not_exists(application_intent) AND attribute_not_exists(runner_provisioned) "
                 "AND #id=:old AND #sha=:oldsha")
    if prior is None:
        condition += " AND attribute_not_exists(#r)"
    else:
        values[":prev"] = prior
        condition += " AND #r=:prev"
    update = "SET #r=:rec"
    if new_id:
        update += ", #id=:new, #sha=:newsha"
        values.update({":new":new_id,":newsha":record["new_sha"]})
    response = table.update_item(Key={"session_id":c["session"]},UpdateExpression=update,ConditionExpression=condition,
                                 ExpressionAttributeNames=names,ExpressionAttributeValues=values,ReturnValues="ALL_NEW")
    return response["Attributes"]


def check_parent(cf,c,row,component,old):
    foundation = guard.describe(cf,c["stack_id"])
    require(foundation and foundation["StackStatus"] == "CREATE_COMPLETE", "foundation not ready")
    guard.verify_stack(c,"foundation",foundation,c["stack_id"])
    out = guard.fields(foundation["Outputs"],"OutputKey","OutputValue")
    params = guard.fields(old["Parameters"],"ParameterKey","ParameterValue")
    expected = dict(SessionId=c["session"],ApprovalId=c["approval"],ExpectedAccountId=c["account"])
    if component == "bootstrap":
        expected.update(CoordinatorBucket=c["bucket"],RunnerInstanceId=out["RunnerInstanceId"],RunnerRoleName=out["RunnerRoleName"])
        require(guard.physical(cf,c["stack_id"],"RunnerInstance","AWS::EC2::Instance") == expected["RunnerInstanceId"] and
                guard.physical(cf,c["stack_id"],"RunnerRole","AWS::IAM::Role") == expected["RunnerRoleName"], "foreign runner")
    else:
        expected.update({k:out[k] for k in ("FoundationStackId","VpcId","WorkloadSubnetAId","WorkloadSubnetBId","MskSubnetCId",
                                             "RunnerSecurityGroupId","RunnerRoleArn","KmsKeyArn")})
        expected.update(RunId=c["run_id"])
        require(expected["FoundationStackId"] == c["stack_id"], "foreign data foundation")
    require(params == expected, "old template parameters differ from verified foundation")
    return params


def creation(c,component,old,record):
    source = (ROOT/PINS[component][0]).read_text()
    require(digest(source.encode()) == record["new_sha"], "replacement source changed")
    request = dict(StackName=old["StackName"],TemplateBody=source,
        Parameters=[{"ParameterKey":k,"ParameterValue":v} for k,v in guard.fields(old["Parameters"],"ParameterKey","ParameterValue").items()],
        Tags=[dict(Key=k,Value=v) for k,v in dict(Project=guard.PROJECT,Component=guard.COMPONENTS[component][1],
            Session=c["session"],Approval=c["approval"],SessionStartedEpoch=str(c["start"])).items()],
        Capabilities=["CAPABILITY_NAMED_IAM" if component == "bootstrap" else "CAPABILITY_IAM"],
        OnFailure="ROLLBACK",ClientRequestToken=record["token"])
    if component == "managed_data":
        request["StackPolicyBody"] = json.dumps({"Statement":[{"Effect":"Deny","Action":"Update:*","Principal":"*","Resource":"*"}]})
    return request


def run(aws,c,component,old_id,old_sha,new_sha):
    from control import verify_cloud_timer
    from budget import deadlines
    c = dict(c,start=c["start_epoch"])
    require(PINS[component][1:] == (old_sha,new_sha), "unapproved generation hash pair")
    require(aws.client("sts").get_caller_identity()["Account"] == c["account"],"wrong AWS account")
    cf = aws.client("cloudformation")
    table = aws.resource("dynamodb").Table("drill-control-"+c["session"])
    def read():
        row = table.get_item(Key={"session_id":c["session"]},ConsistentRead=True)["Item"]
        safe_row(c,row)
        require(c["start"] <= time.time() < deadlines(c["start"])[0], "campaign work cutoff reached")
        return row
    row = read()
    bundle_proof(aws,c,row)
    record_key = component+"_repair"
    record = row.get(record_key)
    if record:
        verify_record(c,row,component,record)
        require(record["old_id"] == old_id, "repair already used for another generation")
    else:
        require(row.get(component+"_id") == old_id and row.get(component+"_template_sha256") == old_sha and
                row.get(component+"_intent") is True and c.get(component+"_id") == old_id,
                "old generation not bound by receipt and registry")
    old = guard.describe(cf,old_id)
    require(old, "missing original stack")
    guard.verify_stack(c,component,old,old_id)
    original(cf,old,old_sha)
    params = check_parent(cf,c,row,component,old)
    deadline = time.monotonic()+600
    if record and old["StackStatus"] == "DELETE_IN_PROGRESS":
        old = guard.wait_stack(cf,c,component,old,deadline)
    require(old["StackStatus"] in ("ROLLBACK_COMPLETE","DELETE_COMPLETE"),
            "requires terminal rollback or verified external deletion")
    past = events(cf,old_id)
    failure = rejected_events(past,old_id,component)
    inventory(cf,old,component)
    if record:
        require(record["failure"] == failure,"original failure event changed")
    if not record or record["phase"] == "retiring":
        # A previous repair never submitted a create while still in this phase.
        current = guard.describe(cf,old["StackName"])
        require(current is None or current["StackId"] == old_id, "another generation occupies the stack name")
        check_unused(aws.client("s3"),c)
        no_services(aws,c,component,params,past)
        if not record:
            record = dict(phase="retiring",old_id=old_id,old_sha=old_sha,new_sha=new_sha,foundation_id=c["stack_id"],
                          failure=failure,token=token(old_id,new_sha))
            row = change(table,c,row,component,None,record)
        if old["StackStatus"] == "ROLLBACK_COMPLETE":
            read()
            cf.delete_stack(StackName=old_id,ClientRequestToken="retire-"+digest(old_id.encode()))
            old = guard.describe(cf,old_id)
            require(old is not None,"lost historical stack")
            old = guard.wait_stack(cf,c,component,old,deadline)
        require(old["StackStatus"] == "DELETE_COMPLETE","prior deletion not terminal")
        inventory(cf,old,component)
        end = deletion_event(events(cf,old_id),old_id)
        require(guard.describe(cf,old["StackName"]) is None,"old name still occupied")
        # The durable dispatch transition is the final admission fence. A concurrent
        # cleanup must join by token, or preserve an unresolved intent.
        request = creation(c,component,old,record)
        verify_cloud_timer(c,aws)
        row = read()
        dispatch = dict(record,phase="dispatch",delete_event=end)
        row = change(table,c,row,component,record,dispatch)
        record = dispatch
        # Fence again after journaling. Only this successful CAS writer can send
        # CreateStack. A retry in dispatch searches by token and never resubmits.
        live = table.get_item(Key={"session_id":c["session"]},ConsistentRead=True)["Item"]
        if live["state"] == "cleaning" and live.get(record_key) == record:
            retiring = dict(record,phase="retiring")
            guard.Journal(table,c).update("SET #r=:ret", "#s=:clean AND #r=:dis AND #id=:old",
                {"#r":record_key,"#id":component+"_id"},
                {":clean":"cleaning",":ret":retiring,":dis":record,":old":old_id})
            raise RuntimeError("cleanup claimed the session before replacement dispatch")
        safe_row(c,live)
        require(live.get(record_key) == record and time.time() < deadlines(c["start"])[0], "dispatch admission changed")
        sid = cf.create_stack(**request)["StackId"]
        lookup = sid
    else:
        require(record["delete_event"] == deletion_event(past,old_id),"wrong original deletion receipt")
        lookup = old["StackName"]
    until = time.monotonic()+60
    new = guard.describe(cf,lookup)
    while new is None and time.monotonic() < until:
        time.sleep(3)
        new = guard.describe(cf,lookup)
    require(new is not None,"unresolved replacement dispatch; retry to adopt its exact creation token")
    # Visibility of the root event can lag DescribeStacks briefly after CreateStack.
    sid = verify_replacement(cf,c,row,component,new,record,wait_seconds=30)
    original(cf,new,new_sha)
    require(guard.fields(new["Parameters"],"ParameterKey","ParameterValue") == params, "replacement parameters differ")
    if record["phase"] == "dispatch":
        bound = finish_binding(record,sid)
        row = change(table,c,read(),component,record,bound,new_id=sid)
        record = bound
    require(record["new_id"] == sid,"another replacement already bound")
    return record


def main():
    from campaign import read_receipt, write_receipt
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--component",choices=tuple(PINS),required=True)
    p.add_argument("--receipt",type=Path,required=True)
    p.add_argument("--profile",required=True)
    p.add_argument("--failed-stack-id",required=True)
    p.add_argument("--old-template-sha256",required=True)
    p.add_argument("--new-template-sha256",required=True)
    a = p.parse_args()
    os.umask(0o077)
    c = read_receipt(a.receipt)
    aws = boto3.Session(profile_name=a.profile,region_name=guard.REGION)
    record = run(aws,c,a.component,a.failed_stack_id,a.old_template_sha256,a.new_template_sha256)
    with a.receipt.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        current = read_receipt(a.receipt)
        require(all(current[k] == c[k] for k in ("account","session","approval","start_epoch","stack_id","bundle_version")) and
                current[a.component+"_id"] in (record["old_id"],record["new_id"]), "local campaign receipt changed")
        current.update({a.component+"_id":record["new_id"],a.component+"_repair":record})
        write_receipt(a.receipt,current)
    print(json.dumps(record,sort_keys=True))
    aws.client("cloudformation").get_waiter("stack_create_complete").wait(StackName=record["new_id"],
        WaiterConfig={"Delay":15,"MaxAttempts":240})


if __name__ == "__main__":
    sys.path.insert(0,str(ROOT))
    main()
