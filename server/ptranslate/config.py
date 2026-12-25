"""環境変数から読む設定。参照する側は値を取り込まず、`config.名前` で読む (試験で差し替えられるように)。"""

from __future__ import annotations

import os
from pathlib import Path


def env_int(name: str, default: int) -> int:
    return int(os.environ.get(name, default))


LISTEN_HOST = os.environ.get("TR_LISTEN_HOST", "127.0.0.1")
LISTEN_PORT = env_int("TR_LISTEN_PORT", 8002)
STATIC_DIR = Path(os.environ.get("TR_STATIC_DIR", Path(__file__).resolve().parents[1] / "static"))
# 翻訳エンジン (PLaMo 3 Translate を動かす llama-server の /v1/completions)。必須
UPSTREAM_URL = os.environ.get("TR_UPSTREAM_URL", "")
UPSTREAM_SLOTS = os.environ.get("TR_UPSTREAM_SLOTS", "4")
UPSTREAMS = os.environ.get("TR_UPSTREAMS", "")
ANON_ENABLED = os.environ.get("TR_ANON_ENABLED", "0") == "1"
TOKEN_KEY = os.environ.get("TR_TOKEN_KEY", "").encode()
ANON_TTL = 30 * 86400
ANON_SHARE = float(os.environ.get("TR_ANON_SHARE", "0.5"))
ANON_ISSUE_PER_MINUTE = env_int("TR_ANON_ISSUE_PER_MINUTE", 100)
CLIENT_IP_HEADER = os.environ.get("TR_CLIENT_IP_HEADER", "")
COUNTRY_HEADER = os.environ.get("TR_COUNTRY_HEADER", "")
ALLOWED_COUNTRIES = frozenset(os.environ.get("TR_ALLOWED_COUNTRIES", "").split(",")) - {""}
POOL_KIND = os.environ.get("TR_POOL_KIND", "direct")
CONSENT_VERSION = 1
SPREAD_WINDOW = os.environ.get("TR_SPREAD_WINDOW", "8")
OWNER_SHARE_MAX = os.environ.get("TR_OWNER_SHARE_MAX", "0.2")
QUEUE_TIMEOUT = env_int("TR_QUEUE_TIMEOUT", 120)
AGING_SECONDS = env_int("TR_AGING_SECONDS", 30)
MAX_QUEUE = env_int("TR_MAX_QUEUE", 256)
MAX_OPEN_REQUESTS = env_int("TR_MAX_OPEN_REQUESTS", 1000)
STATE_FILE = os.environ.get("TR_STATE_FILE", "")
ACCOUNT_SIGNUP_URL = os.environ.get("TR_ACCOUNT_SIGNUP_URL", "")
ACCOUNT_LINKS = os.environ.get("TR_ACCOUNT_LINKS", "{}")
ACCOUNT_DELETE_KEY = os.environ.get("TR_ACCOUNT_DELETE_KEY", "")
CONTRIBUTION_DAILY_LIMIT = env_int("TR_CONTRIBUTION_DAILY_LIMIT", 50000)
WORKER_MAX_SLOTS = env_int("TR_WORKER_MAX_SLOTS", 64)
WORKER_MODEL_SHA256 = os.environ.get("TR_WORKER_MODEL_SHA256", "")
MIN_AGENT_VERSION = os.environ.get("TR_MIN_AGENT_VERSION", "")
AUDIT_UPSTREAMS = os.environ.get("TR_AUDIT_UPSTREAMS", "")
CANARY_FILE = os.environ.get("TR_CANARY_FILE", "")
CANARY_RATE = os.environ.get("TR_CANARY_RATE", "0.05")
AUDIT_RATE = os.environ.get("TR_AUDIT_RATE", "0.02")
AUDIT_BACKLOG = os.environ.get("TR_AUDIT_BACKLOG", "50")
PROBATION_JOBS = env_int("TR_PROBATION_JOBS", 20)
# 確認用ジョブの直近の平均類似度の下限と、確認用に使う原文の最短の長さ (漢字・かな・ハングルは 2 と数える)
CANARY_MIN_SCORE = os.environ.get("TR_CANARY_MIN_SCORE", "0.93")
CANARY_MIN_LENGTH = env_int("TR_CANARY_MIN_LENGTH", 120)
API_KEY = os.environ.get("TR_API_KEY", "")
MODEL = os.environ.get("TR_MODEL", "plamo-3-translate")
# 1 回 (1 区切り) の原文の上限 (文字)。クライアントの区切り (translation.mjs の CHUNK_CHARS) と
# そろえる。訳の上限 (max_tokens) とエンジンに要るコンテキストはここから決まる
# (docs/LOCAL_TRANSLATION.md の「コンテキストの長さ」)
MAX_CHARS = env_int("TR_MAX_CHARS", 1500)
# 文脈・前の訳・用語集を足した、プロンプト全体の上限 (文字)
MAX_PROMPT_CHARS = env_int("TR_MAX_PROMPT_CHARS", 12000)
MAX_GLOSSARY = env_int("TR_MAX_GLOSSARY", 200)
# 1 人が同時に流せる翻訳の数。翻訳エンジンが同時に処理できる数を 1 人で埋めない
MAX_ACTIVE_PER_USER = env_int("TR_MAX_ACTIVE_PER_USER", 2)
PAGE_SLOTS_PER_USER = env_int("TR_PAGE_SLOTS_PER_USER", 1)
# 翻訳エンジンが答えないときに諦めるまでの秒数 (前の人の翻訳を待つ時間を含む)
UPSTREAM_TIMEOUT = env_int("TR_UPSTREAM_TIMEOUT", 600)
# 待っている間に送るコメント行の間隔 (Cloudflare は 100 秒応答の無い接続を切る)
HEARTBEAT_SECONDS = env_int("TR_HEARTBEAT_SECONDS", 15)
# IdP の userinfo (OIDC)。前段が検証した Bearer で、足りない sub と表示名を補う。
# Pocket ID のように access token にユーザー名が入らない IdP 向け。空なら使わない
USERINFO_URL = os.environ.get("TR_USERINFO_URL", "")
# userinfo の結果を覚えておく秒数の上限 (token の期限が先に来ればそこまで)
USERINFO_CACHE_SECONDS = env_int("TR_USERINFO_CACHE_SECONDS", 300)
# デスクトップへ入力する公開設定。内部の接続先や要求のヘッダーからは推測しない。
PUBLIC_SERVER_URL = os.environ.get("TR_PUBLIC_SERVER_URL", "")
DESKTOP_DISCOVERY_URL = os.environ.get("TR_DESKTOP_DISCOVERY_URL", "")
DESKTOP_CLIENT_ID = os.environ.get("TR_DESKTOP_CLIENT_ID", "translator-desktop")


WORKER_TTL = env_int("TR_WORKER_TTL_DAYS", 7) * 86400
WORKER_AUTH_EXPIRY_HEADER = os.environ.get("TR_WORKER_AUTH_EXPIRY_HEADER", "")
if not 86400 <= WORKER_TTL <= 30 * 86400:
    raise ValueError("TR_WORKER_TTL_DAYS は1〜30にしてください")
WORKER_TERMS_VERSION = 1
