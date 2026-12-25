"""ボランティア枠の待ち行列と、ワーカーへの割り当て。"""

from __future__ import annotations

import math
import re
import secrets
import sqlite3
import threading
import time
from collections import Counter, deque
from dataclasses import dataclass

from . import config
from .common import HttpError, contribution_date, log
from .pool import DirectPool, release_active


def valid_page_group(value):
    return isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{22,128}", value)


@dataclass
class PageDemand:
    group: str
    expires: float
    count: int = 0
    reserved: int = 0
    token: str | None = None
    grant_expires: float = 0
    retry_after: float = 0


class VolunteerPool(DirectPool):
    """待ち行列を共用し、参加端末への割り当てだけを仲介する。"""

    def __init__(self, hub, timeout, aging, max_queue):
        super().__init__([], timeout, aging, max_queue)
        self.hub = hub
        self.condition = hub.condition
        self.window = int(config.SPREAD_WINDOW)
        self.owner_share = float(config.OWNER_SHARE_MAX)
        if not (1 <= self.window <= 100 and 0 < self.owner_share <= 1):
            raise ValueError("分散の設定が不正です")
        self.assignment_minutes = {}
        self.user_history = {}
        self.running = set()
        self.held = {}
        self.page_demands: dict[str, PageDemand] = {}
        self.stats = {}
        self.degraded = False
        self.closed = threading.Event()
        self.reporter = threading.Thread(target=self.report_loop, daemon=True)
        self.reporter.start()

    def page_slots(self, user, group, count):
        with self.condition:
            now = time.monotonic()
            for owner, page in list(self.page_demands.items()):
                if now >= page.expires:
                    del self.page_demands[owner]
                elif page.reserved and now >= page.grant_expires:
                    page.reserved = 0
                    page.token = None
                    page.count = 0
                    page.retry_after = now + 2
            page = self.page_demands.get(user)
            if count == 0:
                if page and page.group == group:
                    del self.page_demands[user]
                return {"count": 0}
            if page and page.group != group:
                raise HttpError(429, "別のタブでページを翻訳しています", "page_in_use")
            if page is None:
                if len(self.page_demands) >= self.max_queue:
                    raise HttpError(503, "翻訳の待ち行列が一杯です", "busy")
                page = self.page_demands[user] = PageDemand(group, now + 15)
            page.expires = now + 15
            page.count = max(0, count - page.reserved)
            ready = sum(
                self.available(worker, slot)
                for slot, (worker, _) in self.hub.ready.items()
                if worker["id"] not in self.hub.revoked_workers
                and worker["owner"] not in self.hub.revoked_owners
            )
            waiting = Counter(job.user for job in self.waiting)
            reserved = sum(entry.reserved for entry in self.page_demands.values())
            buffer = min(8, len(self.running) // 4)
            # 満杯の待ち行列にも、新しく待ち始めた利用者の1件を置ける余地を残す。
            if self.running and not self.pages[user] and not waiting[user] and not page.reserved:
                buffer += 1
            capacity = (
                min(
                    ready + buffer,
                    self.max_queue,
                    max(0, config.MAX_OPEN_REQUESTS - len(self.running) - 2),
                )
                - len(self.waiting)
                - reserved
            )
            candidates = {
                owner: entry
                for owner, entry in self.page_demands.items()
                if entry.count and entry.token is None and now >= entry.retry_after
            }
            for _ in range(capacity):
                if not candidates:
                    break
                owner = min(
                    candidates,
                    key=lambda owner: (
                        self.pages[owner] + waiting[owner] + candidates[owner].reserved
                    ),
                )
                entry = candidates[owner]
                entry.reserved += 1
                entry.count -= 1
                entry.grant_expires = now + 5
                if not entry.count:
                    del candidates[owner]
            if page.reserved and page.token is None:
                page.token = secrets.token_urlsafe(24)
                return {"count": page.reserved, "token": page.token}
            return {"count": 0}

    def submit_page(self, user, purpose, group, token):
        with self.condition:
            page = self.page_demands.get(user)
            if (
                page is None
                or page.group != group
                or page.token != token
                or not page.reserved
                or time.monotonic() >= page.grant_expires
            ):
                raise HttpError(429, "ページの送信枠を取り直してください", "page_slot")
            page.reserved -= 1
            if not page.reserved:
                page.token = None
            job = self.submit(user, purpose, adaptive=True)
            if job is None:
                raise HttpError(429, "ページの送信枠を取り直してください", "page_slot")
            return job

    def available(self, worker, slot=None):
        checks = self.hub.checks
        with checks.lock:
            return (
                worker["expires"] > time.time()
                and worker["id"] not in checks.busy_workers
                and (slot or worker["id"]) not in self.held
                and not checks.needs_canary(worker)
            )

    def expire_assignment_minutes(self, minute):
        for bucket in list(self.assignment_minutes):
            if bucket <= minute - 10:
                del self.assignment_minutes[bucket]

    def spread(self, job, candidates, online, now, previous_workers=()):
        minute = int(now // 60)
        self.expire_assignment_minutes(minute)
        assignments = Counter()
        for counts in self.assignment_minutes.values():
            assignments.update(counts)
        parents = {}

        def root(key):
            while key in parents:
                parent = parents[key]
                if parent in parents:
                    parents[key] = parents[parent]
                key = parents.get(key, parent)
            return key

        def connect(owner, network):
            if network:
                left = root(("owner", owner))
                right = root(("network", network))
                if left != right:
                    parents[right] = left

        for owner, network in assignments:
            connect(owner, network)
        for owner, network in online:
            connect(owner, network)

        def owner_group(owner):
            return root(("owner", owner))

        owners = {owner_group(owner) for owner, _ in online}
        count = len(owners)
        limit = max(self.owner_share, min(1, 1.5 / max(1, count)))
        maximum = math.ceil((assignments.total() + 1) * limit)
        counts = Counter()
        for (owner, _), amount in assignments.items():
            counts[owner_group(owner)] += amount
        excluded = {owner_group(worker["owner"]) for worker in previous_workers}
        candidates = [
            item
            for item in candidates
            if owner_group(item[1]["owner"]) not in excluded
            and counts[owner_group(item[1]["owner"])] < maximum
        ]
        if not candidates:
            return None

        recent = self.user_history.setdefault(job.user, deque(maxlen=self.window))
        while recent and recent[0][0] <= now - 600:
            recent.popleft()
        avoid = {owner_group(recent[-1][2])} if recent else set()
        if job.group is not None:
            avoid.update(owner_group(owner) for _, group, owner in recent if group == job.group)
        preferred = [item for item in candidates if owner_group(item[1]["owner"]) not in avoid]
        selected = secrets.choice(preferred or candidates)
        _, worker, network = selected
        owner = worker["owner"]
        self.assignment_minutes.setdefault(minute, Counter())[owner, network] += 1
        recent.append((now, job.group, owner))
        self.degraded |= count < 5
        return selected

    def choose(self, job, candidates, assigned):
        # WorkerHub が condition を保持し、この選択と端末の確保を一緒に行う。
        candidates = [item for item in candidates if self.available(item[1], item[0])]
        if not candidates:
            return None
        now = time.monotonic()
        ready = [
            (worker["owner"], network)
            for slot, (worker, network) in self.hub.ready.items()
            if self.available(worker, slot)
        ]
        self.total_slots = len(ready) + len(self.running)
        first = job not in self.running
        if first and self._next(now) is not job:
            return None
        online = ready + [
            (assignment["owner"], assignment["network"])
            for assignment in self.hub.assignments.values()
            if assignment["user_job"]
        ]
        selected = self.spread(job, candidates, online, now, assigned)
        if selected is None:
            return None
        wid, worker, network = selected
        if first:
            self._begin(job, now)
            self.running.add(job)
            stats = self.stats.setdefault((job.tier, job.purpose), Counter())
            stats["assigned"] += 1
            stats["wait_ms"] += int((now - job.created) * 1000)
        self.held[wid] = job
        assigned.append({**worker, "network": network})
        return selected

    def translate(self, job, req, events, cancel, assigned):
        try:
            self.hub.execute_probe(
                req,
                events,
                cancel,
                timeout=self.timeout,
                wait_started=job.created,
                select_worker=lambda candidates: self.choose(job, candidates, assigned),
                on_failure=self.note_worker_failure,
            )
        except Exception as error:
            log.error("volunteer worker failed: %s", type(error).__name__)
            events.put(("worker_failed", "翻訳ワーカーに接続できません"))
        finally:
            with self.condition:
                if job in self.running:
                    self.running.remove(job)
                    self._end(job)
                elif job in self.waiting:
                    self._remove(job)
            release_active(job.user, job.purpose, job.adaptive)

    def note_worker_failure(self, worker, reason):
        try:
            current = self.hub.registry.info(worker["id"])
            if current["owner_generation"] == worker["owner_generation"]:
                self.hub.checks.health.record(current, timed_out=reason == "timeout", canary=False)
        except (HttpError, sqlite3.Error):
            pass

    def after_delivery(self, worker, req, translated, job):
        try:
            self.hub.registry.record_contribution(worker, job, req["text"], translated)
        except sqlite3.Error as error:
            log.error("volunteer contribution failed: %s", type(error).__name__)
        try:
            self.hub.checks.after_delivery(worker, req, translated, user=job.user)
        except Exception as error:
            log.error("volunteer delivery check failed: %s", type(error).__name__)

    def record_finish(self, job, finish):
        with self.condition:
            self.held = {wid: entry for wid, entry in self.held.items() if entry is not job}
            stats = self.stats.setdefault((job.tier, job.purpose), Counter())
            stats["count"] += 1
            stats["errors"] += int(finish not in ("stop", "length", "canceled"))
            stats["canceled"] += int(finish == "canceled")
            self.condition.notify_all()

    def report_loop(self):
        while not self.closed.wait(60):
            registry = self.hub.registry
            try:
                with registry.lock:
                    registry.maintain_contribution(contribution_date())
            except sqlite3.Error as error:
                log.error("volunteer contribution maintenance failed: %s", type(error).__name__)
            self.report()

    def report(self):
        with self.condition:
            now = time.monotonic()
            self.expire_assignment_minutes(int(now // 60))
            for user, recent in list(self.user_history.items()):
                while recent and recent[0][0] <= now - 600:
                    recent.popleft()
                if not recent:
                    del self.user_history[user]
            stats, self.stats = self.stats, {}
            degraded, self.degraded = self.degraded, False
        for (tier, purpose), counts in sorted(stats.items()):
            log.info(
                "volunteer tier=%s purpose=%s count=%d assigned=%d wait_ms_sum=%d errors=%d canceled=%d spread=%s",
                tier,
                purpose,
                counts["count"],
                counts["assigned"],
                counts["wait_ms"],
                counts["errors"],
                counts["canceled"],
                "degraded" if degraded else "normal",
            )

    def close(self):
        self.closed.set()
        self.reporter.join()
        self.report()
        with self.condition:
            self.assignment_minutes.clear()
            self.user_history.clear()
