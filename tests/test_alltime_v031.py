"""v0.3.1 전체 기간 보기: 계정 처음부터 받기, 공식 전체 기간 거래량 대조, 자산 기록 잇기, 화면. 가상 데이터만 쓴다."""

import json
from decimal import Decimal as D

from streamlit.testing.v1 import AppTest

import src.hyperliquid.collector as collector
from src.analytics.equity import analyze_drawdown, build_series, classify_ledger, reconcile_flows
from src.database.storage import Storage
from src.hyperliquid.client import HyperliquidClient
from src.hyperliquid.collector import (
    ALL_TIME_MAX_PAGES,
    DAY_MS,
    MAX_PAGES,
    RULE_DAYS,
    snapshot_from_dict,
    snapshot_to_dict,
    sync_wallet_window,
)
from src.ui_text import PERIOD_ALL, PERIOD_CHOICES, VIEW_RULES, WARN_PARTIAL
from src.utils import format_ms, to_json_text
from tests.conftest import FAKE_ADDRESS, FakeResponse, load_fake_responses
from tests.test_lookback_v030 import fill, period
from tests.test_smoke import APP_PATH, captions, show
from tests.test_storage import HOUR, NOW, RangeSession, fills_every_hour

DAY = DAY_MS
START = NOW - 400 * DAY  # 첫 입금 (계정 첫 기록)
FIRST_ASSET = NOW - 396 * DAY  # 전체 기간 자산 기록의 첫 점(금액 0). 실측: 첫 입금·체결이 이보다 0~6일 앞섰다

# 30일 기록: 하루에 한 점. 전체 기간 기록: 첫 점은 금액 0, 그 뒤 일주일에 한 점. 손익은 30일 기록보다 500 크다
MONTH = [(NOW - 30 * DAY + i * DAY, 1000 + i, i) for i in range(31)]
WEEKLY = [(FIRST_ASSET + k * 7 * DAY, 900 + k, 400 + k) for k in range(1, 53)]  # 389일 전 ~ 32일 전
ALL_TIME = [(FIRST_ASSET, 0, 0)] + WEEKLY + [(NOW - 30 * DAY, 1000, 500), (NOW, 1030, 530)]
DEPOSIT = {"time": START, "hash": "0x" + "1" * 64, "delta": {"type": "deposit", "usdc": "500"}}


def portfolio(all_vlm=None, month_vlm=None, all_time=ALL_TIME, month=MONTH):
    return [["month", period(month)], ["perpMonth", period(month, month_vlm)],
            ["allTime", period(all_time)], ["perpAllTime", period(all_time, all_vlm)]]


def session_with(fills, all_vlm=None, month_vlm=None, **records):
    session = RangeSession({"userFillsByTime": fills, "userNonFundingLedgerUpdates": [DEPOSIT], **records})
    session.state["portfolio"] = portfolio(all_vlm, month_vlm)
    return session


# 계정 첫 기록 직후(자산 기록 첫 점보다 앞) · 200일 전 · 5일 전 체결. 거래량 100 + 200 + 300
FILLS = [fill(NOW - 398 * DAY, sz="1", tid=1), fill(NOW - 200 * DAY, sz="2", tid=2), fill(NOW - 5 * DAY, sz="3", tid=3)]


def window(session, days, store=None, **kw):
    return sync_wallet_window(HyperliquidClient(session=session), store or Storage(":memory:"), FAKE_ADDRESS,
                              days=days, now_ms=NOW, **kw)


def cov(snap, name="userFillsByTime"):
    return next(c for c in snap.coverage if c.name == name)


# ── 수집 ────────────────────────────────────────────────


def test_all_time_collects_from_the_account_start_and_keeps_a_thirty_day_view_for_rules():
    session = session_with(FILLS, all_vlm="600", month_vlm="300")
    snap = window(session, None)
    assert snap.all_time and snap.end_ms == NOW
    assert snap.start_ms == START  # 자산 기록 첫 점(FIRST_ASSET)이 아니라 계정 첫 기록부터
    assert [f["tid"] for f in snap.data["userFillsByTime"]] == [1, 2, 3]
    assert snap.data["userNonFundingLedgerUpdates"] == [DEPOSIT]
    assert min(c["startTime"] for c in session.ranged_calls("userFillsByTime")) <= START
    rules = snap.for_rules
    assert rules.days == RULE_DAYS and rules.end_ms == NOW and not rules.all_time
    assert [f["tid"] for f in rules.data["userFillsByTime"]] == [3]
    assert sum(1 for c in session.calls if c["type"] == "portfolio") == 1
    # 자산 기록 첫 점보다 앞 체결(tid 1)까지 세야 공식 전체 거래량 600과 맞는다
    assert snap.is_complete, [c.issues for c in snap.coverage]


def test_all_time_volume_short_of_the_official_number_marks_fills_partial():
    snap = window(session_with(FILLS, all_vlm="1600", month_vlm="300"), None)
    issues = " ".join(cov(snap).issues)
    assert not cov(snap).complete and not snap.is_complete
    assert "공식 전체 기간 거래량보다 62.50% 적음" in issues
    assert snap.for_rules.is_complete  # 최근 30일(규칙 적용)은 공식 30일 거래량과 맞는다


def test_young_account_all_time_is_the_thirty_day_view():
    young = [(NOW - 20 * DAY + i * DAY, 1000 + i, i) for i in range(21)]
    session = RangeSession({"userFillsByTime": [fill(NOW - 10 * DAY)]})
    session.state["portfolio"] = portfolio(all_time=young, month=young)
    snap = window(session, None)
    assert snap.all_time and snap.recent is None and snap.for_rules is snap
    assert snap.days == RULE_DAYS and snap.start_ms == NOW - RULE_DAYS * DAY


def test_all_time_has_its_own_larger_request_cap(monkeypatch):
    assert ALL_TIME_MAX_PAGES["userFillsByTime"] > MAX_PAGES["userFillsByTime"]
    monkeypatch.setitem(collector.MAX_PAGES, "userFillsByTime", 1)
    monkeypatch.setitem(collector.ALL_TIME_MAX_PAGES, "userFillsByTime", 20)
    records = {"userFillsByTime": fills_every_hour(NOW - 200 * DAY, NOW)}  # 앞 구간만 4천 건 넘음
    ninety = window(RangeSession(records), 200)
    assert not cov(ninety).complete  # 기간을 정한 보기는 예전 상한 그대로
    snap = window(RangeSession(records), None)
    assert cov(snap).complete and len(snap.data["userFillsByTime"]) == len(records["userFillsByTime"])


def test_unfetched_part_from_the_beginning_is_not_shown_as_1970():
    # 최근 30일은 받고(요청 1번), 그 앞 첫 요청이 실패 → 맨 처음부터 30일 전까지가 빈다
    session = RangeSession({"userFillsByTime": fills_every_hour(NOW - 200 * DAY, NOW)}, fail_after=("userFillsByTime", 2))
    session.state["portfolio"] = portfolio()
    snap = window(session, None)
    issues = " ".join(cov(snap).issues)
    assert cov(snap).unfinished and "받지 못한 구간: 처음~" in issues and "1970" not in issues
    assert not cov(snap, "userFunding").unfinished


def test_failed_older_pass_is_not_mistaken_for_a_young_account():
    # 앞 구간을 못 받았으면 기록이 최근 30일 안에만 있어 보여도 '새 계정'으로 보지 않고 못 받은 구간을 그대로 보인다
    young = [(NOW - 20 * DAY + i * DAY, 1000 + i, i) for i in range(21)]
    session = RangeSession({"userFillsByTime": [fill(NOW - 10 * DAY)]}, fail_after=("userFillsByTime", 2))
    session.state["portfolio"] = portfolio(all_time=young, month=young)
    snap = window(session, None)
    assert snap.all_time and not snap.is_complete
    assert cov(snap).unfinished and "받지 못한 구간: 처음~" in " ".join(cov(snap).issues)
    assert snap.for_rules.days == RULE_DAYS and snap.start_ms == NOW - RULE_DAYS * DAY


def test_second_all_time_look_only_downloads_new_records():
    session = session_with(FILLS, all_vlm="600", month_vlm="300")
    store = Storage(":memory:")
    window(session, None, store)
    session.calls.clear()
    again = window(session, None, store)
    assert all(c["startTime"] >= NOW - HOUR for c in session.calls if "startTime" in c)
    assert [f["tid"] for f in again.data["userFillsByTime"]] == [1, 2, 3] and again.start_ms == START


def test_saved_all_time_snapshot_keeps_the_flag_and_the_rules_view():
    snap = window(session_with(FILLS, all_vlm="600"), None)
    back = snapshot_from_dict(json.loads(to_json_text(snapshot_to_dict(snap))))
    assert back == snap and back.all_time and back.for_rules.days == RULE_DAYS


def test_old_saved_files_without_the_new_fields_still_load():
    raw = snapshot_to_dict(window(session_with(FILLS), 90))
    raw["meta"].pop("all_time")
    for c in raw["meta"]["coverage"]:
        c.pop("unfinished")
    back = snapshot_from_dict(raw)
    assert not back.all_time and not any(c.unfinished for c in back.coverage)


# ── 자산 곡선·입출금 맞춰 보기 ──────────────────────────


def test_all_time_series_starts_at_the_first_asset_record():
    s = build_series(portfolio(), "total", since_ms=START)
    assert s.points[0].time_ms == FIRST_ASSET and s.points[0].account_value == 0
    assert len(s.points) == 1 + len(WEEKLY) + len(MONTH)
    assert s.coarse_until_ms == NOW - 30 * DAY and s.coarse_step_ms == 7 * DAY
    assert analyze_drawdown(s, START, NOW).period_complete is True


def test_deposits_before_the_first_zero_asset_record_count_in_the_all_time_check():
    s = build_series(portfolio(), "total", since_ms=START)
    flows = [classify_ledger(DEPOSIT, FAKE_ADDRESS)]
    assert s.net_flow == 500
    before = reconcile_flows(s, flows, ledger_from_ms=START)
    assert before.difference == -500  # 첫 점(금액 0)보다 앞 입금을 빼면 어긋난다
    check = reconcile_flows(s, flows, ledger_from_ms=START, from_account_start=True)
    assert check.difference == 0 and check.ledger == 500


def test_account_start_rule_needs_an_empty_first_record():
    # 첫 점에 이미 돈이 있으면 그 전 입금은 첫 점 금액에 들어 있다 → 예전처럼 첫 점 뒤 기록만 센다
    s = build_series(portfolio(all_time=ALL_TIME[1:]), "total", since_ms=START)
    check = reconcile_flows(s, [classify_ledger(DEPOSIT, FAKE_ADDRESS)], ledger_from_ms=START, from_account_start=True)
    assert check.ledger == 0 and check.difference == 0


# ── 화면 ────────────────────────────────────────────────


def fixture_volume() -> D:
    fx = load_fake_responses()
    fills = fx["userFillsByTime"] + [x["fill"] for x in fx["userTwapSliceFillsByTime"]]
    return sum((D(f["px"]) * D(f["sz"]) for f in fills if not f["coin"].startswith("@")), D(0))


FIRST_FIXTURE_FILL = format_ms(min(f["time"] for f in load_fake_responses()["userFillsByTime"]))[:10]


def run_app(block_network, days, body=None):
    block_network.overrides["portfolio"] = FakeResponse(200, body or portfolio(all_vlm=str(fixture_volume())))
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    at.text_input[0].input(FAKE_ADDRESS)
    at.segmented_control(key="lookback_days").set_value(days)
    at.button[0].click().run(timeout=30)
    assert not at.exception
    return at


def overview_line(at):
    return next(m.value for m in at.markdown if "계좌로 환산" in m.value)


def test_period_choice_offers_all_time_and_warns_it_can_take_long(block_network):
    assert PERIOD_CHOICES[PERIOD_ALL] == "전체"
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    help_text = at.segmented_control(key="lookback_days").help
    assert "몇 분" in help_text and "새 기록만" in help_text


def test_all_time_screen_shows_the_whole_account_but_applies_rules_to_thirty_days(block_network):
    at = run_app(block_network, PERIOD_ALL)
    assert "전체 기간" in at.subheader[0].value
    summary = next(m.value for m in at.markdown if "무기한선물 순손익" in m.value)
    assert summary.startswith("전체 기간") and "최근 30일" in summary
    assert any("전체 기간 성과" in m.value for m in at.markdown)
    text = captions(at)
    assert "점선" in text and "공식 전체 기간 거래량과 0.1% 안에서 맞습니다" in text
    assert "공식 거래량을 알려 주지 않아" not in text  # 전체 기간은 공식 숫자로 맞춰 본다
    assert not any(WARN_PARTIAL in w.value for w in at.warning)
    show(at, VIEW_RULES)
    assert "최근 30일" in captions(at)


def test_rules_result_is_the_same_on_the_all_time_screen(block_network):
    assert overview_line(run_app(block_network, PERIOD_ALL)) == overview_line(run_app(block_network, 30))


def test_short_all_time_volume_says_when_hyperliquid_stopped_giving_fills(block_network):
    at = run_app(block_network, PERIOD_ALL, portfolio(all_vlm=str(fixture_volume() * 4)))
    note = next(i.value for i in at.info if "앞 체결을 주지 않았습니다" in i.value)
    assert f"Hyperliquid가 {FIRST_FIXTURE_FILL} 앞 체결을 주지 않았습니다" in note and "75.00% 적어서" in note
    assert any(WARN_PARTIAL in w.value for w in at.warning)
    assert not any("구분할 수 없습니다" in i.value for i in at.info)  # 90일 안내와 겹치지 않음


def test_young_account_all_time_screen_says_it_equals_the_last_thirty_days(block_network):
    young = [(NOW - 20 * DAY + i * DAY, 1000 + i, i) for i in range(21)]
    at = run_app(block_network, PERIOD_ALL, portfolio(all_time=young, month=young))
    assert "전체 기간" in at.subheader[0].value
    infos = " ".join(i.value for i in at.info)
    assert "전체 기간이 최근 30일과 같습니다" in infos and "2025-11-11부터" in infos


# ── 전체 기간에서 처음 보이는 원장 종류 (실지갑 점검에서 찾음) ──

GENESIS = {"time": NOW - 395 * DAY, "hash": "0x" + "2" * 64,
           "delta": {"type": "spotGenesis", "token": "PURR", "amount": "253852.0"}}


def test_token_genesis_is_not_a_deposit_and_not_unknown():
    # 토큰 출시 때 나눠 준 기록(달러 금액 없음). 실측: 이 기록을 빼고 더한 입출금이 자산 기록과 $1~10 안에서 맞았다
    f = classify_ledger(GENESIS, FAKE_ADDRESS)
    assert f.direction == "none" and f.usd is None and f.token == "PURR"
    s = build_series(portfolio(), "total", since_ms=START)
    check = reconcile_flows(s, [classify_ledger(DEPOSIT, FAKE_ADDRESS), f], ledger_from_ms=START, from_account_start=True)
    assert check.difference == 0 and check.unknown == 0


def test_all_time_screen_with_genesis_records_still_matches_deposits(block_network):
    block_network.overrides["userNonFundingLedgerUpdates"] = FakeResponse(
        200, load_fake_responses()["userNonFundingLedgerUpdates"] + [GENESIS])
    at = run_app(block_network, PERIOD_ALL, portfolio(all_vlm=str(fixture_volume())))
    labels = " ".join(str(v) for d in at.dataframe for v in d.value.astype(str).to_numpy().ravel())
    assert "판단 못 함" not in labels and "토큰 배분" in labels


LIQUIDATION = {"time": NOW - 300 * DAY, "hash": "0x" + "3" * 64,
               "delta": {"type": "liquidation", "accountValue": "18614.1", "leverageType": "Cross",
                         "liquidatedNtlPos": "296387.8", "liquidatedPositions": [{"coin": "ETH", "szi": "1690.6"}]}}


def test_liquidation_record_is_not_a_deposit_and_not_unknown():
    # 청산 손실은 체결·손익에 있다. 실측(고빈도 지갑): 이 기록을 빼고 더한 입출금이 자산 기록과 $10 안에서 맞았다
    f = classify_ledger(LIQUIDATION, FAKE_ADDRESS)
    assert f.direction == "none" and f.usd is None


def test_all_time_fills_the_recent_thirty_days_with_the_larger_cap_first(monkeypatch):
    # 실지갑 W05: 30일 상한(40번)에 닿아 30일 안쪽이 비었는데, 늘린 상한은 그 앞 구간에만 쓰였다
    monkeypatch.setitem(collector.MAX_PAGES, "userFillsByTime", 1)
    monkeypatch.setitem(collector.ALL_TIME_MAX_PAGES, "userFillsByTime", 20)
    busy = [{"tid": t, "oid": t, "coin": "ETH", "time": t, "sz": "1.0"} for t in range(NOW - 30 * DAY, NOW + 1, 10 * 60_000)]
    records = {"userFillsByTime": fills_every_hour(NOW - 200 * DAY, NOW - 31 * DAY) + busy}
    thirty = window(RangeSession(records), 30)
    assert not cov(thirty).complete  # 30일 보기는 예전 상한 그대로
    snap = window(RangeSession(records), None)
    assert cov(snap).complete and cov(snap.for_rules).complete
    assert len(snap.data["userFillsByTime"]) == len(records["userFillsByTime"])
    assert len(snap.for_rules.data["userFillsByTime"]) == len(busy)


def test_all_time_cap_is_shared_and_recent_part_goes_first(monkeypatch):
    # 최근 30일이 상한을 다 쓰면 앞 구간은 받지 못한 채로 남고, 그렇다고 말한다(다시 분석하면 이어 받음)
    monkeypatch.setitem(collector.ALL_TIME_MAX_PAGES, "userFillsByTime", 3)
    busy = [{"tid": t, "oid": t, "coin": "ETH", "time": t, "sz": "1.0"} for t in range(NOW - 30 * DAY, NOW + 1, 10 * 60_000)]
    session = RangeSession({"userFillsByTime": fills_every_hour(NOW - 200 * DAY, NOW - 31 * DAY) + busy})
    session.state["portfolio"] = portfolio()
    snap = window(session, None)
    assert cov(snap.for_rules).complete
    assert len(session.ranged_calls("userFillsByTime")) <= 3
    assert cov(snap).unfinished and "받지 못한 구간: 처음~" in " ".join(cov(snap).issues)


def test_account_activation_gas_is_a_one_dollar_outflow():
    # 실지갑 W09: 들어온 7,522.34 중 7,521.34를 보낸 뒤 남은 1 USDC가 다음 자산 기록에 없었다(그다음 입금액과 센트까지 같음)
    gas = {"time": NOW - 10 * DAY, "hash": "0x" + "4" * 64, "delta": {"type": "accountActivationGas", "amount": "1.0", "token": "USDC"}}
    f = classify_ledger(gas, FAKE_ADDRESS)
    assert f.direction == "out" and f.usd == D("-1.0")
    odd = dict(gas, delta={"type": "accountActivationGas", "amount": "1.0", "token": "HYPE"})
    assert classify_ledger(odd, FAKE_ADDRESS).direction == "unknown"  # 달러가 아닌 토큰이면 판단 보류


def test_outcome_contract_settled_at_zero_counts_its_loss():
    # 실지갑 W07: 가격 0~1인 결과형 상품('#3800')이 0으로 정산된 체결. 예전엔 '가격 0 이하'로 빼서 손실 $2,607이 빠졌다
    from src.analytics.pnl import fill_problem, summarize

    settle = {"coin": "#3800", "side": "A", "px": "0.0", "sz": "3190.0", "time": NOW - 5 * DAY, "tid": 7, "oid": 7,
              "closedPnl": "-753.78891", "fee": "0.0", "feeToken": "USDC", "dir": "Settlement", "startPosition": "3190.0",
              "crossed": True, "hash": "0x" + "0" * 64}
    assert fill_problem(settle) is None
    assert fill_problem(dict(settle, dir="Close Long")) == "가격이나 수량이 0 이하"  # 정산이 아닌 가격 0은 그대로 이상한 기록
    assert fill_problem(dict(settle, sz="0.0")) == "가격이나 수량이 0 이하"
    perf = summarize([settle], [], NOW - 30 * DAY, NOW, True)
    assert perf.invalid_count == 0 and perf.perp_closed_pnl == D("-753.78891")


def test_all_time_flow_mismatch_does_not_guess_staking_as_the_reason(block_network):
    # 실지갑 W07: 전체 기간 입출금 차이 $1,667이 스테이킹 기록이 없는 한 주에서 났는데, 화면은 스테이킹을 이유로 짐작했다
    staking = {"time": NOW - 3 * DAY, "hash": "0x" + "5" * 64,
               "delta": {"type": "cStakingTransfer", "token": "HYPE", "amount": "10.0", "isDeposit": True}}
    block_network.overrides["userNonFundingLedgerUpdates"] = FakeResponse(
        200, load_fake_responses()["userNonFundingLedgerUpdates"] + [staking])
    at = run_app(block_network, PERIOD_ALL)
    warning = next(w.value for w in at.warning if "차이가 있습니다" in w.value)
    assert "이유는 Hyperliquid 기록으로 확인하지 못했습니다" in warning
    assert "스테이킹한 HYPE가 기록 없이 빠진 만큼" not in warning
