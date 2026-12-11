"""v0.3.2 알파 준비: 여러 사람이 동시에 써도 저장소가 잠기지 않고, 화면끼리 결과가 섞이지 않는지 본다.

알파에서는 서버 한 대에 초대한 몇 명이 동시에 들어온다. 화면(브라우저 탭)마다 저장소 연결을 따로 열고
파일 하나(data/pioneer.db)를 같이 쓴다. 주소와 응답은 전부 가상의 값이고, 진짜 Hyperliquid에 요청하지 않는다.
"""

import sqlite3
import threading
import time
from pathlib import Path

import pytest
import requests
from streamlit.testing.v1 import AppTest

from src.database import storage as storage_module
from src.database.storage import Storage
from src.hyperliquid import collector as collector_module
from src.hyperliquid.client import mask_address
from src.ui_text import OVERVIEW_TITLE, VIEW_RULES
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeResponse, load_fake_responses

APP_PATH = str(Path(__file__).resolve().parent.parent / "app.py")
OTHER_ADDRESS = "0x" + "cd34" * 10  # 두 번째 가상 주소
THIRD_ADDRESS = "0x" + "ef56" * 10  # 세 번째 가상 주소
DAY = 86_400_000


def fake_fills(address_no: int, count: int, start_ms: int = 1_700_000_000_000) -> list[dict]:
    """지갑마다 다른 가상 체결 count건."""
    return [
        {"coin": "ETH", "px": "3000.0", "sz": "0.1", "side": "B", "time": start_ms + i * 1000,
         "tid": address_no * 10_000_000 + i, "oid": i, "fee": "0.1", "closedPnl": "0.0"}
        for i in range(count)
    ]


def hold_write_lock(path, seconds: float, started: threading.Event):
    """다른 연결이 오래 저장하는 상황: 쓰기 잠금을 잡고 seconds초 동안 놓지 않는다."""
    conn = sqlite3.connect(path, isolation_level=None, timeout=10)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO state_snapshots (address, source, fetched_at_ms, payload) VALUES ('x', 'hold', 0, '{}')")
    started.set()
    time.sleep(seconds)
    conn.execute("COMMIT")
    conn.close()


# ── 저장소: 연결 여러 개가 같은 파일을 같이 쓸 때 ─────────────────────


def test_eight_connections_save_and_read_at_once_without_lock_errors(tmp_path):
    """화면 8개가 동시에 수만 건을 저장하고 읽어도 잠김 오류가 없고, 빠지거나 두 번 들어간 기록이 없다."""
    path = tmp_path / "lab.db"
    Storage(path).close()
    shared = fake_fills(99, 2_000)  # 8개 화면이 모두 같은 지갑도 함께 조회
    errors: list[BaseException] = []
    start = threading.Barrier(8)

    def one_screen(no: int):
        try:
            store = Storage(path)  # 지금 앱처럼 화면마다 연결 하나
            start.wait()
            mine = fake_fills(no, 6_000)
            address = f"0x{no:040x}"
            for i in range(0, len(mine), 1_000):
                store.save_records(address, "userFillsByTime", mine[i:i + 1_000], now_ms=1)
                block_start = mine[i]["time"]  # 1,000건 = 1,000초 구간. 구간끼리 맞닿아 하나로 합쳐져야 한다
                store.add_coverage(address, "userFillsByTime", block_start, block_start + 1_000_000 - 1, now_ms=1)
                assert store.count_records(address, "userFillsByTime", 0, 2**62) == i + 1_000
                store.load_records(address, "userFillsByTime", 0, 2**62)
            store.save_records("0x" + "99" * 20, "userFillsByTime", shared, now_ms=1)
            store.save_state(address, "clearinghouseState", {"no": no}, fetched_at_ms=1)
            store.close()
        except BaseException as exc:  # noqa: BLE001 — 어느 화면에서 난 오류든 모아서 본다
            errors.append(exc)

    threads = [threading.Thread(target=one_screen, args=(no,)) for no in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    store = Storage(path)
    assert store.stats() == {"wallets": 9, "records": 8 * 6_000 + 2_000}
    for no in range(8):
        address = f"0x{no:040x}"
        assert store.count_records(address, "userFillsByTime", 0, 2**62) == 6_000
        first = fake_fills(no, 1)[0]["time"]
        assert store.covered_intervals(address, "userFillsByTime") == [(first, first + 6_000_000 - 1)]
        assert store.latest_state(address, "clearinghouseState")[1] == {"no": no}


def test_reads_do_not_wait_while_another_connection_is_saving(tmp_path):
    """다른 화면이 오래 저장하는 동안에도 읽기는 기다리지 않는다(WAL)."""
    path = tmp_path / "lab.db"
    reader = Storage(path)
    reader.save_records(FAKE_ADDRESS, "userFillsByTime", fake_fills(1, 500), now_ms=1)
    started = threading.Event()
    holder = threading.Thread(target=hold_write_lock, args=(path, 1.5, started))
    holder.start()
    started.wait()
    t0 = time.monotonic()
    assert reader.count_records(FAKE_ADDRESS, "userFillsByTime", 0, 2**62) == 500
    assert len(reader.load_records(FAKE_ADDRESS, "userFillsByTime", 0, 2**62)) == 500
    assert reader.covered_intervals(FAKE_ADDRESS, "userFillsByTime") == []
    assert time.monotonic() - t0 < 0.5
    holder.join()


def test_opening_storage_does_not_wait_for_another_save(tmp_path):
    """새 화면이 저장소를 여는 순간 다른 화면이 저장 중이어도 기다리지 않고 바로 열린다(표가 이미 있으면 쓰지 않음)."""
    path = tmp_path / "lab.db"
    Storage(path).close()
    started = threading.Event()
    holder = threading.Thread(target=hold_write_lock, args=(path, 1.5, started))
    holder.start()
    started.wait()
    t0 = time.monotonic()
    store = Storage(path)
    assert store.stats() == {"wallets": 0, "records": 0}
    assert time.monotonic() - t0 < 0.5
    holder.join()


def test_storage_waits_much_longer_than_the_python_default():
    """파이썬 기본 대기 5초는 무거운 지갑 저장(20만 건, 이 맥에서 약 3초)보다 짧을 수 있다 → 30초."""
    assert storage_module.BUSY_TIMEOUT_S >= 30
    store = Storage(":memory:")
    (ms,) = store._conn.execute("PRAGMA busy_timeout").fetchone()
    assert ms == storage_module.BUSY_TIMEOUT_S * 1000


def test_save_waits_out_a_save_longer_than_five_seconds(tmp_path):
    """다른 화면이 5초 넘게 저장해도 이쪽 저장은 실패하지 않고 기다렸다가 들어간다."""
    path = tmp_path / "lab.db"
    store = Storage(path)
    started = threading.Event()
    holder = threading.Thread(target=hold_write_lock, args=(path, 5.5, started))
    holder.start()
    started.wait()
    store.save_state(FAKE_ADDRESS, "clearinghouseState", {"ok": True}, fetched_at_ms=1)
    store.save_records(FAKE_ADDRESS, "userFillsByTime", fake_fills(1, 10), now_ms=1)
    holder.join()
    assert store.latest_state(FAKE_ADDRESS, "clearinghouseState")[1] == {"ok": True}
    assert store.count_records(FAKE_ADDRESS, "userFillsByTime", 0, 2**62) == 10


def test_same_wallet_coverage_from_two_connections_keeps_both_intervals(tmp_path, monkeypatch):
    """두 화면이 같은 지갑의 받은 구간을 거의 같은 순간에 더해도 한쪽 구간이 사라지지 않는다.

    (예전: 두 연결이 같은 구간 목록을 읽고 각자 지우고 다시 써서, 늦게 쓴 쪽이 먼저 쓴 구간을 지웠다.)
    """
    path = tmp_path / "lab.db"
    Storage(path).close()
    both_read = threading.Barrier(2, timeout=1)
    real_merge = storage_module.merge_intervals

    def merge_after_both_read(intervals):
        try:
            both_read.wait()  # 두 연결이 다 읽은 뒤에 쓰게 만든다(고친 뒤에는 한쪽이 기다리므로 시간 초과로 넘어감)
        except threading.BrokenBarrierError:
            pass
        return real_merge(intervals)

    monkeypatch.setattr(storage_module, "merge_intervals", merge_after_both_read)
    errors: list[BaseException] = []

    def add(span):
        try:
            Storage(path).add_coverage(FAKE_ADDRESS, "userFunding", *span, now_ms=1)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=add, args=(span,)) for span in [(0, 99), (500, 599)]]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    monkeypatch.setattr(storage_module, "merge_intervals", real_merge)
    assert errors == []
    assert Storage(path).covered_intervals(FAKE_ADDRESS, "userFunding") == [(0, 99), (500, 599)]


# ── 화면 여러 개: 결과가 섞이지 않는지 ───────────────────────────


def wallet_responses() -> dict[str, dict]:
    """지갑마다 다른 가상 응답. 하루 간격 Perp 자산 이력을 넣어 판정까지 그려지게 한다."""

    def portfolio(values):
        times = [FIXTURE_NOW_MS - (len(values) - i) * DAY for i in range(len(values))]
        body = {"accountValueHistory": [[t, str(v)] for t, v in zip(times, values)],
                "pnlHistory": [[t, str(v - values[0])] for t, v in zip(times, values)], "vlm": "0"}
        return [["month", body], ["perpMonth", body]]

    def fills(base, fee, pnl):
        out = []
        for i, fill in enumerate(base):
            out.append({**fill, "fee": fee, "closedPnl": pnl if i == 1 else "0.0"})
        return out

    a = load_fake_responses()
    a["portfolio"] = portfolio((10000, 10500, 11100, 10400, 10450))  # 3일째 +11% → 목표 도달 쪽
    b = load_fake_responses()
    b["portfolio"] = portfolio((10000, 9400, 8900, 9100, 9000))  # 계속 잃음 → 다른 판정
    b["userFillsByTime"] = fills(b["userFillsByTime"], "2.5", "-120.0")
    b["clearinghouseState"] = {**b["clearinghouseState"],
                               "marginSummary": {**b["clearinghouseState"]["marginSummary"], "accountValue": "9000.0"}}
    c = load_fake_responses()
    c["portfolio"] = portfolio((20000, 20100, 20300, 20250, 20400))
    c["userFillsByTime"] = fills(c["userFillsByTime"], "0.2", "35.0")
    return {FAKE_ADDRESS: a, OTHER_ADDRESS: b, THIRD_ADDRESS: c}


@pytest.fixture
def per_wallet_network(monkeypatch, tmp_path):
    """요청의 user 주소에 맞는 가상 응답을 돌려준다. 저장소는 임시 파일 하나를 모든 화면이 같이 쓴다."""
    responses = wallet_responses()
    calls: list[dict] = []
    lock = threading.Lock()
    monkeypatch.delenv("PIONEER_DB_PATH", raising=False)
    monkeypatch.setattr(storage_module, "DEFAULT_DB_PATH", tmp_path / "shared.db")
    monkeypatch.setattr(collector_module, "_now_ms", lambda: FIXTURE_NOW_MS)

    def fake_post(self, url, json=None, timeout=None, headers=None, **kwargs):
        with lock:
            calls.append(json)
        time.sleep(0.002)  # 화면끼리 요청이 엇갈리게
        return FakeResponse(200, responses[json["user"]][json["type"]])

    monkeypatch.setattr(requests.Session, "post", fake_post)
    return calls


def screen() -> AppTest:
    return AppTest.from_file(APP_PATH, default_timeout=60).run()


def submit(at: AppTest, address: str) -> AppTest:
    at.text_input[0].input(address)
    at.button[0].click().run()
    return at


def result_of(at: AppTest) -> dict:
    """화면에서 지갑마다 달라야 하는 것: 주소(줄인 것), 숫자, 한눈에 보기의 판정 줄."""
    assert not at.exception, at.exception
    return {
        "address": [s.value for s in at.subheader if "..." in s.value],
        "metrics": {m.label: m.value for m in at.metric},
        "overview": next(m.value for m in at.markdown if m.value.startswith(OVERVIEW_TITLE)),
    }


def baselines(addresses, monkeypatch, tmp_path) -> dict[str, dict]:
    """지갑마다 혼자(빈 저장소에서) 분석한 결과."""
    out = {}
    for i, address in enumerate(addresses):
        monkeypatch.setattr(storage_module, "DEFAULT_DB_PATH", tmp_path / f"alone{i}.db")
        out[address] = result_of(submit(screen(), address))
    monkeypatch.setattr(storage_module, "DEFAULT_DB_PATH", tmp_path / "shared.db")
    return out


def run_at_once(jobs):
    """화면 여러 개를 실제로 동시에 돌린다(스레드마다 화면 하나)."""
    errors: list[BaseException] = []

    def wrap(job):
        try:
            job()
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    threads = [threading.Thread(target=wrap, args=(job,)) for job in jobs]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []


def test_three_screens_analysing_different_wallets_at_once_keep_their_own_results(per_wallet_network, monkeypatch, tmp_path):
    addresses = [FAKE_ADDRESS, OTHER_ADDRESS, THIRD_ADDRESS]
    alone = baselines(addresses, monkeypatch, tmp_path)
    # 가상 응답이 지갑마다 정말 다른지(다르지 않으면 섞여도 알 수 없음)
    assert len({a["metrics"]["30일 순손익 (선물)"] for a in alone.values()}) == 3
    assert len({a["overview"] for a in alone.values()}) == 3

    screens = {address: screen() for address in addresses}
    run_at_once([lambda a=a: submit(screens[a], a) for a in addresses])
    for address, at in screens.items():
        got = result_of(at)
        assert got == alone[address]
        assert got["address"] and all(mask_address(address) in s for s in got["address"])


def test_reanalysing_in_one_screen_leaves_the_other_screens_as_they_were(per_wallet_network, monkeypatch, tmp_path):
    alone = baselines([FAKE_ADDRESS, OTHER_ADDRESS], monkeypatch, tmp_path)
    first, second = submit(screen(), FAKE_ADDRESS), submit(screen(), OTHER_ADDRESS)

    # 첫 화면에서 기간을 바꿔 다시 분석하고 다른 구역으로 옮겨도, 둘째 화면은 자기 지갑 그대로
    first.segmented_control(key="lookback_days").set_value(90)
    first.button[0].click().run()
    first.segmented_control(key="result_view").set_value(VIEW_RULES).run()
    assert not first.exception
    second.run()  # 둘째 화면을 다시 그려도
    assert result_of(second) == alone[OTHER_ADDRESS]

    # 첫 화면이 둘째 화면의 지갑을 분석해도 둘째 화면 결과는 그대로, 첫 화면은 새 지갑 결과
    first.text_input[0].input(OTHER_ADDRESS)
    first.segmented_control(key="lookback_days").set_value(30)
    first.button[0].click().run()
    first.segmented_control(key="result_view").set_value("성과").run()
    assert result_of(first) == alone[OTHER_ADDRESS]
    assert result_of(second) == alone[OTHER_ADDRESS]
    submit(second, FAKE_ADDRESS)
    assert result_of(second) == alone[FAKE_ADDRESS]
    assert result_of(first)["address"] == alone[OTHER_ADDRESS]["address"]


def test_same_wallet_from_two_screens_at_once_gives_the_same_result_and_saves_once(per_wallet_network, monkeypatch, tmp_path):
    alone = baselines([FAKE_ADDRESS], monkeypatch, tmp_path)
    solo = Storage(tmp_path / "alone0.db").stats()

    screens = [screen(), screen()]
    run_at_once([lambda at=at: submit(at, FAKE_ADDRESS) for at in screens])
    for at in screens:
        assert result_of(at) == alone[FAKE_ADDRESS]
    shared = Storage(tmp_path / "shared.db")
    assert shared.stats() == solo  # 기록이 두 배가 되지 않음
    for source in ("userFillsByTime", "userFunding", "userNonFundingLedgerUpdates"):
        assert shared.covered_intervals(FAKE_ADDRESS, source) == Storage(tmp_path / "alone0.db").covered_intervals(
            FAKE_ADDRESS, source)
