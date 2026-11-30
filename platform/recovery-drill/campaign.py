"""Operate one Seoul recovery campaign from a protected local receipt."""
import argparse
import fcntl
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from zipfile import ZipFile, ZipInfo, ZIP_DEFLATED

import boto3
from botocore.exceptions import ClientError
from budget import deadlines, estimate
from control import PROJECT, REGION, R2_ACCOUNT, R2_SESSION, R3_SESSION, R2_RECEIPT_SHA, R2_CONTROL, expected_schedule, validate_identity, verify_cloud_timer
from coordinator import r2_admission as r2
from coordinator import r3_admission as r3

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]


def owned_tags(c, component):
    return { 'Session': c['session'], 'Approval': c['approval'], 'Project': PROJECT,
             'Component':component,'SessionStartedEpoch':str(c['start_epoch']) }


def write_receipt(path, c, *, initial=False):
    path.parent.mkdir(parents=True,exist_ok=True)
    if initial:
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), 'w') as handle:
            json.dump(c,handle,indent=2)
        return
    import tempfile
    with tempfile.NamedTemporaryFile(mode='w',dir=path.parent,delete=False) as handle:
        json.dump(c,handle,indent=2)
    os.replace(handle.name,path)


def _read_private_identity(path):
    import stat
    st=path.lstat()
    if not stat.S_ISREG(st.st_mode) or stat.S_IMODE(st.st_mode)!=0o600 or st.st_uid!=os.getuid():
        raise ValueError('expected protected operator-owned campaign receipt')
    c=json.loads(path.read_bytes())
    validate_identity(c)
    return c


def read_runner_contract(path):
    """Read the protected projection written by the application bootstrap handoff."""
    c = _read_private_identity(path)
    if c['session'] in (R2_SESSION,R3_SESSION):
        fields = {'account', 'session', 'approval', 'bucket', 'stack_id', 'start_epoch', 'usdkrw',
                  'run_id', 'checkout_sha256', 'control_id', 'timer_id', 'bootstrap_id', 'managed_data_id',
                  'application_policy_id', 'bundle_version'}
        if c.keys() != fields or any(not c[key] for key in fields):
            raise ValueError('incomplete or mixed '+('R3' if c['session']==R3_SESSION else 'R2')+' runner contract')
    return c


def read_receipt(path):
    c = _read_private_identity(path)
    if c['session'] in (R2_SESSION,R3_SESSION):
        is_r3 = c['session'] == R3_SESSION
        pred_id, pred_sha = (R2_CONTROL,R2_RECEIPT_SHA) if is_r3 else (r2.R1_CONTROL,r2.R1_RECEIPT_SHA)
        if (c.get('predecessor_receipt_sha256') != pred_sha or
                c.get('predecessor_control_id') != pred_id or not c.get('predecessor_receipt') or
                not c.get('retained_receipt') or not all(re.fullmatch('[a-f0-9]{64}',c.get(k,'')) for k in
                ('predecessor_receipt_sha256','initial_bundle_sha256','initial_timer_sha256','fresh_data_sha256'))):
            raise ValueError('missing operator source or predecessor binding for '+c['session'])
    return c


def save_bindings(path,c,*names):
    """Merge only this operation's immutable fields beside concurrent child writers."""
    with path.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        latest=read_receipt(path)
        for key in ('session','account','approval','run_id','start_epoch',*names):
            if key in latest and latest[key] != c[key]:
                raise ValueError('local campaign binding changed: '+key)
        latest.update({key:c[key] for key in names})
        write_receipt(path,latest)


def stack(cf, name):
    try:
        obj,=cf.describe_stacks(StackName=name)['Stacks']
        return obj
    except ClientError as exc:
        err=exc.response['Error']
        if err['Code']=='ValidationError' and 'does not exist' in err['Message']:
            return None
        raise


def wait_stack(cf, sid, desired):
    cf.get_waiter(desired).wait(StackName=sid,WaiterConfig={'Delay':5,'MaxAttempts':480})


def owned(cf, sid, c, component):
    obj=stack(cf,sid)
    if not obj or not all({t['Key']:t['Value'] for t in obj['Tags']}.get(k)==v
                          for k,v in owned_tags(c,component).items()):
        raise ValueError('missing or foreign '+component+' stack')
    return obj


def create(cf, name, c, component, body, params, *, request=None, pinned=None):
    tags=owned_tags(c,component)
    prev=stack(cf,name)
    if pinned and (not prev or prev['StackId'] != pinned):
        raise ValueError('bound '+component+' stack generation is missing or replaced')
    if prev:
        obj=owned(cf,prev['StackId'],c,component)
        if {p['ParameterKey']:p['ParameterValue'] for p in obj.get('Parameters',[])} != params:
            raise ValueError('existing component has different parameters')
        original=cf.get_template(StackName=obj['StackId'],TemplateStage='Original')['TemplateBody']
        expected = json.loads(body) if isinstance(original,dict) and body.lstrip().startswith('{') else body
        if original != expected:
            raise ValueError('existing component template changed')
        return obj['StackId']
    if request is not None:
        if (request['StackName'] != name or request['TemplateBody'] != body or
                {r['Key']:r['Value'] for r in request['Tags']} != tags or
                {r['ParameterKey']:r['ParameterValue'] for r in request['Parameters']} != params):
            raise ValueError('prepared stack request differs from registered component')
        return cf.create_stack(**request)['StackId']
    return cf.create_stack(StackName=name, TemplateBody=body,
        Capabilities=['CAPABILITY_NAMED_IAM'], OnFailure='ROLLBACK',
        ClientRequestToken=f"{component}-{c['session']}-{c['start_epoch']}",
        Parameters=[{'ParameterKey':k,'ParameterValue':v} for k,v in params.items()],
        Tags=[{'Key':k,'Value':v} for k,v in tags.items()])['StackId']


def cleanup_archive(*, reproducible=False):
    stream=BytesIO()
    # Only version-controlled program inputs and explicitly selected reviewed source;
    # never package runtime evidence, credentials or private notes.
    dirs = [HERE/'foundation', HERE/'managed-data', HERE/'application', HERE/'coordinator',
            HERE/'bootstrap', ROOT/'platform/live-lab/scripts', ROOT/'platform/live-lab/terraform']
    include = {'.py','.sh','.yaml','.yml','.tf','.hcl','.json'}
    files = {HERE/'control.py', HERE/'budget.py'}
    if reproducible:
        # The hosted worker dispatches these three helpers. Keep the frozen
        # source independent of edits to operator-only experiment drivers.
        files.update(HERE/name for name in (
            'coordinator/buildspec.yml', 'coordinator/cleanup.py', 'coordinator/repair_bootstrap.py',
            'coordinator/render_timer.py', 'coordinator/timer.yaml', 'coordinator/storage.yaml',
            'coordinator/cleanup-access.yaml',
            'coordinator/tagged_job_template.py', 'bootstrap/transport.yaml',
            'foundation/guard.py', 'foundation/template.yaml', 'application/iam.py',
            'managed-data/adapter.py', 'managed-data/contract.py', 'managed-data/jobs.py',
            'managed-data/teardown.py', 'managed-data/managed_runtime.py', 'managed-data/jars.lock.json',
            'managed-data/stack.yaml',
        ))
        dirs = []
    for directory in dirs:
        for p in directory.rglob('*'):
            parts=p.relative_to(directory).parts
            if (any(name in {'.terraform','__pycache__','tests','evidence','.pytest_cache'} for name in parts)
                    or p.name.startswith('test_') or p.suffix not in include or not p.is_file()):
                continue
            if not p.resolve().is_relative_to(ROOT):
                raise ValueError('cleanup dependency escapes checkout')
            files.add(p)
    with ZipFile(stream,'w',compression=ZIP_DEFLATED) as z:
        entries = [(p, str(p.relative_to(ROOT))) for p in sorted(files)]
        entries.append((HERE/'coordinator/buildspec.yml','buildspec.yml'))
        for p, name in entries:
            if reproducible:
                z.writestr(ZipInfo(name), p.read_bytes(), compress_type=ZIP_DEFLATED)
            else:
                z.write(p, name)
    return stream.getvalue()


def fresh_source():
    from coordinator.tagged_job_template import fresh_template, render
    from coordinator.render_timer import render as timer_template
    reviewed = fresh_template()
    raw = cleanup_archive(reproducible=True)
    with ZipFile(BytesIO(raw)) as archive:
        prefix = 'platform/recovery-drill/'
        for name in ('control.py','budget.py','managed-data/adapter.py', 'coordinator/tagged_job_template.py',
                     'coordinator/cleanup.py', 'coordinator/buildspec.yml'):
            if archive.read(prefix+name) != (HERE/name).read_bytes():
                raise ValueError('fresh cleanup source changed during packaging: '+name)
        if (render(archive.read(prefix+'managed-data/stack.yaml')) != reviewed or
                archive.read('buildspec.yml') != archive.read(prefix+'coordinator/buildspec.yml')):
            raise ValueError('unexpected fresh cleanup archive')
    return raw, {'initial_bundle_sha256': hashlib.sha256(raw).hexdigest(),
                 'initial_timer_sha256': hashlib.sha256(timer_template(HERE/'coordinator').encode()).hexdigest(),
                 'fresh_data_sha256': hashlib.sha256(reviewed).hexdigest()}


def storage_template(c):
    body = (HERE/'coordinator/storage.yaml').read_text()
    if 'initial_bundle_sha256' in c:
        # The regional S3 CreateBucket operation arbitrates between competing
        # fresh control stacks, even when both ListStacks preflights saw none.
        from coordinator.render_timer import Loader
        import yaml
        template = yaml.load(body, Loader=Loader)
        template['Resources']['StateBucket']['Properties']['BucketName'] = budget_bucket(c)
        return json.dumps(template, separators=(',', ':'))
    return body


def budget_bucket(c):
    return f"drill-control-active-{c['account']}-{REGION}"


def verify_retained(client, fresh, item, summaries):
    """Read-only exception for the November 24 audit control and its exact generations."""
    from coordinator import cleanup as guard
    old = read_receipt(Path(fresh['retained_receipt']))
    cf = client.client('cloudformation')
    name = 'drill-control-example-ab-261124'
    sid = f"arn:aws:cloudformation:{REGION}:{fresh['account']}:stack/{name}/00000000-0000-4000-8000-000000000001"
    guard.require((old['session'], old['account'], old['control_id'], item['StackId'], item['StackName']) ==
                  ('example-ab-261124', fresh['account'], sid, sid, name) and
                  fresh['session'] in (r2.R1,R2_SESSION,R3_SESSION) and fresh['run_id'] == 'pair01', 'unexpected retained control')
    control = owned(cf,sid,old,'control')
    guard.require(control['StackId'] == sid and control['StackName'] == name and
                  control['StackStatus'] == 'CREATE_COMPLETE' and
                  guard.fields(control['Outputs'],'OutputKey','OutputValue') ==
                  {'Registry':name, 'StateBucket':old['bucket']} and
                  guard.physical(cf,sid,'Registry','AWS::DynamoDB::Table') == name,
                  'retained control registry identity mismatch')
    row = table_for(old,client).get_item(Key={'session_id':old['session']},ConsistentRead=True)['Item']
    ctx = dict(old,start=old['start_epoch'])
    guard.verify_row(ctx,row)
    guard.checked_journal(row)
    guard.require(row['state'] == 'completed' and row['run_id'] == old['run_id'] and
                  row.get('children_admitted') is True and 'runner_dispatch' not in row and
                  row.get('runner_fence',{}).get('phase') in (None,'stopped','resumed'),
                  'retained campaign is incomplete or has an unresolved admission')
    if row.get('application_intent') or 'application_cleanup_token' in row:
        guard.require(row.get('application_intent') and re.fullmatch(guard.UUID, row.get('application_cleanup_completed',''))
                      and re.fullmatch(guard.UUID, row.get('application_cleanup_token','')) and
                      guard.receipt(client.client('s3'),ctx,'application',row['foundation_id']),
                      'retained application teardown is unverified')
    else:
        guard.require(not any(k in row for k in ('application_steps','workload_steps','application_cleanup_completed')),
                      'retained workload journal lacks application admission')
        guard.empty_state(client.client('s3'),ctx)
    for component,(prefix,_) in guard.COMPONENTS.items():
        current = row[component+'_id']
        pinned = old['stack_id' if component == 'foundation' else component+'_id']
        ids = {current}
        repair = row.get(component+'_repair')
        if repair is not None:
            guard.require(component in ('bootstrap','managed_data') and repair['phase'] == 'bound' and
                          repair['new_id'] == current and repair['old_id'] != current and
                          repair['foundation_id'] == row['foundation_id'] and repair.get('delete_event'),
                          'unresolved retained repair')
            ids.add(repair['old_id'])
        physical_name = 'drill-'+prefix+'-'+old['session']
        history = [s for s in summaries if s['StackName'] == physical_name]
        guard.require(row[component+'_intent'] is True and pinned in ids and
                      {s['StackId'] for s in history} == ids and
                      all(s['StackStatus'] == 'DELETE_COMPLETE' for s in history) and
                      guard.describe(cf,physical_name) is None, 'unresolved retained '+component+' generations')
        for generation in ids:
            deleted = guard.describe(cf,generation)
            guard.require(deleted and deleted['StackStatus'] == 'DELETE_COMPLETE' and
                          deleted.get('DeletionMode') != 'FORCE_DELETE_STACK', 'missing retained deletion evidence')
            guard.verify_stack(ctx,component,deleted,generation)
            guard.validate_parameters(ctx,row,component,deleted)
            resources = guard.stack_resources(cf,generation)
            guard.require(resources and all(r['ResourceStatus'] == 'DELETE_COMPLETE' or
                          (not r.get('PhysicalResourceId') and r['ResourceStatus'] == 'CREATE_FAILED')
                          for r in resources), 'retained physical resource or missing inventory')


def check_campaigns(client,c, *, initial=False):
    cf = client.client('cloudformation')
    summaries = [s for page in cf.get_paginator('list_stacks').paginate() for s in page['StackSummaries']]
    if c['session'] == r2.R1 and not c.get('control_id') and any(
            s['StackName'] == 'drill-control-'+r2.R1 and s['StackStatus'] == 'DELETE_COMPLETE' for s in summaries):
        raise ValueError('first campaign generation is spent')
    for item in summaries:
        if not item['StackName'].startswith('drill-control-') or item['StackStatus'] == 'DELETE_COMPLETE':
            continue
        if item['StackId'] == c.get('control_id') and item['StackName'] == 'drill-control-'+c['session']:
            continue
        if item['StackName'] == 'drill-control-example-ab-261124' and c.get('retained_receipt'):
            verify_retained(client,c,item,summaries)
        elif not initial and item['StackName'] == 'drill-control-'+c['session'] and 'control_id' not in c:
            # Recover only a create with this receipt's original identity.
            owned(cf,item['StackId'],c,'control')
        else:
            raise ValueError('existing recovery campaign: '+item['StackName'])
    if c['session'] == R3_SESSION:
        validate_identity(c,preview=initial)
        return r3.verify(client,c,summaries,initial=initial,now=time.time())
    if c['session'] == R2_SESSION:
        validate_identity(c)
        return r2.verify(client,c,summaries,initial=initial,now=time.time())


def arm(client,c,path, *, storage_only=False):
    data = None
    if c.get('session') in (r2.R1,R2_SESSION,R3_SESSION) and (c.get('run_id') != 'pair01' or
            not all(c.get(k) for k in ('initial_bundle_sha256','initial_timer_sha256','fresh_data_sha256'))):
        raise ValueError('fresh campaign requires the approved run and source pins')
    if 'initial_bundle_sha256' in c:
        data, pins = fresh_source()
        if not pins.items() <= c.items():
            raise ValueError('fresh cleanup or managed-data source changed since approval')
    if not c['start_epoch'] <= time.time() < deadlines(c['start_epoch'])[0]:
        raise ValueError('outside the original work window')
    approval = check_campaigns(client,c)
    if c['session'] in (R2_SESSION,R3_SESSION):
        admission = r3 if c['session']==R3_SESSION else r2
        admission.window(c,time.time(),armed='timer_id' in c)
    cf,s3,db=(client.client('cloudformation'),client.client('s3'),client.resource('dynamodb'))
    sid=create(cf,'drill-control-'+c['session'],c,'control',storage_template(c),
               {'SessionId':c['session'],'ExpectedAccount':c['account']}, pinned=c.get('control_id'))
    c['control_id']=sid
    save_bindings(path,c,'control_id')
    wait_stack(cf,sid,'stack_create_complete')
    st=owned(cf,sid,c,'control')
    out={o['OutputKey']:o['OutputValue'] for o in st['Outputs']}
    if data is not None and (out['StateBucket'] != budget_bucket(c) or out['Registry'] != 'drill-control-'+c['session']):
        raise ValueError('unexpected budget bucket or registry')
    c['bucket']=out['StateBucket']
    save_bindings(path,c,'bucket')
    if storage_only:
        print('coordinator storage ready',sid,flush=True)
        return
    table=db.Table(out['Registry'])
    key={'session_id':c['session']}
    record=table.get_item(Key=key,ConsistentRead=True).get('Item')
    if record is None:
        data=data or cleanup_archive()
        version=s3.put_object(Bucket=c['bucket'],Key='control/cleanup.zip',Body=data,
                    ExpectedBucketOwner=c['account'],ServerSideEncryption='AES256')['VersionId']
        record={**key,'start_epoch':c['start_epoch'],'run_id':c['run_id'],'account':c['account'],
                'approval':c['approval'],'bundle_version':version,'bundle_sha256':hashlib.sha256(data).hexdigest(),
                'state':'preparing'}
        if c['session'] in (R2_SESSION,R3_SESSION):
            record.update({k:c[k] for k in ('control_id','predecessor_control_id','predecessor_receipt_sha256')})
            record['r3_admission_cost' if c['session']==R3_SESSION else 'r2_admission_cost'] = approval
            if c['session']==R3_SESSION:
                record.update({k:c[k] for k in ('initial_timer_sha256','fresh_data_sha256')})
        table.put_item(Item=record,ConditionExpression='attribute_not_exists(session_id)')
    if (record['start_epoch'],record['approval'],record['run_id'],record['account'],record['session_id']) != (
            c['start_epoch'],c['approval'],c['run_id'],c['account'],c['session']):
        raise ValueError('registry belongs to another campaign')
    if c['session']==R3_SESSION and any(record.get(k) != c[k] for k in ('initial_timer_sha256','fresh_data_sha256')):
        raise ValueError('R3 registered source pins differ')
    if c['session'] in (R2_SESSION,R3_SESSION) and any(record.get(k) != c[k] for k in
            ('control_id','predecessor_control_id','predecessor_receipt_sha256')):
        raise ValueError('registered campaign lineage differs from the protected receipt')
    if record['state'] not in ('preparing','armed'):
        raise ValueError('cleanup has started')
    if 'initial_bundle_sha256' in c:
        version=record['bundle_version']
        if (not version or version == 'null' or record['bundle_sha256'] != c['initial_bundle_sha256'] or
                c.get('bundle_version',version) != version):
            raise ValueError('registered source differs from initial approval')
        obj=s3.get_object(Bucket=c['bucket'],Key='control/cleanup.zip',VersionId=version,ExpectedBucketOwner=c['account'])
        with obj['Body'] as stream:
            if obj['VersionId'] != version or obj['ContentLength'] != len(data) or stream.read(len(data)+1) != data:
                raise ValueError('pinned S3 source differs from approved bytes')
        c['bundle_sha256']=record['bundle_sha256']
    c['bundle_version']=record['bundle_version']
    from coordinator.render_timer import render
    timer=render(HERE/'coordinator')
    if 'initial_timer_sha256' in c and hashlib.sha256(timer.encode()).hexdigest() != c['initial_timer_sha256']:
        raise ValueError('timer template changed since approval')
    params={'SessionId':c['session'],'ExpectedAccount':c['account'],'ApprovalId':c['approval'],
            'StartEpoch':str(c['start_epoch']),'Bucket':c['bucket'],'BundleVersion':record['bundle_version'],
            'ScheduleExpression':expected_schedule(c['start_epoch'])}
    if c['session'] in (R2_SESSION,R3_SESSION):
        admission = r3 if c['session']==R3_SESSION else r2
        admission.window(c,time.time(),armed='timer_id' in c)
    timer_id=create(cf,'drill-timer-'+c['session'],c,'timer',timer,params,pinned=c.get('timer_id'))
    c['timer_id']=timer_id
    save_bindings(path,c,'timer_id','bundle_version',*(['bundle_sha256'] if 'bundle_sha256' in c else []))
    wait_stack(cf,timer_id,'stack_create_complete')
    if c['session'] in (R2_SESSION,R3_SESSION):
        binding_key = 'r3_timer' if c['session']==R3_SESSION else 'r2_timer'
        from coordinator.cleanup import physical
        iam = f"arn:aws:iam::{c['account']}:role/"
        binding = dict(id=timer_id,scheduler_role=iam+physical(cf,timer_id,'TimerRole','AWS::IAM::Role'),
                       cleanup_role=iam+physical(cf,timer_id,'CleanupRole','AWS::IAM::Role'))
        if record['state']=='preparing':
            table.update_item(Key=key,UpdateExpression='SET '+binding_key+'=:b',
                ConditionExpression='#s=:p AND control_id=:c AND predecessor_receipt_sha256=:sha AND '
                                    f'bundle_version=:v AND (attribute_not_exists({binding_key}) OR {binding_key}=:b)',
                ExpressionAttributeNames={'#s':'state'},ExpressionAttributeValues={':p':'preparing',':b':binding,
                ':c':sid,':sha':c['predecessor_receipt_sha256'],':v':c['bundle_version']})
        elif record.get(binding_key) != binding:
            raise ValueError('armed timer generation changed')
    if record['state']=='preparing':
        verify_cloud_timer(c,client,expected_state='preparing')
        cb=client.client('codebuild')
        smoke=cb.start_build(projectName='drill-cleanup-'+c['session'],
            sourceVersion=c['bundle_version'],timeoutInMinutesOverride=5,
            environmentVariablesOverride=[{'name':'DRILL_PROBE_ONLY','value':'yes','type':'PLAINTEXT'}],
            idempotencyToken='smoke-'+c['session'])['build']['id']
        print('cleanup identity probe',smoke,flush=True)
        while True:
            build,=cb.batch_get_builds(ids=[smoke])['builds']
            if build['buildStatus']!='IN_PROGRESS':
                break
            if time.time() >= deadlines(c['start_epoch'])[0]:
                raise ValueError('work window expired during cleanup probe')
            time.sleep(5)
        if (build['buildStatus']!='SUCCEEDED' or build['id'] != smoke or
                build['projectName'] != 'drill-cleanup-'+c['session'] or build['sourceVersion'] != c['bundle_version']):
            raise ValueError('cloud cleanup identity probe failed '+smoke)
        table.update_item(Key=key,UpdateExpression='SET #s=:armed, cleanup_smoke=:smoke',
            ConditionExpression='#s=:prep',ExpressionAttributeNames={'#s':'state'},
            ExpressionAttributeValues={':armed':'armed',':prep':'preparing',':smoke':smoke})
    verify_cloud_timer(c,client)
    print('absolute cloud deadline armed',expected_schedule(c['start_epoch']))


def table_for(c,client):
    return client.resource('dynamodb').Table('drill-control-'+c['session'])


def record_value(c,client,field,value, *, require_armed=True):
    table=table_for(c,client)
    values={':v':value,':t':c['start_epoch'],':a':c['approval'],':account':c['account'],
            ':run':c['run_id'],':bundle':c['bundle_version']}
    condition=('start_epoch=:t AND approval=:a AND #account=:account AND run_id=:run AND bundle_version=:bundle '
               'AND (attribute_not_exists(#f) OR #f=:v)')
    names={'#f':field,'#account':'account'}
    if require_armed:
        values[':armed']='armed'
        condition+=' AND #s=:armed'
        names['#s']='state'
    return table.update_item(Key={'session_id':c['session']}, UpdateExpression='SET #f=:v',
        ConditionExpression=condition,ExpressionAttributeNames=names,ExpressionAttributeValues=values,
        ReturnValues='ALL_NEW')['Attributes']


def foundation(client,c,path,profile):
    if c['session'] in (R2_SESSION,R3_SESSION):
        check_campaigns(client,c)
    verify_cloud_timer(c,client)
    registration=table_for(c,client).get_item(Key={'session_id':c['session']},ConsistentRead=True)['Item']
    smoke=registration.get('scheduler_smoke','')
    if not re.fullmatch(re.escape('drill-cleanup-'+c['session'])+r':[a-f0-9-]{36}',smoke):
        raise ValueError('verify actual scheduled cleanup delivery before foundation')
    args=['python3',str(HERE/'foundation/guard.py'),'prepare','--account',c['account'],
          '--session-id',c['session'],'--approval-id',c['approval'],'--profile',profile,
          '--session-start-epoch',str(c['start_epoch']),'--az-a','ap-northeast-2a','--az-b','ap-northeast-2c','--az-c','ap-northeast-2b']
    params=json.loads(subprocess.check_output(args))
    cf=client.client('cloudformation')
    cf.validate_template(TemplateBody=params['TemplateBody'])
    verify_cloud_timer(c,client)
    if c['session'] in (R2_SESSION,R3_SESSION):
        admission = r3 if c['session']==R3_SESSION else r2
        admission.window(c,time.time(),armed=True)
    registration=record_value(c,client,'foundation_intent',True)
    sid=create(cf,params['StackName'],c,'foundation',params['TemplateBody'],
               {p['ParameterKey']:p['ParameterValue'] for p in params['Parameters']},request=params,
               pinned=registration.get('foundation_id') or c.get('stack_id'))
    record_value(c,client,'foundation_id',sid)
    c['stack_id']=sid
    save_bindings(path,c,'stack_id')
    print('foundation provisioning',sid,flush=True)
    wait_stack(cf,sid,'stack_create_complete')
    print('foundation ready',sid)


def archive_control(client,c,path):
    cf=client.client('cloudformation')
    s3=client.client('s3')
    st=owned(cf,c['control_id'],c,'control')
    if st['StackStatus']=='DELETE_COMPLETE':
        return
    if st['StackStatus']=='ROLLBACK_COMPLETE' and 'bucket' not in c and 'timer_id' not in c:
        from coordinator import cleanup as guard
        resources=guard.stack_resources(cf,c['control_id'])
        guard.require(resources and all(r['ResourceStatus']=='DELETE_COMPLETE' or
                      (r['ResourceStatus']=='CREATE_FAILED' and not r.get('PhysicalResourceId'))
                      for r in resources), 'control storage rollback retained a resource')
        cf.delete_stack(StackName=c['control_id'])
        wait_stack(cf,c['control_id'],'stack_delete_complete')
        return
    out={o['OutputKey']:o['OutputValue'] for o in st['Outputs']}
    if out['StateBucket']!=c['bucket']:
        raise ValueError('control bucket identity mismatch')
    table=table_for(c,client)
    row=table.get_item(Key={'session_id':c['session']},ConsistentRead=True).get('Item',{})
    pristine=not any(row.get(k) for k in ('foundation_intent','children_admitted','application_policy_intent'))
    if row.get('state','preparing')!='completed' and not (pristine and row.get('state','preparing')=='preparing'):
        raise ValueError('finish campaign cleanup first')
    # Treat a missing local timer ID as ambiguous until its deterministic name is checked.
    timer=stack(cf,c.get('timer_id','drill-timer-'+c['session']))
    if timer and timer['StackStatus']!='DELETE_COMPLETE':
        timer=owned(cf,timer['StackId'],c,'timer')
        cf.delete_stack(StackName=timer['StackId'])
        wait_stack(cf,timer['StackId'],'stack_delete_complete')
    version_args={'Bucket':c['bucket'],'ExpectedBucketOwner':c['account']}
    if s3.get_bucket_versioning(**version_args).get('Status')!='Enabled':
        raise ValueError('unexpected state bucket versioning')
    versions=[]
    markers=[]
    for page in s3.get_paginator('list_object_versions').paginate(**version_args):
        versions.extend(page.get('Versions',[]))
        markers.extend(page.get('DeleteMarkers',[]))
    prefix='runs/'+c['session']+'/'
    objects=versions+markers
    if any(r['Key']!='control/cleanup.zip' and not r['Key'].startswith(prefix) for r in objects):
        raise ValueError('foreign object in scoped bucket')
    for r in versions:
        if r['IsLatest'] and r['Key'] in (prefix+'application/teardown.json',prefix+'managed-data/teardown.json'):
            target=path.parent/(c['session']+'-'+r['Key'].split('/')[-2]+'-teardown.json')
            target.write_bytes(s3.get_object(**version_args,Key=r['Key'],VersionId=r['VersionId'])['Body'].read())
    if row:
        c['terminal_registry']=json.loads(json.dumps(row,default=str))
    write_receipt(path,c)
    # Preserve the terminal record locally before removing any object version.
    for offset in range(0,len(objects),1000):
        batch=objects[offset:offset+1000]
        result=s3.delete_objects(**version_args,Delete={'Objects':[
            {'Key':r['Key'],'VersionId':r['VersionId']} for r in batch]})
        if result.get('Errors'):
            raise ValueError('control bucket cleanup incomplete')
    cf.delete_stack(StackName=c['control_id'])
    wait_stack(cf,c['control_id'],'stack_delete_complete')
    print('control stacks and versioned state bucket removed; private receipt',path)


def close(client,c, *, wait=False):
    table=table_for(c,client)
    key={'session_id':c['session']}
    row=table.get_item(Key=key,ConsistentRead=True)['Item']
    from coordinator import cleanup as guard
    guard.verify_row(dict(c,start=c['start_epoch']),row)
    if row['state']=='completed':
        return
    version=c['bundle_version']
    cb=client.client('codebuild')
    name='drill-cleanup-'+c['session']

    def status(build_id):
        guard.require(re.fullmatch(re.escape(name)+':'+guard.UUID,build_id),'foreign cleanup build ID')
        build,=cb.batch_get_builds(ids=[build_id])['builds']
        guard.require((build['id'],build['projectName'],build['sourceVersion']) == (build_id,name,version),
                      'cleanup build identity or source changed')
        return build['buildStatus']

    previous=row.get('close_build')
    if not previous or status(previous) not in ('IN_PROGRESS','SUCCEEDED'):
        table.update_item(Key=key,UpdateExpression='SET #s=:clean',
            ConditionExpression='#s IN (:armed,:clean) AND bundle_version=:v AND start_epoch=:t',
            ExpressionAttributeNames={'#s':'state'},ExpressionAttributeValues={
                ':armed':'armed',':clean':'cleaning',':v':version,':t':c['start_epoch']})
        # Concurrent closes and a lost StartBuild reply rejoin the same dispatch.
        token=hashlib.sha256(f"{c['session']}/{version}/{previous or 'first'}".encode()).hexdigest()
        build_id=cb.start_build(projectName=name,sourceVersion=version,idempotencyToken=token)['build']['id']
        guard.require(re.fullmatch(re.escape(name)+':'+guard.UUID,build_id),'foreign cleanup build ID')
        values={':clean':'cleaning',':v':version,':id':build_id}
        prior='attribute_not_exists(close_build)'
        if previous:
            prior='close_build=:prev'
            values[':prev']=previous
        try:
            table.update_item(Key=key,UpdateExpression='SET close_build=:id',
                ConditionExpression=f'#s=:clean AND bundle_version=:v AND ({prior} OR close_build=:id)',
                ExpressionAttributeNames={'#s':'state'},ExpressionAttributeValues=values)
        except ClientError as exc:
            if exc.response['Error']['Code'] != 'ConditionalCheckFailedException' or (
                    table.get_item(Key=key,ConsistentRead=True)['Item']['state'] != 'completed'):
                raise
    else:
        build_id=previous
    print('cleanup build',build_id,flush=True)
    if wait:
        until=time.monotonic()+7600
        result=status(build_id)
        while result=='IN_PROGRESS' and time.monotonic()<until:
            time.sleep(10)
            result=status(build_id)
        guard.require(result=='SUCCEEDED' and table.get_item(Key=key,ConsistentRead=True)['Item']['state']=='completed',
                      'cleanup incomplete: '+build_id+' '+result)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action',choices=['plan','r2-check','r3-check','stage-control','arm','foundation','status','close','archive'])
    parser.add_argument('--receipt',type=Path)
    parser.add_argument('--profile',default='recovery-example')
    parser.add_argument('--account')
    parser.add_argument('--session')
    parser.add_argument('--approval')
    parser.add_argument('--run-id',default='paired01')
    parser.add_argument('--usdkrw',type=int,default=1600)
    parser.add_argument('--predecessor-receipt',type=Path,help='archived first November 30 operator receipt')
    parser.add_argument('--retained-receipt',type=Path,help='private November 24 control receipt for read-only admission proof')
    parser.add_argument('--expected-bundle-sha256',help='pin the fresh plan output before staging control')
    parser.add_argument('--expected-timer-sha256',help='pin the exact rendered R3 timer before staging control')
    parser.add_argument('--bundle-out',type=Path,help='save the exact planned cleanup ZIP in a new private file')
    parser.add_argument('--wait',action='store_true',help='wait for the physical cleanup build and terminal registry')
    args=parser.parse_args()
    os.umask(0o077)
    if args.action=='plan':
        result=estimate(args.usdkrw)
        raw,pins=fresh_source()
        result.update(pins)
        if args.bundle_out:
            with args.bundle_out.open('xb') as frozen:
                frozen.write(raw)
        print(json.dumps(result,indent=2))
        return 0 if result['within_budget'] else 2
    if args.receipt is None:
        parser.error('supply --receipt in the private evidence directory')
    client=boto3.Session(profile_name=args.profile,region_name=REGION)
    account=client.client('sts').get_caller_identity()['Account']
    if account != R2_ACCOUNT:
        raise ValueError('public campaign controls are pinned to the synthetic example account')
    if args.action == 'r2-check' and args.session != R2_SESSION:
        parser.error('r2-check requires the exact R2 session')
    if args.action == 'r3-check' and args.session != R3_SESSION:
        parser.error('r3-check requires the exact R3 session')
    if args.predecessor_receipt is not None and args.session not in (R2_SESSION,R3_SESSION):
        parser.error('--predecessor-receipt requires an approved successor session')
    if args.action in ('r2-check','r3-check','stage-control','arm') and not args.receipt.exists():
        if not all((args.account,args.session,args.approval)) or account!=args.account:
            parser.error('supply the approved --account, --session and --approval')
        if not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,39}',args.run_id):
            parser.error('invalid run id')
        c={'session':args.session,'account':account,'approval':args.approval,'run_id':args.run_id,
           'usdkrw':args.usdkrw}
        if args.session == R3_SESSION:
            if args.action not in ('r3-check','stage-control'):
                parser.error('R3 must start with stage-control')
            if not (args.predecessor_receipt and args.expected_bundle_sha256 and args.expected_timer_sha256):
                parser.error('R3 requires the predecessor receipt and expected bundle and timer digests')
            predecessor = args.predecessor_receipt.absolute()
            c.update(r3.lineage(r3.load_archive(predecessor)))
            if args.retained_receipt and str(args.retained_receipt.absolute()) != c['retained_receipt']:
                raise ValueError('unexpected retained receipt path')
        elif args.session == R2_SESSION:
            if args.predecessor_receipt is None or not args.expected_bundle_sha256:
                parser.error('R2 requires --predecessor-receipt and --expected-bundle-sha256')
            predecessor = args.predecessor_receipt.absolute()
            first,sha,_ = r2.load_first(predecessor)
            c.update(r2.identity_fields(first,sha),predecessor_receipt=str(predecessor))
            if args.retained_receipt and str(args.retained_receipt.absolute()) != c['retained_receipt']:
                raise ValueError('unexpected retained receipt path')
        else:
            c['start_epoch'] = int(time.time())
        validate_identity(c,preview=args.session==R3_SESSION)
        if c['session']=='example-ab-261130' and c['run_id']!='pair01':
            parser.error('the November 30 campaign requires --run-id pair01')
        if args.retained_receipt is not None:
            c['retained_receipt']=str(args.retained_receipt.absolute())
        c.update(fresh_source()[1])
        if args.expected_bundle_sha256 is not None and args.expected_bundle_sha256 != c['initial_bundle_sha256']:
            raise ValueError('fresh cleanup ZIP differs from expected digest')
        if args.expected_timer_sha256 and args.expected_timer_sha256 != c['initial_timer_sha256']:
            raise ValueError('fresh timer differs from expected digest')
        approval = check_campaigns(client,c,initial=True)
        if args.action in ('r2-check','r3-check'):
            print(json.dumps(approval,indent=2))
            return 0
        if args.session == R3_SESSION:
            c['start_epoch'] = int(time.time())
            validate_identity(c)
        write_receipt(args.receipt,c,initial=True)
    c=read_receipt(args.receipt)
    if c['session'] in (R2_SESSION,R3_SESSION) and args.predecessor_receipt and (
            str(args.predecessor_receipt.absolute()) != c.get('predecessor_receipt') or args.run_id != c['run_id']):
        raise ValueError('supplied predecessor or run differs from receipt')
    if ((args.session and args.session != c['session']) or (args.account and args.account != c['account']) or
            (args.approval and args.approval != c['approval']) or
            (args.expected_timer_sha256 and args.expected_timer_sha256 != c.get('initial_timer_sha256')) or
            (args.expected_bundle_sha256 and args.expected_bundle_sha256 != c.get('initial_bundle_sha256'))):
        raise ValueError('supplied identity or source approval differs from receipt')
    if account!=c['account']:
        raise ValueError('SSO identity differs from original campaign')
    if args.action in ('r2-check','r3-check'):
        _,pins = fresh_source()
        if not pins.items() <= c.items():
            raise ValueError('fresh campaign source drift')
        print(json.dumps(check_campaigns(client,c),indent=2))
    elif args.action in ('stage-control','arm'):
        arm(client,c,args.receipt,storage_only=args.action=='stage-control')
    elif args.action=='foundation':
        foundation(client,c,args.receipt,args.profile)
    elif args.action=='status':
        print(json.dumps(table_for(c,client).get_item(Key={'session_id':c['session']},ConsistentRead=True).get('Item'),default=str))
    elif args.action=='close':
        close(client,c,wait=args.wait)
    elif args.action=='archive':
        archive_control(client,c,args.receipt)
    return 0


if __name__=='__main__':
    sys.exit(main())
