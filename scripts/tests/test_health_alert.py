"""Tests for scripts/health_alert.py: one alert when a dead-letter queue is not empty, no spam while it stays that way, a reminder later,
and one message when it is over. Run with:  python3 -m unittest discover -s scripts/tests -p test_health_alert.py
Uses the permanent fixtures in mock-services/ (no broker, no database) and a temporary state file."""
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import health_alert as ha  # noqa: E402

RABBIT = ROOT / "mock-services" / "rabbitmq"
OUTBOX = ROOT / "mock-services" / "outbox"
T0 = datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc)


class Harness:
    """One scheduled run after another, sharing a state file and a webhook that records what it receives."""

    def __init__(self, test):
        self.dir = tempfile.TemporaryDirectory()
        test.addCleanup(self.dir.cleanup)
        self.state = str(Path(self.dir.name) / "state.json")
        self.sent = []
        self.fail_webhook = False
        self.clock = T0

    def opener(self, request, timeout=None):
        if self.fail_webhook:
            raise urllib.error.URLError("no route to host")
        self.sent.append(json.loads(request.data)["text"])
        return io.BytesIO(b"ok")

    def run(self, queues="queues.json", outbox="healthy", dlq=None, extra=(), webhook="https://hooks.example/x", minutes=0):
        self.clock = self.clock + timedelta(minutes=minutes)
        env = {"RABBIT_FIXTURE": str(RABBIT / queues), "OUTBOX_FIXTURE_DIR": str(OUTBOX / outbox), "HEALTH_HOST": "chatpay-test"}
        if dlq:
            env["RABBIT_DLQ_FIXTURE"] = str(RABBIT / dlq)
        argv = ["--state-file", self.state, *extra] + (["--webhook", webhook] if webhook else [])
        out, err = io.StringIO(), io.StringIO()
        code = ha.main(argv, env=env, out=out, err=err, opener=self.opener, now=lambda: self.clock)
        return code, out.getvalue(), err.getvalue()


class DeadLetterAlerting(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def test_healthy_is_silent_and_leaves_no_state_behind(self):
        code, out, err = self.h.run()

        self.assertEqual((code, out, err, self.h.sent), (0, "", "", []))
        self.assertFalse(Path(self.h.state).exists())

    def test_a_non_empty_dead_letter_queue_alerts_once_with_the_cids_and_exits_1(self):
        code, out, _ = self.h.run("queues.dead-letters.json", dlq="dlq-messages.json")

        self.assertEqual(code, 1)
        self.assertEqual(len(self.h.sent), 1)
        text = self.h.sent[0]
        self.assertTrue(text.startswith("ALERT on chatpay-test:"))
        self.assertIn("store.wallet-events.dlq: 2 dead letter(s) waiting", text)
        self.assertIn("cid=e2e-order-4711  transient  QueryException", text)
        self.assertIn("cid=poison-1  permanent  JsonException", text)
        self.assertEqual(out, "", "with a webhook nothing is printed")
        self.assertTrue(Path(self.h.state).exists())

    def test_the_same_problem_does_not_alert_again_on_the_next_runs(self):
        self.h.run("queues.dead-letters.json")
        codes = [self.h.run("queues.dead-letters.json", minutes=5)[0] for _ in range(3)]

        self.assertEqual(codes, [1, 1, 1], "the check still fails, so CI shows it")
        self.assertEqual(len(self.h.sent), 1, "but only one alert went out")

    def test_a_queue_that_grows_is_news_and_alerts_again(self):
        self.h.run("queues.dead-letters.json")                 # store.wallet-events.dlq: 2
        with tempfile.TemporaryDirectory() as d:
            bigger = Path(d, "q.json")
            queues = json.loads((RABBIT / "queues.dead-letters.json").read_text())
            for q in queues:
                if q["name"] == "store.wallet-events.dlq":
                    q["messages_ready"] = 3
            bigger.write_text(json.dumps(queues))
            env = {"RABBIT_FIXTURE": str(bigger), "OUTBOX_FIXTURE_DIR": str(OUTBOX / "healthy")}
            code = ha.main(["--state-file", self.h.state, "--webhook", "https://hooks.example/x"], env=env, out=io.StringIO(), err=io.StringIO(),
                           opener=self.h.opener, now=lambda: T0 + timedelta(minutes=5))

        self.assertEqual(code, 1)
        self.assertEqual(len(self.h.sent), 2)
        self.assertIn("store.wallet-events.dlq: 3 dead letter(s) waiting", self.h.sent[1])

    def test_another_queue_joining_the_problem_alerts_again(self):
        self.h.run("queues.dead-letters.json")
        self.h.run("queues.chat-dead-letters.json", minutes=5)           # a different queue is now the one that is not empty

        self.assertEqual(len(self.h.sent), 2)
        self.assertIn("chat.wallet-events.dlq", self.h.sent[1])

    def test_a_reminder_is_sent_when_it_is_still_there_after_the_repeat_window(self):
        self.h.run("queues.dead-letters.json")
        self.h.run("queues.dead-letters.json", minutes=359)
        self.assertEqual(len(self.h.sent), 1, "inside the window")

        self.h.run("queues.dead-letters.json", minutes=1)                # 360 minutes after the alert

        self.assertEqual(len(self.h.sent), 2)
        self.assertTrue(self.h.sent[1].startswith("REMINDER on chatpay-test:"))

    def test_a_repeat_window_of_zero_alerts_on_every_run(self):
        for minutes in (0, 1, 1):
            self.h.run("queues.dead-letters.json", extra=["--repeat-after-minutes", "0"], minutes=minutes)
        self.assertEqual(len(self.h.sent), 3)

    def test_when_the_queue_is_empty_again_one_recovery_message_goes_out_and_then_silence(self):
        self.h.run("queues.dead-letters.json")

        first = self.h.run("queues.json", minutes=5)
        second = self.h.run("queues.json", minutes=5)

        self.assertEqual((first[0], second[0]), (0, 0))
        self.assertEqual(len(self.h.sent), 2)
        self.assertIn("RECOVERED on chatpay-test: all health checks pass again", self.h.sent[1])
        self.assertIn("store.wallet-events.dlq: 2 dead letter(s) waiting", self.h.sent[1], "says what was wrong")
        self.assertFalse(Path(self.h.state).exists())

    def test_without_a_webhook_the_alert_is_printed_for_cron_to_mail(self):
        code, out, _ = self.h.run("queues.dead-letters.json", dlq="dlq-messages.json", webhook=None)

        self.assertEqual(code, 1)
        self.assertTrue(out.startswith("ALERT on chatpay-test:"))
        self.assertIn("cid=poison-1", out)
        self.assertEqual(self.h.sent, [])

    def test_a_webhook_that_cannot_be_reached_exits_2_remembers_nothing_and_is_retried_next_run(self):
        self.h.fail_webhook = True
        code, _, err = self.h.run("queues.dead-letters.json")

        self.assertEqual(code, 2)
        self.assertIn("could not deliver the alert to the webhook: <urlopen error no route to host>", err)
        self.assertFalse(Path(self.h.state).exists())

        self.h.fail_webhook = False
        code, _, _ = self.h.run("queues.dead-letters.json", minutes=1)
        self.assertEqual((code, len(self.h.sent)), (1, 1), "delivered on the retry")

    def test_dry_run_prints_and_remembers_nothing(self):
        code, out, _ = self.h.run("queues.dead-letters.json", extra=["--dry-run"])

        self.assertEqual(code, 1)
        self.assertIn("ALERT on chatpay-test", out)
        self.assertEqual(self.h.sent, [])
        self.assertFalse(Path(self.h.state).exists())

    def test_an_unreadable_state_file_means_alert_not_crash(self):
        Path(self.h.state).write_text("{not json")

        code, _, _ = self.h.run("queues.dead-letters.json")

        self.assertEqual((code, len(self.h.sent)), (1, 1))

    def test_an_unreachable_management_api_is_alerted_too(self):
        out, err = io.StringIO(), io.StringIO()
        code = ha.main(["--state-file", self.h.state, "--webhook", "https://hooks.example/x"], env={"RABBIT": "http://127.0.0.1:1", "HEALTH_HOST": "chatpay-test"},
                       out=out, err=err, opener=self.h.opener, now=lambda: T0)

        self.assertEqual(code, 1)
        self.assertIn("dead-letter queues could not be checked", self.h.sent[0])


class WhatIsChecked(unittest.TestCase):
    def setUp(self):
        self.h = Harness(self)

    def test_by_default_only_dead_letters_are_checked_and_all_adds_the_outbox(self):
        default = self.h.run("queues.json", outbox="wallet-stuck")
        self.assertEqual((default[0], self.h.sent), (0, []), "a stuck outbox is not a dead-letter alert")

        everything = self.h.run("queues.json", outbox="wallet-stuck", extra=["--check", "all"])
        self.assertEqual(everything[0], 1)
        self.assertIn("wallet outbox (event_publication): 2 event(s) unpublished for more than 5m", self.h.sent[0])

    def test_the_webhook_can_come_from_the_environment(self):
        out = io.StringIO()
        code = ha.main(["--state-file", self.h.state], env={"RABBIT_FIXTURE": str(RABBIT / "queues.dead-letters.json"), "OUTBOX_FIXTURE_DIR": str(OUTBOX / "healthy"),
                                                        "HEALTH_WEBHOOK_URL": "https://hooks.example/from-env", "HEALTH_HOST": "h"},
                       out=out, err=io.StringIO(), opener=self.h.opener, now=lambda: T0)
        self.assertEqual((code, len(self.h.sent), out.getvalue()), (1, 1, ""))


class Fingerprint(unittest.TestCase):
    def test_it_ignores_ages_so_a_stuck_outbox_does_not_alert_every_run(self):
        a = [{"source": "outbox:wallet", "problem": "wallet outbox: 2 event(s) unpublished for more than 5m (oldest 40m)", "details": []}]
        b = [{"source": "outbox:wallet", "problem": "wallet outbox: 2 event(s) unpublished for more than 5m (oldest 45m)", "details": []}]
        self.assertEqual(ha.fingerprint(a), ha.fingerprint(b))

    def test_it_notices_growth_and_other_queues_and_ignores_order(self):
        two = {"source": "rabbitmq:a.dlq", "problem": "a.dlq: 2 dead letter(s) waiting", "details": []}
        three = {"source": "rabbitmq:a.dlq", "problem": "a.dlq: 3 dead letter(s) waiting", "details": []}
        other = {"source": "rabbitmq:b.dlq", "problem": "b.dlq: 1 dead letter(s) waiting", "details": []}
        self.assertNotEqual(ha.fingerprint([two]), ha.fingerprint([three]))
        self.assertNotEqual(ha.fingerprint([two]), ha.fingerprint([two, other]))
        self.assertEqual(ha.fingerprint([two, other]), ha.fingerprint([other, two]))


if __name__ == "__main__":
    unittest.main()
