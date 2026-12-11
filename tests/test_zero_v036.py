"""v0.3.6 누적 손익 그래프의 0: 90일·전체 보기는 그래프의 첫 기록이 0이다(사람 검토 2-10). 가상 데이터만 쓴다."""

import base64
import json
import struct
from decimal import Decimal as D

import pytest
from streamlit.testing.v1 import AppTest

from src.analytics.equity import analyze_drawdown, build_series
from src.ui_text import PERIOD_ALL
from src.utils import format_ms
from tests.conftest import FAKE_ADDRESS, FakeResponse
from tests.test_alltime_v031 import ALL_TIME as ALL_TIME_400
from tests.test_alltime_v031 import START
from tests.test_alltime_v031 import portfolio as portfolio_400
from tests.test_lookback_v030 import DAY, MONTH, WEEKLY, period, portfolio_90
from tests.test_smoke import APP_PATH, captions
from tests.test_storage import NOW

SINCE_90 = NOW - 90 * DAY
ZERO_WORDS = "0으로 두고 셉니다"

# 30일보다 앞에서 한 번 크게 잃은 계정: 둘째 점(480)에서 셋째 점(430)으로 50 하락. 자산은 손익만큼만 움직인다(입출금 없음)
DIP_PNL = [450, 480, 430, 440, 450, 460, 470, 480, 490]
DIP_WEEKLY = [(t, 500 + pnl, pnl) for (t, _, _), pnl in zip(WEEKLY, DIP_PNL)]
DIP_ALL = DIP_WEEKLY + [(NOW - 30 * DAY, 1000, 500), (NOW, 1030, 530)]


def dip_portfolio():
    return [["month", period(MONTH)], ["perpMonth", period(MONTH)],
            ["allTime", period(DIP_ALL)], ["perpAllTime", period(DIP_ALL)]]


def perp_starts_later():
    """무기한선물 기록이 계좌 전체 기록보다 한 주 늦게 시작하는 계정(실지갑 W01·W07)."""
    return [["month", period(MONTH)], ["perpMonth", period(MONTH)],
            ["allTime", period(DIP_ALL)], ["perpAllTime", period(DIP_ALL[1:])]]


# ── 계산 ────────────────────────────────────────────────


@pytest.mark.parametrize("scope", ["perp", "total"])
def test_ninety_day_line_starts_at_zero(scope):
    assert build_series(portfolio_90(), scope, since_ms=SINCE_90).points[0].pnl == 0


@pytest.mark.parametrize("scope", ["perp", "total"])
def test_all_time_line_starts_at_zero(scope):
    assert build_series(portfolio_400(), scope, since_ms=START).points[0].pnl == 0


@pytest.mark.parametrize("scope", ["perp", "total"])
def test_all_time_line_equals_the_official_all_time_pnl(scope):
    line = {p.time_ms: p.pnl for p in build_series(portfolio_400(), scope, since_ms=START).points}
    assert [line[t] for t, _, _ in ALL_TIME_400] == [D(pnl) for _, _, pnl in ALL_TIME_400]


def test_line_ends_at_the_period_pnl():
    s = build_series(dip_portfolio(), "perp", since_ms=SINCE_90)
    assert s.points[-1].pnl == s.pnl_change == 80


def test_each_line_has_its_own_zero():
    body = perp_starts_later()
    perp, total = (build_series(body, scope, since_ms=SINCE_90) for scope in ("perp", "total"))
    assert perp.points[0].time_ms == WEEKLY[1][0] and total.points[0].time_ms == WEEKLY[0][0]
    assert perp.points[0].pnl == 0 and total.points[0].pnl == 0


def test_drop_and_money_moved_do_not_change():
    s = build_series(dip_portfolio(), "perp", since_ms=SINCE_90)
    dd = analyze_drawdown(s, SINCE_90, NOW)
    assert (dd.amount, dd.peak_ms, dd.trough_ms) == (50, WEEKLY[1][0], WEEKLY[2][0])
    assert s.net_flow == 0 and {p.flow for p in s.points} == {D(0)}


def test_account_value_is_what_hyperliquid_gave():
    s = build_series(dip_portfolio(), "perp", since_ms=SINCE_90)
    assert [p.account_value for p in s.points] == [D(v) for _, v, _ in DIP_WEEKLY + MONTH]


def test_thirty_day_line_keeps_the_numbers_hyperliquid_gave():
    month = [(t, v, pnl + 7) for t, v, pnl in MONTH]  # 첫 값이 0이 아니어도 30일 보기는 건드리지 않는다
    s = build_series([["perpMonth", period(month)], ["perpAllTime", period(DIP_ALL)]], "perp")
    assert [p.pnl for p in s.points] == [D(pnl) for _, _, pnl in month]


def test_line_is_left_alone_when_older_records_could_not_be_joined():
    month = [(t, v, pnl + 7) for t, v, pnl in MONTH]
    bad = [(NOW - 60 * DAY, 980, 480), (NOW - 30 * DAY, 1000, 500), (NOW, 1030, 999)]
    s = build_series([["perpMonth", period(month)], ["perpAllTime", period(bad)]], "perp", since_ms=SINCE_90)
    assert s.coarse_until_ms is None and [p.pnl for p in s.points] == [D(pnl) for _, _, pnl in month]


# ── 화면 ────────────────────────────────────────────────


def run_app(block_network, days, body):
    block_network.overrides["portfolio"] = FakeResponse(200, body)
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    at.text_input[0].input(FAKE_ADDRESS)
    at.segmented_control(key="lookback_days").set_value(days)
    at.button[0].click().run(timeout=30)
    assert not at.exception
    return at


def numbers(values):
    """plotly가 숫자를 목록으로 주거나 base64로 묶어 주거나 같은 목록으로."""
    if not isinstance(values, dict):
        return list(values)
    raw, code = base64.b64decode(values["bdata"]), {"f8": "d", "f4": "f", "i4": "i", "i2": "h", "i1": "b"}[values["dtype"]]
    return list(struct.unpack(f"<{len(raw) // struct.calcsize(code)}{code}", raw))


def pnl_chart(at):
    """'누적 손익' 그래프의 선 → {이름: [(날짜, 값), …]} (점선·실선은 이어서)."""
    specs = [json.loads(c.proto.spec) for c in at.get("plotly_chart")]
    spec = next(s for s in specs if "누적 손익" in s["layout"]["title"]["text"])
    lines = {}
    for trace in spec["data"]:
        lines.setdefault(trace["name"], []).extend(zip(trace["x"], numbers(trace["y"])))
    return lines


@pytest.mark.parametrize("days", [90, PERIOD_ALL])
def test_long_chart_starts_at_zero_and_ends_at_the_period_pnl(block_network, days):
    at = run_app(block_network, days, dip_portfolio())
    table = next(d.value for d in at.dataframe if "기간 손익" in d.value)
    lines = pnl_chart(at)
    for name, row in (("무기한선물", 0), ("계좌 전체", 1)):
        assert lines[name][0][1] == 0 and lines[name][-1][1] == table["기간 손익"][row] == 80


def test_biggest_drop_is_drawn_on_the_line(block_network):
    lines = pnl_chart(run_app(block_network, 90, dip_portfolio()))
    drop = lines["가장 크게 잃은 구간"]
    assert [y for _, y in drop] == [30, -20] and set(drop) <= set(lines["무기한선물"])


def test_caption_says_which_record_is_zero(block_network):
    text = captions(run_app(block_network, 90, portfolio_90()))
    assert f"누적 손익은 첫 기록({format_ms(WEEKLY[0][0])[:10]})을 {ZERO_WORDS}." in text


def test_caption_names_both_dates_when_the_lines_start_on_different_days(block_network):
    text = captions(run_app(block_network, 90, perp_starts_later()))
    perp, total = (format_ms(WEEKLY[i][0])[:10] for i in (1, 0))
    assert f"누적 손익은 각 선의 첫 기록(무기한선물 {perp}, 계좌 전체 {total})을 {ZERO_WORDS}." in text


def test_caption_names_both_dates_when_only_one_line_could_be_joined(block_network):
    bad = [(NOW - 60 * DAY, 980, 480), (NOW - 30 * DAY, 1000, 500), (NOW, 1030, 999)]
    body = [["month", period(MONTH)], ["perpMonth", period(MONTH)], ["allTime", period(DIP_ALL)], ["perpAllTime", period(bad)]]
    text = captions(run_app(block_network, 90, body))
    perp, total = format_ms(MONTH[0][0])[:10], format_ms(WEEKLY[0][0])[:10]
    assert f"각 선의 첫 기록(무기한선물 {perp}, 계좌 전체 {total})을 {ZERO_WORDS}." in text


def test_caption_skips_a_line_without_records(block_network):
    text = captions(run_app(block_network, 90, [["month", period(MONTH)], ["allTime", period(DIP_ALL)]]))
    assert f"누적 손익은 첫 기록({format_ms(WEEKLY[0][0])[:10]})을 {ZERO_WORDS}." in text


def test_all_time_screen_has_the_caption_too(block_network):
    assert ZERO_WORDS in captions(run_app(block_network, PERIOD_ALL, portfolio_400()))


def test_thirty_day_screen_has_no_zero_caption(block_network):
    assert ZERO_WORDS not in captions(run_app(block_network, 30, portfolio_90()))


@pytest.mark.parametrize("days", [90, PERIOD_ALL])
def test_no_zero_caption_when_the_account_has_no_older_records(block_network, days):
    # 실지갑 W06: 30일 기록의 첫 점은 기간 시작에 찍힌 금액 0이라 '첫 기록'이라고 하면 '자산 기록은 ○○부터' 안내와 어긋난다
    young = [(NOW - 30 * DAY, 0, 0)] + [(NOW - 20 * DAY + i * DAY, 1000 + i, i) for i in range(21)]
    body = [["month", period(young)], ["perpMonth", period(young)], ["allTime", period(young[1:])], ["perpAllTime", period(young[1:])]]
    assert ZERO_WORDS not in captions(run_app(block_network, days, body))
