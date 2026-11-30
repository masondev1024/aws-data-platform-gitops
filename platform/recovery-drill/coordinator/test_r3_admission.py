"""Offline R3 gates with protected, generated predecessor evidence."""
from copy import deepcopy
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from io import BytesIO
import json
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import campaign
import control
from budget import deadlines
from coordinator import r3_admission as r
from test_r2_admission import original, store

START = 1796019600


def identity():
    return dict(session=control.R3_SESSION,approval=control.R3_APPROVAL,account=control.R2_ACCOUNT,
                run_id='pair01',usdkrw=1600)


@pytest.fixture
def archived(original, monkeypatch):
    first_path, first, _ = original
    path = first_path.with_name("r2.json")
    evidence = path.parent / "r2"
    monkeypatch.setattr(r, "ARCHIVE", path)
    monkeypatch.setattr(r, "EVIDENCE", evidence)
    previous = dict(session=control.R2_SESSION, approval=control.R2_APPROVAL, account=control.R2_ACCOUNT,
                    retained_receipt=first['retained_receipt'], predecessor_receipt=str(first_path),
                    bundle_version="example-r2-version")
    for prefix, field in r.r2.STACKS.items():
        previous[field] = control.R2_CONTROL.replace("drill-control-", f"drill-{prefix}-")
    terminal = dict(state="completed", completed_epoch=control.R2_ARCHIVE_OBSERVED-60, control_id=control.R2_CONTROL, r2_timer={"id":previous['timer_id']},
                    close_build="drill-cleanup-"+control.R2_SESSION+":00000000-0000-4000-8000-000000000010",
                    predecessor_control_id=r.r2.R1_CONTROL, predecessor_receipt_sha256=r.r2.R1_RECEIPT_SHA,
                    r2_admission_cost=dict(prior_usd="1.50",first_allowance_usd="4.50"))
    store(path, dict(previous, terminal_registry=terminal))
    receipt_sha = r.r2.digest(path.read_bytes())
    for module in (r, campaign, control):
        monkeypatch.setattr(module, "R2_RECEIPT_SHA", receipt_sha)
    components = {"control":"control_id", "timer":"timer_id","foundation":"stack_id","bootstrap":"bootstrap_id",
                  "managed_data":"managed_data_id","application_policy":"application_policy_id"}
    audit = evidence/"end-inventory/archived-parent.json"
    store(audit, dict(status="PASS",phase="archived",session=control.R2_SESSION,residuals=[],incomplete=[],
                      generations={key:previous[field] for key,field in components.items()},
                      terminal=dict(close_build=terminal["close_build"],bundle_version=previous["bundle_version"])))
    monkeypatch.setattr(r, "AUDIT_SHA", r.r2.digest(audit.read_bytes()))
    teardowns = {}
    for owner in ("application", "managed-data"):
        target = path.parent / f"{control.R2_SESSION}-{owner}-teardown.json"
        store(target, dict(session=control.R2_SESSION,approval=control.R2_APPROVAL,stack_id=previous["stack_id"],
                           status="completed",state_empty=True,inventory_verified=True,data_stack_id=previous["managed_data_id"]))
        teardowns[owner] = r.r2.digest(target.read_bytes())
    monkeypatch.setattr(r, "TEARDOWNS", teardowns)
    cost = evidence/"cost-analysis/estimate-after-delete.md"
    cost.parent.mkdir()
    cost.write_text("Synthetic upper allowance: USD 1.50.\n")
    cost.chmod(0o600)
    monkeypatch.setattr(r, "COST_REPORT_SHA", r.r2.digest(cost.read_bytes()))
    return r.load_archive(r.ARCHIVE)


def test_archived_lineage_and_both_app_data_receipts(archived):
    assert r.lineage(archived)['predecessor_receipt_sha256']==control.R2_RECEIPT_SHA
    assert archived['terminal_registry']['state']=='completed'
    assert archived['terminal_registry']['r2_timer']['id']==archived['timer_id']
    with pytest.raises(ValueError,match='fixed evidence'):
        r.load_archive(r.r2.ARCHIVE)


@pytest.mark.parametrize("fault", ["source-digest", "account", "timer", "residuals", "teardown-owner", "permissions"])
def test_predecessor_proofs_fail_closed(archived, monkeypatch, fault):
    path = r.ARCHIVE
    doc = deepcopy(archived)
    if fault == "source-digest":
        path.write_bytes(path.read_bytes()+b" ")
    elif fault in ("account","timer"):
        if fault == "account":
            doc["account"] = "111111111111"
        else:
            doc["terminal_registry"]["r2_timer"]["id"] = "different-timer"
        store(path, doc)
        monkeypatch.setattr(r, "R2_RECEIPT_SHA", r.r2.digest(path.read_bytes()))
    elif fault == "residuals":
        audit = r.EVIDENCE/"end-inventory/archived-parent.json"
        store(audit, dict(json.loads(audit.read_bytes()),residuals=["example-residual"]))
        monkeypatch.setattr(r, "AUDIT_SHA", r.r2.digest(audit.read_bytes()))
    elif fault == "teardown-owner":
        path = path.parent/f"{control.R2_SESSION}-managed-data-teardown.json"
        store(path, dict(json.loads(path.read_bytes()),data_stack_id="different-data-generation"))
        monkeypatch.setitem(r.TEARDOWNS,"managed-data",r.r2.digest(path.read_bytes()))
    else:
        path.chmod(0o644)
    with pytest.raises(ValueError):
        r.load_archive(r.ARCHIVE)


def test_cloud_account_cannot_use_public_fixture(monkeypatch, tmp_path):
    sdk = MagicMock()
    sdk.client.return_value.get_caller_identity.return_value = {"Account":"111111111111"}
    monkeypatch.setattr(campaign.boto3,"Session",lambda **kwargs:sdk)
    path = tmp_path/"missing.json"
    monkeypatch.setattr(sys,"argv",["campaign.py","stage-control","--receipt",str(path)])
    with pytest.raises(ValueError,match="synthetic example account"):
        campaign.main()
    sdk.client.assert_called_once_with("sts")
    assert not path.exists()


def test_unknown_historical_session_cannot_downgrade_to_generic_receipt():
    c = dict(identity(), session="other-r3-260101", approval="SS0-20261130-other")
    with pytest.raises(ValueError,match="unrecognized archived campaign"):
        control.validate_identity(c, preview=True)


def test_stage_clock_is_fresh_exact_and_nontransferable():
    c=identity()
    control.validate_identity(c,preview=True)
    with pytest.raises(ValueError): control.validate_identity(c)
    for start in (None,True,control.R2_START,control.R2_ARCHIVE_OBSERVED,str(START)):
        with pytest.raises(ValueError): control.validate_identity(dict(c,start_epoch=start))
    c['start_epoch']=START
    control.validate_identity(c)
    assert deadlines(START)==(START+21600,START+28800)
    r.window(c,START,armed=False)
    for now,armed in ((START-1,False),(START+21600-5400,True),(START+21600-8790,False)):
        with pytest.raises(ValueError): r.window(c,now,armed=armed)
    for key,val in [('session',control.R2_SESSION),('approval',control.R2_APPROVAL),('account','123456789012'),
                    ('run_id','pair02'),('usdkrw',1601)]:
        with pytest.raises(ValueError): control.validate_identity(dict(c,**{key:val}))


def test_cli_preview_then_stage_sets_clock_once_and_retries(archived,tmp_path,monkeypatch):
    sdk=MagicMock()
    sdk.client.return_value.get_caller_identity.return_value={'Account':control.R2_ACCOUNT}
    monkeypatch.setattr(campaign.boto3,'Session',lambda **kw:sdk)
    pins=campaign.fresh_source()[1]
    c=identity()
    path=tmp_path/'r3.json'
    argv=['campaign.py','r3-check','--session',c['session'],'--account',c['account'],'--approval',c['approval'],
          '--receipt',str(path),'--run-id','pair01','--predecessor-receipt',str(r.ARCHIVE),
          '--expected-bundle-sha256',pins['initial_bundle_sha256'],'--expected-timer-sha256',pins['initial_timer_sha256']]
    clock=[START]
    seen=[]
    def check(aws,context,*,initial):
        assert initial and 'start_epoch' not in context
        seen.append(context.copy())
        clock[0]+=7
        return {'cumulative_planning_krw':63252}
    arm=MagicMock()
    monkeypatch.setattr(campaign,'check_campaigns',check)
    monkeypatch.setattr(campaign,'arm',arm)
    monkeypatch.setattr(campaign.time,'time',lambda:clock[0])
    monkeypatch.setattr(sys,'argv',argv)
    assert campaign.main()==0 and not path.exists()
    argv[1]='arm'
    with pytest.raises(SystemExit): campaign.main()
    assert not arm.called and not path.exists()
    argv[1]='stage-control'
    argv[-1]='a'*64
    with pytest.raises(ValueError,match='timer differs'): campaign.main()
    assert not arm.called and not path.exists()
    argv[-1]=pins['initial_timer_sha256']
    assert campaign.main()==0
    receipt=campaign.read_receipt(path)
    assert receipt['start_epoch']==START+14 and r.lineage(archived).items()<=receipt.items()
    clock[0]+=600
    assert campaign.main()==0 and campaign.read_receipt(path)==receipt
    assert len(seen)==2 and arm.call_count==2


def day(n,amount='0',unit='USD',service='Amazon EC2'):
    d=date(2026,11,n)
    return dict(TimePeriod=dict(Start=str(d),End=str(d+timedelta(days=1))),
                Groups=[dict(Keys=['ap-northeast-2',service],Metrics={'UnblendedCost':dict(Amount=amount,Unit=unit)})])


@pytest.mark.parametrize('fault',['missing-day','currency','NaN','Infinity','repeated-token','duplicate-group','hidden-total'])
def test_ce_requires_complete_finite_unique_daily_evidence(fault):
    ce=MagicMock()
    pages=[dict(ResultsByTime=[day(n,'.1') for n in range(24,30)],NextPageToken='more'),
           dict(ResultsByTime=[day(30,'-.1'),day(30,'1.0',service='AWS KMS')])]
    ce.get_cost_and_usage.side_effect=deepcopy(pages)
    assert r.metered_cost(ce)==(Decimal('.6'),Decimal('1'))
    assert ce.get_cost_and_usage.call_args.kwargs['NextPageToken']=='more'
    final=pages[-1]
    if fault=='missing-day': final['ResultsByTime']=[]
    if fault=='currency': final['ResultsByTime']=[day(30,'1','KRW')]
    if fault in ('NaN','Infinity'): final['ResultsByTime']=[day(30,fault)]
    if fault=='repeated-token': final['NextPageToken']='more'
    if fault=='duplicate-group': final['ResultsByTime'].append(day(30))
    if fault=='hidden-total':
        final['ResultsByTime']=[dict(day(30),Groups=[],Total={'UnblendedCost':dict(Amount='2',Unit='USD')})]
    ce.get_cost_and_usage.side_effect=pages
    with pytest.raises(ValueError): r.metered_cost(ce)


def retained():
    old=dict(session='example-ab-261124',control_id='old-control',timer_id=r.RETAINED_TIMER)
    rows=[dict(StackId=old['control_id'],StackName='drill-control-'+old['session'],StackStatus='CREATE_COMPLETE'),
          dict(StackId=r.RETAINED_TIMER,StackName='drill-timer-'+old['session'],StackStatus='UPDATE_COMPLETE',
               LastUpdatedTime=r.TIMER_UPDATE)]
    return old,rows


def test_fleet_allows_only_exact_retained_and_current_generation():
    old,rows=retained()
    c=identity()
    r.check_fleet(c,rows,old,initial=True)
    for extra in (dict(StackId='other',StackName='drill-foundation-foreign',StackStatus='CREATE_COMPLETE'),
                  dict(StackId='spent',StackName='drill-timer-'+c['session'],StackStatus='DELETE_COMPLETE')):
        with pytest.raises(ValueError): r.check_fleet(c,rows+[extra],old,initial=False)
    fresh=dict(StackId='current',StackName='drill-control-'+c['session'],StackStatus='CREATE_IN_PROGRESS')
    with pytest.raises(ValueError): r.check_fleet(c,rows+[fresh],old,initial=True)
    r.check_fleet(dict(c,control_id='current'),rows+[fresh],old,initial=False)
    with pytest.raises(ValueError): r.check_fleet(dict(c,control_id='previous'),rows+[fresh],old,initial=False)
    rows[-1]['LastUpdatedTime']+=timedelta(seconds=1)
    with pytest.raises(ValueError): r.check_fleet(c,rows,old,initial=True)


def test_exact_physical_archive_and_cost_gate(archived,monkeypatch):
    cf,ce,cb=MagicMock(),MagicMock(),MagicMock()
    aws=MagicMock()
    aws.client.side_effect=lambda svc,**kw:{'cloudformation':cf,'ce':ce,'codebuild':cb}[svc]
    old,rows=retained()
    c=dict(identity(),**r.lineage(archived))
    rows.extend(dict(StackName='drill-'+prefix+'-'+control.R2_SESSION,StackId=archived[field],
                StackStatus='DELETE_COMPLETE',DeletionTime=datetime.fromtimestamp(START-200,timezone.utc))
                for prefix,field in r.r2.STACKS.items())
    blocks={s['StackId']:s for s in rows}
    monkeypatch.setattr(r.guard,'describe',lambda cf,name:None)
    monkeypatch.setattr(campaign,'owned',lambda cf,sid,old,tag:blocks[sid])
    resources=[dict(ResourceStatus='DELETE_COMPLETE')]
    monkeypatch.setattr(r.guard,'stack_resources',lambda cf,sid:resources)
    monkeypatch.setattr(r.r2,'closed_generation',lambda *a:START-6000)
    monkeypatch.setattr(campaign,'read_receipt',lambda _:old)
    bid=archived['terminal_registry']['close_build']
    build=dict(id=bid,buildStatus='SUCCEEDED',projectName='drill-cleanup-'+control.R2_SESSION,
               sourceVersion=archived['bundle_version'])
    cb.batch_get_builds.return_value={'builds':[build]}
    ce.get_cost_and_usage.return_value={'ResultsByTime':[day(n) for n in range(24,31)]}
    assert r.verify(aws,c,rows,initial=True,now=START)['cumulative_planning_krw']==63252
    build['buildStatus']='IN_PROGRESS'
    with pytest.raises(ValueError,match='not terminal'): r.verify(aws,c,rows,initial=True,now=START)
    build['buildStatus']='SUCCEEDED'
    ce.get_cost_and_usage.return_value={'ResultsByTime':[day(n,'100') for n in range(24,31)]}
    with pytest.raises(ValueError,match='exceeds'): r.verify(aws,c,rows,initial=True,now=START)
    resources[0]['ResourceStatus']='DELETE_SKIPPED'
    with pytest.raises(ValueError,match='resource inventory'): r.verify(aws,c,rows,initial=True,now=START)
    cf.create_stack.assert_not_called()
    cb.start_build.assert_not_called()


def test_arm_replays_frozen_bytes_and_installed_watchdog(archived,tmp_path,monkeypatch):
    from boto3.dynamodb.types import TypeSerializer
    raw,pins=campaign.fresh_source()
    c=dict(identity(),start_epoch=START,**r.lineage(archived),**pins)
    receipt=tmp_path/'protected.json'
    campaign.write_receipt(receipt,c,initial=True)
    clients={k:MagicMock() for k in ('sts','scheduler','codebuild','dynamodb','cloudformation','s3')}
    aws=MagicMock()
    aws.client.side_effect=clients.__getitem__
    table=aws.resource.return_value.Table.return_value
    row={}
    table.get_item.side_effect=lambda **kw:{'Item':row.copy()} if row else {}
    table.put_item.side_effect=lambda **kw:row.update(kw['Item'])
    def update(**kw):
        values=kw['ExpressionAttributeValues']
        if ':b' in values:
            assert 'r3_timer' in kw['UpdateExpression']
            row['r3_timer']=values[':b']
        else:
            row.update(state=values[':armed'],cleanup_smoke=values[':smoke'])
    table.update_item.side_effect=update
    clients['dynamodb'].get_item.side_effect=lambda **kw:{'Item':{k:TypeSerializer().serialize(v) for k,v in row.items()}}
    clients['sts'].get_caller_identity.return_value={'Account':c['account']}
    clients['s3'].put_object.return_value={'VersionId':'immutable-version'}
    clients['s3'].get_object.side_effect=lambda **kw:dict(VersionId='immutable-version',Body=BytesIO(raw),ContentLength=len(raw))
    name='drill-cleanup-'+c['session']
    uuid='00000000-0000-4000-8000-000000000009'
    iam='arn:aws:iam::'+c['account']+':role/'
    params={}
    def create(cf,stack_name,ctx,component,body,fields,**kw):
        if component=='timer':
            assert r.r2.digest(body.encode())==pins['initial_timer_sha256']
            params.update(fields)
        return 'arn:aws:cloudformation:'+control.REGION+':'+c['account']+':stack/'+stack_name+'/'+uuid
    monkeypatch.setattr(campaign,'create',create)
    monkeypatch.setattr(campaign,'owned',lambda *a:dict(Outputs=[dict(OutputKey='StateBucket',OutputValue=campaign.budget_bucket(c)),
                dict(OutputKey='Registry',OutputValue='drill-control-'+c['session'])]))
    monkeypatch.setattr(campaign,'wait_stack',lambda *a:None)
    monkeypatch.setattr(campaign,'check_campaigns',lambda *a:dict(cumulative_planning_krw=63252,cap_krw=70000))
    monkeypatch.setattr(campaign.time,'time',lambda:START+30)
    clients['cloudformation'].describe_stack_resource.side_effect=lambda **kw:dict(StackResourceDetail=dict(
        StackId=kw['StackName'],LogicalResourceId=kw['LogicalResourceId'],ResourceType='AWS::IAM::Role',
        PhysicalResourceId=kw['LogicalResourceId']))
    schedule=dict(State='ENABLED',Name=name,ScheduleExpression=control.expected_schedule(START),
        ScheduleExpressionTimezone='UTC',FlexibleTimeWindow={'Mode':'OFF'},
        Arn=f'arn:aws:scheduler:{control.REGION}:{c["account"]}:schedule/default/{name}',
        Target=dict(Arn='arn:aws:scheduler:::aws-sdk:codebuild:startBuild',RoleArn=iam+'TimerRole',
                    Input=json.dumps(dict(ProjectName=name)),RetryPolicy=dict(MaximumEventAgeInSeconds=600,MaximumRetryAttempts=3)))
    clients['scheduler'].get_schedule.return_value=schedule
    env=dict(DRILL_ACCOUNT=c['account'],DRILL_SESSION=c['session'],DRILL_APPROVAL=c['approval'],
             DRILL_START=str(START),DRILL_BUCKET=campaign.budget_bucket(c))
    project=dict(arn=f'arn:aws:codebuild:{control.REGION}:{c["account"]}:project/{name}',serviceRole=iam+'CleanupRole',
        sourceVersion='immutable-version',source=dict(type='S3',location=env['DRILL_BUCKET']+'/control/cleanup.zip',
        buildspec='buildspec.yml'),timeoutInMinutes=120,concurrentBuildLimit=1,
        environment={'environmentVariables':[dict(name=k,value=v,type='PLAINTEXT') for k,v in env.items()]})
    cb=clients['codebuild']
    cb.batch_get_projects.return_value={'projects':[project]}
    cb.start_build.return_value={'build':{'id':name+':'+uuid}}
    cb.batch_get_builds.return_value={'builds':[dict(id=name+':'+uuid,projectName=name,
                                              sourceVersion='immutable-version',buildStatus='SUCCEEDED')]}
    campaign.arm(aws,c,receipt)
    campaign.arm(aws,campaign.read_receipt(receipt),receipt)
    cb.start_build.assert_called_once()
    assert clients['s3'].put_object.call_args.kwargs['Body']==raw and clients['s3'].put_object.call_count==1
    assert params['StartEpoch']==str(START) and params['ScheduleExpression']==schedule['ScheduleExpression']
    assert row['state']=='armed' and row['r3_timer']['id']==c['timer_id'] and row['predecessor_control_id']==control.R2_CONTROL
    assert row['initial_timer_sha256']==pins['initial_timer_sha256'] and row['bundle_sha256']==pins['initial_bundle_sha256']
    runner={k:v for k,v in c.items() if k in ('account','session','approval','run_id','usdkrw','bucket','start_epoch',
                                                'control_id','timer_id','bundle_version')}
    runner.update(checkout_sha256='f'*64,stack_id='foundation',bootstrap_id='bootstrap',
                  application_policy_id='policy',managed_data_id='data')
    installed=tmp_path/'contract.json'
    campaign.write_receipt(installed,runner,initial=True)
    runner=campaign.read_runner_contract(installed)
    with pytest.raises(ValueError): campaign.read_receipt(installed)
    del clients['cloudformation']  # Installed runner permission surface.
    control.verify_cloud_timer(runner,aws)
    for key in ('timer_id','control_id','bundle_version','start_epoch'):
        wrong=START+1 if key=='start_epoch' else 'different'
        with pytest.raises(ValueError): control.verify_cloud_timer(dict(runner,**{key:wrong}),aws)
    row['predecessor_receipt_sha256']=control.R1_RECEIPT_SHA
    with pytest.raises(ValueError): control.verify_cloud_timer(runner,aws)
