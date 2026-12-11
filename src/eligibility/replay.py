"""리플레이 (Day 11): 조회 구간 안에서 날마다 한 번씩 평가를 새로 시작했다면.

engine.evaluate()는 곡선의 첫 표본에서 평가를 한 번만 시작한다. 그런데 판정은 언제 시작했느냐에
크게 좌우된다. 리플레이는 각 프로그램의 리셋 시각 기준으로 날마다 첫 표본에서 평가를 새로 시작해
그 결과를 모은다.

- 곡선은 가상 계좌(수익률, engine.path_for_account_size)만 쓴다. 실제 기록은 입출금 왜곡이 있고,
  가상 계좌는 규모와 상관없이 판정이 같다.
- '목표 먼저 비율' = 결론 난 시작(목표 먼저 + 위반 먼저) 중 목표가 먼저인 비율.
  끝까지 결론이 안 난 시작은 남은 날이 짧았던 것이라 비율에서 빼고 개수만 보여 준다.
- 시작끼리 기간이 겹친다. 독립된 시도가 아니며, 지난 기록의 관측일 뿐 앞으로의 확률이 아니다.
"""

from __future__ import annotations

import statistics
from dataclasses import dataclass, field
from decimal import Decimal

from src.analytics.equity import EquitySeries
from src.eligibility.engine import (
    BREACH,
    DAY_MS,
    HOUR_MS,
    INCONCLUSIVE,
    PROGRESS,
    TARGET,
    EvalPath,
    Evaluation,
    clock_for,
    evaluate,
    path_for_account_size,
    skip_reason,
)
from src.eligibility.rules import Program, RuleDB

MIN_DECIDED = 10  # 결론 난 시작이 이보다 적으면 비율을 믿기 어렵다고 경고


@dataclass
class ReplayRun:
    start_ms: int
    evaluation: Evaluation
    path: EvalPath  # 그 시작의 평가용 곡선 (판정 과정 그래프용)

    @property
    def verdict(self) -> str:
        return self.evaluation.verdict

    @property
    def days_to_decision(self) -> float | None:
        ev = self.evaluation
        if ev.decided_at_ms is None or ev.start_ms is None:
            return None
        return (ev.decided_at_ms - ev.start_ms) / DAY_MS


@dataclass
class ReplaySummary:
    program_id: str
    program_label: str
    account_size: Decimal
    runs: list[ReplayRun]
    caveats: list[str] = field(default_factory=list)

    def _count(self, verdict: str) -> int:
        return sum(1 for r in self.runs if r.verdict == verdict)

    @property
    def target_first(self) -> int:
        return self._count(TARGET)

    @property
    def breach_first(self) -> int:
        return self._count(BREACH)

    @property
    def in_progress(self) -> int:
        return self._count(PROGRESS)

    @property
    def inconclusive(self) -> int:
        return self._count(INCONCLUSIVE)

    @property
    def decided(self) -> int:
        return self.target_first + self.breach_first

    @property
    def target_share(self) -> Decimal | None:
        """결론 난 시작 중 목표가 먼저인 비율(0~1). 결론 난 시작이 없으면 None."""
        return Decimal(self.target_first) / Decimal(self.decided) if self.decided else None

    @property
    def estimated_runs(self) -> int:
        return sum(1 for r in self.runs if r.evaluation.estimated)

    def _median_days(self, verdict: str) -> float | None:
        days = [r.days_to_decision for r in self.runs if r.verdict == verdict and r.days_to_decision is not None]
        return statistics.median(days) if days else None

    @property
    def median_days_to_target(self) -> float | None:
        return self._median_days(TARGET)

    @property
    def median_days_to_breach(self) -> float | None:
        return self._median_days(BREACH)


def start_times(program: Program, series: EquitySeries, start_ms: int | None = None, end_ms: int | None = None) -> list[int]:
    """리셋 시각 기준 날마다 첫 표본의 시각.

    Perp 계좌가 비어 있는(자산 0) 표본에서는 시작하지 않는다. 구간의 마지막 표본은 그 뒤가 없어 빼고.
    """
    pts = [
        p for p in series.points
        if (start_ms is None or p.time_ms >= start_ms) and (end_ms is None or p.time_ms <= end_ms)
    ]
    clock = clock_for(program)
    out, seen = [], set()
    for p in pts[:-1]:
        if p.account_value <= 0:
            continue
        day = clock.start_ms(p.time_ms)
        if day not in seen:
            seen.add(day)
            out.append(p.time_ms)
    return out


def replay(
    program: Program,
    series: EquitySeries,
    account_size: Decimal | str | int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    *,
    data_complete: bool = True,
    fill_times_ms: tuple[int, ...] | None = None,
    fills_partial: bool = False,
    db_version: str | None = None,
) -> ReplaySummary:
    """프로그램 하나를 날마다 새로 시작해 평가한다."""
    if program.status != "enabled":
        raise ValueError(f"평가에 쓰지 않는 규칙입니다: {program.id} ({program.disabled_reason})")
    size = Decimal(str(account_size))
    runs = []
    for s in start_times(program, series, start_ms, end_ms):
        path = path_for_account_size(series, size, s, end_ms, data_complete=data_complete,
                                     fill_times_ms=fill_times_ms, fills_partial=fills_partial)
        runs.append(ReplayRun(s, evaluate(program, path, db_version), path))
    summary = ReplaySummary(program.id, program.label, size, runs)
    summary.caveats = _caveats(summary, series, start_ms, end_ms)
    return summary


def _caveats(summary: ReplaySummary, series: EquitySeries, start_ms: int | None, end_ms: int | None) -> list[str]:
    c: list[str] = []
    if not summary.runs:
        c.append("시작할 수 있는 자산 기록이 없습니다(무기한선물 계좌가 계속 비어 있거나 기록이 1개뿐).")
        return c
    if summary.decided < MIN_DECIDED:
        c.append(f"결론이 난 시작이 {summary.decided}번뿐이라 비율을 믿기 어렵습니다.")
    c.append(
        f"시작 {len(summary.runs)}번은 기간이 서로 겹쳐 독립된 시도가 아닙니다. "
        "크게 벌거나 잃은 하루가 여러 시작에 반복해서 세어집니다."
    )
    c.append("지난 기록에서 본 결과일 뿐, 앞으로 합격할 확률이나 실제 프랍펌 합격률이 아닙니다.")
    if summary.in_progress:
        c.append(f"끝까지 결론이 안 난 시작 {summary.in_progress}번은 남은 날이 짧았던 것이라 비율에서 뺐습니다.")
    if summary.inconclusive:
        c.append(f"판단할 수 없는 시작 {summary.inconclusive}번도 비율에서 뺐습니다.")
    if summary.estimated_runs:
        c.append(
            f"{summary.estimated_runs}번은 결과에 어림한 값이 섞였습니다(일일 손실 기준값, 넣고 뺀 돈 등). "
            "이유는 시작한 날마다 과정에서 볼 수 있습니다."
        )
    times = [p.time_ms for p in series.points
             if (start_ms is None or p.time_ms >= start_ms) and (end_ms is None or p.time_ms <= end_ms)]
    gap = max((b - a for a, b in zip(times, times[1:])), default=0) / HOUR_MS
    c.append(f"자산 기록 간격이 최대 {gap:.0f}시간이라, 걸린 날은 그 단위로 대략입니다.")
    c.append(f"환산 계좌(수익률) 기준입니다. 계좌 크기(${summary.account_size:,.0f})를 바꿔도 결과는 같습니다.")
    return c


def replay_all(
    db: RuleDB,
    series: EquitySeries,
    account_size: Decimal | str | int,
    start_ms: int | None = None,
    end_ms: int | None = None,
    programs=None,
    **kwargs,
) -> tuple[list[ReplaySummary], list[tuple[str, str]]]:
    """평가하는 프로그램 전부를 리플레이한다. 빼는 프로그램은 (이름, 이유)로 돌려준다."""
    size = Decimal(str(account_size))
    summaries, skipped = [], []
    for p in programs if programs is not None else db.programs:
        reason = skip_reason(p, size)
        if reason is not None:
            skipped.append((p.label, reason))
            continue
        summaries.append(replay(p, series, size, start_ms, end_ms, db_version=db.db_version, **kwargs))
    return summaries, skipped
