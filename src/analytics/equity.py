"""자산 곡선, 관측 최대 낙폭, 입출금 검증.

확인한 사실 (2026-11-29, 실지갑 3개 실측):
- portfolio의 perpMonth/perpWeek/perpDay = 모든 Perp DEX(기본 + HIP-3) 계좌가치 합계.
  DEX별 clearinghouseState를 더한 값과 센트까지 같았다.
- month/week/day = 계좌 전체(현물 포함).
- pnlHistory는 기간 시작에서 0으로 시작하는 누적 손익이며 입출금이 빠져 있다.
  구간마다 (자산 변화 − 손익 변화)가 원장의 입출금 금액과 맞았다.
- 기간별 기록은 겹치는 시각에서 자산이 같고 손익 차이가 일정했다(오차 1e-9 미만).
  그래서 촘촘한 최근 기록(week·day)을 month에 이어 붙일 수 있다.
- Perp↔현물 내부 이동은 원장에 남지 않을 수 있다. 그래서 원장 대조는 계좌 전체로만 한다.
- v0.3.0 (실지갑 10개): allTime·perpAllTime도 month와 겹치는 시각마다 자산이 같고 손익 차이가 일정했다.
  30일보다 앞은 일주일(지갑에 따라 2주)에 한 점뿐이라, 90일 보기에서만 그 앞에 이어 붙이고 '거친 구간'으로 표시한다.

낙폭은 입출금이 빠진 누적 손익으로 계산한다. 입금이 들어와 자산이 늘거나 출금으로 줄어든 것을
손익이나 낙폭으로 세지 않기 위해서다. 표본 사이(2~26시간)의 장중 움직임은 보이지 않으므로
여기서 나오는 값은 "관측된" 최대 낙폭이고, 실제 낙폭은 이보다 클 수 있다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Iterable

from src.analytics.pnl import ZERO, to_decimal

PERIODS = {
    "perp": ("perpMonth", "perpWeek", "perpDay"),
    "total": ("month", "week", "day"),
}
COARSE_PERIOD = {"perp": "perpAllTime", "total": "allTime"}  # 30일보다 앞(v0.3.0)
DAY_MS = 86_400_000
ALIGN_TOLERANCE = Decimal("0.01")
ONE = Decimal(1)


# ── 자산 곡선 ────────────────────────────────────────────


@dataclass
class EquityPoint:
    time_ms: int
    account_value: Decimal
    pnl: Decimal  # 곡선 시작부터의 누적 손익(입출금 제외)
    flow: Decimal = ZERO  # 직전 점 이후 순입출금 추정 = 자산 변화 − 손익 변화


@dataclass
class EquitySeries:
    scope: str  # "perp" | "total"
    points: list[EquityPoint]
    sources: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    coarse_until_ms: int | None = None  # 이 시각 앞 점은 전체 기간 기록에서 온 거친 점(v0.3.0)
    coarse_step_ms: int = 0  # 거친 점 사이 간격(중앙값)

    @property
    def pnl_change(self) -> Decimal:
        return self.points[-1].pnl - self.points[0].pnl if self.points else ZERO

    @property
    def net_flow(self) -> Decimal:
        return sum((p.flow for p in self.points[1:]), ZERO)

    @property
    def max_gap_ms(self) -> int:
        times = [p.time_ms for p in self.points]
        return max((b - a for a, b in zip(times, times[1:])), default=0)

    @property
    def latest_value(self) -> Decimal | None:
        return self.points[-1].account_value if self.points else None


def _read_period(body: dict[str, Any]) -> dict[int, tuple[Decimal, Decimal]]:
    values = {int(t): to_decimal(v) for t, v in body.get("accountValueHistory", [])}
    pnls = {int(t): to_decimal(v) for t, v in body.get("pnlHistory", [])}
    return {t: (values[t], pnls[t]) for t in values if t in pnls}


def _offset_to(merged: dict, extra: dict, name: str, notes: list[str]) -> Decimal | None:
    """extra 손익에 더하면 merged 기준이 되는 값. 겹치는 시각이 없거나 맞지 않으면 None(notes에 이유)."""
    common = sorted(set(merged) & set(extra))
    if not common:
        notes.append(f"{name} 기록은 겹치는 시각이 없어서 합치지 않았습니다.")
        return None
    anchor = common[-1]
    offset = merged[anchor][1] - extra[anchor][1]
    consistent = all(
        abs(merged[t][1] - extra[t][1] - offset) <= ALIGN_TOLERANCE
        and abs(merged[t][0] - extra[t][0]) <= ALIGN_TOLERANCE
        for t in common
    )
    if not consistent:
        notes.append(f"{name} 기록이 겹치는 시각에서 맞지 않아서 합치지 않았습니다.")
        return None
    return offset


def build_series(portfolio: Iterable[Any], scope: str = "perp", since_ms: int | None = None) -> EquitySeries:
    """portfolio 응답으로 자산 곡선을 만든다. 30일 기록에 최근 7일·1일 기록을 이어 붙인다.

    since_ms가 30일 기록의 첫 시각보다 앞이면(90일 보기) 전체 기간 기록에서 since_ms ~ 30일 기록 첫 시각 사이의
    점을 앞에 붙인다. 구간 밖(since_ms 앞) 점은 넣지 않는다. 30일 보기는 since_ms를 주지 않는다(v0.3.0).
    앞을 이어 붙였으면 손익은 곡선의 첫 점이 0이다(v0.3.6). 이어 붙이지 않았으면 30일 기록의 값 그대로다.
    """
    periods = {name: body for name, body in portfolio}
    base_name, *finer = PERIODS[scope]
    if base_name not in periods:
        return EquitySeries(scope, [], notes=[f"{base_name} 기록이 없습니다."])

    merged = _read_period(periods[base_name])
    sources, notes = [base_name], []
    for name in finer:
        if name not in periods:
            continue
        extra = _read_period(periods[name])
        offset = _offset_to(merged, extra, name, notes)
        if offset is None:
            continue
        for t, (value, pnl) in extra.items():
            if t not in merged:
                merged[t] = (value, pnl + offset)
        sources.append(name)

    coarse_until, coarse_step = None, 0
    coarse_name = COARSE_PERIOD[scope]
    if since_ms is not None and merged and since_ms < min(merged) and coarse_name in periods:
        first_fine = min(merged)
        extra = _read_period(periods[coarse_name])
        offset = _offset_to(merged, extra, coarse_name, notes)
        older = sorted(t for t in extra if since_ms <= t < first_fine)
        if offset is not None and older:
            for t in older:
                value, pnl = extra[t]
                merged[t] = (value, pnl + offset)
            sources.append(coarse_name)
            gaps = sorted(b - a for a, b in zip(older, older[1:] + [first_fine]))
            coarse_until, coarse_step = first_fine, gaps[len(gaps) // 2]
            step_days = max(1, round(coarse_step / DAY_MS))
            notes.append(
                f"30일보다 앞({_md(older[0])}~{_md(first_fine)})은 Hyperliquid가 자산 기록을 약 {step_days}일에 한 번만 줍니다. "
                "그 구간의 손익 흐름과 잃은 폭은 더 거친 값입니다."
            )

    # 이어 붙일 때 30일 기록에 맞춘 손익을 첫 점 기준으로 되돌린다. 안 그러면 0이 30일 전에 놓여 곡선이 통째로 밀린다
    zero = merged[min(merged)][1] if coarse_until is not None else ZERO
    points: list[EquityPoint] = []
    for t in sorted(merged):
        value, pnl = merged[t][0], merged[t][1] - zero
        flow = ZERO if not points else (value - points[-1].account_value) - (pnl - points[-1].pnl)
        points.append(EquityPoint(t, value, pnl, flow))
    return EquitySeries(scope, points, sources, notes, coarse_until, coarse_step)


def _md(ms: int) -> str:
    """한국시간 월/일 (예: 9/2)."""
    from datetime import datetime, timedelta, timezone

    d = datetime.fromtimestamp(ms / 1000, timezone(timedelta(hours=9)))
    return f"{d.month}/{d.day}"


# ── 낙폭 ────────────────────────────────────────────────


# 포트폴리오 자산 표본은 간격이 최대 하루 남짓이다(Day 6 실측 26시간). 조회 구간 끝에서 이보다 더 비면 "일부 구간"으로 본다.
PERIOD_TOLERANCE_MS = 36 * 3_600_000


@dataclass
class Drawdown:
    amount: Decimal | None = None  # 누적 손익 기준 최대 하락 폭(달러, 0 이상). 표본 2개 미만이면 None(N/A, 0이 아님)
    peak_ms: int | None = None
    trough_ms: int | None = None
    pct: Decimal | None = None  # 수익률 지수 기준 최대 하락 비율(0~1). 계산할 수 없으면 None
    pct_peak_ms: int | None = None
    pct_trough_ms: int | None = None
    pct_partial: bool = False  # 수익률 지수가 중간에 멈춰 % 낙폭은 앞부분만 반영
    covers_from_ms: int | None = None  # 자산 표본의 처음·마지막 시각
    covers_to_ms: int | None = None
    period_complete: bool | None = None  # 조회 구간 전체를 덮는지. 구간을 넘기지 않으면 None
    notes: list[str] = field(default_factory=list)

    @property
    def period_label(self) -> str:
        if self.amount is None:
            return "계산 불가"
        if self.period_complete is None:
            return "-"
        return "전체 구간" if self.period_complete else "일부 구간"


def pnl_drawdown(points: list[EquityPoint]) -> tuple[Decimal, int | None, int | None]:
    """누적 손익 곡선에서 가장 높은 점 이후 가장 많이 떨어진 폭."""
    if not points:
        return ZERO, None, None
    peak = points[0]
    best, best_peak, best_trough = ZERO, None, None
    for p in points[1:]:
        if p.pnl > peak.pnl:
            peak = p
        drop = peak.pnl - p.pnl
        if drop > best:
            best, best_peak, best_trough = drop, peak.time_ms, p.time_ms
    return best, best_peak, best_trough


def return_index(points: list[EquityPoint]) -> tuple[list[tuple[int, Decimal]], str | None]:
    """입출금을 뺀 수익률을 이어 곱한 지수(시작 = 1).

    구간 수익률 = 손익 변화 / (구간 시작 자산 + 순입출금/2).
    입출금이 구간 중간에 있었다고 보는 Modified Dietz 방식이다(정확한 시각은 알 수 없음).
    분모가 0 이하가 되면 비율을 정할 수 없어 그 앞에서 멈춘다.
    """
    if not points:
        return [], None
    index = ONE
    out = [(points[0].time_ms, index)]
    for prev, cur in zip(points, points[1:]):
        base = prev.account_value + cur.flow / 2
        change = cur.pnl - prev.pnl
        if base <= 0 and change == 0:
            out.append((cur.time_ms, index))  # 빈 계좌로 아무 일도 없던 구간
            continue
        if base <= 0:
            return out, "금액이 0 이하인 구간이 있어서 그 뒤로는 %를 계산하지 않았습니다."
        index *= ONE + change / base
        if index <= 0:
            return out, "손실이 원금을 넘는 구간이 있어서 그 뒤로는 %를 계산하지 않았습니다."
        out.append((cur.time_ms, index))
    return out, None


def analyze_drawdown(
    series: EquitySeries, window_start_ms: int | None = None, window_end_ms: int | None = None
) -> Drawdown:
    """관측된 표본으로 본 최대 낙폭. 구간을 넘기면 표본이 그 구간 전체를 덮는지도 따진다."""
    result = Drawdown()
    points = series.points
    has_window = window_start_ms is not None and window_end_ms is not None
    if points:
        result.covers_from_ms, result.covers_to_ms = points[0].time_ms, points[-1].time_ms
    if len(points) < 2:
        # 표본 1개로는 오르내림을 알 수 없다. 0으로 적으면 "낙폭 없음"으로 읽히니 N/A로 둔다.
        result.notes.append(
            f"자산 기록이 {len(points)}개뿐이라 잃은 폭을 계산할 수 없습니다." if points
            else "자산 기록이 없어서 잃은 폭을 계산할 수 없습니다."
        )
        if has_window:
            result.period_complete = False
        return result

    result.amount, result.peak_ms, result.trough_ms = pnl_drawdown(points)

    index, note = return_index(points)
    if note:
        result.notes.append(note)
        result.pct_partial = True
    if len(index) >= 2:
        peak_t, peak_v = index[0]
        best = ZERO
        for t, v in index[1:]:
            if v > peak_v:
                peak_t, peak_v = t, v
            drop = (peak_v - v) / peak_v
            if drop > best:
                best, result.pct_peak_ms, result.pct_trough_ms = drop, peak_t, t
        result.pct = best
    hours = series.max_gap_ms / 3_600_000
    gap_text = f"{hours / 24:.0f}일" if hours >= 48 else f"{hours:.0f}시간"
    result.notes.append(
        f"자산 기록 {len(points)}개, 간격은 최대 {gap_text}입니다. 기록 사이에 더 떨어졌을 수 있어서 실제로 잃은 폭은 이보다 클 수 있습니다."
    )
    if has_window:
        missing = []
        # 거친 점(주간 기록)으로 시작하면 첫 점이 구간 시작에서 한 간격 안에 있으면 덮은 것으로 본다(v0.3.0)
        front_tolerance = max(PERIOD_TOLERANCE_MS, series.coarse_step_ms) if series.coarse_until_ms else PERIOD_TOLERANCE_MS
        if points[0].time_ms - window_start_ms > front_tolerance:
            missing.append(f"앞쪽 약 {(points[0].time_ms - window_start_ms) / 86_400_000:.1f}일")
        if window_end_ms - points[-1].time_ms > PERIOD_TOLERANCE_MS:
            missing.append(f"뒤쪽 약 {(window_end_ms - points[-1].time_ms) / 86_400_000:.1f}일")
        result.period_complete = not missing
        if missing:
            result.notes.append(
                f"자산 기록이 조회 기간 전체를 덮지 않습니다({', '.join(missing)} 비어 있음). 이 잃은 폭은 일부 기간에서 본 값입니다."
            )
    return result


# ── 입출금 원장 ──────────────────────────────────────────


@dataclass
class LedgerFlow:
    time_ms: int
    kind: str  # 원장 type 그대로
    direction: str  # "in" | "out" | "internal" | "none"(입출금 아님) | "unknown"
    usd: Decimal | None  # 들어오면 +, 나가면 -. 내부 이동·판단 불가는 None
    token: str = "USDC"
    amount: Decimal | None = None


_INTERNAL_KINDS = {"accountClassTransfer", "cStakingTransfer", "borrowLend"}
# 돈이 들어오거나 나간 기록이 아닌 것(v0.3.1, 전체 기간에서 처음 보임).
# spotGenesis = 토큰 출시 때 나눠 준 토큰(달러 금액 없음). liquidation = 청산됐다는 기록(손실은 체결·손익에 있음).
# 실지갑 4개에서 이 두 종류를 빼고 더한 입출금 합계가 전체 기간 자산 기록으로 본 순입출금과 $1~10 안에서 맞았다
# (2,059만 달러 지갑, 청산 1건 포함) → 자산 기록도 입출금으로 보지 않는다.
_NOT_FLOW_KINDS = {"spotGenesis", "liquidation"}
_DIRECTIONAL_KINDS = {"send", "spotTransfer", "internalTransfer", "subAccountTransfer"}


def classify_ledger(entry: dict[str, Any], address: str) -> LedgerFlow:
    """원장 기록 하나를 이 지갑 기준 들어옴/나감/내부 이동/판단 불가로 나눈다."""
    delta = entry.get("delta") or {}
    kind = delta.get("type", "")
    token = delta.get("token", "USDC")
    raw_amount = delta.get("amount", delta.get("usdc"))
    amount = to_decimal(raw_amount) if raw_amount is not None else None
    address = address.lower()

    def flow(direction: str, usd: Decimal | None) -> LedgerFlow:
        return LedgerFlow(entry.get("time", 0), kind, direction, usd, token, amount)

    if kind in ("deposit", "withdraw", "vaultDeposit") and delta.get("usdc") is None:
        return flow("unknown", None)  # 금액 필드가 빠진 기록은 판단 보류(0으로 치지 않음)
    if kind == "deposit":
        return flow("in", to_decimal(delta["usdc"]))
    if kind == "withdraw":
        # 실측: 원장 usdc 2,499,999 + fee 1 = 자산에서 빠진 2,500,000
        return flow("out", -(to_decimal(delta["usdc"]) + to_decimal(delta.get("fee", "0"))))
    if kind in _DIRECTIONAL_KINDS:
        source = str(delta.get("user", "")).lower()
        target = str(delta.get("destination", "")).lower()
        value = delta.get("usdcValue", delta.get("usdc"))
        usd = to_decimal(value) if value is not None else None
        if source == address and target == address:
            return flow("internal", None)  # 내 계좌끼리(DEX·현물 사이) 이동
        if target == address and usd is not None:
            return flow("in", usd)
        if source == address and usd is not None:
            return flow("out", -usd)
        return flow("unknown", None)
    if kind == "vaultDeposit" and "usdc" in delta:
        return flow("out", -to_decimal(delta["usdc"]))
    if kind in _INTERNAL_KINDS:
        return flow("internal", None)
    if kind in _NOT_FLOW_KINDS:
        return flow("none", None)
    if kind == "accountActivationGas" and token == "USDC" and amount is not None:
        # 계정 활성화 수수료(v0.3.1, 실지갑 W09): 남아 있던 1 USDC가 다음 자산 기록에 없었다 → 이 계정에서 나간 돈
        return flow("out", -amount)
    return flow("unknown", None)


@dataclass
class FlowCheck:
    implied: Decimal  # 자산 이력으로 본 순입출금
    ledger: Decimal  # 원장 기록 합계
    unknown: int  # 판단 못 한 원장 기록 수
    internal: int
    start_ms: int = 0  # 비교한 구간(첫 표본 ~ 마지막 표본)
    end_ms: int = 0

    @property
    def difference(self) -> Decimal:
        return self.ledger - self.implied


def reconcile_flows(
    series: EquitySeries, flows: list[LedgerFlow], ledger_from_ms: int | None = None, from_account_start: bool = False
) -> FlowCheck | None:
    """자산 이력의 순입출금과 원장 합계를 같은 기간으로 비교한다(계좌 전체 곡선으로만 의미 있음).

    ledger_from_ms: 원장을 받기 시작한 시각. 자산 표본은 30일 구간보다 최대 하루 일찍 시작하는데 원장은 구간
    시작부터만 받으므로, 그 시각 이후의 표본끼리만 비교한다(Day 16, W04에서 37만 달러가 이 때문에 어긋났다).
    from_account_start: 전체 기간 보기(v0.3.1). 전체 기간 자산 기록의 첫 점은 금액 0인데 첫 입금은 그보다 0~6일
    앞에 찍혀 있다(실지갑 4개 실측, 그 입금까지 세야 자산 기록과 맞았다). 그래서 첫 점이 0이면 그 앞 원장도 센다.
    """
    pts = series.points
    if ledger_from_ms is not None:
        pts = [p for p in pts if p.time_ms >= ledger_from_ms]
    if len(pts) < 2:
        return None
    start, end = pts[0].time_ms, pts[-1].time_ms
    if from_account_start and pts[0].account_value == 0:
        lower = ledger_from_ms if ledger_from_ms is not None else min((f.time_ms for f in flows), default=start)
        inside = [f for f in flows if lower <= f.time_ms <= end]
    else:
        inside = [f for f in flows if start < f.time_ms <= end]
    return FlowCheck(
        implied=sum((p.flow for p in pts[1:]), ZERO),
        ledger=sum((f.usd for f in inside if f.usd is not None), ZERO),
        unknown=sum(1 for f in inside if f.direction == "unknown"),
        internal=sum(1 for f in inside if f.direction == "internal"),
        start_ms=start,
        end_ms=end,
    )
