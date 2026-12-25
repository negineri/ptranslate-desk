"""ワーカーの品質検査。確認用ジョブ、抜き取り検査、隔離の判断。"""

from __future__ import annotations

import hashlib
import json
import os
import queue
import secrets
import sqlite3
import stat
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

from . import config, upstream
from .common import HttpError, WindowCounter, log
from .pool import DirectPool
from .prompt import build_prompt, max_tokens, parse_request
from .quality import canary_length, canary_verdict, matches_target_script, translation_links
from .upstream import UpstreamCancellation


class WorkerHealth:
    """成績は数と時刻だけ。内容や基準の訳を保持しない。"""

    def __init__(self, registry, probation_jobs=20, min_score=0.93):
        if probation_jobs <= 0:
            raise ValueError("TR_PROBATION_JOBS は正の整数にしてください")
        if not 0 < min_score <= 1:
            raise ValueError("TR_CANARY_MIN_SCORE は0より大きく1以下にしてください")
        self.registry, self.probation_jobs = registry, probation_jobs
        self.min_score = min_score
        self.lock = threading.RLock()
        self.workers = {}
        self.owners = {}
        self.qualified = set()

    def invalidate(self, worker_id=None, owner=None):
        with self.lock:
            if worker_id is not None:
                self.qualified.discard(worker_id)
            if owner is not None:
                self.qualified.difference_update(
                    wid for wid, stats in self.workers.items() if stats["owner"] == owner
                )

    def eligible(self, worker):
        with self.lock:
            return (
                worker["id"] in self.qualified
                and self.workers.get(worker["id"], {}).get("generation", 0)
                == worker.get("owner_generation", 0)
                and worker["state"] == "probation"
                and not worker.get("owner_quarantined", False)
            )

    def record(self, worker, passed=None, timed_out=False, canary=True, score=None):
        """score は確認用ジョブの類似度。省略した合格は 1.0 と数える。"""
        wid, owner = worker["id"], worker["owner"]
        with self.lock:
            stats = self.workers.setdefault(
                wid,
                {
                    "owner": owner,
                    "passed": 0,
                    "failed": 0,
                    "errors": 0,
                    "timeouts": 0,
                    "streak": 0,
                    "recent": deque(maxlen=20),
                    "scores": deque(maxlen=self.probation_jobs),
                },
            )
            generation = worker.get("owner_generation", 0)
            if generation < max(
                stats.get("generation", 0), self.owners.get(owner, {}).get("generation", 0)
            ):
                return
            if stats.get("generation", 0) != generation:
                stats["streak"] = 0
                stats["recent"].clear()
                stats["scores"].clear()
                self.qualified.discard(wid)
            stats["generation"] = generation
            if owner in self.owners and self.owners[owner].get("generation", 0) != generation:
                self.owners.pop(owner)
            owner_stats = self.owners.setdefault(
                owner,
                {"passed": 0, "failed": 0, "errors": 0, "timeouts": 0, "failures": deque(maxlen=3)},
            )
            owner_stats["generation"] = generation
            if passed is True and canary:
                stats["scores"].append(1.0 if score is None else score)
                # 直近の平均が下限を下れば、1 件ごとの合格でも不合格として扱う。
                if (
                    len(stats["scores"]) >= self.probation_jobs
                    and sum(stats["scores"]) / len(stats["scores"]) < self.min_score
                ):
                    passed = False
            for bucket in (stats, owner_stats):
                bucket[
                    "passed" if passed is True else "failed" if passed is False else "errors"
                ] += 1
                bucket["timeouts"] += int(timed_out)
            stats["recent"].append(passed is None)
            if passed is not True:
                stats["streak"] = 0
            elif canary:
                stats["streak"] += 1
            if passed is False:
                stats["scores"].clear()
                now = time.monotonic()
                failures = owner_stats["failures"]
                while failures and failures[0] <= now - 86400:
                    failures.popleft()
                failures.append(now)
                self.qualified.discard(wid)
                owner_since = None
                if len(failures) >= 3:
                    first_failure = time.time() - (now - failures[0])
                    owner_since = (
                        datetime.fromtimestamp(first_failure, timezone.utc).date().isoformat()
                    )
                    self.qualified.difference_update(
                        worker_id
                        for worker_id, record in self.workers.items()
                        if record["owner"] == owner
                    )
                self.registry.quality_failure(worker, owner_since)
            elif (
                passed is None
                and len(stats["recent"]) >= 10
                and sum(stats["recent"]) / len(stats["recent"]) >= 0.5
            ):
                self.qualified.discard(wid)
                self.registry.set_state(wid, "quarantine", generation)
            elif (
                passed is True
                and canary
                and stats["streak"] >= self.probation_jobs
                and not worker.get("owner_quarantined", False)
            ):
                if self.registry.set_state(wid, "probation", generation):
                    self.qualified.add(wid)
                else:
                    self.qualified.discard(wid)

    def release_owner(self, owner):
        self.registry.release_owner(owner)
        with self.lock:
            self.owners.pop(owner, None)
            for wid, stats in self.workers.items():
                if stats["owner"] == owner:
                    stats["streak"] = 0
                    stats["recent"].clear()
                    stats["scores"].clear()
                    self.qualified.discard(wid)


class CanaryChecks:
    """検証用エンジンの枠まで並列に照合し、内容はメモリだけに置く。"""

    @staticmethod
    def file_signature(metadata):
        return (
            metadata.st_dev,
            metadata.st_ino,
            metadata.st_mtime_ns,
            metadata.st_ctime_ns,
            metadata.st_size,
        )

    @staticmethod
    def load_samples(canary_file):
        fd = os.open(
            canary_file, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        )
        try:
            metadata = os.fstat(fd)
            if not stat.S_ISREG(metadata.st_mode) or metadata.st_size > 16 * 1024 * 1024:
                raise ValueError("確認用ジョブは16MiB以下の通常ファイルにしてください")
            if os.name != "nt" and (metadata.st_uid != os.getuid() or metadata.st_mode & 0o077):
                raise ValueError("確認用ジョブのファイルを所有者本人の0600にしてください")
            with os.fdopen(fd, "rb") as source:
                fd = None
                try:
                    raw = source.read(16 * 1024 * 1024 + 1)
                    if len(raw) > 16 * 1024 * 1024:
                        raise ValueError("確認用ジョブが大きすぎます")
                    data = json.loads(raw.decode("utf-8"))
                    final = os.fstat(source.fileno())
                    if CanaryChecks.file_signature(metadata) != CanaryChecks.file_signature(final):
                        raise ValueError("確認用ジョブの読み取り中に更新されました")
                except (ValueError, RecursionError):
                    raise ValueError("確認用ジョブのJSONが不正です") from None
        finally:
            if fd is not None:
                os.close(fd)
        if not isinstance(data, list) or not data or len(data) > 10000:
            raise ValueError("確認用ジョブは1〜10000件のJSON配列にしてください")
        samples = []
        seen = set()
        allowed = {"text", "target_lang", "source_lang", "form", "context", "glossary", "history"}
        for body in data:
            if not isinstance(body, dict) or set(body) - allowed:
                raise ValueError("確認用ジョブの項目が不正です")
            try:
                req = parse_request(body)
            except HttpError:
                raise ValueError("確認用ジョブの入力が不正です") from None
            if canary_length(req["text"]) < config.CANARY_MIN_LENGTH:
                continue  # 短い文は正しいワーカーでも類似度が大きく揺れる。
            digest = hashlib.sha256(req["text"].encode()).hexdigest()
            if digest not in seen:
                samples.append((digest, req))
                seen.add(digest)
        if not samples:
            raise ValueError(
                f"確認用ジョブに{config.CANARY_MIN_LENGTH}以上の長さの原文がありません (TR_CANARY_MIN_LENGTH)"
            )
        return samples, CanaryChecks.file_signature(metadata)

    def __init__(self, hub, upstreams, canary_file, probation_jobs=20):
        self.samples, self.signature = self.load_samples(canary_file)
        self.sample_ids = {digest for digest, _ in self.samples}
        self.canary_file = Path(canary_file)
        self.failed_signature = None
        self.lock = threading.RLock()
        self.hub = hub
        self.pool = DirectPool(upstreams)
        self.health = WorkerHealth(hub.registry, probation_jobs, float(config.CANARY_MIN_SCORE))
        self.used = {}
        self.reserved = {}
        self.busy_workers = set()
        self.cancel = UpstreamCancellation()
        self.thread = None
        self.executor = ThreadPoolExecutor(
            max_workers=self.pool.total_slots, thread_name_prefix="canary"
        )
        self.canary_rate = float(config.CANARY_RATE)
        self.audit_rate = float(config.AUDIT_RATE)
        backlog = int(config.AUDIT_BACKLOG)
        if not (0 < self.canary_rate <= 1 and 0 < self.audit_rate <= 1 and backlog > 0):
            raise ValueError("確認用ジョブと抜き取りの率・待ち行列の設定が不正です")
        self.audit_queue = queue.Queue(maxsize=backlog)
        self.suspicious_audits = WindowCounter(3600)
        self.audit_thread = None
        self.due_canaries = {}
        self.reference_timeout = 120
        self.reload_interval = 1
        self.stats_interval = 60

    def start(self):
        thread = threading.Thread(target=self.run, daemon=True)
        thread.start()
        self.thread = thread
        audit_thread = threading.Thread(target=self.run_audits, daemon=True)
        audit_thread.start()
        self.audit_thread = audit_thread

    @staticmethod
    def sampled(rate):
        return secrets.randbits(53) / (1 << 53) < rate

    def after_delivery(self, worker, req, translated, user=None):
        """配信完了後に呼ぶ。検査の完了や待ち行列の空きを待たない。"""
        if self.cancel.is_set() or not self.health.eligible(worker):
            return False
        wid = worker["id"]
        generation = worker["owner_generation"]
        suspicious = False
        if user is not None:
            allowed = "\n".join(
                [req["text"], *(value for pair in req["glossary"] for value in pair)]
            )
            suspicious = (
                len(translated) > max_tokens(req["text"]) * 6
                or not translation_links(translated) <= translation_links(allowed)
                or not matches_target_script(translated, req["target"])
            )
        with self.lock:
            if self.cancel.is_set():
                return False
            if self.sampled(self.canary_rate):
                self.due_canaries[wid] = generation
            if not suspicious and not self.sampled(self.audit_rate):
                return False
            if self.audit_queue.full():
                return False
            if suspicious:
                try:
                    self.suspicious_audits.charge(user, 1, 5)
                except HttpError:
                    return False
            self.audit_queue.put_nowait((wid, generation, req, translated))
            return True

    def run_audits(self):
        while not self.cancel.is_set():
            try:
                item = self.audit_queue.get(timeout=0.1)
            except queue.Empty:
                continue
            try:
                self.audit(*item)
            except (HttpError, OSError, ValueError, sqlite3.Error):
                pass
            except Exception as error:
                log.error("worker audit failed: %s", type(error).__name__)
            finally:
                self.audit_queue.task_done()
                item = None

    def audit(self, wid, generation, req, translated):
        if self.hub.registry.info(wid)["owner_generation"] != generation:
            return
        reference = self.reference(req)
        if reference is None or self.cancel.is_set():
            return
        current = self.hub.registry.info(wid)
        if current["owner_generation"] == generation:
            passed, _ = canary_verdict(req, translated, reference, audit=True)
            self.health.record(current, passed=passed, canary=False)

    def needs_canary(self, worker):
        if not self.health.eligible(worker):
            return True
        return self.due_canaries.get(worker["id"]) == worker["owner_generation"]

    def reload_if_changed(self):
        signature = None
        try:
            signature = self.file_signature(self.canary_file.stat())
            with self.lock:
                if signature == self.signature or signature == self.failed_signature:
                    return False
            samples, loaded_signature = self.load_samples(self.canary_file)
            with self.lock:
                self.samples = samples
                self.sample_ids = {digest for digest, _ in samples}
                self.signature = loaded_signature
                self.failed_signature = None
            return True
        except (OSError, ValueError) as error:
            # 壊れた更新は採用せず、同じ失敗を毎秒ログに出さない。
            failure = signature if signature is not None else ("missing",)
            with self.lock:
                report = failure != self.failed_signature
                self.failed_signature = failure
            if report:
                log.warning("canary reload failed: %s", type(error).__name__)
            return False

    def report_exhaustion(self):
        with self.lock:
            count = sum(self.sample_ids <= digests for digests in self.used.values())
        log.info("canary exhausted_owners=%d", count)
        return count

    def reference(self, req):
        events = queue.Queue()
        cancel = UpstreamCancellation()
        job = self.pool.submit("canary", "interactive")
        index = self.pool.acquire(job, self.cancel)
        if index is None:
            return None

        def translate():
            try:
                upstream.upstream_stream(
                    build_prompt(req),
                    max_tokens(req["text"]),
                    events,
                    cancel,
                    self.pool.urls[index],
                )
            finally:
                self.pool.release(job, index)

        thread = threading.Thread(target=translate, daemon=True)
        try:
            thread.start()
        except Exception:
            self.pool.release(job, index)
            raise
        result, size = [], 0
        deadline = time.monotonic() + self.reference_timeout
        try:
            while not self.cancel.is_set() and time.monotonic() < deadline:
                try:
                    kind, value = events.get(timeout=0.1)
                except queue.Empty:
                    continue
                if kind == "text":
                    size += len(value)
                    if size > max_tokens(req["text"]) * 6:
                        return None
                    result.append(value)
                elif kind == "done":
                    return "".join(result).strip() if value == "stop" and result else None
                else:
                    return None
            return None
        finally:
            cancel.set()
            thread.join(timeout=5.2)

    def run(self):
        next_reload = next_stats = 0
        while not self.cancel.is_set():
            now = time.monotonic()
            if now >= next_reload:
                self.reload_if_changed()
                next_reload = now + self.reload_interval
            if now >= next_stats:
                self.report_exhaustion()
                next_stats = now + self.stats_interval
            with self.hub.condition:
                ready = [worker for worker, _ in self.hub.ready.values()]
            selected = None
            with self.lock:
                if len(self.busy_workers) < self.pool.total_slots:
                    candidates = [
                        worker
                        for worker in ready
                        if worker["id"] not in self.busy_workers
                        and self.needs_canary(worker)
                        and not worker.get("owner_quarantined", False)
                        and self.sample_ids
                        - self.used.get(worker["owner"], set())
                        - self.reserved.get(worker["owner"], set())
                    ]
                    if candidates:
                        worker = secrets.choice(candidates)
                        available = (
                            self.sample_ids
                            - self.used.get(worker["owner"], set())
                            - self.reserved.get(worker["owner"], set())
                        )
                        digest = secrets.choice(tuple(available))
                        req = next(req for key, req in self.samples if key == digest)
                        self.busy_workers.add(worker["id"])
                        self.reserved.setdefault(worker["owner"], set()).add(digest)
                        selected = (worker, digest, req)
            if selected is not None:
                try:
                    self.executor.submit(self.check, *selected)
                except RuntimeError:
                    self.unreserve(selected[0], selected[1])
                    if not self.cancel.is_set():
                        raise
            else:
                with self.hub.condition:
                    self.hub.condition.wait(0.2)

    def unreserve(self, worker, digest):
        with self.lock:
            self.busy_workers.discard(worker["id"])
            reserved = self.reserved.get(worker["owner"], set())
            reserved.discard(digest)
            if not reserved:
                self.reserved.pop(worker["owner"], None)
        with self.hub.condition:
            self.hub.condition.notify_all()

    def check(self, worker, digest, req):
        try:
            worker = self.hub.registry.info(worker["id"])
            with self.hub.condition:
                if worker["id"] in self.hub.ready:
                    _, network = self.hub.ready[worker["id"]]
                    self.hub.ready[worker["id"]] = (worker, network)
            with self.lock:
                if not self.needs_canary(worker) or worker.get("owner_quarantined", False):
                    return
            reference = self.reference(req)
            if reference is None or self.cancel.is_set():
                self.cancel.wait(1)
                return
            with self.lock:
                self.used.setdefault(worker["owner"], set()).add(digest)
            events = queue.Queue()
            outcome = self.hub.execute_probe(
                req, events, self.cancel, timeout=25, target_worker=worker["id"], attempts=1
            )
            if outcome not in ("cancelled", "unavailable"):
                with self.lock:
                    if self.due_canaries.get(worker["id"]) == worker["owner_generation"]:
                        self.due_canaries.pop(worker["id"], None)
            text, finished = [], False
            while not events.empty():
                kind, value = events.get_nowait()
                if kind == "text":
                    text.append(value)
                elif kind == "done":
                    finished = value == "stop"
            if outcome not in ("cancelled", "unavailable") and not self.cancel.is_set():
                current = self.hub.registry.info(worker["id"])
                if current["owner_generation"] != worker["owner_generation"]:
                    return
                verdict, score = (
                    canary_verdict(req, "".join(text), reference) if finished else (None, None)
                )
                self.health.record(
                    current, passed=verdict, timed_out=outcome == "timeout", score=score
                )
        except (HttpError, OSError, ValueError, sqlite3.Error):
            self.cancel.wait(1)
        except Exception as error:
            log.error("canary check failed: %s", type(error).__name__)
            self.cancel.wait(1)
        finally:
            reference = req = text = None
            self.unreserve(worker, digest)

    def close(self):
        self.cancel.set()
        with self.hub.condition:
            self.hub.condition.notify_all()
        if self.thread is not None:
            self.thread.join(timeout=6)
        self.executor.shutdown(wait=True, cancel_futures=True)
        if self.audit_thread is not None:
            self.audit_thread.join()
        with self.lock:
            while not self.audit_queue.empty():
                self.audit_queue.get_nowait()
                self.audit_queue.task_done()
            self.due_canaries.clear()
            self.busy_workers.clear()
            self.reserved.clear()
