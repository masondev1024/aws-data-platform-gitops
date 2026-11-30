"""Start only the reviewed component templates in the registered campaign."""
import argparse
import fcntl
import hashlib
import json
import os
from pathlib import Path
import subprocess

import boto3
from campaign import HERE, create, owned, read_receipt, record_value, table_for, wait_stack, write_receipt
from control import REGION, verify_cloud_timer
from coordinator import cleanup as guard
from coordinator.tagged_job_template import fresh_template


def local(*args, profile=None):
    env=os.environ.copy()
    for key in ('AWS_ACCESS_KEY_ID','AWS_SECRET_ACCESS_KEY','AWS_SESSION_TOKEN'):
        env.pop(key,None)
    if profile:
        env['AWS_PROFILE']=profile
    return subprocess.check_output(['python3',*map(str,args)], env=env)


def ready(client,c):
    cf=client.client('cloudformation')
    ctx=dict(c,start=c['start_epoch'])
    row=table_for(c,client).get_item(Key={'session_id':c['session']},ConsistentRead=True)['Item']
    guard.verify_row(ctx,row)
    guard.checked_journal(row)
    guard.require(row['state']=='armed' and row['run_id']==c['run_id'] and
                  row['bundle_version']==c['bundle_version'],'campaign registration differs')
    stacks={}
    for field in guard.COMPONENTS:
        sid=c['stack_id' if field=='foundation' else field+'_id']
        guard.require(row.get(field+'_intent') is True and row.get(field+'_id')==sid,
                      'missing or different physical binding: '+field)
        stack=guard.describe(cf,sid)
        guard.require(stack and stack['StackStatus']=='CREATE_COMPLETE','stack is not ready: '+field)
        guard.verify_stack(ctx,field,stack,sid)
        guard.validate_parameters(ctx,row,field,stack)
        stacks[field]=sid
    verify_cloud_timer(c,client)
    return stacks


def start(args):
    c=read_receipt(args.receipt)
    client=boto3.Session(profile_name=args.profile,region_name=REGION)
    cf=client.client('cloudformation')
    verify_cloud_timer(c,client)
    if args.component=='ready':
        print(json.dumps(ready(client,c),sort_keys=True))
        return
    foundation=owned(cf,c['stack_id'],c,'foundation')
    if foundation['StackStatus']!='CREATE_COMPLETE':
        raise ValueError('foundation is not ready')
    s=c['session']
    values=json.loads(local(HERE/'foundation/guard.py','outputs','--account',c['account'],
          '--session-id',s,'--approval-id',c['approval'],'--stack-id',c['stack_id'],'--profile',args.profile))
    iam_args=('--account',c['account'],'--session',s,'--approval',c['approval'],'--bucket',c['bucket'],
              '--start-epoch',str(c['start_epoch']))
    req=None
    if args.component=='app-iam':
        tag,field='application-iam','application_policy'
        name='drill-app-iam-'+s
        body=local(HERE/'application/iam.py','render',*iam_args,profile=args.profile).decode()
        params={}
    elif args.component=='bootstrap':
        tag,field='bootstrap','bootstrap'
        name='drill-bootstrap-'+s
        body=(HERE/'bootstrap/transport.yaml').read_text()
        params={'SessionId':s,'ApprovalId':c['approval'],'ExpectedAccountId':c['account'],
                'CoordinatorBucket':c['bucket'],'RunnerInstanceId':values['RunnerInstanceId'],
                'RunnerRoleName':values['RunnerRoleName']}
        record_value(c,client,'children_admitted',True)
    else:
        tag,field='managed-data','managed_data'
        req=json.loads(local(HERE/'managed-data/adapter.py','prepare','--account',c['account'],
               '--session-id',s,'--approval-id',c['approval'],'--foundation-stack-id',c['stack_id'],
               '--run-id',c['run_id'],profile=args.profile))
        name,body=req['StackName'],req['TemplateBody']
        reviewed = fresh_template()
        if (name!='drill-managed-data-'+s or body.encode() != reviewed or
                ('fresh_data_sha256' in c and hashlib.sha256(reviewed).hexdigest() != c['fresh_data_sha256'])):
            raise ValueError('managed-data request differs from approved template or name')
        params={p['ParameterKey']:p['ParameterValue'] for p in req['Parameters']}
        record_value(c,client,'children_admitted',True)
    record_value(c,client,field+'_template_sha256',hashlib.sha256(body.encode()).hexdigest())
    verify_cloud_timer(c,client)
    row=record_value(c,client,field+'_intent',True)
    pinned=row.get(field+'_id') or c.get(field+'_id')
    sid=create(cf,name,c,tag,body,params,request=req,pinned=pinned)
    record_value(c,client,field+'_id',sid)
    with args.receipt.with_suffix('.lock').open('a') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        latest=read_receipt(args.receipt)
        if latest.get('stack_id')!=c['stack_id'] or latest.get(field+'_id',sid)!=sid:
            raise ValueError('local receipt changed campaign or component generation')
        latest[field+'_id']=sid
        write_receipt(args.receipt,latest)
    print(name,sid,flush=True)
    wait_stack(cf,sid,'stack_create_complete')
    if field=='application_policy':
        verify_cloud_timer(c,client)
        print(local(HERE/'application/iam.py','attach',*iam_args,
                    '--stack-id',c['stack_id'],'--policy-stack-id',sid,profile=args.profile).decode())
    print('ready',name)


if __name__=='__main__':
    cli=argparse.ArgumentParser(description=__doc__)
    cli.add_argument('component',choices=['app-iam','bootstrap','managed-data','ready'])
    cli.add_argument('--receipt',type=Path,required=True)
    cli.add_argument('--profile',default='recovery-example')
    os.umask(0o077)
    start(cli.parse_args())
