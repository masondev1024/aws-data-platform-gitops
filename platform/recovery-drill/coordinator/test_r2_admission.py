"""Offline coverage for the single approved successor and its operator entry points."""
from datetime import datetime, timezone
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
from coordinator import r2_admission as r


POLICY = dict(prior_account_usd='1.50',r1_cost_estimate_usd='4.50',
              r1_usage_hour_allowance=2,r2_full_10h_usd='23.3230',r2_reserve_usd='8')


def context():
    return dict(session=control.R2_SESSION,approval=control.R2_APPROVAL,account=control.R2_ACCOUNT,
                run_id='pair01',start_epoch=r.R2_START,usdkrw=1600)


def store(path, data):
    path.parent.mkdir(parents=True,exist_ok=True)
    path.write_text(json.dumps(data))
    path.chmod(0o600)


@pytest.fixture
def original(tmp_path,monkeypatch):
    receipt=tmp_path/'evidence'/'r1.json'
    evidence=receipt.parent/'r1'
    monkeypatch.setattr(r,'ARCHIVE',receipt)
    monkeypatch.setattr(r,'EVIDENCE',evidence)
    first=dict(context(),session=r.R1,approval='SS0-20261130-example-r1',bucket='bucket',
               initial_bundle_sha256='f'*64,initial_timer_sha256='a'*64,fresh_data_sha256='b'*64,
               bundle_sha256='f'*64,bundle_version='r1-version',
               retained_receipt=str(receipt.with_name(r.RETAINED_NAME)))
    for prefix,key in r.STACKS.items():
        first[key]=r.R1_CONTROL.replace('drill-control-',f'drill-{prefix}-')
    row=dict(session_id=r.R1,run_id='pair01',state='completed',runner_provisioned=True,children_admitted=True,
             application_intent=True,start_epoch=str(r.R2_START),completed_epoch=str(r.R2_START+3000),
             checkout_sha256='1'*64,application_cleanup_token='1'*8+'-1234-1234-1234-'+'1'*12,
             application_cleanup_completed='2'*8+'-1234-1234-1234-'+'2'*12)
    row.update({k:first[k] for k in ('account','approval','bundle_version','bundle_sha256')})
    for k in r.guard.COMPONENTS:
        row[k+'_intent']=True
        row[k+'_id']=first['stack_id' if k=='foundation' else k+'_id']
    command='00000000-0000-4000-8000-000000000008'
    binding=dict(history={'checkout_sha256':row['checkout_sha256']},registry={'bundle_version':first['bundle_version']})
    prepare={'phase':'completed'}
    plan={'phase':'failed','exit_code':1,'command_id':command}
    row['application_steps']=dict(binding=binding,stages={'app-prepare':prepare,'app-plan':dict(plan,exit_code='1')})
    row['close_build']='drill-cleanup-'+r.R1+':'+command
    first['terminal_registry']=row
    store(receipt,first)
    monkeypatch.setattr(r,'R1_RECEIPT_SHA',r.digest(receipt.read_bytes()))
    pins={}
    for name,doc in {'r1-terminal-registry.json':row,'r1-cloud-cleanup.json':{},'r2-cumulative-budget.json':POLICY,
                     'diagnostic/result.json':{'taxonomy':['checksum']},'admit.log':binding,
                     'application-steps/app-prepare.json':prepare,'application-steps/app-plan.json':plan,
                     'app-plan-ssm.json':{'CommandId':command},'cost-preflight.json':{'prior_usd':'1.50'}}.items():
        store(evidence/name,doc)
        pins[name]=r.digest((evidence/name).read_bytes())
    monkeypatch.setattr(r,'PINS',pins)
    for owner in ('application','managed-data'):
        store(receipt.parent/(r.R1+'-'+owner+'-teardown.json'),
              dict(session=r.R1,approval=first['approval'],stack_id=first['stack_id'],status='completed',
                   data_stack_id=first['managed_data_id'],state_empty=True,inventory_verified=True,
                   inventory_version='inventory-1',completed_epoch=r.R2_START+2999))
    monkeypatch.setattr(r,'TEARDOWN_PINS',{o:r.digest((receipt.parent/(r.R1+'-'+o+'-teardown.json')).read_bytes())
                                          for o in ('application','managed-data')})
    return receipt,first,evidence


@pytest.mark.parametrize('bad',['none','wrong_epoch','unarchived','extra_stage','spent','mixed','checksum','receipt','mode'])
def test_protected_first_archive(original,bad):
    path,first,evidence=original
    row=first['terminal_registry']
    if bad=='wrong_epoch': first['start_epoch']+=1
    if bad=='unarchived': first.pop('terminal_registry')
    if bad=='extra_stage': row['application_steps']['stages']['app-apply']={'phase':'failed'}
    if bad=='spent': row['runner_dispatch']={}
    if bad=='mixed': row['bundle_version']='foreign'
    if bad=='checksum': store(evidence/'diagnostic/result.json',{})
    if bad=='receipt': (path.parent/(r.R1+'-managed-data-teardown.json')).unlink()
    store(path,first)
    if bad=='mode': path.chmod(0o644)
    if bad=='none':
        archived,sha,floor=r.load_first(path)
        assert archived==first and sha==r.digest(path.read_bytes()) and floor==POLICY
    else:
        with pytest.raises((ValueError,RuntimeError,FileNotFoundError)):
            r.load_first(path)


@pytest.mark.parametrize('field,value',[('run_id','pair02'),('session',r.R1),('account','999999999999'),
                                         ('approval','SS0-20261130-wrong'),('usdkrw',1601),('start_epoch',r.R2_START+1)])
def test_reserved_pair_cannot_change_identity(field,value):
    c=context()
    control.validate_identity(c)
    c[field]=value
    with pytest.raises(ValueError):
        control.validate_identity(c)


def test_cost_carries_two_rounded_exposures_and_refuses_excess():
    floor=Decimal('1.50')
    cost=r.cost_bound(r.R2_START+5400,POLICY,(Decimal(0),Decimal(0)))
    assert (cost['first_hours'],cost['second_hours'],cost['cumulative_planning_krw'])==(2,10,67003)
    assert cost['reserve_usd']=='8.00' and cost['prior_usd']==str(floor)
    for reported in ((Decimal(4),Decimal(0)),(floor,Decimal(2))):
        with pytest.raises(ValueError,match='exceeds'):
            r.cost_bound(r.R2_START+5400,POLICY,reported)
    with pytest.raises(ValueError,match='reviewed R1 hours'):
        r.cost_bound(r.R2_START+7201,POLICY,(floor,Decimal(0)))
    cutoff,_=r.deadlines(r.R2_START)
    r.window(context(),cutoff-(146*60+30)-1)
    with pytest.raises(ValueError): r.window(context(),cutoff-(146*60+30))
    with pytest.raises(ValueError): r.window(context(),cutoff-90*60,armed=True)


def test_billing_pages_add_positive_groups_and_reject_incomplete_history():
    def day(n,amount):
        start=datetime(2026,11,n).date()
        return dict(TimePeriod={'Start':str(start),'End':str(start+r.timedelta(days=1))},
                    Groups=[dict(Metrics={'UnblendedCost':dict(Unit='USD',Amount=amount)})])
    ce=MagicMock()
    ce.get_cost_and_usage.side_effect=[dict(ResultsByTime=[day(n,'0.5') for n in range(24,30)],NextPageToken='next'),
                                      dict(ResultsByTime=[day(29,'-1'),day(30,'0.2')])]
    assert r.metered_cost(ce)==(Decimal(3),Decimal('.2'))
    assert ce.get_cost_and_usage.call_args.kwargs['NextPageToken']=='next'
    ce.get_cost_and_usage.side_effect=None
    ce.get_cost_and_usage.return_value={'ResultsByTime':[day(29,'0')]}
    with pytest.raises(ValueError,match='incomplete'): r.metered_cost(ce)


def stacks(first):
    return [dict(StackName='drill-'+prefix+'-'+r.R1,StackId=first[key],StackStatus='DELETE_COMPLETE')
            for prefix,key in r.STACKS.items()]


def test_physical_deletion_requires_every_generation_and_resource(original,monkeypatch):
    _,first,_=original
    history=stacks(first)
    cf=MagicMock()
    physical={s['StackId']:s for s in history}
    monkeypatch.setattr(campaign,'owned',lambda cf,sid,first,tag:physical[sid])
    monkeypatch.setattr(r.guard,'describe',lambda cf,name:None)
    resources=[{'ResourceStatus':'DELETE_COMPLETE'}]
    monkeypatch.setattr(r.guard,'stack_resources',lambda cf,sid:resources)
    end=r.R2_START+3500
    cf.get_paginator.return_value.paginate.return_value=[{'StackEvents':[dict(
        StackId=r.R1_CONTROL,PhysicalResourceId=r.R1_CONTROL,ResourceType='AWS::CloudFormation::Stack',
        ResourceStatus='DELETE_COMPLETE',Timestamp=datetime.fromtimestamp(end,timezone.utc))]}]
    assert r.closed_generation(cf,first,history)==end
    with pytest.raises(ValueError): r.closed_generation(cf,first,history[:-1])
    with pytest.raises(ValueError): r.closed_generation(cf,first,[*history,history[-1]])
    resources[0]['ResourceStatus']='DELETE_SKIPPED'
    with pytest.raises(ValueError): r.closed_generation(cf,first,history)
    resources[0]['ResourceStatus']='DELETE_COMPLETE'
    history[-1]['DeletionMode']='FORCE_DELETE_STACK'
    with pytest.raises(ValueError): r.closed_generation(cf,first,history)


def test_other_paid_stacks_or_previously_spent_retry_are_rejected():
    c=context()
    retained=dict(session='example-ab-261124',control_id='old-control',timer_id='old-timer')
    keep=dict(StackName='drill-control-'+retained['session'],StackId='old-control',StackStatus='CREATE_COMPLETE')
    r.fleet(c,[keep],retained,initial=True)
    with pytest.raises(ValueError): r.fleet(c,[],retained,initial=True)
    for name,status in [('drill-foundation-rogue','CREATE_COMPLETE'),('drill-control-'+c['session'],'DELETE_COMPLETE'),
                        ('drill-managed-data-'+c['session'],'CREATE_IN_PROGRESS')]:
        extra=dict(StackId='another',StackName=name,StackStatus=status)
        for initial in (False,True):
            with pytest.raises(ValueError): r.fleet(c,[keep,extra],retained,initial=initial)


def test_cli_check_keeps_target_empty_and_stage_inherits_only_first_clock(original,tmp_path,monkeypatch):
    path,first,_=original
    c=context()
    target=tmp_path/'r2.json'
    sdk=MagicMock()
    sdk.client.return_value.get_caller_identity.return_value={'Account':c['account']}
    monkeypatch.setattr(campaign.boto3,'Session',lambda **kw:sdk)
    checked=MagicMock(return_value={'cumulative_planning_krw':67003})
    monkeypatch.setattr(campaign,'check_campaigns',checked)
    arm=MagicMock()
    monkeypatch.setattr(campaign,'arm',arm)
    _,pins=campaign.fresh_source()
    argv=['campaign.py','r2-check','--session',c['session'],'--account',c['account'],'--approval',c['approval'],
          '--receipt',str(target),'--run-id','pair01','--predecessor-receipt',str(path),
          '--expected-bundle-sha256',pins['initial_bundle_sha256']]
    monkeypatch.setattr(sys,'argv',argv)
    assert campaign.main()==0 and not target.exists() and not arm.called
    argv[1]='stage-control'
    wrong=argv[-1]; argv[-1]='0'*64
    with pytest.raises(ValueError,match='expected digest'): campaign.main()
    assert not arm.called and not target.exists()
    argv[-1]=wrong
    assert campaign.main()==0
    stored=campaign.read_receipt(target)
    assert stored['start_epoch']==first['start_epoch'] and stored['predecessor_control_id']==r.R1_CONTROL
    assert stored['predecessor_receipt_sha256']==r.digest(path.read_bytes())
    arm.assert_called_once_with(sdk,stored,target,storage_only=True)


def test_r2_runner_compares_project_registry_and_application_contract_without_cf(monkeypatch):
    c=context()
    c.update(bucket=campaign.budget_bucket(c),control_id=r.R1_CONTROL.replace(r.R1,c['session']),
             bundle_version='r2-version',timer_id=r.R1_CONTROL.replace('control-'+r.R1,'timer-'+c['session']))
    name='drill-cleanup-'+c['session']
    account=c['account']
    iam=f'arn:aws:iam::{account}:role/'
    schedule=dict(State='ENABLED',Name=name,ScheduleExpression=control.expected_schedule(c['start_epoch']),
                  ScheduleExpressionTimezone='UTC',FlexibleTimeWindow={'Mode':'OFF'},
                  Arn=f'arn:aws:scheduler:{control.REGION}:{account}:schedule/default/{name}',
                  Target=dict(Arn='arn:aws:scheduler:::aws-sdk:codebuild:startBuild',RoleArn=iam+'timer',
                              Input=json.dumps({'ProjectName':name}),RetryPolicy=dict(MaximumEventAgeInSeconds=600,MaximumRetryAttempts=3)))
    env=dict(DRILL_ACCOUNT=account,DRILL_SESSION=c['session'],DRILL_APPROVAL=c['approval'],
             DRILL_START=str(c['start_epoch']),DRILL_BUCKET=c['bucket'])
    project=dict(arn=f'arn:aws:codebuild:{control.REGION}:{account}:project/{name}',serviceRole=iam+'cleanup',
                 sourceVersion='r2-version',source=dict(type='S3',location=c['bucket']+'/control/cleanup.zip',buildspec='buildspec.yml'),
                 timeoutInMinutes=120,concurrentBuildLimit=1,
                 environment={'environmentVariables':[dict(name=k,value=v,type='PLAINTEXT') for k,v in env.items()]})
    row={k:{'S':v} for k,v in dict(session_id=c['session'],approval=c['approval'],account=account,run_id='pair01',
        state='armed',predecessor_control_id=r.R1_CONTROL,predecessor_receipt_sha256=control.R1_RECEIPT_SHA,control_id=c['control_id'],
        bundle_sha256='b'*64,bundle_version=c['bundle_version']).items()}
    row['start_epoch']={'N':str(c['start_epoch'])}
    row['r2_timer']={'M':{k:{'S':v} for k,v in dict(id=c['timer_id'],scheduler_role=iam+'timer',cleanup_role=iam+'cleanup').items()}}
    clients={k:MagicMock() for k in ('sts','scheduler','dynamodb','codebuild')}
    clients['sts'].get_caller_identity.return_value={'Account':account}
    clients['scheduler'].get_schedule.return_value=schedule
    clients['dynamodb'].get_item.return_value={'Item':row}
    clients['codebuild'].batch_get_projects.return_value={'projects':[project]}
    aws=MagicMock()
    aws.client.side_effect=clients.__getitem__   # Any CF request fails this test.
    monkeypatch.setattr(control.time,'time',lambda:r.R2_START+7200)
    control.verify_cloud_timer(c,aws)
    for key in ('control_id','timer_id','bundle_version'):
        with pytest.raises(ValueError): control.verify_cloud_timer(dict(c,**{key:'r1-copy'}),aws)
    project['sourceVersion']='stale'
    with pytest.raises(ValueError): control.verify_cloud_timer(c,aws)
    project['sourceVersion']=c['bundle_version']
    schedule['Target']['RoleArn']=iam+'foreign'
    with pytest.raises(ValueError): control.verify_cloud_timer(c,aws)


def test_slow_control_creation_cannot_arm_stale_schedule(original,tmp_path,monkeypatch):
    path,first,_=original
    c=context()
    raw,pins=campaign.fresh_source()
    c.update(pins,**r.identity_fields(first,r.digest(path.read_bytes())),predecessor_receipt=str(path))
    receipt=tmp_path/'r2.json'
    campaign.write_receipt(receipt,c,initial=True)
    aws=MagicMock()
    s3=MagicMock()
    aws.client.side_effect={'cloudformation':MagicMock(),'s3':s3}.__getitem__
    version='version'
    sid=r.R1_CONTROL.replace(r.R1,c['session'])
    row=dict(session_id=c['session'],account=c['account'],approval=c['approval'],start_epoch=c['start_epoch'],
             run_id='pair01',state='preparing',bundle_version=version,bundle_sha256=pins['initial_bundle_sha256'],
             control_id=sid,**{k:c[k] for k in ('predecessor_control_id','predecessor_receipt_sha256')})
    aws.resource.return_value.Table.return_value.get_item.return_value={'Item':row}
    s3.get_object.return_value=dict(VersionId=version,ContentLength=len(raw),Body=BytesIO(raw))
    monkeypatch.setattr(campaign,'check_campaigns',lambda *a:{'cumulative_planning_krw':67003})
    clock=[r.R2_START+8000]
    monkeypatch.setattr(campaign.time,'time',lambda:clock[0])
    def waited(*_):
        clock[0]=r.deadlines(r.R2_START)[0]-300
    monkeypatch.setattr(campaign,'wait_stack',waited)
    create=MagicMock(return_value=sid)
    monkeypatch.setattr(campaign,'create',create)
    monkeypatch.setattr(campaign,'owned',lambda *_:{'Outputs':[
        dict(OutputKey='Registry',OutputValue='drill-control-'+c['session']),
        dict(OutputKey='StateBucket',OutputValue=campaign.budget_bucket(c))]})
    with pytest.raises(ValueError,match='insufficient original window'): campaign.arm(aws,c,receipt)
    assert create.call_count==1 and create.call_args.args[3]=='control'


def test_read_only_admission_requires_successful_close_and_current_cost(original,monkeypatch):
    path,first,_=original
    c=context()
    c.update(r.identity_fields(first,r.digest(path.read_bytes())),predecessor_receipt=str(path))
    retained=dict(session='example-ab-261124',control_id='retained',timer_id='old-timer')
    monkeypatch.setattr(campaign,'read_receipt',lambda _:retained)
    kept=dict(StackName='drill-control-'+retained['session'],StackId='retained',StackStatus='CREATE_COMPLETE')
    history=[kept,*stacks(first)]
    monkeypatch.setattr(r,'closed_generation',lambda cf,first,h:r.R2_START+5000)
    clients={k:MagicMock() for k in ('cloudformation','codebuild','ce')}
    aws=MagicMock()
    aws.client.side_effect=lambda name,**kw:clients[name]
    bid=first['terminal_registry']['close_build']
    build=dict(id=bid,projectName='drill-cleanup-'+r.R1,sourceVersion=first['bundle_version'],buildStatus='SUCCEEDED')
    clients['codebuild'].batch_get_builds.return_value={'builds':[build]}
    monkeypatch.setattr(r,'metered_cost',lambda ce:(Decimal(0),Decimal(0)))
    assert r.verify(aws,c,history,initial=True,now=r.R2_START+5100)['cumulative_planning_krw']==67003
    for key,value in (('buildStatus','IN_PROGRESS'),('sourceVersion','wrong'),('projectName','foreign')):
        old=build[key]; build[key]=value
        with pytest.raises(ValueError,match='not terminal'):
            r.verify(aws,c,history,initial=True,now=r.R2_START+5100)
        build[key]=old
    clients['cloudformation'].create_stack.assert_not_called()
    clients['codebuild'].start_build.assert_not_called()


def test_operator_and_runner_readers_enforce_their_own_r2_contract(tmp_path):
    path = tmp_path/'private.json'
    runner = dict(context(), bucket=campaign.budget_bucket(context()), checkout_sha256='1'*64,
                  bundle_version='r2-version')
    for component,key in r.STACKS.items():
        runner[key] = r.R1_CONTROL.replace('control-'+r.R1,component+'-'+control.R2_SESSION)
    store(path,runner)
    assert campaign.read_runner_contract(path) == runner
    with pytest.raises(ValueError,match='operator source or predecessor'):
        campaign.read_receipt(path)

    operator = dict(runner,predecessor_control_id=control.R1_CONTROL,predecessor_receipt_sha256=control.R1_RECEIPT_SHA,
                    predecessor_receipt='/first',retained_receipt='/historical',initial_bundle_sha256='2'*64,
                    initial_timer_sha256='3'*64,fresh_data_sha256='4'*64)
    store(path,operator)
    assert campaign.read_receipt(path) == operator
    with pytest.raises(ValueError,match='mixed R2 runner'):
        campaign.read_runner_contract(path)
    for key in ('bundle_version','timer_id','control_id','checkout_sha256'):
        store(path,{k:v for k,v in runner.items() if k != key})
        with pytest.raises(ValueError,match='incomplete'):
            campaign.read_runner_contract(path)
    store(path,dict(runner, start_epoch=control.R2_START+1))
    with pytest.raises(ValueError,match='wrong R2 identity'):
        campaign.read_runner_contract(path)
    store(path,runner)
    path.chmod(0o644)
    with pytest.raises(ValueError,match='protected'):
        campaign.read_runner_contract(path)
    path.chmod(0o600)
    link=tmp_path/'alias'
    link.symlink_to(path)
    with pytest.raises(ValueError,match='protected'):
        campaign.read_runner_contract(link)
