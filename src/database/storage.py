"""SQLite 로컬 저장소.

저장하는 것
- records: 체결·펀딩비·입출금 원본 기록. 같은 기록은 한 번만 저장된다.
- coverage: "이 구간은 빠짐없이 받았다"고 확인된 시간 구간. 다음 조회 때 이 구간은 건너뛴다.
- state_snapshots: 계좌 현황·포트폴리오처럼 조회 시점마다 달라지는 값. 조회할 때마다 쌓인다.
- wallets: 지갑마다 마지막 조회 시각(v0.3.2). 마지막 조회 뒤 14일이 지나면 그 지갑의 위 세 가지를 모두 지운다
  (src/database/retention.py). 누가 조회했는지는 저장하지 않는다.

파일 위치는 data/pioneer.db (git에 올리지 않음). 조회한 지갑 주소가 이 파일에만 남는다.
여러 화면(연결)이 파일 하나를 같이 쓴다(WAL: 읽기는 저장을 기다리지 않음). 저장은 한 번에 하나라서, 다른 화면이 오래
저장하면 최대 BUSY_TIMEOUT_S초 기다린다. 읽고 고쳐 쓰는 일은 쓰기 잠금을 먼저 잡고 해서 화면끼리 덮어쓰지 않는다(v0.3.2).
Hyperliquid는 금액을 문자열로 준다(2026-11-29 실측). 혹시 실수(float)가 오면 문자열로 저장된다.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DB_PATH = ROOT / "data" / "pioneer.db"
SCHEMA_VERSION = 2  # 1: v0.1~v0.3.1 · 2: wallets(마지막 조회 시각) 추가, v0.3.2
# 다른 연결이 저장 중일 때 기다리는 최대 시간. 파이썬 기본값 5초는 무거운 지갑 저장(체결 20만 건, 이 맥에서 약 3초)이
# 작은 서버에서 더 느려지면 모자랄 수 있다(v0.3.2 동시 쓰기 시험).
BUSY_TIMEOUT_S = 30
VIEW_TIME_STEP_MS = 86_400_000  # 마지막 조회 시각을 적는 단위: UTC 하루(v0.3.3)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS records (
    address TEXT NOT NULL,
    source TEXT NOT NULL,
    record_key TEXT NOT NULL,
    time_ms INTEGER NOT NULL,
    payload TEXT NOT NULL,
    first_seen_ms INTEGER NOT NULL,
    PRIMARY KEY (address, source, record_key)
);
CREATE INDEX IF NOT EXISTS idx_records_time ON records (address, source, time_ms);
CREATE TABLE IF NOT EXISTS coverage (
    address TEXT NOT NULL,
    source TEXT NOT NULL,
    from_ms INTEGER NOT NULL,
    to_ms INTEGER NOT NULL,
    recorded_at_ms INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_coverage ON coverage (address, source);
CREATE TABLE IF NOT EXISTS state_snapshots (
    address TEXT NOT NULL,
    source TEXT NOT NULL,
    fetched_at_ms INTEGER NOT NULL,
    payload TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_state ON state_snapshots (address, source, fetched_at_ms);
CREATE TABLE IF NOT EXISTS wallets (
    address TEXT PRIMARY KEY,
    last_viewed_ms INTEGER NOT NULL
)
"""
# 지갑 기록이 들어 있는 표(지울 때 함께 지운다)
_WALLET_TABLES = ("records", "coverage", "state_snapshots", "wallets")
# 스키마 1 → 2: 예전 지갑의 마지막 조회 시각은 그 지갑을 마지막으로 받은 시각(저장·구간·상태 중 가장 늦은 것)으로 채운다
_BACKFILL_LAST_VIEWED = """
INSERT OR IGNORE INTO wallets (address, last_viewed_ms)
SELECT address, MAX(t) FROM (
    SELECT address, MAX(first_seen_ms) AS t FROM records GROUP BY address
    UNION ALL SELECT address, MAX(recorded_at_ms) FROM coverage GROUP BY address
    UNION ALL SELECT address, MAX(fetched_at_ms) FROM state_snapshots GROUP BY address
) GROUP BY address
"""


@dataclass(frozen=True)
class PurgeResult:
    """지운 결과. 주소는 담지 않는다(로그에 개수만 남기려고)."""

    wallets: int
    rows: int


def canonical_json(item: Any) -> str:
    """키 순서를 고정한 JSON. 같은 기록이면 항상 같은 글자가 나온다. Decimal은 문자열로 적힌다."""
    return json.dumps(item, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


def record_key(item: dict[str, Any]) -> str:
    """중복 판별 키: 모든 필드가 같을 때만 같은 기록으로 본다."""
    return hashlib.sha256(canonical_json(item).encode("utf-8")).hexdigest()


# ── 시간 구간 계산 (양 끝 포함, 밀리초) ──────────────────────


def merge_intervals(intervals: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for start, end in sorted(intervals):
        if start > end:
            continue
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def missing_intervals(start_ms: int, end_ms: int, covered: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """[start_ms, end_ms] 중 covered에 들지 않는 구간들."""
    gaps: list[tuple[int, int]] = []
    cursor = start_ms
    for a, b in merge_intervals(covered):
        if b < cursor:
            continue
        if a > end_ms:
            break
        if a > cursor:
            gaps.append((cursor, a - 1))
        cursor = max(cursor, b + 1)
        if cursor > end_ms:
            return gaps
    if cursor <= end_ms:
        gaps.append((cursor, end_ms))
    return gaps


# ── 저장소 ──────────────────────────────────────────────


class Storage:
    """연결 하나를 잠금과 함께 쓴다. 화면마다 따로 열어도, 한 객체를 여러 스레드가 같이 써도 안전하다.

    path=":memory:"이면 파일 없이 메모리에만 저장한다(테스트·일회성 조회용).
    저장은 늘 쓰기 잠금을 먼저 잡고(BEGIN IMMEDIATE) 한 덩어리로 끝내거나 통째로 되돌린다.
    """

    def __init__(self, path: str | Path | None = None):
        self.path = str(path or os.environ.get("PIONEER_DB_PATH") or DEFAULT_DB_PATH)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: 파이썬이 몰래 트랜잭션을 열지 않고, 아래 _write()가 직접 연다
        self._conn = sqlite3.connect(self.path, check_same_thread=False, timeout=BUSY_TIMEOUT_S, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            if self.path != ":memory:":
                self._conn.execute("PRAGMA journal_mode=WAL")
        # 표가 이미 최신이면 아무것도 쓰지 않는다: 새 화면이 열리는 순간 다른 화면의 저장을 기다리지 않게(v0.3.2)
        version = self._schema_version()
        if version is None or version < SCHEMA_VERSION:
            self._migrate()

    def _schema_version(self) -> int | None:
        with self._lock:
            try:
                row = self._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            except sqlite3.OperationalError:  # 새 파일: meta 표가 아직 없음
                return None
        return int(row[0]) if row else None

    def _migrate(self) -> None:
        """새 파일이면 표를 만들고, 예전 파일(스키마 1)이면 wallets를 더하고 조회 시각을 채운다."""
        with self._write() as conn:
            # 다른 화면이 방금 바꿨을 수 있어 잠금을 잡은 뒤 다시 본다
            if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone():
                row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
                if row and int(row[0]) >= SCHEMA_VERSION:
                    return
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            conn.execute(_BACKFILL_LAST_VIEWED)
            conn.execute(
                "INSERT INTO meta (key, value) VALUES ('schema_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(SCHEMA_VERSION),),
            )

    @contextmanager
    def _write(self):
        """쓰기 잠금을 먼저 잡고 한 덩어리로 저장한다. 중간에 오류가 나면 통째로 되돌린다.

        읽고 나서 고쳐 쓰는 일(받은 구간 합치기 등)도 이 안에서 읽어야 다른 화면과 덮어쓰지 않는다.
        """
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:  # 저장 중이든 COMMIT 중이든, 열린 채로 두지 않는다
                    self._conn.execute("ROLLBACK")
                raise

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # 기록 ---------------------------------------------------------

    def save_records(self, address: str, source: str, items: list[dict[str, Any]], now_ms: int) -> int:
        """새로 저장된 건수를 돌려준다. 이미 있던 기록은 건너뛴다."""
        rows = [(address, source, record_key(item), int(item["time"]), canonical_json(item), now_ms) for item in items]
        with self._write() as conn:
            before = conn.total_changes
            conn.executemany(
                "INSERT OR IGNORE INTO records (address, source, record_key, time_ms, payload, first_seen_ms) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                rows,
            )
            return conn.total_changes - before

    def load_records(self, address: str, source: str, start_ms: int, end_ms: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT payload FROM records WHERE address=? AND source=? AND time_ms BETWEEN ? AND ? "
                "ORDER BY time_ms, rowid",
                (address, source, start_ms, end_ms),
            ).fetchall()
        return [json.loads(payload) for (payload,) in rows]

    def count_records(self, address: str, source: str, start_ms: int, end_ms: int) -> int:
        with self._lock:
            (count,) = self._conn.execute(
                "SELECT COUNT(*) FROM records WHERE address=? AND source=? AND time_ms BETWEEN ? AND ?",
                (address, source, start_ms, end_ms),
            ).fetchone()
        return count

    def nth_latest_time(self, address: str, source: str, n: int) -> int | None:
        """가장 최근부터 n번째 기록의 시각. 기록이 n건보다 적으면 None."""
        with self._lock:
            row = self._conn.execute(
                "SELECT time_ms FROM records WHERE address=? AND source=? ORDER BY time_ms DESC LIMIT 1 OFFSET ?",
                (address, source, n - 1),
            ).fetchone()
        return row[0] if row else None

    # 받은 구간 -----------------------------------------------------

    def covered_intervals(self, address: str, source: str) -> list[tuple[int, int]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT from_ms, to_ms FROM coverage WHERE address=? AND source=?", (address, source)
            ).fetchall()
        return merge_intervals(rows)

    def add_coverage(self, address: str, source: str, from_ms: int, to_ms: int, now_ms: int) -> None:
        """받은 구간을 더하고, 겹치거나 맞닿은 구간은 하나로 합쳐 저장한다."""
        if from_ms > to_ms:
            return
        with self._write() as conn:  # 읽기부터 잠금 안에서: 같은 지갑을 조회 중인 다른 화면의 구간을 지우지 않게(v0.3.2)
            rows = conn.execute(
                "SELECT from_ms, to_ms FROM coverage WHERE address=? AND source=?", (address, source)
            ).fetchall()
            merged = merge_intervals([*rows, (from_ms, to_ms)])
            conn.execute("DELETE FROM coverage WHERE address=? AND source=?", (address, source))
            conn.executemany(
                "INSERT INTO coverage (address, source, from_ms, to_ms, recorded_at_ms) VALUES (?, ?, ?, ?, ?)",
                [(address, source, a, b, now_ms) for a, b in merged],
            )

    # 계좌 상태 -----------------------------------------------------

    def save_state(self, address: str, source: str, payload: Any, fetched_at_ms: int) -> None:
        with self._write() as conn:
            conn.execute(
                "INSERT INTO state_snapshots (address, source, fetched_at_ms, payload) VALUES (?, ?, ?, ?)",
                (address, source, fetched_at_ms, canonical_json(payload)),
            )

    def latest_state(self, address: str, source: str) -> tuple[int, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT fetched_at_ms, payload FROM state_snapshots WHERE address=? AND source=? "
                "ORDER BY fetched_at_ms DESC LIMIT 1",
                (address, source),
            ).fetchone()
        return (row[0], json.loads(row[1])) if row else None

    # 보관·삭제 (v0.3.2) ---------------------------------------------

    def touch_wallet(self, address: str, now_ms: int) -> None:
        """조회했다고 적는다. 늦게 도착한 옛 시각이 더 최근 시각을 덮지 않는다.

        시각은 UTC 날짜(그날 0시)로 내려 적는다(v0.3.3). 접속 기록(누가 몇 시에 들어왔는지)과 시각을 맞춰
        이메일과 지갑을 잇기 어렵게 하려고. 지우는 시점이 최대 하루 앞당겨질 뿐 14일보다 오래 남지 않는다.
        """
        day = now_ms - now_ms % VIEW_TIME_STEP_MS
        with self._write() as conn:
            conn.execute(
                "INSERT INTO wallets (address, last_viewed_ms) VALUES (?, ?) "
                "ON CONFLICT(address) DO UPDATE SET last_viewed_ms=MAX(last_viewed_ms, excluded.last_viewed_ms)",
                (address, day),
            )

    def last_viewed(self, address: str) -> int | None:
        with self._lock:
            row = self._conn.execute("SELECT last_viewed_ms FROM wallets WHERE address=?", (address,)).fetchone()
        return row[0] if row else None

    def wallet_rows(self, address: str) -> dict[str, int]:
        """그 지갑이 표마다 몇 줄 있는지(지우기 전에 보여 주려고)."""
        with self._lock:
            return {
                table: self._conn.execute(f"SELECT COUNT(*) FROM {table} WHERE address=?", (address,)).fetchone()[0]
                for table in _WALLET_TABLES
            }

    def forget_wallet(self, address: str) -> dict[str, int]:
        """그 지갑의 기록을 모두 지운다(삭제 요청). 표마다 지운 줄 수를 돌려준다."""
        with self._write() as conn:
            return {table: conn.execute(f"DELETE FROM {table} WHERE address=?", (address,)).rowcount
                    for table in _WALLET_TABLES}

    def purge_expired(self, now_ms: int, keep_ms: int) -> PurgeResult:
        """마지막 조회가 now_ms - keep_ms보다 앞인 지갑의 기록을 모두 지운다.

        조회 시각이 없는 기록(있으면 안 됨)도 언제 봤는지 모르니 지운다. 고르기와 지우기를 한 잠금 안에서 해서,
        그 사이에 누가 그 지갑을 다시 조회하면(조회 시각이 먼저 적힘) 지우지 않는다.
        """
        cutoff = now_ms - keep_ms
        with self._write() as conn:
            expired = [row[0] for row in conn.execute(
                "SELECT address FROM wallets WHERE last_viewed_ms < ? "
                "UNION SELECT address FROM records WHERE address NOT IN (SELECT address FROM wallets) "
                "UNION SELECT address FROM coverage WHERE address NOT IN (SELECT address FROM wallets) "
                "UNION SELECT address FROM state_snapshots WHERE address NOT IN (SELECT address FROM wallets)",
                (cutoff,),
            ).fetchall()]
            rows = 0
            for address in expired:
                for table in _WALLET_TABLES:
                    rows += conn.execute(f"DELETE FROM {table} WHERE address=?", (address,)).rowcount
        return PurgeResult(wallets=len(expired), rows=rows)

    # 현황 ---------------------------------------------------------

    def stats(self) -> dict[str, int]:
        with self._lock:
            (wallets,) = self._conn.execute("SELECT COUNT(DISTINCT address) FROM records").fetchone()
            (records,) = self._conn.execute("SELECT COUNT(*) FROM records").fetchone()
        return {"wallets": wallets, "records": records}
