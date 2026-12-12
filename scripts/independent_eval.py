"""v0.2 평가를 엔진 코드 없이 다시 계산하는 독립 계산기 (Day 14 QA용).

src/eligibility/engine.py·replay.py를 import하지 않는다. README '평가 엔진' 절의 명세만 보고 따로 짰다.
입력은 자산 표본(Day 6 build_series 결과: 시각·자산·누적 손익·입출금 추정)과 규칙 DB의 Program이다.
자산 표본 자체는 Day 7·Day 14의 v0.1 점검(scripts/verify_wallets.py)이 원본과 대조한다.

명세 요약 (README)
- 곡선: 조회 구간 안의 표본. 초반에 Perp 자산이 0이면 처음 자산이 생긴 표본부터.
  실제 기록 = 시작 자산 + 그 뒤 누적 손익. 쌓인 입출금이 처음 자산의 10% 이상이 된 뒤의 표본은 흔들림(추정).
  가상 계좌 = 계좌 규모 × 수익률 지수. 구간 수익률 = 손익 변화 / (구간 시작 자산 + 순입출금/2).
  그 구간 입출금이 구간 자산의 10% 이상이면 흔들림. 손실이 원금 이상이면 자산 0 표본을 두고 멈춤,
  분모가 0 이하면 그 앞에서 멈춤(일부 구간).
- 선: 목표 = 처음 × (1 + 목표%), 고정 최대 손실 = 처음 × (1 − 손실%), 따라 올라가는 손실 = 최고점 − 처음 × 손실%.
  일일 위반선 = 그날 기준값 − (기준값 또는 처음) × 일일%. 첫날 기준값 = 처음 자산, 그 뒤는 리셋 직전 마지막 표본.
  리셋 시각과 정확히 같은 표본은 전날 마감으로 본다.
- 판정: 처음 관측된 일이 판정을 정한다. 선에 닿으면(같거나 넘으면) 도달·위반. 한 표본에서 목표와 위반이 함께면 판단 불가.
- 추정: 판정 시점까지 흔들린 표본, 원문에 측정 기준이 없는 목표, 따라 올라가는 손실, 리셋 직전 표본으로 대신한
  일일 기준값(첫날은 처음 자산이라 추정 아님).

Day 14 대조에서 README에 없던 엔진 동작을 확인하고 이 계산기에도 맞췄다(README에 보완함).
- 빈 계좌로 손익 변화도 없던 구간은 수익률 0으로 보고 계속 간다(계좌를 비웠다 다시 채운 경우).
- 한 표본에서 최대 손실과 일일 손실이 함께 걸리면 추정이 아닌 쪽, 둘 다 같으면 최대 손실로 적는다.
- 진행 중 판정의 추정 = 규칙 중 하나라도 추정 요소가 있거나(측정 기준 없음·따라 올라감·대신한 기준값)
  곡선 어디에든 흔들린 표본이 있으면.
- 기한 위반은 기한 시각에 정해진 것으로 적는다. 최소 거래일은 그날 첫 체결 시각부터 거래한 날로 센다.
Day 15: 체결을 일부만 받았으면(fills_partial) 확인된 거래일은 '적어도 이만큼'이다. 그 시점까지 확인된 날로 기준을
  채우면 충족(추정 아님), 모자라도 가능한 거래일 수가 기준에 닿았을 때만 추정 목표 도달을 허용한다.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

ZERO, HUNDRED = Decimal(0), Decimal(100)
FLOW_EPS = Decimal("0.01")  # 이보다 작은 입출금 추정은 계산 오차
SHAKY = Decimal("0.1")  # 입출금이 기준의 10% 이상이면 흔들림
DAY_MS = 86_400_000
COVER_SLACK_MS = 36 * 3_600_000  # 표본 간격이 최대 26시간 남짓이라, 구간 앞뒤 36시간 안에 표본이 있으면 덮었다고 본다

TARGET, BREACH, PROGRESS, INCONCLUSIVE = "TARGET OBSERVED", "BREACH OBSERVED", "IN PROGRESS", "INCONCLUSIVE"


@dataclass
class Point:
    t: int
    equity: Decimal
    shaky: bool = False


@dataclass
class Curve:
    mode: str
    initial: Decimal
    points: list[Point]
    complete: bool = True


@dataclass
class Result:
    verdict: str
    decided_by: str | None = None
    decided_at: int | None = None
    estimated: bool = False
    target_line: Decimal | None = None
    max_loss_line: Decimal | None = None  # 고정이면 그 선, 따라 올라가면 판정 시점(또는 끝)의 선
    notes: list[str] = field(default_factory=list)


# ── 곡선 ────────────────────────────────────────────────


def window(samples, start_ms: int | None, end_ms: int | None) -> tuple[list, bool]:
    """samples: time_ms·account_value·pnl·flow 속성을 가진 표본들(시간순). (구간 안 표본, 구간을 다 덮는가)"""
    inside = [s for s in samples if (start_ms is None or s.time_ms >= start_ms) and (end_ms is None or s.time_ms <= end_ms)]
    covered = bool(inside) and (start_ms is None or inside[0].time_ms - start_ms <= COVER_SLACK_MS) \
        and (end_ms is None or end_ms - inside[-1].time_ms <= COVER_SLACK_MS)
    while inside and inside[0].account_value <= 0:
        inside.pop(0)
    return inside, covered


def _flow(s) -> Decimal:
    return s.flow if abs(s.flow) > FLOW_EPS else ZERO


def actual_curve(samples, start_ms=None, end_ms=None, data_complete: bool = True) -> Curve:
    pts, covered = window(samples, start_ms, end_ms)
    if not pts:
        return Curve("actual", ZERO, [], covered and data_complete)
    initial, pnl0 = pts[0].account_value, pts[0].pnl
    out, moved = [Point(pts[0].time_ms, initial)], ZERO
    for s in pts[1:]:
        moved += abs(_flow(s))
        out.append(Point(s.time_ms, initial + (s.pnl - pnl0), shaky=moved >= initial * SHAKY))
    return Curve("actual", initial, out, covered and data_complete)


def scenario_curve(samples, size: Decimal, start_ms=None, end_ms=None, data_complete: bool = True) -> Curve:
    pts, covered = window(samples, start_ms, end_ms)
    if not pts:
        return Curve("scenario", size, [], covered and data_complete)
    out, index, complete = [Point(pts[0].time_ms, size)], Decimal(1), covered and data_complete
    for prev, cur in zip(pts, pts[1:]):
        flow = _flow(cur)
        base = prev.account_value + cur.flow / 2  # 수익률 분모는 받은 입출금 추정 그대로
        change = cur.pnl - prev.pnl
        if base <= 0 and change == 0:
            out.append(Point(cur.time_ms, size * index))  # 빈 계좌로 아무 일도 없던 구간
            continue
        if base <= 0:
            complete = False
            break
        shaky = abs(flow) >= base * SHAKY
        grown = Decimal(1) + change / base
        if grown <= 0:
            out.append(Point(cur.time_ms, ZERO, shaky))
            break
        index *= grown
        out.append(Point(cur.time_ms, size * index, shaky))
    return Curve("scenario", size, out, complete)


# ── 하루 경계 ────────────────────────────────────────────


def day_start(t_ms: int, reset: str, tz_name: str) -> int:
    """t가 속한 하루의 시작(리셋 시각). 리셋과 정확히 같은 시각은 전날에 속한다."""
    tz = ZoneInfo(tz_name)
    hh, mm = map(int, reset.split(":"))
    local = datetime.fromtimestamp(t_ms / 1000, tz)
    for back in range(0, 3):
        cand = datetime.combine(local.date() - timedelta(days=back), time(hh, mm), tzinfo=tz)
        cand_ms = round(cand.timestamp() * 1000)
        if cand_ms < t_ms:
            return cand_ms
    raise AssertionError("하루 시작을 찾지 못함")


def day_start_new(t_ms: int, reset: str, tz_name: str) -> int:
    """리셋 시각 정각을 새 날의 시작으로 보는 하루(체결이 속한 날 세기용)."""
    return day_start(t_ms + 1, reset, tz_name)


def program_clock(p) -> tuple[str, str]:
    if p.daily_loss is not None:
        return p.daily_loss.reset_time, p.daily_loss.reset_timezone
    if p.day_reset_time:
        return p.day_reset_time, p.day_reset_timezone or "UTC"
    return "00:00", "UTC"


# ── 규칙 대입 ────────────────────────────────────────────


def evaluate(p, curve: Curve, fill_times: tuple[int, ...] | None = None, fills_partial: bool = False) -> Result:
    pts, initial = curve.points, curve.initial
    if len(pts) < 2:
        return Result(INCONCLUSIVE, notes=["표본 2개 미만"])
    if initial <= 0:
        return Result(INCONCLUSIVE, notes=["시작 자산 0 이하"])

    reset, tz = program_clock(p)
    t0 = pts[0].t
    first_day = day_start_new(t0, reset, tz)  # 시작 표본이 리셋 정각이면 그 시각에 첫날이 시작된다

    target_line = initial * (1 + p.profit_target.pct / HUNDRED) if p.profit_target else None
    target_est = bool(p.profit_target and p.profit_target.measured_on != "equity")
    ml = p.max_loss
    allowance = initial * ml.pct / HUNDRED
    ml_est = ml.type != "static" or ml.measured_on != "equity"
    peak = initial  # 장중 최고 (trailing_intraday)
    eod_peak = initial  # 마감 최고 (trailing_eod)

    # 기한 / 최소 거래일
    deadline = None
    if isinstance(p.time_limit_days, int) and p.time_limit_days > 0:
        deadline = t0 + p.time_limit_days * DAY_MS
    need_days = p.min_trading_days or 0
    first_fill: dict[int, int] = {}
    for t in sorted(fill_times or ()):
        if t >= t0:
            first_fill.setdefault(day_start_new(t, reset, tz), t)

    def days_counted(t: int) -> bool:
        return sum(1 for f in first_fill.values() if f <= t) >= need_days

    def has_enough_dates(t: int) -> bool:
        zone = ZoneInfo(tz)
        first = datetime.fromtimestamp(first_day / 1000, zone).date()
        latest = datetime.fromtimestamp(day_start_new(t, reset, tz) / 1000, zone).date()
        return (latest - first).days + 1 >= need_days

    def days_unknown(t: int) -> bool:
        """t 시점에 최소 거래일을 판단할 수 없는가: 체결 기록이 없거나, 일부만 받아 확인된 날로는 못 채움."""
        return bool(need_days) and has_enough_dates(t) and (fill_times is None or (fills_partial and not days_counted(t)))

    def days_done(t: int) -> bool:
        if not need_days or days_unknown(t):
            return True  # 날짜로는 채울 수 있는데 체결로 셀 수 없으면 채웠다고 보고 추정
        return days_counted(t)

    def ml_line() -> Decimal:
        if ml.type == "static":
            return initial - allowance
        if ml.type == "trailing_intraday":
            return peak - allowance
        return eod_peak - allowance

    dl = p.daily_loss
    cur_day, ref, ref_est, any_ref_est = first_day, initial, False, False
    shaky_seen = pts[0].shaky
    for i, pt in enumerate(pts[1:], 1):
        d = day_start(pt.t, reset, tz)
        if d != cur_day:  # 새 날: 기준값 = 리셋 직전 마지막 표본(=바로 앞 표본)
            prev = pts[i - 1]
            eod_peak = max(eod_peak, prev.equity)
            cur_day, ref = d, prev.equity
            exact = dl is not None and dl.reference == "day_start_equity" and prev.t == d
            ref_est = not exact
        if deadline is not None and pt.t > deadline:
            return Result(BREACH, "time_limit", deadline, shaky_seen, target_line, ml_line())
        shaky_seen = shaky_seen or pt.shaky
        peak = max(peak, pt.equity)
        eq = pt.equity
        hit = target_line is not None and eq >= target_line and days_done(pt.t)
        line = ml_line()
        breaches = []  # (추정인가, 규칙)
        if eq <= line:
            breaches.append((ml_est, "max_loss"))
        if dl is not None:
            base = ref if dl.amount_base == "reference" else initial
            if eq <= ref - base * dl.pct / HUNDRED:
                breaches.append((ref_est or dl.measured_on != "equity", "daily_loss"))
        if hit and breaches:
            return Result(INCONCLUSIVE, None, pt.t, False, target_line, line, ["한 표본에서 목표와 위반"])
        if hit:
            unknown_days = days_unknown(pt.t)
            return Result(TARGET, "profit_target", pt.t, shaky_seen or target_est or unknown_days, target_line, line)
        if breaches:
            est, rule = min(breaches, key=lambda b: b[0])  # 추정이 아닌 위반을 앞에, 같으면 최대 손실
            return Result(BREACH, rule, pt.t, shaky_seen or est, target_line, line)
        if pt.t == deadline:
            return Result(BREACH, "time_limit", deadline, shaky_seen, target_line, line)
        any_ref_est = any_ref_est or ref_est
    est = (target_est or ml_est or any(p.shaky for p in pts) or days_unknown(pts[-1].t)
           or (dl is not None and (any_ref_est or dl.measured_on != "equity")))
    return Result(PROGRESS, None, None, est, target_line, ml_line())


# ── 리플레이 ─────────────────────────────────────────────


def replay_starts(samples, p, start_ms: int, end_ms: int) -> list[int]:
    """리셋 기준 날마다 첫 표본(자산 > 0). 구간 마지막 표본은 뺀다."""
    reset, tz = program_clock(p)
    inside = [s for s in samples if start_ms <= s.time_ms <= end_ms]
    if not inside:
        return []
    last = inside[-1].time_ms
    starts, seen = [], set()
    for s in inside:
        d = day_start_new(s.time_ms, reset, tz)
        if d in seen:
            continue
        if s.account_value <= 0 or s.time_ms == last:
            continue
        seen.add(d)
        starts.append(s.time_ms)
    return starts
