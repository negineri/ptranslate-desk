"""ワーカーの登録と通信。実エンジンと本番にはつながない。"""

import http.client
import json
import os
import queue
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import support  # noqa: F401  検索先を整える
from ptranslate import config
from ptranslate.common import HttpError, log
from ptranslate.hub import WorkerHub
from ptranslate.pool import DirectPool
from ptranslate.prompt import parse_request
from ptranslate.registry import WorkerRegistry
from ptranslate.server import TranslationHTTPServer
from ptranslate.web import Handler
from mock_worker import MockWorker

MODEL = "a" * 64


class WorkerApiTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.state = Path(self.directory.name) / "workers.sqlite"
        self.settings = patch.multiple(
            config,
            STATE_FILE=str(self.state),
            WORKER_MODEL_SHA256=MODEL,
            MIN_AGENT_VERSION="0.5.0",
            COUNTRY_HEADER="X-Test-Country",
            ALLOWED_COUNTRIES=frozenset({"JP"}),
            CLIENT_IP_HEADER="X-Test-IP",
        )
        self.settings.start()
        self.app = TranslationHTTPServer(("127.0.0.1", 0), Handler)
        self.app.daemon_threads = True
        self.hub = self.app.get_workers()
        self.hub.poll_seconds = 0.5
        self.workers = []
        self.threads = []
        threading.Thread(target=self.app.serve_forever, daemon=True).start()

    def tearDown(self):
        with self.hub.condition:
            self.hub.closed = True
            self.hub.condition.notify_all()
        for thread in self.threads:
            thread.join(3)
        self.app.shutdown()
        self.app.server_close()
        self.settings.stop()
        self.directory.cleanup()

    def worker(self, owner="alice", network="192.0.2.1"):
        mock = MockWorker(f"http://127.0.0.1:{self.app.server_port}", network=network)
        status, data = mock.register(owner)
        self.assertEqual(status, 200, data)
        self.workers.append(mock)
        return mock, data

    def test_empty_poll_reports_quarantine_without_changing_204(self):
        mock, worker = self.worker()
        self.hub.poll_seconds = 0
        for quarantined in (False, True):
            if quarantined:
                self.hub.registry.set_state(worker["worker_id"], "quarantine")
            conn = http.client.HTTPConnection(mock.host, mock.port, timeout=5)
            try:
                conn.request(
                    "POST",
                    "/api/worker/poll",
                    json.dumps({"model": MODEL, "agent_version": "0.5.0"}),
                    {
                        "Authorization": f"Bearer {mock.secret}",
                        "Content-Type": "application/json",
                        "X-Test-Country": "JP",
                        "X-Test-IP": mock.network,
                    },
                )
                response = conn.getresponse()
                self.assertEqual(response.status, 204)
                self.assertEqual(response.read(), b"")
                self.assertEqual(
                    response.getheader("X-PTranslate-Worker-State"),
                    "quarantine" if quarantined else None,
                )
            finally:
                conn.close()

    def run_thread(self, fn):
        result = queue.Queue()

        def run():
            try:
                result.put(fn())
            except BaseException as error:
                result.put(error)

        thread = threading.Thread(target=run, daemon=True)
        self.threads.append(thread)
        thread.start()
        return result

    def wait(self, predicate):
        deadline = time.monotonic() + 2
        while not predicate() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(predicate())

    def assign(self, mock, events=None, cancel=None):
        events = queue.Queue() if events is None else events
        cancel = threading.Event() if cancel is None else cancel
        self.run_thread(
            lambda: self.hub.execute_probe(
                parse_request({"text": "synthetic probe", "target_lang": "ja"}),
                events,
                cancel,
                timeout=0.4,
            )
        )
        status, assignment = mock.poll(MODEL)
        self.assertEqual(status, 200, assignment)
        self.assertEqual(set(assignment), {"assignment_id", "deadline_seconds", "input"})
        self.assertEqual(
            set(assignment["input"]),
            {"text", "target_lang", "source_lang", "form", "context", "glossary", "history"},
        )
        return assignment["assignment_id"], events, cancel

    def test_registration_ownership_renewal_and_delete(self):
        mock, data = self.worker()
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        self.assertNotIn(data["secret"].encode(), self.state.read_bytes())
        self.assertEqual(
            mock.call("/api/worker/mine", owner="alice", method="GET")[1]["workers"][0]["state"],
            "probation",
        )
        self.assertEqual(
            mock.call("/api/worker/renew", {"worker_id": data["worker_id"]}, "bob")[0], 404
        )
        self.assertEqual(
            mock.call("/api/worker/renew", {"worker_id": data["worker_id"]}, "alice")[0], 200
        )
        self.assertEqual(mock.call("/api/worker/register", {"terms_version": True}, "bob")[0], 400)
        secret = data["secret"]
        self.assertEqual(
            mock.call("/api/worker/" + data["worker_id"], owner="alice", method="DELETE")[0], 200
        )
        self.assertEqual(mock.call("/api/worker/ping", {"active": []}, secret=secret)[0], 401)

    def test_owner_can_register_more_than_two_workers(self):
        mock, first = self.worker()
        worker_ids = {first["worker_id"]}
        for _ in range(4):
            status, worker = mock.register("alice")
            self.assertEqual(status, 200)
            worker_ids.add(worker["worker_id"])
        self.assertEqual(len(worker_ids), 5)
        status, listing = mock.call("/api/worker/mine", owner="alice", method="GET")
        self.assertEqual(status, 200)
        self.assertCountEqual([worker["worker_id"] for worker in listing["workers"]], worker_ids)

    def test_worker_expiry_is_capped_by_trusted_authorization(self):
        def call(route, payload, expiration=None):
            conn = http.client.HTTPConnection("127.0.0.1", self.app.server_port, timeout=3)
            try:
                headers = {
                    "Content-Type": "application/json",
                    "X-Forwarded-User-Id": "alice",
                    "X-Test-Country": "JP",
                }
                if expiration is not None:
                    headers["X-Test-Authorization-Expiry"] = str(expiration)
                conn.request("POST", route, json.dumps(payload), headers)
                response = conn.getresponse()
                return response.status, json.load(response)
            finally:
                conn.close()

        now = int(time.time())
        with patch.multiple(
            config, WORKER_TTL=30 * 86400, WORKER_AUTH_EXPIRY_HEADER="X-Test-Authorization-Expiry"
        ):
            with patch.object(time, "time", return_value=now):
                self.assertEqual(call("/api/worker/register", {"terms_version": 1})[0], 403)
                self.assertEqual(call("/api/worker/register", {"terms_version": 1}, now)[0], 403)
                code, worker = call("/api/worker/register", {"terms_version": 1}, now + 3600)
                self.assertEqual((code, worker["expires_in"]), (200, 3600))
                code, renewal = call(
                    "/api/worker/renew", {"worker_id": worker["worker_id"]}, now + 90 * 86400
                )
                self.assertEqual((code, renewal["expires_in"]), (200, 30 * 86400))
            with patch.object(time, "time", return_value=now + 30 * 86400):
                with self.assertRaises(HttpError):
                    self.hub.registry.authenticate(worker["secret"])

    def test_owner_rename_and_reused_username(self):
        subject = "3f74d133-76e0-4f89-b919-2006805d5304"
        other = "24e7ca0d-0070-4cf5-b26e-d05fd1658714"
        mock = MockWorker(f"http://127.0.0.1:{self.app.server_port}")
        path = "/api/worker/mine"
        self.assertEqual(mock.call(path, method="GET", username="alice")[0], 401)
        status, worker = mock.call(
            "/api/worker/register", {"terms_version": 1}, subject, username="alice"
        )
        self.assertEqual(status, 200)
        status, listing = mock.call(path, owner=subject, method="GET", username="renamed")
        self.assertEqual(status, 200)
        self.assertEqual(listing["workers"][0]["worker_id"], worker["worker_id"])
        self.assertEqual(
            mock.call(path, owner=other, method="GET", username="alice"),
            (200, {"workers": []}),
        )
        self.hub.registry.revoke_owner(subject)
        self.assertEqual(mock.call(path, owner=subject, method="GET", username="renamed")[0], 403)
        self.assertEqual(mock.call(path, owner=other, method="GET", username="alice")[0], 200)
        self.assertEqual(
            mock.call(path, owner=other, method="GET", secret=worker["secret"])[0], 401
        )

    def test_revocation_wakes_waiting_poll_within_one_second(self):
        self.hub.poll_seconds = 10
        for owner_revocation, owner in ((False, "revoke-worker"), (True, "revoke-owner")):
            mock, data = self.worker(owner)
            result = self.run_thread(lambda: mock.poll(MODEL))
            self.wait(lambda: data["worker_id"] in self.hub.ready)
            started = time.monotonic()
            if owner_revocation:
                self.hub.registry.revoke_owner(owner)
            else:
                self.hub.registry.set_state(data["worker_id"], "revoked")
            response = result.get(timeout=1)
            self.assertEqual(response[0], 401)
            self.assertLess(time.monotonic() - started, 1)
            self.assertNotIn(data["worker_id"], self.hub.ready)

    def test_registration_removes_expired_workers_except_revoked(self):
        mock, data = self.worker()
        with self.hub.registry.lock, self.hub.registry.db:
            self.hub.registry.db.execute(
                "UPDATE workers SET expires=? WHERE id=?", (int(time.time()) - 1, data["worker_id"])
            )
        status, listing = mock.call("/api/worker/mine", owner="alice", method="GET")
        self.assertEqual(status, 200)
        self.assertEqual(listing["workers"], [])
        status, replacement = mock.register("alice")
        self.assertEqual(status, 200)
        self.assertNotEqual(replacement["worker_id"], data["worker_id"])
        with self.hub.registry.lock:
            self.assertIsNone(
                self.hub.registry.db.execute(
                    "SELECT 1 FROM workers WHERE id=?", (data["worker_id"],)
                ).fetchone()
            )
            self.hub.registry.db.execute(
                "UPDATE workers SET state='revoked',expires=?", (int(time.time()) - 1,)
            )
            self.hub.registry.db.commit()
        self.assertEqual(mock.register("alice")[0], 200)
        self.assertEqual(
            mock.call("/api/worker/renew", {"worker_id": replacement["worker_id"]}, "alice")[0],
            403,
        )

    def test_authentication_region_version_and_no_job(self):
        mock, data = self.worker()
        self.assertEqual(
            mock.call("/api/translate", {"text": "probe", "target_lang": "ja"})[0], 401
        )
        self.assertEqual(
            mock.call("/api/worker/ping", {"active": []}, secret="pta_invalid")[0], 401
        )
        self.assertEqual(mock.call("/api/worker/mine", method="GET")[0], 401)
        self.assertEqual(mock.poll(MODEL, "0.4.0")[0], 403)
        self.assertEqual(mock.poll("b" * 64)[0], 403)
        self.assertEqual(mock.poll(MODEL)[0], 204)
        mock.country = "US"
        self.assertEqual(mock.poll(MODEL)[0], 403)
        mock.country = "JP"
        self.hub.registry.set_state(data["worker_id"], "revoked")
        self.assertEqual(mock.poll(MODEL)[0], 401)

    def test_stream_duplicate_sequence_and_cleanup(self):
        mock, _ = self.worker()
        aid, events, _ = self.assign(mock)
        self.assertEqual(mock.result(aid, 0, text="probe\x01\u202e\n", done=False)[0], 200)
        self.assertEqual(mock.result(aid, 0, text="probe", done=False)[0], 200)
        self.assertEqual(mock.result(aid, 1, done=True, finish="stop")[0], 200)
        self.wait(lambda: not self.hub.assignments)
        self.assertEqual(list(events.queue), [("text", "probe\n"), ("done", "stop")])
        self.assertEqual(mock.result(aid, 2, text="late")[1], {"stop": True})

    def test_wrong_worker_cancel_and_expired(self):
        mock, _ = self.worker()
        other, _ = self.worker("bob", "198.51.100.1")
        aid, events, cancel = self.assign(mock)
        self.assertEqual(other.result(aid, 0, text="wrong")[1], {"stop": True})
        self.assertTrue(events.empty())
        cancel.set()
        self.wait(lambda: not self.hub.assignments)
        self.assertEqual(mock.call("/api/worker/ping", {"active": [aid]})[1], {"stop": [aid]})
        aid, events, cancel = self.assign(mock)
        with self.hub.condition:
            self.hub.assignments[aid]["deadline"] = time.monotonic() - 1
        self.assertEqual(mock.result(aid, 0, text="late")[1], {"stop": True})
        cancel.set()

    def test_malformed_result_and_size_fail_assignment(self):
        mock, _ = self.worker()
        for fields in (
            {"seq": 2, "text": "skip"},
            {"seq": 0, "text": "<|plamo:"},
            {"seq": 0, "text": "x" * 2000},
            {"seq": 0, "done": True, "finish": "unknown"},
            {"seq": 0, "text": "x" * 65536},
        ):
            aid, events, cancel = self.assign(mock)
            seq = fields.pop("seq")
            self.assertIn(mock.result(aid, seq, **fields)[0], (400, 413))
            self.assertNotIn(aid, self.hub.assignments)
            cancel.set()

    def test_control_filter_cannot_hide_reserved_marker(self):
        mock, _ = self.worker()
        aid, events, cancel = self.assign(mock)
        self.assertEqual(mock.result(aid, 0, text="<|pla")[0], 200)
        self.assertEqual(mock.result(aid, 1, text="m\x01o:")[0], 400)
        self.assertNotIn(aid, self.hub.assignments)
        cancel.set()

    def test_first_fragment_timeout_and_private_storage(self):
        with self.assertNoLogs(log):
            mock, data = self.worker()
            aid, events, cancel = self.assign(mock)
            self.hub.first_seconds = 0.05
            self.wait(lambda: not self.hub.assignments)
            self.assertEqual(mock.result(aid, 0, text="late")[1], {"stop": True})
            cancel.set()
        contents = self.state.read_bytes()
        for value in (data["secret"], aid, "synthetic probe", "192.0.2.1"):
            self.assertNotIn(value.encode(), contents)

    def test_poll_is_single_and_retry_only_before_text(self):
        mock, _ = self.worker()
        result = self.run_thread(lambda: mock.poll(MODEL))
        self.wait(lambda: bool(self.hub.ready))
        self.assertEqual(mock.poll(MODEL)[0], 409)
        self.assertEqual(result.get(timeout=2)[0], 204)
        other, _ = self.worker("bob", "198.51.100.1")
        aid, events, cancel = self.assign(mock)
        self.assertEqual(mock.result(aid, 0, error="engine")[0], 200)
        status, assignment = other.poll(MODEL)
        self.assertEqual(status, 200, assignment)
        self.assertEqual(
            other.result(assignment["assignment_id"], 0, done=True, finish="stop")[0], 200
        )
        self.wait(lambda: not self.hub.assignments)
        self.assertEqual(list(events.queue), [("done", "stop")])
        aid, events, cancel = self.assign(mock)
        mock.result(aid, 0, text="first")
        self.wait(lambda: not events.empty())
        mock.result(aid, 1, error="engine")
        self.wait(lambda: events.qsize() == 2)
        self.assertEqual(list(events.queue)[1][0], "worker_failed")
        self.assertEqual(other.poll(MODEL)[0], 204)

    def test_restart_keeps_only_registration_states_and_owner_revocation(self):
        mock, data = self.worker()
        self.hub.registry.set_state(data["worker_id"], "quarantine")
        self.hub.registry.close()
        self.hub.registry = WorkerRegistry(self.state)
        self.assertEqual(self.hub.registry.authenticate(data["secret"])["state"], "quarantine")
        self.hub.registry.revoke_owner("alice")
        self.assertEqual(mock.register("alice")[0], 403)
        self.assertEqual(mock.call("/api/worker/ping", {"active": []})[0], 401)
        self.assertEqual(
            self.hub.registry.db.execute(
                "SELECT terms,agreed,revoked FROM owners WHERE name='alice'"
            ).fetchone(),
            (None, None, 1),
        )

    def test_credentials_expire_and_direct_pool_remains_separate(self):
        mock, data = self.worker()
        with patch.object(time, "time", return_value=time.time() + config.WORKER_TTL + 1):
            self.assertEqual(mock.poll(MODEL)[0], 401)
        with patch.object(config, "UPSTREAM_URL", "http://127.0.0.1:1/v1/completions"):
            self.assertIsInstance(self.app.get_pool(), DirectPool)
        self.assertEqual(mock.poll(MODEL)[0], 204)
        with patch.object(config, "POOL_KIND", "volunteer"):
            del self.app.pool
            with self.assertRaises(ValueError):
                self.app.get_pool()


class WorkerStorageTest(unittest.TestCase):
    def test_symlink_and_shared_directory_are_refused(self):
        if os.name == "nt":
            self.skipTest("POSIXの権限の試験")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target"
            target.touch()
            link = root / "link"
            link.symlink_to(target)
            with self.assertRaises(OSError):
                WorkerRegistry(link)
            root.chmod(0o755)
            try:
                with self.assertRaises(ValueError):
                    WorkerRegistry(root / "state")
            finally:
                root.chmod(0o700)


class WorkerPollingLoadTest(unittest.TestCase):
    def test_two_hundred_waiters_do_not_query_registry_every_tick(self):
        registry = Mock()
        hub = WorkerHub(registry, MODEL)
        hub.poll_seconds = 20
        calls = []
        calls_lock = threading.Lock()
        failures = queue.Queue()

        def authenticate(secret):
            # 別スレッドでもHubのロックを取れることを確認する。
            acquired = []

            def acquire():
                ok = hub.condition.acquire(timeout=0.5)
                acquired.append(ok)
                if ok:
                    hub.condition.release()

            checker = threading.Thread(target=acquire)
            checker.start()
            checker.join(1)
            if acquired != [True]:
                raise AssertionError("SQLiteの確認中にHubがロックされています")
            with calls_lock:
                calls.append(time.monotonic())
            return {
                "id": secret,
                "owner": secret,
                "expires": time.time() + 3600,
                "state": "probation",
            }

        registry.authenticate.side_effect = authenticate

        def poll(index):
            try:
                hub.poll(str(index), {"agent_version": "0.5.0", "model": MODEL}, "", lambda: False)
            except BaseException as error:
                failures.put(error)

        threads = [
            threading.Thread(target=poll, args=(index,), daemon=True) for index in range(200)
        ]
        try:
            for thread in threads:
                thread.start()
            deadline = time.monotonic() + 5
            while len(hub.ready) != 200 and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(len(hub.ready), 200)
            started = time.monotonic()
            with calls_lock:
                baseline = len(calls)
            # 全員待機済みの時間窓を計測し、開始時の認証は数えない。
            time.sleep(1.1)
            with calls_lock:
                queries = len(calls) - baseline
            self.assertLessEqual(queries / (time.monotonic() - started), 50)
            # 5秒後には再確認される。確認そのものを省略していないことも確かめる。
            deadline = time.monotonic() + 5
            while registry.authenticate.call_count <= baseline and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertGreater(registry.authenticate.call_count, baseline)
        finally:
            with hub.condition:
                hub.closed = True
                hub.condition.notify_all()
            for thread in threads:
                thread.join(3)
        self.assertTrue(failures.empty(), list(failures.queue))
        self.assertFalse(hub.polling)
