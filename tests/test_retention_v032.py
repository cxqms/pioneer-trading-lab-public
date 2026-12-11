"""v0.3.2 알파 준비: 조회한 지갑 기록은 마지막 조회 뒤 14일 동안만 보관한다.

- 지갑마다 마지막 조회 시각을 남기고, 14일이 지나면 그 지갑의 원본(records)·받은 구간(coverage)·상태(state_snapshots)를 지운다.
- 지우는 때: 앱이 켜질 때와 하루 한 번. 요청을 받으면 스크립트로 바로 지운다(주소는 입력으로만, 출력엔 가린 주소만).
- 서버 로그에 지갑 전체 주소가 남지 않는다. 예전(스키마 1) 저장소 파일도 그대로 열린다.
주소와 응답은 전부 가상의 값이다.
"""

import io
import logging
import sqlite3
import threading
from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from scripts import forget_wallet
from src.database import retention
from src.database.storage import SCHEMA_VERSION, Storage
from src.hyperliquid import collector as collector_module
from src.hyperliquid.client import HyperliquidClient, mask_address, mask_addresses
from src.hyperliquid.collector import snapshot_to_dict, sync_wallet
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeSession

APP_PATH = str(Path(__file__).resolve().parent.parent / "app.py")
DAY = 86_400_000
NOW = FIXTURE_NOW_MS
A, B, C = ("0x" + h * 10 for h in ("a1b2", "c3d4", "e5f6"))  # 가상 주소

# v0.3.1까지의 저장소 모양(스키마 1). 예전 파일이 새 버전에서 열리는지 보려고 그대로 둔다.
V1_SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE records (address TEXT NOT NULL, source TEXT NOT NULL, record_key TEXT NOT NULL, time_ms INTEGER NOT NULL,
    payload TEXT NOT NULL, first_seen_ms INTEGER NOT NULL, PRIMARY KEY (address, source, record_key));
CREATE INDEX idx_records_time ON records (address, source, time_ms);
CREATE TABLE coverage (address TEXT NOT NULL, source TEXT NOT NULL, from_ms INTEGER NOT NULL, to_ms INTEGER NOT NULL,
    recorded_at_ms INTEGER NOT NULL);
CREATE INDEX idx_coverage ON coverage (address, source);
CREATE TABLE state_snapshots (address TEXT NOT NULL, source TEXT NOT NULL, fetched_at_ms INTEGER NOT NULL, payload TEXT NOT NULL);
CREATE INDEX idx_state ON state_snapshots (address, source, fetched_at_ms);
INSERT INTO meta (key, value) VALUES ('schema_version', '1');
"""


def fill(no: int, time_ms: int) -> dict:
    return {"coin": "ETH", "px": "3000.0", "sz": "0.1", "side": "B", "time": time_ms, "tid": no, "fee": "0.1"}


def put_wallet(store: Storage, address: str, viewed_ms: int, fills: int = 3):
    """조회 한 번이 남기는 것: 조회 시각, 원본, 받은 구간, 상태."""
    store.touch_wallet(address, viewed_ms)
    store.save_records(address, "userFillsByTime", [fill(i, viewed_ms - i * 1000) for i in range(fills)], viewed_ms)
    store.add_coverage(address, "userFillsByTime", viewed_ms - DAY, viewed_ms, viewed_ms)
    store.save_state(address, "clearinghouseState", {"v": 1}, viewed_ms)


def data_of(snap) -> dict:
    """스냅숏의 데이터만. 저장된 기록을 다시 썼는지(reused)·새로 받았는지(new_records)·요청 수 같은 받기 과정 숫자는 뺀다."""
    out = snapshot_to_dict(snap)
    for c in out["meta"]["coverage"]:
        for key in ("reused", "new_records", "pages"):
            c.pop(key, None)
    return out


def rows_of(store: Storage, address: str) -> dict[str, int]:
    out = {}
    for table in ("records", "coverage", "state_snapshots", "wallets"):
        (out[table],) = store._conn.execute(f"SELECT COUNT(*) FROM {table} WHERE address=?", (address,)).fetchone()
    return out


# ── 보관 기간 ────────────────────────────────────────────


def test_retention_is_14_days():
    assert retention.RETENTION_DAYS == 14
    assert retention.RETENTION_MS == 14 * DAY


def test_only_wallets_not_viewed_for_more_than_14_days_are_deleted(tmp_path):
    store = Storage(tmp_path / "lab.db")
    put_wallet(store, A, NOW - 15 * DAY)  # 15일 전 → 지움
    put_wallet(store, B, NOW - 13 * DAY)  # 13일 전 → 남김
    put_wallet(store, C, NOW - 14 * DAY)  # 딱 14일 → 아직 남김('지나면' 지움)

    result = store.purge_expired(NOW, retention.RETENTION_MS)

    assert result.wallets == 1
    assert result.rows == 3 + 1 + 1 + 1  # 원본 3 · 구간 1 · 상태 1 · 조회 시각 1
    assert rows_of(store, A) == {"records": 0, "coverage": 0, "state_snapshots": 0, "wallets": 0}
    for kept in (B, C):
        assert rows_of(store, kept) == {"records": 3, "coverage": 1, "state_snapshots": 1, "wallets": 1}
    assert store.purge_expired(NOW, retention.RETENTION_MS).wallets == 0  # 두 번 지워도 그대로


def test_viewing_again_restarts_the_14_days_and_never_moves_back(tmp_path):
    store = Storage(tmp_path / "lab.db")
    put_wallet(store, A, NOW - 20 * DAY)
    store.touch_wallet(A, NOW - DAY)  # 어제 다시 조회
    store.touch_wallet(A, NOW - 30 * DAY)  # 늦게 도착한 옛 시각이 덮어쓰지 않음
    assert store.last_viewed(A) == NOW - DAY
    assert store.purge_expired(NOW, retention.RETENTION_MS).wallets == 0
    assert rows_of(store, A)["records"] == 3
    assert store.last_viewed(B) is None


def test_records_without_a_view_time_are_deleted_too(tmp_path):
    """조회 시각 없이 남은 기록(있으면 안 되는 것)은 언제 봤는지 모르니 남겨 두지 않는다."""
    store = Storage(tmp_path / "lab.db")
    store.save_records(A, "userFunding", [fill(1, NOW)], NOW)
    store.save_state(A, "portfolio", [], NOW)
    put_wallet(store, B, NOW)
    assert store.purge_expired(NOW, retention.RETENTION_MS).wallets == 1
    assert rows_of(store, A) == {"records": 0, "coverage": 0, "state_snapshots": 0, "wallets": 0}
    assert rows_of(store, B)["records"] == 3


def test_a_query_records_the_view_time(tmp_path):
    store = Storage(tmp_path / "lab.db")
    sync_wallet(HyperliquidClient(session=FakeSession()), store, FAKE_ADDRESS, now_ms=NOW)
    assert store.last_viewed(FAKE_ADDRESS) == NOW
    sync_wallet(HyperliquidClient(session=FakeSession()), store, FAKE_ADDRESS.upper().replace("0X", "0x"), now_ms=NOW + DAY)
    assert store.last_viewed(FAKE_ADDRESS) == NOW + DAY  # 대소문자가 달라도 같은 지갑


def test_after_deletion_the_next_query_fetches_everything_again(tmp_path):
    store = Storage(tmp_path / "lab.db")
    sync_wallet(HyperliquidClient(session=FakeSession()), store, FAKE_ADDRESS, now_ms=NOW)
    later = NOW + 15 * DAY
    assert store.purge_expired(later, retention.RETENTION_MS).wallets == 1

    again, fresh = FakeSession(), FakeSession()
    snap = sync_wallet(HyperliquidClient(session=again), store, FAKE_ADDRESS, now_ms=later)
    expected = sync_wallet(HyperliquidClient(session=fresh), Storage(":memory:"), FAKE_ADDRESS, now_ms=later)
    assert again.calls == fresh.calls  # 처음 조회와 똑같이 처음부터 받음
    assert snapshot_to_dict(snap) == snapshot_to_dict(expected)


def test_deleting_while_others_query_breaks_nothing(tmp_path):
    """지우는 중에 다른 사람이 조회해도(지울 지갑을 바로 그때 다시 조회해도) 오류 없이 빠짐없는 결과가 나온다."""
    later = NOW + 20 * DAY
    for round_no in range(8):
        path = tmp_path / f"lab{round_no}.db"
        store = Storage(path)
        sync_wallet(HyperliquidClient(session=FakeSession()), store, FAKE_ADDRESS, now_ms=NOW)  # 20일 전 조회 → 지울 대상
        put_wallet(store, A, NOW, fills=20_000)  # 무거운 옛 지갑(지울 대상)
        start = threading.Barrier(3)
        errors: list[BaseException] = []
        snaps = {}

        def run(name, job):
            try:
                start.wait()
                snaps[name] = job()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        jobs = {
            "purge": lambda: Storage(path).purge_expired(later, retention.RETENTION_MS),
            "same": lambda: sync_wallet(HyperliquidClient(session=FakeSession()), Storage(path), FAKE_ADDRESS, now_ms=later),
            "other": lambda: sync_wallet(HyperliquidClient(session=FakeSession()), Storage(path), B, now_ms=later),
        }
        threads = [threading.Thread(target=run, args=item) for item in jobs.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        # 지우기가 먼저면 처음부터 받고, 조회 시각이 먼저 적혔으면 지우지 않고 저장된 기록을 쓴다. 어느 쪽이든 데이터는 같다
        fresh = data_of(sync_wallet(HyperliquidClient(session=FakeSession()), Storage(":memory:"), FAKE_ADDRESS, now_ms=later))
        assert data_of(snaps["same"]) == fresh
        assert snaps["purge"].wallets in (1, 2)
        # 그 뒤 다시 조회해도 받은 구간과 기록이 맞아서 같은 결과(구간만 남고 기록이 빠진 일이 없음)
        assert data_of(sync_wallet(HyperliquidClient(session=FakeSession()), Storage(path), FAKE_ADDRESS, now_ms=later)) == fresh
        assert rows_of(Storage(path), A)["records"] == 0
        assert Storage(path).last_viewed(B) == later


# ── 예전 저장소 파일 ─────────────────────────────────────────


def test_schema_version_is_2():
    assert SCHEMA_VERSION == 2


def test_old_v1_database_opens_with_everything_kept_and_gets_view_times(tmp_path):
    path = tmp_path / "old.db"
    conn = sqlite3.connect(path)
    conn.executescript(V1_SCHEMA)
    conn.executemany("INSERT INTO records VALUES (?, 'userFillsByTime', ?, ?, '{}', ?)",
                     [(A, "k1", 1, NOW - 20 * DAY), (A, "k2", 2, NOW - 16 * DAY), (B, "k3", 3, NOW - 2 * DAY)])
    conn.execute("INSERT INTO coverage VALUES (?, 'userFillsByTime', 0, 10, ?)", (A, NOW - 16 * DAY))
    conn.execute("INSERT INTO state_snapshots VALUES (?, 'portfolio', ?, '[]')", (B, NOW - DAY))
    conn.commit()
    conn.close()

    store = Storage(path)
    (version,) = store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert version == "2"
    assert store.stats() == {"wallets": 2, "records": 3}
    assert store.covered_intervals(A, "userFillsByTime") == [(0, 10)]
    # 마지막 조회 시각은 그 지갑을 마지막으로 받은 시각(저장·구간·상태 중 가장 늦은 것)으로 채운다
    assert store.last_viewed(A) == NOW - 16 * DAY
    assert store.last_viewed(B) == NOW - DAY
    assert store.purge_expired(NOW, retention.RETENTION_MS).wallets == 1
    assert store.stats() == {"wallets": 1, "records": 1}
    store.close()
    assert Storage(path).last_viewed(B) == NOW - DAY  # 다시 열어도 그대로(두 번 바꾸지 않음)


def test_new_database_starts_at_schema_2(tmp_path):
    store = Storage(tmp_path / "new.db")
    (version,) = store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
    assert version == "2"
    assert rows_of(store, A)["wallets"] == 0


# ── 앱이 켜질 때 · 하루 한 번 ──────────────────────────────────


def test_job_deletes_at_start_and_then_once_a_day(tmp_path, caplog):
    store = Storage(tmp_path / "lab.db")
    put_wallet(store, A, NOW - 15 * DAY)
    put_wallet(store, B, NOW - 10 * DAY)
    clock = {"now": NOW}
    waits: list[float] = []
    wake = threading.Event()
    done = threading.Event()

    def wait(seconds):
        waits.append(seconds)
        done.set()
        wake.wait(5)
        wake.clear()
        return False  # 멈추라는 신호 없음

    caplog.set_level(logging.INFO)
    job = retention.RetentionJob(now_fn=lambda: clock["now"], path=tmp_path / "lab.db", wait=wait)
    job.start()  # 켜질 때 바로 한 번(기다리지 않고)
    assert rows_of(store, A)["records"] == 0 and rows_of(store, B)["records"] == 3
    assert done.wait(5) and waits == [retention.PURGE_EVERY_S] == [24 * 3600]

    done.clear()
    clock["now"] = NOW + 5 * DAY  # 하루가 지나 다시 지움 → B도 15일 지남
    wake.set()
    assert done.wait(5)
    assert rows_of(store, B)["records"] == 0
    job.stop()
    wake.set()
    text = " ".join(r.getMessage() for r in caplog.records)
    assert "지갑 1개" in text
    assert A not in text and B not in text and mask_address(A) not in text  # 로그엔 개수만


def test_job_keeps_running_after_an_error(tmp_path, monkeypatch, caplog):
    calls = []

    def broken(*args, **kwargs):
        calls.append(1)
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(retention, "purge_once", broken)
    stop_after = iter([False, True])
    job = retention.RetentionJob(now_fn=lambda: NOW, path=tmp_path / "lab.db", wait=lambda s: next(stop_after))
    job.start()
    job.thread.join(5)
    assert len(calls) == 2  # 켜질 때 한 번 + 하루 뒤 한 번, 오류가 나도 멈추지 않음
    assert "기록 보관" in caplog.text


# ── 요청을 받으면 지우는 스크립트 ───────────────────────────────


def run_forget(monkeypatch, capsys, db, typed: str, argv=()):
    monkeypatch.setenv("PIONEER_DB_PATH", str(db))
    monkeypatch.setattr("sys.stdin", io.StringIO(typed))
    code = forget_wallet.main(list(argv))
    out = capsys.readouterr()
    return code, out.out + out.err


def test_forget_script_deletes_only_that_wallet_and_shows_only_a_masked_address(tmp_path, monkeypatch, capsys):
    db = tmp_path / "lab.db"
    store = Storage(db)
    put_wallet(store, A, NOW)
    put_wallet(store, B, NOW)

    code, text = run_forget(monkeypatch, capsys, db, f"  {A.upper().replace('0X', '0x')}  \ny\n")
    assert code == 0
    assert A not in text.lower()
    assert mask_address(A) in text and "원본 기록 3건" in text and "받은 구간 1개" in text and "계좌 상태 1건" in text
    assert rows_of(store, A) == {"records": 0, "coverage": 0, "state_snapshots": 0, "wallets": 0}
    assert rows_of(store, B)["records"] == 3


def test_forget_script_does_nothing_without_yes(tmp_path, monkeypatch, capsys):
    db = tmp_path / "lab.db"
    store = Storage(db)
    put_wallet(store, A, NOW)
    code, text = run_forget(monkeypatch, capsys, db, f"{A}\nn\n")
    assert code == 1 and "지우지 않았습니다" in text
    assert rows_of(store, A)["records"] == 3


def test_forget_script_handles_bad_and_unknown_addresses_without_echoing_them(tmp_path, monkeypatch, capsys):
    db = tmp_path / "lab.db"
    Storage(db)
    bad = "0x" + "zz" * 20
    code, text = run_forget(monkeypatch, capsys, db, bad + "\n")
    assert code == 2 and "형식" in text and bad not in text
    code, text = run_forget(monkeypatch, capsys, db, C + "\n")
    assert code == 0 and "없습니다" in text and C not in text and mask_address(C) in text


def test_forget_script_refuses_an_address_on_the_command_line(tmp_path, monkeypatch, capsys):
    """명령줄에 적은 주소는 셸 기록·프로세스 목록에 남는다 → 받지 않는다."""
    db = tmp_path / "lab.db"
    store = Storage(db)
    put_wallet(store, A, NOW)
    for argv in ([A], ["--help"]):
        with pytest.raises(SystemExit):
            run_forget(monkeypatch, capsys, db, "", argv=argv)
        text = capsys.readouterr().out
        assert "입력으로 넣어" in text and A not in text and mask_address(A) not in text
    assert rows_of(store, A)["records"] == 3


# ── 서버 로그에 전체 주소가 남지 않음 ────────────────────────────


def test_server_log_never_has_the_full_address(block_network, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    at = AppTest.from_file(APP_PATH, default_timeout=60).run()
    at.text_input[0].input(FAKE_ADDRESS)
    at.button[0].click().run()
    assert not at.exception

    # 예상하지 못한 오류 메시지에 주소가 들어 있어도 로그에는 가린 주소만
    def boom(client, store, address, **kwargs):
        raise RuntimeError(f"테스트용 오류: {address} 처리 실패")

    monkeypatch.setattr(collector_module, "sync_wallet_window", boom)
    at.button[0].click().run()
    assert not at.exception and len(at.error) == 1
    logged = "\n".join(f"{r.getMessage()}\n{r.exc_text or ''}" for r in caplog.records)
    assert "예상하지 못한 오류" in logged and "테스트용 오류" in logged
    assert FAKE_ADDRESS not in logged.lower()
    assert mask_address(FAKE_ADDRESS) in logged
    for r in caplog.records:  # 기록 객체에 남은 값도(다른 처리기가 나중에 쓸 수 있음)
        assert r.exc_info is None or FAKE_ADDRESS not in str(r.exc_info[1]).lower()


def test_masking_text_hides_every_full_address():
    text = f"a {A} b {B.upper().replace('0X', '0x')} c 0x123"
    masked = mask_addresses(text)
    assert A not in masked and B.upper()[2:] not in masked
    assert mask_address(A) in masked and "0x123" in masked
