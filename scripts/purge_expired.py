"""마지막 조회 뒤 14일 지난 지갑 기록을 지운다(v0.3.3 배포).

실행: .venv/bin/python -m scripts.purge_expired          한 번 지우고 끝
      .venv/bin/python -m scripts.purge_expired --loop   켜질 때 한 번, 그 뒤 24시간마다(서버의 retention 서비스)
저장소 파일은 PIONEER_DB_PATH(서버에서는 /data/pioneer.db). 앱 화면과 상관없이 돌아서, 아무도 들어오지 않는 날에도 지운다.
로그에는 지운 개수만 남기고 주소는 남기지 않는다.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.database import retention  # noqa: E402
from src.hyperliquid import collector  # noqa: E402
from src.hyperliquid.client import mask_addresses  # noqa: E402

log = logging.getLogger("pioneer-lab")


def main(argv: list[str] | None = None, wait: Callable[[float], bool] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if any(arg != "--loop" for arg in argv):  # 받은 값을 되풀이해 보여 주지 않는다(주소가 섞일 수 있어서)
        print("쓸 수 있는 값은 --loop 하나입니다. 실행: python -m scripts.purge_expired [--loop]", file=sys.stderr)
        raise SystemExit(2)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    now_fn = lambda: collector._now_ms()  # noqa: E731 — 조회 시각을 적는 수집기와 같은 시계(시험에서 함께 바뀜)

    if "--loop" in argv:
        log.info("기록 보관 작업을 시작합니다: 지금 한 번, 그 뒤 %d시간마다.", retention.PURGE_EVERY_S // 3600)
        job = retention.RetentionJob(now_fn=now_fn, wait=wait).start()
        job.thread.join()  # 멈추라는 신호가 올 때까지(서버에서는 계속)
        return 0
    try:
        retention.purge_once(now_fn())
    except Exception as exc:  # noqa: BLE001
        log.error("기록 보관: 오래된 기록을 지우다가 오류가 났습니다(%s: %s).", type(exc).__name__, mask_addresses(str(exc)))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
