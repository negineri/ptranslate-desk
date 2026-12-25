"""サーバー本体。設定の検証と、待ち行列・ワーカーの用意。"""

from __future__ import annotations

import socketserver
import threading
import urllib.parse
from http.server import ThreadingHTTPServer

from . import config
from .checks import CanaryChecks
from .common import HttpError, WindowCounter, log
from .hub import WorkerHub
from .identity import account_links, account_url
from .pool import DirectPool, active_lock, parse_upstreams
from .registry import WorkerRegistry
from .volunteer import VolunteerPool


def validate_settings():
    if config.ANON_ENABLED and (len(config.TOKEN_KEY) < 32 or config.ANON_ISSUE_PER_MINUTE <= 0):
        raise ValueError("匿名の資格には32バイト以上の鍵と正の発行上限が必要です")
    if config.ANON_ENABLED and config.PUBLIC_SERVER_URL:
        public = urllib.parse.urlsplit(config.PUBLIC_SERVER_URL)
        if (
            public.scheme != "https"
            or not public.hostname
            or public.username is not None
            or public.password is not None
            or public.path
            or public.query
            or public.fragment
        ):
            raise ValueError("匿名のCookieにはHTTPSの公開オリジンを指定してください")
        public.port  # 不正なポートも起動時に断る。
    if not 0 < config.ANON_SHARE <= 1:
        raise ValueError("TR_ANON_SHARE は0より大きく1以下にしてください")
    if config.ALLOWED_COUNTRIES and not config.COUNTRY_HEADER:
        raise ValueError("国の制限には TR_COUNTRY_HEADER が必要です")
    if min(config.QUEUE_TIMEOUT, config.AGING_SECONDS, config.MAX_QUEUE) <= 0:
        raise ValueError("待ち行列の設定は正の整数にしてください")


def validate_volunteer_settings():
    if config.ACCOUNT_SIGNUP_URL:
        account_url(config.ACCOUNT_SIGNUP_URL)
    account_links()
    if config.ACCOUNT_DELETE_KEY and len(config.ACCOUNT_DELETE_KEY.encode()) < 32:
        raise ValueError("退会通知の鍵には32バイト以上を指定してください")
    if config.CONTRIBUTION_DAILY_LIMIT <= 0:
        raise ValueError("貢献量の日次上限は正の整数にしてください")
    if not (
        config.STATE_FILE
        and config.CANARY_FILE
        and config.AUDIT_UPSTREAMS
        and config.CLIENT_IP_HEADER
        and config.COUNTRY_HEADER
        and config.ALLOWED_COUNTRIES == {"JP"}
    ):
        raise ValueError("ボランティア枠には検証・登録・日本限定の前段設定が必要です")


class TranslationHTTPServer(ThreadingHTTPServer):
    def get_workers(self):
        with self.worker_lock:
            if self.workers is None:
                if not config.STATE_FILE:
                    raise HttpError(404, "ワーカーの登録は無効です")
                registry = WorkerRegistry(config.STATE_FILE)
                hub = None
                try:
                    hub = WorkerHub(registry, config.WORKER_MODEL_SHA256, config.MIN_AGENT_VERSION)
                    if config.CANARY_FILE or config.AUDIT_UPSTREAMS:
                        if not config.CANARY_FILE or not config.AUDIT_UPSTREAMS:
                            raise ValueError("確認用ジョブと検証用エンジンは両方指定してください")
                        hub.checks = CanaryChecks(
                            hub,
                            parse_upstreams(config.AUDIT_UPSTREAMS, ""),
                            config.CANARY_FILE,
                            config.PROBATION_JOBS,
                        )
                        hub.checks.start()
                    self.workers = hub
                except Exception:
                    if hub is not None:
                        hub.close()
                    else:
                        registry.close()
                    raise
            return self.workers

    def server_close(self):
        super().server_close()
        if isinstance(getattr(self, "pool", None), VolunteerPool):
            self.pool.close()
        if self.workers is not None:
            self.workers.close()
            self.workers = None

    def process_request(self, request, client_address):
        if not self.open_requests.acquire(blocking=False):
            try:
                request.settimeout(1)
                request.sendall(
                    b"HTTP/1.1 503 Service Unavailable\r\nConnection: close\r\nContent-Length: 0\r\nRetry-After: 5\r\n\r\n"
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.open_requests.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.open_requests.release()

    def handle_error(self, request, client_address):
        log.error("HTTP接続の処理に失敗しました")

    def get_pool(self):
        with active_lock:
            if not hasattr(self, "pool"):
                validate_settings()
                if config.POOL_KIND == "volunteer":
                    validate_volunteer_settings()
                    self.pool = VolunteerPool(
                        self.get_workers(),
                        config.QUEUE_TIMEOUT,
                        config.AGING_SECONDS,
                        config.MAX_QUEUE,
                    )
                elif config.POOL_KIND == "direct":
                    self.pool = DirectPool(
                        parse_upstreams(
                            config.UPSTREAMS, config.UPSTREAM_URL, config.UPSTREAM_SLOTS
                        ),
                        config.QUEUE_TIMEOUT,
                        config.AGING_SECONDS,
                        config.MAX_QUEUE,
                        page_slots_per_user=config.PAGE_SLOTS_PER_USER,
                    )
                else:
                    raise ValueError("TR_POOL_KIND が不正です")
            return self.pool

    def server_bind(self):
        self.worker_lock = threading.Lock()
        self.workers = None
        if not 1 <= config.WORKER_MAX_SLOTS <= 1000:
            raise ValueError("TR_WORKER_MAX_SLOTS は1〜1000の整数にしてください")
        if config.MAX_OPEN_REQUESTS <= 0:
            raise ValueError("TR_MAX_OPEN_REQUESTS は正の整数にしてください")
        self.open_requests = threading.BoundedSemaphore(config.MAX_OPEN_REQUESTS)
        self.issue_global = WindowCounter(60)
        self.issue_network = WindowCounter(3600)
        self.character_limits_registered = WindowCounter(3600)
        self.character_limits_anonymous = WindowCounter(3600)
        # HTTPServer.server_bind の getfqdn による逆引きは不要。
        # macOS のランナーでは名前解決待ちで起動が遅れることがある。
        socketserver.TCPServer.server_bind(self)
        self.server_name, self.server_port = self.server_address[:2]
