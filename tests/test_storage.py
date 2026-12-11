"""SQLite 저장소와 '빈 구간만 받기' 테스트. 가상 데이터만 쓴다."""

import json

import pytest

from src.database.storage import Storage, merge_intervals, missing_intervals
from src.hyperliquid.client import HyperliquidClient
from src.hyperliquid.collector import DAY_MS, MAX_PAGES, SETTLE_MS, sync_wallet
from tests.conftest import FAKE_ADDRESS, load_fake_responses

NOW = 1764547200000
HOUR = 60 * 60 * 1000
LIMITS = {"userFillsByTime": 2000, "userTwapSliceFillsByTime": 2000, "userFunding": 500, "userNonFundingLedgerUpdates": 500}


class RangeSession:
    """공식 API처럼 startTime~endTime 구간을 오래된 순으로 한도만큼 돌려주는 가짜 세션."""

    def __init__(self, records=None, fail_after=None):
        fixed = load_fake_responses()
        # 이 파일은 이어받기·구간 확정만 본다. 공식 거래량 대조는 test_collector.py에서 따로 본다.
        portfolio = [[k, {kk: vv for kk, vv in v.items() if kk != "vlm"}] for k, v in fixed["portfolio"]]
        self.state = {"clearinghouseState": fixed["clearinghouseState"], "portfolio": portfolio,
                      "delegatorSummary": fixed["delegatorSummary"], "delegatorHistory": fixed["delegatorHistory"]}
        self.records = {name: [] for name in LIMITS}
        for name, items in (records or {}).items():
            self.records[name] = sorted(items, key=lambda r: r["time"])
        self.calls = []
        self.fail_after = fail_after  # (데이터 이름, n번째 호출부터 500 오류)

    def post(self, url, json=None, timeout=None, headers=None):
        from tests.conftest import FakeResponse

        self.calls.append(json)
        kind = json["type"]
        if kind in self.state:
            return FakeResponse(200, self.state[kind])
        if self.fail_after and kind == self.fail_after[0]:
            n = sum(1 for c in self.calls if c["type"] == kind)
            if n >= self.fail_after[1]:
                return FakeResponse(500, text="boom")
        start, end = json["startTime"], json.get("endTime", 10**15)
        items = [r for r in self.records[kind] if start <= r["time"] <= end][: LIMITS[kind]]
        if kind == "userTwapSliceFillsByTime":  # 실제 응답처럼 {"fill": ..., "twapId": ...}로 감싼다
            items = [{"fill": r, "twapId": r.get("twapId")} for r in items]
        return FakeResponse(200, items)

    def ranged_calls(self, kind):
        return [c for c in self.calls if c["type"] == kind]


def fills_every_hour(start, end):
    return [{"tid": t, "oid": t, "coin": "ETH", "time": t, "sz": "1.0"} for t in range(start, end + 1, HOUR)]


# ── 구간 계산 ────────────────────────────────────────────


def test_merge_intervals():
    assert merge_intervals([(5, 9), (0, 3), (4, 4), (20, 30), (25, 26)]) == [(0, 9), (20, 30)]


def test_missing_intervals():
    assert missing_intervals(0, 100, []) == [(0, 100)]
    assert missing_intervals(0, 100, [(10, 20), (50, 60)]) == [(0, 9), (21, 49), (61, 100)]
    assert missing_intervals(0, 100, [(-50, 200)]) == []
    assert missing_intervals(0, 100, [(0, 40)]) == [(41, 100)]


# ── 저장소 ──────────────────────────────────────────────


def test_records_are_saved_once_and_round_trip_exactly():
    store = Storage(":memory:")
    items = load_fake_responses()["userFillsByTime"]
    assert store.save_records(FAKE_ADDRESS, "userFillsByTime", items, NOW) == 2
    assert store.save_records(FAKE_ADDRESS, "userFillsByTime", items, NOW) == 0  # 같은 기록은 다시 안 들어감
    loaded = store.load_records(FAKE_ADDRESS, "userFillsByTime", 0, NOW)
    assert loaded == items  # 값·형식이 그대로


def test_load_filters_by_time_and_sorts():
    store = Storage(":memory:")
    store.save_records(FAKE_ADDRESS, "userFunding", [{"time": 30}, {"time": 10}, {"time": 20}], NOW)
    assert [r["time"] for r in store.load_records(FAKE_ADDRESS, "userFunding", 15, 30)] == [20, 30]


def test_coverage_is_merged():
    store = Storage(":memory:")
    store.add_coverage(FAKE_ADDRESS, "userFunding", 0, 10, NOW)
    store.add_coverage(FAKE_ADDRESS, "userFunding", 11, 20, NOW)
    store.add_coverage(FAKE_ADDRESS, "userFunding", 50, 60, NOW)
    assert store.covered_intervals(FAKE_ADDRESS, "userFunding") == [(0, 20), (50, 60)]


def test_data_survives_reopening_the_file(tmp_path):
    path = tmp_path / "lab.db"
    store = Storage(path)
    store.save_records(FAKE_ADDRESS, "userFunding", [{"time": 1}], NOW)
    store.add_coverage(FAKE_ADDRESS, "userFunding", 0, 5, NOW)
    store.save_state(FAKE_ADDRESS, "portfolio", [["day", {}]], NOW)
    store.close()

    reopened = Storage(path)
    assert reopened.count_records(FAKE_ADDRESS, "userFunding", 0, 10) == 1
    assert reopened.covered_intervals(FAKE_ADDRESS, "userFunding") == [(0, 5)]
    assert reopened.latest_state(FAKE_ADDRESS, "portfolio") == (NOW, [["day", {}]])
    assert reopened.stats() == {"wallets": 1, "records": 1}


# ── 빈 구간만 받기 ───────────────────────────────────────


def test_second_sync_only_fetches_the_new_part():
    start = NOW - 30 * DAY_MS
    session = RangeSession({"userFillsByTime": fills_every_hour(start, NOW + 2 * HOUR)})
    store = Storage(":memory:")
    client = HyperliquidClient(session=session)

    first = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    fills = next(c for c in first.coverage if c.name == "userFillsByTime")
    assert fills.complete and fills.reused == 0 and fills.new_records == fills.count == 721
    assert store.covered_intervals(FAKE_ADDRESS, "userFillsByTime") == [(start, NOW - SETTLE_MS)]

    later = NOW + 2 * HOUR
    session.calls.clear()
    second = sync_wallet(client, store, FAKE_ADDRESS, now_ms=later)
    calls = session.ranged_calls("userFillsByTime")
    assert len(calls) == 1
    assert calls[0]["startTime"] == NOW - SETTLE_MS + 1  # 저장된 구간 바로 다음부터
    assert calls[0]["endTime"] == later
    fills2 = next(c for c in second.coverage if c.name == "userFillsByTime")
    assert fills2.new_records == 2  # 새로 생긴 두 시간 치
    assert fills2.complete
    assert [r["time"] for r in second.data["userFillsByTime"]][-1] == later


def test_refresh_refetches_whole_window_without_losing_records():
    session = RangeSession({"userFunding": [{"delta": {"type": "funding"}, "time": NOW - HOUR}]})
    store = Storage(":memory:")
    client = HyperliquidClient(session=session)
    sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    session.calls.clear()
    snap = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW, refresh=True)
    assert session.ranged_calls("userFunding")[0]["startTime"] == NOW - 30 * DAY_MS
    funding = next(c for c in snap.coverage if c.name == "userFunding")
    assert funding.count == 1 and funding.new_records == 0


def test_failed_run_only_saves_the_part_it_really_got():
    start = NOW - 30 * DAY_MS
    records = fills_every_hour(start, NOW)  # 721건 → 한도 500이면 2쪽
    session = RangeSession({"userFunding": [dict(r, delta={"type": "funding"}) for r in records]},
                           fail_after=("userFunding", 2))
    store = Storage(":memory:")
    snap = sync_wallet(HyperliquidClient(session=session), store, FAKE_ADDRESS, now_ms=NOW)

    funding = next(c for c in snap.coverage if c.name == "userFunding")
    assert not funding.complete and "userFunding" in snap.errors
    assert funding.count == 500
    last_saved = records[499]["time"]
    assert store.covered_intervals(FAKE_ADDRESS, "userFunding") == [(start, last_saved - 1)]

    # 다음 실행은 확정된 구간 바로 뒤부터 다시 받아 빈틈을 메운다
    session.fail_after = None
    session.calls.clear()
    snap2 = sync_wallet(HyperliquidClient(session=session), store, FAKE_ADDRESS, now_ms=NOW)
    assert session.ranged_calls("userFunding")[0]["startTime"] == last_saved
    funding2 = next(c for c in snap2.coverage if c.name == "userFunding")
    assert funding2.complete and funding2.count == 721


def test_many_fills_are_covered_without_a_fixed_10k_assumption():
    # 실측: 문서의 '최근 1만 건' 한도와 달리 더 오래된 체결도 온전히 받아졌다 → 1만 건을 넘어도 구간을 확정한다
    many = [{"tid": i, "oid": i, "time": NOW - i * 60_000} for i in range(12_000)]
    session = RangeSession({"userFillsByTime": many})
    store = Storage(":memory:")
    snap = sync_wallet(HyperliquidClient(session=session), store, FAKE_ADDRESS, now_ms=NOW)
    fills = next(c for c in snap.coverage if c.name == "userFillsByTime")
    assert fills.count == 12_000 and fills.complete
    assert store.covered_intervals(FAKE_ADDRESS, "userFillsByTime") == [(NOW - 30 * DAY_MS, NOW - SETTLE_MS)]


def test_first_sync_of_a_heavy_wallet_keeps_the_most_recent_fills(monkeypatch):
    # Day 15: 요청 상한에 닿으면 빠지는 쪽이 최근이 아니라 오래된 쪽이어야 한다(전에는 W05에서 최근 13일이 빠짐)
    monkeypatch.setitem(MAX_PAGES, "userFillsByTime", 6)  # 6쪽 분량 + 첫 확인 요청 → 다 못 받는다
    many = [{"tid": i, "oid": i, "time": NOW - i * 60_000} for i in range(12_000)]  # 1분마다 1건
    session = RangeSession({"userFillsByTime": many})
    store = Storage(":memory:")
    client = HyperliquidClient(session=session)

    snap = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    fills = next(c for c in snap.coverage if c.name == "userFillsByTime")
    assert not fills.complete
    assert fills.last_ms == NOW  # 가장 최근 체결은 받았다
    newest = sorted(r["time"] for r in many)[-4_000:]
    assert set(newest) <= {r["time"] for r in snap.data["userFillsByTime"]}  # 최근 4,000건은 빠짐없이
    assert any("상한" in issue for issue in fills.issues)
    assert any(issue.startswith("받지 못한 구간") for issue in fills.issues)

    # 다시 분석하면 빈 곳만 이어받아 다 채운다
    monkeypatch.setitem(MAX_PAGES, "userFillsByTime", 40)
    snap2 = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    fills2 = next(c for c in snap2.coverage if c.name == "userFillsByTime")
    assert fills2.complete and fills2.count == 12_000


def test_snapshot_json_is_identical_from_cache(tmp_path):
    """두 번째 조회가 저장소에서 읽어 와도 화면·내려받기에 쓰는 데이터는 같아야 한다."""
    session = RangeSession({"userFillsByTime": load_fake_responses()["userFillsByTime"]})
    store = Storage(tmp_path / "lab.db")
    client = HyperliquidClient(session=session)
    a = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    b = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    assert json.dumps(a.data["userFillsByTime"], sort_keys=True) == json.dumps(b.data["userFillsByTime"], sort_keys=True)


def test_volume_check_covers_the_hours_before_the_window():
    # Day 7 QA(W02): 공식 30일 거래량 구간이 우리 30일 구간보다 몇 시간 일찍 시작한다.
    # 그 몇 시간치 체결을 안 받으면 "빠진 체결이 있음"으로 잘못 경고했다.
    start = NOW - 30 * DAY_MS
    official_from = start - 5 * HOUR
    early = {"coin": "ETH", "side": "B", "px": "100", "sz": "10", "time": start - 2 * HOUR, "tid": 1, "oid": 1}  # 구간 밖, 공식 구간 안
    inside = {"coin": "ETH", "side": "A", "px": "100", "sz": "30", "time": start + HOUR, "tid": 2, "oid": 2}
    session = RangeSession({"userFillsByTime": [early, inside]})
    month = {"accountValueHistory": [[official_from, "0"], [NOW, "0"]], "pnlHistory": [[official_from, "0"], [NOW, "0"]], "vlm": "4000"}
    session.state["portfolio"] = [["perpMonth", month]]
    store = Storage(":memory:")
    snap = sync_wallet(HyperliquidClient(session=session), store, FAKE_ADDRESS, now_ms=NOW)
    fills = next(c for c in snap.coverage if c.name == "userFillsByTime")
    assert fills.complete, fills.issues  # 공식 4,000 = 앞쪽 1,000 + 구간 안 3,000
    assert [f["tid"] for f in snap.data["userFillsByTime"]] == [2]  # 분석에는 30일 구간만
    first_request = next(c for c in session.calls if c["type"] == "userFillsByTime")
    assert first_request["startTime"] == official_from

    # 앞쪽 체결을 정말 못 받으면(서버에 없음) 여전히 잡아낸다
    session2 = RangeSession({"userFillsByTime": [inside]})
    session2.state["portfolio"] = [["perpMonth", month]]
    snap2 = sync_wallet(HyperliquidClient(session=session2), Storage(":memory:"), FAKE_ADDRESS, now_ms=NOW)
    fills2 = next(c for c in snap2.coverage if c.name == "userFillsByTime")
    assert not fills2.complete and any("25.00% 적음" in i for i in fills2.issues)


# ── Day 17: 다시 받기·도중 새 체결·중간에 멈춤·같은 tid ─────────────


def _fills(snap):
    return next(c for c in snap.coverage if c.name == "userFillsByTime")


def test_same_data_fetched_twice_gives_the_same_result():
    # 종료 시각과 원본 응답을 고정하면, 처음부터 다시 받아도(refresh) 건수·손익·거래량이 그대로다
    from src.analytics.pnl import summarize

    start = NOW - 30 * DAY_MS
    fills = [dict(r, side="B" if i % 2 else "A", px="100.0", closedPnl=str(i % 7 - 3), fee="0.1", dir="Open Long",
                  startPosition="0.0", hash="0x" + "0" * 64, crossed=True)
             for i, r in enumerate(fills_every_hour(start, NOW))]
    session = RangeSession({"userFillsByTime": fills})
    store = Storage(":memory:")
    client = HyperliquidClient(session=session)
    first = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    again = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW, refresh=True)
    assert again.data["userFillsByTime"] == first.data["userFillsByTime"]
    a = summarize(first.data["userFillsByTime"], [], first.start_ms, first.end_ms)
    b = summarize(again.data["userFillsByTime"], [], again.start_ms, again.end_ms)
    assert (a.fills, a.closed_pnl_by_market, a.volume_by_market) == (b.fills, b.closed_pnl_by_market, b.volume_by_market)
    assert a.fills == 721 and a.volume_by_market
    assert _fills(again).new_records == 0


class LateFillSession(RangeSession):
    """endTime을 무시하고, 조회를 시작한 뒤에 생긴 체결까지 돌려주는 서버(도중에 새 체결이 생긴 경우)."""

    def post(self, url, json=None, timeout=None, headers=None):
        if json and "endTime" in json:
            json = {k: v for k, v in json.items() if k != "endTime"}
        return super().post(url, json=json, timeout=timeout, headers=headers)


def test_fills_after_the_query_time_are_not_mixed_in():
    start = NOW - 30 * DAY_MS
    late = [{"tid": 9_000 + i, "oid": 9_000 + i, "coin": "ETH", "time": NOW + (i + 1) * 60_000, "sz": "1.0"} for i in range(3)]
    session = LateFillSession({"userFillsByTime": fills_every_hour(start, NOW) + late})
    snap = sync_wallet(HyperliquidClient(session=session), Storage(":memory:"), FAKE_ADDRESS, now_ms=NOW)
    assert max(r["time"] for r in snap.data["userFillsByTime"]) == NOW
    assert _fills(snap).count == 721


def test_stop_between_saving_records_and_coverage_is_recovered(monkeypatch):
    # 기록은 저장했는데 '받음' 구간을 적기 전에 멈춘 경우: 빠진 것을 받은 것으로 착각하지 않고,
    # 다음 조회가 다시 받아 처음부터 깨끗이 받은 것과 같아진다(기록 → 구간 순서라 반대 경우는 생기지 않는다)
    start = NOW - 30 * DAY_MS
    records = {"userFillsByTime": fills_every_hour(start, NOW)}
    store = Storage(":memory:")
    real_add = Storage.add_coverage

    def stop_once(self, address, source, a, b, now_ms):
        if source == "userFillsByTime":
            raise RuntimeError("갑자기 멈춤")
        return real_add(self, address, source, a, b, now_ms)

    monkeypatch.setattr(Storage, "add_coverage", stop_once)
    with pytest.raises(RuntimeError):
        sync_wallet(HyperliquidClient(session=RangeSession(records)), store, FAKE_ADDRESS, now_ms=NOW)
    assert store.covered_intervals(FAKE_ADDRESS, "userFillsByTime") == []  # '받음'으로 적힌 곳 없음
    monkeypatch.setattr(Storage, "add_coverage", real_add)

    after = sync_wallet(HyperliquidClient(session=RangeSession(records)), store, FAKE_ADDRESS, now_ms=NOW)
    clean = sync_wallet(HyperliquidClient(session=RangeSession(records)), Storage(":memory:"), FAKE_ADDRESS, now_ms=NOW)
    assert after.data["userFillsByTime"] == clean.data["userFillsByTime"]
    assert store.covered_intervals(FAKE_ADDRESS, "userFillsByTime") == [(start, NOW - SETTLE_MS)]
    assert _fills(after).complete


def test_fills_sharing_a_tid_across_coins_are_all_kept():
    # Day 15 실측: 코인·주문·가격이 다른 체결 3건이 같은 tid를 쓴다 → 셋 다 남고, 다시 받아도 늘지 않는다
    same = [{"tid": 77, "oid": 100 + i, "coin": c, "px": p, "sz": "1.0", "time": NOW - DAY_MS}
            for i, (c, p) in enumerate((("@1", "3.8598"), ("@2", "0.30061"), ("@3", "12.5")))]
    session = RangeSession({"userFillsByTime": same})
    store = Storage(":memory:")
    client = HyperliquidClient(session=session)
    snap = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW)
    assert len(snap.data["userFillsByTime"]) == 3
    again = sync_wallet(client, store, FAKE_ADDRESS, now_ms=NOW, refresh=True)
    assert len(again.data["userFillsByTime"]) == 3


def test_stop_while_saving_records_leaves_nothing_marked_as_received(monkeypatch):
    # 저장 순서(기록 → 구간)가 뒤바뀌면 이 테스트가 잡는다: 기록을 못 저장했는데 '받음'이 남으면 안 된다
    records = {"userFillsByTime": fills_every_hour(NOW - 30 * DAY_MS, NOW)}
    store = Storage(":memory:")

    def boom(self, *args, **kwargs):
        raise RuntimeError("저장 중 멈춤")

    monkeypatch.setattr(Storage, "save_records", boom)
    with pytest.raises(RuntimeError):
        sync_wallet(HyperliquidClient(session=RangeSession(records)), store, FAKE_ADDRESS, now_ms=NOW)
    assert store.covered_intervals(FAKE_ADDRESS, "userFillsByTime") == []
