"""翻訳エンジンとの通信。"""

from __future__ import annotations

import http.client
import json
import queue
import socket
import threading
import urllib.parse

from . import config
from .common import log
from .pool import release_active
from .prompt import STOP


class UpstreamCancellation:
    """読み取り待ちでも中止できるよう、上流ソケットを保持する。"""

    def __init__(self):
        self._event = threading.Event()
        self._lock = threading.Lock()
        self._socket = None

    def is_set(self):
        return self._event.is_set()

    def wait(self, timeout):
        return self._event.wait(timeout)

    def set(self):
        self._event.set()
        with self._lock:
            if self._socket is not None:
                self._shutdown(self._socket)

    def attach(self, sock):
        with self._lock:
            self._socket = sock
            if self._event.is_set():
                self._shutdown(sock)

    def detach(self):
        with self._lock:
            self._socket = None

    @staticmethod
    def _shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass  # 既に切断されている。


def run_upstream_for_user(user, prompt, limit, events, cancel, pool, job):
    index = None
    try:
        index = pool.acquire(job, cancel)
        if index is not None:
            upstream_stream(prompt, limit, events, cancel, pool.urls[index])
    except TimeoutError:
        events.put(("queue_timeout", "翻訳の順番待ちが長すぎます。しばらくしてから送ってください"))
    finally:
        if index is not None:
            pool.release(job, index)
        # HTTPハンドラーではなく、上流通信の終了時点で枠を返す。
        release_active(user, job.purpose)


def upstream_stream(
    prompt: str,
    limit: int,
    events: queue.Queue,
    cancel: UpstreamCancellation,
    upstream_url: str,
    *,
    cache_prompt: bool | None = None,
):
    """翻訳エンジンに投げ、届いた訳の断片を events に入れる。最後に ("done", 理由) か
    ("error", 文) を入れる。cancel が立ったら接続を切る (llama-server は生成を止める)。"""
    url = urllib.parse.urlsplit(upstream_url)
    body = json.dumps(
        {
            "model": config.MODEL,
            "prompt": prompt,
            "max_tokens": limit,
            "temperature": 0,
            "stop": STOP,
            "add_special_tokens": True,
            "stream": True,
            **({"cache_prompt": cache_prompt} if cache_prompt is not None else {}),
        },
        ensure_ascii=False,
    ).encode()
    conn_cls = http.client.HTTPSConnection if url.scheme == "https" else http.client.HTTPConnection
    # 接続確立までの待ちを短くし、確立後は通常の読み取り時限に戻す。
    conn = conn_cls(url.hostname, url.port, timeout=min(5, config.UPSTREAM_TIMEOUT))
    resp = None
    try:
        if cancel.is_set():
            return
        conn.connect()
        cancel.attach(conn.sock)
        if cancel.is_set():
            return
        conn.sock.settimeout(config.UPSTREAM_TIMEOUT)
        conn.timeout = config.UPSTREAM_TIMEOUT
        conn.request(
            "POST",
            url.path,
            body=body,
            headers={
                "Content-Type": "application/json",
                **({"Authorization": f"Bearer {config.API_KEY}"} if config.API_KEY else {}),
                "Accept": "text/event-stream",
            },
        )
        resp = conn.getresponse()
        if resp.status != 200:
            log.warning("upstream returned %d", resp.status)
            events.put(("error", f"翻訳サーバーがエラーを返しました ({resp.status})"))
            return
        finish = None
        for raw in resp:
            if cancel.is_set():
                return
            line = raw.decode(errors="replace").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
                choice = chunk["choices"][0]
            except (ValueError, KeyError, IndexError):
                continue
            if choice.get("text"):
                events.put(("text", choice["text"]))
            if choice.get("finish_reason"):
                finish = choice["finish_reason"]
        if finish in ("stop", "length"):
            events.put(("done", finish))
        else:
            events.put(("error", "翻訳サーバーとの接続が途中で切れました"))
    except (OSError, http.client.HTTPException) as e:
        if not cancel.is_set():
            log.warning("upstream failed: %s", type(e).__name__)
            events.put(("error", "翻訳サーバーに接続できませんでした"))
    finally:
        cancel.detach()
        if resp is not None:
            resp.close()
        conn.close()
