#!/usr/bin/env python3
"""PLaMo 3 Translate で文章を訳す Web アプリのサーバー (ptranslate-desk)。

使い方と設定は README.md、API は docs/SPEC.md の「サーバーの API」。

- 画面が原文を段落ごとに区切り、1 区切りずつ POST /api/translate に送る
- サーバーは PFML3 (PLaMo の素の書式) のプロンプトを組み、翻訳エンジン (PLaMo 3 Translate を
  動かす llama-server の /v1/completions) にストリーミングで投げ、届いた分を Server-Sent Events で返す。
  PLaMo は指示に従わない翻訳専用のモデルなので、プロンプトに指示の文を入れない
- 待っている間も 15 秒ごとにコメント行を送る (Cloudflare は 100 秒応答の無い接続を切る)
- 利用者は前段の認証プロキシ (oauth2-proxy など) が付ける X-Forwarded-User-Id (OIDC sub) で区別する。
  OIDC の認証は前段で行う。匿名を有効にした場合は仲介が署名した資格を検証する。
  待ち受けは前段からしか届かない場所 (127.0.0.1 など) にする。
  TR_USERINFO_URL を設定したときは、X-Forwarded-User-Id が無く前段が検証した Bearer だけがあれば、
  IdP の userinfo から sub と preferred_username を引く (access token にユーザー名が入らない IdP 向け)
  原文と訳はログにも残さない

Python の標準ライブラリだけを使う。
"""

from __future__ import annotations

import logging
import signal
import sqlite3
import sys
import threading
import time
from pathlib import Path

# -I ではこのファイルの場所が検索先に入らないので、ptranslate を読めるように足す。
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ptranslate import config  # noqa: E402
from ptranslate.common import log  # noqa: E402
from ptranslate.server import TranslationHTTPServer  # noqa: E402
from ptranslate.web import Handler  # noqa: E402


class JournalFormatter(logging.Formatter):
    """journald が優先度として読む <N> を行頭に付ける (SyslogLevelPrefix)。"""

    PRIORITY = {"DEBUG": 7, "INFO": 6, "WARNING": 4, "ERROR": 3, "CRITICAL": 2}

    def format(self, record):
        return f"<{self.PRIORITY.get(record.levelname, 6)}>{super().format(record)}"


def main() -> None:
    started = time.monotonic()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JournalFormatter("%(message)s"))
    logging.basicConfig(level=logging.INFO, handlers=[handler])
    if config.POOL_KIND == "direct" and not config.UPSTREAM_URL and not config.UPSTREAMS:
        log.error("TR_UPSTREAM_URL is not set")
        sys.exit(2)
    if not config.API_KEY:
        log.warning("TR_API_KEY is empty; requests are sent without Authorization")
    server = TranslationHTTPServer((config.LISTEN_HOST, config.LISTEN_PORT), Handler)
    try:
        pool = server.get_pool()
        if config.STATE_FILE:
            server.get_workers()
    except (ValueError, TypeError, OSError, sqlite3.Error) as error:
        log.error("プールの設定が不正です: %s", error)
        server.server_close()
        sys.exit(2)
    server.daemon_threads = True
    signal.signal(
        signal.SIGTERM,
        lambda *_: threading.Thread(target=server.shutdown, daemon=True).start(),
    )
    if config.POOL_KIND == "volunteer":
        log.info("volunteer listening port=%d", server.server_port)
    else:
        log.info(
            "listening on %s:%d engines=%d slots=%d startup_seconds=%.3f",
            config.LISTEN_HOST,
            server.server_port,
            len(pool.urls),
            sum(pool.free),
            time.monotonic() - started,
        )
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
