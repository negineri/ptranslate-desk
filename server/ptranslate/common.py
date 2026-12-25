"""どのモジュールからも使う小さな部品。"""

from __future__ import annotations

import logging
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone

log = logging.getLogger("translator")


class HttpError(Exception):
    def __init__(self, status: int, message: str, code=None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.code = code


class WindowCounter:
    """時間窓の集計だけをメモリに保持。満杯時に生きた制限を消さない。"""

    def __init__(self, seconds, capacity=10000):
        self.seconds = seconds
        self.capacity = capacity
        self.entries = {}
        self.lock = threading.Lock()

    def charge(self, key, amount, limit):
        now = time.monotonic()
        with self.lock:
            for old in list(self.entries):
                buckets, total = self.entries[old]
                while buckets and buckets[0][0] <= now - self.seconds:
                    total -= buckets.popleft()[1]
                if buckets:
                    self.entries[old] = (buckets, total)
                else:
                    del self.entries[old]
            buckets, total = self.entries.get(key, (deque(), 0))
            if total + amount > limit:
                raise HttpError(429, "利用の上限に達しました。しばらくしてから送ってください")
            if key not in self.entries and len(self.entries) >= self.capacity:
                raise HttpError(503, "利用が集中しています", "busy")
            # 秒単位でまとめ、期限は最後の要求に合わせる（最大1秒保守的）。
            if buckets and int(buckets[-1][0]) == int(now):
                _, count = buckets.pop()
                buckets.append((now, count + amount))
            else:
                buckets.append((now, amount))
            self.entries[key] = (buckets, total + amount)


def contribution_date(offset=0):
    return datetime.fromtimestamp(time.time(), timezone.utc).date() + timedelta(days=offset)
