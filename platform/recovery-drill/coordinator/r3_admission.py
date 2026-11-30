"""Read-only admission for the November 30 R3 campaign after R1 and R2 archive."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
from pathlib import Path
import re

from budget import deadlines
from control import REGION, R2_ACCOUNT, R2_CONTROL, R2_RECEIPT_SHA, R2_SESSION, R3_SESSION
from coordinator import cleanup as guard
from coordinator import r2_admission as r2

ARCHIVE = r2.EXAMPLE_ROOT / 'r2.json'
EVIDENCE = r2.EXAMPLE_ROOT / 'r2'
TEARDOWNS = {'application':'049001e6e981da3f1a307aefdeb37105ab85632f652d022de30960f28504a236',
             'managed-data':'e01c6d7ab0c75859d3e5f19fc58960a6d1994eb892c5b619759363cf8905b347'}
AUDIT_SHA = '38edae0340b66d51eaad428488c66182714262ee147b2351f9b58d1aba2f6f11'
COST_REPORT_SHA = '0fb84a364c21330b4606b11c205b3fb31fb451558c901592fb05b59032b581d8'
TIMER_UPDATE = datetime.fromisoformat('2026-11-24T02:00:00.000+00:00')
RETAINED_TIMER = (f'arn:aws:cloudformation:{REGION}:{R2_ACCOUNT}:stack/'
                  'drill-timer-example-ab-261124/00000000-0000-4000-8000-000000000002')


def pinned(path, expected):
    raw = r2.private_bytes(path)
    r2.require(r2.digest(raw) == expected, 'archived evidence drift: '+path.name)
    return raw


def load_archive(path):
    r2.require(Path(path) == ARCHIVE, 'expected the archived R2 receipt in the fixed evidence directory')
    c = json.loads(pinned(ARCHIVE,R2_RECEIPT_SHA))
    row = c['terminal_registry']
    r2.require(c['account'] == R2_ACCOUNT and c['session'] == R2_SESSION and c['control_id'] == R2_CONTROL and
               (row['control_id'],row['state'],row['r2_timer']['id']) == (R2_CONTROL,'completed',c['timer_id'])
               and row['predecessor_control_id'] == r2.R1_CONTROL and
               row['predecessor_receipt_sha256'] == r2.R1_RECEIPT_SHA and
               c['retained_receipt'] == str(ARCHIVE.with_name(r2.RETAINED_NAME)),
               'unexpected R2 archive or lineage')
    audit = json.loads(pinned(EVIDENCE/'end-inventory/archived-parent.json',AUDIT_SHA))
    expected = {k:c[key] for k,key in dict(control='control_id',timer='timer_id',foundation='stack_id',
                bootstrap='bootstrap_id',managed_data='managed_data_id',application_policy='application_policy_id').items()}
    r2.require(audit['status']=='PASS' and audit['phase']=='archived' and audit['session']==R2_SESSION and
               audit['generations']==expected and not audit['residuals'] and not audit['incomplete'] and
               audit['terminal']['close_build']==row['close_build'] and audit['terminal']['bundle_version']==c['bundle_version'],
               'R2 physical archive not terminal')
    for owner,digest in TEARDOWNS.items():
        rec=json.loads(pinned(ARCHIVE.parent/f'{R2_SESSION}-{owner}-teardown.json',digest))
        r2.require((rec['session'],rec['approval'],rec['stack_id'],rec['status']) ==
                   (R2_SESSION,c['approval'],c['stack_id'],'completed') and
                   (rec['data_stack_id']==c['managed_data_id'] if owner=='managed-data' else
                    rec['state_empty'] is True and rec['inventory_verified'] is True), 'R2 teardown mismatch: '+owner)
    return c


def lineage(old):
    return dict(predecessor_receipt=str(ARCHIVE),retained_receipt=old['retained_receipt'],
                predecessor_control_id=R2_CONTROL,predecessor_receipt_sha256=R2_RECEIPT_SHA)


def window(c, now, *, armed):
    start = c['start_epoch']
    cutoff, end = deadlines(start)
    r2.require((cutoff,end)==(start+21600,start+28800) and start<=now and
               now + 90*60 + (0 if armed else 40*60+5*60+690) < cutoff,
               'insufficient R3 work window before the two-hour cleanup allowance')


def check_fleet(c, summaries, old, *, initial):
    timer, = [s for s in summaries if s['StackId']==RETAINED_TIMER]
    r2.require(old['timer_id']==RETAINED_TIMER and timer['StackName']=='drill-timer-'+old['session'] and
               timer['StackStatus']=='UPDATE_COMPLETE' and timer.get('LastUpdatedTime')==TIMER_UPDATE and
               any(s['StackId']==old['control_id'] and s['StackName']=='drill-control-'+old['session'] and
                   s['StackStatus']=='CREATE_COMPLETE' for s in summaries),'retained November 24 controls differ')
    permitted = {old['control_id'],old['timer_id']}
    for prefix, field in r2.STACKS.items():
        name = 'drill-'+prefix+'-'+R3_SESSION
        hits = [s for s in summaries if s['StackName']==name]
        if not hits:
            r2.require(field not in c,'bound R3 generation missing: '+prefix)
            continue
        r2.require(not initial and len(hits)==1 and hits[0]['StackStatus'] in ('CREATE_IN_PROGRESS','CREATE_COMPLETE')
                   and (hits[0]['StackId']==c.get(field) or prefix in ('control','timer') and field not in c),
                   'R3 name spent, replaced or ambiguous: '+prefix)
        permitted.add(hits[0]['StackId'])
    prefixes = tuple('drill-'+prefix+'-' for prefix in r2.STACKS)
    r2.require(all(s['StackId'] in permitted for s in summaries if s['StackName'].startswith(prefixes)
                   and s['StackStatus']!='DELETE_COMPLETE'),'another drill generation is active')


def retired_r2(cf, old, summaries, now):
    from campaign import owned
    for prefix,key in r2.STACKS.items():
        name, sid = 'drill-'+prefix+'-'+R2_SESSION, old[key]
        rows = [s for s in summaries if s['StackName']==name]
        r2.require(len(rows)==1 and (rows[0]['StackId'],rows[0]['StackStatus'])==(sid,'DELETE_COMPLETE')
                   and guard.describe(cf,name) is None, 'retired R2 generation missing or replaced: '+prefix)
        stack = owned(cf,sid,old,'application-iam' if prefix=='app-iam' else prefix)
        r2.require((stack['StackId'],stack['StackName'],stack['StackStatus'])==(sid,name,'DELETE_COMPLETE') and
                   stack.get('DeletionMode')!='FORCE_DELETE_STACK','unverified R2 stack deletion: '+prefix)
        resources = guard.stack_resources(cf,sid)
        r2.require(resources and all(r['ResourceStatus']=='DELETE_COMPLETE' for r in resources),
                   'R2 physical resource inventory incomplete: '+prefix)
        if prefix=='control':
            # StackSummary.DeletionTime marks the start of stack deletion.
            r2.require(int(old['terminal_registry']['completed_epoch']) <= rows[0]['DeletionTime'].timestamp() <= now,
                       'R2 archive chronology mismatch')


def metered_cost(ce):
    """All-account positive grouped UnblendedCost, with explicit coverage of the current day."""
    first_day, today = date(2026,11,24), date(2026,11,30)
    request = dict(TimePeriod={'Start':str(first_day),'End':str(today+timedelta(days=1))}, Granularity='DAILY',
                   Metrics=['UnblendedCost'], GroupBy=[dict(Type='DIMENSION',Key=k) for k in ('REGION','SERVICE')],
                   Filter={'Not':{'Dimensions':dict(Key='RECORD_TYPE',Values=['Credit','Refund','Tax'])}})
    totals, tokens, groups = {}, set(), set()
    while True:
        page = ce.get_cost_and_usage(**request)
        for row in page['ResultsByTime']:
            day = date.fromisoformat(row['TimePeriod']['Start'])
            r2.require(first_day <= day <= today and row['TimePeriod']['End']==str(day+timedelta(days=1)),
                       'unexpected CE daily period')
            totals.setdefault(day,Decimal(0))
            if not row['Groups'] and row.get('Total'):
                total = row['Total']['UnblendedCost']
                amount = Decimal(total['Amount'])
                r2.require(total['Unit']=='USD' and amount.is_finite() and amount==0,
                           'nonzero or invalid CE total without groups')
            for g in row['Groups']:
                keys = g['Keys']
                r2.require(len(keys)==2 and (day,*keys) not in groups,'duplicate or malformed daily CE group')
                groups.add((day,*keys))
                metric = g['Metrics']['UnblendedCost']
                amount = Decimal(metric['Amount'])
                r2.require(metric['Unit']=='USD' and amount.is_finite(),'invalid CE unit or amount')
                totals[day] += max(Decimal(0),amount)
        token = page.get('NextPageToken')
        if not token:
            break
        r2.require(token not in tokens,'repeated CE page cursor')
        tokens.add(token)
        request['NextPageToken'] = token
    r2.require(len(totals)==7,'missing daily CE coverage for November 24 through 30')
    current = totals.pop(today)
    return sum(totals.values()),current


def verify(aws, c, summaries, *, initial, now):
    from budget import r3_cost_bound
    from campaign import read_receipt
    old = load_archive(c['predecessor_receipt'])
    r2.require(lineage(old).items() <= c.items(),'R3 predecessor differs from protected archive')
    if 'start_epoch' in c:
        window(c,now,armed='timer_id' in c)
    else:
        r2.require(initial,'unbound R3 clock')
    r2.require(datetime.fromtimestamp(now,timezone.utc).date().isoformat()=='2026-11-30',
               'R3 admission requires the reviewed billing day')
    retained = read_receipt(Path(c['retained_receipt']))
    check_fleet(c,summaries,retained,initial=initial)
    cf = aws.client('cloudformation')
    first,_,_ = r2.load_first(Path(old['predecessor_receipt']))
    r2.require(r2.closed_generation(cf,first,summaries) <= now,'future R1 closure')
    retired_r2(cf,old,summaries,c.get('start_epoch',now))
    build_id = old['terminal_registry']['close_build']
    name = 'drill-cleanup-'+R2_SESSION
    r2.require(re.fullmatch(re.escape(name)+':'+guard.UUID,build_id),'unexpected R2 cleanup build')
    build, = aws.client('codebuild').batch_get_builds(ids=[build_id])['builds']
    r2.require((build['id'],build['projectName'],build['sourceVersion'],build['buildStatus'])==
               (build_id,name,old['bundle_version'],'SUCCEEDED'),'R2 cleanup build not terminal')
    prior,today = metered_cost(aws.client('ce',region_name='us-east-1'))
    historical = old['terminal_registry']['r2_admission_cost']
    pinned(EVIDENCE/'cost-analysis/estimate-after-delete.md',COST_REPORT_SHA)
    # The example's pinned cost report uses a synthetic USD 1.50 upper allowance.
    return r3_cost_bound(prior_usd=max(prior,Decimal(historical['prior_usd'])),today_usd=today,
                         r1_allowance_usd=Decimal(historical['first_allowance_usd']),r2_upper_usd=Decimal('1.50'))
