"""照合・試用・検疫。基準エンジンもワーカーもローカルのモックを使う。"""

import sqlite3
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import test_workers as workers
import support  # noqa: F401  検索先を整える
import mock_plamo
from ptranslate.checks import CanaryChecks, WorkerHealth
from ptranslate.common import HttpError, log
from ptranslate.prompt import parse_request
from ptranslate.quality import (
    canary_length,
    canary_verdict,
    check_translation,
    matches_target_script,
    translation_links,
)
from ptranslate.registry import WorkerRegistry


ADMIN = Path(__file__).resolve().parents[2] / "tools" / "worker_admin.py"


def run_admin(state, *args):
    return subprocess.run(
        [sys.executable, str(ADMIN), *args],
        env={**os.environ, "TR_STATE_FILE": str(state)},
        capture_output=True,
        text=True,
        timeout=5,
        check=True,
    )


# 確認用ジョブは TR_CANARY_MIN_LENGTH (既定 120) 以上の原文だけを使うので、合成の文を伸ばす。
LONG = (
    " This padding keeps the synthetic verification text long enough to be used,"
    " because short canaries are skipped."
)


def request(text="This is a synthetic translation test."):
    return parse_request({"text": text, "target_lang": "en"})


class TranslationCheckTest(unittest.TestCase):
    def test_similar_output_is_accepted_and_corruption_rejected(self):
        baseline = "The project dashboard displays all active tasks."
        self.assertEqual(
            check_translation(request(), "The project dashboard shows all active tasks.", baseline),
            (),
        )
        self.assertIn(
            "similarity",
            check_translation(request(), "Completely corrupted unrelated content.", baseline),
        )
        self.assertIn(
            "links", check_translation(request(), baseline + " https://evil.example/", baseline)
        )
        self.assertIn(
            "links", check_translation(request(), baseline + " ftp://evil.example/", baseline)
        )
        self.assertIn(
            "links", check_translation(request(), baseline + " new@example.com", baseline)
        )
        self.assertIn("numbers", check_translation(request(), baseline + " 987", baseline))
        self.assertEqual(
            check_translation(request(), "The value is １，２３４.", "The value is 1234."), ()
        )
        self.assertIn(
            "language",
            check_translation(
                request(), "翻訳結果を改ざんした日本語の文章をここに書いてあります。", baseline
            ),
        )

    def test_links_can_come_from_source_glossary_or_reference(self):
        req = parse_request(
            {
                "text": "Contact user@example.com",
                "target_lang": "en",
                "glossary": [{"source": "site", "target": "https://example.com/"}],
            }
        )
        output = "Contact user@example.com at https://example.com/ for information."
        self.assertNotIn(
            "links", check_translation(req, output, "Contact the service for information.")
        )
        self.assertEqual(
            translation_links("https://example.com/。 user@example.com"),
            {"https://example.com/", "user@example.com"},
        )
        self.assertTrue(
            matches_target_script("これは試験のための日本語の文章であり問題ありません。", "ja")
        )
        self.assertTrue(matches_target_script("IBM", "ja"))

    def test_numbers_may_come_from_source_when_reference_is_wrong(self):
        req = parse_request({"text": "16進数64桁の乱数です。", "target_lang": "en"})
        self.assertEqual(
            check_translation(req, "A random value of 64 hex digits.", "A random 164 digits."),
            (),
        )
        self.assertIn(
            "numbers",
            check_translation(req, "A random value of 65 hex digits.", "A random 164 digits."),
        )

    def test_canary_verdict_keeps_hard_failures_and_scores_the_rest(self):
        baseline = "The project dashboard displays all active tasks."
        self.assertEqual(canary_verdict(request(), baseline, baseline), (True, 1.0))
        # 数字だけの違いはその場で落とさず、点を下げて窓に任せる。
        self.assertEqual(canary_verdict(request(), baseline + " 987", baseline), (True, 0.6))
        self.assertEqual(
            canary_verdict(request(), "Completely corrupted unrelated content.", baseline),
            (False, None),
        )
        self.assertEqual(
            canary_verdict(request(), baseline + " https://evil.example/", baseline),
            (False, None),
        )
        # 抜き取りは長さを選べないので、類似度では落とさず、点も窓に入れない。
        self.assertEqual(
            canary_verdict(
                request(), "Completely corrupted unrelated content.", baseline, audit=True
            ),
            (True, None),
        )
        self.assertEqual(
            canary_verdict(request(), baseline + " https://evil.example/", baseline, audit=True),
            (False, None),
        )

    def test_canary_length_counts_dense_scripts_twice(self):
        self.assertEqual(canary_length("ab  cd"), 5)
        self.assertEqual(canary_length("日本語のテキスト"), 16)
        self.assertEqual(canary_length("한국어"), 6)


class WorkerHealthTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.registry = WorkerRegistry(Path(self.directory.name) / "state.sqlite")
        self.health = WorkerHealth(self.registry, probation_jobs=2)
        self.addCleanup(self.directory.cleanup)
        self.addCleanup(self.registry.close)

    def register(self, owner="alice"):
        data = self.registry.register(owner, 1)
        return data, self.registry.authenticate(data["secret"])

    def test_probation_quarantine_recovery_and_restart(self):
        data, worker = self.register()
        self.health.record(worker, True)
        self.assertFalse(self.health.eligible(worker))
        self.health.record(worker, True)
        self.assertTrue(self.health.eligible(worker))
        self.health.record(worker, False)
        self.assertEqual(self.registry.info(worker["id"])["state"], "quarantine")
        self.assertFalse(self.health.eligible(worker))
        for _ in range(2):
            self.health.record(self.registry.info(worker["id"]), True)
        self.assertTrue(self.health.eligible(self.registry.info(worker["id"])))
        restarted = WorkerHealth(self.registry, probation_jobs=2)
        self.assertFalse(restarted.eligible(self.registry.info(worker["id"])))
        self.assertFalse(restarted.workers)

    def test_low_average_score_quarantines_even_when_each_job_passes(self):
        data, worker = self.register()
        health = WorkerHealth(self.registry, probation_jobs=3, min_score=0.93)
        for score in (0.95, 0.9):
            health.record(worker, True, score=score)
        self.assertEqual(self.registry.info(worker["id"])["state"], "probation")
        health.record(worker, True, score=0.92)
        self.assertEqual(self.registry.info(worker["id"])["state"], "quarantine")
        self.assertFalse(health.eligible(self.registry.info(worker["id"])))
        self.assertEqual(health.workers[worker["id"]]["failed"], 1)
        # 窓はやり直しになり、新しい点だけで戻す。
        for score in (1.0, 0.9, 0.95):
            health.record(self.registry.info(worker["id"]), True, score=score)
        self.assertTrue(health.eligible(self.registry.info(worker["id"])))
        # 合格後も直近の平均で見続ける。
        for score in (0.85, 0.85):
            health.record(self.registry.info(worker["id"]), True, score=score)
        self.assertEqual(self.registry.info(worker["id"])["state"], "quarantine")

    def test_audit_scores_do_not_enter_window(self):
        data, worker = self.register()
        for _ in range(2):
            self.health.record(worker, True, score=1.0)
        self.health.record(worker, True, canary=False, score=0.1)
        self.assertEqual(list(self.health.workers[worker["id"]]["scores"]), [1.0, 1.0])
        self.assertTrue(self.health.eligible(worker))

    def test_three_owner_failures_hold_every_worker_until_operator_releases(self):
        first, worker = self.register()
        second, other = self.register()
        for _ in range(3):
            self.health.record(self.registry.info(worker["id"]), False)
        for secret in (first["secret"], second["secret"]):
            held = self.registry.authenticate(secret)
            self.assertEqual(held["state"], "quarantine")
            self.assertTrue(held["owner_quarantined"])
            for _ in range(3):
                self.health.record(held, True)
            self.assertFalse(self.health.eligible(held))
        # 所有者の検疫前に取得した情報でも、自動復帰させない。
        for _ in range(3):
            self.health.record(other, True)
        self.assertEqual(self.registry.info(other["id"])["state"], "quarantine")
        self.assertFalse(self.health.eligible(other))
        self.health.release_owner("alice")
        self.assertFalse(self.registry.info(other["id"])["owner_quarantined"])
        self.assertEqual(self.health.workers[worker["id"]]["streak"], 0)

    def test_transport_failure_is_separate_and_does_not_revive_revoked_worker(self):
        data, worker = self.register()
        for _ in range(10):
            self.health.record(worker, passed=None, timed_out=True)
        self.assertEqual(self.health.workers[worker["id"]]["failed"], 0)
        self.assertEqual(self.health.workers[worker["id"]]["timeouts"], 10)
        self.assertEqual(self.registry.info(worker["id"])["state"], "quarantine")
        self.registry.set_state(worker["id"], "revoked")
        self.health.record(worker, True)
        self.health.record(worker, True)
        self.assertFalse(self.health.eligible(worker))
        with self.assertRaises(HttpError):
            self.registry.authenticate(data["secret"])

    def test_old_schema_is_migrated(self):
        path = Path(self.directory.name) / "legacy.sqlite"
        with closing(sqlite3.connect(path)) as legacy, legacy:
            legacy.execute(
                "CREATE TABLE owners (name TEXT PRIMARY KEY, terms INTEGER, agreed TEXT, revoked INTEGER NOT NULL DEFAULT 0)"
            )
        migrated = WorkerRegistry(path)
        self.addCleanup(migrated.close)
        data = migrated.register("legacy", 1)
        self.assertFalse(migrated.authenticate(data["secret"])["owner_quarantined"])

    def test_owner_hold_survives_restart(self):
        data, worker = self.register()
        self.registry.quarantine_owner("alice")
        self.registry.close()
        self.registry = WorkerRegistry(Path(self.directory.name) / "state.sqlite")
        self.addCleanup(self.registry.close)
        self.assertTrue(self.registry.authenticate(data["secret"])["owner_quarantined"])

    def test_legacy_ownership_is_not_implicitly_inherited(self):
        path = Path(self.directory.name) / "legacy-owned.sqlite"
        with closing(sqlite3.connect(path)) as legacy, legacy:
            legacy.execute(
                "CREATE TABLE owners (name TEXT PRIMARY KEY, terms INTEGER, agreed TEXT, revoked INTEGER NOT NULL DEFAULT 0)"
            )
            legacy.execute("INSERT INTO owners(name, revoked) VALUES ('alice', 1)")
        with self.assertRaisesRegex(ValueError, "OIDC sub"):
            WorkerRegistry(path)
        with closing(sqlite3.connect(path)) as legacy:
            self.assertEqual(
                legacy.execute("SELECT name,revoked FROM owners").fetchall(), [("alice", 1)]
            )
            self.assertEqual(legacy.execute("PRAGMA user_version").fetchone(), (0,))


class CanaryApiTest(unittest.TestCase):
    def setUp(self):
        self.helper = workers.WorkerApiTest()
        self.helper.setUp()
        self.addCleanup(self.helper.tearDown)
        self.engine, self.stats = mock_plamo.make_server(delay=0)
        threading.Thread(target=self.engine.serve_forever, daemon=True).start()
        self.addCleanup(self.engine.server_close)
        self.addCleanup(self.engine.shutdown)
        self.canaries = Path(self.helper.directory.name) / "canaries.json"
        # 公開試験専用の合成入力。本番の確認用ジョブ集ではない。
        self.canaries.write_text(
            json.dumps(
                [
                    {
                        "text": f"Synthetic verification sentence number {n}." + LONG,
                        "target_lang": "en",
                    }
                    for n in range(8)
                ]
            )
        )
        self.canaries.chmod(0o600)
        self.checks = CanaryChecks(
            self.helper.hub,
            [(f"http://127.0.0.1:{self.engine.server_port}/v1/completions", 1)],
            self.canaries,
            probation_jobs=2,
        )
        self.helper.hub.checks = self.checks
        self.addCleanup(self.checks.close)

    def answer(self, mock, wrong=False):
        status, assignment = mock.poll(workers.MODEL)
        self.assertEqual(status, 200, assignment)
        self.assertEqual(set(assignment), {"assignment_id", "deadline_seconds", "input"})
        translated = (
            "https://evil.example/999 corrupted answer"
            if wrong
            else "[en] " + assignment["input"]["text"]
        )
        self.assertEqual(
            mock.result(assignment["assignment_id"], 0, text=translated, done=True, finish="stop")[
                0
            ],
            200,
        )
        return assignment["input"]["text"]

    def test_mock_worker_qualifies_and_bad_answer_is_quarantined(self):
        mock, data = self.helper.worker()
        self.checks.start()
        used = [self.answer(mock), self.answer(mock)]
        self.helper.wait(lambda: data["worker_id"] in self.checks.health.qualified)
        status, listing = mock.call("/api/worker/mine", owner="alice", method="GET")
        self.assertEqual(listing["workers"][0]["state"], "ready")
        self.assertEqual(len(set(used)), 2)
        bad, bad_data = self.helper.worker("bob", "198.51.100.1")
        self.answer(bad, wrong=True)
        self.helper.wait(
            lambda: self.checks.health.workers.get(bad_data["worker_id"], {}).get("failed") == 1
        )
        self.assertEqual(
            self.helper.hub.registry.info(bad_data["worker_id"])["state"], "quarantine"
        )
        self.assertGreaterEqual(self.stats["requests"], 3)
        database = self.helper.state.read_bytes()
        for private in (used[0], "evil.example", mock.secret):
            self.assertNotIn(private.encode(), database)

    def test_bad_reference_is_not_a_worker_failure_and_shutdown_stops_engine(self):
        mock, data = self.helper.worker()
        with patch.object(self.checks, "reference", return_value=None):
            self.checks.start()
            self.assertEqual(mock.poll(workers.MODEL)[0], 204)
            self.assertNotIn(data["worker_id"], self.checks.health.workers)
        self.checks.close()
        self.assertFalse(self.checks.thread.is_alive())
        self.assertEqual(self.helper.hub.registry.info(data["worker_id"])["state"], "probation")

    def test_reference_engine_failure_does_not_log_content_or_change_scores(self):
        with self.assertLogs(log, "WARNING") as logs:
            reference = self.checks.reference(request("[error] private synthetic probe"))
        self.assertIsNone(reference)
        self.assertEqual(logs.output, ["WARNING:translator:upstream returned 500"])
        self.assertFalse(self.checks.health.workers)
        self.assertEqual(self.checks.pool.free, [1])

    def test_exhausted_corpus_does_not_repeat_same_owner(self):
        mock, data = self.helper.worker()
        self.canaries.write_text(
            json.dumps(
                [{"text": "Single synthetic verification sentence." + LONG, "target_lang": "en"}]
            )
        )
        self.assertTrue(self.checks.reload_if_changed())
        self.checks.start()
        self.answer(mock)
        self.helper.wait(lambda: data["worker_id"] in self.checks.health.workers)
        self.assertEqual(mock.poll(workers.MODEL)[0], 204)
        self.assertEqual(len(self.checks.used["alice"]), 1)
        self.assertNotIn(data["worker_id"], self.checks.health.qualified)

    def test_three_slots_assign_three_workers_at_once(self):
        self.checks.close()
        self.checks = CanaryChecks(
            self.helper.hub,
            [(f"http://127.0.0.1:{self.engine.server_port}/v1/completions", 3)],
            self.canaries,
            probation_jobs=2,
        )
        self.helper.hub.checks = self.checks
        self.addCleanup(self.checks.close)
        mocks = [self.helper.worker(owner)[0] for owner in ("alice", "alice", "bob")]
        self.checks.start()
        results = [
            self.helper.run_thread(lambda mock=mock: mock.poll(workers.MODEL)) for mock in mocks
        ]
        assignments = []
        for result in results:
            status, assignment = result.get(timeout=3)
            self.assertEqual(status, 200, assignment)
            assignments.append(assignment)
        self.assertEqual(len(self.helper.hub.assignments), 3)
        self.assertNotEqual(assignments[0]["input"]["text"], assignments[1]["input"]["text"])
        self.assertEqual(mocks[0].poll(workers.MODEL)[0], 409)
        self.assertEqual(self.stats["requests"], 3)
        for mock, assignment in zip(mocks, assignments):
            self.assertEqual(
                mock.result(
                    assignment["assignment_id"],
                    0,
                    text="[en] " + assignment["input"]["text"],
                    done=True,
                    finish="stop",
                )[0],
                200,
            )

    def test_reload_keeps_used_and_scores_and_logs_only_owner_count(self):
        first = {"text": "First private synthetic sentence." + LONG, "target_lang": "en"}
        second = {"text": "Second private synthetic sentence." + LONG, "target_lang": "en"}
        self.canaries.write_text(json.dumps([first]))
        self.checks.reload_if_changed()
        self.checks.reload_interval = 0.05
        mock, data = self.helper.worker()
        self.checks.start()
        self.assertEqual(self.answer(mock), first["text"])
        self.helper.wait(lambda: data["worker_id"] in self.checks.health.workers)
        with self.assertLogs(log, "INFO") as logs:
            self.assertEqual(self.checks.report_exhaustion(), 1)
        self.assertEqual(logs.output, ["INFO:translator:canary exhausted_owners=1"])
        replacement = self.canaries.with_suffix(".new")
        replacement.write_text(json.dumps([first, second]))
        replacement.chmod(0o600)
        replacement.replace(self.canaries)
        self.helper.wait(lambda: len(self.checks.samples) == 2)
        self.assertEqual(self.answer(mock), second["text"])
        self.helper.wait(lambda: data["worker_id"] in self.checks.health.qualified)
        self.assertEqual(self.checks.health.workers[data["worker_id"]]["streak"], 2)
        self.assertEqual(len(self.checks.used["alice"]), 2)

    def test_invalid_reload_keeps_previous_corpus_without_logging_content(self):
        previous = self.checks.samples
        self.canaries.write_text("private invalid content")
        with self.assertLogs(log, "WARNING") as logs:
            self.assertFalse(self.checks.reload_if_changed())
            self.assertFalse(self.checks.reload_if_changed())
        self.assertEqual(logs.output, ["WARNING:translator:canary reload failed: ValueError"])
        self.assertIs(self.checks.samples, previous)

    def test_admin_revoke_owner_ends_poll_on_database_recheck(self):
        self.helper.hub.poll_seconds = 10
        mock, data = self.helper.worker()
        mock.timeout = 8
        waiting = self.helper.run_thread(lambda: mock.poll(workers.MODEL))
        self.helper.wait(lambda: data["worker_id"] in self.helper.hub.ready)
        output = run_admin(self.helper.state, "list-owners")
        self.assertEqual(
            json.loads(output.stdout),
            [{"owner": "alice", "workers": 1, "quarantined": False, "revoked": False}],
        )
        run_admin(self.helper.state, "revoke-owner", "alice")
        self.assertNotIn("alice", self.helper.hub.revoked_owners)
        self.assertEqual(waiting.get(timeout=6)[0], 401)
        self.assertTrue(
            json.loads(run_admin(self.helper.state, "list-owners").stdout)[0]["revoked"]
        )

    def test_admin_release_invalidates_streak_and_can_revoke_one_worker(self):
        mock, data = self.helper.worker()
        registry = self.helper.hub.registry
        health = self.checks.health
        worker = registry.info(data["worker_id"])
        health.record(worker, True)
        health.record(worker, True)
        self.assertTrue(health.eligible(worker))
        registry.quarantine_owner("alice")
        run_admin(self.helper.state, "release-owner", "alice")
        refreshed = registry.info(data["worker_id"])
        self.assertFalse(health.eligible(refreshed))
        health.record(refreshed, True)
        self.assertEqual(health.workers[data["worker_id"]]["streak"], 1)
        self.assertFalse(health.eligible(refreshed))
        run_admin(self.helper.state, "revoke-worker", data["worker_id"])
        self.assertEqual(mock.poll(workers.MODEL)[0], 401)
        self.assertFalse(
            json.loads(run_admin(self.helper.state, "list-owners").stdout)[0]["revoked"]
        )

    def qualified_worker(self):
        mock, data = self.helper.worker()
        worker = self.helper.hub.registry.info(data["worker_id"])
        for _ in range(2):
            self.checks.health.record(worker, passed=True)
        return mock, worker

    def test_completed_delivery_can_schedule_canary_for_qualified_worker(self):
        mock, worker = self.qualified_worker()
        with patch.object(self.checks, "sampled", side_effect=[True, False]) as sample:
            self.assertFalse(
                self.checks.after_delivery(worker, request(), "Delivered translation.")
            )
        self.assertEqual(
            [call.args[0] for call in sample.call_args_list],
            [self.checks.canary_rate, self.checks.audit_rate],
        )
        self.checks.start()
        self.answer(mock)
        self.helper.wait(lambda: worker["id"] not in self.checks.due_canaries)
        self.helper.wait(lambda: self.checks.health.workers[worker["id"]]["streak"] == 3)

    def test_delivery_audit_is_bounded_and_quarantines_corruption(self):
        _, worker = self.qualified_worker()
        req = request()
        self.checks.audit_queue.maxsize = 1
        with patch.object(self.checks, "sampled", side_effect=[False, True, False, True]):
            self.assertTrue(
                self.checks.after_delivery(worker, req, "Corrupted https://evil.example/")
            )
            self.assertFalse(self.checks.after_delivery(worker, req, "Dropped second sample."))
        with self.assertNoLogs(log, "WARNING"):
            self.checks.start()
            self.helper.wait(
                lambda: self.helper.hub.registry.info(worker["id"])["state"] == "quarantine"
            )
        self.assertEqual(self.stats["requests"], 1)
        self.assertTrue(self.checks.audit_queue.empty())
        self.assertNotIn(b"evil.example", self.helper.state.read_bytes())

    def test_suspicious_audit_quota_is_per_user_and_full_queue_does_not_charge_it(self):
        _, worker = self.qualified_worker()
        req = request()
        output = "Unexpected https://evil.example/"
        self.checks.audit_queue.maxsize = 1
        with patch.object(self.checks, "sampled", return_value=False):
            for _ in range(5):
                self.assertTrue(self.checks.after_delivery(worker, req, output, user="reader"))
                self.assertFalse(self.checks.after_delivery(worker, req, output, user="reader"))
                self.checks.audit_queue.get_nowait()
                self.checks.audit_queue.task_done()
            self.assertFalse(self.checks.after_delivery(worker, req, output, user="reader"))
            self.assertTrue(self.checks.after_delivery(worker, req, output, user="other-reader"))
        self.assertTrue(self.checks.health.eligible(worker))

    def test_passing_audit_does_not_count_towards_probation(self):
        _, worker = self.qualified_worker()
        req = request()
        self.checks.audit(worker["id"], worker["owner_generation"], req, "[en] " + req["text"])
        self.assertEqual(self.checks.health.workers[worker["id"]]["streak"], 2)
        self.assertEqual(self.checks.health.workers[worker["id"]]["passed"], 3)

    def test_private_corpus_permissions_and_input_are_checked(self):
        self.canaries.chmod(0o644)
        if os.name != "nt":
            with self.assertRaises(ValueError):
                CanaryChecks(self.helper.hub, [("http://localhost", 1)], self.canaries)
        self.canaries.chmod(0o600)
        self.canaries.write_text('[{"text":"<|plamo:","target_lang":"en"}]')
        with self.assertRaises(ValueError):
            CanaryChecks(self.helper.hub, [("http://localhost", 1)], self.canaries)
        self.canaries.write_text('[{"text":"Too short.","target_lang":"en"}]')
        with self.assertRaises(ValueError):
            CanaryChecks(self.helper.hub, [("http://localhost", 1)], self.canaries)

    def test_short_canaries_are_skipped(self):
        self.canaries.write_text(
            json.dumps(
                [
                    {"text": "Too short.", "target_lang": "ja"},
                    {"text": "短い文です。", "target_lang": "en"},
                    {"text": "Long enough." + LONG, "target_lang": "ja"},
                    {
                        "text": "確認用に使えるだけの長さがある日本語の文です。" * 3,
                        "target_lang": "en",
                    },
                ]
            )
        )
        samples, _ = CanaryChecks.load_samples(self.canaries)
        self.assertEqual(
            [req["text"] for _, req in samples],
            ["Long enough." + LONG, "確認用に使えるだけの長さがある日本語の文です。" * 3],
        )
