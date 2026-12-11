"""성과 계산 테스트. 전부 지어낸 거래이고, 기대값은 손으로 계산했다."""

from decimal import Decimal as D

import pytest

from src.analytics.pnl import closes_position, market_type, summarize, to_decimal

DAY1 = 1761955200000  # 2025-11-01 00:00 UTC
DAY2 = DAY1 + 86_400_000
START, END = DAY1, DAY2 + 86_399_999


def fill(coin, side, sz, px, start, closed="0", fee="0", oid=0, tid=0, time=DAY1, token="USDC", **extra):
    return {
        "coin": coin, "side": side, "sz": sz, "px": px, "startPosition": start, "closedPnl": closed,
        "fee": fee, "feeToken": token, "oid": oid, "tid": tid, "time": time, **extra,
    }


FILLS = [
    # 구간 밖(무시돼야 함)
    fill("ETH", "B", "9.0", "1000", "0", fee="999", oid=99, tid=99, time=DAY1 - 1),
    # ETH: 1.0 매수 → 주문 하나가 0.5씩 두 번 체결 → 2.0 전량 매도 (평단 3005, 실현 190)
    fill("ETH", "B", "1.0", "3000", "0", fee="1.5", oid=1, tid=1),
    fill("ETH", "B", "0.5", "3010", "1.0", fee="0.75", oid=2, tid=2),
    fill("ETH", "B", "0.5", "3010", "1.5", fee="0.75", oid=2, tid=3),
    fill("ETH", "A", "2.0", "3100", "2.0", closed="190", fee="3.1", oid=3, tid=4, time=DAY2),
    # BTC: 0.1 롱 → 0.3 매도로 숏 0.2로 뒤집힘 (롱 하나 닫힘, 실현 100)
    fill("BTC", "B", "0.1", "60000", "0", fee="3", oid=4, tid=5),
    fill("BTC", "A", "0.3", "61000", "0.1", closed="100", fee="9.15", oid=5, tid=6, time=DAY2,
         liquidation={"liquidatedUser": "0x" + "00" * 20, "markPx": "61000", "method": "market"}),
    # HIP-3: 메이커 리베이트(음수 수수료) 포함
    fill("xyz:XYZ100", "B", "1", "100", "0", fee="0.05", oid=6, tid=7),
    fill("xyz:XYZ100", "A", "1", "110", "1", closed="10", fee="-0.01", oid=7, tid=8, time=DAY2),
    # 현물: 살 때 수수료는 산 토큰(HYPE)으로
    fill("@107", "B", "10", "20", "0", fee="0.01", oid=8, tid=9, token="HYPE"),
    fill("@107", "A", "5", "22", "10", closed="10", fee="0.11", oid=9, tid=10, time=DAY2),
]

FUNDING = [
    {"delta": {"type": "funding", "coin": "ETH", "usdc": "-2.0", "szi": "2.0", "fundingRate": "0.0001"}, "time": DAY1 + 3_600_000},
    {"delta": {"type": "funding", "coin": "BTC", "usdc": "1.5", "szi": "-0.2", "fundingRate": "0.0001"}, "time": DAY2 + 3_600_000},
    {"delta": {"type": "funding", "coin": "xyz:XYZ100", "usdc": "-0.5", "szi": "1", "fundingRate": "0.0001"}, "time": DAY1 + 7_200_000},
    {"delta": {"type": "funding", "coin": "ETH", "usdc": "-100", "szi": "9", "fundingRate": "0.01"}, "time": END + 1},  # 구간 밖
]


@pytest.fixture
def summary():
    return summarize(FILLS, FUNDING, START, END)


def test_counts_fills_orders_and_closed_positions(summary):
    assert summary.fills == 10  # 구간 밖 1건 제외
    assert summary.orders == 9  # 주문 2가 두 번 체결 → 체결 10건, 주문 9개
    assert summary.closed_positions == 3  # ETH 청산, BTC 뒤집힘, XYZ100 청산 (현물 제외)
    assert summary.liquidation_fills == 1


def test_realized_pnl_and_fees_are_not_double_counted(summary):
    assert summary.perp_closed_pnl == D("300")  # 190 + 100 + 10
    assert summary.perp_fees_usd == D("18.29")  # 6.1 + 12.15 + 0.04(리베이트 포함)
    assert summary.funding_received == D("1.5")
    assert summary.funding_paid == D("-2.5")
    assert summary.funding_net == D("-1.0")
    assert summary.perp_net_realized == D("280.71")  # 300 - 18.29 - 1.0


def test_volume_by_market(summary):
    assert summary.volume_by_market["perp"] == D("36510")  # ETH 12210 + BTC 24300
    assert summary.volume_by_market["hip3"] == D("210")
    assert summary.volume_by_market["spot"] == D("310")
    assert summary.perp_volume == D("36720")


def test_spot_is_separate_and_fees_stay_in_their_own_token(summary):
    assert summary.closed_pnl_by_market["spot"] == D("10")
    assert summary.fees_by_token == {"USDC": D("18.40"), "HYPE": D("0.01")}
    spot = next(c for c in summary.coins if c.coin == "@107")
    assert spot.fees_usd == D("0.11") and spot.fees_other == {"HYPE": D("0.01")}
    assert any("현물" in note for note in summary.notes)


def test_per_coin_numbers_add_up_to_total(summary):
    perp_coins = [c for c in summary.coins if c.market != "spot"]
    assert sum((c.net for c in perp_coins), D(0)) == summary.perp_net_realized
    eth = next(c for c in summary.coins if c.coin == "ETH")
    assert (eth.fills, eth.orders, eth.closed_positions) == (4, 3, 1)
    assert eth.net == D("190") - D("6.1") - D("2.0")


def test_daily_breakdown_by_utc_date(summary):
    assert [d.date for d in summary.daily] == ["2025-11-01", "2025-11-02"]
    day1, day2 = summary.daily
    assert day1.closed_pnl == 0 and day1.fees_usd == D("6.05") and day1.funding == D("-2.5")
    assert day2.closed_pnl == D("300") and day2.fees_usd == D("12.24") and day2.funding == D("1.5")
    assert day1.net + day2.net == summary.perp_net_realized


def test_incomplete_data_is_flagged():
    s = summarize(FILLS, FUNDING, START, END, complete=False)
    assert not s.complete
    assert any("받지 못한" in note for note in s.notes)


def test_empty_wallet():
    s = summarize([], [], START, END)
    assert s.fills == 0 and s.perp_net_realized == 0 and s.daily == []


def test_helpers():
    assert market_type("ETH") == "perp"
    assert market_type("xyz:XYZ100") == "hip3"
    assert market_type("@107") == "spot" and market_type("PURR/USDC") == "spot"
    assert to_decimal("0.1") + to_decimal("0.2") == D("0.3")
    with pytest.raises(TypeError):
        to_decimal(0.1)
    with pytest.raises(ValueError):
        to_decimal("abc")
    assert closes_position({"startPosition": "-1", "sz": "1", "side": "B"})
    assert not closes_position({"startPosition": "-1", "sz": "0.5", "side": "B"})  # 일부만 줄임
    assert not closes_position({"startPosition": "0", "sz": "1", "side": "B"})  # 새로 염


def test_float_noise_in_start_position_is_tolerated():
    # 실측: API startPosition에 "...0000002" 같은 잡음이 붙는다. 그래도 0이 된 것으로 봐야 한다.
    assert closes_position({"startPosition": "-2543078.1000000002", "sz": "2543078.1", "side": "B"})
    from src.analytics.pnl import positions_match
    assert positions_match(D("-2197030.7000000002"), D("-2197030.7"))
    assert not positions_match(D("222.1"), D("558.2"))


# ── Day 7 보완: 이상한 기록 ──────────────────────────────


def without(record, key):
    return {k: v for k, v in record.items() if k != key}


def test_unexpected_side_and_missing_fields_are_excluded_not_guessed():
    bad_fills = [
        fill("ETH", "X", "1", "3000", "0", oid=50, tid=50),  # side가 B/A가 아님 → 매도로 치면 안 됨
        without(fill("ETH", "B", "1", "3000", "0", oid=51, tid=51), "sz"),  # 수량 없음 → 예전엔 앱이 멈춤
        fill("ETH", "B", "abc", "3000", "0", oid=52, tid=52),  # 숫자가 아님
        {**fill("ETH", "B", "1", "3000", "0", oid=53, tid=53), "time": None},  # 시각 없음
        without(fill("ETH", "B", "1", "3000", "0", oid=54, tid=54), "startPosition"),  # 무기한선물인데 시작 포지션 없음
        fill("ETH", "B", "0", "3000", "0", oid=55, tid=55),  # 수량 0
    ]
    bad_funding = [{"delta": {"type": "funding", "coin": "ETH"}, "time": DAY1 + 1}]  # 금액 없음
    s = summarize(FILLS + bad_fills, FUNDING + bad_funding, START, END)
    good = summarize(FILLS, FUNDING, START, END)
    # 이상한 기록이 숫자에 섞이지 않는다
    assert (s.fills, s.perp_net_realized, s.perp_volume, s.funding_net) == (
        good.fills, good.perp_net_realized, good.perp_volume, good.funding_net)
    assert s.invalid_count == 7 and not s.complete
    assert s.invalid_records["체결: 알 수 없는 side 값('X')"] == 1
    assert s.invalid_records["체결: 필드 없음(sz)"] == 1
    assert s.invalid_records["펀딩비: 필드 없음(usdc)"] == 1
    assert any("7건은 계산에서 뺐습니다" in n for n in s.notes)
    assert any("받지 못한" in n for n in s.notes)


def test_spot_fill_without_start_position_is_still_valid():
    s = summarize([without(fill("@107", "B", "1", "20", "0", oid=60, tid=60), "startPosition")], [], START, END)
    assert s.invalid_count == 0 and s.fills == 1 and s.complete


def test_bad_record_outside_the_window_is_ignored():
    s = summarize([fill("ETH", "X", "1", "1", "0", time=DAY1 - 5)], [], START, END)
    assert s.invalid_count == 0 and s.complete
