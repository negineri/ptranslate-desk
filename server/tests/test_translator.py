"""server/translator.py の試験。標準ライブラリだけで動く。

python3 -m unittest discover -s server/tests -v
"""

from __future__ import annotations

import base64
import http.client
import json
import queue
import re
import socket
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch

from support import ROOT
import mock_plamo
from ptranslate import config
from ptranslate.common import HttpError
from ptranslate.pool import active, active_lock
from ptranslate.prompt import build_prompt, max_tokens, parse_request
from ptranslate.upstream import UpstreamCancellation, upstream_stream
from ptranslate.server import TranslationHTTPServer
from ptranslate.web import Handler


def req(**kw):
    body = {"text": "こんにちは", "target_lang": "en"}
    body.update(kw)
    return body


class PromptTest(unittest.TestCase):
    def test_all_options_match_the_model_card(self):
        # モデルカードの "All options" の例 (history、context、glossary を全部使う)
        got = build_prompt(
            parse_request(
                {
                    "text": "オーナーでフィルタリングすることもできます。",
                    "source_lang": "ja",
                    "target_lang": "en",
                    "context": "プロジェクト管理ツールのヘルプページです。",
                    "history": [
                        {
                            "source": "プロジェクトの管理画面を開きます。",
                            "target": "Open the project dashboard.",
                        },
                        {
                            "source": "進行中のタスクがすべて表示されます。",
                            "target": "It lists all active tasks.",
                        },
                    ],
                    "glossary": [{"source": "オーナー", "target": "assignee"}],
                }
            )
        )
        want = (
            "<|plamo:tag|>dataset<|plamo:msg|>translation"
            "<|plamo:tag|>context<|plamo:msg|>プロジェクト管理ツールのヘルプページです。"
            "<|plamo:tag|>input<|plamo:key|>lang<|plamo:val|>ja<|plamo:msg|>プロジェクトの管理画面を開きます。"
            "<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>en<|plamo:msg|>Open the project dashboard."
            "<|plamo:tag|>input<|plamo:key|>lang<|plamo:val|>ja<|plamo:msg|>進行中のタスクがすべて表示されます。"
            "<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>en<|plamo:msg|>It lists all active tasks."
            "<|plamo:tag|>glossary<|plamo:index|>オーナー<|plamo:item|>assignee"
            "<|plamo:tag|>input<|plamo:key|>lang<|plamo:val|>ja<|plamo:msg|>オーナーでフィルタリングすることもできます。"
            "<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>en<|plamo:msg|>"
        )
        self.assertEqual(got, want)

    def test_form_is_after_the_target_language(self):
        got = build_prompt(
            parse_request(req(text="This system is convenient.", target_lang="ja", form="plain"))
        )
        self.assertTrue(
            got.endswith(
                "<|plamo:tag|>output<|plamo:key|>lang<|plamo:val|>ja<|plamo:key|>form<|plamo:val|>plain<|plamo:msg|>"
            )
        )

    def test_max_tokens_follows_the_source_length(self):
        self.assertEqual(max_tokens("あ" * 10), 256)
        self.assertEqual(max_tokens("あ" * 1000), 1564)
        self.assertEqual(max_tokens("あ" * 100000), 8000)


class ValidationTest(unittest.TestCase):
    def assertRejected(self, body, status):
        with self.assertRaises(HttpError) as cm:
            parse_request(body)
        self.assertEqual(cm.exception.status, status, cm.exception.message)

    def test_rejects(self):
        self.assertRejected(req(text="  "), 400)
        self.assertRejected(req(text="あ" * (config.MAX_CHARS + 1)), 413)
        self.assertRejected(req(target_lang="xx"), 400)
        self.assertRejected(req(source_lang="xx"), 400)
        self.assertRejected(req(form="polite"), 400)
        self.assertRejected(req(target_lang="ja", form="casual"), 400)
        self.assertRejected(req(text="a <|plamo:tag|> b"), 400)
        self.assertRejected(req(context="<|plamo:msg|>"), 400)
        self.assertRejected(
            req(glossary=[{"source": "a", "target": "b"}] * (config.MAX_GLOSSARY + 1)), 400
        )
        self.assertRejected(req(glossary=["a => b"]), 400)
        self.assertRejected(req(history=[{"source": "a", "target": "b"}] * 5), 400)
        self.assertRejected(req(context="あ" * config.MAX_PROMPT_CHARS), 413)

    def test_limits_match_client_chunks_and_engine_context(self):
        chunk = (ROOT / "server/static/translation.mjs").read_text(encoding="utf-8")
        desktop = (ROOT / "desktop/src-tauri/core/src/translation.rs").read_text(encoding="utf-8")
        context = (ROOT / "desktop/src-tauri/core/src/engine.rs").read_text(encoding="utf-8")
        worker = (ROOT / "tools/volunteer_worker.py").read_text(encoding="utf-8")

        def constant(pattern, source):
            match = re.search(pattern, source, re.M)
            self.assertIsNotNone(match, pattern)
            return int(match.group(1))

        # クライアントの区切り、サーバー、デスクトップのローカル翻訳で原文の上限をそろえる。
        self.assertEqual(constant(r"^const CHUNK_CHARS = (\d+);", chunk), config.MAX_CHARS)
        self.assertEqual(
            constant(r"^pub const MAX_CHARS: usize = (\d+);", desktop), config.MAX_CHARS
        )
        per_slot = constant(r"^pub const CONTEXT_PER_SLOT: usize = (\d+);", context)
        self.assertEqual(constant(r"^CONTEXT_PER_SLOT = (\d+)", worker), per_slot)
        # 1 文字 1 トークンの最悪の場合も、プロンプトと訳の上限が 1 枠に収まる。
        self.assertLessEqual(
            config.MAX_PROMPT_CHARS + max_tokens("あ" * config.MAX_CHARS) + 64, per_slot
        )

    def test_accepts_and_drops_empty_pairs(self):
        got = parse_request(
            req(glossary=[{"source": " ", "target": "x"}, {"source": "a", "target": "b"}])
        )
        self.assertEqual(got["glossary"], [("a", "b")])
        self.assertIsNone(got["source"])


class ServerBindTest(unittest.TestCase):
    def test_server_and_mock_bind_without_reverse_dns(self):
        with patch("socket.getfqdn", side_effect=AssertionError("逆引きを呼んでいます")):
            server = TranslationHTTPServer(("127.0.0.1", 0), Handler)
            mock, _ = mock_plamo.make_server()
            for app in (server, mock):
                with app:
                    self.assertEqual(app.server_name, "127.0.0.1")
                    self.assertEqual(app.server_port, app.socket.getsockname()[1])
                    self.assertGreater(app.server_port, 0)


class ServerTest(unittest.TestCase):
    """モックの翻訳エンジンを相手に、HTTP の動きを確かめる。"""

    @classmethod
    def setUpClass(cls):
        cls.mock, cls.stats = mock_plamo.make_server(api_key="k", delay=0.01, slow=2.5)
        threading.Thread(target=cls.mock.serve_forever, daemon=True).start()
        config.UPSTREAM_URL = f"http://127.0.0.1:{cls.mock.server_address[1]}/v1/completions"
        config.API_KEY = "k"
        config.HEARTBEAT_SECONDS = 1
        config.STATIC_DIR = ROOT / "server" / "static"
        cls.app = TranslationHTTPServer(("127.0.0.1", 0), Handler)
        cls.app.daemon_threads = True
        threading.Thread(target=cls.app.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.app.shutdown()
        cls.mock.shutdown()

    def call(self, method, path, body=None, user="alice", ctype="application/json"):
        conn = http.client.HTTPConnection("127.0.0.1", self.app.server_address[1], timeout=30)
        headers = {"Content-Type": ctype}
        if user:
            headers["X-Forwarded-User-Id"] = user
            headers["X-Forwarded-User"] = user
        conn.request(
            method,
            path,
            body=json.dumps(body, ensure_ascii=False).encode() if body is not None else None,
            headers=headers,
        )
        return conn, conn.getresponse()

    def events(self, resp):
        out = []
        for raw in resp:
            line = raw.decode().strip()
            if line.startswith(": ping"):
                out.append("ping")
            elif line.startswith("data:"):
                out.append(json.loads(line[5:]))
        return out

    def test_index_and_config(self):
        _, resp = self.call("GET", "/", user=None)
        self.assertEqual(resp.status, 200)
        page = resp.read()
        self.assertIn(b"<title>", page)
        self.assertIn(b'from "./translation.mjs"', page)
        conn, resp = self.call("GET", "/translation.mjs", user=None)
        with resp:
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("Content-Type"), "text/javascript; charset=utf-8")
            self.assertIn(b"export function splitText", resp.read())
        conn.close()
        _, resp = self.call("GET", "/api/config")
        cfg = json.loads(resp.read())
        self.assertEqual(cfg["user"], "alice")
        self.assertEqual(len(cfg["languages"]), 53)

    def test_requires_a_user(self):
        _, resp = self.call("GET", "/api/config", user=None)
        self.assertEqual(resp.status, 401)
        _, resp = self.call("POST", "/api/translate", req(), user="Bad User")
        self.assertEqual(resp.status, 401)

    def test_config_announces_actual_user_concurrency_limit(self):
        with patch.object(config, "MAX_ACTIVE_PER_USER", 4):
            conn, response = self.call("GET", "/api/config")
            try:
                answer = json.loads(response.read())
            finally:
                conn.close()
        self.assertEqual(answer["concurrency"], {"max_in_flight": 4, "scope": "user"})

    def test_config_exposes_only_explicit_public_desktop_settings(self):
        for discovery in ("", "https://auth.example.com/.well-known/openid-configuration"):
            with (
                self.subTest(discovery=discovery),
                patch.multiple(
                    config,
                    PUBLIC_SERVER_URL="https://translate.example.com",
                    DESKTOP_DISCOVERY_URL=discovery,
                    DESKTOP_CLIENT_ID="translator-desktop",
                    USERINFO_URL="http://internal.invalid/userinfo",
                ),
            ):
                conn, response = self.call("GET", "/api/config")
                with response:
                    answer = json.loads(response.read())
                conn.close()
                self.assertEqual(
                    answer["desktop_connection"],
                    {
                        "server_url": "https://translate.example.com",
                        "discovery_url": discovery,
                        "client_id": "translator-desktop",
                    },
                )
                self.assertNotIn("internal.invalid", json.dumps(answer))
                conn, response = self.call("GET", "/api/client-config", user=None)
                with response:
                    self.assertEqual(response.status, 200)
                    self.assertEqual(response.getheader("Cache-Control"), "private, no-store")
                    self.assertEqual(
                        json.loads(response.read()),
                        {"discovery_url": discovery, "client_id": "translator-desktop"},
                    )
                conn.close()

    def test_requires_json(self):
        _, resp = self.call("POST", "/api/translate", req(), ctype="text/plain")
        self.assertEqual(resp.status, 415)

    def test_streams_the_translation(self):
        _, resp = self.call("POST", "/api/translate", req(text="こんにちは 世界"))
        self.assertEqual(resp.status, 200)
        self.assertTrue(resp.getheader("Content-Type").startswith("text/event-stream"))
        ev = self.events(resp)
        self.assertEqual(
            "".join(e.get("t", "") for e in ev if isinstance(e, dict)).strip(),
            "[en] こんにちは 世界",
        )
        self.assertEqual(ev[-1], {"done": True, "finish": "stop"})

    def test_reports_length_and_errors(self):
        _, resp = self.call("POST", "/api/translate", req(text="[length] 長い"))
        self.assertEqual(self.events(resp)[-1], {"done": True, "finish": "length"})
        _, resp = self.call("POST", "/api/translate", req(text="[error]"))
        self.assertIn("error", self.events(resp)[-1])

    def test_pings_while_waiting(self):
        _, resp = self.call(
            "POST",
            "/api/translate",
            req(
                text="[slow] 待つ",
            ),
        )
        ev = self.events(resp)
        self.assertGreaterEqual(ev.count("ping"), 2)
        self.assertEqual(ev[-1], {"done": True, "finish": "stop"})

    def test_limits_concurrent_translations_per_user(self):
        conns = [
            self.call("POST", "/api/translate", req(text="[slow] 1"), user="bob")
            for _ in range(config.MAX_ACTIVE_PER_USER)
        ]
        time.sleep(0.3)
        _, resp = self.call("POST", "/api/translate", req(text="x"), user="bob")
        self.assertEqual(resp.status, 429)
        _, other = self.call("POST", "/api/translate", req(text="ほかの人"), user="carol")
        self.assertEqual(other.status, 200)
        other.read()
        for conn, r in conns:
            r.read()
            r.close()
            conn.close()

    def test_closing_the_connection_cancels_upstream(self):
        before = self.stats["canceled"]
        conn, resp = self.call("POST", "/api/translate", req(text="長い " * 200))
        resp.readline()
        # 応答の側もソケットを持っているので、両方を閉じて切る
        resp.close()
        conn.close()
        for _ in range(50):
            if self.stats["canceled"] > before:
                break
            time.sleep(0.1)
        self.assertGreater(self.stats["canceled"], before)


class UpstreamCancellationTest(unittest.TestCase):
    """無応答のモックでも中止で接続が切れ、上流終了まで枠を保持する。"""

    def setUp(self):
        self.mock, self.stats = mock_plamo.make_server(api_key="test", delay=0.02, slow=30)
        self.app = TranslationHTTPServer(("127.0.0.1", 0), Handler)
        self.app.daemon_threads = True
        self.config = patch.multiple(
            config,
            UPSTREAM_URL=f"http://127.0.0.1:{self.mock.server_port}/v1/completions",
            API_KEY="test",
            HEARTBEAT_SECONDS=30,
            UPSTREAM_TIMEOUT=60,
            MAX_ACTIVE_PER_USER=1,
        )
        self.config.start()
        self.connections = []
        for server in (self.mock, self.app):
            threading.Thread(target=server.serve_forever, daemon=True).start()

    def tearDown(self):
        for conn, response in self.connections:
            response.close()
            conn.close()
        for server in (self.app, self.mock):
            server.shutdown()
            server.server_close()
        self.config.stop()

    def wait(self, predicate):
        deadline = time.monotonic() + 3
        while not predicate():
            if time.monotonic() >= deadline:
                self.fail("中止または実行枠の返却が完了しませんでした")
            time.sleep(0.01)

    def call(self, text):
        pair = ServerTest.call(self, "POST", "/api/translate", req(text=text), user="cancel-probe")
        self.connections.append(pair)
        return pair

    def active(self):
        with active_lock:
            return active.get("cancel-probe", 0)

    def assert_cancels(self, text, read_first=False):
        conn, response = self.call(text)
        self.assertEqual(response.status, 200)
        self.wait(lambda: self.stats["requests"] == 1)
        if read_first:
            self.assertTrue(response.readline().startswith(b"data:"))
        response.close()
        conn.close()
        self.wait(lambda: self.stats["canceled"] == 1)
        self.wait(lambda: self.active() == 0)
        # 上流の30秒待ちや60秒の読み取り時限に頼らず、次の要求を受け付ける。
        _, next_response = self.call("Hello")
        self.assertEqual(next_response.status, 200)
        self.assertIn(b'"done": true', next_response.read())
        self.wait(lambda: self.active() == 0)

    def test_cancel_before_upstream_response_headers(self):
        self.assert_cancels("[wait-headers] waiting for the engine")

    def test_cancel_while_waiting_for_first_token(self):
        self.assert_cancels("[slow] waiting in the inference queue")

    def test_cancel_during_translation(self):
        self.assert_cancels("Hello " * 100, read_first=True)

    def test_slot_is_held_until_upstream_worker_has_finished(self):
        finished_network = threading.Event()
        allow_finish = threading.Event()
        original = upstream_stream

        def held_worker(*args):
            try:
                original(*args)
            finally:
                finished_network.set()
                allow_finish.wait(5)

        with patch("ptranslate.upstream.upstream_stream", held_worker):
            conn, response = self.call("[wait-headers] waiting")
            self.wait(lambda: self.stats["requests"] == 1)
            response.close()
            conn.close()
            try:
                self.assertTrue(finished_network.wait(3))
                self.assertEqual(self.active(), 1)
                _, busy = self.call("Still busy")
                self.assertEqual(busy.status, 429)
                busy.read()
            finally:
                allow_finish.set()
            self.wait(lambda: self.active() == 0)

    def test_cancel_before_socket_registration_interrupts_it_on_attach(self):
        cancellation = UpstreamCancellation()
        left, right = socket.socketpair()
        with left, right:
            cancellation.set()
            cancellation.attach(left)
            right.settimeout(1)
            self.assertEqual(right.recv(1), b"")
            cancellation.detach()
        with patch.object(http.client, "HTTPConnection") as connection:
            upstream_stream("test", 256, queue.Queue(), cancellation, config.UPSTREAM_URL)
            connection.return_value.connect.assert_not_called()
            connection.return_value.request.assert_not_called()


def jwt(exp: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).rstrip(b"=")
    return f"e30.{payload.decode()}.sig"


class UserinfoTest(unittest.TestCase):
    """X-Forwarded-User が無く Bearer だけがあるときに、IdP の userinfo から利用者名を引く。"""

    @classmethod
    def setUpClass(cls):
        cls.calls = []
        cls.good = jwt(time.time() + 600)
        users = {cls.good: "bob", "opaque": "carol", "bad-name": "Bad User"}
        calls = cls.calls

        class Userinfo(BaseHTTPRequestHandler):
            def do_GET(self):
                token = self.headers.get("Authorization", "").removeprefix("Bearer ")
                calls.append(token)
                user = users.get(token) or ("dave" if token.startswith("expired.") else None)
                body = json.dumps(
                    {"sub": None if token == "bad-name" else "x", "preferred_username": user}
                ).encode()
                self.send_response(200 if user else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                pass

        cls.idp = ThreadingHTTPServer(("127.0.0.1", 0), Userinfo)
        threading.Thread(target=cls.idp.serve_forever, daemon=True).start()
        cls.app = TranslationHTTPServer(("127.0.0.1", 0), Handler)
        cls.app.daemon_threads = True
        threading.Thread(target=cls.app.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.app.shutdown()
        cls.idp.shutdown()

    def setUp(self):
        url = f"http://127.0.0.1:{self.idp.server_address[1]}/api/oidc/userinfo"
        for patcher in (
            patch.object(config, "USERINFO_URL", url),
            patch("ptranslate.identity.userinfo_cache", {}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.calls.clear()

    def config(self, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.app.server_address[1], timeout=30)
        conn.request("GET", "/api/config", headers=headers)
        resp = conn.getresponse()
        body = json.loads(resp.read())
        conn.close()
        return resp.status, body

    def test_bearer_without_user_header_uses_userinfo_and_caches(self):
        for _ in range(2):
            status, body = self.config({"Authorization": f"Bearer {self.good}"})
            self.assertEqual((status, body.get("user")), (200, "bob"))
        self.assertEqual(self.calls, [self.good])
        # JWT でない token も、上限の秒数まで覚える
        for _ in range(2):
            self.assertEqual(self.config({"Authorization": "Bearer opaque"})[1]["user"], "carol")
        self.assertEqual(self.calls, [self.good, "opaque"])

    def test_user_header_wins_and_bad_tokens_are_rejected(self):
        status, body = self.config(
            {
                "X-Forwarded-User-Id": "3f74d133-76e0-4f89-b919-2006805d5304",
                "X-Forwarded-User": "Alice",
                "Authorization": "Bearer opaque",
            }
        )
        self.assertEqual((status, body.get("user")), (200, "Alice"))
        self.assertEqual(self.calls, [])
        self.assertEqual(self.config({"Authorization": "Bearer unknown"})[0], 401)
        self.assertEqual(self.config({"Authorization": "Bearer bad-name"})[0], 401)
        self.assertEqual(self.config({"X-Forwarded-User": "alice"})[0], 401)
        self.assertEqual(self.config({"Authorization": "Basic opaque"})[0], 401)
        # 不正な sub は userinfo に頼らず断る
        status, _ = self.config({"X-Forwarded-User-Id": "Bad ID", "Authorization": "Bearer opaque"})
        self.assertEqual(status, 401)

    def test_userinfo_display_name_requires_matching_forwarded_subject(self):
        headers = {"X-Forwarded-User-Id": "x", "Authorization": "Bearer opaque"}
        status, body = self.config(headers)
        self.assertEqual((status, body.get("user")), (200, "carol"))
        self.assertEqual(self.config({**headers, "X-Forwarded-User-Id": "other"})[0], 401)

    def test_expired_tokens_are_not_cached_and_userinfo_is_off_by_default(self):
        token = "expired." + jwt(time.time() - 10).split(".", 1)[1]
        for _ in range(2):
            self.assertEqual(self.config({"Authorization": f"Bearer {token}"})[1]["user"], "dave")
        self.assertEqual(len(self.calls), 2)
        with patch.object(config, "USERINFO_URL", ""):
            self.assertEqual(self.config({"Authorization": "Bearer opaque"})[0], 401)

    def test_unreachable_userinfo_is_a_gateway_error(self):
        with patch.object(config, "USERINFO_URL", "http://127.0.0.1:9/userinfo"):
            self.assertEqual(self.config({"Authorization": "Bearer opaque"})[0], 502)


if __name__ == "__main__":
    unittest.main()
