"""v0.2.3 스테이킹: 잔고·기록 정리, 기록 없이 줄어든 양(아래 한계), 수집·화면. 가상 데이터만 쓴다."""

from decimal import Decimal as D

import pytest
from streamlit.testing.v1 import AppTest

from src.analytics.staking import staking_view
from src.database.storage import Storage
from src.hyperliquid.client import HyperliquidAPIError, HyperliquidClient
from src.hyperliquid.collector import sync_wallet
from src.ui_text import VIEW_RAW
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeResponse, FakeSession
from tests.test_smoke import APP_PATH, show, submit

DAY = 86_400_000
START, END = FIXTURE_NOW_MS - 30 * DAY, FIXTURE_NOW_MS


def summary(undelegated="0", delegated="0", pending="0"):
    return {"delegated": delegated, "undelegated": undelegated, "totalPendingWithdrawal": pending, "nPendingWithdrawals": 0}


def event(t, kind, **body):
    return {"time": t, "hash": "0x" + "0" * 64, "delta": {kind: body}}


# ── 정리 계산 ───────────────────────────────────────────


def test_view_shows_balances_window_moves_and_unrecorded_decrease():
    # W04에서 본 모양: 이번 기간에 1,000 HYPE를 넣었는데 지금 잔고는 133.38, 빼낸 기록은 없음
    history = [event(START - 200 * DAY, "cDeposit", amount="3509.79"),
               event(END - 20 * DAY, "cDeposit", amount="500.0"), event(END - 10 * DAY, "cDeposit", amount="500.0")]
    v = staking_view(summary("133.38062785"), history, START, END)
    assert (v.delegated, v.undelegated, v.pending, v.total) == (D(0), D("133.38062785"), D(0), D("133.38062785"))
    assert (v.deposits, v.withdrawals) == (D("1000.0"), D(0))
    assert len(v.events) == 2 and v.all_events == 3
    assert v.unrecorded_min == D("866.61937215")  # 시작 잔고가 0이었어도 적어도 이만큼은 기록 없이 줄었다


def test_recorded_withdrawals_explain_the_decrease():
    history = [event(END - 5 * DAY, "cDeposit", amount="1000"),
               event(END - 3 * DAY, "cWithdrawal", amount="866.62", phase="finalized")]
    v = staking_view(summary("133.38"), history, START, END)
    assert v.withdrawals == D("866.62") and v.unrecorded_min is None


def test_initiated_withdrawal_is_still_counted_in_pending_not_twice():
    # 빼기 시작한 양은 '빼는 중'으로 잔고에 남는다(7일 뒤 끝남) → 끝난 것만 뺀 양으로 센다
    history = [event(END - 5 * DAY, "cDeposit", amount="100"),
               event(END - 1 * DAY, "cWithdrawal", amount="40", phase="initiated")]
    v = staking_view(summary("60", pending="40"), history, START, END)
    assert v.total == D(100) and v.withdrawals == D(0) and v.unrecorded_min is None


def test_delegating_moves_between_buckets_without_changing_the_total():
    history = [event(END - 5 * DAY, "cDeposit", amount="100"),
               event(END - 4 * DAY, "delegate", validator="0x" + "1" * 40, amount="70", isUndelegate=False)]
    v = staking_view(summary("30", delegated="70"), history, START, END)
    assert v.total == D(100) and v.delegations == 1 and v.unrecorded_min is None


def test_unknown_event_type_means_we_do_not_claim_an_unrecorded_decrease():
    history = [event(END - 5 * DAY, "cDeposit", amount="100"), event(END - 2 * DAY, "somethingNew", amount="90")]
    v = staking_view(summary("10"), history, START, END)
    assert v.unknown == 1 and v.unrecorded_min is None


def test_missing_or_broken_staking_data_gives_no_view():
    assert staking_view(None, [], START, END) is None
    assert staking_view({"delegated": "abc"}, [], START, END) is None
    v = staking_view(summary("5"), None, START, END)
    assert v.total == D(5) and v.events == [] and v.unrecorded_min is None


# ── 받기 ────────────────────────────────────────────────


@pytest.mark.parametrize("call,body", [("delegator_summary", []), ("delegator_summary", {"x": 1}),
                                       ("delegator_history", {"error": "x"}), ("delegator_history", [{"delta": {}}])])
def test_staking_endpoints_reject_an_unexpected_success_body(call, body):
    kind = {"delegator_summary": "delegatorSummary", "delegator_history": "delegatorHistory"}[call]
    session = FakeSession(overrides={kind: FakeResponse(200, body)})
    with pytest.raises(HyperliquidAPIError, match="형식"):
        getattr(HyperliquidClient(session=session), call)(FAKE_ADDRESS)


def test_sync_collects_staking_and_a_staking_failure_does_not_make_the_data_partial():
    session = FakeSession(overrides={"delegatorSummary": FakeResponse(200, summary("12.5")),
                                     "delegatorHistory": FakeResponse(500, text="boom")})
    snap = sync_wallet(HyperliquidClient(session=session), Storage(":memory:"), FAKE_ADDRESS, now_ms=FIXTURE_NOW_MS)
    assert snap.data["delegatorSummary"]["undelegated"] == "12.5"
    assert "delegatorHistory" in snap.errors
    assert snap.is_complete  # 스테이킹은 성과·판정 숫자에 쓰지 않는 보조 정보라 '일부 빠짐'으로 보지 않는다


# ── 화면 ────────────────────────────────────────────────


def staking_session(block_network, undelegated="133.38062785", history=None):
    history = history if history is not None else [
        event(END - 20 * DAY, "cDeposit", amount="500.0"), event(END - 10 * DAY, "cDeposit", amount="500.0")]
    block_network.overrides["delegatorSummary"] = FakeResponse(200, summary(undelegated))
    block_network.overrides["delegatorHistory"] = FakeResponse(200, history)


def test_staking_notice_states_the_numbers(block_network):
    staking_session(block_network)
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    notice = next(i.value for i in at.info if "스테이킹" in i.value)
    assert "1,000" in notice and "133.38" in notice and "866.62" in notice
    assert "기록" in notice


def test_raw_view_has_a_staking_tab_with_balances_and_moves(block_network):
    staking_session(block_network)
    at = show(submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS), VIEW_RAW)
    at.segmented_control(key="snapshot_view").set_value("스테이킹").run(timeout=30)
    assert not at.exception
    labels = {m.label: m.value for m in at.metric}
    assert labels.get("지금 스테이킹 잔고") == "133.38 HYPE"
    moves = next(d.value for d in at.dataframe if "HYPE" in d.value.columns)
    assert len(moves) == 2 and set(moves["종류"]) == {"스테이킹으로 넣음"}


def test_staking_failure_shows_a_line_but_not_the_partial_warning(block_network):
    block_network.overrides["delegatorSummary"] = FakeResponse(500, text="boom")
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    assert any("스테이킹" in e.value for e in at.error)
    from src.ui_text import WARN_PARTIAL
    assert not any(WARN_PARTIAL in w.value for w in at.warning)
