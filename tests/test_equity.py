"""자산 곡선·낙폭·입출금 테스트. 전부 지어낸 숫자다."""

from decimal import Decimal as D

from src.analytics.equity import (
    EquityPoint,
    EquitySeries,
    analyze_drawdown,
    build_series,
    classify_ledger,
    pnl_drawdown,
    reconcile_flows,
    return_index,
)

ME = "0x" + "ab12" * 10
OTHER = "0x" + "cd34" * 10
H = 3_600_000


def period(points):
    """[(시각, 자산, 손익), ...] → portfolio 기간 형식."""
    return {
        "accountValueHistory": [[t, str(v)] for t, v, _ in points],
        "pnlHistory": [[t, str(p)] for t, _, p in points],
        "vlm": "0",
    }


# 30일 기록(12시간 간격)과, 시작점이 다른 7일 기록(겹치는 시각 2개 + 사이 점 1개)
MONTH = [(0, 1000, 0), (12 * H, 1100, 100), (24 * H, 1150, 150)]
WEEK = [(12 * H, 1100, 0), (18 * H, 1300, 200 - 100), (24 * H, 1150, 50)]  # 손익은 12H 기준 0에서 시작


def test_finer_periods_are_aligned_and_merged():
    series = build_series([["perpMonth", period(MONTH)], ["perpWeek", period(WEEK)]], "perp")
    assert series.sources == ["perpMonth", "perpWeek"]
    assert [p.time_ms for p in series.points] == [0, 12 * H, 18 * H, 24 * H]
    merged = series.points[2]
    assert merged.account_value == D("1300") and merged.pnl == D("200")  # 100 + (100 차이)


def test_inconsistent_period_is_not_merged():
    bad_week = [(12 * H, 1100, 0), (18 * H, 1300, 100), (24 * H, 1150, 999)]  # 24H에서 차이가 안 맞음
    series = build_series([["perpMonth", period(MONTH)], ["perpWeek", period(bad_week)]], "perp")
    assert series.sources == ["perpMonth"]
    assert any("맞지 않아" in n for n in series.notes)


def test_flows_are_value_change_minus_pnl_change():
    # 12H~24H: 자산 +1050, 손익 +50 → 1000 입금
    data = [(0, 1000, 0), (12 * H, 1100, 100), (24 * H, 2150, 150)]
    series = build_series([["month", period(data)]], "total")
    assert [p.flow for p in series.points] == [D(0), D(0), D(1000)]
    assert series.net_flow == D(1000)
    assert series.pnl_change == D(150)


def test_missing_period_gives_empty_series():
    series = build_series([["month", period(MONTH)]], "perp")
    assert series.points == [] and series.notes


def pts(rows):
    out, prev_value, prev_pnl = [], None, None
    for t, value, pnl in rows:
        flow = D(0) if prev_value is None else (D(value) - prev_value) - (D(pnl) - prev_pnl)
        out.append(EquityPoint(t, D(value), D(pnl), flow))
        prev_value, prev_pnl = D(value), D(pnl)
    return out


def test_dollar_drawdown_ignores_deposits_and_withdrawals():
    # 손익: 0 → +500 → +200(고점 대비 -300) → +400. 중간에 큰 출금이 있어도 낙폭은 손익으로만 잰다.
    rows = [(0, 10_000, 0), (H, 10_500, 500), (2 * H, 5_200, 200), (3 * H, 5_400, 400)]  # 2H에 5,000 출금
    amount, peak, trough = pnl_drawdown(pts(rows))
    assert amount == D(300) and peak == H and trough == 2 * H


def test_return_index_uses_mid_interval_flows():
    # 1000 → 손익 +100, 같은 구간에 1000 입금 → 분모 1000 + 1000/2 = 1500 → 수익률 100/1500
    rows = [(0, 1000, 0), (H, 2100, 100)]
    index, note = return_index(pts(rows))
    assert note is None
    assert index[-1][1] == 1 + D(100) / D(1500)


def test_percent_drawdown_on_return_index():
    rows = [(0, 1000, 0), (H, 1200, 200), (2 * H, 900, -100), (3 * H, 1000, 0)]
    dd = analyze_drawdown(EquitySeries("total", pts(rows)))
    assert dd.amount == D(300)
    assert dd.pct == D(300) / D(1200)  # 1.2 → 0.9
    assert (dd.pct_peak_ms, dd.pct_trough_ms) == (H, 2 * H)


def test_first_deposit_and_idle_empty_account():
    # 빈 계좌로 쉬다가(0→0), 1000 입금 + 손익 100 → 분모 0 + 1000/2 = 500 → +20%
    rows = [(0, 0, 0), (H, 0, 0), (2 * H, 1100, 100)]
    index, note = return_index(pts(rows))
    assert note is None
    assert [v for _, v in index] == [D(1), D(1), D("1.2")]


def test_return_index_stops_when_ratio_is_undefined():
    # 자산 0인데 손익이 움직임 → 비율을 정할 수 없음
    index, note = return_index(pts([(0, 0, 0), (H, 10, 10)]))
    assert len(index) == 1 and "0 이하" in note
    # 들어온 돈보다 많이 잃음 → 지수가 0 이하
    index, note = return_index(pts([(0, 0, 0), (H, 0, -10)]))
    assert len(index) == 1 and "원금" in note


def test_ledger_classification():
    def entry(delta, t=1):
        return {"time": t, "hash": "0x0", "delta": delta}

    assert classify_ledger(entry({"type": "deposit", "usdc": "500.0"}), ME).usd == D("500.0")
    w = classify_ledger(entry({"type": "withdraw", "usdc": "2499999.0", "fee": "1.0", "nonce": 1}), ME)
    assert (w.direction, w.usd) == ("out", D("-2500000.0"))
    received = classify_ledger(
        entry({"type": "spotTransfer", "user": OTHER, "destination": ME, "token": "HYPE", "amount": "10", "usdcValue": "250.5"}), ME
    )
    assert (received.direction, received.usd, received.token) == ("in", D("250.5"), "HYPE")
    sent = classify_ledger(entry({"type": "send", "user": ME, "destination": OTHER, "token": "USDC", "amount": "100", "usdcValue": "100"}), ME)
    assert (sent.direction, sent.usd) == ("out", D("-100"))
    to_self = classify_ledger(
        entry({"type": "send", "user": ME, "destination": ME, "sourceDex": "", "destinationDex": "xyz", "usdcValue": "50"}), ME
    )
    assert to_self.direction == "internal" and to_self.usd is None
    assert classify_ledger(entry({"type": "cStakingTransfer", "token": "HYPE", "amount": "5", "isDeposit": True}), ME).direction == "internal"
    assert classify_ledger(entry({"type": "somethingNew", "usdc": "1"}), ME).direction == "unknown"


def test_reconcile_flows_matches_portfolio_and_ledger():
    rows = [(0, 1000, 0), (H, 2100, 100), (2 * H, 1600, 100)]  # +1000 입금, -500 출금
    series = EquitySeries("total", pts(rows))
    flows = [
        classify_ledger({"time": H - 10, "delta": {"type": "deposit", "usdc": "1000"}}, ME),
        classify_ledger({"time": 2 * H - 10, "delta": {"type": "withdraw", "usdc": "499", "fee": "1"}}, ME),
        classify_ledger({"time": 5 * H, "delta": {"type": "deposit", "usdc": "7"}}, ME),  # 기간 밖
    ]
    check = reconcile_flows(series, flows)
    assert check.implied == D(500) and check.ledger == D(500) and check.difference == 0


def test_reconcile_skips_samples_before_the_ledger_window():
    # Day 16 (W04): 자산 표본은 30일 구간보다 최대 하루 일찍 시작하지만 원장은 구간 시작부터만 받는다.
    # 그 사이 이체는 원장에 없으므로, 원장을 받기 시작한 뒤의 표본끼리만 비교해야 한다.
    rows = [(0, 1000, 0), (2 * H, 600, 0), (3 * H, 1600, 0)]  # 0~2H에 -400 이체(원장 못 받음), 2H~3H에 +1000
    series = EquitySeries("total", pts(rows))
    ledger_from = H  # 원장은 H부터 받았다
    flows = [classify_ledger({"time": 2 * H + 10, "delta": {"type": "deposit", "usdc": "1000"}}, ME)]
    check = reconcile_flows(series, flows, ledger_from_ms=ledger_from)
    assert check.implied == D(1000) and check.ledger == D(1000) and check.difference == 0
    assert (check.start_ms, check.end_ms) == (2 * H, 3 * H)  # 원장 구간 안의 첫 표본부터
    assert reconcile_flows(series, flows).difference == D(400)  # 전처럼 맞추면 원장에 없는 -400 때문에 어긋난다


def test_reconcile_needs_two_samples_inside_the_ledger_window():
    series = EquitySeries("total", pts([(0, 1000, 0), (2 * H, 1000, 0)]))
    assert reconcile_flows(series, [], ledger_from_ms=H) is None


# ── Day 7 보완: 표본이 적을 때·일부 구간 ─────────────────────

DAY = 24 * H


def test_single_point_series_is_na_not_zero():
    dd = analyze_drawdown(EquitySeries("total", pts([(0, 1000, 0)])), 0, 30 * DAY)
    assert dd.amount is None and dd.pct is None  # 0이 아니라 '알 수 없음'
    assert dd.period_complete is False and dd.period_label == "계산 불가"
    assert any("계산할 수 없습니다" in n for n in dd.notes)
    assert not any("간격은 최대 0시간" in n for n in dd.notes)


def test_empty_series_is_na():
    dd = analyze_drawdown(EquitySeries("perp", []))
    assert dd.amount is None and dd.period_complete is None and "계산할 수 없습니다" in dd.notes[0]


def test_flat_two_point_series_is_a_real_zero():
    dd = analyze_drawdown(EquitySeries("total", pts([(0, 1000, 0), (H, 1000, 0)])))
    assert dd.amount == 0 and dd.pct == 0  # 표본 2개 이상에서 나온 0은 진짜 0


def test_partial_period_is_distinguished_from_full_period():
    start, end = 0, 30 * DAY
    full = analyze_drawdown(EquitySeries("total", pts([(6 * H, 1000, 0), (end - 6 * H, 1100, 100)])), start, end)
    assert full.period_complete is True and full.period_label == "전체 구간"
    late = analyze_drawdown(EquitySeries("total", pts([(10 * DAY, 1000, 0), (end, 900, -100)])), start, end)
    assert late.period_complete is False and late.period_label == "일부 구간"
    assert any("앞쪽 약 10.0일" in n and "일부 기간" in n for n in late.notes)
    early_stop = analyze_drawdown(EquitySeries("total", pts([(0, 1000, 0), (end - 3 * DAY, 1000, 0)])), start, end)
    assert early_stop.period_complete is False and any("뒤쪽 약 3.0일" in n for n in early_stop.notes)


def test_percent_drawdown_is_marked_partial_when_index_stops():
    dd = analyze_drawdown(EquitySeries("total", pts([(0, 100, 0), (H, 50, -50), (2 * H, 0, -100), (3 * H, 10, -90)])))
    assert dd.amount == D(100)  # 달러 낙폭은 끝까지 계산
    assert dd.pct_partial and dd.pct == D("0.5")  # %는 멈추기 전까지만
    assert any("원금" in n for n in dd.notes)


def test_ledger_entry_with_missing_fields_is_unknown_not_zero():
    assert classify_ledger({"time": 1, "delta": {"type": "deposit"}}, ME).direction == "unknown"
    assert classify_ledger({"time": 1, "delta": {"type": "withdraw", "fee": "1"}}, ME).usd is None
    assert classify_ledger({"time": 1}, ME).direction == "unknown"
