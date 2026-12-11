"""HYPE 스테이킹 잔고와 기록 정리 (v0.2.3). 계산만 하고 화면은 app.py가 맡는다.

Hyperliquid 스테이킹 API 두 가지를 쓴다.
- delegatorSummary: 지금 잔고. 검증인에게 맡긴 양(delegated)·안 맡긴 양(undelegated)·빼는 중(totalPendingWithdrawal). HYPE 단위.
- delegatorHistory: 기록 전체. 넣음(cDeposit)·뺌(cWithdrawal)·맡김/회수(delegate). 기간을 정해 받는 API가 아니다.

W04(Day 16)는 이번 기간에 HYPE 1,000개를 넣었는데 지금 잔고가 133개뿐이고 뺀 기록이 없었다. 시작 잔고를 몰라도
'넣은 양 − 뺀 양 − 지금 잔고'가 0보다 크면 적어도 그만큼은 기록 없이 줄었다는 뜻이다(아래 한계). 이유는 알 수 없다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from typing import Any

ZERO = Decimal(0)
TOLERANCE = Decimal("0.000001")
KIND_LABELS = {"deposit": "스테이킹으로 넣음", "withdrawal": "스테이킹에서 뺌", "withdrawal_started": "빼기 시작(7일 뒤 끝남)",
               "delegate": "검증인에게 맡김", "undelegate": "맡긴 것 회수", "unknown": "알 수 없는 기록"}


@dataclass
class StakingEvent:
    time_ms: int
    kind: str  # KIND_LABELS 키
    amount: Decimal | None


@dataclass
class StakingView:
    delegated: Decimal
    undelegated: Decimal
    pending: Decimal
    deposits: Decimal = ZERO  # 기간 안에 넣은 양
    withdrawals: Decimal = ZERO  # 기간 안에 뺀 양(끝난 것만)
    delegations: int = 0
    unknown: int = 0
    all_events: int = 0  # 기간 밖까지 포함한 기록 수
    events: list[StakingEvent] = field(default_factory=list)  # 기간 안 기록
    history_known: bool = True  # 기록을 받았는지

    @property
    def total(self) -> Decimal:
        return self.delegated + self.undelegated + self.pending

    @property
    def unrecorded_min(self) -> Decimal | None:
        """기록 없이 줄어든 양의 아래 한계. 기록을 못 받았거나 알 수 없는 기록이 있으면 말하지 않는다(None)."""
        if not self.history_known or self.unknown:
            return None
        gap = self.deposits - self.withdrawals - self.total
        return gap if gap > TOLERANCE else None


def _amount(value: Any) -> Decimal | None:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None
    return d if d.is_finite() else None


def _classify(delta: dict[str, Any]) -> tuple[str, Decimal | None]:
    if len(delta) != 1:
        return "unknown", None
    (key, body), = delta.items()
    body = body if isinstance(body, dict) else {}
    amount = _amount(body.get("amount"))
    if key == "cDeposit":
        return "deposit", amount
    if key in ("cWithdrawal", "withdrawal"):
        # 빼기 시작한 양은 '빼는 중'으로 잔고에 남아 있다가 끝날 때 빠진다 → 끝난 것만 뺀 양으로 센다
        return ("withdrawal_started" if body.get("phase") == "initiated" else "withdrawal"), amount
    if key == "delegate":
        return ("undelegate" if body.get("isUndelegate") else "delegate"), amount
    return "unknown", amount


def staking_view(summary: Any, history: Any, start_ms: int, end_ms: int) -> StakingView | None:
    """잔고(summary)가 없거나 형식이 이상하면 None. 기록(history)이 없으면 잔고만 담는다."""
    if not isinstance(summary, dict):
        return None
    parts = [_amount(summary.get(k, "0")) for k in ("delegated", "undelegated", "totalPendingWithdrawal")]
    if any(p is None for p in parts):
        return None
    view = StakingView(*parts)
    if not isinstance(history, list):
        view.history_known = False
        return view
    for item in history:
        if not isinstance(item, dict) or not isinstance(item.get("time"), int):
            view.unknown += 1
            continue
        view.all_events += 1
        if not (start_ms < item["time"] <= end_ms):
            continue
        kind, amount = _classify(item.get("delta") or {})
        view.events.append(StakingEvent(item["time"], kind, amount))
        if kind == "unknown" or (amount is None and kind in ("deposit", "withdrawal")):
            view.unknown += 1
        elif kind == "deposit":
            view.deposits += amount
        elif kind == "withdrawal":
            view.withdrawals += amount
        elif kind in ("delegate", "undelegate"):
            view.delegations += 1
    return view
