"""v0.3.8 최소 거래일 안내 문장: v0.3.7에서 바뀐 동작에 맞춘다.

v0.3.7부터 체결이 없거나 일부만 있으면 평가 시작일을 1일째로 세어 기준 일수째 되는 날부터만 목표 도달로 본다.
전에 쓰던 "목표 도달은 이 조건을 빼고 판단했습니다"는 이제 틀린 말이다. 끝나지 않은 평가에는 '아직'으로 쓴다.
"""

from src.eligibility.engine import BREACH, PROGRESS, TARGET, evaluate
from tests.test_engine import DAY, H, JAN1, make_path, prog


def day_notes(ev):
    return ev.check("min_trading_days").notes


def test_no_fills_note_says_target_counts_from_the_nth_day():
    ev = evaluate(prog(min_trading_days=3), make_path([1000, 1100], step=2 * DAY))
    assert ev.verdict == TARGET
    assert day_notes(ev) == [
        "체결 기록이 없어서 거래한 날을 셀 수 없습니다. "
        "그래서 날마다 거래했다고 보고, 평가 시작일을 1일째로 세어 3일째 되는 날부터 목표 도달로 봅니다."]


def test_partial_fills_note_says_target_counts_from_the_nth_day():
    times = [JAN1 + 6 * H, JAN1 + 2 * DAY + 6 * H]
    path = make_path([1000, 1110], times=times, fill_times_ms=(JAN1 + 7 * H,), fills_partial=True)
    ev = evaluate(prog(daily=None, min_trading_days=3), path)
    assert ev.verdict == TARGET
    assert day_notes(ev) == [
        "체결이 일부 빠져서 거래한 날을 다 셀 수 없습니다. 확인된 날은 1일입니다. "
        "그래서 빠진 날에도 거래했다고 보고, 평가 시작일을 1일째로 세어 3일째 되는 날부터 목표 도달로 봅니다."]


def test_short_span_note_stays_past_tense_when_the_evaluation_ended():
    path = make_path([1000, 1110, 900], step=H, fill_times_ms=(), fills_partial=True)
    ev = evaluate(prog(daily=None, min_trading_days=5), path)
    assert ev.verdict == BREACH
    assert day_notes(ev) == ["평가 시작 뒤 거래할 수 있었던 날이 최대 1일이라 최소 5일을 채울 수 없었습니다."]


def test_short_span_note_says_not_yet_while_in_progress():
    path = make_path([1000, 1010], step=H, fill_times_ms=(), fills_partial=True)
    ev = evaluate(prog(daily=None, min_trading_days=5), path)
    assert ev.verdict == PROGRESS
    assert day_notes(ev) == ["평가 시작 뒤 지금까지 거래할 수 있었던 날이 최대 1일이라 아직 최소 5일을 채우지 못했습니다."]


def test_no_note_still_says_target_ignores_the_condition():
    # 옛 문장이 남은 곳이 없는지: 체결 없음·일부·짧은 기간·진행 중을 모두 돌려 본다
    cases = [
        (prog(min_trading_days=3), make_path([1000, 1100], step=2 * DAY)),
        (prog(min_trading_days=3), make_path([1000, 1010], step=DAY)),
        (prog(daily=None, min_trading_days=3),
         make_path([1000, 1110], times=[JAN1 + 6 * H, JAN1 + 2 * DAY + 6 * H], fill_times_ms=(JAN1 + 7 * H,), fills_partial=True)),
        (prog(daily=None, min_trading_days=3),
         make_path([1000, 1010, 1020], step=DAY, fill_times_ms=(JAN1 + 7 * H,), fills_partial=True)),
    ]
    for program, path in cases:
        assert not any("조건을 빼고" in n for n in day_notes(evaluate(program, path)))
