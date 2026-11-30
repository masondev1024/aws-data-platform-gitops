"""Offline tests for the bootstrap privilege boundary and operator handoff."""
from contextlib import closing
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import actions
import bundle
import host
import transport

ID = "01234567-1234-5678-1234-0123456789ab"
NODE = "i-0123456789abcdef0"
SESSION = "drill-a"
ACCOUNT = "123456789012"
PREFIX = f"arn:aws:cloudformation:ap-northeast-2:{ACCOUNT}:stack/"
C = dict(account=ACCOUNT, session=SESSION, approval="SS0-20261124-test", bucket="private-control-test", run_id="run-a",
         stack_id=PREFIX+"drill-foundation-"+SESSION+"/"+ID, start_epoch=1, usdkrw=1600, checkout_sha256="a"*64)
OUT = {"RunnerInstanceId": NODE, "RunnerRoleName": "private-runner"}


def test_template_ownership_and_read_scope():
    prepared = transport.prepare(C, OUT)
    assert prepared["TemplateBody"] == (HERE / "transport.yaml").read_text()
    doc = yaml.load(prepared["TemplateBody"], Loader=yaml.BaseLoader)
    assert set(doc["Resources"]) == {"BootstrapRead", "BootstrapDocument"}
    statement, = doc["Resources"]["BootstrapRead"]["Properties"]["PolicyDocument"]["Statement"]
    assert statement == {"Effect":"Allow","Action":"s3:GetObjectVersion",
                         "Resource":"arn:aws:s3:::${CoordinatorBucket}/runs/${SessionId}/bootstrap/*",
                         "Condition":{"StringEquals":{"s3:ResourceAccount":"ExpectedAccountId"}}}
    meta = doc["Resources"]["BootstrapDocument"]["Properties"]["Content"]
    assert set(meta["parameters"]) == {"Kind", "Digest", "Version"}
    assert all(v["interpolationType"] == "ENV_VAR" for v in meta["parameters"].values())
    script, = meta["mainSteps"][0]["inputs"]["runCommand"]
    for token in ("--expected-bucket-owner", "--version-id", "sha256sum -c", "get-caller-identity", "latest/api/token"):
        assert token in script


@pytest.mark.parametrize("action,options", [
    ("app-apply", {}), ("app-apply", {"plan_sha256":"tag"}), ("runtime-check", {"image_digest":"latest"}),
    ("runtime-canary", {"image_digest":"sha256:" + "A"*64}), ("run-arm", {"arm":"candidate", "command":"ls"}),
    ("arm-status", {}), ("workload-compare", {"arm":"baseline"}), ("probe", {"DB_APP_PASSWORD":"secret"}),
    ("workload-probe", {"arm":"baseline","seconds":True}), ("workload-timeline", {"arm":"candidate","analysis_uid":"../other"}),
])
def test_action_rejects_invalid_input(action, options):
    with pytest.raises(ValueError):
        actions.request(C, action, **options)


def test_bound_argv_and_env():
    req = actions.request(C, "run-arm", arm="candidate")
    assert host.command(req) == [sys.executable, host.DRILL/"experiment/run_arm.py", "--contract", host.CONTRACT, "--arm", "candidate"]
    assert not any(k in host.environment() for k in ("AWS_ACCESS_KEY_ID","AWS_SESSION_TOKEN","ECR_IMAGE_DIGEST","DB_APP_PASSWORD"))
    assert host.environment()["KUBECONFIG"] == "/opt/recovery-drill/kubeconfig"
    for action in actions.RUNTIME:
        req = actions.request(C, action, image_digest="sha256:" + "a"*64)
        assert host.command(req)[2:] == [action[8:], "--contract", host.CONTRACT]
        with pytest.raises(ValueError):
            actions.check_request({**C, "run_id":"other"}, req)


def test_managed_data_generation_and_no_private_receipt_fields():
    db = {"foundation_id":{"S":C["stack_id"]}, "run_id":{"S":C["run_id"]}}
    assert transport.installed_contract({**C,"note":"omit"}, db) == C
    key = PREFIX + "drill-managed-data-" + SESSION + "/" + ID
    with pytest.raises(ValueError):
        transport.installed_contract({**C,"managed_data_id":key}, db)
    assert transport.installed_contract({**C,"managed_data_id":key}, {**db,"managed_data_id":{"S":key}})["managed_data_id"] == key


def test_pinned_upload_requires_private_versioned_bucket():
    s3 = Mock()
    s3.get_bucket_versioning.return_value = {"Status":"Enabled"}
    s3.get_public_access_block.return_value = {"PublicAccessBlockConfiguration":dict.fromkeys(
        ("BlockPublicAcls","IgnorePublicAcls","BlockPublicPolicy","RestrictPublicBuckets"), True)}
    s3.put_object.side_effect = lambda **kw: {"VersionId":"fixed-version","ChecksumSHA256":kw["ChecksumSHA256"]}
    payload = b'{"test":1}'
    sha = hashlib.sha256(payload).hexdigest()
    assert transport.upload(s3,C,"request",io.BytesIO(payload)) == {"Kind":["request"],"Digest":[sha],"Version":["fixed-version"]}
    params = s3.put_object.call_args.kwargs
    assert params["Key"] == f"runs/{SESSION}/bootstrap/request/{sha}.json" and params["ExpectedBucketOwner"] == ACCOUNT
    assert params["IfNoneMatch"] == "*"
    s3.put_object.side_effect = lambda **kw: {"VersionId":"null","ChecksumSHA256":kw["ChecksumSHA256"]}
    with pytest.raises(ValueError):
        transport.upload(s3,C,"request",io.BytesIO(payload))
    s3.get_bucket_versioning.return_value = {"Status":"Suspended"}
    with pytest.raises(ValueError):
        transport.upload(s3,C,"request",io.BytesIO(payload))


def test_document_content_and_version_before_send():
    sdk = Mock()
    cf, ssm = Mock(), Mock()
    sdk.client.side_effect = {"ssm":ssm,"cloudformation":cf}.__getitem__
    sid = PREFIX + "drill-bootstrap-" + SESSION + "/" + ID
    c = {**C,"bootstrap_id":sid}
    request = transport.prepare(C,OUT)
    name, body = request["StackName"], request["TemplateBody"]
    cf.describe_stacks.return_value = {"Stacks":[dict(StackName=name,StackId=sid,StackStatus="CREATE_COMPLETE",
                                                      Tags=request["Tags"],Parameters=request["Parameters"])]}
    cf.get_template.return_value = {"TemplateBody":body}
    cf.describe_stack_resource.return_value = {"StackResourceDetail":{"PhysicalResourceId":name,"ResourceType":"AWS::SSM::Document"}}
    meta = dict(Owner=ACCOUNT,Status="Active",DocumentType="Command",DocumentVersion="1",DefaultVersion="1",
                LatestVersion="1",HashType="Sha256",Hash="f"*64)
    ssm.describe_document.return_value = {"Document":meta}
    expected = yaml.load(body, Loader=yaml.BaseLoader)["Resources"]["BootstrapDocument"]["Properties"]["Content"]
    content = json.dumps(expected)
    for p in request["Parameters"]:
        content = content.replace("${"+p["ParameterKey"]+"}",p["ParameterValue"])
    ssm.get_document.return_value = {"Name":name,"DocumentVersion":"1","Content":content}
    row = {"bootstrap_id":{"S":sid},"bootstrap_template_sha256":{"S":hashlib.sha256(body.encode()).hexdigest()}}
    assert transport.document(sdk,c,OUT,row) == (name,"f"*64)
    ssm.get_document.return_value["Content"] = "{}"
    with pytest.raises(ValueError,match="content"):
        transport.document(sdk,c,OUT,row)
    meta["LatestVersion"] = "2"
    with pytest.raises(ValueError,match="document version"):
        transport.document(sdk,c,OUT,row)
    cf.get_template.return_value = {"TemplateBody":"foreign"}
    with pytest.raises(ValueError,match="template"):
        transport.document(sdk,c,OUT,row)


def test_invocation_ignores_raw_output_and_checks_target():
    req = actions.request(C, "arm-status", arm="baseline")
    row = dict(session_id=SESSION,run_id=C["run_id"],arm="baseline",stage="relay",state="started",
               utc="2026-11-24T00:00:00Z",mono_ns=1,raw="must stay private")
    inv = dict(Status="Success",StandardOutputContent=json.dumps({"status":"completed","action":"arm-status","progress":row}))
    assert "raw" not in transport.extract_output(C,req,inv,NODE)["progress"]
    inv.update(Status="Failed",StandardOutputContent=json.dumps(dict(status="failed",action="arm-status",exit_code=2,
               error_code="AccessDenied",stderr="sensitive")))
    assert transport.extract_output(C,req,inv,NODE) == {"action":"arm-status","exit_code":2,"error_code":"AccessDenied"}
    sdk = Mock()
    sdk.client.return_value.list_commands.return_value = {"Commands":[dict(CommandId=ID,DocumentName="doc",
                                                                          DocumentVersion="1",InstanceIds=["other"])]}
    with pytest.raises(ValueError, match="target"):
        transport.inspect(sdk,C,ID,"doc",NODE,wait=False,until=time.time()+1)


def test_child_failure_locally_retains_only_bounded_private_tail(tmp_path, monkeypatch):
    (tmp_path / "bootstrap-state").mkdir()
    monkeypatch.setattr(host,"BASE",tmp_path)
    monkeypatch.setattr(host,"CHECKOUT",tmp_path)
    code = "import sys; sys.stderr.write('x'*70000+' AccessDenied fake-secret'); sys.exit(6)"
    with pytest.raises(host.ChildFailure) as err:
        host.execute([sys.executable,"-c",code],{},None,action="app-plan")
    assert (err.value.exit_code,err.value.safe_code) == (6,"AccessDenied")
    file, = (tmp_path/"bootstrap-state").iterdir()
    assert file.stat().st_size == 65536 and file.stat().st_mode & 0o777 == 0o600
    assert file.read_text().endswith("fake-secret")
    (tmp_path/"bootstrap-state/cleaning").touch()
    with pytest.raises(ValueError,match="closed"):
        host.execute([sys.executable,"-c","raise Exception"],{},time.time()+60,action="run-arm")


@pytest.mark.parametrize("action", ["seed","apply","oracle"])
def test_standalone_db_workload_env(action, monkeypatch):
    calls = []
    rt = dict(session_id=SESSION,foundation_stack_id=C["stack_id"],image_digest="sha256:"+"a"*64,
              db_writer_host="writer",db_name="raffle_db",base_url="https://test",ca="alb.pem",db_ssl_ca="rds.pem")
    monkeypatch.setattr(host,"private_json",lambda p: rt if p.name == "runtime.json" else {})
    monkeypatch.setattr(host,"execute",lambda argv,env,*a,**kw:calls.append((argv,env)))
    cl = Mock()
    cl.return_value.secret.return_value = dict(DB_APP_USER="app",DB_APP_PASSWORD="pw",TEST_PASSWORD="test")
    monkeypatch.setitem(sys.modules,"cloud",SimpleNamespace(Cloud=cl))
    host.workload(actions.request(C,"workload-"+action,arm="baseline"),C,Mock(),{},time.time()+60)
    assert len(calls)==2 and calls[0][0][2]=="check"
    argv,env = calls[-1]
    assert "pw" not in argv and env["DB_REQUIRE_TLS"]=="true" and env["DB_SSL_CA"]=="rds.pem"
    assert env["DB_APP_PASSWORD"]=="pw" and ("TEST_PASSWORD" in env) == (action != "oracle")


def test_cleanup_only_accepts_versioned_matching_application_receipt():
    s3 = Mock()
    doc = dict(session=SESSION,approval=C["approval"],stack_id=C["stack_id"],status="completed",
               state_empty=True,inventory_verified=True,completed_epoch=2)
    def response(version):
        data = json.dumps(doc).encode()
        return dict(VersionId=version,Body=io.BytesIO(data),ContentLength=len(data))
    s3.get_object.return_value = response("v1")
    assert host.receipt(s3,C) == "v1"
    assert s3.get_object.call_args.kwargs == dict(Bucket=C["bucket"],ExpectedBucketOwner=ACCOUNT,
                                                   Key=f"runs/{SESSION}/application/teardown.json")
    doc["state_empty"] = False
    s3.get_object.return_value = response("v2")
    with pytest.raises(ValueError,match="incomplete"):
        host.receipt(s3,C)
    s3.get_object.return_value = response("null")
    with pytest.raises(ValueError,match="version"):
        host.receipt(s3,C)


def test_read_only_source_round_trip(tmp_path, monkeypatch):
    # Make a disposable synthetic source with committed, staged and unstaged versions.
    from experiment import assets
    monkeypatch.setattr(assets, "runner_assets", lambda root: {})
    src = tmp_path/"source"
    src.mkdir()
    bundle.git(src,"init","--quiet","--template=")
    (src/"tool").write_text("base")
    (src/"tool").chmod(0o755)
    (src/".gitignore").write_text("private.log\n")
    bundle.git(src,"add","tool",".gitignore")
    tree = bundle.git(src,"write-tree").strip().decode()
    head = bundle.git(src,"-c","user.name=Fixture","-c","user.email=fixture@example.invalid","commit-tree",tree,data=b"fixture\n").strip()
    bundle.git(src,"update-ref","HEAD",head.decode())
    (src/"tool").write_text("staged")
    bundle.git(src,"add","tool")
    (src/"tool").write_text("working")
    (src/"link").symlink_to("tool")
    (src/"private.log").write_text("excluded")
    names = [".gitignore","link","tool"]
    sha = hashlib.sha256(head)
    for name in names:
        p = src/name
        value = b"link:tool" if p.is_symlink() else (b"x" if p.stat().st_mode & 0o111 else b"-")+hashlib.sha256(p.read_bytes()).digest()
        sha.update(name.encode()+b"\0"+value+b"\0")
    c = {**C,"checkout_sha256":sha.hexdigest()}
    archive = tmp_path/"bundle"
    bundle.make_bundle(src,c,archive)
    dest = tmp_path/"runner"
    assert bundle.restore(archive,dest) == c
    assert bundle.git(dest,"rev-parse","HEAD").strip()==head
    assert bundle.git(dest,"show","HEAD:tool")==b"base" and bundle.git(dest,"show",":tool")==b"staged"
    assert (dest/"link").is_symlink() and (dest/"link").read_text()=="working" and os.access(dest/"tool",os.X_OK)
    assert not (dest/"private.log").exists()
    (src/"tool").write_text("drift")
    with pytest.raises(ValueError,match="digest"):
        bundle.make_bundle(src,c,tmp_path/"drift")


@pytest.fixture
def provision(monkeypatch, tmp_path, request):
    """Use the real provision entry point through its first S3 and SSM writes."""
    from collections import defaultdict

    clients = defaultdict(Mock)
    sdk = Mock()
    sdk.client.side_effect = lambda name, **kwargs: clients[name]
    monkeypatch.setattr(transport.boto3, "Session", lambda **kwargs: sdk)
    clients["sts"].get_caller_identity.return_value = {"Account": ACCOUNT}
    session, run_id = getattr(request, "param", (SESSION, C["run_id"]))
    c = {**C, "session": session, "run_id": run_id, "stack_id": PREFIX + "drill-foundation-" + session + "/" + ID,
         "bootstrap_id": PREFIX + "drill-bootstrap-" + session + "/" + ID}
    data_id = PREFIX + "drill-managed-data-" + session + "/" + ID
    row = dict(session_id={"S": session}, account={"S": ACCOUNT}, approval={"S": c["approval"]},
               start_epoch={"N": str(c["start_epoch"])}, state={"S": "armed"}, run_id={"S": c["run_id"]},
               foundation_id={"S": c["stack_id"]}, managed_data_intent={"BOOL": True},
               managed_data_id={"S": data_id}, managed_data_template_sha256={"S": "b"*64})
    clients["dynamodb"].get_item.side_effect = lambda **kwargs: {"Item": dict(row)}
    foundation = dict(OUT, FoundationStackId=c["stack_id"], VpcId="vpc-1", WorkloadSubnetAId="subnet-a",
                      WorkloadSubnetBId="subnet-b", MskSubnetCId="subnet-c", RunnerSecurityGroupId="sg-1",
                      RunnerRoleArn=f"arn:aws:iam::{ACCOUNT}:role/runner", KmsKeyArn=f"arn:aws:kms:ap-northeast-2:{ACCOUNT}:key/{ID}")
    params = {k: v for k, v in foundation.items() if k not in OUT}
    params.update(RunId=c["run_id"], SessionId=session, ApprovalId=c["approval"], ExpectedAccountId=ACCOUNT)
    stack = dict(StackId=data_id, StackName="drill-managed-data-"+session, StackStatus="CREATE_COMPLETE",
                 Parameters=[{"ParameterKey": k, "ParameterValue": v} for k,v in params.items()],
                 Tags=[{"Key": k, "Value": v} for k,v in transport.owned_tags(c, "managed-data").items()])
    clients["cloudformation"].describe_stacks.return_value = {"Stacks": [stack]}
    monkeypatch.setattr(transport, "read_runner_contract", lambda path: dict(c))
    monkeypatch.setattr(transport, "verify_cloud_timer", lambda *args: None)
    monkeypatch.setattr(transport, "runner", lambda *args: foundation)
    monkeypatch.setattr(transport, "document", lambda *args: ("drill-bootstrap-"+session, "c"*64))
    pack = Mock(side_effect=lambda root, binding, path: path.write_bytes(b"private bundle"))
    monkeypatch.setattr(transport, "make_bundle", pack)
    clients["s3"].get_bucket_versioning.return_value = {"Status": "Enabled"}
    clients["s3"].get_public_access_block.return_value = {"PublicAccessBlockConfiguration": dict.fromkeys(
        ["BlockPublicAcls", "IgnorePublicAcls", "BlockPublicPolicy", "RestrictPublicBuckets"], True)}
    clients["s3"].put_object.side_effect = lambda **kw: {"VersionId": "bundle-version", "ChecksumSHA256": kw["ChecksumSHA256"]}
    clients["ssm"].send_command.return_value = {"Command": {"CommandId": ID}}
    args = transport.parser().parse_args(["provision", "--contract", str(tmp_path/"private.json"), "--async"])
    return SimpleNamespace(c=c, row=row, stack=stack, clients=clients, pack=pack, args=args, data_id=data_id)


def rejected_before_pack(h):
    with pytest.raises(ValueError):
        transport.main(h.args)
    h.pack.assert_not_called()
    h.clients["s3"].put_object.assert_not_called()
    h.clients["ssm"].send_command.assert_not_called()


@pytest.mark.parametrize("status", ["ROLLBACK_COMPLETE", "CREATE_IN_PROGRESS", "DELETE_COMPLETE", "UPDATE_COMPLETE"])
def test_provision_requires_create_complete_with_sanitized_receipt(provision, status):
    assert "managed_data_id" not in provision.c
    provision.stack["StackStatus"] = status
    rejected_before_pack(provision)


@pytest.mark.parametrize("field,value", [("StackId", PREFIX + "another"), ("StackName", "drill-managed-data-other")])
def test_provision_checks_returned_stack_identity(provision, field, value):
    provision.stack[field] = value
    rejected_before_pack(provision)


def test_provision_rejects_missing_stack(provision):
    provision.clients["cloudformation"].describe_stacks.return_value = {"Stacks": []}
    rejected_before_pack(provision)


def test_provision_rejects_wrong_receipt_generation(provision):
    provision.c["managed_data_id"] = provision.data_id[:-1] + "c"
    rejected_before_pack(provision)


def test_provision_rejects_foreign_registered_arn(provision):
    provision.row["managed_data_id"] = {"S": provision.data_id.replace(ACCOUNT, "222222222222")}
    rejected_before_pack(provision)
    provision.clients["cloudformation"].describe_stacks.assert_not_called()


@pytest.mark.parametrize("fields", [
    {"managed_data_id": {"S": PREFIX+"drill-managed-data-"+SESSION+"/"+ID}},
    {"managed_data_intent": {"BOOL": True}},
    {"managed_data_intent": {"BOOL": False}, "managed_data_template_sha256": {"S": "a"*64}},
    {"managed_data_intent": {"S": "false"}},
    {"managed_data_template_sha256": {"S": "a"*64}},
    {"managed_data_repair": {"M": {"phase": {"S": "dispatch"}}}},
])
def test_provision_rejects_ambiguous_admission(provision, fields):
    row = provision.row
    for k in ("managed_data_intent", "managed_data_template_sha256", "managed_data_id"):
        del row[k]
    row.update(fields)
    rejected_before_pack(provision)


def bound_repair(h):
    return {"phase": {"S": "bound"}, "new_id": {"S": h.data_id}, "old_id": {"S": h.data_id[:-1]+"c"},
            "foundation_id": h.row["foundation_id"], "new_sha": h.row["managed_data_template_sha256"]}


@pytest.mark.parametrize("patch", [
    {"phase": {"S": "retiring"}}, {"phase": {"S": "dispatch"}}, {"new_id": {"S": "another-generation"}},
    {"foundation_id": {"S": "another-foundation"}}, {"new_sha": {"S": "c"*64}},
])
def test_provision_requires_completed_matching_repair(provision, patch):
    provision.row["managed_data_repair"] = {"M": {**bound_repair(provision), **patch}}
    rejected_before_pack(provision)


@pytest.mark.parametrize("key", ["SessionStartedEpoch", "Approval", "Project", "Session", "Component"])
def test_provision_checks_each_ownership_tag(provision, key):
    next(t for t in provision.stack["Tags"] if t["Key"] == key)["Value"] = "wrong"
    rejected_before_pack(provision)


@pytest.mark.parametrize("key", [
    "FoundationStackId", "ExpectedAccountId", "SessionId", "ApprovalId", "RunId", "VpcId", "WorkloadSubnetAId",
    "WorkloadSubnetBId", "MskSubnetCId", "RunnerSecurityGroupId", "RunnerRoleArn", "KmsKeyArn",
])
def test_provision_checks_each_data_parameter(provision, key):
    next(p for p in provision.stack["Parameters"] if p["ParameterKey"] == key)["ParameterValue"] = "wrong"
    rejected_before_pack(provision)


@pytest.mark.parametrize("field,extra", [("Tags", {"Key":"Extra", "Value":"value"}),
                                        ("Parameters", {"ParameterKey":"Extra", "ParameterValue":"value"})])
def test_provision_rejects_unexpected_stack_scope(provision, field, extra):
    provision.stack[field].append(extra)
    rejected_before_pack(provision)


@pytest.mark.parametrize("state", ["unadmitted", "registered", "bound repair"])
def test_provision_uses_registry_with_sanitized_receipt(provision, state):
    h = provision
    if state == "unadmitted":
        for key in ("managed_data_id","managed_data_intent","managed_data_template_sha256"):
            del h.row[key]
        h.row["children_admitted"] = {"BOOL": True}  # Shared with bootstrap admission.
    elif state == "bound repair":
        h.row["managed_data_repair"] = {"M": bound_repair(h)}
    assert "managed_data_id" not in h.c
    assert transport.main(h.args)["status"] == "submitted"
    binding = h.pack.call_args.args[1]
    if state == "unadmitted":
        assert "managed_data_id" not in binding
        h.clients["cloudformation"].describe_stacks.assert_not_called()
    else:
        assert binding["managed_data_id"] == h.data_id
        assert all(call.kwargs == {"StackName": h.data_id} for call in h.clients["cloudformation"].describe_stacks.call_args_list)
    assert all(call.kwargs["ConsistentRead"] for call in h.clients["dynamodb"].get_item.call_args_list)
    h.clients["s3"].put_object.assert_called_once()
    h.clients["ssm"].send_command.assert_called_once()

def test_admission_started_during_pack_blocks_upload_and_dispatch(provision):
    h = provision
    for k in ("managed_data_id", "managed_data_template_sha256", "managed_data_intent"):
        del h.row[k]

    def pack(root, binding, path):
        assert "managed_data_id" not in binding
        path.write_bytes(b"source captured before data admission")
        h.row["managed_data_intent"] = {"BOOL": True}

    h.pack.side_effect = pack
    with pytest.raises(ValueError):
        transport.main(h.args)
    h.pack.assert_called_once()
    h.clients["s3"].put_object.assert_not_called()
    h.clients["ssm"].send_command.assert_not_called()


def test_stack_leaving_create_complete_during_upload_blocks_dispatch(provision):
    h = provision

    def upload(**kwargs):
        h.stack["StackStatus"] = "DELETE_IN_PROGRESS"
        return {"VersionId": "uploaded-version", "ChecksumSHA256": kwargs["ChecksumSHA256"]}

    h.clients["s3"].put_object.side_effect = upload
    with pytest.raises(ValueError, match="DELETE_IN_PROGRESS"):
        transport.main(h.args)
    h.clients["s3"].put_object.assert_called_once()
    h.clients["ssm"].send_command.assert_not_called()
