"""Operator-side admission for the single approved November 30 successor."""
from datetime import date, timedelta
from decimal import Decimal, ROUND_CEILING
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from budget import CAP_KRW, CARD_ALLOWANCE, VAT, deadlines, estimate
from control import REGION, R2_SESSION, R2_START, R1_CONTROL, R1_RECEIPT_SHA
from coordinator import cleanup as guard

R1 = 'example-ab-261130'
RUN = 'pair01'
# Publication keeps a fixed evidence root and synthetic pins. Tests provision their own protected files.
EXAMPLE_ROOT = Path(__file__).resolve().parents[1] / 'example-evidence'
ARCHIVE = EXAMPLE_ROOT / 'r1.json'
EVIDENCE = EXAMPLE_ROOT / 'r1'
RETAINED_NAME = 'retained.json'
TEARDOWN_PINS = {
    'application':'dc84f21e59485fc7caf02934dd270895294bd612a0b4047e0764aadc8cfa0dd9',
    'managed-data':'85ba4c07e3c1547130b61e7a4f0ba0e1dca907f59518a2ad4c769d3b7975ea1e',
}
PINS = {
    'r2-cumulative-budget.json':'f1561f07e0a9241f2a2eb1992b24ed0a871804afc20ae1671ac23ae52260af16',
    'r1-terminal-registry.json':'a9aed5c7af85a20ad9baa7f14d9954c99f8085a5fe847a4a766df390a01bdff4',
    'r1-cloud-cleanup.json':'b7e7028eed6fbaa1e385ab3fc4ff44517283a1df3fca07817ec39181339e2146',
    'diagnostic/result.json': '53c3075c7d09ee66fec11acaab3bbd6925c746fb1fc6a1b0c322992d52af9d66',
    'app-plan-ssm.json': '6600cec77d4adb0fa501f9e767c6f59ea9689c29041ee5d0d44dddf38a98bbf7',
    'admit.log': '8d0471ef317a3f5aa825ac1e53934e54e7a6bc640e762eb246c6aea1d7ad637c',
    'application-steps/app-plan.json': '020d0956929fe8d4de496346e5f562a60b479a8dddddc92eb22bac99c8f8ea51',
    'application-steps/app-prepare.json': 'cbbae4ac886ea184e2ef62fc0d2defa8abd80890baa4120a5befc680209500fa',
    'cost-preflight.json': '6d75286bd8c8c52ff0fa53f1fe9f83fd4fe8ab22d7e9d86d1853f491acd97386',
}
STACKS = {'control':'control_id', 'timer':'timer_id', 'foundation':'stack_id', 'bootstrap':'bootstrap_id',
          'app-iam':'application_policy_id', 'managed-data':'managed_data_id'}
D = Decimal


def require(ok, message):
    if not ok:
        raise ValueError(message)


def private_bytes(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        st = os.fstat(f.fileno())
        require(stat.S_ISREG(st.st_mode) and stat.S_IMODE(st.st_mode) == 0o600 and st.st_uid == os.getuid()
                and 0 < st.st_size <= 1024*1024, 'expected private bounded evidence: '+path.name)
        raw = f.read(st.st_size+1)
        require(len(raw) == st.st_size, 'evidence changed while reading: '+path.name)
        return raw


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def archive(receipt, evidence):
    raw = private_bytes(receipt)
    c = json.loads(raw)
    require(digest(raw) == R1_RECEIPT_SHA and c['control_id'] == R1_CONTROL and c['start_epoch']==R2_START,
            'wrong archived first generation receipt')
    row = c.get('terminal_registry', {})
    require(row.get('state') == 'completed' and row.get('session_id') == R1 and row.get('run_id') == RUN and
            all(row.get(k) == c[k] for k in ('account','approval','bundle_version','bundle_sha256')) and
            str(row.get('start_epoch')) == str(c['start_epoch']), 'first registry not archived and completed')
    guard.checked_journal(row)
    require(row.get('children_admitted') is True and row.get('application_intent') is True and
            row.get('runner_provisioned') is True and
            not {'runner_dispatch','runner_fence','bootstrap_repair','managed_data_repair','post_probe_evidence','workload_steps'}.intersection(row)
            and all(row.get(k+'_intent') is True and row[k+'_id'] == c['stack_id' if k=='foundation' else k+'_id']
                    for k in guard.COMPONENTS), 'ambiguous first admissions')
    saved = {}
    for name,pin in PINS.items():
        body = private_bytes(evidence/name)
        require(digest(body) == pin, 'first generation evidence drift: '+name)
        saved[name] = json.loads(body)
    require(row == saved['r1-terminal-registry.json'], 'first terminal registry differs from durable backup')
    expected = {k:saved['application-steps/'+k+'.json'] for k in ('app-prepare','app-plan')}
    # archive_control serializes DynamoDB Decimal values as JSON strings.
    journal = row['application_steps']
    stages = journal['stages']
    require(journal['binding'] == saved['admit.log'] and set(stages) == set(expected) and
            all(row.get(k) == v for k,v in journal['binding']['registry'].items()) and
            row.get('checkout_sha256') == journal['binding']['history']['checkout_sha256'] and
            stages['app-prepare'] == expected['app-prepare'] and
            str(stages['app-plan']['exit_code']) == '1' and
            dict(stages['app-plan'],exit_code=1) == expected['app-plan'] and
            saved['app-plan-ssm.json']['CommandId'] == expected['app-plan']['command_id'],
            'first failure differs or subsequent application work was admitted')
    require(all(isinstance(row.get(k),str) and re.fullmatch(guard.UUID,row[k]) for k in
                ('application_cleanup_token','application_cleanup_completed')), 'missing first cleanup dispatch')
    for owner in ('application','managed-data'):
        receipt_bytes = private_bytes(receipt.parent/(R1+'-'+owner+'-teardown.json'))
        require(digest(receipt_bytes) == TEARDOWN_PINS[owner], 'changed terminal '+owner+' receipt')
        r = json.loads(receipt_bytes)
        require((r['session'],r['approval'],r['stack_id'],r['status']) ==
                (R1,c['approval'],c['stack_id'],'completed'), 'foreign terminal '+owner+' receipt')
        if owner == 'application':
            require(r['state_empty'] is True and r['inventory_verified'] is True and r.get('inventory_version')
                    not in (None,'','null') and c['start_epoch'] <= r['completed_epoch'] <= int(row['completed_epoch']),
                    'first application inventory not terminal')
        else:
            require(r['data_stack_id'] == c['managed_data_id'], 'foreign first data generation')
    policy = saved['r2-cumulative-budget.json']
    require(policy['prior_account_usd'] == saved['cost-preflight.json']['prior_usd'], 'changed original charge basis')
    return c, digest(raw), policy


def identity_fields(first, archive_sha):
    return dict(start_epoch=first['start_epoch'], predecessor_control_id=first['control_id'],
                predecessor_receipt_sha256=archive_sha, retained_receipt=first['retained_receipt'])


def window(c, now, *, armed=False):
    # Timer stack waiter (40m), direct smoke (5m), Scheduler proof (90s + 10m)
    # and the existing application apply admission floor (90m).
    cutoff,_ = deadlines(c['start_epoch'])
    require(c['start_epoch'] <= now and now + 90*60 + (0 if armed else 40*60 + 5*60 + 690) < cutoff,
            'insufficient original window to arm and admit R2')


def closed_generation(cf, first, summaries):
    from campaign import owned
    end = 0
    for prefix,key in STACKS.items():
        name = 'drill-'+prefix+'-'+R1
        sid = first[key]
        history = [(s['StackId'],s['StackStatus']) for s in summaries if s['StackName'] == name]
        require(history == [(sid,'DELETE_COMPLETE')] and guard.describe(cf,name) is None,
                'first physical name is occupied, missing or ambiguous: '+prefix)
        tag = 'application-iam' if prefix == 'app-iam' else prefix
        s = owned(cf,sid,first,tag)
        require((s['StackId'],s['StackName'],s['StackStatus']) == (sid,name,'DELETE_COMPLETE') and
                s.get('DeletionMode') != 'FORCE_DELETE_STACK', 'first deletion not verified: '+prefix)
        resources = guard.stack_resources(cf,sid)
        require(resources and all(r['ResourceStatus']=='DELETE_COMPLETE' for r in resources),
                'first stack retained or lacks physical inventory: '+prefix)
        if prefix == 'control':
            events = [e for page in cf.get_paginator('describe_stack_events').paginate(StackName=sid)
                      for e in page['StackEvents'] if e['StackId'] == sid and e.get('PhysicalResourceId') == sid
                      and e['ResourceType'] == 'AWS::CloudFormation::Stack' and e['ResourceStatus'] == 'DELETE_COMPLETE']
            require(len(events) == 1, 'missing unique control archive completion event')
            end = math.ceil(events[0]['Timestamp'].timestamp())
    require(int(first['terminal_registry']['completed_epoch']) <= end, 'workload completion after control deletion')
    return end


def fleet(c, summaries, retained, *, initial):
    known = {'drill-control-'+retained['session']:retained['control_id'],
             'drill-timer-'+retained['session']:retained['timer_id']}
    for prefix,key in STACKS.items():
        name = 'drill-'+prefix+'-'+R2_SESSION
        rows = [s for s in summaries if s['StackName'] == name]
        if rows:
            require(not initial and len(rows)==1 and rows[0]['StackStatus'] in ('CREATE_COMPLETE','CREATE_IN_PROGRESS')
                    and (rows[0]['StackId']==c.get(key) or key not in c and prefix in ('control','timer')),
                    'R2 generation already spent or ambiguous: '+prefix)
            known[name] = rows[0]['StackId']
        elif key in c:
            raise ValueError('bound R2 stack missing: '+prefix)
    control = 'drill-control-'+retained['session']
    require(any(s['StackName']==control and s['StackId']==known[control] and s['StackStatus']=='CREATE_COMPLETE'
                for s in summaries), 'retained November 24 audit control absent')
    prefixes = tuple('drill-'+p+'-' for p in STACKS)
    require(all(known.get(s['StackName'])==s['StackId'] for s in summaries if s['StackName'].startswith(prefixes)
                and s['StackStatus'] != 'DELETE_COMPLETE'), 'another drill stack is active')


def metered_cost(ce):
    """Same all-account positive UnblendedCost policy as the original preflight."""
    before = D(0)
    today = D(0)
    days = set()
    tokens = set()
    request = dict(TimePeriod={'Start':'2026-11-24','End':'2026-12-01'}, Granularity='DAILY',
                   Metrics=['UnblendedCost'], GroupBy=[{'Type':'DIMENSION','Key':k} for k in ('REGION','SERVICE')],
                   Filter={'Not':{'Dimensions':{'Key':'RECORD_TYPE','Values':['Credit','Refund','Tax']}}})
    while True:
        page = ce.get_cost_and_usage(**request)
        for day in page['ResultsByTime']:
            start = date.fromisoformat(day['TimePeriod']['Start'])
            require(date(2026,11,24) <= start <= date(2026,11,30) and
                    date.fromisoformat(day['TimePeriod']['End']) == start+timedelta(days=1), 'wrong billing period')
            days.add(start.day)
            for group in day['Groups']:
                cost = group['Metrics']['UnblendedCost']
                amount = D(cost['Amount'])
                require(cost['Unit']=='USD' and amount.is_finite(), 'invalid billing amount')
                if start.day == 30:
                    today += max(amount,D(0))
                else:
                    before += max(amount,D(0))
        token = page.get('NextPageToken')
        if not token:
            break
        require(token not in tokens,'repeated billing page token')
        tokens.add(token)
        request['NextPageToken'] = token
    require(set(range(24,30)) <= days,'incomplete prior billing days')
    return before,today


def cost_bound(first_end, policy, metered):
    plan = estimate(1600, hours=10)
    first_hours = (first_end-R2_START+3599)//3600
    require(R2_START < first_end and first_hours <= policy['r1_usage_hour_allowance'],
            'first archive exceeds reviewed R1 hours')
    first = D(policy['r1_cost_estimate_usd'])
    second = D(plan['usage_usd'])
    reserve = D(plan['reserve_usd'])
    require(second == D(policy['r2_full_10h_usd']) and reserve == D(policy['r2_reserve_usd']),
            'R2 planning rates changed since cumulative review')
    prior,today = metered
    billed_prior = max(D(policy['prior_account_usd']), prior)
    # All-account CE groups cannot attribute today's spend to the drill. Carry
    # all positive reported charges on top of the independently modeled exposure.
    usd = billed_prior+today+first+second+reserve
    krw = int((usd*1600*VAT*CARD_ALLOWANCE).to_integral_value(rounding=ROUND_CEILING))
    require(krw <= CAP_KRW, f'cumulative forecast {krw} KRW exceeds {CAP_KRW} KRW')
    return dict(first_hours=first_hours, second_hours=plan['total_hours_including_cleanup'],
                prior_usd=str(billed_prior), reported_today_usd=str(today), first_allowance_usd=str(first),
                second_allowance_usd=str(second),reserve_usd=str(reserve),cumulative_planning_krw=krw,cap_krw=CAP_KRW)


def load_first(path):
    receipt = Path(path)
    require(receipt == ARCHIVE, 'unexpected first receipt path')
    first,sha,policy = archive(receipt,EVIDENCE)
    require(Path(first['retained_receipt']) == receipt.with_name(RETAINED_NAME),
            'first and retained receipts have different roots')
    return first,sha,policy


def verify(aws,c,summaries,*,initial,now):
    from campaign import read_receipt
    first,sha,policy = load_first(c['predecessor_receipt'])
    require(identity_fields(first,sha).items() <= c.items(), 'first archive binding changed')
    window(c,now,armed='timer_id' in c)
    retained = read_receipt(Path(first['retained_receipt']))
    fleet(c,summaries,retained,initial=initial)
    end = closed_generation(aws.client('cloudformation'),first,summaries)
    require(end <= math.ceil(now), 'future archive completion')
    # The archived registry records the manual close dispatched for the failed plan.
    build_id = first['terminal_registry']['close_build']
    require(re.fullmatch('drill-cleanup-'+R1+':'+guard.UUID,build_id), 'foreign first close build')
    result = aws.client('codebuild').batch_get_builds(ids=[build_id])
    build, = result['builds']
    require((build['id'],build['projectName'],build['sourceVersion'],build['buildStatus']) ==
            (build_id,'drill-cleanup-'+R1,first['bundle_version'],'SUCCEEDED'), 'first cleanup build not terminal')
    return cost_bound(end,policy,metered_cost(aws.client('ce',region_name='us-east-1')))
