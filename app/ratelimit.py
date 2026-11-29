"""进程内滑动窗口限速。

服务端按设计只跑单个 Uvicorn worker（见 README），限速状态留在进程内存里即可，
和号池限速、实时队列是同一个前提。
"""

from __future__ import annotations

import threading
import time
from collections import deque
from collections.abc import Callable


class SlidingWindowLimiter:
    """每个 key 在 ``window_seconds`` 内最多 ``limit`` 次。

    被拒的那次不计入窗口：正常用户等窗口滑过去就能继续，不会因为
    反复点按钮把自己越锁越久。key 数量有上限，扫描式请求撑不爆内存。
    """

    def __init__(
        self,
        limit: int,
        window_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_keys: int = 10_000,
    ) -> None:
        self.limit = max(1, int(limit))
        self.window = float(window_seconds)
        self.clock = clock
        self.max_keys = max(1, int(max_keys))
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> float | None:
        """记一次。超限时返回还需等待的秒数（不记这一次）；未超限返回 None。"""
        now = self.clock()
        with self._lock:
            recent = self._hits.get(key)
            if recent is None:
                if len(self._hits) >= self.max_keys:
                    self._prune(now)
                recent = self._hits[key] = deque()
            while recent and recent[0] <= now - self.window:
                recent.popleft()
            if len(recent) >= self.limit:
                return max(1.0, self.window - (now - recent[0]))
            recent.append(now)
            return None

    def _prune(self, now: float) -> None:
        cutoff = now - self.window
        for key in [k for k, hits in self._hits.items() if not hits or hits[-1] <= cutoff]:
            del self._hits[key]
        if len(self._hits) >= self.max_keys:
            # 全是窗口内的活跃 key：丢掉最久没动静的一半，保证内存有上界
            idle_first = sorted(self._hits, key=lambda k: self._hits[k][-1])
            for key in idle_first[: max(1, len(idle_first) // 2)]:
                del self._hits[key]

    def __len__(self) -> int:
        with self._lock:
            return len(self._hits)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()
