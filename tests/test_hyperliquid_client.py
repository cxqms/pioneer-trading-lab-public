"""Hyperliquid 클라이언트·요청 제한기 테스트. 네트워크는 쓰지 않는다."""

from decimal import Decimal

import pytest
import requests

from src.hyperliquid.client import HyperliquidAPIError, HyperliquidClient
from src.hyperliquid.ratelimit import WeightRateLimiter, base_weight, extra_weight
from tests.conftest import FAKE_ADDRESS, FakeResponse, FakeSession

OK_EMPTY = FakeResponse(200, [])


# ── 요청 모양 ────────────────────────────────────────────


def test_fills_payload_uses_lowercase_address_and_raw_fills(fake_session):
    client = HyperliquidClient(session=fake_session)
    client.user_fills_by_time(FAKE_ADDRESS.upper().replace("0X", "0x"), 100, 200)
    assert fake_session.calls[-1] == {
        "type": "userFillsByTime",
        "user": FAKE_ADDRESS,
        "startTime": 100,
        "endTime": 200,
    }  # aggregateByTime을 보내지 않음 = 부분 체결을 합치지 않은 원본


def test_funding_and_ledger_payloads(fake_session):
    client = HyperliquidClient(session=fake_session)
    client.user_funding(FAKE_ADDRESS, 100)
    client.user_non_funding_ledger_updates(FAKE_ADDRESS, 100, 300)
    assert fake_session.calls[0] == {"type": "userFunding", "user": FAKE_ADDRESS, "startTime": 100}
    assert fake_session.calls[1] == {
        "type": "userNonFundingLedgerUpdates",
        "user": FAKE_ADDRESS,
        "startTime": 100,
        "endTime": 300,
    }


def test_invalid_address_never_reaches_network(fake_session):
    client = HyperliquidClient(session=fake_session)
    with pytest.raises(ValueError):
        client.clearinghouse_state("0x123")
    assert fake_session.calls == []


def test_json_floats_are_read_as_decimal():
    session = FakeSession(overrides={"portfolio": FakeResponse(200, text='{"value": 0.1}')})
    result = HyperliquidClient(session=session).portfolio(FAKE_ADDRESS)
    assert result["value"] == Decimal("0.1")
    assert isinstance(result["value"], Decimal)


# ── 재시도 ──────────────────────────────────────────────


def test_rate_limit_then_success_is_retried(no_real_waiting):
    session = FakeSession(overrides={"userFunding": [FakeResponse(429, text=""), OK_EMPTY]})
    assert HyperliquidClient(session=session).user_funding(FAKE_ADDRESS, 0) == []
    assert len(session.calls) == 2
    assert no_real_waiting == [1.0]  # 1초 기다린 뒤 재시도


def test_rate_limit_gives_up_after_max_retries(no_real_waiting):
    session = FakeSession(overrides={"clearinghouseState": FakeResponse(429, text="")})
    with pytest.raises(HyperliquidAPIError) as err:
        HyperliquidClient(session=session).clearinghouse_state(FAKE_ADDRESS)
    assert err.value.status_code == 429
    assert "한도" in str(err.value)
    assert len(session.calls) == 4  # 첫 시도 + 재시도 3번
    assert no_real_waiting == [1.0, 2.0, 4.0]


def test_retry_after_header_is_respected(no_real_waiting):
    session = FakeSession(
        overrides={"portfolio": [FakeResponse(429, text="", headers={"Retry-After": "7"}), FakeResponse(200, [])]}
    )
    HyperliquidClient(session=session).portfolio(FAKE_ADDRESS)
    assert no_real_waiting == [7.0]


def test_server_error_and_timeout_are_retried(no_real_waiting):
    session = FakeSession(
        overrides={"portfolio": [FakeResponse(502, text="bad gateway"), requests.Timeout(), FakeResponse(200, [])]}
    )
    assert HyperliquidClient(session=session).portfolio(FAKE_ADDRESS) == []
    assert len(session.calls) == 3


def test_rejected_request_is_not_retried(no_real_waiting):
    # 실제로 잘못된 요청을 보내면 422와 함께 JSON이 아닌 글자가 온다
    bad = FakeResponse(422, text="Failed to deserialize the JSON body into the target type")
    session = FakeSession(overrides={"clearinghouseState": bad})
    with pytest.raises(HyperliquidAPIError) as err:
        HyperliquidClient(session=session).clearinghouse_state(FAKE_ADDRESS)
    assert err.value.status_code == 422
    assert "Failed to deserialize" in str(err.value)
    assert len(session.calls) == 1
    assert no_real_waiting == []


def test_non_json_success_body_is_not_retried():
    session = FakeSession(overrides={"portfolio": FakeResponse(200, text="<html>maintenance</html>")})
    with pytest.raises(HyperliquidAPIError):
        HyperliquidClient(session=session).portfolio(FAKE_ADDRESS)
    assert len(session.calls) == 1


def test_connection_error_gives_up_with_message():
    session = FakeSession(overrides={"portfolio": requests.ConnectionError()})
    with pytest.raises(HyperliquidAPIError) as err:
        HyperliquidClient(session=session).portfolio(FAKE_ADDRESS)
    assert "연결" in str(err.value)


# ── 요청 제한기 ──────────────────────────────────────────


def test_weights_follow_official_docs():
    assert base_weight("clearinghouseState") == 2
    assert base_weight("portfolio") == 20
    assert base_weight("userFillsByTime") == 20
    assert extra_weight("userFillsByTime", 2000) == 100
    assert extra_weight("userFunding", 21) == 2  # 20건마다, 올림
    assert extra_weight("portfolio", 500) == 0


class FakeClock:
    def __init__(self):
        self.now = 1000.0
        self.slept = []

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


def test_limiter_waits_when_budget_is_used_up():
    clock = FakeClock()
    limiter = WeightRateLimiter(budget_per_minute=100, clock=clock, sleep=clock.sleep)
    limiter.acquire(60)
    clock.now += 10
    limiter.acquire(30)
    assert clock.slept == []  # 90 ≤ 100
    limiter.acquire(20)  # 110 > 100 → 첫 기록(60)이 60초를 넘길 때까지 대기
    assert clock.slept == [50.0]
    assert limiter.used() == 50  # 30 + 20


def test_limiter_counts_extra_weight_from_responses():
    clock = FakeClock()
    limiter = WeightRateLimiter(budget_per_minute=1000, clock=clock, sleep=clock.sleep)
    session = FakeSession(overrides={"userFillsByTime": FakeResponse(200, [{"time": i} for i in range(40)])})
    HyperliquidClient(session=session, limiter=limiter).user_fills_by_time(FAKE_ADDRESS, 0)
    assert limiter.used() == 20 + 2  # 기본 20 + 40건/20


# ── Day 17: 정상(200)인데 형식이 이상한 응답 · 재시도 예산 ─────────────


@pytest.mark.parametrize("body", [{"error": "something"}, None, "text", [1, 2], [{"coin": "BTC"}], [{"time": "soon"}]])
@pytest.mark.parametrize("call", ["user_fills_by_time", "user_twap_slice_fills_by_time", "user_funding",
                                  "user_non_funding_ledger_updates"])
def test_time_range_endpoints_reject_an_unexpected_success_body(call, body):
    # 목록이 아니거나 시각 없는 기록이 오면 '거래 없음'으로 넘기지 않고 오류로 알린다
    kind = {"user_fills_by_time": "userFillsByTime", "user_twap_slice_fills_by_time": "userTwapSliceFillsByTime",
            "user_funding": "userFunding", "user_non_funding_ledger_updates": "userNonFundingLedgerUpdates"}[call]
    session = FakeSession(overrides={kind: FakeResponse(200, body)})
    with pytest.raises(HyperliquidAPIError, match="형식"):
        getattr(HyperliquidClient(session=session), call)(FAKE_ADDRESS, 0, 1)


def test_empty_list_is_still_no_records():
    session = FakeSession(overrides={"userFillsByTime": FakeResponse(200, [])})
    assert HyperliquidClient(session=session).user_fills_by_time(FAKE_ADDRESS, 0, 1) == []


def test_retries_are_counted_in_the_request_budget(no_real_waiting):
    # 다시 시도한 요청도 IP 가중치를 쓴다 → 예산 계산에서 빠지면 한도를 넘는다
    items = [{"time": 1, "delta": {"type": "funding"}}] * 3
    session = FakeSession(overrides={"userFunding": [FakeResponse(429), FakeResponse(200, items)]})
    limiter = WeightRateLimiter(sleep=lambda s: None)
    HyperliquidClient(session=session, limiter=limiter).user_funding(FAKE_ADDRESS, 0, 1)
    assert len(session.calls) == 2
    assert limiter.used() == 2 * base_weight("userFunding") + extra_weight("userFunding", 3)
