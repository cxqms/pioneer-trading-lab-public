"""프랍펌 규칙에 지갑 기록을 대입하는 평가 엔진 (Day 9~10).

두 단계로 나눈다.
1) 평가용 곡선(EvalPath): 규칙과 상관없는 데이터다. 지갑 실제 기록(mode="actual", path_from_series)과
   가상 계좌 규모로 환산한 곡선(mode="scenario", path_for_account_size)을 같은 모양으로 만든다.
2) evaluate(): 곡선 하나에 프로그램 하나의 규칙을 대입해 판정한다. 곡선이 어디서 왔는지는 모른다.

판정은 네 가지다. PASS/FAIL이라고 하지 않는다.
- TARGET OBSERVED: 위반보다 먼저 목표선 위의 표본이 관측됨 (통과를 단정하지 않는다)
- BREACH OBSERVED: 목표보다 먼저 위반선 아래의 표본이 관측됨
- IN PROGRESS: 끝까지 둘 다 관측되지 않음
- INCONCLUSIVE: 판단할 수 없음 (표본 부족, 시작 자산 0 이하, 한 표본에서 목표와 위반이 함께)

먼저 관측된 일이 판정을 정하고, 그 뒤 표본은 보지 않는다(실제 계좌도 그 순간 끝난다).

한계
- 자산 표본은 2~26시간 간격이다. 표본 사이의 움직임은 보이지 않으므로 '관측되지 않음'은
  '일어나지 않음'이 아니다. 선에 가까이 간 적이 있으면 경고한다.
- 일일 손실 기준값(리셋 시각의 잔고)은 리셋 직전 마지막 표본의 자산으로 대신하므로 추정이다.
- 비율은 모두 처음 자산 대비다. 거리(margin)도 처음 자산 대비 %p로 적는다.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from src.analytics.equity import PERIOD_TOLERANCE_MS, EquityPoint, EquitySeries, return_index
from src.analytics.pnl import ZERO
from src.eligibility.rules import Program, RuleDB

TARGET = "TARGET OBSERVED"
BREACH = "BREACH OBSERVED"
PROGRESS = "IN PROGRESS"
INCONCLUSIVE = "INCONCLUSIVE"
VERDICTS = (TARGET, BREACH, PROGRESS, INCONCLUSIVE)

NEAR_MARGIN_PCT = Decimal("1")  # 선까지 처음 자산의 1%p 안으로 다가간 적이 있으면 경고
FLOW_TOLERANCE = Decimal("0.01")  # 이보다 작은 입출금 추정치는 계산 오차로 본다
FLOW_DISTORT_RATIO = Decimal("0.1")  # 입출금이 기준 자산의 10% 이상이면 그 뒤 값이 흔들려 추정으로 본다
HOUR_MS = 3_600_000
DAY_MS = 86_400_000
HUNDRED = Decimal(100)

RULE_LABELS = {
    "profit_target": "수익 목표",
    "max_loss": "최대 손실",
    "daily_loss": "일일 손실",
    "min_trading_days": "최소 거래일",
    "time_limit": "기한",
}


# ── 1단계: 평가용 곡선 ───────────────────────────────────


@dataclass(frozen=True)
class PathPoint:
    time_ms: int
    equity: Decimal  # 입출금을 뺀 자산(미실현손익 포함)
    uncertain: bool = False  # 입출금 때문에 이 표본의 값이 흔들림 → 이 표본까지 보고 내린 판정은 추정


@dataclass
class EvalPath:
    mode: str  # "actual" = 지갑 실제 기록, "scenario" = 가상 계좌 규모(Day 10)
    initial: Decimal  # 시작 자산 (scenario면 고른 계좌 규모)
    points: list[PathPoint]
    net_flow: Decimal = ZERO  # 기간 중 순입출금 (곡선에서는 빠져 있음)
    gross_flow: Decimal = ZERO  # 입금과 출금 크기의 합
    complete: bool = True  # 자산 이력이 조회 구간 전체를 덮고, 받다가 실패한 것이 없는지
    fill_times_ms: tuple[int, ...] | None = None  # 최소 거래일 계산용 체결 시각. None = 모름
    # 체결을 일부만 받음: fill_times_ms는 확인된 체결뿐이라 실제 거래한 날은 이보다 많을 수 있다(Day 15)
    fills_partial: bool = False
    notes: list[str] = field(default_factory=list)
    empty_reason: str | None = None  # 평가할 곡선이 없을 때 그 이유
    uncertain_reason: str | None = None  # uncertain 표본이 왜 추정인지 (화면 문구)

    @property
    def start_ms(self) -> int | None:
        return self.points[0].time_ms if self.points else None

    @property
    def end_ms(self) -> int | None:
        return self.points[-1].time_ms if self.points else None

    @property
    def max_gap_ms(self) -> int:
        times = [p.time_ms for p in self.points]
        return max((b - a for a, b in zip(times, times[1:])), default=0)

    def uncertain_until(self, t_ms: int | None) -> bool:
        """t_ms까지(포함)의 표본 중 입출금 때문에 흔들린 것이 있나. None이면 전체."""
        return any(p.uncertain for p in self.points if t_ms is None or p.time_ms <= t_ms)


def _window(
    series: EquitySeries, start_ms: int | None, end_ms: int | None, data_complete: bool
) -> tuple[list[EquityPoint], list[str], bool, str | None]:
    """조회 구간 안의 표본, 메모, 구간을 다 덮는지, 비었으면 그 이유.

    구간 초반에 Perp 계좌가 비어 있었으면(자산 0) 처음 자산이 생긴 표본부터 쓴다.
    """
    pts = [
        p for p in series.points
        if (start_ms is None or p.time_ms >= start_ms) and (end_ms is None or p.time_ms <= end_ms)
    ]
    notes = list(series.notes)
    if not pts:
        return [], notes, False, "조회 기간 안에 자산 기록이 없습니다."

    covered = True
    if start_ms is not None and pts[0].time_ms - start_ms > PERIOD_TOLERANCE_MS:
        covered = False
        notes.append(f"조회 기간 앞쪽 약 {(pts[0].time_ms - start_ms) / DAY_MS:.1f}일은 자산 기록이 없습니다.")
    if end_ms is not None and end_ms - pts[-1].time_ms > PERIOD_TOLERANCE_MS:
        covered = False
        notes.append(f"조회 기간 뒤쪽 약 {(end_ms - pts[-1].time_ms) / DAY_MS:.1f}일은 자산 기록이 없습니다.")

    lead = next((i for i, p in enumerate(pts) if p.account_value > 0), None)
    if lead is None:
        reason = "조회 기간 내내 무기한선물 계좌 금액이 0입니다. 이 기간에는 평가할 무기한선물 거래가 없습니다."
        return [], notes, data_complete and covered, reason
    if lead:
        hours = (pts[lead].time_ms - pts[0].time_ms) / HOUR_MS
        notes.append(
            f"기간 초반 약 {hours:.0f}시간(자산 기록 {lead}개)은 무기한선물 계좌가 비어 있어서, "
            "평가 시작을 처음 금액이 생긴 기록으로 잡았습니다."
        )
        pts = pts[lead:]
    return pts, notes, data_complete and covered, None


def path_from_series(
    series: EquitySeries,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    data_complete: bool = True,
    fill_times_ms: tuple[int, ...] | None = None,
    fills_partial: bool = False,
) -> EvalPath:
    """지갑 실제 기록을 그대로 다시 평가하는 곡선 (mode="actual").

    자산 = 시작 표본의 자산 + 그 뒤 누적 손익. 입금으로 자산이 늘어난 것을 수익으로,
    출금으로 줄어든 것을 손실로 세지 않기 위해서다(누적 손익에는 입출금이 빠져 있다).
    다만 입출금으로 계좌가 커지거나 줄면 그 뒤 손익은 처음 자산과 규모가 다르다.
    쌓인 입출금이 처음 자산의 10% 이상이 된 뒤의 표본은 uncertain으로 표시한다.
    """
    pts, notes, complete, empty = _window(series, start_ms, end_ms, data_complete)
    if empty:
        return EvalPath("actual", ZERO, [], complete=complete, fill_times_ms=fill_times_ms,
                        fills_partial=fills_partial, notes=notes, empty_reason=empty)

    base = pts[0]
    limit = base.account_value * FLOW_DISTORT_RATIO
    gross = net = ZERO
    points = [PathPoint(base.time_ms, base.account_value)]
    for p in pts[1:]:
        if abs(p.flow) > FLOW_TOLERANCE:
            gross += abs(p.flow)
            net += p.flow
        points.append(PathPoint(p.time_ms, base.account_value + (p.pnl - base.pnl), uncertain=gross >= limit))

    return EvalPath(
        mode="actual",
        initial=base.account_value,
        points=points,
        net_flow=net,
        gross_flow=gross,
        complete=complete,
        fill_times_ms=fill_times_ms,
        fills_partial=fills_partial,
        notes=notes,
        uncertain_reason=(
            "넣고 뺀 돈이 처음 금액의 10% 이상 쌓인 뒤라, 처음 금액 대비 비율이 실제로 진 위험과 다를 수 있습니다."
            if any(p.uncertain for p in points) else None
        ),
    )


def path_for_account_size(
    series: EquitySeries,
    account_size: Decimal | str | int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    data_complete: bool = True,
    fill_times_ms: tuple[int, ...] | None = None,
    fills_partial: bool = False,
) -> EvalPath:
    """가상 계좌 시나리오 곡선 (mode="scenario"): 고른 계좌 규모 × 수익률 지수.

    수익률 지수는 Day 6 return_index 그대로다. 구간 수익률 = 손익 변화 / (구간 시작 자산 + 순입출금/2),
    입출금은 구간 가운데에 있었다고 본다(Modified Dietz). 입출금이 그 구간 자산의 10% 이상이면
    이 가정이 크게 작용하므로 그 표본을 uncertain으로 표시한다.
    손실이 원금 이상인 구간은 그 표본을 자산 0으로 두고 멈춘다(계좌가 다 없어짐 = 위반 확정).
    자산이 0 이하라 비율을 정할 수 없는 구간에서는 그 앞에서 멈추고 '일부 구간'으로 표시한다.
    """
    size = Decimal(str(account_size))
    if size <= 0:
        raise ValueError(f"계좌 크기는 0보다 커야 합니다: {account_size}")
    pts, notes, complete, empty = _window(series, start_ms, end_ms, data_complete)
    if empty:
        return EvalPath("scenario", size, [], complete=complete, fill_times_ms=fill_times_ms,
                        fills_partial=fills_partial, notes=notes, empty_reason=empty)

    index, _ = return_index(pts)

    def interval(i: int) -> tuple[Decimal, Decimal]:
        """i번째 표본으로 들어오는 구간의 (입출금, 수익률 분모)."""
        flow = pts[i].flow if abs(pts[i].flow) > FLOW_TOLERANCE else ZERO
        return flow, pts[i - 1].account_value + pts[i].flow / 2

    def shaky(flow: Decimal, base: Decimal) -> bool:
        return base > 0 and abs(flow) >= base * FLOW_DISTORT_RATIO

    points = [PathPoint(index[0][0], size)]
    gross = net = ZERO
    for i in range(1, len(index)):
        flow, base = interval(i)
        gross, net = gross + abs(flow), net + flow
        points.append(PathPoint(index[i][0], size * index[i][1], uncertain=shaky(flow, base)))

    if len(index) < len(pts):  # return_index가 중간에 멈춤
        stop = pts[len(index)]
        flow, base = interval(len(index))
        when = datetime.fromtimestamp(stop.time_ms / 1000, ZoneInfo("UTC")).strftime("%Y-%m-%d %H:%M UTC")
        if base > 0:
            gross, net = gross + abs(flow), net + flow
            points.append(PathPoint(stop.time_ms, ZERO, uncertain=shaky(flow, base)))
            notes.append(f"{when} 기록에서 손실이 원금 이상이라 그 기록을 금액 0으로 두고, 그 뒤는 평가하지 않았습니다.")
        else:
            complete = False
            notes.append(f"{when} 구간은 금액이 0 이하라 수익률을 계산할 수 없어서, 그 앞까지만 평가했습니다.")

    return EvalPath(
        mode="scenario",
        initial=size,
        points=points,
        net_flow=net,
        gross_flow=gross,
        complete=complete,
        fill_times_ms=fill_times_ms,
        fills_partial=fills_partial,
        notes=notes,
        uncertain_reason=(
            "넣고 뺀 돈이 그 구간 금액의 10% 이상인 구간이 있습니다. 돈이 오간 시각을 몰라 구간 가운데에 있었다고 보고 "
            "수익률을 계산해서 어림값입니다."
            if any(p.uncertain for p in points) else None
        ),
    )


# ── 하루 경계 ────────────────────────────────────────────


class DayClock:
    """리셋 시각 기준의 하루. 00:30 UTC 리셋이면 00:20 UTC 표본은 전날에 속한다."""

    def __init__(self, reset_time: str = "00:00", timezone: str = "UTC"):
        hour, minute = (int(x) for x in reset_time.split(":"))
        self.at = time(hour, minute)
        self.zone = ZoneInfo(timezone)

    def start_ms(self, t_ms: int) -> int:
        """t_ms가 속한 하루의 시작(리셋) 시각."""
        local = datetime.fromtimestamp(t_ms / 1000, self.zone)
        start = datetime.combine(local.date(), self.at, self.zone)
        # 겹치거나 건너뛴 현지 시각도 하나의 실제 리셋 시각으로 비교한다.
        if round(start.timestamp() * 1000) > t_ms:
            start = datetime.combine(local.date() - timedelta(days=1), self.at, self.zone)
        return int(start.timestamp() * 1000)

    def label(self, start_ms: int) -> str:
        return datetime.fromtimestamp(start_ms / 1000, self.zone).date().isoformat()


def clock_for(program: Program) -> DayClock:
    """프로그램의 하루 경계. 일일 손실 리셋 시각 → 따로 정한 하루 경계(day_reset) → UTC 00:00 순."""
    d = program.daily_loss
    if d is not None:
        return DayClock(d.reset_time, d.reset_timezone)
    if program.day_reset_time and program.day_reset_timezone:
        return DayClock(program.day_reset_time, program.day_reset_timezone)
    return DayClock()


# ── 결과 ─────────────────────────────────────────────────


@dataclass
class DailyCheck:
    day: str  # 리셋 시각 기준 날짜 (리셋 시간대)
    reset_ms: int
    reference: Decimal  # 그날 기준값(추정일 수 있음)
    reference_ms: int  # 기준값으로 쓴 표본 시각
    reference_estimated: bool
    floor: Decimal  # 이 값 이하로 내려가면 위반
    low: Decimal | None = None  # 그날 관측된 최저 자산
    low_ms: int | None = None
    samples: int = 0
    breached: bool = False

    @property
    def reference_gap_hours(self) -> float:
        """기준값 표본이 리셋 시각보다 몇 시간 앞서 있었나."""
        return max(0, self.reset_ms - self.reference_ms) / HOUR_MS


@dataclass
class RuleCheck:
    rule: str  # profit_target | max_loss | daily_loss | min_trading_days | time_limit
    outcome: str = "clear"  # hit(목표 도달) | breached(위반) | clear(관측 구간에서 선에 안 닿음) | not_checked
    line: Decimal | None = None  # 목표선·최대 손실선 (따라 올라가는 선이면 마지막 값)
    event_ms: int | None = None
    event_value: Decimal | None = None
    closest_margin_pct: Decimal | None = None  # 선에 닿기 전 가장 가까웠던 거리 (처음 자산 대비 %p)
    estimated: bool = False
    basis: str = ""
    notes: list[str] = field(default_factory=list)
    days: list[DailyCheck] = field(default_factory=list)  # 일일 손실만

    @property
    def label(self) -> str:
        return RULE_LABELS[self.rule]

    def track_margin(self, gap_pct: Decimal) -> None:
        if gap_pct >= 0 and (self.closest_margin_pct is None or gap_pct < self.closest_margin_pct):
            self.closest_margin_pct = gap_pct


@dataclass
class Evaluation:
    program_id: str
    program_label: str
    rule_version: str | None
    account_model: str
    mode: str
    initial: Decimal
    start_ms: int | None
    end_ms: int | None
    db_version: str | None = None
    verdict: str = INCONCLUSIVE
    estimated: bool = False  # 판정에 추정값이 섞였나 → 화면에 '추정' 표시
    decided_by: str | None = None  # 판정을 정한 규칙
    decided_at_ms: int | None = None
    inconclusive_reason: str | None = None
    checks: list[RuleCheck] = field(default_factory=list)
    unchecked_rules: list[str] = field(default_factory=list)  # 공개 데이터로 확인할 수 없는 조건
    caveats: list[str] = field(default_factory=list)  # 화면에 그대로 보여 줄 문장

    def check(self, rule: str) -> RuleCheck | None:
        return next((c for c in self.checks if c.rule == rule), None)


@dataclass
class EvaluationReport:
    db_version: str
    path: EvalPath
    results: list[Evaluation]
    skipped: list[tuple[str, str]]  # (프로그램 이름, 평가하지 않은 이유)


# ── 규칙별 준비 ──────────────────────────────────────────

_MEASURED_NOTES = {
    "unstated": "그 회사 원문에 잔고로 재는지 자산으로 재는지 없어서, 안 닫은 손익까지 넣은 자산으로 쟀습니다.",
    "balance": "규칙은 잔고(안 닫은 손익 빼고)로 재지만, 우리가 가진 건 자산 기록뿐이라 자산으로 쟀습니다.",
}
_REFERENCE_NOTES = {
    "day_start_balance": "기준값은 원래 하루 기준 시각의 잔고(안 닫은 손익 빼고)인데, 그 시각 바로 전 자산 기록(안 닫은 손익 포함)으로 대신했습니다.",
    "day_start_equity": "기준값(하루 기준 시각의 자산)을 그 시각 바로 전 자산 기록으로 대신했습니다.",
    "day_start_higher": "기준값은 원래 하루 기준 시각의 잔고·자산 중 큰 값인데, 그 시각 바로 전 자산 기록으로 대신했습니다.",
}


def _fmt_pct(pct: Decimal) -> str:
    return f"{pct.normalize():f}%"


def _target_check(program: Program, initial: Decimal) -> RuleCheck | None:
    pt = program.profit_target
    if pt is None:
        return None
    check = RuleCheck(
        "profit_target",
        line=initial * (1 + pt.pct / HUNDRED),
        basis=f"자산이 처음 금액보다 {_fmt_pct(pt.pct)} 이상 많아지면 도달",
    )
    if pt.measured_on != "equity":
        check.estimated = True
        check.notes.append(_MEASURED_NOTES[pt.measured_on])
    return check


def _max_loss_line(program: Program, initial: Decimal, level: Decimal) -> Decimal:
    ml = program.max_loss
    base = level if ml.type != "static" else initial
    amount = ml.pct / HUNDRED * (initial if ml.amount_base == "initial_balance" else base)
    return base - amount


def _max_loss_check(program: Program, initial: Decimal) -> RuleCheck:
    ml = program.max_loss
    where = {
        "static": "처음 금액",
        "trailing_intraday": "기록에서 본 최고 금액",
        "trailing_eod": "기록에서 본 하루 마감 최고 금액",
    }[ml.type]
    check = RuleCheck(
        "max_loss",
        line=_max_loss_line(program, initial, initial),
        basis=f"자산이 {where}에서 {_fmt_pct(ml.pct)} 아래 선 이하로 내려가면 위반",
    )
    if ml.measured_on != "equity":
        check.estimated = True
        check.notes.append(_MEASURED_NOTES[ml.measured_on])
    if ml.type != "static":
        check.estimated = True
        check.notes.append("최고점은 자산 기록으로만 알 수 있어 실제보다 낮게 잡힐 수 있습니다. 그러면 선도 낮아져 위반을 놓칠 수 있습니다.")
    return check


def _daily_check(program: Program) -> RuleCheck | None:
    d = program.daily_loss
    if d is None:
        return None
    base = "처음 금액" if d.amount_base == "initial_balance" else "그 기준값"
    check = RuleCheck(
        "daily_loss",
        basis=f"매일 {d.reset_time} {d.reset_timezone}에 기준값을 다시 잡고, 자산이 기준값에서 {base}의 {_fmt_pct(d.pct)}만큼 내려가면 위반",
    )
    if d.measured_on != "equity":
        check.estimated = True
        check.notes.append(_MEASURED_NOTES[d.measured_on])
    return check


def _new_day(program: Program, clock: DayClock, start_ms: int, ref: PathPoint, initial: Decimal, estimated: bool) -> DailyCheck:
    d = program.daily_loss
    amount = d.pct / HUNDRED * (initial if d.amount_base == "initial_balance" else ref.equity)
    return DailyCheck(
        day=clock.label(start_ms),
        reset_ms=start_ms,
        reference=ref.equity,
        reference_ms=ref.time_ms,
        reference_estimated=estimated,
        floor=ref.equity - amount,
    )


def _trade_day_times(path: EvalPath, clock: DayClock, from_ms: int) -> list[int] | None:
    """거래한 날마다 그날 첫 체결 시각. 체결 기록을 모르면 None."""
    if path.fill_times_ms is None:
        return None
    first: dict[int, int] = {}
    for t in sorted(path.fill_times_ms):
        if t >= from_ms:
            first.setdefault(clock.start_ms(t), t)
    return sorted(first.values())


# ── 2단계: 규칙 대입 ─────────────────────────────────────


def evaluate(
    program: Program,
    path: EvalPath,
    db_version: str | None = None,
    near_margin_pct: Decimal = NEAR_MARGIN_PCT,
) -> Evaluation:
    """곡선 하나에 프로그램 하나의 규칙을 대입한다."""
    if program.status != "enabled":
        raise ValueError(f"평가에 쓰지 않는 규칙입니다: {program.id} ({program.disabled_reason})")

    pts = path.points
    ev = Evaluation(
        program_id=program.id,
        program_label=program.label,
        rule_version=program.rule_version,
        account_model=program.account_model,
        mode=path.mode,
        initial=path.initial,
        start_ms=path.start_ms,
        end_ms=path.end_ms,
        db_version=db_version,
        unchecked_rules=[r.name for r in program.unchecked_rules],
    )
    if len(pts) < 2:
        ev.inconclusive_reason = path.empty_reason or "자산 기록이 2개 미만이라 오르내림을 알 수 없습니다."
        return _finish(ev, program, path, near_margin_pct)
    if path.initial <= 0:
        ev.inconclusive_reason = "시작 금액이 0 이하라 비율을 계산할 수 없습니다."
        return _finish(ev, program, path, near_margin_pct)

    initial = path.initial
    clock = clock_for(program)
    target = _target_check(program, initial)
    ml = _max_loss_check(program, initial)
    dl = _daily_check(program)

    min_days = program.min_trading_days or 0
    days_ck = RuleCheck("min_trading_days", basis=f"거래한 날이 {min_days}일 이상이어야 목표 인정") if min_days else None
    trade_days = _trade_day_times(path, clock, pts[0].time_ms) if min_days else None
    if days_ck and trade_days is None:
        days_ck.outcome, days_ck.estimated = "not_checked", True
        days_ck.notes.append(
            "체결 기록이 없어서 거래한 날을 셀 수 없습니다. 그래서 날마다 거래했다고 보고, "
            f"평가 시작일을 1일째로 세어 {min_days}일째 되는 날부터 목표 도달로 봅니다.")
    # 체결이 일부 빠졌으면 확인된 거래일은 '적어도 이만큼'이다. 기준을 넘으면 충족, 못 넘으면 모름(Day 15)
    days_partial = trade_days is not None and path.fills_partial

    deadline = tl = None
    if isinstance(program.time_limit_days, int):
        deadline = pts[0].time_ms + program.time_limit_days * DAY_MS
        tl = RuleCheck("time_limit", basis=f"시작 후 {program.time_limit_days}일 안에 목표에 닿아야 함")
    ev.checks = [c for c in (target, ml, dl, days_ck, tl) if c is not None]

    def days_seen(t: int) -> bool:
        """t까지 확인된 거래일만으로 기준을 채웠는가."""
        return trade_days is not None and bisect_right(trade_days, t) >= min_days

    first_day = datetime.fromtimestamp(clock.start_ms(pts[0].time_ms) / 1000, clock.zone).date()

    def possible_days(t: int) -> int:
        current_day = datetime.fromtimestamp(clock.start_ms(t) / 1000, clock.zone).date()
        return (current_day - first_day).days + 1

    def days_done(t: int) -> bool:
        if not min_days or days_seen(t):
            return True
        return (trade_days is None or days_partial) and possible_days(t) >= min_days

    peak = eod_peak = initial
    day_start = clock.start_ms(pts[0].time_ms)
    day = None
    if dl:
        # 첫날 기준값 = 처음 자산. 실제 평가 계좌도 포지션 없이 처음 자산으로 시작한다.
        day = _new_day(program, clock, day_start, pts[0], initial, estimated=False)
        day.low, day.low_ms, day.samples = initial, pts[0].time_ms, 1
        dl.days.append(day)

    def open_day(start_ms: int, ref: PathPoint) -> None:
        """새 날을 연다. ref = 리셋 시각의 값으로 쓸 표본 (지난날 마감 값이기도 하다)."""
        nonlocal day, day_start, eod_peak
        eod_peak = max(eod_peak, ref.equity)
        day_start = start_ms
        if dl:
            exact = program.daily_loss.reference == "day_start_equity" and ref.time_ms == start_ms
            day = _new_day(program, clock, start_ms, ref, initial, estimated=not exact)
            dl.days.append(day)

    last_t = pts[-1].time_ms
    for prev, cur in zip(pts, pts[1:]):
        t, eq = cur.time_ms, cur.equity
        if deadline is not None and t > deadline:
            tl.outcome, tl.event_ms = "breached", deadline
            _decide(ev, path, BREACH, "time_limit", deadline, estimated=False)
            last_t = prev.time_ms
            break

        start = clock.start_ms(t)
        # 바로 다음 리셋 시각에 딱 맞는 표본은 지난날 마감 값이다. 지난날 선으로 먼저 검사하고 새 날 기준값으로 쓴다.
        at_reset = start != day_start and t == start and clock.start_ms(t - 1) == day_start
        if start != day_start and not at_reset:
            # 새 날: 리셋 시각의 값 ≈ 리셋 직전 마지막 표본
            open_day(start, cur if t == start else prev)

        peak = max(peak, eq)
        level = peak if program.max_loss.type == "trailing_intraday" else eod_peak
        ml.line = _max_loss_line(program, initial, level)

        hits: list[RuleCheck] = []
        if target is not None:
            if eq >= target.line and days_done(t):
                hits.append(target)
            elif eq < target.line:
                target.track_margin((target.line - eq) / initial * HUNDRED)
        if eq <= ml.line:
            hits.append(ml)
        else:
            ml.track_margin((eq - ml.line) / initial * HUNDRED)
        if day is not None:
            day.samples += 1
            if day.low is None or eq < day.low:
                day.low, day.low_ms = eq, t
            if eq <= day.floor:
                day.breached = True
                hits.append(dl)
            else:
                dl.track_margin((eq - day.floor) / initial * HUNDRED)

        if hits:
            last_t = t
            for c in hits:
                c.outcome = "hit" if c is target else "breached"
                c.event_ms, c.event_value = t, eq
            breaches = [c for c in hits if c is not target]
            if target in hits and breaches:
                ev.verdict, ev.decided_at_ms = INCONCLUSIVE, t
                names = "·".join(c.label for c in breaches)
                ev.inconclusive_reason = f"같은 기록에서 수익 목표와 {names} 위반이 함께 보여서 어느 쪽이 먼저인지 알 수 없습니다."
            elif target in hits:
                unchecked_days = days_ck is not None and (
                    days_ck.outcome == "not_checked" or (days_partial and not days_seen(t)))
                _decide(ev, path, TARGET, "profit_target", t, estimated=target.estimated or unchecked_days)
            else:
                daily_est = dl is not None and (day.reference_estimated or program.daily_loss.measured_on != "equity")
                estimated_of = {"max_loss": ml.estimated, "daily_loss": daily_est}
                first = min(breaches, key=lambda c: estimated_of[c.rule])  # 추정이 아닌 위반을 앞에
                _decide(ev, path, BREACH, first.rule, t, estimated=estimated_of[first.rule])
            break
        if t == deadline:
            tl.outcome, tl.event_ms = "breached", deadline
            _decide(ev, path, BREACH, "time_limit", deadline, estimated=False)
            last_t = t
            break
        if at_reset:
            open_day(start, cur)
            if day is not None:
                day.low, day.low_ms, day.samples = eq, t, 1
    else:
        ev.verdict = PROGRESS

    if dl:
        if any(d.reference_estimated for d in dl.days):
            dl.estimated = True
            dl.notes.insert(0, _REFERENCE_NOTES[program.daily_loss.reference])
        spanned = possible_days(day_start)
        missing = spanned - len(dl.days)
        if missing > 0:
            dl.notes.append(f"자산 기록이 하나도 없는 날이 {missing}일 있어서 그날의 일일 손실은 확인하지 못했습니다.")
    eligible_span = possible_days(ev.decided_at_ms or last_t) if days_ck else 0
    if days_ck and (trade_days is None or days_partial) and eligible_span < min_days:
        days_ck.outcome, days_ck.estimated = "clear", False
        if ev.verdict == PROGRESS:
            days_ck.notes = [f"평가 시작 뒤 지금까지 거래할 수 있었던 날이 최대 {eligible_span}일이라 "
                             f"아직 최소 {min_days}일을 채우지 못했습니다."]
        else:
            days_ck.notes = [f"평가 시작 뒤 거래할 수 있었던 날이 최대 {eligible_span}일이라 최소 {min_days}일을 채울 수 없었습니다."]
    elif days_ck and days_ck.outcome != "not_checked":
        counted = bisect_right(trade_days, ev.decided_at_ms or last_t)
        if not days_partial:
            days_ck.outcome = "hit" if counted >= min_days else "clear"
            days_ck.notes.append(f"거래한 날 {counted}일 (하루 기준 시각으로 나눈 하루)")
        elif counted >= min_days:
            days_ck.outcome = "hit"
            days_ck.notes.append(f"거래한 날 {counted}일 (하루 기준 시각으로 나눈 하루). 체결이 일부 빠져 확인된 날만 셌고, 그것만으로 기준을 채웠습니다.")
        else:
            days_ck.outcome, days_ck.estimated = "not_checked", True
            days_ck.notes.append(
                f"체결이 일부 빠져서 거래한 날을 다 셀 수 없습니다. 확인된 날은 {counted}일입니다. "
                f"그래서 빠진 날에도 거래했다고 보고, 평가 시작일을 1일째로 세어 {min_days}일째 되는 날부터 목표 도달로 봅니다.")
    if ev.verdict == PROGRESS:
        # 일일 손실의 추정 여부가 위에서 정해진 뒤에 계산한다(전에는 그 앞에서 계산해 추정을 놓쳤다)
        ev.estimated = any(c.estimated for c in ev.checks) or path.uncertain_until(None)
    if tl and tl.outcome == "clear":
        left = (deadline - last_t) / DAY_MS
        tl.notes.append(f"마지막 자산 기록 기준으로 기한까지 약 {left:.1f}일 남았습니다.")
    return _finish(ev, program, path, near_margin_pct)


def _decide(ev: Evaluation, path: EvalPath, verdict: str, by: str, at_ms: int, estimated: bool) -> None:
    ev.verdict, ev.decided_by, ev.decided_at_ms = verdict, by, at_ms
    ev.estimated = estimated or path.uncertain_until(at_ms)  # 판정 뒤의 입출금은 상관없다


def _finish(ev: Evaluation, program: Program, path: EvalPath, near_margin_pct: Decimal) -> Evaluation:
    """화면에 그대로 보여 줄 주의 문장을 모은다. 중요한 것부터."""
    c = ev.caveats
    if ev.inconclusive_reason:
        c.append(ev.inconclusive_reason)
    if ev.verdict == TARGET:
        c.append("목표에 닿은 게 보이기 전에, 기록 사이에서 위반선에 닿았을 수 있습니다.")
        if ev.unchecked_rules:
            c.append(f"공개 기록으로 확인할 수 없는 조건이 {len(ev.unchecked_rules)}개 있어서 통과했다고 보지 않습니다.")
    if ev.verdict == PROGRESS:
        c.append("위반이 없었다는 뜻이 아니라, 지난 기록에서 위반을 보지 못했다는 뜻입니다.")

    for check in ev.checks:
        m = check.closest_margin_pct
        if check.outcome != "clear" or m is None or m >= near_margin_pct:
            continue
        if check.rule == "profit_target":
            c.append(f"수익 목표까지 {m:.2f}%p 차이까지 간 적이 있어서, 기록 사이에서 목표에 먼저 닿았을 수 있습니다.")
        else:
            c.append(f"{check.label}선까지 {m:.2f}%p까지 다가간 적이 있어서, 기록 사이에서 넘었을 수 있습니다.")

    if ev.estimated:
        # 판정을 정한 규칙이 있으면 그 규칙의 이유만, 진행 중이면 추정이 섞인 규칙 전부
        relevant = [ch for ch in ev.checks if ch.rule == ev.decided_by] if ev.decided_by else ev.checks
        if ev.verdict == TARGET:
            relevant += [ch for ch in ev.checks if ch.rule == "min_trading_days"]
        why = [f"{ch.label}: {ch.notes[0]}" for ch in relevant if ch.estimated and ch.notes]
        if path.uncertain_until(ev.decided_at_ms) and path.uncertain_reason:
            why.append(path.uncertain_reason)
        c.append("결과에 어림한 값이 섞였습니다. " + " ".join(why))

    if path.points:
        n, gap = len(path.points), path.max_gap_ms / HOUR_MS
        c.append(f"자산 기록 {n}개, 간격은 최대 {gap:.0f}시간입니다. 기록 사이의 움직임은 보이지 않습니다.")
    if path.gross_flow > 0:
        how = ("넣고 뺀 돈은 빼고 손익만으로 곡선을 다시 그렸습니다." if path.mode == "actual"
               else "넣고 뺀 돈은 수익률 계산에서 뺐습니다(돈은 구간 가운데에 오갔다고 봅니다).")
        c.append(f"기간 중 넣고 뺀 돈(크기 합계 ${path.gross_flow:,.2f}, 순 ${path.net_flow:,.2f})이 있었습니다. {how}")
    if not path.complete:
        c.append("자산 기록이 조회 기간 전체를 덮지 않거나 받다가 실패한 데이터가 있습니다. 받은 부분만 평가했습니다.")
    c.extend(path.notes)

    if path.mode == "actual":
        c.append("평가 시작 = 첫 자산 기록 시각, 처음 금액 = 그때의 무기한선물 계좌 금액(안 닫은 손익 포함)입니다.")
    elif path.initial > 0:
        c.append(
            f"환산 계좌 ${path.initial:,.0f}로 평가 시작 시각에 시작해서, 이 지갑의 구간 수익률을 그대로 따라간다고 가정했습니다. "
            "실제로는 계좌 크기에 따라 포지션 크기·레버리지 한도가 달라 같은 수익률을 내지 못할 수 있습니다."
        )
    if program.account_model != "own_wallet":
        c.append(
            "이 회사 평가는 회사 계좌에서 하므로, 결과는 '이 지갑 기록이 그 조건이었다면'이라는 가정입니다. "
            "수수료·스왑·체결 가격도 다를 수 있습니다."
        )
    if program.verification != "custom":
        if program.min_trading_days is None:
            c.append("최소 거래일 조건이 그 회사 원문에 없어서 확인하지 않았습니다.")
        if program.time_limit_days is None:
            c.append("기한 조건이 그 회사 원문에 없어서 확인하지 않았습니다.")
    return ev


def _usd0(value: Decimal) -> str:
    return f"${value:,.0f}"


def skip_reason(program: Program, account_size: Decimal | None = None) -> str | None:
    """이 프로그램을 평가하지 않는 이유. 평가하면 None.

    사용 안 함(disabled)이거나, 가상 계좌 규모(account_size)를 주었는데 그 규모의 계좌를 팔지 않으면 뺀다.
    """
    if program.status != "enabled":
        return program.disabled_reason or "사용 안 함"
    if account_size is not None and program.verification != "custom" and account_size not in program.account_sizes_usd:
        sizes = ", ".join(_usd0(s) for s in program.account_sizes_usd)
        return f"{_usd0(account_size)} 계좌가 없습니다 (있는 크기: {sizes})"
    return None


def evaluate_all(db: RuleDB, path: EvalPath, programs=None) -> EvaluationReport:
    """사용하는(enabled) 프로그램 전부에 같은 곡선을 대입한다. 사용 안 함은 이유만 남긴다.

    가상 계좌 곡선이면 그 규모의 계좌를 파는 프로그램에만 대입한다.
    """
    results, skipped = [], []
    size = path.initial if path.mode == "scenario" else None
    for p in programs if programs is not None else db.programs:
        reason = skip_reason(p, size)
        if reason is not None:
            skipped.append((p.label, reason))
            continue
        results.append(evaluate(p, path, db.db_version))
    return EvaluationReport(db.db_version, path, results, skipped)
