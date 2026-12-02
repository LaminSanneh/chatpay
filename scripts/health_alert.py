#!/usr/bin/env python3
"""
Scheduled alerting on top of scripts/health_check.py: tell a person when a dead-letter queue is not empty (and, with --check all, when outbox
rows are stuck), once, instead of every time cron runs.

  python3 scripts/health_alert.py [--check dlq|outbox|all] [--webhook URL] [--repeat-after-minutes 360] [--state-file PATH] [--dry-run]

What it does on each run:
  - runs the health check (see scripts/health_check.py for what it looks at and for the environment variables it reads)
  - healthy, and it was healthy last time            -> silent
  - problems that are NEW or CHANGED since the last alert (another queue, or a dead-letter queue that GREW)   -> alert
  - the same problems still there after --repeat-after-minutes (default 360, 0 = every run)               -> reminder
  - the same problems, recently alerted               -> silent (no spam every minute)
  - healthy again after an alert                      -> one "RECOVERED" message
The alert lists each dead letter with its correlation id (cid), failure kind and error, so the first look is already a diagnosis.

Where the alert goes: a webhook (--webhook or HEALTH_WEBHOOK_URL; Slack-compatible {"text": ...}), otherwise standard output, which cron
mails to its owner. --dry-run prints instead of sending and does not remember anything.

Exit code: 0 healthy, 1 problems exist (whether or not this run alerted: CI shows a failing check), 2 the alert could not be delivered
(nothing is remembered, so the next run tries again).

Scheduling (every 5 minutes):
  cron           */5 * * * *  cd /srv/chatpay && HEALTH_WEBHOOK_URL=https://hooks.example/xyz python3 scripts/health_alert.py
  systemd        a .service running the command above and a .timer with OnCalendar=*:0/5
  GitHub Actions on: schedule: cron: '*/5 * * * *' (needs the broker's management API and the databases to be reachable from the runner)
  by hand        make health-alert
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import socket
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import health_check as hc  # noqa: E402

DEFAULT_REPEAT_MINUTES = 360
DEAD_LETTER_COUNT = re.compile(r": (\d+) dead letter\(s\) waiting")


def default_state_file(env) -> str:
    base = env.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return env.get("HEALTH_ALERT_STATE") or os.path.join(base, "chatpay", "health-alert.json")


def fingerprint(problems: list[dict]) -> str:
    """Identifies WHAT is wrong, not how long it has been wrong: which checks fail, and how many dead letters a queue holds (growth is news).
    Outbox ages ('oldest 12m') change every run and are left out, otherwise a stuck outbox would alert every time."""
    parts = []
    for p in problems:
        match = DEAD_LETTER_COUNT.search(p["problem"])
        parts.append(f"{p['source']}={match.group(1) if match else ''}")
    return hashlib.sha256("\n".join(sorted(parts)).encode()).hexdigest()[:16]


def load_state(path: str) -> dict:
    try:
        with open(path) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}                                      # missing or unreadable state: behave as if nothing was ever alerted


def save_state(path: str, state: dict | None) -> None:
    if state is None:
        try:
            os.remove(path)
        except FileNotFoundError:
            pass
        return
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, indent=2)
    os.replace(tmp, path)


def alert_text(kind: str, problems: list[dict], host: str, previous: list[dict] | None = None) -> str:
    if kind == "recovered":
        was = "; ".join(p["problem"] for p in previous or []) or "earlier problems"
        return f"RECOVERED on {host}: all health checks pass again (was: {was})"
    lines = [f"{'REMINDER' if kind == 'reminder' else 'ALERT'} on {host}: {len(problems)} health problem(s)"]
    for p in problems:
        lines.append(f"- {p['problem']}")
        lines.extend(f"    {d}" for d in p["details"])
    return "\n".join(lines)


def send_webhook(url: str, text: str, opener=urllib.request.urlopen) -> None:
    request = urllib.request.Request(url, data=json.dumps({"text": text}).encode(), headers={"Content-Type": "application/json"}, method="POST")
    opener(request, timeout=10).read()


def main(argv=None, env=None, out=None, err=None, opener=urllib.request.urlopen, now=None, runner=None) -> int:
    env = os.environ if env is None else env
    out = out or sys.stdout
    err = err or sys.stderr
    now = now or (lambda: datetime.now(timezone.utc))
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--check", choices=["dlq", "outbox", "all"], default="dlq")
    parser.add_argument("--webhook", default=env.get("HEALTH_WEBHOOK_URL"))
    parser.add_argument("--repeat-after-minutes", type=int, default=DEFAULT_REPEAT_MINUTES)
    parser.add_argument("--state-file", default=default_state_file(env))
    parser.add_argument("--max-age-seconds", type=int, default=int(env.get("OUTBOX_MAX_AGE_SECONDS", hc.DEFAULT_MAX_AGE_SECONDS)))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    check_args = [args.check, "--json", f"--max-age-seconds={args.max_age_seconds}"]
    buffer = __import__("io").StringIO()
    hc.main(check_args, env=env, out=buffer, **({"runner": runner} if runner else {}))
    result = json.loads(buffer.getvalue())
    problems = result["problems"]
    host = env.get("HEALTH_HOST") or socket.gethostname()
    state = load_state(args.state_file)
    moment = now()

    def deliver(kind: str, previous=None) -> bool:
        text = alert_text(kind, problems, host, previous)
        if args.dry_run or not args.webhook:
            print(text, file=out)
            return True
        try:
            send_webhook(args.webhook, text, opener)
            return True
        except (urllib.error.URLError, OSError, ValueError) as e:
            print(f"could not deliver the alert to the webhook: {e}", file=err)
            return False

    if not problems:
        if state.get("fingerprint"):                                   # it was unhealthy at the last alert: say it is over, once
            if not deliver("recovered", state.get("problems")):
                return 2
            if not args.dry_run:
                save_state(args.state_file, None)
        return 0

    current = fingerprint(problems)
    last_alert = None
    if state.get("alertedAt"):
        try:
            last_alert = datetime.fromisoformat(state["alertedAt"])
        except ValueError:
            last_alert = None
    changed = state.get("fingerprint") != current
    reminder_due = (not changed and last_alert is not None and args.repeat_after_minutes >= 0
                    and moment - last_alert >= timedelta(minutes=args.repeat_after_minutes))
    if changed or last_alert is None or reminder_due:
        if not deliver("alert" if (changed or last_alert is None) else "reminder"):
            return 2
        if not args.dry_run:
            save_state(args.state_file, {"fingerprint": current, "alertedAt": moment.isoformat(timespec="seconds"),
                                         "problems": [{"source": p["source"], "problem": p["problem"]} for p in problems]})
    return 1


if __name__ == "__main__":
    sys.exit(main())
