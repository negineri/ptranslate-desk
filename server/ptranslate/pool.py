"""翻訳エンジンの待ち行列と、利用者ごとの同時実行の数。"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from collections import Counter
from dataclasses import dataclass

from . import config
from .common import HttpError

active_lock = threading.Lock()
active: dict[str, int] = {}
page_active: dict[str, int] = {}
adaptive_active = Counter()


PURPOSES = ("interactive", "page_visible", "page_rest")


def parse_upstreams(raw, fallback, fallback_slots="4"):
    if raw:
        entries = json.loads(raw)
    else:
        slots = int(fallback_slots)
        if isinstance(fallback_slots, bool) or str(slots) != str(fallback_slots):
            raise ValueError("TR_UPSTREAM_SLOTS は1〜1000の整数にしてください")
        entries = [{"url": fallback, "slots": slots}]
    if not isinstance(entries, list) or not entries:
        raise ValueError("TR_UPSTREAMS は空でない配列にしてください")
    result = []
    for entry in entries:
        if not isinstance(entry, dict) or set(entry) != {"url", "slots"}:
            raise ValueError("エンジンには url と slots を指定してください")
        url, slots = entry["url"], entry["slots"]
        if not isinstance(url, str):
            raise ValueError("エンジンの URL が不正です")
        parsed = urllib.parse.urlsplit(url)
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or type(slots) is not int
            or not 1 <= slots <= 1000
        ):
            raise ValueError("エンジンの URL または枠の数が不正です")
        parsed.port  # 不正なポートも起動時に断る。
        result.append((url, slots))
    return result


@dataclass(eq=False)
class Job:
    user: str
    purpose: str
    created: float
    tier: str = "registered"
    network: str = ""
    group: str | None = None
    adaptive: bool = False


class DirectPool:
    def __init__(self, upstreams, timeout=120, aging=30, max_queue=256, page_slots_per_user=1):
        if page_slots_per_user <= 0:
            raise ValueError("TR_PAGE_SLOTS_PER_USER は正の整数にしてください")
        self.page_slots_per_user = page_slots_per_user
        self.urls = [url for url, _ in upstreams]
        self.free = [slots for _, slots in upstreams]
        self.total_slots = sum(self.free)
        self.anonymous_running = 0
        self.network_running = {}
        self.tier_turn = {}
        self.timeout = timeout
        self.aging = aging
        self.max_queue = max_queue
        self.condition = threading.Condition()
        self.waiting = []
        self.pages = Counter()
        self.turns = {}
        self.cursor = 0

    def submit(self, user, purpose, tier="registered", network="", *, adaptive=False):
        with self.condition:
            if len(self.waiting) >= self.max_queue:
                return None
            waiting_limit = 4 if tier == "anonymous" else max(8, self.page_slots_per_user + 1)
            if (
                not adaptive
                and sum(j.user == user for j in self.waiting if not j.adaptive) >= waiting_limit
            ):
                raise HttpError(429, "待ち行列に置ける数を超えています")
            job = Job(user, purpose, time.monotonic(), tier, network, adaptive=adaptive)
            self.waiting.append(job)
            self.condition.notify_all()
            return job

    def _next(self, now=None):
        now = time.monotonic() if now is None else now
        eligible = [
            j
            for j in self.waiting
            if j.purpose == "interactive"
            or j.adaptive
            or self.pages[j.user] < self.page_slots_per_user
        ]
        registered_waiting = any(j.tier == "registered" for j in self.waiting)
        # 1枠のプールでも匿名を進めるため、比率の枠は最低1とする。
        anonymous_limit = max(1, int(self.total_slots * config.ANON_SHARE))
        eligible = [
            j
            for j in eligible
            if j.tier != "anonymous"
            or (
                (not registered_waiting or self.anonymous_running < anonymous_limit)
                and (not j.network or self.network_running.get(j.network, 0) < 4)
            )
        ]
        if not eligible:
            return None

        def priority(j):
            return max(0, PURPOSES.index(j.purpose) - int(now - j.created > self.aging))

        rank = min(map(priority, eligible))
        candidates = [j for j in eligible if priority(j) == rank]
        tiers = {j.tier for j in candidates}
        tier = (
            ("anonymous" if self.tier_turn.get(rank, 0) == 4 else "registered")
            if len(tiers) == 2
            else next(iter(tiers))
        )
        candidates = [j for j in candidates if j.tier == tier]
        rank = (rank, tier)
        users = list(dict.fromkeys(j.user for j in candidates))
        turns = [user for user in self.turns.get(rank, []) if user in users]
        turns.extend(user for user in users if user not in turns)
        self.turns[rank] = turns
        if any(job.adaptive for job in candidates):
            interactive = [job for job in candidates if job.purpose == "interactive"]
            if interactive:
                return min(interactive, key=lambda job: turns.index(job.user))
            least = min(self.pages[job.user] for job in candidates)
            return min(
                (job for job in candidates if self.pages[job.user] == least),
                key=lambda job: turns.index(job.user),
            )
        return next(j for j in candidates if j.user == turns[0])

    def acquire(self, job, cancel):
        with self.condition:
            while True:
                if cancel.is_set():
                    self._remove(job)
                    return None
                if time.monotonic() - job.created >= self.timeout:
                    self._remove(job)
                    raise TimeoutError
                now = time.monotonic()
                if any(self.free) and self._next(now) is job:
                    index = next(
                        (self.cursor + n) % len(self.free)
                        for n in range(len(self.free))
                        if self.free[(self.cursor + n) % len(self.free)]
                    )
                    self.free[index] -= 1
                    self.cursor = (index + 1) % len(self.free)
                    self._begin(job, now)
                    return index
                self.condition.wait(0.1)

    def _begin(self, job, now):
        rank = max(
            0,
            PURPOSES.index(job.purpose) - int(now - job.created > self.aging),
        )
        self.tier_turn[rank] = (self.tier_turn.get(rank, 0) + 1) % 5
        turns = self.turns[(rank, job.tier)]
        if job.tier == "anonymous":
            self.anonymous_running += 1
            if job.network:
                self.network_running[job.network] = self.network_running.get(job.network, 0) + 1
        turns.remove(job.user)
        turns.append(job.user)
        if job.purpose != "interactive":
            self.pages[job.user] += 1
        self._remove(job)

    def _remove(self, job):
        self.waiting.remove(job)
        self.condition.notify_all()

    def release(self, job, index):
        with self.condition:
            self.free[index] += 1
            self._end(job)

    def _end(self, job):
        if job.tier == "anonymous":
            self.anonymous_running -= 1
            if job.network:
                self.network_running[job.network] -= 1
                if not self.network_running[job.network]:
                    del self.network_running[job.network]
        if job.purpose != "interactive":
            self.pages[job.user] -= 1
            if not self.pages[job.user]:
                del self.pages[job.user]
        self.condition.notify_all()


def release_active(user, purpose="interactive", adaptive=False):
    with active_lock:
        if adaptive:
            adaptive_active[user] -= 1
            if not adaptive_active[user]:
                del adaptive_active[user]
        active[user] -= 1
        if not active[user]:
            del active[user]
        if purpose != "interactive":
            page_active[user] -= 1
            if not page_active[user]:
                del page_active[user]
