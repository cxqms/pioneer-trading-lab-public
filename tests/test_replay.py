"""리플레이(날마다 새로 시작) 테스트. 전부 지어낸 숫자다."""

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from src.analytics.equity import EquityPoint, EquitySeries
from src.eligibility.engine import BREACH, PROGRESS, TARGET
from src.eligibility.replay import replay, replay_all, start_times
from src.eligibility.rules import custom_program, load_rules

H = 3_600_000
DAY = 24 * H
JAN1 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def make_series(values, times=None):
    """입출금 없는 자산 곡선. 손익 = 자산 − 첫 자산."""
    times = times or [JAN1 + 12 * H + i * DAY for i in range(len(values))]
    first = D(str(values[0]))
    return EquitySeries("perp", [EquityPoint(t, D(str(v)), D(str(v)) - first) for t, v in zip(times, values)])


def prog(**kw):
    return custom_program(profit_target_pct="10", max_loss_pct="6", daily_loss_pct=None, **kw)


# 날마다 12시 표본. 시작일마다 결과가 다르게 나오도록 지은 곡선
# 1일 시작: 2일 1110 ≥ 목표 1100 → 목표 먼저
# 2일 시작: 처음 1110, 최대 손실선 1043.4 → 3일 1040 → 위반 먼저
# 3일 시작: 처음 1040, 목표 1144 → 4일 1150 → 목표 먼저
# 4일 시작: 5일 1150 그대로 → 진행 중 (5일은 마지막 표본이라 시작하지 않음)
MIXED = [1000, 1110, 1040, 1150, 1150]


def test_start_times_are_first_sample_of_each_day():
    times = [JAN1 + 6 * H, JAN1 + 18 * H, JAN1 + DAY + 6 * H, JAN1 + DAY + 12 * H, JAN1 + 2 * DAY + 6 * H]
    series = make_series([1000] * 5, times)
    assert start_times(prog(), series) == [times[0], times[2]]  # 3일 표본은 마지막이라 뺌


def test_start_times_follow_the_program_reset_time():
    times = [JAN1 + 6 * H, JAN1 + DAY + 20 * 60_000, JAN1 + DAY + 40 * 60_000, JAN1 + 2 * DAY]
    series = make_series([1000] * 4, times)
    program = custom_program(profit_target_pct="10", max_loss_pct="6", daily_loss_pct="3", reset_time="00:30")
    assert start_times(program, series) == [times[0], times[2]]  # 00:20은 아직 1월 1일


def test_start_times_skip_empty_account():
    series = make_series([0, 0, 1000, 1010, 1020])
    assert start_times(prog(), series) == [JAN1 + 12 * H + 2 * DAY, JAN1 + 12 * H + 3 * DAY]


def test_replay_counts_each_start_day():
    summary = replay(prog(), make_series(MIXED), 100_000)
    assert [r.verdict for r in summary.runs] == [TARGET, BREACH, TARGET, PROGRESS]
    assert (summary.target_first, summary.breach_first, summary.in_progress, summary.inconclusive) == (2, 1, 1, 0)
    assert summary.decided == 3 and summary.target_share == D(2) / D(3)
    assert summary.median_days_to_target == 1.0 and summary.median_days_to_breach == 1.0
    assert summary.runs[1].path.start_ms == summary.runs[1].start_ms
    assert summary.runs[1].path.initial == D(100000)  # 시작마다 가상 계좌 규모로 새로 시작
    assert any("3번뿐" in c for c in summary.caveats)
    assert any("남은 날이 짧았던" in c for c in summary.caveats)
    assert any("합격률이 아닙니다" in c for c in summary.caveats)


def test_replay_verdicts_do_not_depend_on_account_size():
    series = make_series(MIXED)
    small, big = replay(prog(), series, 5_000), replay(prog(), series, 200_000)
    assert [r.verdict for r in small.runs] == [r.verdict for r in big.runs]
    assert [r.evaluation.decided_at_ms for r in small.runs] == [r.evaluation.decided_at_ms for r in big.runs]


def test_replay_with_no_usable_start():
    summary = replay(prog(), make_series([0, 0, 0]), 10_000)
    assert summary.runs == [] and summary.target_share is None
    assert summary.median_days_to_target is None
    assert any("시작할 수 있는 자산 기록이 없습니다" in c for c in summary.caveats)


def test_replay_all_skips_programs_without_that_size_and_disabled():
    db = load_rules()
    series = make_series(MIXED)
    summaries, skipped = replay_all(db, series, 200_000)
    assert len(summaries) == len(db.enabled_programs) - 1
    assert any("예시 회사 A 1단계 표준" in name and "$200,000 계좌가 없습니다" in why for name, why in skipped)

    off = replace(prog(), status="disabled", disabled_reason="출처 불명확")
    summaries, skipped = replay_all(db, series, 12_345, programs=[off, prog()])
    assert len(summaries) == 1 and skipped == [(off.label, "출처 불명확")]
    with pytest.raises(ValueError):
        replay(off, series, 10_000)
