#!/usr/bin/env python3
"""
Operational health checks that need none of the apps to be running: are there dead letters, and are events stuck in an outbox?
Run it by hand, from cron, or from CI.

  dlq      every dead-letter queue (the known ones and any other queue named *.dlq) is peeked: how many messages wait and, for the first few,
           their correlation id (cid), failure kind, error and origin. Peeking leaves the messages where they are.
  outbox   events stored with a change but not yet published for longer than --max-age-seconds:
             wallet  event_publication  (completion_date is null)
             store   outbox_events      (published_at is null), plus rows that failed to publish (failed_attempts, last_error)

Exit code 0 = healthy, 1 = at least one problem. "Cannot check" counts as a problem: a monitor that silently stops looking is worse than none.

  --quiet            print only problems (silence = healthy, ideal for cron)
  --json             machine-readable result
  --max-age-seconds  how long an unpublished outbox row may wait (default 300, or OUTBOX_MAX_AGE_SECONDS)

Where it looks (defaults suit `docker compose up -d` on this machine; same variable names as scripts/doctor.sh):
  RabbitMQ management API   RABBIT (http://localhost:15672)  RABBIT_USER / RABBIT_PASS (chatpay / chatpay)
  databases                 WALLET_DB_URL / STORE_DB_URL = a psql connection string; without them `docker compose exec wallet-db|store-db psql` is used
  fixtures (tests)          RABBIT_FIXTURE (queue list, as mock-services/rabbitmq/queues*.json), RABBIT_DLQ_FIXTURE (queue -> messages),
                            OUTBOX_FIXTURE_DIR (psql output per database, see mock-services/outbox/)
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import shutil
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timezone

DEFAULT_MAX_AGE_SECONDS = 300
PEEK_LIMIT = 20
SHOWN = 5
KNOWN_DLQS = ("chat.wallet-events.dlq", "chat.store-events.dlq", "store.wallet-events.dlq")


class HealthError(Exception):
    """Something could not be checked."""


@dataclass
class Finding:
    source: str
    problem: str
    details: list[str] = field(default_factory=list)


@dataclass
class Report:
    problems: list[Finding] = field(default_factory=list)
    notes: list[tuple[str, str]] = field(default_factory=list)      # (section, line): everything that is fine or was skipped

    def ok(self, section: str, line: str) -> None:
        self.notes.append((section, line))


def human_duration(seconds: int) -> str:
    seconds = int(seconds)
    if seconds < 90:
        return f"{seconds}s"
    if seconds < 5400:
        return f"{round(seconds / 60)}m"
    if seconds < 172800:
        return f"{round(seconds / 3600, 1):g}h"
    return f"{round(seconds / 86400, 1):g}d"


def clip(text: str, n: int = 160) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= n else text[: n - 3] + "..."


# ------------------------------------------------------------------------------------------------------------ dead-letter queues
class Rabbit:
    def __init__(self, env):
        self.env = env
        self.base = env.get("RABBIT", "http://localhost:15672").rstrip("/")
        token = base64.b64encode(f"{env.get('RABBIT_USER', 'chatpay')}:{env.get('RABBIT_PASS', 'chatpay')}".encode()).decode()
        self.auth = f"Basic {token}"

    def _call(self, path: str, body: dict | None = None):
        request = urllib.request.Request(self.base + path, headers={"Authorization": self.auth, "Content-Type": "application/json"},
                                         data=None if body is None else json.dumps(body).encode(), method="GET" if body is None else "POST")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.loads(response.read().decode())
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise HealthError(f"cannot reach the RabbitMQ management API at {self.base} ({e})") from e

    def queues(self) -> list[dict]:
        fixture = self.env.get("RABBIT_FIXTURE")
        if fixture:
            try:
                with open(fixture) as f:
                    return json.load(f)
            except (OSError, ValueError) as e:
                raise HealthError(f"queue fixture not readable: {fixture} ({e})") from e
        return self._call("/api/queues")

    def peek(self, queue: str, limit: int) -> list[dict]:
        """The first `limit` messages of a queue, left on it (the requeue puts them back; RabbitMQ marks them 'redelivered')."""
        fixture = self.env.get("RABBIT_DLQ_FIXTURE")
        if fixture:
            try:
                with open(fixture) as f:
                    return (json.load(f).get(queue) or [])[:limit]
            except (OSError, ValueError) as e:
                raise HealthError(f"dead-letter fixture not readable: {fixture} ({e})") from e
        if self.env.get("RABBIT_FIXTURE"):
            return []                                    # the queue list comes from a fixture: there is no broker to peek at
        name = urllib.parse.quote(queue, safe="")
        return self._call(f"/api/queues/%2F/{name}/get", {"count": limit, "ackmode": "ack_requeue_true", "encoding": "auto", "truncate": 20000})


def describe_dead_letter(message: dict) -> str:
    headers = (message.get("properties") or {}).get("headers") or {}
    cid = headers.get("x-correlation-id")
    if not cid:
        try:
            cid = json.loads(message.get("payload", "")).get("correlationId")
        except (ValueError, AttributeError):
            cid = None
    error = f"{headers.get('x-error-class', '')}: {headers.get('x-error', '(no error recorded)')}".strip(": ")
    return (f"cid={cid or '-'}  {headers.get('x-failure-kind', '?')}  {clip(error)}  "
            f"(from {headers.get('x-original-queue', '?')}, failed {headers.get('x-failed-at') or 'unknown time'}, {headers.get('x-retry-count', '?')} retries)")


def check_dlqs(rabbit: Rabbit, report: Report) -> None:
    section = "Dead-letter queues"
    try:
        queues = {q["name"]: q for q in rabbit.queues()}
    except HealthError as e:
        report.problems.append(Finding("rabbitmq", f"dead-letter queues could not be checked: {e}"))
        return
    for name in sorted(set(KNOWN_DLQS) | {n for n in queues if n.endswith(".dlq")}):
        q = queues.get(name)
        if q is None:
            report.ok(section, f"{name}: not created yet (its consumer has not connected since RabbitMQ started)")
            continue
        stat = int(q.get("messages_ready", 0)) + int(q.get("messages_unacknowledged", 0))
        try:
            peeked = rabbit.peek(name, PEEK_LIMIT)
        except HealthError as e:
            report.problems.append(Finding(f"rabbitmq:{name}", f"{name} could not be inspected: {e}", [f"RabbitMQ statistics say {stat} message(s)"] if stat else []))
            continue
        count = max(stat, len(peeked))              # the statistics lag by ~5s; a peek is exact, so trust whichever sees more
        if count == 0:
            report.ok(section, f"{name}: empty")
            continue
        details = [describe_dead_letter(m) for m in peeked[:SHOWN]]
        if count > len(details):
            details.append(f"... and {count - len(details)} more (npm run dlq:list -- {name} --limit {max(count, 50)})")
        report.problems.append(Finding(f"rabbitmq:{name}", f"{name}: {count} dead letter(s) waiting", details))


# ------------------------------------------------------------------------------------------------------------ outbox
DATABASES = {
    "wallet": {"label": "wallet outbox (event_publication)", "url_env": "WALLET_DB_URL", "service": "wallet-db", "user": "wallet", "db": "wallet"},
    "store": {"label": "store outbox (outbox_events)", "url_env": "STORE_DB_URL", "service": "store-db", "user": "store", "db": "store"},
}
# The correlation id is read out of the stored JSON text with a regex, so one malformed row cannot make the whole query fail.
CID_REGEX = r'"correlationId"\s*:\s*"([^"]+)"'


def wallet_queries(max_age: int, limit: int) -> dict[str, str]:
    return {
        "summary": (f"select count(*), count(*) filter (where publication_date < now() - interval '{max_age} seconds'), "
                    f"coalesce(extract(epoch from now() - min(publication_date))::bigint, 0) from event_publication where completion_date is null"),
        "rows": (f"select id, event_type, extract(epoch from now() - publication_date)::bigint, "
                 f"coalesce(substring(serialized_event from '{CID_REGEX}'), '-') "
                 f"from event_publication where completion_date is null and publication_date < now() - interval '{max_age} seconds' "
                 f"order by publication_date limit {limit}"),
    }


def store_queries(max_age: int, limit: int, diagnostics: bool = True) -> dict[str, str]:
    """diagnostics=False for a database whose failure-tracking migration (failed_attempts, last_error) has not been applied yet."""
    failing = "count(*) filter (where failed_attempts > 0)" if diagnostics else "0"
    error = "coalesce(regexp_replace(left(coalesce(last_error, ''), 200), '[\\r\\n\\t|]+', ' ', 'g'), '')" if diagnostics else "''"
    attempts = "failed_attempts" if diagnostics else "0"
    where = f"created_at < now() - interval '{max_age} seconds'" + (" or failed_attempts > 0" if diagnostics else "")
    return {
        "summary": (f"select count(*), count(*) filter (where created_at < now() - interval '{max_age} seconds'), "
                    f"coalesce(extract(epoch from now() - min(created_at))::bigint, 0), {failing} from outbox_events where published_at is null"),
        "rows": (f"select id, routing_key, extract(epoch from now() - created_at)::bigint, coalesce(payload->>'correlationId', '-'), {attempts}, {error} "
                 f"from outbox_events where published_at is null and ({where}) order by id limit {limit}"),
    }


class Database:
    def __init__(self, name: str, env, runner=subprocess.run):
        self.name, self.spec, self.env, self.runner = name, DATABASES[name], env, runner

    def available(self) -> bool:
        return bool(self.env.get("OUTBOX_FIXTURE_DIR") or self.env.get(self.spec["url_env"]) or shutil.which("docker"))

    def query(self, kind: str, sql: str) -> list[list[str]]:
        fixture_dir = self.env.get("OUTBOX_FIXTURE_DIR")
        if fixture_dir:
            return self._from_fixture(fixture_dir, kind, sql)
        url = self.env.get(self.spec["url_env"])
        base = ["psql", url] if url else ["docker", "compose", "exec", "-T", self.spec["service"], "psql", "-U", self.spec["user"], "-d", self.spec["db"]]
        try:
            result = self.runner(base + ["-X", "-A", "-t", "-F", "|", "-v", "ON_ERROR_STOP=1", "-c", sql], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            raise HealthError(f"cannot run psql ({e})") from e
        if result.returncode != 0:
            lines = [l for l in (result.stderr or "").strip().splitlines() if l.strip()]
            raise HealthError(lines[-1] if lines else f"psql exited with {result.returncode}")
        return [line.split("|") for line in result.stdout.splitlines() if line.strip()]

    def _from_fixture(self, directory: str, kind: str, sql: str) -> list[list[str]]:
        """psql output stored in files: <db>.summary and <db>.rows; <db>.error makes every query fail; <db>.no-diagnostics makes the failure columns 'not exist'."""
        if "failed_attempts" in sql and os.path.exists(os.path.join(directory, f"{self.name}.no-diagnostics")):
            raise HealthError('ERROR:  column "failed_attempts" does not exist')
        error_file = os.path.join(directory, f"{self.name}.error")
        if os.path.exists(error_file):
            with open(error_file) as f:
                raise HealthError(f.read().strip())
        path = os.path.join(directory, f"{self.name}.{kind}")
        if not os.path.exists(path):
            raise FileNotFoundError(path)
        with open(path) as f:
            return [line.split("|") for line in f.read().splitlines() if line.strip()]


def check_outbox(name: str, env, report: Report, max_age: int, runner=subprocess.run) -> None:
    section = "Outbox"
    db = Database(name, env, runner)
    label = db.spec["label"]
    if not db.available():
        report.ok(section, f"{label}: skipped (set {db.spec['url_env']}, or run where `docker compose` is available)")
        return
    diagnostics = True
    try:
        queries = (wallet_queries if name == "wallet" else store_queries)(max_age, 10)
        try:
            summary = db.query("summary", queries["summary"])
        except HealthError as e:
            if name == "store" and "failed_attempts" in str(e):          # the failure-tracking migration has not been applied yet
                diagnostics = False
                queries = store_queries(max_age, 10, diagnostics=False)
                summary = db.query("summary", queries["summary"])
                report.ok(section, f"{label}: failure diagnostics unavailable, run `php artisan migrate` (failed_attempts, last_error)")
            else:
                raise
        row = summary[0] if summary else ["0", "0", "0", "0"]
        total, stuck, oldest = int(row[0]), int(row[1]), int(row[2])
        failing = int(row[3]) if len(row) > 3 else 0
        rows = db.query("rows", queries["rows"]) if (stuck or failing) else []
    except FileNotFoundError as e:
        report.ok(section, f"{label}: skipped (no fixture {os.path.basename(str(e))})")
        return
    except (HealthError, ValueError, IndexError) as e:
        report.problems.append(Finding(f"outbox:{name}", f"{label} could not be checked: {e}"))
        return

    if not stuck and not failing:
        report.ok(section, f"{label}: {total} unpublished, none older than {human_duration(max_age)}" if total else f"{label}: nothing waiting")
        return
    parts = []
    if stuck:
        parts.append(f"{stuck} event(s) unpublished for more than {human_duration(max_age)} (oldest {human_duration(oldest)})")
    if failing:
        parts.append(f"{failing} failed to publish")
    details = [format_outbox_row(name, r) for r in rows[:SHOWN]]
    if len(rows) > SHOWN:
        details.append("... more rows exist")
    report.problems.append(Finding(f"outbox:{name}", f"{label}: " + "; ".join(parts), details))


def format_outbox_row(name: str, r: list[str]) -> str:
    if name == "wallet":
        _id, event_type, age, cid = (r + ["", "", "", ""])[:4]
        return f"cid={cid or '-'}  {event_type.rsplit('.', 1)[-1]}  unpublished for {human_duration(int(age or 0))}  (id {_id})"
    _id, key, age, cid, failed, error = (r + ["", "", "", "", "0", ""])[:6]
    tail = f", {failed} failed attempt(s): {clip(error)}" if failed and failed != "0" else ""
    return f"cid={cid or '-'}  {key}  #{_id}  unpublished for {human_duration(int(age or 0))}{tail}"


# ------------------------------------------------------------------------------------------------------------ output and entry point
def summary_text(report: Report) -> str:
    lines = [f"{len(report.problems)} health problem(s):"]
    for p in report.problems:
        lines.append(f"- {p.problem}")
        lines.extend(f"    {d}" for d in p.details)
    return "\n".join(lines)


def print_report(report: Report, out, quiet: bool) -> None:
    if quiet:
        if report.problems:
            print(summary_text(report), file=out)
        return
    sections: dict[str, list[str]] = {}
    for section, line in report.notes:
        sections.setdefault(section, []).append(f"  ok       {line}")
    for p in report.problems:
        section = "Dead-letter queues" if p.source.startswith("rabbitmq") else "Outbox"
        sections.setdefault(section, []).append(f"  PROBLEM  {p.problem}")
        sections[section].extend(f"             {d}" for d in p.details)
    for section in ("Dead-letter queues", "Outbox"):
        if section in sections:
            print(section, file=out)
            print("\n".join(sections[section]), file=out)
    print("Health: " + ("all clear." if not report.problems else f"{len(report.problems)} problem(s) found."), file=out)


def main(argv=None, env=None, out=None, runner=subprocess.run) -> int:
    env = os.environ if env is None else env
    out = out or sys.stdout
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("command", nargs="?", choices=["all", "dlq", "outbox"], default="all")
    parser.add_argument("--max-age-seconds", type=int, default=int(env.get("OUTBOX_MAX_AGE_SECONDS", DEFAULT_MAX_AGE_SECONDS)))
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.max_age_seconds < 0:
        parser.error("--max-age-seconds must be >= 0")

    report = Report()
    if args.command in ("all", "dlq"):
        check_dlqs(Rabbit(env), report)
    if args.command in ("all", "outbox"):
        for name in ("wallet", "store"):
            check_outbox(name, env, report, args.max_age_seconds, runner)

    if args.json:
        print(json.dumps({"ok": not report.problems, "checkedAt": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                          "problems": [{"source": p.source, "problem": p.problem, "details": p.details} for p in report.problems],
                          "notes": [{"section": s, "line": l} for s, l in report.notes]}, indent=2), file=out)
    else:
        print_report(report, out, args.quiet)
    return 1 if report.problems else 0


if __name__ == "__main__":
    sys.exit(main())
