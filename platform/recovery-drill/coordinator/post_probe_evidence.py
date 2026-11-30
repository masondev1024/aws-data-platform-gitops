"""Read-only evidence for the one approved install/probe repair. Accepts native DynamoDB rows."""
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile
from datetime import datetime, timezone

import yaml

import cleanup as guard
import repair_bootstrap as repair

require = guard.require
REGION = guard.REGION
# The operator's approved two-command roster, including their S3 versions and content digests.
ROSTER_SHA = "5f5715ef3f537fdea0b9d5647ea22d4ac3809a987c28240e3d130817d1ad3d0d"
MANIFEST_SHA = "eeb6c17ae8db9549504938f35c00379b8259b8f2ec23f70bd85e01a63081212f"
INSTALLED = ("account","session","approval","bucket","stack_id","start_epoch","usdkrw","run_id","checkout_sha256")
MAX_BUNDLE = 32 * 1024 * 1024


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def seal(obj, key):
    return {**obj, key:sha(json.dumps(obj,sort_keys=True,separators=(",",":")).encode())}


def private_json(root, relative, pin=None):
    path = root / relative
    for directory in (root, path.parent):
        st = directory.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == os.getuid() and st.st_mode & 0o077 == 0,
                "expected private proof directory")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),"rb") as stream:
        st = os.fstat(stream.fileno())
        require(stat.S_ISREG(st.st_mode) and st.st_uid == os.getuid() and st.st_mode & 0o077 == 0
                and 0 < st.st_size <= 65536,"invalid proof file")
        raw = stream.read(65537)
    require(len(raw) == st.st_size and (pin is None or sha(raw)==pin),"operator proof digest differs")
    return json.loads(raw)


def rows(client, method, key, **params):
    # Both pageable SSM history APIs and Get*/List* APIs with optional empty lists.
    for page in client.get_paginator(method).paginate(**params):
        yield from page.get(key, [])


def source_bundle(raw, installed):
    # Inspect the version fetched from S3 without extracting or executing its contents.
    with tarfile.open(fileobj=io.BytesIO(raw),mode="r:gz") as archive:
        entries = archive.getmembers()
        names = {m.name for m in entries}
        require(len(entries) == len(names) and sum(m.size for m in entries) <= 160*1024*1024,
                "unexpected archive members")
        require({n for n in names if not n.startswith("tree/")} == {"head","index","objects.pack","contract.json"},
                "unexpected archive layout")
        def content(name):
            member = archive.getmember(name)
            require(member.isfile(),"expected regular archive member")
            return archive.extractfile(member).read()
        require(json.loads(content("contract.json")) == installed,"installed bundle contract differs")
        head = content("head")
        require(re.fullmatch(b"[0-9a-f]{40}",head),"bad installed Git head")
        checksum = hashlib.sha256(head)
        for member in sorted((m for m in entries if m.name.startswith("tree/")),key=lambda m:m.name.encode()):
            path = member.name[5:]
            parts = PurePosixPath(path)
            require(str(parts)==path and not parts.is_absolute() and not {"..",".git"} & set(parts.parts)
                    and (member.isfile() or member.issym()),"unsafe bundle member")
            if member.issym():
                value = b"link:"+member.linkname.encode()
            else:
                value = (b"x" if member.mode & 0o111 else b"-")+hashlib.sha256(content(member.name)).digest()
            checksum.update(path.encode()+b"\0"+value+b"\0")
        require(checksum.hexdigest()==installed["checkout_sha256"],"installed source tree hash mismatch")
        return content("tree/platform/recovery-drill/bootstrap/transport.yaml")


def objects(s3,c,row,manifest,roster,installed):
    loc = dict(Bucket=c["bucket"],ExpectedBucketOwner=c["account"])
    require(s3.get_bucket_versioning(**loc).get("Status")=="Enabled","unversioned control bucket")
    expected = {(v["key"],v["version"]):v for v in manifest}
    zipkey = "control/cleanup.zip"
    active = row["bundle_version"]
    require(active == c["bundle_version"] and len(expected)==len(manifest)==4 and
            expected[(zipkey,active)]["sha256"]==row["bundle_sha256"] and
            expected[(zipkey,row["prior_bundle_version"])]["sha256"]==row["prior_bundle_sha256"],
            "wrong cleanup generations")
    seen = set()
    for page in s3.get_paginator("list_object_versions").paginate(**loc):
        require(not page.get("DeleteMarkers"),"control bucket contains a delete marker")
        for v in page.get("Versions",[]):
            key = (v["Key"],v["VersionId"])
            require(key in expected and key not in seen and v["Size"]==expected[key]["bytes"] and
                    v["IsLatest"] is (key != (zipkey,row["prior_bundle_version"])),
                    "unexpected object, version, size or current version")
            seen.add(key)
    require(seen==expected.keys(),"missing expected control versions")
    template = None
    for kind in ("bundle","request"):
        entry = roster[kind]
        suf = "tgz" if kind=="bundle" else "json"
        path = f"runs/{c['session']}/bootstrap/{kind}/{entry['sha256']}.{suf}"
        spec = expected[(path,entry["object_version"])]
        require(entry["key"]==path and spec["sha256"]==entry["sha256"] and spec["bytes"]<=MAX_BUNDLE,
                "unbound bootstrap object")
        response = s3.get_object(**loc,Key=path,VersionId=entry["object_version"])
        with response["Body"] as body:
            raw = body.read(spec["bytes"]+1)
        require(response["VersionId"]==entry["object_version"] and response["ServerSideEncryption"]=="AES256"
                and len(raw)==response["ContentLength"]==spec["bytes"]
                and sha(raw)==entry["sha256"],"immutable bootstrap object bytes differ")
        if kind=="bundle":
            template = source_bundle(raw,installed)
        else:
            require(json.loads(raw)==dict(action="probe",options={},**{k:installed[k] for k in
                    ("approval","checkout_sha256","run_id","session","stack_id")}),"unapproved probe payload")
    return template


def foundation_doc(aws,c,row,template,node):
    cf,ssm = aws.client("cloudformation"),aws.client("ssm")
    f = guard.describe(cf,c["stack_id"])
    guard.verify_stack(c,"foundation",f,c["stack_id"])
    out = guard.fields(f["Outputs"],"OutputKey","OutputValue")
    key_id = guard.physical(cf,f["StackId"],"FoundationKey","AWS::KMS::Key")
    key_arn = f"arn:aws:kms:{REGION}:{c['account']}:key/{key_id}"
    require(out["KmsKeyArn"] == key_arn, "foreign foundation encryption key")
    key = aws.client("kms").describe_key(KeyId=key_arn)["KeyMetadata"]
    require(key["Arn"] == key_arn and key["KeyState"] == "Enabled", "foundation key unavailable")
    require(f["StackStatus"]=="CREATE_COMPLETE" and out["RunnerInstanceId"]==node and
            out["FoundationStackId"]==f["StackId"] and out["SessionId"]==c["session"]
            and out["ApprovalId"]==c["approval"] and out["ExpectedAccountId"]==c["account"]
            and guard.physical(cf,f["StackId"],"RunnerInstance","AWS::EC2::Instance")==node,
            "foreign foundation runner")
    boot = guard.describe(cf,c["bootstrap_id"])
    guard.verify_stack(c,"bootstrap",boot,c["bootstrap_id"])
    params = dict(SessionId=c["session"],ApprovalId=c["approval"],ExpectedAccountId=c["account"],
        CoordinatorBucket=c["bucket"],RunnerInstanceId=node,RunnerRoleName=out["RunnerRoleName"])
    require(boot["StackStatus"]=="CREATE_COMPLETE" and guard.fields(boot["Parameters"],"ParameterKey","ParameterValue")==params
            and sha(template)==row["bootstrap_template_sha256"],"bootstrap stack parameters or source differ")
    repair.original(cf,boot,sha(template))
    name = "drill-bootstrap-"+c["session"]
    require(guard.physical(cf,boot["StackId"],"BootstrapDocument","AWS::SSM::Document")==name,"unbound SSM document")
    meta = ssm.describe_document(Name=name,DocumentVersion="1")["Document"]
    require(meta["Name"]==name and meta["Owner"]==c["account"] and meta["DocumentType"]=="Command"
            and meta["Status"]=="Active" and meta["LatestVersion"]==meta["DefaultVersion"]==meta["DocumentVersion"]=="1"
            and meta["HashType"]=="Sha256" and re.fullmatch("[0-9a-f]{64}",meta["Hash"]),"unexpected SSM document generation")
    expected = yaml.load(template,Loader=yaml.BaseLoader)["Resources"]["BootstrapDocument"]["Properties"]["Content"]
    script = expected["mainSteps"][0]["inputs"]["runCommand"]
    script[0] = re.sub(r"\$\{([A-Za-z]+)\}",lambda m:params[m[1]],script[0])
    doc = ssm.get_document(Name=name,DocumentVersion="1",DocumentFormat="JSON")
    require(doc["Name"]==name and doc["DocumentVersion"]=="1" and json.loads(doc["Content"])==expected,
            "document differs from installed reviewed template")
    return name,meta["Hash"]


def command_history(aws,c,node,roster,document,document_sha,source_sha):
    ssm = aws.client("ssm")
    since = datetime.fromtimestamp(c["start_epoch"],timezone.utc)
    filters = [dict(key="InvokedAfter",value=since.strftime("%Y-%m-%dT%H:%M:%SZ"))]
    by_id = {v["command_id"]:v for v in roster.values()}
    # InstanceId-filtered listing can reject a stopped/offline node. Regional history also
    # exposes queued or tag-targeted commands that have no invocation row yet.
    commands = {}
    for cmd in rows(ssm,"list_commands","Commands",Filters=filters):
        if not (node in cmd.get("InstanceIds",[]) or cmd.get("Targets") or cmd["DocumentName"]==document):
            continue
        cid = cmd["CommandId"]
        require(cid in by_id and cid not in commands,"additional or ambiguous runner command")
        commands[cid] = cmd
    require(commands.keys()==by_id.keys(),"approved SSM command history incomplete")
    invocations = [v for v in rows(ssm,"list_command_invocations","CommandInvocations",Filters=filters)
                   if v["InstanceId"]==node]
    require(len(invocations)==2 and {v["CommandId"] for v in invocations}==by_id.keys()
            and all(v["Status"]=="Success" for v in invocations),"unexpected runner invocations")
    for state in ("Active","History"):
        sessions = rows(ssm,"describe_sessions","Sessions",State=state,Filters=[dict(key="Target",value=node)])
        require(not any(s["Target"]==node for s in sessions),"runner has a Session Manager interaction")
    end_install = None
    for kind in ("bundle","request"):
        v = roster[kind]
        cmd = commands[v["command_id"]]
        params = {"Kind":[kind],"Version":[v["object_version"]],"Digest":[v["sha256"]]}
        require(cmd["DocumentName"]==v["document"]==document and cmd["DocumentVersion"]==v["version"]=="1"
                and cmd["InstanceIds"]==[node] and not cmd.get("Targets") and cmd["Parameters"]==params and
                cmd["MaxErrors"]=="0" and cmd["MaxConcurrency"]=="1" and cmd["TargetCount"]==cmd["CompletedCount"]==1
                and cmd["ErrorCount"]==cmd["DeliveryTimedOutCount"]==0 and cmd["TimeoutSeconds"]==60 and
                cmd["Status"]==cmd["StatusDetails"]=="Success","SSM dispatch parameters differ")
        inv = ssm.get_command_invocation(CommandId=v["command_id"],InstanceId=node)
        require(inv["CommandId"]==v["command_id"] and inv["InstanceId"]==node and inv["DocumentName"]==document
                and inv["DocumentVersion"]=="1" and inv["PluginName"]=="recovery"
                and inv["Status"]==inv["StatusDetails"]=="Success" and inv["ResponseCode"]==0,
                "command did not finish successfully on expected instance")
        output = json.loads(inv["StandardOutputContent"].strip().splitlines()[-1])
        proof = dict(runner_id=node,checkout_sha256=source_sha)
        expected = dict(**proof,status="provisioned") if kind=="bundle" else dict(**proof,status="completed",action="probe")
        require(output==expected,"unexpected SSM execution receipt")
        started = datetime.fromisoformat(inv["ExecutionStartDateTime"].replace("Z","+00:00"))
        ended = datetime.fromisoformat(inv["ExecutionEndDateTime"].replace("Z","+00:00"))
        require(since<=cmd["RequestedDateTime"]<=started<=ended,"SSM timestamps outside campaign")
        if kind=="bundle":
            end_install = ended
        else:
            require(cmd["RequestedDateTime"]>=end_install,"probe overlapped or preceded installation")
    # ListCommands does not return the request's DocumentHash. Independently bind it via CloudTrail.
    seen = set()
    for item in rows(aws.client("cloudtrail"),"lookup_events","Events",StartTime=since,
                     LookupAttributes=[dict(AttributeKey="EventName",AttributeValue="SendCommand")]):
        event = json.loads(item["CloudTrailEvent"])
        req = event.get("requestParameters") or {}
        if node not in (req.get("instanceIds") or []) and req.get("documentName")!=document and not req.get("targets"):
            continue
        require(not event.get("errorCode"),"additional failed or ambiguous dispatch")
        cid = (event.get("responseElements") or {}).get("command",{}).get("commandId")
        require(cid in by_id and cid not in seen and event["eventSource"]=="ssm.amazonaws.com" and
                event["recipientAccountId"]==c["account"] and event["awsRegion"]==REGION and
                req["instanceIds"]==[node] and req["documentName"]==document and req["documentVersion"]=="1"
                and req["documentHashType"]=="Sha256" and req["documentHash"]==document_sha,
                "unverified CloudTrail dispatch or document hash")
        seen.add(cid)
    require(seen==by_id.keys(),"missing requested document-hash evidence")


def verify_history(aws,c,row,proof_dir):
    """Prove exactly the approved installation and probe, independent of the EC2 power state."""
    c = {**c,"start":c["start_epoch"]}
    guard.verify_row(c,row)
    guard.checked_journal(row)
    require(aws.region_name==REGION and aws.client("sts").get_caller_identity()["Account"]==c["account"]
            and row["state"]=="armed" and row["run_id"]==c["run_id"] and row["foundation_id"]==c["stack_id"]
            and row["bootstrap_id"]==c["bootstrap_id"] and "runner_dispatch" not in row,"foreign or dispatching campaign")
    root = Path(proof_dir)
    records = private_json(root,"bootstrap-audit.json",ROSTER_SHA)
    roster = {v["kind"]:v for v in records}
    manifest = private_json(root,"pre-workload-control-versions/manifest.json",MANIFEST_SHA)
    runner = private_json(root,"runner-contract.json")
    require(set(runner) == set(INSTALLED) | {"bootstrap_id","control_id","timer_id","bundle_version"}
            and all(runner[k]==c[k] for k in INSTALLED if k!="checkout_sha256")
            and all(k not in c or c[k]==runner[k] for k in ("control_id","timer_id"))
            and runner["bootstrap_id"]==c["bootstrap_id"] and runner["bundle_version"]==c["bundle_version"]
            and c.get("checkout_sha256",runner["checkout_sha256"])==runner["checkout_sha256"],
            "initial runner contract differs")
    installed = {k:runner[k] for k in INSTALLED}
    sources = []
    for filename,kind,action in [("provision.json","bundle","provision"),("runner-probe.json","request","probe")]:
        v = private_json(root,filename)
        require(v["status"]=="Success" and v["action"]==action and v["command_id"]==roster[kind]["command_id"]
                and v["checkout_sha256"]==installed["checkout_sha256"] and re.fullmatch(r"i-[a-f0-9]{17}",v["runner_id"]),
                "local command receipt differs")
        sources.append(v["runner_id"])
    require(sources[0]==sources[1],"install and probe targeted different instances")
    node = sources[0]
    template = objects(aws.client("s3"),c,row,manifest,roster,installed)
    name,doc_sha = foundation_doc(aws,c,row,template,node)
    command_history(aws,c,node,roster,name,doc_sha,installed["checkout_sha256"])
    return seal(dict(session_id=c["session"],run_id=c["run_id"],foundation_id=c["stack_id"],bootstrap_id=c["bootstrap_id"],
        runner_id=node,checkout_sha256=installed["checkout_sha256"],document_name=name,document_version="1",document_sha256=doc_sha,
        install_command_id=roster["bundle"]["command_id"],probe_command_id=roster["request"]["command_id"],
        bundle_version_id=roster["bundle"]["object_version"],probe_version_id=roster["request"]["object_version"],
        bundle_sha256=roster["bundle"]["sha256"],probe_sha256=roster["request"]["sha256"]), "history_sha256")


def app_absent(aws,c,vpc):
    name = "kyobo-"+c["session"]
    repair.absent(aws.client("eks").describe_cluster,{"ResourceNotFoundException"},name=name)
    for suffix in ("-mysql-primary","-mysql-reader"):
        repair.absent(aws.client("rds").describe_db_instances,{"DBInstanceNotFound"},DBInstanceIdentifier=name+suffix)
    repair.absent(aws.client("rds").describe_db_subnet_groups,{"DBSubnetGroupNotFoundFault"},DBSubnetGroupName=name+"-mysql")
    repair.absent(aws.client("ecr").describe_repositories,{"RepositoryNotFoundException"},
                  registryId=c["account"],repositoryNames=[name+"/data-pipeline-app"])
    for suffix in ("mysql-master-password","workload"):
        repair.absent(aws.client("secretsmanager").describe_secret,{"ResourceNotFoundException"},
                      SecretId=f"kyobo-live-lab/{c['session']}/{suffix}")
    alb = "rd-"+sha(c["stack_id"].encode())[:20]
    repair.absent(aws.client("elbv2").describe_load_balancers,{"LoadBalancerNotFound"},Names=[alb])
    iam = aws.client("iam")
    for suffix in ("aws-load-balancer-controller","argo-rollouts-cloudwatch"):
        arn = f"arn:aws:iam::{c['account']}:policy/{name}-{suffix}"
        repair.absent(iam.get_policy,{"NoSuchEntity"},PolicyArn=arn)
    for suffix in ("eks-cluster","node","aws-load-balancer-controller","rollouts-cw"):
        repair.absent(iam.get_role,{"NoSuchEntity"},RoleName=name+"-"+suffix)
    groups = rows(aws.client("ec2"),"describe_security_groups","SecurityGroups",Filters=[
        {"Name":"vpc-id","Values":[vpc]},
        {"Name":"group-name","Values":[name+s for s in ("-db","-db-fenced","-private-api")]}])
    require(not any(True for _ in groups),"application security group remains")
    waf = aws.client("wafv2")
    cursor = {}
    while True:
        page = waf.list_web_acls(Scope="REGIONAL",**cursor)
        require(all(v["Name"]!=name+"-web-acl" for v in page["WebACLs"]),"application web ACL remains")
        if not page.get("NextMarker"):
            break
        cursor = {"NextMarker":page["NextMarker"]}
    tagged = rows(aws.client("resourcegroupstaggingapi"),"get_resources","ResourceTagMappingList",TagFilters=[
        {"Key":"Project","Values":["kyobo-platform-live-lab"]},{"Key":"Session","Values":[c["session"]]}])
    require(not any(True for _ in tagged),"session application resources remain")


def verify_after_probe(aws,c,row,proof_dir):
    """Require an offline fenced runner and unused, terminal old generation immediately before replacement."""
    c = {**c,"start":c["start_epoch"]}
    fence = row["runner_fence"]
    require(fence["phase"]=="stopped" and "runner_dispatch" not in row
            and not any(k in row for k in ("runner_provisioned","application_intent")),
            "runner not exclusively stopped or application admitted")
    history = verify_history(aws,c,row,proof_dir)
    require(fence["instance_id"]==history["runner_id"] and fence["foundation_id"]==c["stack_id"]
            and all(fence[k]==history[k] for k in ("history_sha256","install_command_id","probe_command_id")),
            "stopped fence differs from install/probe history")
    root = fence["root_volume_id"]
    require(re.fullmatch(r"vol-[a-f0-9]{8,17}",root),"invalid pinned root volume")
    def stopped():
        res, = aws.client("ec2").describe_instances(InstanceIds=[history["runner_id"]])["Reservations"]
        host, = res["Instances"]
        disks = [m["Ebs"] for m in host["BlockDeviceMappings"] if m["DeviceName"]==host["RootDeviceName"]]
        require(res["OwnerId"]==c["account"] and host["InstanceId"]==history["runner_id"] and host["State"]["Name"]=="stopped"
                and len(disks)==1 and disks[0]["Status"]=="attached" and disks[0]["VolumeId"]==root,
                "runner must stay stopped on its pinned root volume")
    stopped()
    old_id = row["managed_data_id"]
    require(row["managed_data_intent"] is True and row["managed_data_template_sha256"]==repair.PINS["managed_data"][1]
            and c.get("managed_data_id",old_id)==old_id,"unbound original data generation")
    cf = aws.client("cloudformation")
    old = guard.describe(cf,old_id)
    guard.verify_stack(c,"managed_data",old,old_id)
    require(old["StackStatus"]=="DELETE_COMPLETE" and guard.describe(cf,old["StackName"]) is None,
            "old data generation not terminal or another generation already exists")
    repair.original(cf,old,row["managed_data_template_sha256"])
    events = repair.events(cf,old_id)
    repair.rejected_events(events,old_id,"managed_data")
    repair.deletion_event(events,old_id)
    repair.inventory(cf,old,"managed_data")
    params = repair.check_parent(cf,c,row,"managed_data",old)
    repair.no_services(aws,c,"managed_data",params,events)
    app_absent(aws,c,params["VpcId"])
    stopped()
    return seal({**history,"old_data_id":old_id,"root_volume_id":root},"evidence_sha256")
