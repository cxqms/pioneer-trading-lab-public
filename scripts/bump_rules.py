"""규칙 파일을 고친 뒤 버전을 올린다.

사용법:
    python scripts/bump_rules.py 2026-12-05.1 "예시 회사 A 프로 일일 손실 2% → 2.5% (공식 공지 12-04)"
    python scripts/bump_rules.py 2026-11-29.1 "처음 작성" --amend   # 아직 커밋 전인 마지막 버전을 고쳐 쓸 때

하는 일:
1. changes 끝에 새 버전과 바꾼 이유를 적는다(--amend면 마지막 항목을 고친다).
2. db_version·updated_at을 바꾸고, 규칙 내용 지문(content_sha256)을 다시 계산한다.
3. 다시 읽어 검사한다. 검사에 실패하면 파일을 원래대로 되돌린다.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.eligibility.rules import DEFAULT_RULES_PATH, RuleError, content_hash, load_rules  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="규칙 DB 버전 올리기")
    parser.add_argument("version", help="새 버전 (예: 2026-12-05.1)")
    parser.add_argument("summary", help="무엇을 왜 바꿨는지 한 줄")
    parser.add_argument("--amend", action="store_true", help="새 항목을 더하지 않고 마지막 항목을 고친다")
    parser.add_argument("--path", default=str(DEFAULT_RULES_PATH))
    args = parser.parse_args()

    path = Path(args.path)
    original = path.read_text(encoding="utf-8")
    raw = json.loads(original)
    today = date.today().isoformat()
    changes = raw.setdefault("changes", [])

    if args.amend:
        if not changes or changes[-1]["version"] != args.version:
            print("--amend는 마지막 버전과 같은 버전일 때만 씁니다.")
            return 1
        changes[-1].update(date=today, summary=args.summary)
    else:
        if any(c["version"] == args.version for c in changes):
            print(f"이미 있는 버전입니다: {args.version}")
            return 1
        changes.append({"version": args.version, "date": today, "summary": args.summary})

    raw["db_version"] = args.version
    raw["updated_at"] = today
    raw["content_sha256"] = content_hash(raw)
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    try:
        db = load_rules(path)
    except RuleError as exc:
        path.write_text(original, encoding="utf-8")
        print(f"검사 실패로 되돌렸습니다: {exc}")
        return 1
    print(f"규칙 DB {db.db_version}: 프로그램 {len(db.programs)}개, 출처 {len(db.sources)}개")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
