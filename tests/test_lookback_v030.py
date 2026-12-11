"""v0.3.0 90일 보기: 두 구간 수집, 공식 거래량 구간, 거친 자산 기록 잇기, 화면. 가상 데이터만 쓴다."""

import json
from decimal import Decimal as D

from streamlit.testing.v1 import AppTest

from src.analytics.equity import analyze_drawdown, build_series
from src.database.storage import Storage
from src.hyperliquid.client import HyperliquidClient
from src.hyperliquid.collector import DAY_MS, RULE_DAYS, snapshot_from_dict, snapshot_to_dict, sync_wallet_window
from src.ui_text import VIEW_RULES
from src.utils import to_json_text
from tests.conftest import FAKE_ADDRESS, FakeResponse
from tests.test_smoke import APP_PATH, captions, show
from tests.test_storage import HOUR, NOW, RangeSession, fills_every_hour

DAY = DAY_MS


def fill(t, sz="1", tid=None):
    tid = tid or t
    return {"coin": "ETH", "side": "B", "px": "100", "sz": sz, "time": t, "tid": tid, "oid": tid, "closedPnl": "0",
            "fee": "0", "dir": "Open Long", "startPosition": "0", "hash": "0x" + "0" * 64, "crossed": True}


def period(points, vlm=None):
    body = {"accountValueHistory": [[t, str(v)] for t, v, _ in points], "pnlHistory": [[t, str(p)] for t, _, p in points]}
    if vlm is not None:
        body["vlm"] = vlm
    return body


# 30일 기록: 하루에 한 점. 전체 기간 기록: 30일보다 앞은 일주일에 한 점, 손익은 계정 시작부터라 30일 기록보다 500 크다
MONTH = [(NOW - 30 * DAY + i * DAY, 1000 + i, i) for i in range(31)]
WEEKLY = [(NOW - 88 * DAY + k * 7 * DAY, 950 + 5 * k, 450 + 5 * k) for k in range(9)]  # 88일 전 ~ 32일 전
ALL_TIME = [(NOW - 100 * DAY, 900, 400)] + WEEKLY + [(NOW - 30 * DAY, 1000, 500), (NOW, 1030, 530)]


def portfolio_90():
    return [["month", period(MONTH)], ["perpMonth", period(MONTH)],
            ["allTime", period(ALL_TIME)], ["perpAllTime", period(ALL_TIME)]]


def window(session, days, store=None, **kw):
    return sync_wallet_window(HyperliquidClient(session=session), store or Storage(":memory:"), FAKE_ADDRESS,
                              days=days, now_ms=NOW, **kw)


def fills_cov(snap):
    return next(c for c in snap.coverage if c.name == "userFillsByTime")


# ── 수집 ────────────────────────────────────────────────


def test_ninety_days_collects_older_records_and_keeps_a_thirty_day_view_for_rules():
    session = RangeSession({"userFillsByTime": [fill(NOW - 60 * DAY, tid=1), fill(NOW - 5 * DAY, tid=2)]})
    snap = window(session, 90)
    assert snap.days == 90 and snap.start_ms == NOW - 90 * DAY
    assert [f["tid"] for f in snap.data["userFillsByTime"]] == [1, 2]
    rules = snap.for_rules
    assert rules.days == RULE_DAYS == 30 and rules.end_ms == snap.end_ms
    assert [f["tid"] for f in rules.data["userFillsByTime"]] == [2]
    # 계좌 현황·포트폴리오는 한 번만 받아 두 구간이 같은 값을 쓴다
    assert sum(1 for c in session.calls if c["type"] == "portfolio") == 1
    assert rules.data["portfolio"] == snap.data["portfolio"]


def test_thirty_days_works_as_before():
    snap = window(RangeSession({"userFillsByTime": [fill(NOW - 5 * DAY)]}), 30)
    assert snap.days == 30 and snap.recent is None and snap.for_rules is snap


def test_volume_check_at_ninety_days_uses_only_the_official_thirty_day_window():
    # 공식 거래량은 30일치뿐이다. 90일치 체결을 거기 대면 '공식보다 많음'으로 잘못 경고한다
    month = period([(NOW - 30 * DAY, 0, 0), (NOW, 0, 0)], vlm="4000")
    session = RangeSession({"userFillsByTime": [fill(NOW - 60 * DAY, sz="50", tid=1), fill(NOW - 5 * DAY, sz="40", tid=2)]})
    session.state["portfolio"] = [["perpMonth", month]]
    snap = window(session, 90)
    assert fills_cov(snap).complete, fills_cov(snap).issues
    assert snap.is_complete and snap.for_rules.is_complete


def test_refresh_at_ninety_days_downloads_the_recent_part_once():
    records = {"userFillsByTime": [dict(f, px="100", side="B") for f in fills_every_hour(NOW - 90 * DAY, NOW)]}
    recent_start = NOW - 30 * DAY

    alone = RangeSession(records)
    store = Storage(":memory:")
    window(alone, 30, store)
    alone.calls.clear()
    window(alone, 30, store, refresh=True)
    n30 = sum(1 for c in alone.calls if c["type"] == "userFillsByTime")

    session = RangeSession(records)
    store = Storage(":memory:")
    window(session, 90, store)
    session.calls.clear()
    snap = window(session, 90, store, refresh=True)
    ranged = [c for c in session.calls if c["type"] == "userFillsByTime"]
    assert all(c["startTime"] >= recent_start or c["endTime"] < recent_start for c in ranged)  # 두 구간을 걸치는 요청 없음
    assert sum(1 for c in ranged if c["startTime"] >= recent_start) == n30  # 최근 30일은 한 번만
    assert any(c["endTime"] < recent_start for c in ranged)  # 앞 구간도 다시 받음
    assert len(snap.data["userFillsByTime"]) == len(records["userFillsByTime"])


class RecentFundingFails(RangeSession):
    """최근 30일 펀딩비 요청만 실패하는 가짜 세션."""

    def post(self, url, json=None, timeout=None, headers=None):
        if json["type"] == "userFunding" and json["startTime"] >= NOW - 32 * DAY:
            return FakeResponse(500, text="boom")
        return super().post(url, json=json, timeout=timeout, headers=headers)


def test_error_in_the_recent_pass_shows_on_the_ninety_day_result():
    snap = window(RecentFundingFails(), 90)
    assert "userFunding" in snap.errors and not snap.is_complete


def test_saved_ninety_day_snapshot_keeps_the_rules_view():
    snap = window(RangeSession({"userFillsByTime": [fill(NOW - 60 * DAY, tid=1), fill(NOW - 5 * DAY, tid=2)]}), 90)
    back = snapshot_from_dict(json.loads(to_json_text(snapshot_to_dict(snap))))
    assert back == snap and back.for_rules.days == 30
    assert [f["tid"] for f in back.for_rules.data["userFillsByTime"]] == [2]


# ── 자산 곡선 ───────────────────────────────────────────


def test_ninety_day_series_adds_weekly_records_before_the_thirty_day_records():
    s = build_series(portfolio_90(), "perp", since_ms=NOW - 90 * DAY)
    times = [p.time_ms for p in s.points]
    assert times[:9] == [t for t, _, _ in WEEKLY] and times[9:] == [t for t, _, _ in MONTH]  # 100일 전 기록은 빠짐
    assert [p.pnl for p in s.points[:2]] == [D(0), D(5)]  # 첫 기록을 0으로(v0.3.6). 전에는 30일 기록 기준(-50, -45)이었다
    assert s.points[9].pnl == 50 and s.points[-1].pnl == 80
    assert s.coarse_until_ms == NOW - 30 * DAY and s.coarse_step_ms == 7 * DAY
    assert "perpAllTime" in s.sources
    assert any("30일보다 앞" in n and "7일에 한 번" in n for n in s.notes)


def test_thirty_day_series_is_unchanged():
    s = build_series(portfolio_90(), "perp")
    assert len(s.points) == 31 and s.coarse_until_ms is None and "perpAllTime" not in s.sources


def test_coarse_records_that_do_not_line_up_are_not_merged():
    bad = [(NOW - 60 * DAY, 980, 480), (NOW - 30 * DAY, 1000, 500), (NOW, 1030, 999)]
    s = build_series([["perpMonth", period(MONTH)], ["perpAllTime", period(bad)]], "perp", since_ms=NOW - 90 * DAY)
    assert len(s.points) == 31 and s.coarse_until_ms is None
    assert any("합치지 않았습니다" in n for n in s.notes)


def test_weekly_records_cover_the_window_start_within_one_step():
    # 첫 주간 기록이 90일 구간 시작 2일 뒤 — 기록 간격(7일) 안이라 '앞쪽 비어 있음'으로 보지 않는다
    s = build_series(portfolio_90(), "perp", since_ms=NOW - 90 * DAY)
    dd = analyze_drawdown(s, NOW - 90 * DAY, NOW)
    assert dd.period_complete is True
    assert any("최대 7일" in n for n in dd.notes)


# ── 화면 ────────────────────────────────────────────────


def run_app(block_network, days):
    block_network.overrides["portfolio"] = FakeResponse(200, portfolio_90())
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    at.text_input[0].input(FAKE_ADDRESS)
    at.segmented_control(key="lookback_days").set_value(days)
    at.button[0].click().run(timeout=30)
    assert not at.exception
    return at


def overview_line(at):
    return next(m.value for m in at.markdown if "계좌로 환산" in m.value)


def test_ninety_day_screen_shows_ninety_days_but_applies_rules_to_thirty(block_network):
    at = run_app(block_network, 90)
    assert "지난 90일" in at.subheader[0].value
    summary = next(m.value for m in at.markdown if "무기한선물 순손익" in m.value)
    assert "지난 90일" in summary and "최근 30일" in summary
    assert any("지난 90일 성과" in m.value for m in at.markdown)
    assert "점선" in captions(at)
    show(at, VIEW_RULES)
    assert "최근 30일" in captions(at)


def test_rules_result_is_the_same_whichever_period_is_shown(block_network):
    ninety = overview_line(run_app(block_network, 90))
    thirty = overview_line(run_app(block_network, 30))
    assert ninety == thirty


def test_late_normal_fills_are_explained_even_when_twap_slices_go_back_further(block_network):
    # 실지갑 W05: 일반 체결은 11/9부터만 오는데 TWAP 조각 체결은 9/1부터 왔다. 합쳐서 보면 앞 구간이 빈 걸 놓친다
    early = {"coin": "ETH", "side": "B", "px": "100", "sz": "1", "time": NOW - 80 * DAY, "tid": 9, "oid": 9, "twapId": 1}
    block_network.overrides["userTwapSliceFillsByTime"] = FakeResponse(200, [{"fill": early, "twapId": 1}])
    at = run_app(block_network, 90)
    note = next(i.value for i in at.info if "구분할 수 없습니다" in i.value)
    assert "2025-11-30부터" in note  # 일반 체결(하루 전) 기준


def test_new_account_says_when_its_records_start_instead_of_guessing(block_network):
    # 실지갑 W06: 전체 기간 자산 기록이 11/3부터 — 그 전엔 기록이 없다고 사실대로 말한다
    young = [(NOW - 20 * DAY + i * DAY, 1000 + i, i) for i in range(21)]
    block_network.overrides["portfolio"] = FakeResponse(200, [
        ["month", period(young)], ["perpMonth", period(young)], ["allTime", period(young)], ["perpAllTime", period(young)]])
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    at.text_input[0].input(FAKE_ADDRESS)
    at.segmented_control(key="lookback_days").set_value(90)
    at.button[0].click().run(timeout=30)
    infos = " ".join(i.value for i in at.info)
    assert "자산 기록은 2025-11-11부터 시작합니다" in infos and "구분할 수 없습니다" not in infos


def test_late_first_fill_is_explained_only_on_the_ninety_day_screen(block_network):
    # 가상 체결은 하루 전 것뿐 → 90일 구간 앞쪽에 체결이 없다. 거래가 없었는지 기록을 안 준 건지 구분할 수 없다고 말한다
    ninety = run_app(block_network, 90)
    assert any("구분할 수 없습니다" in i.value for i in ninety.info)
    thirty = run_app(block_network, 30)
    assert not any("구분할 수 없습니다" in i.value for i in thirty.info)
    assert "지난 30일" in thirty.subheader[0].value and "점선" not in captions(thirty)
