"""v0.3.6 '성과' 탭의 주문 수: 체결 수와 같은 기준(무기한선물 + HIP-3)으로 센다(사람 검토 1-9).

예전에는 체결은 무기한선물만, 주문은 현물까지 세어서 현물도 거래한 지갑은 주문이 더 많게 나왔다
(실지갑: 체결 141건 · 주문 88개, 그중 무기한선물 주문은 12개). 전부 지어낸 거래다.
"""

from streamlit.testing.v1 import AppTest

from src.analytics.pnl import summarize
from tests.conftest import FAKE_ADDRESS, FakeResponse, load_fake_responses
from tests.test_analytics import DAY1, END, FILLS, START, fill
from tests.test_smoke import APP_PATH, captions, submit


def test_perp_orders_leave_out_spot_orders():
    s = summarize(FILLS, [], START, END)
    # 구간 안 주문 9개 = 무기한선물 ETH 1·2·3, BTC 4·5, HIP-3 6·7, 현물 8·9 (구간 밖 99는 안 셈)
    assert s.orders == 9
    assert s.perp_orders == 7


def test_split_order_counts_once():
    split = [fill("ETH", "B", "0.5", "3000", "0", oid=1, tid=1), fill("ETH", "B", "0.5", "3000", "0.5", oid=1, tid=2)]
    assert summarize(split, [], START, END).perp_orders == 1


def test_spot_only_wallet_has_no_perp_orders():
    spot = [fill("@107", "B", "10", "20", "0", oid=8, tid=1, token="HYPE"), fill("@107", "A", "5", "22", "10", oid=9, tid=2)]
    s = summarize(spot, [], START, END)
    assert (s.orders, s.perp_orders) == (2, 0)


def test_hip3_orders_are_perp_orders():
    hip3 = [fill("xyz:XYZ100", "B", "1", "100", "0", oid=6, tid=1), fill("xyz:XYZ100", "A", "1", "110", "1", oid=7, tid=2)]
    assert summarize(hip3, [], START, END).perp_orders == 2


def test_perp_orders_match_the_coin_table():
    s = summarize(FILLS, [], START, END)
    assert s.perp_orders == sum(c.orders for c in s.coins if c.market != "spot")


def test_screen_counts_only_perp_orders(block_network):
    """현물 체결 3건(주문 2개)을 더해도 성과 줄은 무기한선물 체결 2건 · 주문 1개 그대로."""
    perp = load_fake_responses()["userFillsByTime"]
    t = perp[0]["time"]
    spot = [
        fill("@107", "B", "10", "20", "0", fee="0.01", oid=2001, tid=6001, time=t, token="HYPE"),
        fill("@107", "B", "5", "20", "10", fee="0.01", oid=2001, tid=6002, time=t, token="HYPE"),
        fill("@107", "A", "5", "22", "15", fee="0.11", oid=2002, tid=6003, time=t),
    ]
    block_network.overrides["userFillsByTime"] = FakeResponse(200, perp + spot)
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    text = captions(at)
    assert "체결 2건 · 주문 1개" in text
    assert "주문 3개" not in text
    assert "현물 거래는 따로 셌고" in text  # 현물이 들어온 것은 맞다
    assert DAY1 < t  # 가상 체결이 구간 안에 있다는 전제
