"""Tests for scripts/health_check.py: dead-letter queue depth and stuck / unpublished outbox rows.
Run with:  python3 -m unittest discover -s scripts/tests -p test_health_check.py
Driven by permanent fixtures in mock-services/ (queue lists, dead-letter messages, psql output): no broker and no database needed."""
import io
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import health_check as hc  # noqa: E402

RABBIT = ROOT / "mock-services" / "rabbitmq"
OUTBOX = ROOT / "mock-services" / "outbox"


def env_for(queues="queues.json", outbox="healthy", dlq=None):
    env = {"RABBIT_FIXTURE": str(RABBIT / queues), "OUTBOX_FIXTURE_DIR": str(OUTBOX / outbox)}
    if dlq:
        env["RABBIT_DLQ_FIXTURE"] = str(RABBIT / dlq)
    return env


def run(argv=(), env=None, runner=subprocess.run):
    out = io.StringIO()
    code = hc.main(list(argv), env=env if env is not None else env_for(), out=out, runner=runner)
    return code, out.getvalue()


class DeadLetterDepth(unittest.TestCase):
    def test_all_dead_letter_queues_empty_is_healthy(self):
        code, text = run()
        self.assertEqual(code, 0)
        self.assertIn("chat.wallet-events.dlq: empty", text)
        self.assertIn("Health: all clear.", text)

    def test_a_non_empty_queue_fails_and_lists_each_message_with_its_cid_and_error(self):
        code, text = run(env=env_for("queues.dead-letters.json", dlq="dlq-messages.json"))

        self.assertEqual(code, 1)
        self.assertIn("store.wallet-events.dlq: 2 dead letter(s) waiting", text)
        self.assertIn("cid=e2e-order-4711  transient  QueryException: SQLSTATE[08006] connection to server failed", text)
        self.assertIn("(from store.wallet-events, failed 2026-11-20T09:12:01.000Z, 5 retries)", text)
        self.assertIn("cid=poison-1  permanent  JsonException: Syntax error", text)

    def test_the_cid_comes_from_the_body_when_the_header_is_missing(self):
        code, text = run(env=env_for("queues.chat-dead-letters.json", dlq="dlq-messages.json"))
        self.assertEqual(code, 1)
        self.assertIn("chat.wallet-events.dlq: 1 dead letter(s) waiting", text)
        self.assertIn("cid=from-the-body-9", text)

    def test_the_statistics_lag_so_a_peek_that_sees_more_wins(self):
        with tempfile.TemporaryDirectory() as d:
            queues = Path(d, "q.json")
            queues.write_text(json.dumps([{"name": "chat.wallet-events.dlq", "messages_ready": 0, "messages_unacknowledged": 0}]))
            messages = Path(d, "m.json")
            messages.write_text(json.dumps({"chat.wallet-events.dlq": [{"payload": "{}", "properties": {"headers": {"x-correlation-id": "just-arrived"}}}]}))
            code, text = run(env={"RABBIT_FIXTURE": str(queues), "RABBIT_DLQ_FIXTURE": str(messages), "OUTBOX_FIXTURE_DIR": str(OUTBOX / "healthy")})

        self.assertEqual(code, 1)
        self.assertIn("chat.wallet-events.dlq: 1 dead letter(s) waiting", text)
        self.assertIn("cid=just-arrived", text)

    def test_only_a_few_are_shown_and_the_rest_counted(self):
        with tempfile.TemporaryDirectory() as d:
            queues = Path(d, "q.json")
            queues.write_text(json.dumps([{"name": "store.wallet-events.dlq", "messages_ready": 12, "messages_unacknowledged": 0}]))
            code, text = run(env={"RABBIT_FIXTURE": str(queues), "RABBIT_DLQ_FIXTURE": str(RABBIT / "dlq-messages.json"), "OUTBOX_FIXTURE_DIR": str(OUTBOX / "healthy")})
        self.assertIn("store.wallet-events.dlq: 12 dead letter(s) waiting", text)
        self.assertIn("... and 10 more (npm run dlq:list -- store.wallet-events.dlq --limit 50)", text)

    def test_any_queue_named_dlq_is_checked_and_a_missing_one_is_not_a_problem(self):
        with tempfile.TemporaryDirectory() as d:
            queues = Path(d, "q.json")
            queues.write_text(json.dumps([{"name": "billing.events.dlq", "messages_ready": 1, "messages_unacknowledged": 0}]))
            code, text = run(["dlq"], env={"RABBIT_FIXTURE": str(queues)})
        self.assertEqual(code, 1)
        self.assertIn("billing.events.dlq: 1 dead letter(s) waiting", text)
        self.assertIn("chat.wallet-events.dlq: not created yet", text)

    def test_an_unreachable_management_api_is_itself_a_problem(self):
        code, text = run(["dlq"], env={"RABBIT": "http://127.0.0.1:1"})
        self.assertEqual(code, 1)
        self.assertIn("dead-letter queues could not be checked: cannot reach the RabbitMQ management API", text)


class OutboxThresholds(unittest.TestCase):
    def test_nothing_waiting_is_healthy(self):
        code, text = run(["outbox"], env=env_for(outbox="healthy"))
        self.assertEqual(code, 0)
        self.assertIn("wallet outbox (event_publication): nothing waiting", text)
        self.assertIn("store outbox (outbox_events): nothing waiting", text)

    def test_wallet_events_unpublished_longer_than_the_threshold_fail_with_their_cids(self):
        code, text = run(["outbox"], env=env_for(outbox="wallet-stuck"))

        self.assertEqual(code, 1)
        self.assertIn("wallet outbox (event_publication): 2 event(s) unpublished for more than 5m (oldest 40m)", text)
        self.assertIn("cid=cid-wallet-1  TransferCompleted  unpublished for 40m", text)
        self.assertIn("cid=-  SettlementCompleted  unpublished for 15m", text)

    def test_store_rows_that_failed_to_publish_show_their_last_error_even_when_young(self):
        code, text = run(["outbox"], env=env_for(outbox="store-failing"))

        self.assertEqual(code, 1)
        self.assertIn("store outbox (outbox_events): 1 event(s) unpublished for more than 5m (oldest 12m); 2 failed to publish", text)
        self.assertIn("cid=e2e-order-4711  order.paid  #41  unpublished for 12m, 3 failed attempt(s): AMQPConnectionClosedException: Broken pipe or closed connection", text)
        self.assertIn("#42", text)

    def test_a_store_without_the_failure_columns_is_still_checked_and_told_to_migrate(self):
        code, text = run(["outbox"], env=env_for(outbox="store-no-diagnostics"))
        self.assertEqual(code, 1)
        self.assertIn("failure diagnostics unavailable, run `php artisan migrate`", text)
        self.assertIn("1 event(s) unpublished for more than 5m", text)

    def test_the_threshold_is_what_the_query_asks_for_and_a_connection_string_is_used_when_given(self):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="0|0|0\n" if "event_publication" in cmd[-1] else "0|0|0|0\n", stderr="")

        code, _ = run(["outbox", "--max-age-seconds", "120"], env={"WALLET_DB_URL": "postgres://u:p@h/w", "STORE_DB_URL": "postgres://u:p@h/s"}, runner=runner)

        self.assertEqual(code, 0)
        self.assertEqual([c[:2] for c in calls], [["psql", "postgres://u:p@h/w"], ["psql", "postgres://u:p@h/s"]])
        self.assertTrue(all("interval '120 seconds'" in c[-1] for c in calls))

    def test_without_a_connection_string_docker_compose_exec_is_used(self):
        calls = []

        def runner(cmd, **kw):
            calls.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, stdout="0|0|0\n", stderr="")

        with mock.patch.object(hc.shutil, "which", return_value="/usr/bin/docker"):
            run(["outbox"], env={}, runner=runner)

        self.assertEqual(calls[0][:9], ["docker", "compose", "exec", "-T", "wallet-db", "psql", "-U", "wallet", "-d"])
        self.assertEqual(calls[1][4], "store-db")

    def test_a_database_that_cannot_be_queried_is_a_problem_and_the_other_is_still_checked(self):
        code, text = run(["outbox"], env=env_for(outbox="db-error"))
        self.assertEqual(code, 1)
        self.assertIn("wallet outbox (event_publication) could not be checked: psql: error: connection to server", text)
        self.assertIn("store outbox (outbox_events): nothing waiting", text)

    def test_with_no_way_to_reach_the_databases_the_check_is_skipped_not_failed(self):
        with mock.patch.object(hc.shutil, "which", return_value=None):
            code, text = run(["outbox"], env={})
        self.assertEqual(code, 0)
        self.assertIn("skipped (set WALLET_DB_URL", text)

    def test_the_cid_regex_reads_it_out_of_stored_json_text(self):
        import re
        self.assertEqual(re.search(hc.CID_REGEX, '{"version":1,"correlationId":"abc-123","amountMinor":5}').group(1), "abc-123")
        self.assertIsNone(re.search(hc.CID_REGEX, "not json {{{"))
        for sql in hc.store_queries(300, 10, diagnostics=False).values():
            self.assertNotIn("failed_attempts", sql)


class Output(unittest.TestCase):
    def test_quiet_is_silent_when_healthy_and_lists_only_problems_otherwise(self):
        self.assertEqual(run(["--quiet"]), (0, ""))
        code, text = run(["--quiet"], env=env_for("queues.dead-letters.json"))
        self.assertEqual(code, 1)
        self.assertTrue(text.startswith("1 health problem(s):\n- store.wallet-events.dlq: 2 dead letter(s) waiting"))

    def test_json_names_the_problems(self):
        code, text = run(["--json"], env=env_for("queues.dead-letters.json", outbox="wallet-stuck"))
        data = json.loads(text)
        self.assertEqual(code, 1)
        self.assertFalse(data["ok"])
        self.assertEqual({p["source"] for p in data["problems"]}, {"rabbitmq:store.wallet-events.dlq", "outbox:wallet"})
        self.assertTrue(json.loads(run(["--json"])[1])["ok"])

    def test_durations_are_readable(self):
        self.assertEqual([hc.human_duration(s) for s in (5, 89, 90, 2400, 5400, 7200, 200000)], ["5s", "89s", "2m", "40m", "1.5h", "2h", "2.3d"])


if __name__ == "__main__":
    unittest.main()
