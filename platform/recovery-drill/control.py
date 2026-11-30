"""Identify the funded session, immutable cleanup job and absolute AWS-side timer."""
import json
import re
import time
from datetime import datetime, timezone

import boto3

from budget import deadlines, estimate

REGION = 'ap-northeast-2'
PROJECT = 'eks-kafka-recovery-drill'
R3_SESSION = 'example-r3-261130'
R3_APPROVAL = 'SS0-20261130-example-r3'
# Synthetic archive and ownership pins for the public offline example.
R2_ARCHIVE_OBSERVED = 1796007600
R2_RECEIPT_SHA = 'f0cce8cf24c4fc93de9d1a376e49a7f52bfa14556f5c28c904af7bb5fb4dd0ac'
R2_CONTROL = ('arn:aws:cloudformation:ap-northeast-2:000000000000:stack/'
              'drill-control-example-r2-261130/00000000-0000-4000-8000-000000000004')
R2_SESSION = 'example-r2-261130'
R2_APPROVAL = 'SS0-20261130-example-r2'
R2_START = 1795996800
R2_ACCOUNT = '000000000000'
R1_RECEIPT_SHA = '5b8e79e3808cdcfa8c767a3a824a9cdb326833e78f81c9eaa514f552ad1c35d2'
R1_CONTROL = ('arn:aws:cloudformation:ap-northeast-2:000000000000:stack/'
              'drill-control-example-ab-261130/00000000-0000-4000-8000-000000000003')


def validate_identity(c, *, preview=False):
    # An unknown dated campaign must never fall through to generic receipt validation.
    if re.fullmatch(r'[a-z0-9-]+-(?:ab|r[23])-[0-9]{6}', c['session']) and c['session'] not in (
            'example-ab-261124', 'example-ab-261130', R2_SESSION, R3_SESSION):
        raise ValueError('unrecognized archived campaign')
    if c['session'] == R3_SESSION or c['approval'] == R3_APPROVAL:
        if (c['session'], c['approval'], c['account'], c.get('run_id'), c['usdkrw']) != (
                R3_SESSION, R3_APPROVAL, R2_ACCOUNT, 'pair01', 1600):
            raise ValueError('wrong R3 session, approval, account, run or exchange rate')
        if 'start_epoch' in c or not preview:
            start = c.get('start_epoch')
            if type(start) is not int or start <= R2_ARCHIVE_OBSERVED or deadlines(start) != (start+21600,start+28800):
                raise ValueError('invalid R3 stage clock or cleanup allowance')
    if c['session'] == R2_SESSION or c['approval'] == R2_APPROVAL:
        if (c['session'], c['approval'], c['account'], c.get('run_id'), c.get('start_epoch'), c['usdkrw']) != (
                R2_SESSION, R2_APPROVAL, R2_ACCOUNT, 'pair01', R2_START, 1600):
            raise ValueError('wrong R2 identity, inherited clock or exchange rate')
    if not re.fullmatch(r'[a-z][a-z0-9-]{5,27}', c['session']):
        raise ValueError('invalid session')
    if not re.fullmatch(r'\d{12}', c['account']):
        raise ValueError('invalid account')
    if not re.fullmatch(r'SS0-[0-9]{8}-[A-Za-z0-9._-]{3,40}', c['approval']):
        raise ValueError('invalid approval')
    if not estimate(c['usdkrw'])['within_budget']:
        raise ValueError('campaign exceeds total KRW budget')


def expected_schedule(start):
    cutoff, _ = deadlines(start)
    stamp = datetime.fromtimestamp(cutoff, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')
    return 'at(' + stamp + ')'


def check_timer(c, schedule, project, registration, now, *, expected_state='armed'):
    validate_identity(c)
    account, session, start = c['account'], c['session'], c['start_epoch']
    cutoff, _ = deadlines(start)
    if not start <= now < cutoff:
        raise ValueError('outside the funded execution window')
    name = 'drill-cleanup-' + session
    project_arn = f'arn:aws:codebuild:{REGION}:{account}:project/{name}'
    target = schedule['Target']
    if not (schedule['State'] == 'ENABLED' and schedule['Name'] == name and
            schedule['ScheduleExpression'] == expected_schedule(start) and
            schedule['ScheduleExpressionTimezone'] == 'UTC' and
            schedule['FlexibleTimeWindow']['Mode'] == 'OFF' and
            target['Arn'] == 'arn:aws:scheduler:::aws-sdk:codebuild:startBuild' and
            json.loads(target['Input']) == {'ProjectName': name}):
        raise ValueError('cleanup schedule does not match the campaign')
    item = registration
    if (item['session_id']['S'], item['approval']['S'], int(item['start_epoch']['N']),
        item['account']['S'], item['state']['S']) != (session, c['approval'], start, account, expected_state):
        raise ValueError('durable campaign record differs or cleanup has started')
    version = item['bundle_version']['S']
    if session in (R2_SESSION, R3_SESSION):
        is_r3 = session == R3_SESSION
        predecessor, expected_sha = (R2_CONTROL,R2_RECEIPT_SHA) if is_r3 else (R1_CONTROL,R1_RECEIPT_SHA)
        archive_sha = item['predecessor_receipt_sha256']['S']
        control_id = item['control_id']['S']
        source_sha = item['bundle_sha256']['S']
        binding = item['r3_timer' if is_r3 else 'r2_timer']['M']
        timer_id = binding['id']['S']
        if is_r3:
            for field in ('initial_timer_sha256','fresh_data_sha256'):
                digest = item[field]['S']
                if not re.fullmatch('[0-9a-f]{64}',digest) or digest != c.get(field,digest):
                    raise ValueError('R3 registry source approval differs: '+field)
        timer_head = f'arn:aws:cloudformation:{REGION}:{account}:stack/drill-timer-{session}/'
        if is_r3 and (timer_id != c.get('timer_id') or version != c.get('bundle_version') or
                control_id != c.get('control_id') or not re.fullmatch(
                    re.escape(timer_head)+r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}',timer_id)):
            raise ValueError('R3 timer, control or bundle generation is unbound')
        if (timer_id != c.get('timer_id',timer_id) or
                version != c.get('bundle_version',version) or
                target['RoleArn'] != binding['scheduler_role']['S'] or
                project['serviceRole'] != binding['cleanup_role']['S']):
            raise ValueError('timer generation or bound IAM roles differ')
        prefix = f'arn:aws:cloudformation:{REGION}:{account}:stack/drill-control-{session}/'
        if (item['run_id'] != {'S':'pair01'} or item['predecessor_control_id'] != {'S':predecessor} or
                archive_sha != expected_sha or
                not re.fullmatch(r'[0-9a-f]{64}', source_sha) or
                not re.fullmatch(re.escape(prefix)+r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}', control_id) or
                c.get('control_id',control_id) != control_id or
                c.get('predecessor_receipt_sha256',archive_sha) != archive_sha or
                c.get('predecessor_control_id',predecessor) != predecessor or
                c.get('bucket') != f'drill-control-active-{account}-{REGION}'):
            raise ValueError('registry generation or predecessor differs')
    if 'initial_bundle_sha256' in c and (version != c['bundle_version'] or
            item['bundle_sha256']['S'] != c['initial_bundle_sha256']):
        raise ValueError('fresh cleanup route differs from approved source version or digest')
    if 'initial_bundle_sha256' in c or session in (R2_SESSION,R3_SESSION):
        expected_env = dict(DRILL_ACCOUNT=account, DRILL_SESSION=session, DRILL_APPROVAL=c['approval'],
                            DRILL_START=str(start), DRILL_BUCKET=c['bucket'])
        env = project['environment']['environmentVariables']
        if (schedule['Arn'] != f'arn:aws:scheduler:{REGION}:{account}:schedule/default/{name}' or
                target.get('RetryPolicy') != {'MaximumEventAgeInSeconds':600,'MaximumRetryAttempts':3} or
                len(env) != len(expected_env) or
                {v['name']:v['value'] for v in env if v.get('type','PLAINTEXT') == 'PLAINTEXT'} != expected_env):
            raise ValueError('fresh cleanup route differs from approved source, retry policy or environment')
    if not version or version == 'null' or not (
            project['arn'] == project_arn and project['sourceVersion'] == version and
            project['source']['type'] == 'S3' and
            project['source']['location'] == c['bucket'] + '/control/cleanup.zip' and
            project['source']['buildspec'] == 'buildspec.yml' and
            project['timeoutInMinutes'] == 120 and project['concurrentBuildLimit'] == 1):
        raise ValueError('cleanup project or its immutable source version differs')


def verify_application_watchdog(c):
    validate_identity(c)
    client = boto3.session.Session(region_name=REGION)
    verify_cloud_timer(c, client)


def verify_cloud_timer(c, client, *, expected_state='armed'):
    validate_identity(c)
    if client.client('sts').get_caller_identity()['Account'] != c['account']:
        raise ValueError('control account mismatch')
    name = 'drill-cleanup-' + c['session']
    registration = client.client('dynamodb').get_item(
        TableName='drill-control-' + c['session'], Key={'session_id': {'S': c['session']}},
        ConsistentRead=True).get('Item')
    if not registration:
        raise ValueError('campaign has no durable registration')
    schedule = client.client('scheduler').get_schedule(Name=name, GroupName='default')
    projects = client.client('codebuild').batch_get_projects(names=[name])['projects']
    if len(projects) != 1:
        raise ValueError('missing cleanup project')
    check_timer(c, schedule, projects[0], registration, int(time.time()), expected_state=expected_state)
    if 'initial_bundle_sha256' in c:
        from coordinator.cleanup import physical
        cf = client.client('cloudformation')
        timer = c['timer_id']
        head = f"arn:aws:cloudformation:{REGION}:{c['account']}:stack/drill-timer-{c['session']}/"
        if not re.fullmatch(re.escape(head)+r'[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12}',timer):
            raise ValueError('foreign timer generation')
        iam = f"arn:aws:iam::{c['account']}:role/"
        if (schedule['Target']['RoleArn'] != iam+physical(cf,timer,'TimerRole','AWS::IAM::Role') or
                projects[0]['serviceRole'] != iam+physical(cf,timer,'CleanupRole','AWS::IAM::Role')):
            raise ValueError('fresh cleanup route role differs from timer stack')
