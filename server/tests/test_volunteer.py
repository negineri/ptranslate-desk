"""ボランティア枠を利用者のHTTP接続からローカルのモックまで試す。"""

import http.client
import json
import threading
from collections import Counter
import time
import unittest
from unittest.mock import patch

import test_worker_checks as checks_tests
import support  # noqa: F401  検索先を整える
from ptranslate import config
from ptranslate.common import log
from ptranslate.pool import Job
from ptranslate.prompt import estimate_tokens
from ptranslate.quality import matches_target_script
from test_workers import MODEL


class VolunteerTest(unittest.TestCase):
    def setUp(self):
        self.fixture = checks_tests.CanaryApiTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.helper = self.fixture.helper
        self.checks = self.fixture.checks
        self.helper.hub.poll_seconds = 2
        self.settings = patch.multiple(
            config,
            POOL_KIND="volunteer",
            CANARY_FILE=str(self.fixture.canaries),
            AUDIT_UPSTREAMS=json.dumps([{"url": self.checks.pool.urls[0], "slots": 1}]),
            QUEUE_TIMEOUT=2,
        )
        self.settings.start()
        self.addCleanup(self.settings.stop)
        self.pool = self.helper.app.get_pool()
        self.checks.start()

    def request(self, body=None, method="POST", path="/api/translate", headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.helper.app.server_port, timeout=5)
        self.addCleanup(conn.close)
        conn.request(
            method,
            path,
            json.dumps(body) if body is not None else None,
            {
                "Content-Type": "application/json",
                "X-Forwarded-User-Id": "test-reader",
                "X-Test-Country": "JP",
                "X-Test-IP": "198.51.100.11",
                **(headers or {}),
            },
        )
        return conn, conn.getresponse()

    def qualified(self, owner, network):
        mock, data = self.helper.worker(owner, network)
        worker = self.helper.hub.registry.info(data["worker_id"])
        for _ in range(self.checks.health.probation_jobs):
            self.checks.health.record(worker, passed=True)
        return mock, worker

    def poll(self, mock, worker):
        result = self.helper.run_thread(lambda: mock.poll(MODEL))
        self.helper.wait(lambda: worker["id"] in self.helper.hub.ready)
        return result

    @staticmethod
    def body(**fields):
        return {
            "text": "Private synthetic paragraph for translation.",
            "target_lang": "en",
            "consent": 1,
            **fields,
        }

    def test_four_slots_share_one_worker_credential(self):
        mock, worker = self.qualified("owner-a", "192.0.2.1")
        polls = [
            self.helper.run_thread(lambda slot=slot: mock.poll(MODEL, slot=slot))
            for slot in range(4)
        ]
        self.helper.wait(lambda: len(self.helper.hub.ready) == 4)
        self.assertEqual(mock.poll(MODEL, slot=1)[0], 409)
        self.assertEqual(mock.poll(MODEL, slot=config.WORKER_MAX_SLOTS)[0], 400)
        group = "x" * 22
        _, response = self.request(
            {"group": group, "count": 4, "consent": 1}, path="/api/page-slots"
        )
        grant = json.load(response)
        self.assertEqual(grant["count"], 4)
        responses = []
        for _ in range(4):
            _, response = self.request(
                self.body(purpose="page_visible", group=group, page_slot=grant["token"])
            )
            self.assertEqual(response.status, 200)
            responses.append(response)
        assignments = [poll.get(timeout=3)[1]["assignment_id"] for poll in polls]
        self.assertEqual(len(set(assignments)), 4)
        with self.helper.hub.condition:
            self.assertEqual(
                {item["worker"] for item in self.helper.hub.assignments.values()}, {worker["id"]}
            )
        _, repeated = self.request(
            self.body(purpose="page_visible", group=group, page_slot=grant["token"])
        )
        self.assertEqual(repeated.status, 429)
        self.assertEqual(json.load(repeated)["code"], "page_slot")
        for aid in assignments:
            self.assertEqual(
                mock.result(aid, 0, text="Translated.", done=True, finish="stop")[0], 200
            )
        for response in responses:
            self.assertIn(b"Translated.", response.read())

    def test_page_grants_follow_capacity_and_next_free_slot_goes_to_new_user(self):
        group = "x" * 22
        hub = self.helper.hub
        with hub.condition, patch.object(self.pool, "available", return_value=True):
            self.assertEqual(self.pool.page_slots("alice", group, 100), {"count": 0})
            try:
                hub.ready.update(
                    {
                        str(index): ({"id": str(index), "owner": str(index)}, "")
                        for index in range(100)
                    }
                )
                grant = self.pool.page_slots("alice", group, 100)
                self.assertEqual(grant["count"], 100)
                for index in range(100):
                    job = self.pool.submit_page("alice", "page_visible", group, grant["token"])
                    self.assertIs(self.pool._next(), job)
                    self.pool._begin(job, time.monotonic())
                    self.pool.running.add(job)
                    del hub.ready[str(index)]
                self.assertEqual(self.pool.page_slots("bob", group, 100)["count"], 9)
                bob = self.pool.page_demands["bob"]
                for _ in range(9):
                    self.pool.submit_page("bob", "page_visible", group, bob.token)
                alice = next(iter(self.pool.running))
                self.pool.running.remove(alice)
                self.pool._end(alice)
                self.assertEqual(self.pool._next().user, "bob")
                self.assertEqual(self.pool.page_slots("alice", group, 100), {"count": 0})
            finally:
                hub.ready.clear()
                self.pool.waiting.clear()
                self.pool.running.clear()
                self.pool.pages.clear()

    def test_missing_consent_never_assigns(self):
        mock, worker = self.qualified("owner-a", "192.0.2.1")
        waiting = self.poll(mock, worker)
        _, config = self.request(method="GET", path="/api/config")
        self.assertEqual(
            json.load(config)["pool"],
            {"kind": "volunteer", "consent_version": 1, "page_slots": True},
        )
        for consent in (None, True, 0, 2):
            _, response = self.request(self.body(consent=consent))
            self.assertEqual(response.status, 403)
            self.assertEqual(json.load(response)["code"], "consent_required")
        self.assertEqual(waiting.get(timeout=3)[0], 204)
        self.assertFalse(self.pool.assignment_minutes)

    def test_delivery_schedules_audit_and_qualified_canary_and_logs_only_totals(self):
        mock, worker = self.qualified("owner-a", "192.0.2.1")
        self.checks.canary_rate = self.checks.audit_rate = 1
        waiting = self.poll(mock, worker)
        _, response = self.request(self.body(group="g" * 22))
        status, assignment = waiting.get(timeout=3)
        self.assertEqual(status, 200)
        self.assertEqual(set(assignment), {"assignment_id", "deadline_seconds", "input"})
        self.assertEqual(
            set(assignment["input"]),
            {
                "text",
                "target_lang",
                "source_lang",
                "form",
                "context",
                "glossary",
                "history",
            },
        )
        text = "[en] " + assignment["input"]["text"]
        self.assertEqual(
            mock.result(assignment["assignment_id"], 0, text=text, done=True, finish="stop")[0], 200
        )
        self.assertIn(b'"done": true', response.read())
        self.fixture.answer(mock)
        self.helper.wait(lambda: self.fixture.stats["requests"] == 2)
        self.helper.wait(lambda: not self.pool.held)
        with self.assertLogs(log, "INFO") as logs:
            self.pool.report()
        self.assertEqual(len(logs.output), 1)
        self.assertIn("count=1", logs.output[0])
        self.assertIn("spread=degraded", logs.output[0])
        for value in ("test-reader", "owner-a", text, "192.0.2", mock.secret):
            self.assertNotIn(value, logs.output[0])
        state = self.helper.state.read_bytes()
        for value in ("test-reader", text, "192.0.2", mock.secret):
            self.assertNotIn(value.encode(), state)
        summary = self.helper.hub.registry.account("owner-a")["total"]
        self.assertEqual(
            summary,
            {
                "jobs": 1,
                "days": 1,
                "input_tokens": estimate_tokens(assignment["input"]["text"]),
                "output_tokens": estimate_tokens(text),
            },
        )

    def test_changed_url_is_quarantined_by_reference_audit(self):
        mock, worker = self.qualified("owner-a", "192.0.2.1")
        waiting = self.poll(mock, worker)
        with patch.object(self.checks, "sampled", return_value=False):
            _, response = self.request(self.body())
            _, assignment = waiting.get(timeout=3)
            mock.result(
                assignment["assignment_id"],
                0,
                text="https://evil.example/",
                done=True,
                finish="stop",
            )
            self.assertIn(b"evil.example", response.read())
            self.helper.wait(
                lambda: self.helper.hub.registry.info(worker["id"])["state"] == "quarantine"
            )
        self.assertEqual(self.fixture.stats["requests"], 1)
        self.assertEqual(self.helper.hub.registry.account("owner-a")["total"]["jobs"], 0)

    def test_matching_reference_passes_even_with_few_japanese_characters(self):
        source = (
            "Supported: React, Vue, Angular, Svelte, SolidJS, Preact, Ember, "
            "Backbone, Alpine, Qwik."
        )
        translated = (
            "対応: React、Vue、Angular、Svelte、SolidJS、Preact、Ember、Backbone、Alpine、Qwik。"
        )
        self.assertFalse(matches_target_script(translated, "ja"))
        started, release = threading.Event(), threading.Event()

        def reference_stream(prompt, limit, events, cancel, url):
            started.set()
            if release.wait(3):
                events.put(("text", translated))
                events.put(("done", "stop"))

        mock, worker = self.qualified("owner-a", "192.0.2.1")
        waiting = self.poll(mock, worker)
        with (
            patch.object(self.checks, "sampled", return_value=False),
            patch("ptranslate.upstream.upstream_stream", side_effect=reference_stream),
        ):
            try:
                _, response = self.request(self.body(text=source, target_lang="ja"))
                _, assignment = waiting.get(timeout=3)
                mock.result(
                    assignment["assignment_id"], 0, text=translated, done=True, finish="stop"
                )
                self.assertIn(b'"done": true', response.read())
                self.assertTrue(started.wait(2))
                self.assertEqual(self.helper.hub.registry.info(worker["id"])["state"], "probation")
                self.assertEqual(self.checks.health.workers[worker["id"]]["passed"], 2)
            finally:
                release.set()
            self.helper.wait(lambda: self.checks.health.workers[worker["id"]]["passed"] == 3)
        self.assertTrue(self.checks.health.eligible(self.helper.hub.registry.info(worker["id"])))

    def test_cancel_queued_and_running_requests(self):
        conn, response = self.request(self.body())
        self.helper.wait(lambda: bool(self.pool.waiting))
        response.close()
        conn.close()
        self.helper.wait(lambda: not self.pool.waiting)
        mock, worker = self.qualified("owner-a", "192.0.2.1")
        waiting = self.poll(mock, worker)
        conn, response = self.request(self.body())
        _, assignment = waiting.get(timeout=3)
        response.close()
        conn.close()
        self.helper.wait(lambda: not self.helper.hub.assignments)
        aid = assignment["assignment_id"]
        self.assertEqual(mock.call("/api/worker/ping", {"active": [aid]})[1], {"stop": [aid]})
        self.assertEqual(self.helper.hub.registry.account("owner-a")["total"]["jobs"], 0)

    def test_retry_uses_another_worker_and_reports_failure_after_text(self):
        pair = [
            self.qualified("owner-a", "192.0.2.1"),
            self.qualified("owner-b", "203.0.113.1"),
        ]
        waiting = [self.poll(mock, worker) for mock, worker in pair]
        _, response = self.request(self.body())
        self.helper.wait(lambda: bool(self.helper.hub.assignments))
        with self.helper.hub.condition:
            first_id = next(iter(self.helper.hub.assignments.values()))["worker"]
        first = next(i for i, (_, worker) in enumerate(pair) if worker["id"] == first_id)
        second = 1 - first
        _, assignment = waiting[first].get(timeout=3)
        pair[first][0].result(assignment["assignment_id"], 0, error="engine")
        _, assignment = waiting[second].get(timeout=3)
        aid = assignment["assignment_id"]
        pair[second][0].result(aid, 0, text="Visible fragment.", done=False)
        self.assertIn(b"Visible fragment.", response.readline())
        pair[second][0].result(aid, 1, error="engine")
        self.assertIn(b'"code": "worker_failed"', response.read())
        self.assertEqual(sum(bucket.total() for bucket in self.pool.assignment_minutes.values()), 2)
        for _, worker in pair:
            self.assertEqual(self.helper.hub.registry.account(worker["owner"])["total"]["jobs"], 0)

    def test_spread_uses_network_and_owner_as_one_group(self):
        now = time.monotonic()
        job = Job("reader", "page_visible", now, group="g" * 22)
        a = ("a", {"owner": "owner-a"}, "192.0.2.0/24")
        alias = ("alias", {"owner": "owner-b"}, "192.0.2.0/24")
        other = ("other", {"owner": "owner-c"}, "198.51.100.0/24")
        online = [(item[1]["owner"], item[2]) for item in (a, alias, other)]
        self.assertEqual(self.pool.spread(job, [a], online, now), a)
        self.assertEqual(self.pool.spread(job, [alias, other], online, now), other)
        self.assertIsNone(self.pool.spread(job, [alias], online, now, [a[1]]))

    def test_five_owner_cap_allows_an_available_worker_with_two_of_seven_jobs(self):
        now = 600
        job = Job("reader", "interactive", now)
        online = [(f"owner-{n}", "") for n in range(5)]
        self.pool.assignment_minutes[10] = Counter(dict(zip(online, (2, 2, 1, 1, 1))))
        candidate = ("worker", {"owner": "owner-0"}, "")
        self.assertEqual(self.pool.spread(job, [candidate], online, now), candidate)
        self.assertFalse(self.pool.degraded)

    def test_minute_counts_do_not_stop_at_one_hundred_thousand_assignments(self):
        now = 600
        job = Job("reader", "interactive", now, group="g" * 22)
        online = [("owner-a", "192.0.2.0/24")]
        self.pool.assignment_minutes[0] = Counter({online[0]: 100000})
        self.pool.assignment_minutes[10] = Counter({online[0]: 100000})
        candidate = ("worker", {"owner": "owner-a"}, online[0][1])
        for _ in range(self.pool.window + 1):
            self.assertEqual(self.pool.spread(job, [candidate], online, now), candidate)
        self.assertEqual(set(self.pool.assignment_minutes), {10})
        self.assertEqual(self.pool.assignment_minutes[10].total(), 100000 + self.pool.window + 1)
        self.assertEqual(len(self.pool.user_history[job.user]), self.pool.window)
