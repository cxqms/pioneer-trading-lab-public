"""Day 14 독립 점검 도구(scripts/independent_eval.py, scripts/verify_eligibility.py)가 제대로 도는지. 전부 지어낸 숫자다."""

import ast
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal as D
from pathlib import Path

import scripts.independent_eval as ind
import scripts.verify_eligibility as ve
from src.analytics.equity import EquityPoint
from src.eligibility.rules import custom_program, load_rules
from src.hyperliquid.collector import RawSnapshot
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS

H, DAY = 3_600_000, 86_400_000
JAN1 = int(datetime(2026, 1, 1, tzinfo=timezone.utc).timestamp() * 1000)


def curve(values, step=6 * H, start=JAN1 + 6 * H):
    pts = [ind.Point(start + i * step, D(str(v))) for i, v in enumerate(values)]
    return ind.Curve("actual", pts[0].equity, pts)


def prog(daily="3", **kw):
    return custom_program("10", "6", daily, **kw)


def test_independent_calculator_does_not_use_engine_code():
    tree = ast.parse(Path(ind.__file__).read_text())
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    imported |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m and m.startswith("src") for m in imported), imported


def test_independent_verdicts_on_hand_made_curves():
    assert ind.evaluate(prog(), curve([1000, 1050, 1100])).verdict == ind.TARGET
    ml = ind.evaluate(prog(daily=None), curve([1000, 970, 940]))
    assert (ml.verdict, ml.decided_by, ml.max_loss_line) == (ind.BREACH, "max_loss", D(940))
    # 첫날 일일 위반은 기준값이 처음 자산이라 추정이 아니다(잔고 기준 규칙이어도)
    first_day = ind.evaluate(prog(daily_reference="day_start_balance"), curve([1000, 970]))
    assert (first_day.decided_by, first_day.estimated) == ("daily_loss", False)
    both = ind.evaluate(prog(), curve([1000, 1100], step=1))
    assert both.verdict == ind.TARGET
    assert ind.evaluate(prog(), curve([1000])).verdict == ind.INCONCLUSIVE


def test_independent_time_limit_is_decided_at_the_deadline():
    p = prog(daily=None, time_limit_days=1)
    r = ind.evaluate(p, curve([1000, 1010, 1020, 1030, 1040, 1050], step=8 * H))
    assert (r.verdict, r.decided_by, r.decided_at) == (ind.BREACH, "time_limit", JAN1 + 6 * H + DAY)


def test_independent_reset_sample_belongs_to_previous_day():
    reset = JAN1 + DAY  # 1월 2일 00:00 UTC
    assert ind.day_start(reset, "00:00", "UTC") == JAN1
    assert ind.day_start(reset + 1, "00:00", "UTC") == reset
    assert ind.day_start_new(reset, "00:00", "UTC") == reset


def test_independent_scenario_continues_through_empty_account():
    t = [JAN1 + i * DAY for i in range(5)]
    samples = [EquityPoint(t[0], D(1000), D(0)), EquityPoint(t[1], D(0), D(0), flow=D(-1000)),
               EquityPoint(t[2], D(0), D(0)), EquityPoint(t[3], D(1000), D(0), flow=D(1000)),
               EquityPoint(t[4], D(1100), D(100))]
    c = ind.scenario_curve(samples, D(10000))
    assert [p.equity for p in c.points] == [D(10000)] * 4 + [D(11000)] and c.complete


def fake_snapshot(values=(10000, 10500, 11100, 10400, 10450, 10300, 10900)):
    times = [FIXTURE_NOW_MS - (len(values) - i) * DAY + 7 * H + 1234 for i in range(len(values))]  # 실데이터처럼 리셋 정각이 아닌 시각
    body = {"accountValueHistory": [[t, str(v)] for t, v in zip(times, values)],
            "pnlHistory": [[t, str(v - values[0])] for t, v in zip(times, values)], "vlm": "0"}
    data = {"portfolio": [["month", body], ["perpMonth", body]], "userFillsByTime": [
        {"time": times[1] + H, "tid": 1, "oid": 1}, {"time": times[3] + H, "tid": 2, "oid": 2}],
        "userTwapSliceFillsByTime": [], "userFunding": [], "userNonFundingLedgerUpdates": [], "clearinghouseState": {}}
    return RawSnapshot(FAKE_ADDRESS, FIXTURE_NOW_MS, FIXTURE_NOW_MS - 30 * DAY, FIXTURE_NOW_MS, data)


def test_engine_and_independent_agree_on_a_fake_wallet():
    db = load_rules()
    programs = [(p.label, p) for p in db.enabled_programs] + ve.test_customs()
    r = ve.check_wallet(fake_snapshot(), db, programs)
    assert r["mismatches"] == [] and r["address"] == "0xab12...ab12"
    assert r["evals"] == len(programs) * 2 and r["replay_runs"] > 0 and r["scale_checked"] >= 6


def test_a_planted_difference_is_reported(monkeypatch):
    # 독립 계산기의 목표선을 일부러 틀리게 하면 대조가 잡아내야 한다
    db = load_rules()
    real = ind.evaluate

    def wrong(p, c, fills=None, partial=False):
        r = real(p, c, fills, partial)
        return replace(r, target_line=(r.target_line or D(0)) + 1)

    monkeypatch.setattr(ve.ind, "evaluate", wrong)
    r = ve.check_wallet(fake_snapshot(), db, [(db.enabled_programs[0].label, db.enabled_programs[0])])
    assert any("target: 엔진" in m for m in r["mismatches"])


def test_screen_check_flags_assertive_wording_but_not_negations():
    from scripts.check_screens import find_assertive
    assert find_assertive(["판정: PASS", "이 지갑은 합격했습니다.", "합격률 80%"]) == ["판정: PASS", "이 지갑은 합격했습니다.", "합격률 80%"]
    assert find_assertive([
        "앞으로의 합격 확률이나 실제 프랍펌 합격을 뜻하지 않습니다.",
        "판정은 PASS/FAIL이 아니라 네 가지입니다.",
        "TARGET OBSERVED (목표 도달 관측) · 추정",
    ]) == []


def test_independent_partial_fills_count_confirmed_days():
    # Day 15: 체결이 일부 빠져도 확인된 거래일이 기준 이상이면 충족(추정 아님), 모자라면 모름(추정)
    def at(times, values):
        return ind.Curve("actual", D(str(values[0])), [ind.Point(t, D(str(v))) for t, v in zip(times, values)])

    two_days = prog(daily=None, min_trading_days=2)
    fills = (JAN1 + 7 * H, JAN1 + DAY + 7 * H)
    met = ind.evaluate(two_days, at([JAN1 + 6 * H, JAN1 + DAY + 6 * H, JAN1 + DAY + 12 * H], [1000, 1050, 1110]), fills, True)
    assert (met.verdict, met.decided_at, met.estimated) == (ind.TARGET, JAN1 + DAY + 12 * H, False)
    early = ind.evaluate(two_days, at([JAN1 + 6 * H, JAN1 + 12 * H, JAN1 + DAY + 12 * H], [1000, 1110, 1120]), fills, True)
    assert (early.verdict, early.decided_at, early.estimated) == (ind.TARGET, JAN1 + 12 * H, True)
    short = ind.evaluate(prog(daily=None, min_trading_days=3), at([JAN1 + 6 * H, JAN1 + DAY + 6 * H], [1000, 1110]),
                         (JAN1 + 7 * H,), True)
    assert (short.verdict, short.estimated) == (ind.TARGET, True)
    flat = ind.evaluate(two_days, at([JAN1 + 6 * H, JAN1 + DAY + 6 * H, JAN1 + 2 * DAY + 6 * H], [1000, 1020, 1030]), fills, True)
    assert (flat.verdict, flat.estimated) == (ind.PROGRESS, False)
