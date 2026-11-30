from copy import deepcopy
import json
from pathlib import Path
import sys
import unittest
from zipfile import ZipFile
from io import BytesIO

BASE=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(BASE))
from budget import estimate,deadlines
from control import check_timer,expected_schedule
from campaign import cleanup_archive


class CampaignTests(unittest.TestCase):
    def setUp(self):
        self.c={'session':'drill-test01','approval':'SS0-20261124-offline','account':'012345678901',
                'start_epoch':1795478400,'usdkrw':1600,'bucket':'test-bucket'}
        c=self.c
        name='drill-cleanup-'+c['session']
        self.schedule={'State':'ENABLED','Name':name,'ScheduleExpression':expected_schedule(c['start_epoch']),
                       'ScheduleExpressionTimezone':'UTC','FlexibleTimeWindow':{'Mode':'OFF'},
                       'Target':{'Arn':'arn:aws:scheduler:::aws-sdk:codebuild:startBuild',
                                 'Input':json.dumps({'ProjectName':name})}}
        self.project={'arn':f"arn:aws:codebuild:ap-northeast-2:{c['account']}:project/{name}",'sourceVersion':'test-version',
                      'source':{'type':'S3','location':'test-bucket/control/cleanup.zip','buildspec':'buildspec.yml'},
                      'timeoutInMinutes':120,'concurrentBuildLimit':1}
        self.record={k:{'S':v} for k,v in {'session_id':c['session'],'approval':c['approval'],'account':c['account'],
                                            'state':'armed','bundle_version':'test-version'}.items()}
        self.record['start_epoch']={'N':str(c['start_epoch'])}

    def verify(self, now=None):
        check_timer(self.c,self.schedule,self.project,self.record,now or self.c['start_epoch']+1)

    def test_full_shared_budget_and_conversion(self):
        plan=estimate()
        self.assertTrue(plan['within_budget'])
        self.assertEqual(plan['total_hours_including_cleanup'], 8)
        self.assertTrue(49_000 < plan['planning_krw_including_reserve'] < 51_000)
        self.assertFalse(estimate(2500)['within_budget'])
        self.assertEqual(deadlines(self.c['start_epoch'])[1]-deadlines(self.c['start_epoch'])[0],7200)

    def test_proof_and_deadline(self):
        self.verify()
        with self.assertRaises(ValueError):
            self.verify(deadlines(self.c['start_epoch'])[0])

    def test_mutations_fail(self):
        for obj,key,wrong in ((self.schedule,'State','DISABLED'),(self.schedule,'ScheduleExpression','at(2100-01-01T00:00:00)'),
                              (self.project,'sourceVersion','other'),(self.record,'state',{'S':'cleaning'})):
            old=deepcopy(obj[key]);obj[key]=wrong
            with self.subTest(key=key),self.assertRaises(ValueError):
                self.verify()
            obj[key]=old

    def test_private_evidence_never_enters_cleanup_source(self):
        with ZipFile(BytesIO(cleanup_archive())) as z:
            paths=z.namelist()
        self.assertIn('buildspec.yml',paths)
        self.assertIn('platform/recovery-drill/foundation/guard.py',paths)
        self.assertFalse(any(set(p.split('/')) & {'.git','.terraform','evidence','docs','secrets'} for p in paths))
        self.assertFalse(any(p.endswith(('.tfstate','.auto.tfvars.json')) for p in paths))


def test_fresh_freeze_is_repeatable_and_complete(tmp_path):
    import subprocess
    import hashlib
    import campaign
    from coordinator.tagged_job_template import fresh_template
    data, pins = campaign.fresh_source()
    assert (data, pins) == campaign.fresh_source()
    assert hashlib.sha256(data).hexdigest() == pins['initial_bundle_sha256']
    with ZipFile(BytesIO(data)) as z:
        assert len(z.namelist()) == len(set(z.namelist()))
        z.extractall(tmp_path)
    drill = tmp_path / 'platform/recovery-drill'
    for helper in ('managed-data/adapter.py','foundation/guard.py','application/iam.py'):
        subprocess.run([sys.executable,'-B',str(drill/helper),'--help'],check=True,capture_output=True)
    rendered = subprocess.check_output([sys.executable,'-I','-B',str(drill/'coordinator/tagged_job_template.py'),'render'])
    assert rendered == fresh_template() and hashlib.sha256(rendered).hexdigest() == pins['fresh_data_sha256']
    assert 'coordinator/application_steps.py' not in [str(p.relative_to(drill)) for p in drill.rglob('*.py')]
    buckets = []
    for session in ('session-one','session-two'):
        ctx = dict(pins,account='012345678901',session=session)
        tpl = json.loads(campaign.storage_template(ctx))
        buckets.append(tpl['Resources']['StateBucket']['Properties']['BucketName'])
    assert buckets == ['drill-control-active-012345678901-ap-northeast-2'] * 2


def test_fresh_approval_drift_stops_before_arm_requests(tmp_path):
    from unittest.mock import MagicMock
    import pytest
    import campaign
    aws = MagicMock()
    with pytest.raises(ValueError,match='changed since approval'):
        campaign.arm(aws,{'initial_bundle_sha256':'0'*64},tmp_path/'receipt')
    assert not aws.mock_calls


def test_bound_stack_missing_or_replaced_does_not_recreate():
    from unittest.mock import MagicMock,patch
    import pytest
    import campaign
    cf = MagicMock()
    c = dict(session='sample',approval='a',start_epoch=1)
    for found in (None,{'StackId':'replacement'}):
        with patch.object(campaign,'stack',return_value=found),pytest.raises(ValueError,match='generation'):
            campaign.create(cf,'name',c,'managed-data','body',{},pinned='original')
    cf.create_stack.assert_not_called()


def test_immutable_s3_readback_precedes_timer_creation(monkeypatch,tmp_path):
    import campaign
    import pytest
    from unittest.mock import MagicMock
    raw,pins=campaign.fresh_source()
    c=dict(pins,session='sample-one',account='012345678901',approval='SS0-20261130-example',
           start_epoch=1795478400,run_id='pair01',usdkrw=1600)
    bucket=campaign.budget_bucket(c)
    aws=MagicMock()
    cf,s3=MagicMock(),MagicMock()
    aws.client.side_effect={'cloudformation':cf,'s3':s3}.__getitem__
    monkeypatch.setattr(campaign.time,'time',lambda:c['start_epoch']+60)
    monkeypatch.setattr(campaign,'check_campaigns',lambda *args:None)
    create=MagicMock(return_value='control')
    monkeypatch.setattr(campaign,'create',create)
    monkeypatch.setattr(campaign,'wait_stack',lambda *args:None)
    monkeypatch.setattr(campaign,'owned',lambda *args:{'Outputs':[
        dict(OutputKey='StateBucket',OutputValue=bucket),dict(OutputKey='Registry',OutputValue='drill-control-sample-one')]})
    row=dict(session_id=c['session'],account=c['account'],approval=c['approval'],start_epoch=c['start_epoch'],
             run_id='pair01',state='preparing',bundle_version='v1',bundle_sha256=pins['initial_bundle_sha256'])
    aws.resource.return_value.Table.return_value.get_item.return_value={'Item':row}
    s3.get_object.return_value=dict(VersionId='v1',ContentLength=len(raw),Body=BytesIO(b'z'*len(raw)))
    campaign.write_receipt(tmp_path/'receipt',c,initial=True)
    with pytest.raises(ValueError,match='pinned S3 source'):
        campaign.arm(aws,c,tmp_path/'receipt')
    assert create.call_count == 1
    s3.put_object.assert_not_called()


def test_retained_admission_proves_all_generations_and_is_read_only(tmp_path,monkeypatch):
    from unittest.mock import MagicMock
    import pytest
    import campaign
    from coordinator import cleanup
    old=dict(account='012345678901',session='example-ab-261124',approval='SS0-20261124-example',
             start_epoch=1795482000,usdkrw=1600,run_id='pair01',bucket='audit-bucket')
    fresh=dict(account=old['account'],session='example-ab-261130',run_id='pair01',retained_receipt=str(tmp_path/'old'))
    cf,aws,s3=MagicMock(),MagicMock(),MagicMock()
    aws.client.side_effect={'cloudformation':cf,'s3':s3}.__getitem__
    arn=f"arn:aws:cloudformation:{campaign.REGION}:{old['account']}:stack/"
    stacks={}
    history=[]
    def add(name,tag,generation,status,params):
        sid=arn+name+'/'+generation
        s=dict(StackName=name,StackId=sid,StackStatus=status,
               Parameters=[dict(ParameterKey=k,ParameterValue=v) for k,v in params.items()],
               Tags=[dict(Key=k,Value=v) for k,v in campaign.owned_tags(old,tag).items()])
        stacks[sid]=s
        history.append(s)
        return sid
    name='drill-control-'+old['session']
    old['control_id']=add(name,'control','00000000-0000-4000-8000-000000000001','CREATE_COMPLETE',{})
    stacks[old['control_id']]['Outputs']=[dict(OutputKey=k,OutputValue=v) for k,v in
                                          dict(StateBucket=old['bucket'],Registry=name).items()]
    row=dict(session_id=old['session'],account=old['account'],approval=old['approval'],start_epoch=old['start_epoch'],
             run_id='pair01',state='completed',children_admitted=True)
    for field,(prefix,tag) in cleanup.COMPONENTS.items():
        params=dict(SessionId=old['session'],ApprovalId=old['approval'],ExpectedAccountId=old['account'])
        if field=='managed_data':
            params.update(FoundationStackId=row['foundation_id'],RunId='pair01')
        if field=='bootstrap':
            params['CoordinatorBucket']=old['bucket']
        sid=add('drill-'+prefix+'-'+old['session'],tag,'a'*8+'-aaaa-aaaa-aaaa-'+'a'*12,'DELETE_COMPLETE',params)
        old['stack_id' if field=='foundation' else field+'_id']=sid
        row[field+'_id']=sid
        row[field+'_intent']=True
    campaign.write_receipt(tmp_path/'old',old,initial=True)
    original=(tmp_path/'old').read_bytes()
    table=aws.resource.return_value.Table.return_value
    table.get_item.return_value={'Item':row}
    monkeypatch.setattr(campaign,'owned',lambda cf,sid,c,tag:stacks[sid] if
                        campaign.owned_tags(c,tag).items() <= {v['Key']:v['Value'] for v in stacks[sid]['Tags']}.items()
                        else None)
    monkeypatch.setattr(cleanup,'describe',lambda cf,sid:stacks.get(sid))
    monkeypatch.setattr(cleanup,'physical',lambda *args:name)
    inventory=[dict(ResourceStatus='DELETE_COMPLETE',PhysicalResourceId='resource')]
    monkeypatch.setattr(cleanup,'stack_resources',lambda *args:inventory)
    s3.get_paginator.return_value.paginate.return_value=[{}]
    cf.get_paginator.return_value.paginate.side_effect=lambda:[{'StackSummaries':history}]
    campaign.check_campaigns(aws,fresh,initial=True)
    for key,bad in [('state','cleaning'),('foundation_intent',False),('runner_dispatch',{}),
                    ('managed_data_repair',dict(phase='dispatch')),('application_steps',{}),
                    ('managed_data_id',old['stack_id'])]:
        with monkeypatch.context() as m:
            m.setitem(row,key,bad)
            with pytest.raises((RuntimeError,ValueError)):
                campaign.check_campaigns(aws,fresh,initial=True)
    inventory[0]['ResourceStatus']='DELETE_SKIPPED'
    with pytest.raises(RuntimeError,match='retained physical'):
        campaign.check_campaigns(aws,fresh,initial=True)
    inventory[0]['ResourceStatus']='DELETE_COMPLETE'
    history.append(dict(StackName='drill-control-other',StackId='other',StackStatus='CREATE_IN_PROGRESS'))
    with pytest.raises(ValueError,match='existing recovery campaign'):
        campaign.check_campaigns(aws,fresh,initial=True)
    assert original==(tmp_path/'old').read_bytes()
    table.update_item.assert_not_called()
    cf.delete_stack.assert_not_called()
    cf.create_stack.assert_not_called()


def test_concurrent_child_binding_survives_foundation_retry(tmp_path):
    import campaign
    c=dict(account='012345678901',session='example-ab-261130',approval='SS0-20261130-example',
           start_epoch=1795482000,usdkrw=1600,run_id='pair01',stack_id='foundation')
    path=tmp_path/'receipt.json'
    campaign.write_receipt(path,dict(c,bootstrap_id='bootstrap'),initial=True)
    campaign.save_bindings(path,c,'stack_id')
    assert campaign.read_receipt(path)['bootstrap_id']=='bootstrap'


def test_close_rejoins_existing_pinned_build(monkeypatch):
    from unittest.mock import MagicMock
    import campaign
    c=dict(session='example-ab-261130',account='012345678901',approval='SS0-20261130-example',
           start_epoch=1795482000,bundle_version='version-one')
    aws=MagicMock()
    cb=aws.client.return_value
    table=aws.resource.return_value.Table.return_value
    name='drill-cleanup-'+c['session']
    build=name+':12345678-1234-1234-1234-123456789abc'
    row=dict(session_id=c['session'],account=c['account'],approval=c['approval'],start_epoch=c['start_epoch'],
             state='armed',bundle_version=c['bundle_version'])
    table.get_item.side_effect=lambda **kw:{'Item':row.copy()}
    def update(**kwargs):
        if 'close_build' in kwargs['UpdateExpression']:
            row['close_build']=kwargs['ExpressionAttributeValues'][':id']
        else:
            row['state']='cleaning'
    table.update_item.side_effect=update
    cb.start_build.return_value={'build':{'id':build}}
    cb.batch_get_builds.return_value={'builds':[dict(id=build,projectName=name,sourceVersion='version-one',
                                                      buildStatus='IN_PROGRESS')]}
    campaign.close(aws,c)
    campaign.close(aws,c)
    cb.start_build.assert_called_once()
    assert len(cb.start_build.call_args.kwargs['idempotencyToken'])==64
    def finished(seconds):
        cb.batch_get_builds.return_value['builds'][0]['buildStatus']='SUCCEEDED'
        row['state']='completed'
    monkeypatch.setattr(campaign.time,'sleep',finished)
    campaign.close(aws,c,wait=True)
    cb.start_build.assert_called_once()


def test_fresh_timer_rejects_probe_only_and_digest_drift():
    import pytest
    base=CampaignTests()
    base.setUp()
    c=base.c
    c.update(initial_bundle_sha256='1'*64,bundle_version='test-version')
    base.record['bundle_sha256']={'S':c['initial_bundle_sha256']}
    name='drill-cleanup-'+c['session']
    base.schedule['Arn']=f"arn:aws:scheduler:ap-northeast-2:{c['account']}:schedule/default/{name}"
    base.schedule['Target']['RetryPolicy']=dict(MaximumEventAgeInSeconds=600,MaximumRetryAttempts=3)
    env=dict(DRILL_ACCOUNT=c['account'],DRILL_SESSION=c['session'],DRILL_APPROVAL=c['approval'],
             DRILL_START=str(c['start_epoch']),DRILL_BUCKET=c['bucket'])
    variables=[dict(name=k,value=v,type='PLAINTEXT') for k,v in env.items()]
    base.project['environment']={'environmentVariables':variables}
    base.verify()
    variables.append(dict(name='DRILL_PROBE_ONLY',value='yes'))
    with pytest.raises(ValueError,match='fresh cleanup route'):
        base.verify()
    variables.pop()
    base.record['bundle_sha256']={'S':'2'*64}
    with pytest.raises(ValueError,match='fresh cleanup route'):
        base.verify()
