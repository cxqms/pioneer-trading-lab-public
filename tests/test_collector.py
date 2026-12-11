"""이어받기·중복 제거·수집 테스트. 가상 데이터만 쓴다."""

from src.hyperliquid.client import HyperliquidAPIError, HyperliquidClient
from src.database.storage import missing_intervals
from src.hyperliquid.collector import DAY_MS, collect_recent_first, fetch_raw_snapshot, snapshot_from_dict, snapshot_to_dict
from src.utils import to_json_text
from tests.conftest import FAKE_ADDRESS, FakeResponse, FakeSession

NOW_MS = 1764547200000  # 가상의 "지금"


class FakeServer:
    """공식 API처럼 동작하는 가짜 서버: [start, end] 구간을 오래된 순으로 최대 limit건 돌려준다."""

    def __init__(self, records, limit, fail_on_call=None):
        self.records = sorted(records, key=lambda r: r["time"])
        self.limit = limit
        self.calls = []
        self.fail_on_call = fail_on_call

    def __call__(self, start, end):
        self.calls.append((start, end))
        if self.fail_on_call == len(self.calls):
            raise HyperliquidAPIError("가짜 서버 오류")
        return [r for r in self.records if start <= r["time"] <= end][: self.limit]


def fake_fills(n, start=0, step=1, same_time_every=1):
    """n건의 가상 체결. same_time_every=3이면 3건씩 같은 시각(한 블록에서 나눠 체결)."""
    return [{"tid": i, "oid": i // same_time_every, "time": start + (i // same_time_every) * step} for i in range(n)]


# ── 이어받기 (최근 기록부터) ─────────────────────────────
# 무거운 지갑은 요청 상한에 닿기 쉬워, 빠지더라도 오래된 쪽이 빠지게 최근 기록부터 받는다(Day 15).


def collect(records, gaps, limit=10, max_pages=50, **kwargs):
    server = FakeServer(records, limit=limit, **kwargs)
    return server, collect_recent_first(server, gaps, page_limit=limit, max_pages=max_pages)


def test_light_range_takes_one_request():
    server, result = collect(fake_fills(9), [(0, 10_000)])
    assert result.stop_reason == "end"
    assert server.calls == [(0, 10_000)]
    assert result.covered == [(0, 10_000)]
    assert [r["tid"] for r in result.items] == list(range(9))


def test_exactly_full_page_is_not_taken_as_the_end():
    # 한도와 똑같이 10건이 오면 더 있을 수 있다 → 한 번 더 확인한다
    server, result = collect(fake_fills(10), [(0, 10_000)])
    assert len(server.calls) >= 2
    assert result.stop_reason == "end"
    assert result.covered == [(0, 10_000)]
    assert [r["tid"] for r in result.items] == list(range(10))


def test_collects_everything_once_and_removes_boundary_duplicates():
    records = fake_fills(25, step=7)
    _, result = collect(records, [(0, 10_000)])
    assert result.stop_reason == "end"
    assert [r["tid"] for r in result.items] == list(range(25))  # 빠짐도 중복도 없음
    assert result.duplicates_removed >= 1  # 쪽 경계의 기록이 다시 온다
    assert result.covered == [(0, 10_000)]


def test_records_sharing_a_timestamp_across_pages_are_all_kept():
    # 3건씩 같은 시각 → 쪽 경계가 같은 시각 묶음 한가운데에 걸린다
    records = fake_fills(30, step=5, same_time_every=3)
    _, result = collect(records, [(0, 10_000)])
    assert sorted(r["tid"] for r in result.items) == list(range(30))
    assert result.covered == [(0, 10_000)]


def test_heavy_range_keeps_the_newest_records_when_the_budget_runs_out():
    # 실제 예산은 40번이다. 예산이 몇 번뿐이면 구간(약 5쪽) 단위로만 순서가 지켜져서, 여기서는 12번을 준다.
    records = fake_fills(200, step=50)  # 0 ~ 9,950
    _, result = collect(records, [(0, 10_000)], max_pages=12)
    assert result.stop_reason == "max_pages"
    assert result.pages == 12
    got = {r["tid"] for r in result.items}
    assert set(range(150, 200)) <= got  # 가장 최근 50건은 다 받았다
    missing = missing_intervals(0, 10_000, result.covered)
    assert missing and all(b < records[150]["time"] for _, b in missing)  # 빠진 곳은 모두 그보다 오래된 쪽
    for a, b in result.covered:  # '받음'으로 적은 구간 안의 기록은 정말 다 받았다
        assert {r["tid"] for r in records if a <= r["time"] <= b} <= got


def test_recent_burst_is_fetched_first():
    old = fake_fills(10, step=900)  # 0 ~ 8,100에 드문드문
    burst = [{"tid": 100 + i, "oid": 100 + i, "time": 9_000 + i * 5} for i in range(150)]  # 마지막에 150건 몰림
    _, result = collect(old + burst, [(0, 10_000)], max_pages=12)
    assert result.stop_reason == "max_pages"
    got = {r["tid"] for r in result.items}
    assert {r["tid"] for r in burst[-10:]} <= got  # 가장 최근 것부터 받았다


def test_long_quiet_stretch_does_not_burn_requests():
    # 처음에 몰아서 거래하고 오래 쉰 지갑: 빈 구간을 잘게 잘라 헛요청을 반복하면 안 된다
    burst = fake_fills(30)  # 0 ~ 29
    late = [{"tid": 1000 + i, "oid": 1000 + i, "time": 1_000_000 + i} for i in range(5)]
    server, result = collect(burst + late, [(0, 1_000_100)])
    assert result.stop_reason == "end"
    assert len(result.items) == 35
    assert result.covered == [(0, 1_000_100)]
    assert len(server.calls) <= 20


def test_crowded_millisecond_is_skipped_and_the_rest_is_collected():
    crowded = [{"tid": i, "time": 500} for i in range(15)]  # 한 시각에 15건, 한도 10
    others = [{"tid": 100, "time": 100}, {"tid": 101, "time": 900}]
    _, result = collect(crowded + others, [(0, 1_000)])
    assert result.stop_reason == "end"
    assert result.crowded_ms == [500]
    assert {100, 101} <= {r["tid"] for r in result.items}
    assert result.covered == [(0, 499), (501, 1_000)]  # 몰린 그 시각만 '모름'


def test_newest_gap_is_fetched_first():
    old = [{"tid": i, "time": i * 10} for i in range(50)]
    new = [{"tid": 1000 + i, "time": 5_000 + i * 10} for i in range(50)]
    server, _ = collect(old + new, [(0, 999), (5_000, 5_999)], max_pages=3)
    assert server.calls[0] == (5_000, 5_999)
    assert all(start >= 5_000 for start, _ in server.calls)  # 예산이 모자라면 최근 구간에만 쓴다


def test_keeps_what_it_got_when_a_later_request_fails():
    records = fake_fills(25, step=100)
    _, result = collect(records, [(0, 10_000)], fail_on_call=2)
    assert result.stop_reason == "error"
    assert result.error == "가짜 서버 오류"
    assert len(result.items) == 10
    assert result.covered == [(0, records[9]["time"] - 1)]  # 마지막 시각은 일부만 왔을 수 있어 그 직전까지


def test_empty_range_is_complete():
    _, result = collect([], [(0, 10_000)])
    assert result.stop_reason == "end"
    assert result.items == [] and result.pages == 1
    assert result.covered == [(0, 10_000)]


def test_no_gaps_means_no_requests():
    server, result = collect(fake_fills(5), [])
    assert server.calls == [] and result.pages == 0 and result.stop_reason == "end"


def test_progress_callback_reports_each_page():
    seen = []
    server = FakeServer(fake_fills(25, step=100), limit=10)
    collect_recent_first(server, [(0, 10_000)], 10, 50, on_page=lambda p, n: seen.append((p, n)))
    assert [p for p, _ in seen] == list(range(1, len(server.calls) + 1))
    assert seen[-1][1] == 25


# ── 지갑 전체 수집 ───────────────────────────────────────


def test_snapshot_collects_all_sources(fake_session):
    snap = fetch_raw_snapshot(HyperliquidClient(session=fake_session), FAKE_ADDRESS, days=30, now_ms=NOW_MS)
    assert set(snap.data) == {
        "clearinghouseState",
        "portfolio",
        "userFillsByTime",
        "userTwapSliceFillsByTime",
        "userFunding",
        "userNonFundingLedgerUpdates",
        "delegatorSummary",  # v0.2.3 스테이킹 잔고
        "delegatorHistory",  # v0.2.3 스테이킹 기록
    }
    assert snap.start_ms == NOW_MS - 30 * DAY_MS
    ranged = [c for c in fake_session.calls if "startTime" in c]
    assert len(ranged) == 4  # 한도보다 적게 와서 한 번씩만 요청
    assert all(c["startTime"] == snap.start_ms and c["endTime"] == NOW_MS for c in ranged)
    assert snap.is_complete


def test_snapshot_counts_fills_not_trades(fake_session):
    snap = fetch_raw_snapshot(HyperliquidClient(session=fake_session), FAKE_ADDRESS, now_ms=NOW_MS)
    fills = next(c for c in snap.coverage if c.name == "userFillsByTime")
    # 가상 데이터: 같은 주문(oid 1001)이 두 번에 나눠 체결됨 → 체결 2건 (거래 1건 아님)
    assert fills.count == 2
    assert fills.complete


def test_snapshot_keeps_going_when_one_source_fails():
    session = FakeSession(overrides={"portfolio": FakeResponse(422, text="bad request")})
    snap = fetch_raw_snapshot(HyperliquidClient(session=session), FAKE_ADDRESS, now_ms=NOW_MS)
    assert snap.data["portfolio"] is None
    assert "portfolio" in snap.errors
    assert snap.data["userFillsByTime"]  # 나머지는 받음
    assert not snap.is_complete


def test_snapshot_serializes_to_json(fake_session):
    snap = fetch_raw_snapshot(HyperliquidClient(session=fake_session), FAKE_ADDRESS, now_ms=NOW_MS)
    text = to_json_text(snapshot_to_dict(snap))
    assert '"userFillsByTime"' in text
    assert '"complete": true' in text


# ── TWAP 체결·공식 거래량 대조 ───────────────────────────


def test_twap_slice_fills_are_flattened_like_normal_fills():
    raw = [{"fill": {"coin": "BTC", "px": "100", "sz": "1", "time": NOW_MS - 1, "tid": 1, "oid": 2, "twapId": 7}, "twapId": 7}]
    session = FakeSession(overrides={"userTwapSliceFillsByTime": FakeResponse(200, raw)})
    snap = fetch_raw_snapshot(HyperliquidClient(session=session), FAKE_ADDRESS, now_ms=NOW_MS)
    assert snap.data["userTwapSliceFillsByTime"] == [raw[0]["fill"]]


def portfolio_with_volume(vlm, first=NOW_MS - 30 * DAY_MS, last=NOW_MS):
    body = {"accountValueHistory": [[first, "100"], [last, "100"]], "pnlHistory": [[first, "0"], [last, "0"]], "vlm": vlm}
    return [["perpMonth", body]]


def test_volume_matching_official_figure_passes():
    from src.hyperliquid.collector import official_volume_gap

    fills = [{"coin": "ETH", "px": "3000", "sz": "1", "time": NOW_MS - 10}]
    twap = [{"coin": "xyz:XYZ100", "px": "100", "sz": "10", "time": NOW_MS - 5}]
    spot = [{"coin": "@107", "px": "20", "sz": "1000", "time": NOW_MS - 5}]  # 현물은 공식 Perp 거래량에 없음
    data = {"portfolio": portfolio_with_volume("4000"), "userFillsByTime": fills + spot, "userTwapSliceFillsByTime": twap}
    assert official_volume_gap(data) is None


def test_missing_fills_are_caught_by_official_volume():
    from src.hyperliquid.collector import official_volume_gap

    data = {"portfolio": portfolio_with_volume("4000"), "userFillsByTime": [{"coin": "ETH", "px": "3000", "sz": "1", "time": NOW_MS - 10}]}
    issue = official_volume_gap(data)
    assert issue and "25.00% 적음" in issue  # TWAP 1,000이 빠짐


def test_volume_gap_marks_fills_incomplete():
    responses = FakeSession().responses
    responses["portfolio"] = portfolio_with_volume("999999")
    snap = fetch_raw_snapshot(HyperliquidClient(session=FakeSession(responses)), FAKE_ADDRESS, now_ms=1764547200000)
    fills = next(c for c in snap.coverage if c.name == "userFillsByTime")
    assert not fills.complete and any("공식 30일 거래량" in i for i in fills.issues)


def test_volume_is_still_checked_when_official_history_is_empty():
    # Day 7 QA: 공식 거래량은 있는데 시각 기록이 비어 있으면 예전엔 조용히 건너뛰었다
    from src.hyperliquid.collector import official_volume_gap

    data = {"portfolio": [["perpMonth", {"accountValueHistory": [], "pnlHistory": [], "vlm": "4000"}]],
            "userFillsByTime": [{"coin": "ETH", "px": "3000", "sz": "1", "time": NOW_MS - 10}]}
    assert "25.00% 적음" in official_volume_gap(data)
    data["portfolio"][0][1]["vlm"] = "3000"
    assert official_volume_gap(data) is None


def test_saved_snapshot_reads_back_the_same(fake_session):
    # Day 14: QA 원본(JSON)을 네트워크 없이 다시 읽는다 — 저장했다가 읽어도 같은 스냅숏
    import json
    snap = fetch_raw_snapshot(HyperliquidClient(session=fake_session), FAKE_ADDRESS)
    back = snapshot_from_dict(json.loads(to_json_text(snapshot_to_dict(snap))))
    assert back == snap and back.is_complete == snap.is_complete
