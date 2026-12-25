"""利用者の識別。匿名の資格、IdP の userinfo、アカウント操作の URL。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import http.client
import json
import re
import secrets
import threading
import time
import urllib.parse

from . import config
from .common import HttpError, log

USER_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,255}")
userinfo_lock = threading.Lock()
userinfo_cache: dict[str, tuple[tuple[str, str], float]] = {}


def anonymous_credential():
    payload = f"pta_{secrets.token_hex(16)}.{int(time.time()) + config.ANON_TTL}"
    signature = hmac.new(config.TOKEN_KEY, payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{signature}"


def verify_anonymous(token):
    if not config.ANON_ENABLED or not re.fullmatch(
        r"pta_[0-9a-f]{32}\.[0-9]{1,12}\.[0-9a-f]{64}", token
    ):
        raise HttpError(401, "匿名の資格が無効です。取り直してください")
    payload, signature = token.rsplit(".", 1)
    expected = hmac.new(config.TOKEN_KEY, payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(signature, expected) or int(payload.split(".")[1]) <= time.time():
        raise HttpError(401, "匿名の資格が無効です。取り直してください")
    return "anonymous:" + payload.split(".")[0][4:]  # 登録済みの sub と衝突させない。


def token_expiry(token: str) -> float | None:
    """JWT の exp (UNIX 時刻)。署名は前段と userinfo が確かめるので、ここでは覚えておく期間にだけ使う。"""
    try:
        payload = token.split(".")[1]
        exp = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["exp"]
        return float(exp)
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def display_name(value):
    return value if isinstance(value, str) and 0 < len(value) <= 255 and value.isprintable() else ""


def account_url(value):
    if not isinstance(value, str) or any(
        char.isspace() or not char.isprintable() for char in value
    ):
        raise ValueError("アカウント操作にはHTTPSのURLを指定してください")
    url = urllib.parse.urlsplit(value)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.username is not None
        or url.password is not None
        or "\\" in url.netloc
    ):
        raise ValueError("アカウント操作にはHTTPSのURLを指定してください")
    return value


def account_links():
    links = json.loads(config.ACCOUNT_LINKS)
    if not isinstance(links, dict) or any(not display_name(label) for label in links):
        raise ValueError("TR_ACCOUNT_LINKS には表示名とURLのJSONオブジェクトを指定してください")
    return {label: account_url(url) for label, url in links.items()}


def user_from_userinfo(token: str) -> tuple[str, str]:
    """Bearer の token で IdP の userinfo を呼び、sub と表示名を返す。結果はしばらく覚える。"""
    key = hashlib.sha256(token.encode()).hexdigest()
    now = time.monotonic()
    with userinfo_lock:
        hit = userinfo_cache.get(key)
        if hit and hit[1] > now:
            return hit[0]
    url = urllib.parse.urlsplit(config.USERINFO_URL)
    conn_cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(url.hostname, url.port, timeout=15)
    try:
        conn.request(
            "GET",
            url.path or "/",
            headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        )
        resp = conn.getresponse()
        body = resp.read(65536)
    except (OSError, http.client.HTTPException) as e:
        log.warning("userinfo failed: %s", type(e).__name__)
        raise HttpError(502, "認証サーバーに接続できませんでした")
    finally:
        conn.close()
    if resp.status != 200:
        raise HttpError(401, "ログインしていません")
    try:
        claims = json.loads(body)
        subject = claims.get("sub")
        name = claims.get("preferred_username")
    except (ValueError, AttributeError):
        subject = name = None
    if not isinstance(subject, str) or not USER_ID_RE.fullmatch(subject):
        raise HttpError(401, "ログインしていません")
    user = subject, display_name(name)
    ttl = config.USERINFO_CACHE_SECONDS
    exp = token_expiry(token)
    if exp is not None:
        ttl = min(ttl, exp - time.time())
    if ttl > 0:
        with userinfo_lock:
            if len(userinfo_cache) >= 1024:
                for stale in [k for k, (_, until) in userinfo_cache.items() if until <= now]:
                    del userinfo_cache[stale]
                if len(userinfo_cache) >= 1024:
                    userinfo_cache.clear()
            userinfo_cache[key] = (user, now + ttl)
    return user
