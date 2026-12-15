"""Read Gateway on the owner's computer and hand the figures to GitHub.

Gateway's security service blocks GitHub's servers, but not the owner's own
connection. This reads the same two Gateway reports the cloud jobs used, with
the same checks, in an invisible browser on this PC, then gives the results to
the existing cloud jobs, which fill the workbooks, send the email and build
payroll as before. Nothing here writes a workbook or sends email itself.

Gateway sign-ins are typed once by the owner and kept encrypted for this
Windows user only (DPAPI); they are never printed, logged or uploaded.

  python gateway_local.py save-login CO      store one region's Gateway sign-in (CO, AZ, TX)
  python gateway_local.py check              sign in to all three and read yesterday (no changes)
  python gateway_local.py sales              fill unsent days and send the latest daily report
  python gateway_local.py sales --start 2026-12-01 --end 2026-12-14 [--no-email]
  python gateway_local.py tips --start 2026-12-01 --end 2026-12-14     store tips for a payroll run
  python gateway_local.py install            run "sales" every morning at 7:30 (wakes the PC)
"""
import argparse
import asyncio
import getpass
import hashlib
import json
import os
import subprocess
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

FOLDER = Path(__file__).resolve().parent
PAYROLL = FOLDER.parent / 'tips & payroll'
REGIONS = ('CO', 'AZ', 'TX')
NAMES = {'CO': 'Colorado', 'AZ': 'Arizona', 'TX': 'Texas'}
TASK = 'LC Automation - Gateway sales'
MAX_DAYS = 14
REVIEWED_BY = "Gateway read on the owner's computer (automated)"


def home():
    from local_sessions import require_local_windows
    require_local_windows()
    return Path(os.environ['LOCALAPPDATA']) / 'LC-Automation'


def login_path(region):
    if region not in REGIONS:
        raise ValueError('Unknown region')
    return home() / 'gateway-logins' / (region + '.bin')


def save_login(region):
    from local_sessions import crypt
    print(f'{NAMES[region]} Gateway sign-in. It is encrypted for this Windows user and stays on this PC.')
    username = input('Gateway username: ').strip()
    password = getpass.getpass('Gateway password (not shown as you type): ')
    if not username or not password:
        raise SystemExit('Nothing saved.')
    path = login_path(region)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(crypt(json.dumps({'username': username, 'password': password}).encode()))
    print(f'Saved {NAMES[region]}.')


def load_logins():
    """Put the saved sign-ins where the Gateway readers expect them, for this process only."""
    from local_sessions import crypt
    missing = [NAMES[r] for r in REGIONS if not login_path(r).exists()]
    if missing:
        raise RuntimeError('Gateway sign-in not saved for ' + ', '.join(missing)
                           + '. Run: python gateway_local.py save-login CO (then AZ, TX)')
    for region in REGIONS:
        saved = json.loads(crypt(login_path(region).read_bytes(), decrypt=True))
        os.environ[f'{region}_GATEWAY_USER'], os.environ[f'{region}_GATEWAY_PASS'] = saved['username'], saved['password']


def log(text):
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {text}"
    print(line, flush=True)
    try:
        folder = home() / 'logs'
        folder.mkdir(parents=True, exist_ok=True)
        with open(folder / f"gateway-{date.today().isoformat()}.log", 'a', encoding='utf-8') as handle:
            handle.write(line + '\n')
    except Exception:
        pass


def config():
    return json.loads((FOLDER / 'config.json').read_text(encoding='utf-8'))


def read_sales(days):
    """Per-region capture documents in the reviewed-source shape, from Gateway's roll-up."""
    import gateway_sales
    from review_sales_source import NO_DATA, capture_path
    settings = config()
    records = asyncio.run(gateway_sales.collect(days, settings, allow_missing=True))
    regions = {s['store']: s['region'] for s in settings['stores']}
    observed = datetime.now(timezone.utc).isoformat(timespec='seconds').replace('+00:00', 'Z')
    for region in REGIONS:
        mine = [r for r in records if regions[r['store']] == region]
        document = {'version': 1, 'region': region, 'start': days[0], 'end': days[-1], 'observed_at': observed,
                    'system': 'Gateway', 'report': 'Franchise Sales Roll-up',
                    'records': [{'date': r['date'], 'store': r['store'], 'sales': r['sales'],
                                 'transactions': r['transactions']} for r in mine if not r.get('unavailable')],
                    'unavailable': [{'date': r['date'], 'store': r['store'], 'reason': NO_DATA}
                                    for r in mine if r.get('unavailable')]}
        path = capture_path(region, days[0], days[-1])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(document, indent=2), encoding='utf-8')
        log(f"{region}: {len(document['records'])} store-days read, {len(document['unavailable'])} with no sales")
    return records


def sales(start=None, end=None, email=True):
    from build_reviewed_source import build
    from local_daily import GitHub
    from review_sales_source import dates_between
    settings = config()
    github = GitHub()
    today = datetime.now(ZoneInfo(settings['timezone'])).date()
    if start:
        days = dates_between(start, end or start, settings['timezone'])
    else:
        days, day = [], today - timedelta(days=1)
        while len(days) < MAX_DAYS and not github.sent(day.isoformat()):
            days.insert(0, day.isoformat())
            day -= timedelta(days=1)
        if not days:
            log(f'{(today - timedelta(days=1)).isoformat()} was already sent; nothing to do')
            return 0
    load_logins()
    log(f'Reading Gateway sales for {days[0]} to {days[-1]}')
    read_sales(days)
    path, digest, payload = build(days[0], days[-1], REVIEWED_BY, settings, system='Gateway')
    github.secrets.save('SALES_REPAIR_SOURCE_JSON', path.read_text(encoding='utf-8'))
    log(f"Checked source stored: {len(payload['records'])} records, {len(payload['unavailable'])} with no sales")
    filled = github.run_and_wait('repair-gaps', days[0], days[-1], digest)
    log('Workbook gaps filled' if filled else 'Workbook fill finished with days that have no sales (left blank) or a problem; see GitHub')
    last = days[-1]
    if email and last == (today - timedelta(days=1)).isoformat() and not github.sent(last):
        if not github.run_and_wait('deliver', days[0], last, digest) or not github.sent(last):
            raise RuntimeError(f'The {last} email was not confirmed; see GitHub Actions')
        log(f'Daily sales email for {last} sent')
    return 0


def tips(start, end):
    """Read each store's Gateway tips for a payroll period and store them for the payroll job."""
    load_logins()
    sys.path.insert(0, str(PAYROLL))
    import gateway
    dates = {'start_date': start, 'end_date': end}
    log(f'Reading Gateway tips for {start} to {end}')
    result = gateway.fetch(dates)
    if result.get('verified') is not True or result.get('issues') or len(result.get('stores', [])) != 18:
        raise RuntimeError('Gateway tips were not verified for every store; nothing stored')
    result['source'] = str(result.get('source') or 'Gateway Financial View') + " (read on the owner's computer)"
    text = json.dumps(result, separators=(',', ':'))
    digest = hashlib.sha256(text.encode('utf-8')).hexdigest()
    folder = home() / 'gateway-tips'
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f'{start}_{end}.json').write_text(text, encoding='utf-8')
    from connect_onedrive import GitHubSecrets
    GitHubSecrets(allowed_names={'PAYROLL_GATEWAY_TIPS_JSON'}).save('PAYROLL_GATEWAY_TIPS_JSON', text)
    total = sum(float(s['total_tips']) for s in result['stores'])
    log(f'Tips stored for payroll: 18 stores, ${total:,.2f}. tips_sha256={digest}')
    return digest


def check():
    load_logins()
    import gateway_sales
    settings = config()
    day = (datetime.now(ZoneInfo(settings['timezone'])).date() - timedelta(days=1)).isoformat()
    records = asyncio.run(gateway_sales.collect([day], settings, allow_missing=True))
    read = sum(1 for r in records if not r.get('unavailable'))
    log(f'Gateway sign-ins work from this PC: {read} of {len(records)} stores reported sales for {day}')
    return 0


INSTALL = r'''
$ErrorActionPreference = 'Stop'
$action = New-ScheduledTaskAction -Execute '{pythonw}' -Argument '"{script}" sales' -WorkingDirectory '{folder}'
$trigger = New-ScheduledTaskTrigger -Daily -At 7:30am
$trigger.Repetition = (New-ScheduledTaskTrigger -Once -At 7:30am -RepetitionInterval (New-TimeSpan -Hours 2) -RepetitionDuration (New-TimeSpan -Hours 8)).Repetition
$settings = New-ScheduledTaskSettingsSet -WakeToRun -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RunOnlyIfNetworkAvailable -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Hours 1)
$principal = New-ScheduledTaskPrincipal -UserId "$env:USERDOMAIN\$env:USERNAME" -LogonType Interactive -RunLevel Limited
Register-ScheduledTask -TaskName '{task}' -Action $action -Trigger $trigger -Settings $settings -Principal $principal -Description 'Reads Gateway sales on this PC (no windows) and has GitHub fill the sheets and send the daily email.' -Force | Out-Null
"Registered '{task}'"
'''


def install():
    pythonw = Path(sys.executable).with_name('pythonw.exe')
    script = INSTALL.format(pythonw=pythonw, script=Path(__file__).resolve(), folder=FOLDER, task=TASK)
    subprocess.run(['powershell', '-NoProfile', '-NonInteractive', '-Command', script], check=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    commands.add_parser('save-login').add_argument('region', choices=REGIONS)
    commands.add_parser('check')
    commands.add_parser('install')
    for name in ('sales', 'tips'):
        sub = commands.add_parser(name)
        sub.add_argument('--start', type=lambda v: date.fromisoformat(v).isoformat(), required=name == 'tips')
        sub.add_argument('--end', type=lambda v: date.fromisoformat(v).isoformat(), required=name == 'tips')
        if name == 'sales':
            sub.add_argument('--no-email', action='store_true')
    args = parser.parse_args()
    if args.command == 'save-login':
        return save_login(args.region)
    if args.command == 'check':
        return check()
    if args.command == 'install':
        return install()
    if args.command == 'sales':
        return sales(args.start, args.end, not args.no_email)
    tips(args.start, args.end)
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as exc:
        log('Stopped: ' + (str(exc) if isinstance(exc, (RuntimeError, ValueError)) else type(exc).__name__))
        sys.exit(1)
