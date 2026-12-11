"""실현손익·수수료·펀딩비·거래량 계산.

모든 금액은 Decimal로 계산한다. 입력은 Hyperliquid 원본 기록(dict) 그대로다.

확인한 사실 (2026-11-29, 실지갑 3개의 코인별 왕복 30개로 검증):
- 체결의 closedPnl은 수수료를 빼기 전 금액이다. 체결가로 계산한 손익과 평균 1.4달러 차이로 일치했고,
  "수수료 뺀 후"로 보면 평균 498달러가 어긋났다.
  → 순실현손익 = closedPnl - fee + 펀딩비 (수수료는 한 번만 뺀다)
- fee는 빌더 수수료를 포함한 총액이고, 음수면 리베이트다 (공식 문서).
- 펀딩비 delta.usdc는 받으면 +, 내면 - 이다.
- 현물을 살 때 수수료는 산 토큰(HYPE 등)으로 나간다. 그래서 수수료는 토큰별로 따로 더한다.
- startPosition에 부동소수점 잡음이 섞여 온다(예: "-2543078.1000000002", Day 7 실측).
  그래서 포지션이 0인지, 앞뒤가 이어지는지 비교할 때는 아주 작은 상대 오차를 허용한다.

여기서 하지 않는 것: 미실현손익, 자산 곡선, 입출금 반영(Day 6).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Iterable

ZERO = Decimal(0)
USD_FEE_TOKENS = {"USDC"}  # 달러로 그대로 더할 수 있는 수수료 토큰


def to_decimal(value: Any) -> Decimal:
    """'123.45', 123, Decimal 모두 받는다. float는 받지 않는다(이미 오차가 생긴 값)."""
    if isinstance(value, float):
        raise TypeError("float 값은 받지 않습니다. 문자열이나 Decimal로 넘겨 주십시오.")
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, AttributeError) as exc:
        raise ValueError(f"숫자로 읽을 수 없는 값: {value!r}") from exc


def market_type(coin: str) -> str:
    """'perp'(기본 Perp DEX), 'hip3'(빌더가 연 Perp DEX, 'dex:코인' 형식), 'spot'(현물)."""
    if coin.startswith("@") or "/" in coin:
        return "spot"
    if ":" in coin:
        return "hip3"
    return "perp"


def is_perp(coin: str) -> bool:
    return market_type(coin) != "spot"


def utc_date(ms: int) -> str:
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d")


POSITION_RELATIVE_TOLERANCE = Decimal("1e-9")

# ── 기록 검사 ────────────────────────────────────────────
# 이상한 기록은 조용히 계산하거나(예: side "X"를 매도로) 앱을 멈추게 하지 않고, 빼고 센 뒤 "불완전"으로 표시한다.
VALID_SIDES = {"B", "A"}  # B = 매수, A = 매도 (Hyperliquid 원본 표기)
_FILL_NUMBERS = ("px", "sz", "closedPnl", "fee")


def _bad_time(value: Any) -> bool:
    return isinstance(value, bool) or not isinstance(value, int)


def fill_problem(fill: Any) -> str | None:
    """체결 기록을 계산에 쓸 수 없으면 이유를, 쓸 수 있으면 None을 돌려준다."""
    if not isinstance(fill, dict):
        return "체결 기록 형식이 아님"
    needed = ["coin", "side", "time", "oid", *_FILL_NUMBERS]
    coin = fill.get("coin")
    if isinstance(coin, str) and market_type(coin) != "spot":
        needed.append("startPosition")  # 무기한선물은 포지션이 닫혔는지 볼 때 필요
    missing = [k for k in needed if fill.get(k) is None]
    if missing:
        return f"필드 없음({', '.join(missing)})"
    if not isinstance(coin, str) or not coin:
        return "코인 이름이 이상함"
    if fill["side"] not in VALID_SIDES:
        return f"알 수 없는 side 값({fill['side']!r})"
    if _bad_time(fill["time"]):
        return "시각이 정수가 아님"
    try:
        numbers = {k: to_decimal(fill[k]) for k in _FILL_NUMBERS}
        if "startPosition" in needed:
            to_decimal(fill["startPosition"])
    except (TypeError, ValueError):
        return "숫자로 읽을 수 없는 값"
    # 정산 체결(dir "Settlement")은 가격 0이 정상이다: 가격 0~1인 결과형 상품('#3800' 같은 코인)이 0으로 끝나면
    # 가격 0으로 닫히고 손실이 closedPnl에 남는다(v0.3.1, 실지갑 W07 전체 기간에서 7건, 예전엔 빼서 손실 $2,607이 빠짐)
    zero_ok = fill.get("dir") == "Settlement" and numbers["px"] == 0
    if (numbers["px"] <= 0 and not zero_ok) or numbers["sz"] <= 0:
        return "가격이나 수량이 0 이하"
    return None


def funding_problem(entry: Any) -> str | None:
    """펀딩비 기록을 계산에 쓸 수 없으면 이유를 돌려준다."""
    if not isinstance(entry, dict) or not isinstance(entry.get("delta"), dict):
        return "펀딩비 기록 형식이 아님"
    delta = entry["delta"]
    missing = [k for k, v in (("time", entry.get("time")), ("coin", delta.get("coin")), ("usdc", delta.get("usdc"))) if v is None]
    if missing:
        return f"필드 없음({', '.join(missing)})"
    if _bad_time(entry["time"]):
        return "시각이 정수가 아님"
    try:
        to_decimal(delta["usdc"])
    except (TypeError, ValueError):
        return "숫자로 읽을 수 없는 값"
    return None


def positions_match(a: Decimal, b: Decimal) -> bool:
    """두 포지션 크기가 같은지. API 문자열의 부동소수점 잡음(1e-10 수준)은 같은 것으로 본다."""
    scale = max(Decimal(1), abs(a), abs(b))
    return abs(a - b) <= POSITION_RELATIVE_TOLERANCE * scale


def signed_size(fill: dict[str, Any]) -> Decimal:
    """매수(B)는 +, 매도(A)는 -."""
    size = to_decimal(fill["sz"])
    return size if fill["side"] == "B" else -size


def closes_position(fill: dict[str, Any]) -> bool:
    """이 체결로 포지션 하나가 끝났는지: 0이 되거나 방향이 뒤집혔을 때(뒤집힘은 닫고 새로 연 것)."""
    start = to_decimal(fill["startPosition"])
    if positions_match(start, ZERO):
        return False
    end = start + signed_size(fill)
    return positions_match(end, ZERO) or (end > 0) != (start > 0)


@dataclass
class CoinStats:
    coin: str
    market: str
    fills: int = 0
    orders: int = 0
    closed_positions: int = 0
    volume: Decimal = ZERO
    closed_pnl: Decimal = ZERO
    fees_usd: Decimal = ZERO
    fees_other: dict[str, Decimal] = field(default_factory=dict)  # 달러가 아닌 토큰으로 낸 수수료
    funding: Decimal = ZERO

    @property
    def net(self) -> Decimal:
        """달러 기준 순손익. fees_other는 빠져 있으니 함께 볼 것."""
        return self.closed_pnl - self.fees_usd + self.funding


@dataclass
class DailyStats:
    date: str  # UTC 날짜
    fills: int = 0
    closed_pnl: Decimal = ZERO
    fees_usd: Decimal = ZERO
    funding: Decimal = ZERO

    @property
    def net(self) -> Decimal:
        return self.closed_pnl - self.fees_usd + self.funding


@dataclass
class PnLSummary:
    start_ms: int
    end_ms: int
    complete: bool

    fills: int = 0
    orders: int = 0  # 모든 시장
    perp_orders: int = 0  # 무기한선물 + HIP-3. 화면의 체결 수와 같은 기준(v0.3.6)
    closed_positions: int = 0  # 무기한선물 포지션이 닫힌 횟수
    liquidation_fills: int = 0

    volume_by_market: dict[str, Decimal] = field(default_factory=dict)
    fills_by_market: dict[str, int] = field(default_factory=dict)
    closed_pnl_by_market: dict[str, Decimal] = field(default_factory=dict)
    fees_by_token: dict[str, Decimal] = field(default_factory=dict)  # 전체 시장
    perp_fees_usd: Decimal = ZERO  # 무기한선물 체결의 달러 수수료
    perp_fees_other: dict[str, Decimal] = field(default_factory=dict)  # 무기한선물인데 달러가 아닌 수수료
    builder_fees_by_token: dict[str, Decimal] = field(default_factory=dict)  # 위 수수료에 이미 포함됨

    funding_received: Decimal = ZERO
    funding_paid: Decimal = ZERO  # 음수

    invalid_records: dict[str, int] = field(default_factory=dict)  # 계산에서 뺀 이상한 기록: "종류: 이유" → 건수

    coins: list[CoinStats] = field(default_factory=list)
    daily: list[DailyStats] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def invalid_count(self) -> int:
        return sum(self.invalid_records.values())

    @property
    def funding_net(self) -> Decimal:
        return self.funding_received + self.funding_paid

    @property
    def perp_closed_pnl(self) -> Decimal:
        return self.closed_pnl_by_market.get("perp", ZERO) + self.closed_pnl_by_market.get("hip3", ZERO)

    @property
    def perp_net_realized(self) -> Decimal:
        """무기한선물 순실현손익 = 실현손익(수수료 전) - 수수료 + 펀딩비."""
        return self.perp_closed_pnl - self.perp_fees_usd + self.funding_net

    @property
    def perp_volume(self) -> Decimal:
        return self.volume_by_market.get("perp", ZERO) + self.volume_by_market.get("hip3", ZERO)


def _add(bucket: dict, key: str, value: Decimal) -> None:
    bucket[key] = bucket.get(key, ZERO) + value


def summarize(
    fills: Iterable[dict[str, Any]],
    funding: Iterable[dict[str, Any]],
    start_ms: int,
    end_ms: int,
    complete: bool = True,
) -> PnLSummary:
    """[start_ms, end_ms] 안의 체결·펀딩비로 성과를 요약한다. 구간 밖 기록은 무시한다."""
    summary = PnLSummary(start_ms=start_ms, end_ms=end_ms, complete=complete)
    coins: dict[str, CoinStats] = {}
    orders_by_coin: dict[str, set] = defaultdict(set)
    all_orders: set = set()
    perp_orders: set = set()
    daily: dict[str, DailyStats] = {}

    def coin_stats(coin: str) -> CoinStats:
        if coin not in coins:
            coins[coin] = CoinStats(coin=coin, market=market_type(coin))
        return coins[coin]

    def day(ms: int) -> DailyStats:
        key = utc_date(ms)
        if key not in daily:
            daily[key] = DailyStats(date=key)
        return daily[key]

    def reject(kind: str, reason: str) -> None:
        key = f"{kind}: {reason}"
        summary.invalid_records[key] = summary.invalid_records.get(key, 0) + 1

    for fill in fills:
        time_ms = fill.get("time") if isinstance(fill, dict) else None
        if not _bad_time(time_ms) and not start_ms <= time_ms <= end_ms:
            continue  # 구간 밖 기록은 검사하지 않고 넘긴다
        problem = fill_problem(fill)
        if problem:
            reject("체결", problem)
            continue
        coin = fill["coin"]
        market = market_type(coin)
        stats = coin_stats(coin)
        price, size = to_decimal(fill["px"]), to_decimal(fill["sz"])
        closed = to_decimal(fill["closedPnl"])
        fee, fee_token = to_decimal(fill["fee"]), fill.get("feeToken", "")

        summary.fills += 1
        summary.fills_by_market[market] = summary.fills_by_market.get(market, 0) + 1
        all_orders.add(fill["oid"])
        orders_by_coin[coin].add(fill["oid"])
        _add(summary.volume_by_market, market, price * size)
        _add(summary.closed_pnl_by_market, market, closed)
        _add(summary.fees_by_token, fee_token, fee)
        if "builderFee" in fill:
            _add(summary.builder_fees_by_token, fee_token, to_decimal(fill["builderFee"]))
        if "liquidation" in fill:
            summary.liquidation_fills += 1

        stats.fills += 1
        stats.volume += price * size
        stats.closed_pnl += closed

        if market != "spot":
            perp_orders.add(fill["oid"])
            if closes_position(fill):
                stats.closed_positions += 1
                summary.closed_positions += 1
            d = day(fill["time"])
            d.fills += 1
            d.closed_pnl += closed
            if fee_token in USD_FEE_TOKENS:
                summary.perp_fees_usd += fee
                stats.fees_usd += fee
                d.fees_usd += fee
            else:
                _add(summary.perp_fees_other, fee_token, fee)
                _add(stats.fees_other, fee_token, fee)
        elif fee_token in USD_FEE_TOKENS:
            stats.fees_usd += fee
        else:
            _add(stats.fees_other, fee_token, fee)

    for entry in funding:
        time_ms = entry.get("time") if isinstance(entry, dict) else None
        if not _bad_time(time_ms) and not start_ms <= time_ms <= end_ms:
            continue
        problem = funding_problem(entry)
        if problem:
            reject("펀딩비", problem)
            continue
        delta = entry["delta"]
        amount = to_decimal(delta["usdc"])
        if amount >= 0:
            summary.funding_received += amount
        else:
            summary.funding_paid += amount
        coin_stats(delta["coin"]).funding += amount
        day(entry["time"]).funding += amount

    for coin, oids in orders_by_coin.items():
        coins[coin].orders = len(oids)
    summary.orders = len(all_orders)
    summary.perp_orders = len(perp_orders)
    summary.coins = sorted(coins.values(), key=lambda c: (c.market == "spot", -abs(c.net), c.coin))
    summary.daily = [daily[k] for k in sorted(daily)]

    if summary.invalid_records:
        summary.complete = False
        detail = ", ".join(f"{k} {v}건" for k, v in sorted(summary.invalid_records.items()))
        summary.notes.append(f"형식이 이상한 기록 {summary.invalid_count}건은 계산에서 뺐습니다({detail}).")
    if not summary.complete:
        summary.notes.append("받지 못한 기록이나 계산에서 뺀 기록이 있어서 숫자가 실제보다 작거나 클 수 있습니다.")
    if summary.perp_fees_other:
        tokens = ", ".join(sorted(summary.perp_fees_other))
        summary.notes.append(f"달러가 아닌 토큰({tokens})으로 낸 무기한선물 수수료는 순손익에 넣지 않았습니다.")
    if summary.fills_by_market.get("spot"):
        summary.notes.append("현물 거래는 따로 셌고 무기한선물 순손익에는 넣지 않았습니다.")
    if summary.fills_by_market.get("hip3"):
        summary.notes.append("HIP-3(빌더가 연 무기한선물 시장) 거래는 무기한선물에 넣었습니다.")
    return summary
