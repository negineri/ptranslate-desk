"""ボランティアワーカーの登録と貢献量の記録 (SQLite)。"""

from __future__ import annotations

import hashlib
import os
import re
import secrets
import sqlite3
import stat
import threading
import time
from collections import Counter
from datetime import timedelta
from pathlib import Path

from . import config
from .common import HttpError, contribution_date
from .prompt import estimate_tokens


class WorkerRegistry:
    """ワーカーの資格のハッシュと参加同意だけを保存する。"""

    def __init__(self, path):
        path = Path(path)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if os.name != "nt" and (path.parent.stat().st_mode & 0o077):
            raise ValueError("状態ファイルの親ディレクトリを0700にしてください")
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(path, flags, 0o600)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise ValueError("状態ファイルは通常ファイルにしてください")
            if os.name != "nt" and os.fstat(fd).st_uid != os.getuid():
                raise ValueError("状態ファイルの所有者が違います")
            os.fchmod(fd, 0o600)
        finally:
            os.close(fd)
        self.db = sqlite3.connect(path, check_same_thread=False)
        self.db.execute("PRAGMA secure_delete=ON")
        self.lock = threading.RLock()
        self.revocation_callback = None
        self.contribution_requests = Counter()
        try:
            self.initialize()
        except Exception:
            self.db.close()
            raise

    def initialize(self):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS owners (name TEXT PRIMARY KEY, terms INTEGER, agreed TEXT, revoked INTEGER NOT NULL DEFAULT 0)"
            )
            self.db.execute(
                "CREATE TABLE IF NOT EXISTS workers (id TEXT PRIMARY KEY, owner TEXT NOT NULL, digest TEXT UNIQUE NOT NULL, expires INTEGER NOT NULL, state TEXT NOT NULL)"
            )
            version = self.db.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                if self.db.execute(
                    "SELECT 1 FROM owners UNION ALL SELECT 1 FROM workers LIMIT 1"
                ).fetchone():
                    raise ValueError(
                        "ユーザー名で保存されたワーカー状態です。OIDC sub への移行が必要です"
                    )
                self.db.execute("PRAGMA user_version=1")
            elif version != 1:
                raise ValueError("ワーカー状態の版に対応していません")
            if "quarantined" not in {
                row[1] for row in self.db.execute("PRAGMA table_info(owners)")
            }:
                self.db.execute(
                    "ALTER TABLE owners ADD COLUMN quarantined INTEGER NOT NULL DEFAULT 0"
                )

            if "generation" not in {row[1] for row in self.db.execute("PRAGMA table_info(owners)")}:
                self.db.execute(
                    "ALTER TABLE owners ADD COLUMN generation INTEGER NOT NULL DEFAULT 0"
                )
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS contribution (
                    owner TEXT NOT NULL, period TEXT NOT NULL,
                    jobs INTEGER NOT NULL DEFAULT 0, input INTEGER NOT NULL DEFAULT 0,
                    output INTEGER NOT NULL DEFAULT 0, days INTEGER NOT NULL DEFAULT 0,
                    bad_jobs INTEGER NOT NULL DEFAULT 0, bad_input INTEGER NOT NULL DEFAULT 0,
                    bad_output INTEGER NOT NULL DEFAULT 0, PRIMARY KEY (owner, period))"""
            )
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS contribution_recent (
                    owner TEXT NOT NULL, worker TEXT NOT NULL, day TEXT NOT NULL,
                    jobs INTEGER NOT NULL, input INTEGER NOT NULL, output INTEGER NOT NULL,
                    PRIMARY KEY (owner, worker, day))"""
            )
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS contribution_failures (
                    owner TEXT NOT NULL, worker TEXT NOT NULL, day TEXT NOT NULL,
                    PRIMARY KEY (owner, worker))"""
            )
            self.db.execute(
                """CREATE TABLE IF NOT EXISTS ranking_profiles (
                    owner TEXT PRIMARY KEY, mode TEXT NOT NULL, name TEXT NOT NULL)"""
            )
            today = contribution_date()
            self.compact_contribution(today)
            self.contribution_day = today

    def maintain_contribution(self, day):
        # 呼び出し元はロックを保持する。
        if self.contribution_day != day:
            with self.db:
                self.compact_contribution(day)
            self.contribution_requests.clear()
            self.contribution_day = day

    def compact_contribution(self, today):
        cutoff_month = today.year * 12 + today.month - 1 - 13
        cutoff = f"{cutoff_month // 12:04d}-{cutoff_month % 12 + 1:02d}"
        self.db.execute(
            """INSERT INTO contribution
                SELECT owner, substr(period,1,7), sum(jobs), sum(input), sum(output),
                    sum(jobs>0), sum(bad_jobs), sum(bad_input), sum(bad_output)
                FROM contribution WHERE length(period)=10 AND substr(period,1,7)<?
                GROUP BY owner, substr(period,1,7)
                ON CONFLICT(owner,period) DO UPDATE SET jobs=jobs+excluded.jobs,
                    input=input+excluded.input, output=output+excluded.output,
                    days=days+excluded.days, bad_jobs=bad_jobs+excluded.bad_jobs,
                    bad_input=bad_input+excluded.bad_input, bad_output=bad_output+excluded.bad_output""",
            (cutoff,),
        )
        self.db.execute(
            "DELETE FROM contribution WHERE length(period)=10 AND substr(period,1,7)<?", (cutoff,)
        )
        yesterday = (today - timedelta(days=1)).isoformat()
        self.db.execute("DELETE FROM contribution_recent WHERE day<?", (yesterday,))
        self.db.execute("DELETE FROM contribution_failures WHERE day<?", (yesterday,))

    def record_contribution(self, worker, job, source, translated):
        owner = worker["owner"]
        if job.tier == "anonymous":
            if not job.network or not worker["network"] or job.network == worker["network"]:
                return
            requester = ("anonymous", job.network)
        else:
            if owner == job.user:
                return
            requester = ("registered", job.user)
        count_in, count_out = estimate_tokens(source), estimate_tokens(translated)
        key = (owner, requester)
        with self.lock:
            try:
                current = self.info(worker["id"])
            except HttpError:
                return
            if (
                current["state"] != "probation"
                or current["owner_quarantined"]
                or current["owner_generation"] != worker["owner_generation"]
            ):
                return
            today = contribution_date()
            day = today.isoformat()
            self.maintain_contribution(today)
            if self.contribution_requests[
                key
            ] + count_in + count_out > config.CONTRIBUTION_DAILY_LIMIT or (
                key not in self.contribution_requests and len(self.contribution_requests) >= 100000
            ):
                return
            with self.db:
                self.db.execute(
                    """INSERT INTO contribution(owner,period,jobs,input,output) VALUES(?,?,1,?,?)
                        ON CONFLICT(owner,period) DO UPDATE SET jobs=jobs+1,
                            input=input+excluded.input, output=output+excluded.output""",
                    (owner, day, count_in, count_out),
                )
                self.db.execute(
                    """INSERT INTO contribution_recent VALUES(?,?,?,1,?,?)
                        ON CONFLICT(owner,worker,day) DO UPDATE SET jobs=jobs+1,
                            input=input+excluded.input, output=output+excluded.output""",
                    (owner, worker["id"], day, count_in, count_out),
                )
            self.contribution_requests[key] += count_in + count_out

    def invalidate_contribution(self, owner, since, worker=None):
        since = max(since, contribution_date(-1).isoformat())
        predicate = "owner=? AND day>=?"
        params = (owner, since)
        if worker is not None:
            predicate += " AND worker=?"
            params += (worker,)
        for day, jobs, count_in, count_out in self.db.execute(
            f"""SELECT day,sum(jobs),sum(input),sum(output) FROM contribution_recent
                WHERE {predicate} GROUP BY day""",
            params,
        ):
            self.db.execute(
                """UPDATE contribution SET jobs=jobs-?, input=input-?, output=output-?,
                    bad_jobs=bad_jobs+?, bad_input=bad_input+?, bad_output=bad_output+?
                    WHERE owner=? AND period=?""",
                (jobs, count_in, count_out, jobs, count_in, count_out, owner, day),
            )
        self.db.execute(f"DELETE FROM contribution_recent WHERE {predicate}", params)

    def quality_failure(self, worker, owner_since=None):
        with self.lock, self.db:
            wid, owner = worker["id"], worker["owner"]
            try:
                current = self.info(wid)
            except HttpError:
                return
            if current["owner_generation"] != worker["owner_generation"]:
                return
            previous = self.db.execute(
                "SELECT day FROM contribution_failures WHERE owner=? AND worker=?", (owner, wid)
            ).fetchone()
            today = contribution_date().isoformat()
            self.db.execute(
                """INSERT INTO contribution_failures VALUES(?,?,?)
                    ON CONFLICT(owner,worker) DO UPDATE SET day=excluded.day""",
                (owner, wid, today),
            )
            if owner_since is not None:
                self.db.execute("UPDATE owners SET quarantined=1 WHERE name=?", (owner,))
                self.db.execute(
                    "UPDATE workers SET state='quarantine' WHERE owner=? AND state!='revoked'",
                    (owner,),
                )
                self.invalidate_contribution(owner, owner_since)
            else:
                self.db.execute("UPDATE workers SET state='quarantine' WHERE id=?", (wid,))
                self.invalidate_contribution(
                    owner, previous[0] if previous else contribution_date(-1).isoformat(), wid
                )

    @staticmethod
    def contribution_summary(row):
        return dict(zip(("jobs", "input_tokens", "output_tokens", "days"), row))

    def account(self, owner):
        with self.lock:
            self.check_owner(owner)
            self.maintain_contribution(contribution_date())
            terms = self.db.execute(
                "SELECT terms,agreed FROM owners WHERE name=? AND terms IS NOT NULL", (owner,)
            ).fetchone()
            profile = self.db.execute(
                "SELECT mode,name FROM ranking_profiles WHERE owner=?", (owner,)
            ).fetchone()
            monthly = [
                {"month": row[0], **self.contribution_summary(row[1:])}
                for row in self.db.execute(
                    """SELECT substr(period,1,7), sum(jobs), sum(input), sum(output),
                        sum(CASE WHEN length(period)=10 THEN jobs>0 ELSE days END)
                        FROM contribution WHERE owner=? GROUP BY substr(period,1,7)
                        ORDER BY substr(period,1,7) DESC""",
                    (owner,),
                )
            ]
            total = {
                key: sum(month[key] for month in monthly)
                for key in self.contribution_summary((0, 0, 0, 0))
            }
            return {
                "terms": {"version": terms[0], "agreed": terms[1]} if terms else None,
                "listing": {"mode": profile[0], "name": profile[1]}
                if profile
                else {"mode": "hidden", "name": ""},
                "monthly": monthly,
                "total": total,
            }

    def set_listing(self, owner, mode, name):
        with self.lock, self.db:
            self.check_owner(owner)
            if mode == "hidden":
                self.db.execute("DELETE FROM ranking_profiles WHERE owner=?", (owner,))
            else:
                self.db.execute(
                    """INSERT INTO ranking_profiles VALUES(?,?,?)
                        ON CONFLICT(owner) DO UPDATE SET mode=excluded.mode,name=excluded.name""",
                    (owner, mode, name),
                )

    def ranking(self, period):
        with self.lock:
            self.maintain_contribution(contribution_date())
            return [
                {"name": name, "tokens": tokens, "days": days}
                for name, tokens, days in self.db.execute(
                    """SELECT p.name, sum(c.input+c.output),
                        sum(CASE WHEN length(c.period)=10 THEN c.jobs>0 ELSE c.days END)
                        FROM ranking_profiles p JOIN contribution c ON c.owner=p.owner
                        LEFT JOIN owners o ON o.name=p.owner
                        WHERE coalesce(o.revoked,0)=0 AND (?='all' OR substr(c.period,1,7)=?)
                        GROUP BY p.owner HAVING sum(c.jobs)>0
                        ORDER BY sum(c.input+c.output) DESC, 3 DESC, p.name, p.owner""",
                    (period, period),
                )
            ]

    def delete_account(self, owner):
        with self.lock:
            with self.db:
                workers = self.db.execute(
                    "SELECT id FROM workers WHERE owner=?", (owner,)
                ).fetchall()
                self.db.execute("DELETE FROM workers WHERE owner=?", (owner,))
                self.db.execute("DELETE FROM owners WHERE name=? AND revoked=0", (owner,))
                self.db.execute(
                    "UPDATE owners SET terms=NULL,agreed=NULL,quarantined=0,generation=0 WHERE name=?",
                    (owner,),
                )
                self.db.execute("DELETE FROM contribution WHERE owner=?", (owner,))
                self.db.execute("DELETE FROM contribution_recent WHERE owner=?", (owner,))
                self.db.execute("DELETE FROM contribution_failures WHERE owner=?", (owner,))
                self.db.execute("DELETE FROM ranking_profiles WHERE owner=?", (owner,))
            for key in list(self.contribution_requests):
                recipient, requester = key
                if owner == recipient or requester == ("registered", owner):
                    del self.contribution_requests[key]
        if self.revocation_callback:
            for (worker_id,) in workers:
                self.revocation_callback(worker_id=worker_id)

    @staticmethod
    def worker_expiry(auth_expiry):
        now = int(time.time())
        expiry = now + config.WORKER_TTL
        if auth_expiry is not None:
            expiry = min(expiry, auth_expiry)
        if expiry <= now:
            raise HttpError(403, "提供の認可が期限切れです")
        return expiry, expiry - now

    def register(self, owner, terms, auth_expiry=None):
        if type(terms) is not int or terms != config.WORKER_TERMS_VERSION:
            raise HttpError(400, "参加の規約への同意が必要です")
        with self.lock, self.db:
            self.check_owner(owner)
            expiry, ttl = self.worker_expiry(auth_expiry)
            self.db.execute(
                "DELETE FROM workers WHERE owner=? AND expires<=? AND state!='revoked'",
                (owner, time.time()),
            )
            held = self.db.execute(
                "SELECT quarantined FROM owners WHERE name=?", (owner,)
            ).fetchone()
            worker_id, secret = secrets.token_hex(16), "ptw_" + secrets.token_hex(32)
            self.db.execute(
                "INSERT INTO owners(name, terms, agreed) VALUES(?,?,?) ON CONFLICT(name) DO UPDATE SET terms=excluded.terms, agreed=excluded.agreed",
                (owner, terms, time.strftime("%Y-%m-%d", time.gmtime())),
            )
            self.db.execute(
                "INSERT INTO workers VALUES(?,?,?,?,?)",
                (
                    worker_id,
                    owner,
                    hashlib.sha256(secret.encode()).hexdigest(),
                    expiry,
                    "quarantine" if held and held[0] else "probation",
                ),
            )
            return {"worker_id": worker_id, "secret": secret, "expires_in": ttl}

    def check_owner(self, owner):
        row = self.db.execute("SELECT revoked FROM owners WHERE name=?", (owner,)).fetchone()
        if row and row[0]:
            raise HttpError(403, "この所有者は失効しています")

    def authenticate(self, secret):
        if not re.fullmatch(r"ptw_[0-9a-f]{64}", secret):
            raise HttpError(401, "ワーカーの資格が無効です")
        with self.lock:
            row = self.db.execute(
                "SELECT w.id,w.owner,w.expires,w.state,o.quarantined,o.revoked,o.generation FROM workers w JOIN owners o ON w.owner=o.name WHERE w.digest=?",
                (hashlib.sha256(secret.encode()).hexdigest(),),
            ).fetchone()
            if not row or row[2] <= time.time() or row[3] == "revoked" or row[5]:
                raise HttpError(401, "ワーカーの資格が無効です")
            return {
                "id": row[0],
                "owner": row[1],
                "expires": row[2],
                "state": row[3],
                "owner_quarantined": bool(row[4]),
                "owner_generation": row[6],
            }

    def info(self, worker_id):
        with self.lock:
            row = self.db.execute(
                "SELECT w.id,w.owner,w.expires,w.state,o.quarantined,o.revoked,o.generation FROM workers w JOIN owners o ON w.owner=o.name WHERE w.id=?",
                (worker_id,),
            ).fetchone()
            if not row or row[2] <= time.time() or row[3] == "revoked" or row[5]:
                raise HttpError(401, "ワーカーの資格が無効です")
            return {
                "id": row[0],
                "owner": row[1],
                "expires": row[2],
                "state": row[3],
                "owner_quarantined": bool(row[4]),
                "owner_generation": row[6],
            }

    def quarantine_owner(self, owner, generation=None):
        with self.lock, self.db:
            changed = self.db.execute(
                "UPDATE owners SET quarantined=1 WHERE name=? AND revoked=0 AND (? IS NULL OR generation=?)",
                (owner, generation, generation),
            ).rowcount
            if changed:
                self.db.execute(
                    "UPDATE workers SET state='quarantine' WHERE owner=? AND state!='revoked'",
                    (owner,),
                )

    def release_owner(self, owner):
        with self.lock, self.db:
            self.check_owner(owner)
            self.db.execute(
                "UPDATE owners SET quarantined=0,generation=generation+1 WHERE name=? AND revoked=0",
                (owner,),
            )
            self.db.execute(
                "UPDATE workers SET state='probation' WHERE owner=? AND state='quarantine'",
                (owner,),
            )

    def owned(self, owner, worker_id):
        self.check_owner(owner)
        row = self.db.execute(
            "SELECT state FROM workers WHERE id=? AND owner=?", (worker_id, owner)
        ).fetchone()
        if not row:
            raise HttpError(404, "ワーカーが見つかりません")
        return row[0]

    def renew(self, owner, worker_id, auth_expiry=None):
        with self.lock, self.db:
            if self.owned(owner, worker_id) == "revoked":
                raise HttpError(403, "このワーカーは失効しています")
            expiry, ttl = self.worker_expiry(auth_expiry)
            self.db.execute(
                "UPDATE workers SET expires=? WHERE id=?",
                (expiry, worker_id),
            )
        return {"expires_in": ttl}

    def mine(self, owner):
        with self.lock:
            self.check_owner(owner)
            return [
                {"worker_id": row[0], "state": row[1], "expires_at": row[2]}
                for row in self.db.execute(
                    "SELECT id,state,expires FROM workers WHERE owner=? AND expires>? ORDER BY id",
                    (owner, time.time()),
                )
            ]

    def delete(self, owner, worker_id):
        with self.lock, self.db:
            self.owned(owner, worker_id)
            self.db.execute("DELETE FROM workers WHERE id=?", (worker_id,))
        if self.revocation_callback:
            self.revocation_callback(worker_id=worker_id)

    def set_state(self, worker_id, state, generation=None):
        if state not in ("probation", "quarantine", "revoked"):
            raise ValueError("ワーカーの状態が不正です")
        with self.lock, self.db:
            changed = (
                self.db.execute(
                    "UPDATE workers SET state=? WHERE id=? AND (state!='revoked' OR ?='revoked') AND (?!='probation' OR EXISTS (SELECT 1 FROM owners o WHERE o.name=workers.owner AND o.revoked=0 AND o.quarantined=0)) AND (? IS NULL OR EXISTS (SELECT 1 FROM owners o WHERE o.name=workers.owner AND o.generation=?))",
                    (state, worker_id, state, state, generation, generation),
                ).rowcount
                > 0
            )
        # DBのロックを解放してからHubへ通知し、ロックの順序を逆転させない。
        if state == "revoked" and self.revocation_callback:
            self.revocation_callback(worker_id=worker_id)
        return changed

    def revoke_owner(self, owner):
        with self.lock, self.db:
            self.db.execute(
                "INSERT INTO owners(name,revoked) VALUES(?,1) ON CONFLICT(name) DO UPDATE SET terms=NULL,agreed=NULL,revoked=1",
                (owner,),
            )
            self.db.execute("DELETE FROM workers WHERE owner=?", (owner,))
        if self.revocation_callback:
            self.revocation_callback(owner=owner)

    def close(self):
        with self.lock:
            self.db.close()
