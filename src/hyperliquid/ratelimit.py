"""IP 기준 요청 가중치 제한.

공식 문서 (2026-11-29 확인):
https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits

- REST 요청은 IP당 1분에 가중치 1200까지.
- clearinghouseState 등 일부는 가중치 2, 나머지 info 요청은 20.
- userFillsByTime, userFunding 등은 응답 20건마다 가중치가 더 붙는다.

같은 컴퓨터(같은 IP)에서 다른 봇도 돌 수 있어 기본값은 공식 한도의 75%만 쓴다.
(체결 1만 건 지갑 하나를 받는 데 가중치 약 700이 든다.)
"""

from __future__ import annotations

import math
import threading
import time
from collections import deque
from typing import Callable

OFFICIAL_WEIGHT_PER_MINUTE = 1200
DEFAULT_BUDGET_PER_MINUTE = 900
WINDOW_SECONDS = 60.0

_LIGHT_KINDS = {
    "l2Book",
    "allMids",
    "clearinghouseState",
    "orderStatus",
    "spotClearinghouseState",
    "exchangeStatus",
}
_PER_ITEM_KINDS = {
    "recentTrades",
    "historicalOrders",
    "userFills",
    "userFillsByTime",
    "fundingHistory",
    "userFunding",
    "nonUserFundingUpdates",
    "twapHistory",
    "userTwapSliceFills",
    "userTwapSliceFillsByTime",
    "delegatorHistory",
    "delegatorRewards",
    "validatorStats",
}


def base_weight(kind: str) -> int:
    if kind in _LIGHT_KINDS:
        return 2
    if kind == "userRole":
        return 60
    return 20


def extra_weight(kind: str, n_items: int) -> int:
    """응답 건수에 따라 더 붙는 가중치. 문서의 '20건마다'를 올림으로 계산해 넉넉히 잡는다."""
    if kind in _PER_ITEM_KINDS and n_items > 0:
        return math.ceil(n_items / 20)
    return 0


class WeightRateLimiter:
    """최근 60초 동안 쓴 가중치를 기억하고, 예산을 넘기 전에 기다린다. 여러 화면이 같이 써도 안전하다."""

    def __init__(
        self,
        budget_per_minute: int = DEFAULT_BUDGET_PER_MINUTE,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ):
        self.budget = budget_per_minute
        self._clock = clock
        self._sleep = sleep
        self._events: deque[tuple[float, int]] = deque()
        self._lock = threading.Lock()

    def _used(self, now: float) -> int:
        while self._events and self._events[0][0] <= now - WINDOW_SECONDS:
            self._events.popleft()
        return sum(weight for _, weight in self._events)

    def used(self) -> int:
        with self._lock:
            return self._used(self._clock())

    def acquire(self, weight: int) -> None:
        """요청 직전에 부른다. 예산이 모자라면 가장 오래된 기록이 60초를 넘길 때까지 기다린다."""
        while True:
            with self._lock:
                now = self._clock()
                if self._used(now) + weight <= self.budget or not self._events:
                    self._events.append((now, weight))
                    return
                wait = self._events[0][0] + WINDOW_SECONDS - now
            self._sleep(max(wait, 0.05))

    def add(self, weight: int) -> None:
        """응답을 받은 뒤 건수에 따라 붙는 가중치를 기록한다."""
        if weight <= 0:
            return
        with self._lock:
            self._events.append((self._clock(), weight))
