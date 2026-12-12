"""평가 엔진 테스트. 전부 지어낸 숫자다."""

from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D

import pytest

from src.analytics.equity import EquityPoint, EquitySeries
from src.eligibility.engine import (
    BREACH,
    INCONCLUSIVE,
    PROGRESS,
    TARGET,
    VERDICTS,
    DayClock,
    EvalPath,
    PathPoint,
    evaluate,
    evaluate_all,
    path_for_account_size,
    path_from_series,
)
from src.eligibility.rules import OtherRule, ProfitTarget, custom_program, load_rules

H = 3_600_000
DAY = 24 * H
JAN1 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)  # 2026-01-01 00:00 UTC


def make_path(values, start=JAN1 + 6 * H, step=6 * H, times=None, **kw):
    """자산 값 목록 → 평가용 곡선. times를 주면 그 시각을 쓴다."""
    times = times or [start + i * step for i in range(len(values))]
    pts = [PathPoint(t, D(str(v))) for t, v in zip(times, values)]
    return EvalPath("actual", pts[0].equity if pts else D(0), pts, **kw)


def prog(daily="3", **kw):
    """수익 목표 10%, 최대 손실 6% 고정, 일일 손실 3%(리셋 시각 잔고 기준, 00:00 UTC)."""
    return custom_program(profit_target_pct="10", max_loss_pct="6", daily_loss_pct=daily, **kw)


# ── 네 가지 판정 ─────────────────────────────────────────


def test_target_observed_before_any_breach():
    ev = evaluate(prog(), make_path([1000, 1050, 1100]))
    assert ev.verdict == TARGET and ev.decided_by == "profit_target"
    assert ev.check("profit_target").event_value == D(1100)
    assert ev.estimated is False
    assert any("위반선에 닿았을 수" in c for c in ev.caveats)


def test_max_loss_breach():
    ev = evaluate(prog(daily=None), make_path([1000, 970, 940]))
    assert ev.verdict == BREACH and ev.decided_by == "max_loss"
    ml = ev.check("max_loss")
    assert ml.line == D(940) and ml.event_value == D(940) and ml.outcome == "breached"
    assert ev.estimated is False


def test_in_progress_when_nothing_observed():
    ev = evaluate(prog(), make_path([1000, 1010, 1020]))
    assert ev.verdict == PROGRESS and ev.decided_by is None
    assert any("위반을 보지 못했다" in c for c in ev.caveats)


def test_inconclusive_with_too_few_points_or_empty_account():
    assert evaluate(prog(), make_path([1000])).verdict == INCONCLUSIVE
    ev = evaluate(prog(), make_path([0, 10]))
    assert ev.verdict == INCONCLUSIVE and "0 이하" in ev.inconclusive_reason


def test_target_and_breach_in_same_sample_is_inconclusive():
    # 1일차 23시에 목표를 넘었지만 거래일이 1일뿐이라 인정 안 됨.
    # 2일차 06시: 거래일 2일 채움 + 자산 1150 ≥ 목표 1100, 그런데 일일 기준 1200의 3% 아래(1164 이하) → 둘 다
    program = replace(prog(), min_trading_days=2)
    times = [JAN1 + 18 * H, JAN1 + 23 * H, JAN1 + DAY + 6 * H]
    fills = (JAN1 + 19 * H, JAN1 + DAY + 1 * H)
    ev = evaluate(program, make_path([1000, 1200, 1150], times=times, fill_times_ms=fills))
    assert ev.verdict == INCONCLUSIVE
    assert ev.decided_at_ms == times[2]
    assert "어느 쪽이 먼저인지" in ev.inconclusive_reason


def test_evaluation_stops_at_first_decision():
    ev = evaluate(prog(daily=None), make_path([1000, 1100, 900]))
    assert ev.verdict == TARGET
    assert ev.check("max_loss").outcome == "clear"  # 목표 뒤의 900은 보지 않는다


# ── 일일 손실 ────────────────────────────────────────────


def test_daily_breach_uses_last_sample_before_reset_and_is_estimated():
    times = [JAN1 + 18 * H, JAN1 + 22 * H, JAN1 + DAY + 6 * H]
    ev = evaluate(prog(), make_path([1000, 1050, 1015], times=times))
    assert ev.verdict == BREACH and ev.decided_by == "daily_loss"
    assert ev.estimated is True
    day2 = ev.check("daily_loss").days[1]
    assert day2.day == "2026-01-02"
    assert day2.reference == D(1050) and day2.floor == D("1018.50")
    assert day2.reference_gap_hours == 2.0  # 22시 표본, 리셋 00시 → 2시간 앞
    assert day2.breached and day2.low == D(1015)
    assert any("어림한 값이 섞였습니다" in c and "그 시각 바로 전" in c for c in ev.caveats)


def test_first_day_reference_is_initial_and_exact():
    ev = evaluate(prog(), make_path([1000, 990, 975]))
    dl = ev.check("daily_loss")
    assert dl.days[0].reference == D(1000) and dl.days[0].reference_estimated is False
    assert dl.estimated is False and ev.verdict == PROGRESS
    assert dl.closest_margin_pct == D("0.5")  # 975 - 970 = 5 → 처음 자산의 0.5%p


def test_equity_reference_with_sample_exactly_at_reset_is_exact():
    program = prog(daily_reference="day_start_equity")
    times = [JAN1 + 18 * H, JAN1 + DAY, JAN1 + DAY + 6 * H]
    ev = evaluate(program, make_path([1000, 1050, 1040], times=times))
    day2 = ev.check("daily_loss").days[1]
    assert day2.reference == D(1050) and day2.reference_estimated is False
    assert ev.check("daily_loss").estimated is False


def test_reset_at_0030_puts_0020_sample_in_previous_day():
    clock = DayClock("00:30", "UTC")
    assert clock.start_ms(JAN1 + DAY + 20 * 60_000) == JAN1 + 30 * 60_000
    assert clock.start_ms(JAN1 + DAY + 40 * 60_000) == JAN1 + DAY + 30 * 60_000

    program = prog(reset_time="00:30")
    times = [JAN1 + 18 * H, JAN1 + DAY + 20 * 60_000, JAN1 + DAY + 40 * 60_000]
    days = evaluate(program, make_path([1000, 1005, 1001], times=times)).check("daily_loss").days
    assert [d.day for d in days] == ["2026-01-01", "2026-01-02"]
    assert days[0].samples == 2 and days[1].reference_ms == times[1]


def test_sample_exactly_at_reset_is_checked_as_previous_day_close():
    # 다음 리셋(1월 2일 00:00)에 딱 맞는 표본은 1월 1일 마감 값이다 → 1월 1일 선(970)으로 검사
    times = [JAN1 + 6 * H, JAN1 + DAY]
    ev = evaluate(prog(), make_path([1000, 960], times=times))
    assert ev.verdict == BREACH and ev.decided_by == "daily_loss"
    days = ev.check("daily_loss").days
    assert len(days) == 1 and days[0].day == "2026-01-01" and days[0].breached


def test_days_without_samples_are_reported():
    times = [JAN1 + 6 * H, JAN1 + 3 * DAY + 6 * H]  # 2일·3일은 표본 없음
    dl = evaluate(prog(), make_path([1000, 1001], times=times)).check("daily_loss")
    assert any("자산 기록이 하나도 없는 날이 2일" in n for n in dl.notes)


# ── 추정·경고 ────────────────────────────────────────────


def test_near_miss_warns_that_line_may_have_been_crossed():
    ev = evaluate(prog(daily=None), make_path([1000, 945, 1000]))
    assert ev.verdict == PROGRESS
    assert any("최대 손실선까지 0.50%p" in c for c in ev.caveats)


def test_unstated_target_measure_makes_target_estimated():
    program = replace(prog(), profit_target=ProfitTarget(D(10), "unstated"))
    ev = evaluate(program, make_path([1000, 1100]))
    assert ev.verdict == TARGET and ev.estimated is True
    assert any("잔고로 재는지 자산으로 재는지 없어서" in c for c in ev.caveats)


def test_unchecked_rules_prevent_pass_wording():
    program = replace(prog(), other_rules=(OtherRule("레버리지 상한", "종목별", False), OtherRule("x", "y", True)))
    ev = evaluate(program, make_path([1000, 1100]))
    assert ev.unchecked_rules == ["레버리지 상한"]
    assert any("통과했다고 보지 않습니다" in c for c in ev.caveats)


def test_trailing_max_loss_follows_observed_peak():
    program = prog(daily=None, max_loss_type="trailing_intraday")
    ev = evaluate(program, make_path([1000, 1080, 1010]))
    ml = ev.check("max_loss")
    assert ev.verdict == BREACH and ml.line == D(1020)  # 최고 1080 − 처음 자산의 6%(60)
    assert ev.estimated is True


def test_time_limit_breach_at_deadline():
    program = replace(prog(daily=None), time_limit_days=1)
    path = make_path([1000, 1010, 1020], step=18 * H)
    ev = evaluate(program, path)
    assert ev.verdict == BREACH and ev.decided_by == "time_limit"
    assert ev.decided_at_ms == path.start_ms + DAY


@pytest.mark.parametrize("fill_times", [None, (JAN1 + 7 * H,)])
def test_missing_fills_cannot_hide_a_loss_on_the_first_of_five_days(fill_times):
    path = make_path([100, 111, 89], step=H, fill_times_ms=fill_times, fills_partial=True)
    ev = evaluate(custom_program("10", "10", None, min_trading_days=5), path)
    assert (ev.verdict, ev.decided_by, ev.decided_at_ms) == (BREACH, "max_loss", path.start_ms + 2 * H)


def test_missing_fills_use_program_reset_for_possible_trading_days():
    # 뉴욕 17시 리셋은 이날 UTC 22시. UTC 자정이나 경과 24시간을 쓰면 시점이 달라진다.
    times = [JAN1 + 20 * H, JAN1 + 21 * H, JAN1 + 22 * H]
    path = make_path([100, 111, 112], times=times, fill_times_ms=(), fills_partial=True)
    program = prog(daily=None, min_trading_days=2, reset_time="17:00", reset_timezone="America/New_York")
    ev = evaluate(program, path)
    assert (ev.verdict, ev.decided_at_ms, ev.estimated) == (TARGET, times[-1], True)


@pytest.mark.parametrize(("value", "verdict", "cause"), [
    (100, BREACH, "time_limit"),
    (110, TARGET, "profit_target"),
    (94, BREACH, "max_loss"),
])
def test_exact_deadline_checks_price_then_time_limit(value, verdict, cause):
    path = make_path([100, value], step=DAY)
    ev = evaluate(prog(daily=None, time_limit_days=1), path)
    assert (ev.verdict, ev.decided_by, ev.decided_at_ms) == (verdict, cause, path.start_ms + DAY)


def test_min_days_without_fills_is_not_checked_and_estimated():
    program = replace(prog(), min_trading_days=3)
    ev = evaluate(program, make_path([1000, 1100], step=2 * DAY))
    assert ev.verdict == TARGET and ev.estimated is True
    assert ev.check("min_trading_days").outcome == "not_checked"


def test_partial_fills_still_prove_enough_trading_days():
    # Day 15: 빠진 체결은 거래한 날을 늘릴 뿐 줄이지 않는다 → 확인된 날만으로 기준을 넘으면 충족이 관측된 것
    times = [JAN1 + 6 * H, JAN1 + DAY + 6 * H, JAN1 + DAY + 12 * H]
    fills = (JAN1 + 7 * H, JAN1 + DAY + 7 * H)  # 확인된 거래일 2일
    path = make_path([1000, 1050, 1110], times=times, fill_times_ms=fills, fills_partial=True)
    ev = evaluate(prog(daily=None, min_trading_days=2), path)
    assert ev.verdict == TARGET and ev.decided_at_ms == times[2]
    assert ev.estimated is False
    days = ev.check("min_trading_days")
    assert days.outcome == "hit" and days.estimated is False
    assert any("확인된 날만" in n for n in days.notes)


def test_partial_fills_short_of_minimum_days_stay_unknown():
    # 확인된 날이 기준보다 적으면 '안 채움'이 아니라 '확인 못 함'(빠진 체결에 거래한 날이 더 있을 수 있다)
    times = [JAN1 + 6 * H, JAN1 + 2 * DAY + 6 * H]
    path = make_path([1000, 1110], times=times, fill_times_ms=(JAN1 + 7 * H,), fills_partial=True)
    ev = evaluate(prog(daily=None, min_trading_days=3), path)
    assert ev.verdict == TARGET and ev.estimated is True
    days = ev.check("min_trading_days")
    assert days.outcome == "not_checked" and days.estimated is True
    assert any("확인된 날은 1일" in n for n in days.notes)


def test_partial_fills_count_only_days_before_the_target():
    # 첫날에는 2거래일이 불가능하고, 이튿날 확인된 체결이 있으면 그때 목표 도달이다.
    times = [JAN1 + 6 * H, JAN1 + 12 * H, JAN1 + DAY + 12 * H]
    fills = (JAN1 + 7 * H, JAN1 + DAY + 7 * H)
    path = make_path([1000, 1110, 1120], times=times, fill_times_ms=fills, fills_partial=True)
    ev = evaluate(prog(daily=None, min_trading_days=2), path)
    assert ev.verdict == TARGET and ev.decided_at_ms == times[2] and ev.estimated is False
    assert ev.check("min_trading_days").outcome == "hit"


def test_progress_is_not_estimated_when_partial_fills_already_meet_the_days():
    times = [JAN1 + 6 * H, JAN1 + DAY + 6 * H, JAN1 + 2 * DAY + 6 * H]
    fills = (JAN1 + 7 * H, JAN1 + DAY + 7 * H)
    path = make_path([1000, 1020, 1030], times=times, fill_times_ms=fills, fills_partial=True)
    ev = evaluate(prog(daily=None, min_trading_days=2), path)
    assert ev.verdict == PROGRESS and ev.estimated is False


def test_partial_flag_is_carried_into_paths():
    series = EquitySeries("perp", [EquityPoint(JAN1, D("1000"), D("0")), EquityPoint(JAN1 + DAY, D("1100"), D("100"))])
    for path in (path_from_series(series, fill_times_ms=(JAN1,), fills_partial=True),
                 path_for_account_size(series, D("5000"), fill_times_ms=(JAN1,), fills_partial=True)):
        assert path.fills_partial is True and path.fill_times_ms == (JAN1,)


def test_firm_account_assumption_is_stated():
    db = load_rules()
    firm = evaluate(db.enabled_programs[0], make_path([1000, 1010]))
    own = evaluate(prog(), make_path([1000, 1010]))
    assert any("그 조건이었다면" in c for c in firm.caveats)
    assert not any("그 조건이었다면" in c for c in own.caveats)


# ── 평가용 곡선 ──────────────────────────────────────────


def test_path_from_series_removes_deposits():
    series = EquitySeries("perp", [
        EquityPoint(JAN1, D(1000), D(0)),
        EquityPoint(JAN1 + 12 * H, D(2100), D(100), D(1000)),  # 1000 입금
        EquityPoint(JAN1 + 24 * H, D(2050), D(50), D(0)),
    ])
    path = path_from_series(series)
    assert path.initial == D(1000)
    assert [p.equity for p in path.points] == [D(1000), D(1100), D(1050)]
    assert path.gross_flow == D(1000)
    assert [p.uncertain for p in path.points] == [False, True, True]  # 입금 뒤 표본부터 흔들림

    ev = evaluate(prog(daily=None), path)
    assert ev.verdict == TARGET and ev.estimated is True
    assert any("넣고 뺀 돈" in c for c in ev.caveats)


def test_path_window_and_coverage():
    series = EquitySeries("perp", [EquityPoint(JAN1 + i * DAY, D(1000 + i), D(i)) for i in range(6)])
    path = path_from_series(series, start_ms=JAN1 - 3 * DAY, end_ms=JAN1 + 3 * DAY)
    assert [p.time_ms for p in path.points] == [JAN1 + i * DAY for i in range(4)]
    assert path.complete is False and any("앞쪽" in n for n in path.notes)
    assert path_from_series(series, start_ms=JAN1, end_ms=JAN1 + 5 * DAY).complete is True
    assert path_from_series(series, start_ms=JAN1, end_ms=JAN1 + 5 * DAY, data_complete=False).complete is False


def test_empty_perp_account_at_start_is_skipped():
    series = EquitySeries("perp", [
        EquityPoint(JAN1, D(0), D(0)),
        EquityPoint(JAN1 + 12 * H, D(500), D(0), D(500)),  # 첫 입금
        EquityPoint(JAN1 + 24 * H, D(560), D(60)),
    ])
    path = path_from_series(series)
    assert path.initial == D(500) and path.start_ms == JAN1 + 12 * H
    assert path.gross_flow == 0  # 첫 입금은 시작 전이라 입출금으로 세지 않는다
    assert any("비어 있어" in n for n in path.notes)
    assert evaluate(prog(), path).verdict == TARGET  # 560 ≥ 550


def test_perp_account_always_empty_is_inconclusive_with_reason():
    series = EquitySeries("perp", [EquityPoint(JAN1 + i * H, D(0), D(0)) for i in range(3)])
    ev = evaluate(prog(), path_from_series(series))
    assert ev.verdict == INCONCLUSIVE and "무기한선물 계좌 금액이 0" in ev.inconclusive_reason


def test_empty_window_gives_inconclusive():
    series = EquitySeries("perp", [EquityPoint(JAN1, D(1000), D(0))])
    path = path_from_series(series, start_ms=JAN1 + DAY)
    assert path.points == [] and not path.complete
    assert evaluate(prog(), path).verdict == INCONCLUSIVE


# ── 규칙 DB 전체 ─────────────────────────────────────────


def test_disabled_program_is_not_evaluated():
    db = load_rules()
    off = replace(prog(), status="disabled", disabled_reason="출처 불명확")
    with pytest.raises(ValueError):
        evaluate(off, make_path([1000, 1010]))
    report = evaluate_all(db, make_path([1000, 1010]), programs=[off, prog()])
    assert len(report.results) == 1 and report.skipped == [(off.label, "출처 불명확")]


def test_every_enabled_program_in_rule_db_evaluates():
    db = load_rules()
    report = evaluate_all(db, make_path([1000, 1050, 1130]))  # 13% 상승, 같은 날
    assert len(report.results) == len(db.enabled_programs)
    for ev in report.results:
        assert ev.verdict in VERDICTS and ev.db_version == db.db_version
        assert ev.verdict == TARGET  # 모든 목표(9~12%)가 13%보다 낮다
        # 예시 회사 A는 수익 목표 측정 기준이 안내에 없어 추정, 예시 회사 B는 자산 기준이라 추정 아님
        assert ev.estimated is ev.program_id.startswith("sample-a")
        assert ev.unchecked_rules  # 레버리지·종목 등


def test_flows_after_the_decision_do_not_make_it_estimated():
    series = EquitySeries("perp", [
        EquityPoint(JAN1, D(1000), D(0)),
        EquityPoint(JAN1 + 12 * H, D(930), D(-70)),  # 최대 손실선 940 아래 → 위반
        EquityPoint(JAN1 + 24 * H, D(5930), D(-70), D(5000)),  # 위반 뒤 큰 입금
    ])
    ev = evaluate(prog(daily=None), path_from_series(series))
    assert ev.verdict == BREACH and ev.estimated is False


# ── 가상 계좌 시나리오 (Day 10) ──────────────────────────


def test_scenario_follows_return_index_not_dollars():
    series = EquitySeries("perp", [
        EquityPoint(JAN1, D(1000), D(0)),
        EquityPoint(JAN1 + 12 * H, D(2100), D(100), D(1000)),  # 1000 입금, 수익률 100 / (1000 + 500)
        EquityPoint(JAN1 + 24 * H, D(2310), D(310)),  # 수익률 210 / 2100 = 10%
    ])
    path = path_for_account_size(series, "100000")
    assert path.mode == "scenario" and path.initial == D(100000)
    values = [p.equity.quantize(D("0.01")) for p in path.points]
    assert values == [D("100000.00"), D("106666.67"), D("117333.33")]
    assert [p.uncertain for p in path.points] == [False, True, False]  # 입금이 그 구간 자산의 10% 이상

    ev = evaluate(prog(daily=None), path)
    assert ev.verdict == TARGET and ev.estimated is True  # 목표 전 구간에 큰 입금
    assert any("구간 가운데" in c for c in ev.caveats)
    assert any("환산 계좌 $100,000" in c for c in ev.caveats)


def test_scenario_verdict_is_the_same_for_every_account_size():
    series = EquitySeries("perp", [
        EquityPoint(JAN1, D(1000), D(0)),
        EquityPoint(JAN1 + 12 * H, D(1050), D(50)),
        EquityPoint(JAN1 + 30 * H, D(960), D(-40)),  # 다음 날 06시, 기준 1050의 3% 아래 → 일일 손실
    ])
    small = evaluate(prog(), path_for_account_size(series, 10_000))
    big = evaluate(prog(), path_for_account_size(series, 100_000))
    assert small.verdict == big.verdict == BREACH
    assert small.decided_by == big.decided_by == "daily_loss"
    assert small.decided_at_ms == big.decided_at_ms
    assert big.check("profit_target").line == small.check("profit_target").line * 10
    assert small.estimated is True and not path_for_account_size(series, 10_000).uncertain_until(None)  # 일일 기준값 때문


def test_scenario_loss_beyond_principal_becomes_zero_and_stops():
    series = EquitySeries("perp", [
        EquityPoint(JAN1, D(1000), D(0)),
        EquityPoint(JAN1 + 12 * H, D(0), D(-1000)),  # 원금을 다 잃음
        EquityPoint(JAN1 + 24 * H, D(500), D(-1000), D(500)),
    ])
    path = path_for_account_size(series, 50_000)
    assert [p.equity for p in path.points] == [D(50000), D(0)]
    assert any("금액 0으로" in n for n in path.notes)
    ev = evaluate(prog(daily=None), path)
    assert ev.verdict == BREACH and ev.decided_by == "max_loss"


def test_scenario_stops_when_return_cannot_be_defined():
    series = EquitySeries("perp", [
        EquityPoint(JAN1, D(1000), D(0)),
        EquityPoint(JAN1 + 12 * H, D(0), D(0), D(-1000)),  # 전부 출금
        EquityPoint(JAN1 + 24 * H, D(-10), D(-10)),  # 빈 계좌에서 손익 → 비율을 정할 수 없음
    ])
    path = path_for_account_size(series, 50_000)
    assert len(path.points) == 2 and path.complete is False
    assert any("0 이하라 수익률을 계산할 수 없어" in n for n in path.notes)


def test_scenario_skips_programs_without_that_account_size():
    db = load_rules()
    series = EquitySeries("perp", [EquityPoint(JAN1 + i * H, D(1000 + i), D(i)) for i in range(3)])
    report = evaluate_all(db, path_for_account_size(series, 200_000))
    skipped = dict(report.skipped)
    assert "예시 회사 A 1단계 표준 · 평가" in skipped and "$200,000 계좌가 없습니다" in skipped["예시 회사 A 1단계 표준 · 평가"]
    assert len(report.results) == len(db.enabled_programs) - 1
    assert len(evaluate_all(db, path_for_account_size(series, 100_000)).results) == len(db.enabled_programs)
    # 사용자 지정 조건은 어떤 규모든 평가한다
    assert len(evaluate_all(db, path_for_account_size(series, 12_345), programs=[prog()]).results) == 1


def test_scenario_with_empty_perp_account_is_inconclusive():
    series = EquitySeries("perp", [EquityPoint(JAN1 + i * H, D(0), D(0)) for i in range(3)])
    ev = evaluate(prog(), path_for_account_size(series, 10_000))
    assert ev.verdict == INCONCLUSIVE and "무기한선물 계좌 금액이 0" in ev.inconclusive_reason


def test_account_size_must_be_positive():
    series = EquitySeries("perp", [EquityPoint(JAN1, D(1000), D(0))])
    with pytest.raises(ValueError):
        path_for_account_size(series, 0)


# ── 사용자 지정 하루 경계 (Day 12) ───────────────────────

UTC = timezone.utc


def utc_ms(*args):
    return int(datetime(*args, tzinfo=UTC).timestamp() * 1000)


def test_new_york_clock_dst_end_makes_a_25_hour_day():
    # 2026-11-01(일) 서머타임 끝: 17:00 뉴욕 = 10-31 21:00 UTC, 11-01 22:00 UTC
    clock = DayClock("17:00", "America/New_York")
    assert clock.start_ms(utc_ms(2026, 10, 31, 21, 30)) == utc_ms(2026, 10, 31, 21)
    assert clock.start_ms(utc_ms(2026, 11, 1, 21, 30)) == utc_ms(2026, 10, 31, 21)  # 뉴욕 16:30, 아직 전날
    assert clock.start_ms(utc_ms(2026, 11, 1, 22, 30)) == utc_ms(2026, 11, 1, 22)
    assert utc_ms(2026, 11, 1, 22) - utc_ms(2026, 10, 31, 21) == 25 * H


def test_new_york_clock_dst_start_makes_a_23_hour_day():
    # 2026-03-08(일) 서머타임 시작: 17:00 뉴욕 = 03-07 22:00 UTC, 03-08 21:00 UTC
    clock = DayClock("17:00", "America/New_York")
    assert clock.start_ms(utc_ms(2026, 3, 8, 20, 30)) == utc_ms(2026, 3, 7, 22)
    assert clock.start_ms(utc_ms(2026, 3, 8, 21, 30)) == utc_ms(2026, 3, 8, 21)
    assert utc_ms(2026, 3, 8, 21) - utc_ms(2026, 3, 7, 22) == 23 * H


def test_trailing_eod_keeps_custom_reset_without_daily_loss():
    # 일일 손실을 껐어도 뉴욕 17:00 마감을 하루 경계로 써야 한다.
    times = [
        utc_ms(2026, 1, 5, 15),  # 뉴욕 10:00, 시작 1000
        utc_ms(2026, 1, 5, 21),  # 뉴욕 16:00, 마감 전 최고 1080
        utc_ms(2026, 1, 5, 23),  # 뉴욕 18:00 = 새 날(UTC로는 아직 1월 5일) → 마감 최고 1080, 선 1020
        utc_ms(2026, 1, 6, 2),   # 1015 ≤ 1020 → 위반
    ]
    path = make_path([1000, 1080, 1060, 1015], times=times)
    ny = custom_program("10", "6", None, max_loss_type="trailing_eod", reset_time="17:00", reset_timezone="America/New_York")
    ev = evaluate(ny, path)
    assert ev.verdict == BREACH and ev.decided_by == "max_loss"
    assert ev.check("max_loss").line == D(1020)
    # UTC 00:00 경계였다면 1월 6일에 넘어가며 마감 값이 1060 → 선 1000 → 위반 아님 (엔진이 예전처럼 UTC로 돌아가면 이 판정)
    utc = custom_program("10", "6", None, max_loss_type="trailing_eod")
    assert evaluate(utc, path).verdict == PROGRESS


def test_trading_days_follow_custom_reset_without_daily_loss():
    # 뉴욕 17:00 경계면 1월 5일 16:00과 20:00 체결은 서로 다른 날(UTC로는 같은 날)
    program = custom_program("10", "6", None, reset_time="17:00", reset_timezone="America/New_York", min_trading_days=2)
    times = [utc_ms(2026, 1, 5, 14), utc_ms(2026, 1, 6, 3)]
    fills = (utc_ms(2026, 1, 5, 21), utc_ms(2026, 1, 6, 1))  # 뉴욕 16:00, 20:00
    ev = evaluate(program, make_path([1000, 1100], times=times, fill_times_ms=fills))
    assert ev.verdict == TARGET
    assert ev.check("min_trading_days").outcome == "hit"


def test_balance_reference_is_estimated_even_with_sample_at_reset():
    times = [JAN1 + 18 * H, JAN1 + DAY, JAN1 + DAY + 6 * H]
    values = [1000, 1050, 1040]
    equity = evaluate(prog(daily_reference="day_start_equity"), make_path(values, times=times))
    balance = evaluate(prog(daily_reference="day_start_balance"), make_path(values, times=times))
    higher = evaluate(prog(daily_reference="day_start_higher"), make_path(values, times=times))
    assert equity.check("daily_loss").days[1].reference_estimated is False
    assert balance.check("daily_loss").days[1].reference_estimated is True  # 실제 잔고 데이터가 없다
    assert higher.check("daily_loss").days[1].reference_estimated is True
    assert balance.estimated is True and equity.estimated is False


def test_custom_program_has_no_firm_or_missing_rule_caveats():
    ev = evaluate(prog(), make_path([1000, 1010]))
    assert not any("그 조건이었다면" in c or "원문에 없어" in c for c in ev.caveats)


# ── Day 14 QA: 경계값과 README에 없던 동작 ─────────────────


def test_exact_lines_count_and_one_cent_inside_does_not():
    # 선에 닿으면(같으면) 도달·위반, 1센트 안쪽이면 아무 일도 없다. 규칙 원문: "한도에 닿으면" 위반.
    p = prog(daily_reference="day_start_equity")
    assert evaluate(p, make_path([1000, 970])).decided_by == "daily_loss"  # 첫날 위반선 = 1000 − 3%
    assert evaluate(p, make_path([1000, "970.01"])).verdict == PROGRESS
    assert evaluate(p, make_path([1000, 1030, "1099.99"])).verdict == PROGRESS  # 목표선 1100 바로 아래
    no_daily = prog(daily=None)
    assert evaluate(no_daily, make_path([1000, "940.01"])).verdict == PROGRESS  # 최대 손실선 940 바로 위
    trailing = prog(daily=None, max_loss_type="trailing_intraday")
    ev = evaluate(trailing, make_path([1000, 1050, 990]))  # 최고 1050 − 60 = 990
    assert ev.decided_by == "max_loss" and ev.check("max_loss").line == D(990)


def test_two_breaches_in_one_sample_name_the_one_that_is_not_estimated():
    # 같은 표본에서 최대 손실·일일 손실이 함께 걸리면 추정이 아닌 쪽 이름, 둘 다 같으면 최대 손실
    both_exact = evaluate(prog(daily_reference="day_start_equity"), make_path([1000, 940]))
    assert (both_exact.decided_by, both_exact.estimated) == ("max_loss", False)
    trailing = prog(daily_reference="day_start_equity", max_loss_type="trailing_intraday")  # 따라 올라감 = 추정
    ev = evaluate(trailing, make_path([1000, 940]))
    assert (ev.verdict, ev.decided_by, ev.estimated) == (BREACH, "daily_loss", False)


def test_trading_day_counts_from_that_days_first_fill():
    # 최소 2거래일: 둘째 날 첫 체결(15시) 전에 목표선 위였던 12시 표본은 인정하지 않고, 18시 표본에서 목표 도달
    times = [JAN1 + 6 * H, JAN1 + 12 * H, JAN1 + DAY + 12 * H, JAN1 + DAY + 18 * H]
    path = make_path([1000, 1050, 1110, 1120], times=times, fill_times_ms=(JAN1 + 10 * H, JAN1 + DAY + 15 * H))
    ev = evaluate(prog(daily=None, min_trading_days=2), path)
    assert (ev.verdict, ev.decided_at_ms) == (TARGET, JAN1 + DAY + 18 * H)


def test_scenario_continues_through_an_empty_account_with_no_pnl():
    # 계좌를 비웠다가(출금) 다시 채운(입금) 사이에 손익이 없으면 수익률 0으로 보고 계속 간다
    t = [JAN1 + i * DAY for i in range(5)]
    series = EquitySeries("perp", [
        EquityPoint(t[0], D(1000), D(0)),
        EquityPoint(t[1], D(0), D(0), flow=D(-1000)),
        EquityPoint(t[2], D(0), D(0)),
        EquityPoint(t[3], D(1000), D(0), flow=D(1000)),
        EquityPoint(t[4], D(1100), D(100)),
    ])
    path = path_for_account_size(series, 10_000)
    assert [p.equity for p in path.points] == [D(10000)] * 4 + [D(11000)]
    assert [p.uncertain for p in path.points] == [False, True, False, True, False]
    assert path.complete is True


@pytest.mark.parametrize(("reset", "start", "end", "expected"), [
    ("01:30", utc_ms(2026, 11, 1, 4), utc_ms(2026, 11, 1, 6, 15), TARGET),
    ("02:30", utc_ms(2026, 3, 8, 5), utc_ms(2026, 3, 8, 7, 15), PROGRESS),
])
def test_partial_fills_use_actual_reset_instant_on_dst_transition(reset, start, end, expected):
    program = prog(daily=None, min_trading_days=2, reset_time=reset, reset_timezone="America/New_York")
    path = make_path([100, 111], times=[start, end], fill_times_ms=(), fills_partial=True)
    assert evaluate(program, path).verdict == expected


def test_deadline_at_daily_reset_does_not_report_missing_day():
    path = make_path([100, 100], start=JAN1, step=DAY)
    ev = evaluate(prog(time_limit_days=1), path)
    assert (ev.verdict, ev.decided_at_ms) == (BREACH, JAN1 + DAY)
    assert not any("자산 기록이 하나도 없는 날" in note for note in ev.check("daily_loss").notes)
