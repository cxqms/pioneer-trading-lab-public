"""삭제 요청을 받은 지갑의 기록을 저장소에서 바로 지운다(v0.3.2 알파).

실행: .venv/bin/python -m scripts.forget_wallet   (서버에서는 PIONEER_DB_PATH가 가리키는 파일)
- 주소는 명령줄에 적지 않고, 실행한 뒤 입력으로 넣는다(셸 기록·프로세스 목록에 남지 않게). 터미널이면 입력이 화면에 안 보인다.
- 화면에는 가린 주소(0x1234...abcd)와 지울 줄 수만 보이고, y를 넣어야 지운다.
- 그 지갑을 누가 조회하고 있지 않을 때 돌린다(조회 중에 지우면 그 조회가 끝난 뒤 남은 기록은 하루 안에 자동으로 지워진다).
"""

from __future__ import annotations

import getpass
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.database.storage import Storage  # noqa: E402
from src.hyperliquid.client import is_valid_address, mask_address, normalize_address  # noqa: E402


def read_line(prompt: str, hidden: bool = False) -> str:
    if sys.stdin.isatty():
        return getpass.getpass(prompt) if hidden else input(prompt)
    print(prompt, end="", flush=True)  # 파이프로 넣을 때는 입력을 그대로 읽는다
    line = sys.stdin.readline()
    print()
    return line.rstrip("\n")


def describe(rows: dict[str, int]) -> str:
    return f"원본 기록 {rows['records']:,}건 · 받은 구간 {rows['coverage']:,}개 · 계좌 상태 {rows['state_snapshots']:,}건"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv:  # 주소를 명령줄로 받지 않는다. 적은 값을 되풀이해 보여 주지도 않는다
        print("이 스크립트는 명령줄 값을 받지 않습니다. 아무것도 붙이지 말고 실행한 뒤 주소를 입력으로 넣어 주십시오.\n"
              "(명령줄에 적은 주소는 셸 기록에 남을 수 있습니다.)\n실행: .venv/bin/python -m scripts.forget_wallet")
        raise SystemExit(2)

    raw = read_line("지울 지갑 주소(입력은 화면에 안 보입니다): ", hidden=True)
    if not is_valid_address(raw):
        print("주소 형식이 맞지 않습니다. 0x 다음에 영문·숫자 40자리가 와야 합니다. 아무것도 지우지 않았습니다.")
        return 2
    address = normalize_address(raw)
    masked = mask_address(address)
    store = Storage()
    try:
        rows = store.wallet_rows(address)
        if not any(rows.values()):
            print(f"{masked} 지갑 기록은 저장소에 없습니다. 지울 게 없습니다.")
            return 0
        print(f"{masked} 지갑: {describe(rows)}")
        if read_line("모두 지우시겠습니까? 되돌릴 수 없습니다 (y/N): ").strip().lower() != "y":
            print("지우지 않았습니다.")
            return 1
        deleted = store.forget_wallet(address)
    finally:
        store.close()
    print(f"{masked} 지갑 기록을 지웠습니다: {describe(deleted)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
