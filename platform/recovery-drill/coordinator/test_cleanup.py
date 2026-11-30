"""Exercise cloud cleanup with isolated clients and synthetic stack generations."""
from pathlib import Path
import importlib.util
import io
import json
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

spec = importlib.util.spec_from_file_location("drill_cleanup", Path(__file__).with_name("cleanup.py"))
cleanup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(cleanup)

ACCOUNT = "123456789012"
SESSION = "session-one"
APPROVAL = "SS0-20261123-review"
START = 1795478400
BUCKET = "test-versioned-bucket"


@pytest.fixture
def cloud(monkeypatch):
    for key, value in dict(ACCOUNT=ACCOUNT, SESSION=SESSION, APPROVAL=APPROVAL,
                           START=str(START), BUCKET=BUCKET).items():
        monkeypatch.setenv("DRILL_" + key, value)
    monkeypatch.delenv("DRILL_PROBE_ONLY", raising=False)
    aws = MagicMock()
    sts = MagicMock()
    sts.get_caller_identity.return_value = {"Account": ACCOUNT}
    services = {"sts": sts}
    aws.client.side_effect = services.__getitem__
    monkeypatch.setattr(cleanup.boto3.session, "Session", lambda **kwargs: aws)
    table = aws.resource.return_value.Table.return_value
    row = dict(session_id=SESSION, approval=APPROVAL, account=ACCOUNT,
               start_epoch=START, bundle_version="v1", state="armed")
    table.get_item.return_value = {"Item": row}
    return services, table, row


def test_external_probe_only_reads_registry_and_identity(cloud, monkeypatch):
    _, table, _ = cloud
    monkeypatch.setenv("DRILL_PROBE_ONLY", "yes")
    cleanup.execute()
    table.get_item.assert_called_once_with(Key={"session_id": SESSION}, ConsistentRead=True)
    table.update_item.assert_not_called()


@pytest.mark.parametrize("field,value", [("account", "999999999999"), ("start_epoch", START+1),
                                        ("approval", APPROVAL+"x"), ("session_id", "other-session")])
def test_probe_rejects_registry_mismatch(cloud, monkeypatch, field, value):
    _, table, row = cloud
    row[field] = value
    monkeypatch.setenv("DRILL_PROBE_ONLY", "yes")
    with pytest.raises((RuntimeError, ValueError)):
        cleanup.execute()
    table.update_item.assert_not_called()


GEN = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
COMMAND = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
NODE = "i-1234567890abcdef0"
ROLE = "generated-runner"


def config():
    return dict(account=ACCOUNT, session=SESSION, approval=APPROVAL, start=START, bucket=BUCKET)


class Simulation:
    """Exercise actual resolve, version selection, dispatch, polling and receipts."""
    def __init__(self, cloud, monkeypatch, components):
        monkeypatch.setattr(cleanup.time, "time", lambda: START+9*3600)
        self.services, self.table, self.row = cloud
        self.c = config()
        self.events = []
        self.calls = []
        self.stacks = {}
        self.objects = {}
        self.cfn = MagicMock()
        self.ssm = MagicMock()
        s3 = MagicMock()
        self.services.update(cloudformation=self.cfn, s3=s3, ssm=self.ssm)
        self.row.update(state="cleaning", run_id="run-1")
        self.cfn.describe_stacks.side_effect = self.describe
        self.cfn.delete_stack.side_effect = self.delete
        self.cfn.get_paginator.return_value.paginate.side_effect = self.resources
        self.cfn.describe_stack_resource.side_effect = self.physical
        self.cfn.get_template.return_value = {"TemplateBody": (cleanup.ROOT/"bootstrap/transport.yaml").read_text()}
        s3.get_bucket_versioning.return_value = {"Status":"Enabled"}
        s3.get_paginator.return_value.paginate.side_effect = self.versions
        s3.get_object.side_effect = self.read
        self.table.update_item.side_effect = self.update
        self.ssm.send_command.side_effect = self.send
        self.ssm.get_command_invocation.side_effect = self.invocation
        self.ssm.get_paginator.return_value.paginate.side_effect = lambda **kwargs: [{"Commands":self.calls}]
        monkeypatch.setattr(cleanup, "helper", self.helper)
        for component in components:
            self.add(component)

    def add(self, component):
        name, tag = cleanup.COMPONENTS[component]
        name = f"drill-{name}-{SESSION}"
        sid = f"arn:aws:cloudformation:{cleanup.REGION}:{ACCOUNT}:stack/{name}/{GEN}"
        tags = dict(Project=cleanup.PROJECT, Session=SESSION, Approval=APPROVAL,
                    SessionStartedEpoch=str(START), Component=tag)
        params = dict(SessionId=SESSION, ApprovalId=APPROVAL, ExpectedAccountId=ACCOUNT)
        out = {}
        if component == "foundation":
            out = dict(RunnerInstanceId=NODE, RunnerRoleName=ROLE)
        elif component == "managed_data":
            params.update(FoundationStackId=self.row["foundation_id"], RunId="run-1")
            self.row["children_admitted"] = True
        elif component == "bootstrap":
            params.update(CoordinatorBucket=BUCKET, RunnerInstanceId=NODE, RunnerRoleName=ROLE)
            self.row["children_admitted"] = True
        self.stacks[component] = dict(StackName=name, StackId=sid, StackStatus="CREATE_COMPLETE",
            Tags=[dict(Key=k,Value=v) for k,v in tags.items()],
            Outputs=[dict(OutputKey=k,OutputValue=v) for k,v in out.items()],
            Parameters=[dict(ParameterKey=k,ParameterValue=v) for k,v in params.items()])
        self.row[component+"_id"] = sid
        self.row[component+"_intent"] = True

    def describe(self, StackName):
        for stack in self.stacks.values():
            if StackName == stack["StackId"] or (StackName == stack["StackName"] and stack["StackStatus"] != "DELETE_COMPLETE"):
                return {"Stacks":[stack.copy()]}
        raise ClientError({"Error":{"Code":"ValidationError","Message":f"Stack with id {StackName} does not exist"}}, "DescribeStacks")

    def resources(self, StackName):
        stack, = self.describe(StackName)["Stacks"]
        result = []
        if stack["StackName"].startswith("drill-bootstrap-"):
            for key, kind in dict(BootstrapRead="AWS::IAM::Policy", BootstrapDocument="AWS::SSM::Document").items():
                result.append(dict(LogicalResourceId=key,ResourceType=kind,
                    PhysicalResourceId=stack["StackName"], ResourceStatus=stack["StackStatus"]))
        return [{"StackResourceSummaries":result}]

    def physical(self, StackName, LogicalResourceId):
        assert StackName == self.row["foundation_id"]
        kind, value = {"RunnerRole":("AWS::IAM::Role",ROLE),
                       "RunnerInstance":("AWS::EC2::Instance",NODE)}[LogicalResourceId]
        return {"StackResourceDetail":dict(StackId=StackName,LogicalResourceId=LogicalResourceId,
                                            PhysicalResourceId=value,ResourceType=kind)}

    def versions(self, Bucket, ExpectedBucketOwner, Prefix):
        assert Bucket == BUCKET and ExpectedBucketOwner == ACCOUNT
        if Prefix not in self.objects:
            return [{}]
        return [{"Versions":[dict(Key=Prefix,IsLatest=True,VersionId="v2")]}]

    def read(self, Bucket, Key, ExpectedBucketOwner, VersionId):
        assert Bucket == BUCKET and ExpectedBucketOwner == ACCOUNT and VersionId == "v2"
        data = json.dumps(self.objects[Key]).encode()
        return dict(Body=io.BytesIO(data),ContentLength=len(data),VersionId=VersionId)

    def store(self, suffix, value):
        self.objects[f"runs/{SESSION}/{suffix}"] = value

    def update(self, **kwargs):
        names = kwargs["ExpressionAttributeNames"]
        values = kwargs["ExpressionAttributeValues"]
        assert values[":start"] == START and values[":account"] == ACCOUNT and values[":approval"] == APPROVAL
        if "#k" in names:
            if kwargs["UpdateExpression"].startswith("REMOVE"):
                del self.row[names["#k"]]
            else:
                self.row[names["#k"]] = values[":v"]
        else:
            self.row["state"] = values.get(":done", "cleaning")
        return {"Attributes":self.row.copy()}

    def delete(self, StackName):
        component, = [k for k,s in self.stacks.items() if s["StackId"] == StackName]
        self.events.append("delete "+component)
        self.stacks[component]["StackStatus"] = "DELETE_COMPLETE"

    def send(self, **kwargs):
        assert kwargs["InstanceIds"] == [NODE] and kwargs["DocumentName"] == "drill-cleanup-"+SESSION
        assert kwargs["DocumentVersion"] == "1" and "Parameters" not in kwargs
        self.events.append("send application")
        self.calls.append(dict(CommandId=COMMAND, **kwargs))
        return {"Command":{"CommandId":COMMAND}}

    def invocation(self, CommandId, InstanceId):
        assert CommandId == COMMAND and InstanceId == NODE
        self.store("application/teardown.json", dict(session=SESSION, approval=APPROVAL, status="completed",
            stack_id=self.row["foundation_id"], state_empty=True, inventory_verified=True, completed_epoch=START))
        return dict(Status="Success",ResponseCode=0,CommandId=COMMAND,DocumentName="drill-cleanup-"+SESSION,InstanceId=NODE)

    def helper(self, script, args):
        action = args[0]
        self.events.append(action)
        if script == "managed-data/adapter.py":
            assert action == "teardown"
            did, fid = self.row["managed_data_id"], self.row["foundation_id"]
            assert args[args.index("--stack-id")+1] == did and args[args.index("--foundation-stack-id")+1] == fid
            self.delete(did)
            self.store("managed-data/teardown.json", dict(session=SESSION, approval=APPROVAL, stack_id=fid,
                                                         data_stack_id=did, status="completed"))
            return {}
        if script == "application/iam.py":
            assert args[args.index("--policy-stack-id")+1] == self.row["application_policy_id"]
            if action == "detach":
                return {"attached_application_policies":[]}
            assert action == "cleanup"
            self.delete(self.row["application_policy_id"])
            return {"status":"deleted"}
        assert script == "foundation/guard.py" and args[args.index("--stack-id")+1] == self.row["foundation_id"]
        base = {"StackId":self.row["foundation_id"]}
        return base if action == "cleanup-check" else dict(base,StackStatus="DELETE_COMPLETE",KeyState="PendingDeletion")


def test_foundation_only_is_guarded_and_retry_revalidates_deleted_stack(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation"])
    cleanup.execute()
    assert sim.events == ["cleanup-check","delete foundation","cleanup-result"] and sim.row["state"] == "completed"
    sim.row["state"] = "cleaning"  # lost final registry write
    cleanup.execute()
    assert sim.events[-1] == "cleanup-result" and sim.events.count("delete foundation") == 1


def test_full_cleanup_order_and_recovery(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, cleanup.COMPONENTS)
    sim.row.update(application_intent=True, runner_provisioned=True)
    cleanup.execute()
    assert sim.events == ["send application","teardown","delete managed_data","delete bootstrap",
        "detach","cleanup","delete application_policy","cleanup-check","delete foundation","cleanup-result"]
    sim.row["state"] = "cleaning"
    cleanup.execute()
    assert sim.row["state"] == "completed" and sim.events.count("send application") == 1
    assert sim.events.count("delete managed_data") == 1 and sim.events[-1] == "cleanup-result"


@pytest.mark.parametrize("component", cleanup.COMPONENTS)
def test_unresolved_create_never_claims_absence(cloud, monkeypatch, component):
    sim = Simulation(cloud, monkeypatch, [] if component == "foundation" else ["foundation"])
    sim.row.update(children_admitted=True)
    sim.row[component+"_intent"] = True
    with pytest.raises(RuntimeError, match="unresolved .* create intent"):
        cleanup.execute()
    assert sim.row["state"] == "cleaning" and sim.events == []


@pytest.mark.parametrize("change", ["foreign_approval","wrong_account","replaced_generation","stale_epoch",
                                    "unadmitted","wrong_parent","wrong_run"])
def test_wrong_data_generation_stops_before_deletion(cloud, monkeypatch, change):
    sim = Simulation(cloud, monkeypatch, ["foundation","managed_data"])
    data = sim.stacks["managed_data"]
    if change == "foreign_approval":
        next(t for t in data["Tags"] if t["Key"] == "Approval")["Value"] += "other"
    elif change == "stale_epoch":
        next(t for t in data["Tags"] if t["Key"] == "SessionStartedEpoch")["Value"] = str(START-1)
    elif change == "replaced_generation":
        data["StackId"] = data["StackId"].replace(GEN, COMMAND)
    elif change == "wrong_account":
        data["StackId"] = data["StackId"].replace(ACCOUNT, "999999999999")
    elif change == "unadmitted":
        sim.row["children_admitted"] = False
    else:
        name = "RunId" if change == "wrong_run" else "FoundationStackId"
        next(t for t in data["Parameters"] if t["ParameterKey"] == name)["ParameterValue"] += "other"
    with pytest.raises(RuntimeError):
        cleanup.execute()
    assert not sim.events


def test_unexpected_owner_without_intent_blocks_even_for_matching_tags(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation","application_policy"])
    del sim.row["application_policy_id"], sim.row["application_policy_intent"]
    with pytest.raises(RuntimeError, match="unjournaled"):
        cleanup.execute()
    assert not sim.events


def test_lost_create_response_reconciles_before_deleting_data(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation","managed_data"])
    del sim.row["managed_data_id"]
    cleanup.execute()
    assert sim.row["managed_data_id"] == sim.stacks["managed_data"]["StackId"]
    assert sim.events.index("delete managed_data") < sim.events.index("delete foundation")


def test_stale_binding_without_data_history_requires_exact_receipt(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation","managed_data"])
    del sim.stacks["managed_data"]
    with pytest.raises(RuntimeError, match="missing terminal data"):
        cleanup.execute()
    rec = dict(session=SESSION, approval=APPROVAL, stack_id=sim.row["foundation_id"],
               data_stack_id=sim.row["managed_data_id"].replace(GEN, COMMAND), status="completed")
    sim.store("managed-data/teardown.json", rec)
    with pytest.raises(RuntimeError, match="receipt identity mismatch"):
        cleanup.execute()
    rec["data_stack_id"] = sim.row["managed_data_id"]
    cleanup.execute()
    assert sim.events == ["cleanup-check","delete foundation","cleanup-result"]


def test_live_data_stack_disagrees_with_terminal_receipt(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation","managed_data"])
    sim.store("managed-data/teardown.json", dict(session=SESSION,approval=APPROVAL,status="completed",
        stack_id=sim.row["foundation_id"],data_stack_id=sim.row["managed_data_id"]))
    with pytest.raises(RuntimeError, match="conflicts with live stack"):
        cleanup.execute()
    assert not sim.events


def test_policy_only_partial_setup_never_detaches_from_unrecorded_role(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["application_policy"])
    cleanup.execute()
    assert sim.events == ["cleanup","delete application_policy"]


@pytest.mark.parametrize("state", [{}, {"version":4, "resources":[{"mode":"managed","instances":[{"status":"tainted"}]}]},
                                   {"version":5,"resources":[]}])
def test_foundation_only_rejects_unexpected_state(cloud, monkeypatch, state):
    sim = Simulation(cloud, monkeypatch, ["foundation"])
    sim.store("application/terraform.tfstate", state)
    with pytest.raises(RuntimeError, match="state contains"):
        cleanup.execute()
    assert not sim.events


def test_foundation_only_checks_tombstones_and_version_id(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation"])
    listing = sim.services["s3"].get_paginator.return_value
    key = "runs/"+SESSION+"/application/terraform.tfstate"
    listing.paginate.side_effect = lambda **kw: [{"DeleteMarkers":[dict(Key=key,IsLatest=True)]}]
    with pytest.raises(RuntimeError, match="deleted evidence"):
        cleanup.execute()
    listing.paginate.side_effect = lambda **kw: [{"Versions":[dict(Key=key,IsLatest=True,VersionId="null")]}]
    with pytest.raises(RuntimeError, match="missing unique version"):
        cleanup.execute()
    assert not sim.events


@pytest.mark.parametrize("change", ["template","runner","role","allowed resources"])
def test_bootstrap_checked_before_dispatch_or_mutation(cloud, monkeypatch, change):
    sim = Simulation(cloud, monkeypatch, cleanup.COMPONENTS)
    sim.row.update(application_intent=True,runner_provisioned=True)
    if change == "template":
        sim.cfn.get_template.return_value = {"TemplateBody":"different attached role"}
    elif change == "allowed resources":
        sim.cfn.get_paginator.return_value.paginate.side_effect = lambda **kwargs: [
            {"StackResourceSummaries":[dict(LogicalResourceId="Foreign", ResourceType="AWS::IAM::Policy")]}]
    else:
        name = "RunnerInstanceId" if change == "runner" else "RunnerRoleName"
        next(x for x in sim.stacks["bootstrap"]["Parameters"] if x["ParameterKey"] == name)["ParameterValue"] = "other"
    with pytest.raises(RuntimeError):
        cleanup.execute()
    assert not sim.events


def test_lost_command_response_recovers_exact_invocation(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, cleanup.COMPONENTS)
    sim.row.update(application_intent=True, runner_provisioned=True, application_cleanup_token=GEN)
    sim.calls.append(dict(CommandId=COMMAND,InstanceIds=[NODE],DocumentName="drill-cleanup-"+SESSION,
                          DocumentVersion="1",Comment=GEN))
    cleanup.execute()
    sim.ssm.send_command.assert_not_called()
    sim.ssm.get_command_invocation.assert_called_once_with(CommandId=COMMAND,InstanceId=NODE)
    assert sim.row["state"] == "completed" and sim.row["application_cleanup_completed"] == COMMAND


def test_ambiguous_application_dispatch_blocks_even_when_receipt_exists(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, cleanup.COMPONENTS)
    sim.row.update(application_intent=True, runner_provisioned=True, application_cleanup_token=GEN)
    sim.invocation(COMMAND, NODE)
    sim.calls.append(dict(CommandId=COMMAND,InstanceIds=["i-deadbeef"],DocumentName="drill-cleanup-"+SESSION,Comment=GEN))
    with pytest.raises(RuntimeError, match="ambiguous application teardown dispatch"):
        cleanup.execute()
    assert not sim.events


def test_missing_app_receipt_blocks_children_and_allows_retry(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, cleanup.COMPONENTS)
    sim.row.update(application_intent=True, runner_provisioned=True)
    sim.ssm.get_command_invocation.side_effect = lambda **k: dict(k, DocumentName="drill-cleanup-"+SESSION,
                                                                   Status="Success", ResponseCode=0)
    with pytest.raises(RuntimeError, match="has no terminal application receipt"):
        cleanup.execute()
    assert sim.events == ["send application"] and "application_cleanup_token" not in sim.row
    sim.ssm.get_command_invocation.side_effect = sim.invocation
    cleanup.execute()
    assert sim.row["state"] == "completed"


def test_unexpected_caller_account_does_not_touch_registry(cloud, monkeypatch):
    services, table, _ = cloud
    services["sts"].get_caller_identity.return_value = {"Account":"999999999999"}
    monkeypatch.setenv("DRILL_PROBE_ONLY", "yes")
    with pytest.raises(RuntimeError, match="unexpected cleanup account"):
        cleanup.execute()
    table.get_item.assert_not_called()
    table.update_item.assert_not_called()


def test_paid_admission_racing_initial_read_is_visible_at_claim(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation"])
    sim.table.get_item.return_value = {"Item":sim.row.copy()}
    sim.row["bootstrap_intent"] = sim.row["children_admitted"] = True
    with pytest.raises(RuntimeError, match="unresolved bootstrap"):
        cleanup.execute()
    assert not sim.events


def test_incomplete_foundation_guard_never_marks_campaign_complete(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation"])
    monkeypatch.setattr(cleanup, "helper", lambda *args: {"StackId":"other"})
    with pytest.raises(RuntimeError, match="ownership guard rejected"):
        cleanup.execute()
    assert sim.events == [] and sim.row["state"] == "cleaning"


def test_empty_terraform_state_allows_foundation_cleanup(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation"])
    sim.store("application/terraform.tfstate", {"version":4,"resources":[{"mode":"data","instances":[{}]},
                                                                        {"mode":"managed","instances":[]}]})
    cleanup.execute()
    assert sim.row["state"] == "completed"


def test_data_helper_lost_write_retries_exact_deleted_generation(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation","managed_data"])
    sim.stacks["managed_data"]["StackStatus"] = "DELETE_COMPLETE"
    def after_delete(script, args):
        if script == "managed-data/adapter.py":
            did = sim.row["managed_data_id"]
            assert args[args.index("--stack-id")+1] == did
            sim.events.append("verify deleted data")
            sim.store("managed-data/teardown.json", dict(session=SESSION,approval=APPROVAL,status="completed",
                data_stack_id=did,stack_id=sim.row["foundation_id"]))
            return {}
        return sim.helper(script,args)
    monkeypatch.setattr(cleanup,"helper",after_delete)
    cleanup.execute()
    assert sim.events == ["verify deleted data","cleanup-check","delete foundation","cleanup-result"]


def test_retained_child_prevents_foundation_delete(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, ["foundation","managed_data"])
    sim.cfn.get_paginator.return_value.paginate.side_effect = lambda **kw: [{"StackResourceSummaries":[
        dict(ResourceStatus="DELETE_SKIPPED",PhysicalResourceId="owned-but-retained")]}]
    with pytest.raises(RuntimeError, match="retained a physical"):
        cleanup.execute()
    assert "delete foundation" not in sim.events and sim.row["state"] == "cleaning"


def test_receipt_requires_boolean_inventory_and_matching_generation(cloud, monkeypatch):
    sim = Simulation(cloud, monkeypatch, cleanup.COMPONENTS)
    sim.row.update(application_intent=True,runner_provisioned=True)
    def stale(**args):
        result = sim.invocation(**args)
        sim.objects[f"runs/{SESSION}/application/teardown.json"]["inventory_verified"] = 1
        return result
    sim.ssm.get_command_invocation.side_effect = stale
    with pytest.raises(RuntimeError, match="not terminal"):
        cleanup.execute()
    assert sim.events == ["send application"] and sim.row["state"] == "cleaning"


def test_early_unclaimed_build_has_zero_mutations(cloud, monkeypatch):
    _, table, _ = cloud
    monkeypatch.setattr(cleanup.time,"time",lambda:START+6*3600-1)
    with pytest.raises(RuntimeError, match="early cleanup"):
        cleanup.execute()
    table.update_item.assert_not_called()


@pytest.mark.parametrize(("state", "elapsed"), [("armed", 6*3600), ("cleaning", 1), ("armed", 8*3600+1)])
def test_due_early_close_and_late_recovery_can_finish(cloud, monkeypatch, state, elapsed):
    sim = Simulation(cloud, monkeypatch, [])
    sim.row["state"] = state
    monkeypatch.setattr(cleanup.time, "time", lambda: START+elapsed)
    cleanup.execute()
    assert sim.row["state"] == "completed"


def test_invalid_probe_flag_cannot_launch_cleanup(cloud, monkeypatch):
    _, table, _ = cloud
    monkeypatch.setenv("DRILL_PROBE_ONLY","true")
    with pytest.raises(RuntimeError, match="invalid DRILL_PROBE_ONLY"):
        cleanup.execute()
    table.update_item.assert_not_called()


def test_prior_unlock_marker_allows_only_an_absent_lock(cloud,monkeypatch):
    sim = Simulation(cloud,monkeypatch,['foundation'])
    key = f'runs/{SESSION}/application/terraform.tfstate.tflock'
    s3 = sim.services['s3']
    s3.get_paginator.return_value.paginate.side_effect = lambda Prefix,**kw: (
        [{'DeleteMarkers':[dict(Key=key,IsLatest=True)],'Versions':[dict(Key=key,IsLatest=False)]}]
        if Prefix == key else [{}])
    cleanup.execute()
    assert sim.row['state'] == 'completed'
