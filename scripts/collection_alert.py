#!/usr/bin/env python3
"""Telegram alerts for the daily GitHub Actions collection (stdlib only).

  failure  --run-url URL [--reason TEXT]   a daily-collect run failed
  stale    [--max-age-hours 26]            no successful daily run in the window (reads `gh run list`),
                                           or a tracked model not read today (reads the runs' diagnostics
                                           artifacts with `gh run download`)

Secrets come from the environment, the same names the bot/digest use: TELEGRAM_BOT_TOKEN and
TELEGRAM_CHAT_ID (first id when several are comma-separated). --dry-run prints the text and never
touches the network. Nothing secret is ever printed.
"""
import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request

WORKFLOW = 'daily-collect.yml'
REQUIRED = ('TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')
TRACKED_CONFIG = Path(__file__).resolve().parents[1] / 'config' / 'tracked_models.json'


def parse_time(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).astimezone(timezone.utc)


def is_verify(run):
    return 'verify only' in (run.get('displayTitle') or '')


def evaluate_runs(runs, now, max_age=timedelta(hours=26)):
    """Return None when a real (non-verify) collection succeeded in the window, else an alert dict."""
    real = [r for r in runs if not is_verify(r)]
    cutoff = now - max_age
    if any(r.get('conclusion') == 'success' and parse_time(r['createdAt']) >= cutoff for r in real):
        return None
    recent = sorted((r for r in real if parse_time(r['createdAt']) >= cutoff),
                    key=lambda r: r['createdAt'], reverse=True)
    if not recent:
        return {'reason': 'no daily collection run started', 'url': None}
    last = recent[0]
    state = last.get('conclusion') or last.get('status') or 'unknown'
    return {'reason': f'last run did not succeed ({state})', 'url': last.get('url')}


def tracked_models(path=TRACKED_CONFIG):
    """Keys of the models the market panel reads (those with an OLX filter)."""
    data = json.loads(Path(path).read_text(encoding='utf-8'))
    return [m['key'] for m in data['models'] if m.get('olx_params')]


def models_read(diagnostics, tracked):
    """Tracked models one run's collection.json proves were read today; None if it has no panel data."""
    panel = (diagnostics or {}).get('market_panel')
    if not isinstance(panel, dict):
        return None
    coverage = panel.get('coverage')
    if isinstance(coverage, dict):  # already covers every earlier run of the day
        return set(tracked) - set(coverage.get('missing') or [])
    keys = set(panel.get('already_observed') or [])
    keys.update(m.get('model_key') for m in panel.get('models') or [])
    return keys & set(tracked)


def evaluate_coverage(runs, now, tracked, report_loader):
    """Return None when every tracked model was read today (UTC), else an alert dict naming the rest."""
    today = sorted((r for r in runs if not is_verify(r) and parse_time(r['createdAt']).date() == now.date()),
                   key=lambda r: r['createdAt'], reverse=True)
    read, reports, url = set(), 0, None
    for run in today:
        keys = models_read(report_loader(run), tracked)
        if keys is not None:
            reports += 1
            read |= keys
            url = url or run.get('url')
    missing = [key for key in tracked if key not in read]
    if not missing:
        return None
    reason = f'partial coverage: {len(tracked) - len(missing)} of {len(tracked)} tracked models read today (UTC)'
    if not today:
        reason += '; no daily run today yet'
    elif not reports:
        reason += '; no run report could be read'
    return {'reason': reason + '.\nMissing: ' + ', '.join(missing), 'url': url or (today[0].get('url') if today else None)}


def gh_report(run, runner=subprocess.run):
    """collection.json of one run's diagnostics artifact; None when it has none (e.g. a gate-skipped run)."""
    run_id = str(run.get('databaseId') or '')
    if not run_id:
        return None
    with tempfile.TemporaryDirectory() as folder:
        try:
            runner(['gh', 'run', 'download', run_id, '--name', f'daily-collection-diagnostics-{run_id}',
                    '--dir', folder], check=True, capture_output=True, text=True, timeout=60)
            return json.loads((Path(folder) / 'collection.json').read_text(encoding='utf-8'))
        except (OSError, ValueError, subprocess.SubprocessError):
            return None


def build_message(kind, reason, url, hours=26):
    if kind == 'failure':
        head = 'Car Analyzer: daily collection FAILED'
    elif kind == 'coverage':
        head = 'Car Analyzer: daily collection is PARTIAL'
    else:
        head = f'Car Analyzer: no successful daily collection in the last {hours}h'
    lines = [head, reason]
    lines.append(url if url else 'No run found. Check the workflow: Actions > Daily collection')
    return '\n'.join(lines)


def telegram_config(environ):
    token = (environ.get('TELEGRAM_BOT_TOKEN') or '').strip()
    chat = (environ.get('TELEGRAM_CHAT_ID') or '').strip().split(',')[0].strip()
    missing = [n for n, v in (('TELEGRAM_BOT_TOKEN', token), ('TELEGRAM_CHAT_ID', chat)) if not v]
    return token, chat, missing


def send(token, chat, text, opener=urllib.request.urlopen):
    data = urllib.parse.urlencode({'chat_id': chat, 'text': text, 'disable_web_page_preview': 'true'}).encode()
    req = urllib.request.Request(f'https://api.telegram.org/bot{token}/sendMessage', data=data)
    with opener(req, timeout=20) as response:
        return 200 <= response.status < 300


def gh_runs(runner=subprocess.run):
    out = runner(['gh', 'run', 'list', '--workflow', WORKFLOW, '--limit', '30', '--json',
                  'databaseId,displayTitle,status,conclusion,createdAt,url'],
                 check=True, capture_output=True, text=True).stdout
    return json.loads(out)


def main(argv=None, environ=None, now=None, runs_loader=gh_runs, sender=send, report_loader=gh_report):
    environ = os.environ if environ is None else environ
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument('kind', choices=('failure', 'stale'))
    p.add_argument('--run-url')
    p.add_argument('--reason', default='a step failed; open the run for the log')
    p.add_argument('--max-age-hours', type=int, default=26)
    p.add_argument('--dry-run', action='store_true')
    args = p.parse_args(argv)
    now = now or datetime.now(timezone.utc)
    kind = args.kind
    if kind == 'failure':
        reason, url = args.reason, args.run_url
    else:
        runs = runs_loader()
        verdict = evaluate_runs(runs, now, timedelta(hours=args.max_age_hours))
        partial = evaluate_coverage(runs, now, tracked_models(), report_loader)
        if verdict is None and partial is None:
            print('Healthy: a daily collection succeeded and every tracked model was read today; no alert.')
            return 0
        if verdict is None:
            kind, reason, url = 'coverage', partial['reason'], partial['url']
        else:  # one message covers both
            reason = '\n'.join([verdict['reason']] + ([partial['reason']] if partial else []))
            url = verdict['url']
    text = build_message(kind, reason, url, args.max_age_hours)
    if args.dry_run:
        print('DRY RUN, not sent. Message:\n' + text)
        return 0
    token, chat, missing = telegram_config(environ)
    if missing:
        print('Cannot alert, missing GitHub secret(s): ' + ', '.join(missing), file=sys.stderr)
        return 2
    try:
        ok = sender(token, chat, text)
    except Exception as exc:  # never echo the exception text: the URL contains the token
        print(f'Telegram send failed ({type(exc).__name__})', file=sys.stderr)
        return 1
    print('Alert sent.' if ok else 'Telegram rejected the alert.')
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
