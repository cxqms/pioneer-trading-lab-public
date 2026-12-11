"""지갑 원본 데이터를 data/raw/에 JSON으로 저장한다 (개발·검증용).

사용법 (프로젝트 폴더에서, 가상환경을 켠 상태로):
    python scripts/fetch_raw.py 0x지갑주소 [--days 30]

기록은 data/pioneer.db에도 쌓이고, 다음 실행부터는 새 기록만 받는다(--refresh로 전체 재확인).
저장된 파일은 .gitignore에 걸려 GitHub에 올라가지 않는다.
"""

import argparse
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.hyperliquid.client import HyperliquidClient, is_valid_address, mask_address  # noqa: E402
from src.database.storage import Storage  # noqa: E402
from src.hyperliquid.collector import snapshot_to_dict, sync_wallet  # noqa: E402
from src.utils import KST, format_ms, to_json_text  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="Hyperliquid 지갑 원본 데이터 저장")
    parser.add_argument("address")
    parser.add_argument("--days", type=int, default=30)
    parser.add_argument("--refresh", action="store_true", help="저장된 구간과 상관없이 전체를 다시 받기")
    args = parser.parse_args()

    if not is_valid_address(args.address):
        print("주소 형식이 맞지 않습니다 (0x + 16진수 40자리).")
        return 1

    def on_progress(name: str, pages: int, items: int) -> None:
        if pages:
            print(f"\r  {name} 요청 {pages}번째, {items:,}건   ", end="", flush=True)
        else:
            print(f"\n  {name} 불러오는 중", end="", flush=True)

    store = Storage()
    snapshot = sync_wallet(
        HyperliquidClient(), store, args.address, days=args.days, on_progress=on_progress, refresh=args.refresh
    )
    store.close()
    print()

    out_dir = ROOT / "data" / "raw"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(KST).strftime("%Y%m%d-%H%M")
    out_path = out_dir / f"{snapshot.address}_{stamp}.json"
    out_path.write_text(to_json_text(snapshot_to_dict(snapshot)), encoding="utf-8")

    print(f"\n지갑 {mask_address(snapshot.address)} · 최근 {args.days}일 · {'완전' if snapshot.is_complete else '일부 빠짐'}")
    for name, message in snapshot.errors.items():
        print(f"  [실패] {name}: {message}")
    for c in snapshot.coverage:
        print(
            f"  {c.name:28} {c.count:6,}건  새로 {c.new_records:,}건  요청 {c.pages}번  "
            f"{format_ms(c.first_ms)} ~ {format_ms(c.last_ms)}"
        )
        for issue in c.issues:
            print(f"      ! {issue}")
    print(f"저장: {out_path.relative_to(ROOT)}")
    return 0 if snapshot.is_complete else 2


if __name__ == "__main__":
    raise SystemExit(main())
