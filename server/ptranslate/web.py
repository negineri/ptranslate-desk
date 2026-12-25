"""HTTP の受け付け。経路の振り分け、認証、訳のストリーミング。"""

from __future__ import annotations

import hmac
import ipaddress
import json
import queue
import re
import select
import socket
import threading
import time
import urllib.parse
from dataclasses import dataclass
from html import escape
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler

from . import config, identity
from .common import HttpError, contribution_date, log
from .hub import IdlePoll
from .identity import (
    USER_ID_RE,
    account_links,
    account_url,
    anonymous_credential,
    display_name,
    verify_anonymous,
)
from .pool import (
    PURPOSES,
    Job,
    active,
    active_lock,
    adaptive_active,
    page_active,
    release_active,
)
from .prompt import LANGUAGES, build_prompt, max_tokens, parse_request
from .upstream import UpstreamCancellation, run_upstream_for_user
from .volunteer import VolunteerPool, valid_page_group

HTML = "text/html; charset=utf-8"
JAVASCRIPT = "text/javascript; charset=utf-8"
CSS = "text/css; charset=utf-8"

# 経路の表。処理は Handler のメソッド名で書き、認証の要件ごとに分ける。
# 認証なしで返すファイル (GET)
STATIC_FILES = {
    "/": ("index.html", HTML),
    "/index.html": ("index.html", HTML),
    "/translation.mjs": ("translation.mjs", JAVASCRIPT),
    "/logo.png": ("logo.png", "image/png"),
    "/favicon.ico": ("favicon.ico", "image/vnd.microsoft.icon"),
}
# 認証なしの API
PUBLIC_ROUTES = {
    ("GET", "/api/client-config"): "client_config",
    ("POST", "/api/anonymous"): "issue_anonymous",
}
# 翻訳の利用者 (登録済みか匿名) の API
READER_ROUTES = {
    ("GET", "/api/config"): "reader_config",
    ("POST", "/api/page-slots"): "page_slots",
    ("POST", "/api/translate"): "translate",
}
# ボランティア枠のアカウントの画面と API。画面の部品だけは認証なしで返す
ACCOUNT_DELETE = "/api/account/delete"
ACCOUNT_ASSETS = {"/account.mjs": ("account.mjs", JAVASCRIPT), "/account.css": ("account.css", CSS)}
ACCOUNT_PAGES = {"/account": ("account.html", HTML), "/ranking": ("ranking.html", HTML)}
ACCOUNT_ROUTES = {
    ("GET", "/api/account"): "account_summary",
    ("POST", "/api/account"): "update_listing",
    ("GET", "/api/account/ranking"): "account_ranking",
}
# ワーカーの資格で呼ぶ API と、所有者の OIDC の認証で呼ぶ API
WORKER_ROUTES = {
    ("POST", "/api/worker/poll"): "worker_poll",
    ("POST", "/api/worker/result"): "worker_result",
    ("POST", "/api/worker/ping"): "worker_ping",
}
OWNER_ROUTES = {
    ("POST", "/api/worker/register"): "register_worker",
    ("POST", "/api/worker/renew"): "renew_worker",
    ("GET", "/api/worker/mine"): "owned_workers",
}
ACCOUNT_PATHS = frozenset(
    {ACCOUNT_DELETE, *ACCOUNT_ASSETS, *ACCOUNT_PAGES, *(path for _, path in ACCOUNT_ROUTES)}
)
# 失敗の記録に残してよい経路
KNOWN_PATHS = ACCOUNT_PATHS.union(
    STATIC_FILES,
    (
        path
        for routes in (PUBLIC_ROUTES, READER_ROUTES, WORKER_ROUTES, OWNER_ROUTES)
        for _, path in routes
    ),
)


@dataclass
class Outcome:
    """翻訳の応答の進み具合。途中で失敗しても、そこまでを記録に使う。"""

    finish: str = "error"
    chars: int = 0


class Handler(BaseHTTPRequestHandler):
    server_version = "translator"
    protocol_version = "HTTP/1.1"
    timeout = 120

    def log_message(self, fmt, *args):  # アクセスログは nginx が取る
        pass

    def forwarded_subject(self) -> str | None:
        values = self.headers.get_all("X-Forwarded-User-Id", [])
        if not values:
            return None
        if len(values) != 1 or not USER_ID_RE.fullmatch(values[0]):
            raise HttpError(401, "ログインしていません")
        return values[0]

    def user(self) -> tuple[str, str]:
        subject = self.forwarded_subject()
        self.tier = "registered"
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        token = token.strip()
        if scheme.lower() == "bearer" and token.startswith("ptw_"):
            raise HttpError(401, "ワーカーの資格では利用できません")
        anonymous_bearer = scheme.lower() == "bearer" and token.startswith("pta_")
        if subject is None and anonymous_bearer:
            self.tier = "anonymous"
            return verify_anonymous(token), ""
        if subject is None and not self.headers.get("Authorization") and self.headers.get("Cookie"):
            cookies = SimpleCookie()
            try:
                cookies.load(self.headers["Cookie"])
            except Exception:
                raise HttpError(401, "Cookie が不正です")
            if "__Host-pta" in cookies:
                self.check_origin()
                self.tier = "anonymous"
                return verify_anonymous(cookies["__Host-pta"].value), ""
        name = display_name(self.headers.get("X-Forwarded-User"))
        if (
            config.USERINFO_URL
            and scheme.lower() == "bearer"
            and token
            and not anonymous_bearer
            and (subject is None or not name)
        ):
            verified_subject, name = identity.user_from_userinfo(token)
            if subject is not None and subject != verified_subject:
                raise HttpError(401, "ログインしていません")
            return verified_subject, name
        if subject is None:
            raise HttpError(401, "ログインしていません")
        return subject, name

    def check_origin(self):
        origin = self.headers.get("Origin")
        if config.PUBLIC_SERVER_URL and (
            origin == config.PUBLIC_SERVER_URL
            or (
                origin is None
                and self.headers.get("Sec-Fetch-Site") == "same-origin"
                and self.command in ("GET", "HEAD")
            )
        ):
            return
        raise HttpError(403, "送信元を確認できません")

    def client_network(self):
        if not config.CLIENT_IP_HEADER:
            return ""
        try:
            address = ipaddress.ip_address(self.headers.get(config.CLIENT_IP_HEADER, ""))
            if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
                address = address.ipv4_mapped
            return str(
                ipaddress.ip_network(
                    f"{address}/{24 if address.version == 4 else 48}", strict=False
                )
            )
        except ValueError:
            raise HttpError(403, "接続元を確認できません")

    def issue_anonymous(self):
        if not config.ANON_ENABLED:
            raise HttpError(404, "Not found")
        self.server.get_pool()  # 鍵と設定の検証を発行前に行う。
        if self.read_json_body() != {}:
            raise HttpError(400, "本文は空のJSONオブジェクトにしてください")
        origin = self.headers.get("Origin")
        web = bool(config.PUBLIC_SERVER_URL) and origin == config.PUBLIC_SERVER_URL
        if not web and origin is not None and not origin.startswith("chrome-extension://"):
            raise HttpError(403, "送信元を確認できません")
        network = self.client_network()
        try:
            self.server.issue_global.charge("global", 1, config.ANON_ISSUE_PER_MINUTE)
        except HttpError as error:
            if error.status == 429:
                raise HttpError(503, "資格の発行が集中しています", "busy")
            raise
        if network:
            self.server.issue_network.charge(network, 1, 5)
        credential = anonymous_credential()
        self.response_cookie = (
            f"__Host-pta={credential}; HttpOnly; Secure; SameSite=Strict; Path=/; Max-Age={config.ANON_TTL}"
            if web
            else None
        )
        self.send_json(
            200, {"expires_in": config.ANON_TTL, **({} if web else {"credential": credential})}
        )

    def send_json(self, status: int, data) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        if getattr(self, "response_cookie", None):
            self.send_header("Set-Cookie", self.response_cookie)
            self.response_cookie = None
        if status == 503:
            self.send_header("Retry-After", "5")
        self.send_header("Cache-Control", "private, no-store")
        if status >= 400:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    def read_json_body(self, max_bytes=None) -> dict:
        if (
            self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower()
            != "application/json"
        ):
            # 別のサイトのフォームから送らせない (JSON はプリフライトが要る)
            raise HttpError(415, "Content-Type は application/json にしてください")
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise HttpError(400, "Content-Length が不正です")
        if length < 0 or self.headers.get("Transfer-Encoding"):
            raise HttpError(400, "要求の長さが不正です")
        limit = (config.MAX_PROMPT_CHARS + config.MAX_CHARS * 4) * 4 + 64 * 1024
        if length > (limit if max_bytes is None else max_bytes):
            raise HttpError(413, "リクエストが大きすぎます")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
        except ValueError:
            raise HttpError(400, "JSON が不正です")
        if not isinstance(data, dict):
            raise HttpError(400, "JSON が不正です")
        return data

    def dispatch(self, method: str) -> None:
        path = urllib.parse.urlsplit(self.path).path
        try:
            self.route(method, path)
        except HttpError as e:
            self.send_json(e.status, {"error": e.message, **({"code": e.code} if e.code else {})})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as error:
            # 未知のパスやクエリーには資格や入力が含まれ得る。
            log_path = path if path in KNOWN_PATHS else "<unknown>"
            log.error("request %s %s failed: %s", method, log_path, type(error).__name__)
            try:
                self.send_json(500, {"error": "サーバーの内部エラーです"})
            except Exception:
                pass

    def route(self, method: str, path: str) -> None:
        if (
            config.ALLOWED_COUNTRIES
            and self.headers.get(config.COUNTRY_HEADER, "") not in config.ALLOWED_COUNTRIES
        ):
            raise HttpError(403, "この地域からは利用できません", "region")
        if method == "GET" and path in STATIC_FILES:
            return self.serve_static(*STATIC_FILES[path])
        if path in ACCOUNT_PATHS:
            return self.account_api(method, path)
        if not path.startswith("/api/"):
            raise HttpError(404, "Not found")
        if path.startswith("/api/worker/"):
            return self.worker_api(method, path)
        if name := PUBLIC_ROUTES.get((method, path)):
            return getattr(self, name)()
        # 未知の API でも、存在の有無より先に認証を確かめる。
        user, self.user_name = self.user()
        if name := READER_ROUTES.get((method, path)):
            return getattr(self, name)(user)
        raise HttpError(404, "Not found")

    def client_config(self):
        self.send_json(
            200,
            {
                "discovery_url": config.DESKTOP_DISCOVERY_URL,
                "client_id": config.DESKTOP_CLIENT_ID,
            },
        )

    def reader_config(self, user):
        anonymous = self.tier == "anonymous"
        pool = {"kind": "direct"}
        if config.POOL_KIND == "volunteer":
            pool = {
                "kind": "volunteer",
                "consent_version": config.CONSENT_VERSION,
                "page_slots": self.tier == "registered",
            }
        self.send_json(
            200,
            {
                "user": self.user_name,
                "pool": pool,
                "tier": self.tier,
                "languages": [{"code": c, "name": n} for c, n in LANGUAGES],
                "max_chars": config.MAX_CHARS,
                "max_glossary": config.MAX_GLOSSARY,
                "concurrency": {
                    "max_in_flight": 1 if anonymous else config.MAX_ACTIVE_PER_USER,
                    "scope": "user",
                },
                "desktop_connection": {
                    "server_url": config.PUBLIC_SERVER_URL,
                    "discovery_url": config.DESKTOP_DISCOVERY_URL,
                    "client_id": config.DESKTOP_CLIENT_ID,
                },
            },
        )

    def page_slots(self, user):
        if config.POOL_KIND != "volunteer":
            raise HttpError(404, "Not found")
        if self.tier != "registered":
            raise HttpError(403, "この利用方法ではページの一括受付を使えません")
        body = self.read_json_body(max_bytes=1024)
        self.require_volunteer_consent(body)
        group, count = body.get("group"), body.get("count")
        if not valid_page_group(group) or type(count) is not int or not 0 <= count <= 3000:
            raise HttpError(400, "ページの受付内容が不正です")
        self.send_json(200, self.server.get_pool().page_slots(user, group, count))

    def do_GET(self):
        self.dispatch("GET")

    def do_POST(self):
        self.dispatch("POST")

    def do_DELETE(self):
        self.dispatch("DELETE")

    def worker_auth_expiry(self):
        if not config.WORKER_AUTH_EXPIRY_HEADER:
            return None
        values = self.headers.get_all(config.WORKER_AUTH_EXPIRY_HEADER, [])
        if len(values) != 1 or not re.fullmatch(r"[0-9]{1,12}", values[0]):
            raise HttpError(403, "提供の認可期限を確認できません")
        return int(values[0])

    def account_user(self):
        subject = self.forwarded_subject()
        scheme, _, token = self.headers.get("Authorization", "").partition(" ")
        if subject is None or (
            scheme.lower() == "bearer" and token.strip().startswith(("pta_", "ptw_"))
        ):
            raise HttpError(401, "アカウントへのログインが必要です")
        return subject

    def account_api(self, method, path):
        if config.POOL_KIND != "volunteer":
            raise HttpError(404, "Not found")
        if path == ACCOUNT_DELETE:
            return self.delete_account(method)
        if method == "GET" and path in ACCOUNT_ASSETS:
            return self.serve_static(*ACCOUNT_ASSETS[path])
        owner = self.account_user()
        if method == "GET" and path in ACCOUNT_PAGES:
            return self.serve_static(*ACCOUNT_PAGES[path])
        hub = self.server.get_workers()
        if name := ACCOUNT_ROUTES.get((method, path)):
            return getattr(self, name)(hub, owner)
        raise HttpError(404, "Not found")

    def delete_account(self, method):
        """IdP からの退会の通知。利用者ではなく、共有の鍵で認証する。"""
        if method != "POST" or not config.ACCOUNT_DELETE_KEY:
            raise HttpError(404, "Not found")
        key = self.headers.get("Authorization", "").encode()
        if not hmac.compare_digest(key, b"Bearer " + config.ACCOUNT_DELETE_KEY.encode()):
            raise HttpError(401, "退会通知の資格が無効です")
        body = self.read_json_body(max_bytes=2048)
        subject = body.get("sub")
        if (
            set(body) != {"sub"}
            or not isinstance(subject, str)
            or not USER_ID_RE.fullmatch(subject)
        ):
            raise HttpError(400, "所有者のIDを指定してください")
        hub = self.server.get_workers()
        with hub.condition:
            hub.registry.delete_account(subject)
        self.send_json(200, {"deleted": True})

    def update_listing(self, hub, owner):
        self.check_origin()
        body = self.read_json_body(max_bytes=2048)
        if set(body) != {"mode", "nickname"}:
            raise HttpError(400, "ランキングへの掲載設定を指定してください")
        mode, nickname = body["mode"], body["nickname"]
        if mode == "username":
            name = display_name(self.headers.get("X-Forwarded-User"))
        elif mode == "nickname" and isinstance(nickname, str) and len(nickname.strip()) <= 40:
            name = display_name(nickname.strip())
        elif mode == "hidden":
            name = ""
        else:
            raise HttpError(400, "ランキングへの掲載設定が不正です")
        if mode != "hidden" and not name:
            raise HttpError(400, "表示名を指定してください")
        hub.registry.set_listing(owner, mode, name)
        self.send_json(200, {"mode": mode, "name": name})

    def account_summary(self, hub, owner):
        data = hub.registry.account(owner)
        data["workers"] = self.list_workers(hub, owner)
        data["links"] = account_links()
        data["username"] = display_name(self.headers.get("X-Forwarded-User"))
        self.send_json(200, data)

    def account_ranking(self, hub, owner):
        query = urllib.parse.parse_qs(
            urllib.parse.urlsplit(self.path).query, keep_blank_values=True
        )
        period, *extra = query.get("period", [contribution_date().isoformat()[:7]])
        if extra or (period != "all" and not re.fullmatch(r"[0-9]{4}-(0[1-9]|1[0-2])", period)):
            raise HttpError(400, "期間が不正です")
        self.send_json(200, {"period": period, "entries": hub.registry.ranking(period)})

    def list_workers(self, hub, owner):
        listing = hub.registry.mine(owner)
        if hub.checks is not None:
            for record in listing:
                try:
                    if hub.checks.health.eligible(hub.registry.info(record["worker_id"])):
                        record["state"] = "ready"
                except HttpError:
                    pass
        return listing

    def worker_api(self, method, path):
        hub = self.server.get_workers()
        if name := WORKER_ROUTES.get((method, path)):
            secret, body = self.worker_request(hub)
            return getattr(self, name)(hub, secret, body)
        # 管理APIは前段が検証したOIDCのヘッダーだけを受ける。
        owner = self.account_user()
        if name := OWNER_ROUTES.get((method, path)):
            return getattr(self, name)(hub, owner)
        if method == "DELETE" and re.fullmatch(r"/api/worker/[0-9a-f]{32}", path):
            hub.registry.delete(owner, path.rsplit("/", 1)[1])
            return self.send_json(200, {"deleted": True})
        raise HttpError(404, "Not found")

    def worker_request(self, hub):
        """ワーカーの資格を確かめて本文を読む。本文が不正なら、持っている仕事を失敗にする。"""
        scheme, _, secret = self.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer":
            raise HttpError(401, "ワーカーの資格が必要です")
        worker = hub.valid(secret)
        try:
            return secret, self.read_json_body(max_bytes=65536)
        except HttpError:
            with hub.condition:
                for aid, assignment in list(hub.assignments.items()):
                    if assignment["worker"] == worker["id"]:
                        hub._fail(aid)
            raise

    def worker_poll(self, hub, secret, body):
        result = hub.poll(secret, body, self.client_network(), self.client_disconnected)
        if result is not None and not isinstance(result, IdlePoll):
            return self.send_json(200, result)
        self.send_response(204)
        self.send_header("Cache-Control", "private, no-store")
        if isinstance(result, IdlePoll) and result.quarantined:
            self.send_header("X-PTranslate-Worker-State", "quarantine")
        self.end_headers()

    def worker_result(self, hub, secret, body):
        self.send_json(200, hub.result(secret, body))

    def worker_ping(self, hub, secret, body):
        self.send_json(200, hub.ping(secret, body))

    def register_worker(self, hub, owner):
        body = self.read_json_body(max_bytes=65536)
        if set(body) != {"terms_version"}:
            raise HttpError(400, "参加の規約の版を指定してください")
        self.send_json(
            200, hub.registry.register(owner, body["terms_version"], self.worker_auth_expiry())
        )

    def renew_worker(self, hub, owner):
        body = self.read_json_body(max_bytes=65536)
        if set(body) != {"worker_id"} or not isinstance(body["worker_id"], str):
            raise HttpError(400, "ワーカーを指定してください")
        self.send_json(200, hub.registry.renew(owner, body["worker_id"], self.worker_auth_expiry()))

    def owned_workers(self, hub, owner):
        self.send_json(200, {"workers": self.list_workers(hub, owner)})

    def serve_static(self, filename: str, content_type: str) -> None:
        body = (config.STATIC_DIR / filename).read_bytes()
        if filename == "index.html" and config.ANON_ENABLED and config.PUBLIC_SERVER_URL:
            body = body.replace(
                b'data-web-anonymous="disabled"', b'data-web-anonymous="enabled"', 1
            )
        if filename == "index.html" and config.POOL_KIND == "volunteer":
            links = '<a href="/account">マイページ</a> <a href="/ranking">ランキング</a>'
            if config.ACCOUNT_SIGNUP_URL:
                signup = escape(account_url(config.ACCOUNT_SIGNUP_URL), quote=True)
                links = f'<a href="{signup}">新規登録</a> {links}'
            body = body.replace(b"<!-- volunteer-account-links -->", links.encode(), 1)
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def sse(self, event: dict | None) -> None:
        line = (
            ": ping\n\n" if event is None else f"data: {json.dumps(event, ensure_ascii=False)}\n\n"
        )
        self.wfile.write(line.encode())
        self.wfile.flush()

    def client_disconnected(self):
        try:
            readable, _, _ = select.select([self.connection], [], [], 0)
            return bool(readable) and not self.connection.recv(1, socket.MSG_PEEK)
        except (OSError, ValueError):
            return True

    @staticmethod
    def require_volunteer_consent(body):
        if config.POOL_KIND == "volunteer" and (
            type(body.get("consent")) is not int or body["consent"] != config.CONSENT_VERSION
        ):
            raise HttpError(403, "ボランティア枠の利用には同意が必要です", "consent_required")

    def translate(self, user: str) -> None:
        body = self.read_json_body()
        self.require_volunteer_consent(body)
        purpose = body.get("purpose", "interactive")
        if purpose not in PURPOSES:
            raise HttpError(400, "purpose が不正です")
        group = body.get("group")
        if group is not None and not valid_page_group(group):
            raise HttpError(400, "group が不正です")
        req = parse_request(body)
        pool = self.server.get_pool()
        volunteer = isinstance(pool, VolunteerPool)
        job = self.admit(pool, user, purpose, group, body.get("page_slot"), len(req["text"]))
        started = time.monotonic()
        events: queue.Queue = queue.Queue()
        cancel = UpstreamCancellation()
        assigned = []
        if volunteer:
            target, args = pool.translate, (job, req, events, cancel, assigned)
        else:
            target = run_upstream_for_user
            args = (user, build_prompt(req), max_tokens(req["text"]), events, cancel, pool, job)
        try:
            threading.Thread(target=target, args=args, daemon=True).start()
        except Exception:
            with pool.condition:
                pool._remove(job)
            release_active(user, purpose, job.adaptive)
            raise
        outcome = Outcome()

        def delivered(text):
            if volunteer and assigned:
                pool.after_delivery(assigned[-1], req, text, job)

        try:
            self.stream_events(events, outcome, delivered)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            outcome.finish = "canceled"
        finally:
            cancel.set()
            if volunteer:
                pool.record_finish(job, outcome.finish)
            else:
                # 原文と訳は残さない (長さと言語だけ)
                log.info(
                    "tier=%s %s->%s chars=%d out=%d glossary=%d history=%d finish=%s seconds=%.1f",
                    job.tier,
                    req["source"] or "auto",
                    req["target"],
                    len(req["text"]),
                    outcome.chars,
                    len(req["glossary"]),
                    len(req["history"]),
                    outcome.finish,
                    time.monotonic() - started,
                )

    def admit(self, pool, user, purpose, group, slot, chars) -> Job:
        """利用者ごとの上限を確かめ、待ち行列に入れる。実行中の数は release_active で戻す。"""
        tier = getattr(self, "tier", "registered")
        anonymous = tier == "anonymous"
        network = self.client_network() if anonymous else ""
        user_limit = 1 if anonymous else config.MAX_ACTIVE_PER_USER
        adaptive = slot is not None
        if adaptive and (
            not isinstance(pool, VolunteerPool)
            or tier != "registered"
            or purpose == "interactive"
            or not valid_page_group(slot)
            or group is None
        ):
            raise HttpError(400, "ページの送信枠が不正です")
        with active_lock:
            if not adaptive and (
                active.get(user, 0) - adaptive_active[user] >= user_limit
                or (purpose != "interactive" and page_active.get(user, 0) >= max(1, user_limit - 1))
            ):
                raise HttpError(
                    429,
                    "同時に訳せる数を超えています。前の翻訳が終わってから送ってください",
                )
            if adaptive:
                job = pool.submit_page(user, purpose, group, slot)
            else:
                job = pool.submit(user, purpose, tier, network)
            if job is None:
                raise HttpError(503, "翻訳の待ち行列が一杯です", "busy")
            job.group = group
            try:
                if anonymous:
                    self.server.character_limits_anonymous.charge(user, chars, 100000)
                else:
                    self.server.character_limits_registered.charge(user, chars, 600000)
            except HttpError:
                with pool.condition:
                    pool._remove(job)
                raise
            active[user] = active.get(user, 0) + 1
            if adaptive:
                adaptive_active[user] += 1
            if purpose != "interactive":
                page_active[user] = page_active.get(user, 0) + 1
        return job

    def stream_events(self, events, outcome, delivered) -> None:
        """訳を Server-Sent Events で返す。最後まで送れたら、訳の全文で delivered を呼ぶ。"""
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "private, no-store")
        # nginx に溜めさせない (届いた分をすぐ画面に出す)
        self.send_header("X-Accel-Buffering", "no")
        self.send_header("Connection", "close")
        self.close_connection = True
        self.end_headers()
        translated = []
        next_ping = time.monotonic() + config.HEARTBEAT_SECONDS
        while True:
            # 上流が無応答でも、pingの間隔を待たずにクライアントの切断を拾う。
            if self.client_disconnected():
                outcome.finish = "canceled"
                return
            try:
                kind, value = events.get(timeout=min(0.1, max(0, next_ping - time.monotonic())))
            except queue.Empty:
                if time.monotonic() >= next_ping:
                    self.sse(None)
                    next_ping = time.monotonic() + config.HEARTBEAT_SECONDS
                continue
            if kind == "text":
                outcome.chars += len(value)
                self.sse({"t": value})
                translated.append(value)
                next_ping = time.monotonic() + config.HEARTBEAT_SECONDS
            elif kind == "done":
                outcome.finish = value
                self.sse({"done": True, "finish": value})
                if value == "stop":
                    delivered("".join(translated))
                return
            else:
                code = {"code": kind} if kind in ("queue_timeout", "worker_failed") else {}
                self.sse({"error": value, **code})
                return
