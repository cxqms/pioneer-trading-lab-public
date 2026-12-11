"""조회한 지갑 기록 보관(v0.3.2 알파 준비).

마지막 조회 뒤 RETENTION_DAYS(14일)가 지나면 그 지갑의 원본·받은 구간·상태 기록을 모두 지운다.
RetentionJob이 시작할 때 한 번 지우고, 그 뒤로는 하루에 한 번 지운다. 로그에는 지운 개수만 남기고 주소는 남기지 않는다.
- 앱 안(app.py): 서버가 켜진 뒤 첫 화면이 열릴 때 시작한다(화면이 없으면 시작하지 않음).
- 서버(v0.3.3): 화면과 상관없이 도는 scripts/purge_expired.py --loop를 따로 둔다(docker-compose의 retention).
  둘이 같이 돌아도 안전하다(지우기는 한 잠금 안에서, 두 번 지워도 같음).
"""

from __future__ import annotations

import logging
import threading
from pathlib import Path
from typing import Callable

from src.database.storage import PurgeResult, Storage
from src.hyperliquid.client import mask_addresses

RETENTION_DAYS = 14
RETENTION_MS = RETENTION_DAYS * 86_400_000
PURGE_EVERY_S = 24 * 3600

log = logging.getLogger("pioneer-lab")


def purge_once(now_ms: int, path: str | Path | None = None) -> PurgeResult:
    """저장소를 잠깐 따로 열어 14일 지난 지갑을 지운다(화면들이 쓰는 연결과 별개)."""
    store = Storage(path)
    try:
        result = store.purge_expired(now_ms, RETENTION_MS)
    finally:
        store.close()
    if result.wallets:
        log.info("기록 보관: 마지막 조회 뒤 %d일 지난 지갑 %d개의 기록을 지웠습니다(%d줄).",
                 RETENTION_DAYS, result.wallets, result.rows)
    else:  # 날마다 돌았는지 로그로 알 수 있게(v0.3.3)
        log.info("기록 보관: 확인했습니다. 마지막 조회 뒤 %d일 지나 지울 지갑이 없습니다.", RETENTION_DAYS)
    return result


class RetentionJob:
    """켜질 때 한 번 지우고(기다리지 않고 바로), 그 뒤 every_s초마다 지우는 배경 작업.

    now_fn: 지금 시각(밀리초). 조회 시각을 적는 시계와 같은 것을 준다.
    wait(seconds): 기다리다가 멈추라는 신호가 오면 True. 기본은 stop()이 깨우는 대기.
    """

    def __init__(self, now_fn: Callable[[], int], path: str | Path | None = None,
                 every_s: float = PURGE_EVERY_S, wait: Callable[[float], bool] | None = None):
        self.now_fn = now_fn
        self.path = path
        self.every_s = every_s
        self._stop = threading.Event()
        self._wait = wait or self._stop.wait
        self.thread: threading.Thread | None = None

    def _run(self) -> None:
        try:
            purge_once(self.now_fn(), self.path)
        except Exception as exc:  # noqa: BLE001 — 지우기가 실패해도 앱과 다음 차례는 계속
            log.error("기록 보관: 오래된 기록을 지우다가 오류가 났습니다(%s: %s). 다음 차례에 다시 합니다.",
                      type(exc).__name__, mask_addresses(str(exc)))

    def _loop(self) -> None:
        while not self._wait(self.every_s):
            if self._stop.is_set():
                break
            self._run()

    def start(self) -> RetentionJob:
        self._run()
        self.thread = threading.Thread(target=self._loop, name="pioneer-retention", daemon=True)
        self.thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
