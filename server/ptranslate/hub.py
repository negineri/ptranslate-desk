"""ワーカーへの仕事の受け渡しと、結果の受け取り。"""

from __future__ import annotations

import queue
import re
import secrets
import threading
import time
from dataclasses import dataclass

from . import config
from .common import HttpError
from .prompt import RESERVED, max_tokens, parse_request


def worker_input(req):
    return {
        "text": req["text"],
        "target_lang": req["target"],
        "source_lang": req["source"],
        "form": req["form"],
        "context": req["context"],
        "glossary": [{"source": source, "target": target} for source, target in req["glossary"]],
        "history": [{"source": source, "target": target} for source, target in req["history"]],
    }


@dataclass(frozen=True)
class IdlePoll:
    quarantined: bool


class WorkerHub:
    """通信プロトコルの土台。利用者のジョブとの接続は検査の実装後に行う。"""

    def __init__(self, registry, model, minimum_version="0.0.0"):
        if not re.fullmatch(r"[0-9a-f]{64}", model):
            raise ValueError("TR_WORKER_MODEL_SHA256 にモデルのSHA-256を指定してください")
        try:
            self.minimum_version = self.version(minimum_version or "0.0.0")
        except HttpError:
            raise ValueError("TR_MIN_AGENT_VERSION は数値3つの版にしてください")
        self.registry, self.model = registry, model
        self.condition = threading.Condition()
        self.polling = set()
        self.ready = {}
        self.deliveries = {}
        self.assignments = {}
        self.poll_seconds, self.first_seconds, self.deadline_seconds = 25, 20, 120
        self.closed = False
        self.checks = None
        self.revoked_workers = set()
        self.revoked_owners = set()
        self.registry.revocation_callback = self.notify_revoked

    def notify_revoked(self, worker_id=None, owner=None):
        with self.condition:
            if worker_id is not None:
                self.revoked_workers.add(worker_id)
            if owner is not None:
                self.revoked_owners.add(owner)
            if self.checks is not None:
                self.checks.health.invalidate(worker_id, owner)
            for wid, (worker, _) in list(self.ready.items()):
                if worker["id"] in self.revoked_workers or worker["owner"] in self.revoked_owners:
                    del self.ready[wid]
            for aid, assignment in list(self.assignments.items()):
                if (
                    assignment["worker"] in self.revoked_workers
                    or assignment["owner"] in self.revoked_owners
                ):
                    self._fail(aid)
            self.condition.notify_all()

    @staticmethod
    def version(value):
        if not isinstance(value, str) or not re.fullmatch(
            r"[0-9]{1,9}\.[0-9]{1,9}\.[0-9]{1,9}", value
        ):
            raise HttpError(400, "エージェントの版が不正です")
        return tuple(map(int, value.split(".")))

    def valid(self, secret):
        return self.registry.authenticate(secret)

    def poll(self, secret, body, network, disconnected):
        if (
            set(body) - {"agent_version", "model", "slot"}
            or not {"agent_version", "model"} <= body.keys()
        ):
            raise HttpError(400, "ポーリングの項目が不正です")
        if (
            self.version(body["agent_version"]) < self.minimum_version
            or body["model"] != self.model
        ):
            raise HttpError(403, "エージェントの版かモデルが対応していません")
        worker = self.valid(secret)
        slot = body.get("slot", 0)
        if type(slot) is not int or not 0 <= slot < config.WORKER_MAX_SLOTS:
            raise HttpError(400, "ワーカーの枠番号が不正です")
        worker_id = worker["id"]
        wid = worker_id if slot == 0 else f"{worker_id}:{slot}"
        with self.condition:
            if wid in self.polling or any(a["slot"] == wid for a in self.assignments.values()):
                raise HttpError(409, "このワーカーの枠は既に処理中です")
            self.polling.add(wid)
            self.ready[wid] = (worker, network)
            self.condition.notify_all()
        deadline = time.monotonic() + self.poll_seconds
        next_validation = time.monotonic() + 5
        validated_delivery = None
        try:
            while True:
                with self.condition:
                    if (
                        worker["id"] in self.revoked_workers
                        or worker["owner"] in self.revoked_owners
                    ):
                        raise HttpError(401, "ワーカーの資格が無効です")
                    now = time.monotonic()
                    if self.closed or disconnected():
                        return None
                    if now >= deadline:
                        return IdlePoll(
                            worker["state"] == "quarantine" or worker["owner_quarantined"]
                        )
                    if now < next_validation and time.time() < worker["expires"]:
                        delivery = self.deliveries.get(wid)
                        if delivery is None:
                            self.condition.wait(min(0.1, next_validation - now, deadline - now))
                            continue
                        aid = delivery["assignment_id"]
                        assignment = self.assignments.get(aid)
                        if assignment is None:
                            return None
                        if not assignment["user_job"]:
                            return self.deliveries.pop(wid)
                        if validated_delivery == aid:
                            if self.checks.health.eligible(worker):
                                return self.deliveries.pop(wid)
                            self._fail(aid)
                            return None
                        validated_delivery = aid
                # SQLiteへはHubのロックを持たずに問い合わせる。
                # 期限前の更新も取り込むため、資格の期限に達した場合も再確認する。
                worker = self.valid(secret)
                with self.condition:
                    if wid in self.ready:
                        self.ready[wid] = (worker, network)
                next_validation = time.monotonic() + 5
        finally:
            with self.condition:
                self.polling.discard(wid)
                self.ready.pop(wid, None)
                delivery = self.deliveries.pop(wid, None)
                if delivery:
                    self._fail(delivery["assignment_id"])
                self.condition.notify_all()

    def _live(self, assignment):
        now = time.monotonic()
        return (
            not self.closed
            and now < assignment["deadline"]
            and now - assignment["last"] < self.first_seconds
        )

    def _fail(self, assignment_id, reason="worker_failed"):
        assignment = self.assignments.pop(assignment_id, None)
        if assignment:
            assignment["failure"] = reason
            assignment["events"].put(("error", "worker_failed"))
            self.condition.notify_all()

    def execute_probe(
        self,
        req,
        events,
        cancel,
        timeout=120,
        target_worker=None,
        attempts=2,
        select_worker=None,
        wait_started=None,
        on_failure=None,
    ):
        """確認用ジョブと利用者ジョブで同じ割り当て形式を使う。"""
        req = parse_request(worker_input(req))
        excluded = set()
        excluded_networks = set()
        for attempt in range(attempts):
            started = (
                wait_started if attempt == 0 and wait_started is not None else time.monotonic()
            )
            assignment_id = None
            with self.condition:
                while (
                    not cancel.is_set() and not self.closed and time.monotonic() - started < timeout
                ):
                    candidates = [
                        (wid, worker, network)
                        for wid, (worker, network) in self.ready.items()
                        if worker["owner"] not in excluded
                        and worker["id"] not in self.revoked_workers
                        and worker["owner"] not in self.revoked_owners
                        and (target_worker is None or worker["id"] == target_worker)
                        and (not network or network not in excluded_networks)
                    ]
                    selected = (
                        select_worker(candidates)
                        if select_worker
                        else (secrets.choice(candidates) if candidates else None)
                    )
                    if selected:
                        wid, worker, network = selected
                        excluded.add(worker["owner"])
                        # 同じネットワークの別所有者も再割り当て先から除く。
                        if network:
                            excluded_networks.add(network)
                        self.ready.pop(wid)
                        assignment_id = secrets.token_hex(16)
                        now = time.monotonic()
                        self.assignments[assignment_id] = {
                            "worker": worker["id"],
                            "slot": wid,
                            "user_job": select_worker is not None,
                            "deadline": now + self.deadline_seconds,
                            "last": now,
                            "seq": 0,
                            "chars": 0,
                            "tail": "",
                            "limit": max_tokens(req["text"]) * 6,
                            "events": queue.Queue(),
                            "owner": worker["owner"],
                            "network": network,
                        }
                        assigned = self.assignments[assignment_id]
                        self.deliveries[wid] = {
                            "assignment_id": assignment_id,
                            "deadline_seconds": self.deadline_seconds,
                            "input": worker_input(req),
                        }
                        self.condition.notify_all()
                        break
                    self.condition.wait(0.1)
            if not assignment_id:
                if not cancel.is_set():
                    kind = "queue_timeout" if select_worker and attempt == 0 else "worker_failed"
                    events.put((kind, "翻訳ワーカーに接続できません"))
                return "cancelled" if cancel.is_set() else "unavailable"
            sent = False
            try:
                while not cancel.is_set():
                    with self.condition:
                        assignment = self.assignments.get(assignment_id)
                        if not assignment:
                            break
                        if not self._live(assignment):
                            self._fail(assignment_id, "timeout")
                            break
                        result_queue = assignment["events"]
                    try:
                        kind, value = result_queue.get(timeout=0.1)
                    except queue.Empty:
                        continue
                    if cancel.is_set():
                        return "cancelled"
                    if kind == "error":
                        break
                    if kind == "text":
                        sent = True
                    events.put((kind, value))
                    if kind == "done":
                        return "success"
            finally:
                with self.condition:
                    self.assignments.pop(assignment_id, None)
                    delivery = self.deliveries.get(wid)
                    if delivery and delivery["assignment_id"] == assignment_id:
                        self.deliveries.pop(wid)
                    self.condition.notify_all()
            if cancel.is_set():
                return "cancelled"
            if on_failure is not None:
                on_failure(worker, assigned.get("failure", "worker_failed"))
            if sent or attempt == attempts - 1:
                events.put(("worker_failed", "翻訳ワーカーとの接続が途中で切れました"))
                return assigned.get("failure", "worker_failed")

    def result(self, secret, body):
        worker = self.valid(secret)
        aid = body.get("assignment_id")
        if not isinstance(aid, str):
            raise HttpError(400, "割り当てが不正です")
        with self.condition:
            assignment = self.assignments.get(aid)
            if not assignment or assignment["worker"] != worker["id"]:
                return {"stop": True}
            if assignment.get("finished"):
                return {"stop": True}
            if not self._live(assignment):
                self._fail(aid, "timeout")
                return {"stop": True}
            seq = body.get("seq")
            if type(seq) is not int or seq < 0:
                self._fail(aid)
                raise HttpError(400, "連番が不正です")
            if seq < assignment["seq"]:
                return {"stop": False}
            if seq != assignment["seq"] or set(body) - {
                "assignment_id",
                "seq",
                "text",
                "done",
                "finish",
                "error",
            }:
                self._fail(aid)
                raise HttpError(400, "結果の項目か連番が不正です")
            text = body.get("text", "")
            done = body.get("done", False)
            if (
                not isinstance(text, str)
                or type(done) is not bool
                or RESERVED in assignment["tail"] + text
                or any(0xD800 <= ord(c) <= 0xDFFF for c in text)
                or assignment["chars"] + len(text) > assignment["limit"]
                or (done and body.get("finish") not in ("stop", "length"))
                or ("error" in body and (body["error"] != "engine" or done or text))
            ):
                self._fail(aid)
                raise HttpError(400, "結果の形式が不正です")
            assignment["seq"] += 1
            assignment["last"] = time.monotonic()
            assignment["chars"] += len(text)
            text = "".join(
                c
                for c in text
                if (c in "\n\t" or ord(c) >= 32)
                and not 127 <= ord(c) <= 159
                and not 0x202A <= ord(c) <= 0x202E
                and not 0x2066 <= ord(c) <= 0x2069
            )
            if RESERVED in assignment["tail"] + text:
                self._fail(aid)
                raise HttpError(400, "結果の形式が不正です")
            assignment["tail"] = (assignment["tail"] + text)[-len(RESERVED) :]
            if text:
                assignment["events"].put(("text", text))
            if done:
                assignment["finished"] = True
                assignment["events"].put(("done", body["finish"]))
            elif "error" in body:
                self._fail(aid)
            return {"stop": False}

    def ping(self, secret, body):
        worker = self.valid(secret)
        if (
            set(body) != {"active"}
            or not isinstance(body["active"], list)
            or len(body["active"]) > 1
            or any(not isinstance(a, str) or len(a) != 32 for a in body["active"])
        ):
            raise HttpError(400, "実行中の割り当てが不正です")
        with self.condition:
            stop = []
            for aid in body["active"]:
                assignment = self.assignments.get(aid)
                if (
                    not assignment
                    or assignment["worker"] != worker["id"]
                    or not self._live(assignment)
                ):
                    stop.append(aid)
                    if assignment and assignment["worker"] == worker["id"]:
                        self._fail(aid, "timeout")
            return {"stop": stop}

    def close(self):
        if self.checks is not None:
            self.checks.close()
        with self.condition:
            self.closed = True
            for aid in list(self.assignments):
                self._fail(aid)
            self.condition.notify_all()
        self.registry.close()
