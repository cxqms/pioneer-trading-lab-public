"""실지갑 원본으로 결과 화면 전체를 자동 점검한다 (Day 14 QA). 네트워크를 쓰지 않는다.

사용법:
    python scripts/check_screens.py data/qa/day14 [--out 결과.json]

지갑마다 결과 화면의 모든 구역·보기(성과, 규칙 대입 한 번 시작·리플레이, 원본 데이터)를 Streamlit AppTest로 그려 본다.
- 멈추지 않는가(예외 0)
- 데이터가 빠진 지갑엔 '일부 빠짐' 경고, 하위 계정 지갑엔 안내가 뜨는가
- 한눈에 보기의 판정 개수 = 판정 표의 가상 계좌 열
- 판정을 단정하는 문구(PASS·FAIL·합격/통과 단정)가 없는가. '합격 확률이 아님'처럼 부정하는 문장은 괜찮다
- 화면 문장이 습니다체로 끝나는가(해요체 …요. 0개, v0.3.4)
- 구역마다 그리는 데 걸린 시간
지갑 주소는 줄여서만 출력한다.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from streamlit.testing.v1 import AppTest  # noqa: E402

from src.hyperliquid.client import mask_address  # noqa: E402
from src.hyperliquid.collector import (  # noqa: E402
    ALL_TIME_VOLUME, VOLUME_TOLERANCE, snapshot_from_dict, volume_gap_ratio,
)
from src.ui_text import informal_endings  # noqa: E402
from src.ui_text import (  # noqa: E402
    COL_ACTUAL, MODE_DAILY, MODE_ONCE, NO_SIZE, NOTE_SUB_ACCOUNT, OVERVIEW_TITLE, VERDICT_LABELS, VIEW_PERF, VIEW_RAW,
    VIEW_RULES, WARN_PARTIAL,
)

APP = str(ROOT / "app.py")
# v0.2.2: 화면 문구가 해요체로 바뀌어 부정 표현도 해요체를 함께 본다. 화면에는 영어 판정 이름이 나오면 안 된다.
NEGATION = re.compile(r"아닙니다|않습니다|아님|아니라|아니고|않음|않는다|금지|아니에요|않아요|보지 않습니다")
ENGLISH_VERDICT = re.compile(r"TARGET OBSERVED|BREACH OBSERVED|IN PROGRESS|INCONCLUSIVE")
ASSERTIVE = [re.compile(r"\bPASS(ED)?\b"), re.compile(r"\bFAIL(ED)?\b"),
             re.compile(r"합격(했|입니다|이에요|해요|함|확정|가능)"), re.compile(r"통과(했|입니다|이에요|해요|함|확정)"), re.compile(r"합격\s?확률"),
             re.compile(r"합격률")]


def texts(at: AppTest) -> list[str]:
    out = [e.value for kind in ("markdown", "caption", "info", "warning", "error", "success") for e in getattr(at, kind)]
    out += [f"{m.label} {m.value}" for m in at.metric]
    for d in at.dataframe:
        df = d.value
        out += [str(c) for c in df.columns]
        out += [str(v) for v in df.astype(str).to_numpy().ravel()]
    return out


def assertive_phrases(at: AppTest) -> list[str]:
    return find_assertive(texts(at))


def find_assertive(items: list[str]) -> list[str]:
    """판정을 단정하는 문장. '합격 확률이 아닙니다'처럼 부정하는 문장은 뺀다."""
    found = []
    for t in items:
        for sentence in re.split(r"(?<=[.!?。])\s+|\n", t):
            if any(p.search(sentence) for p in ASSERTIVE) and not NEGATION.search(sentence):
                found.append(sentence.strip()[:120])
    return found


def find_informal(items: list[str]) -> list[str]:
    """해요체로 끝나는 문장(v0.3.4부터 화면은 습니다체). 문장째 돌려준다."""
    found = []
    for t in items:
        for sentence in re.split(r"(?<=[.!?。])\s+|\n", t):
            if informal_endings(sentence):
                found.append(sentence.strip()[:120])
    return found


def go(at: AppTest, key: str, value: str) -> float:
    started = time.time()
    at.segmented_control(key=key).set_value(value).run()
    return time.time() - started


def check(path: Path) -> dict:
    snap = snapshot_from_dict(json.loads(path.read_text()))
    r = {"address": mask_address(snap.address), "complete": snap.is_complete, "problems": [], "seconds": {}}
    at = AppTest.from_file(APP, default_timeout=300)
    at.session_state["snapshot"] = snap
    started = time.time()
    at.run()
    r["seconds"][VIEW_PERF] = round(time.time() - started, 2)
    views = [("result_view", VIEW_PERF)]
    for key, value in (("result_view", VIEW_RULES), ("eval_mode", MODE_DAILY),
                       ("eval_mode", MODE_ONCE), ("result_view", VIEW_RAW), ("result_view", VIEW_PERF)):
        if at.exception:
            break
        if key == "eval_mode" and not any(s.key == "eval_mode" for s in at.segmented_control):
            continue  # 포트폴리오 이력이 없어 규칙 대입 보기가 없음
        seconds = go(at, key, value)
        name = value if key == "result_view" else f"규칙 대입·{value}"
        r["seconds"].setdefault(name, round(seconds, 2))
        views.append((key, value))
        phrases = assertive_phrases(at)
        if phrases:
            r["problems"].append(f"[{name}] 단정 문구: {phrases[:3]}")
        informal = find_informal(texts(at) + [s.value for s in at.subheader] + [e.label for e in at.expander])
        if informal:
            r["problems"].append(f"[{name}] 해요체 문장 {len(informal)}개: {informal[:2]}")
        english = [t[:80] for t in texts(at) if ENGLISH_VERDICT.search(t)]
        if english:
            r["problems"].append(f"[{name}] 영어 판정 이름: {english[:2]}")
        if key == "eval_mode" and value == MODE_ONCE or (key == "result_view" and value == VIEW_RULES):
            table = next((d.value for d in at.dataframe if COL_ACTUAL in d.value.columns), None)
            line = next((m.value for m in at.markdown if m.value.startswith(OVERVIEW_TITLE)), "")
            if table is not None:
                col = next(c for c in table.columns if c.endswith("계좌로 환산"))
                counts = Counter(v.split(" · ")[0] for v in table[col] if not v.startswith(NO_SIZE))
                for label in VERDICT_LABELS.values():
                    if f"[{label} {counts.get(label, 0)}]" not in line:
                        r["problems"].append(f"[{name}] 한눈에 보기 {label} 개수가 판정 표와 다름")
    if at.exception:
        r["problems"].append(f"예외: {at.exception[0].message[:200]}")
    warnings = " ".join(w.value for w in at.warning)
    infos = " ".join(i.value for i in at.info)
    r["partial_warning"] = WARN_PARTIAL in warnings
    r["subaccount_info"] = NOTE_SUB_ACCOUNT in infos
    if not snap.is_complete and not r["partial_warning"]:
        r["problems"].append("데이터가 빠졌는데 '일부 빠짐' 경고가 없음")
    if snap.is_complete and r["partial_warning"]:
        r["problems"].append("데이터가 다 있는데 '일부 빠짐' 경고가 뜸")
    sub = sum(1 for e in snap.data.get("userNonFundingLedgerUpdates") or [] if e["delta"].get("type") == "subAccountTransfer")
    if sub and not r["subaccount_info"]:
        r["problems"].append("하위 계정 기록이 있는데 안내가 없음")
    title = at.subheader[0].value if at.subheader else ""
    shown = "전체 기간" if snap.all_time else f"지난 {snap.days}일"
    if shown not in title:
        r["problems"].append(f"제목에 '{shown}'이 없음")
    if snap.recent is not None:  # v0.3.0 90일 보기: 제목은 긴 기간, 규칙 적용은 최근 30일이라고 말하는지
        if f"최근 {snap.recent.days}일" not in " ".join(c.value for c in at.caption):
            r["problems"].append("규칙 적용이 최근 30일이라는 안내가 없음")
    if snap.all_time:  # v0.3.1 전체 기간: 공식 전체 거래량과 맞는지 / 모자라면 이유를 말하는지
        gap = volume_gap_ratio(snap.data, ALL_TIME_VOLUME)
        said = " ".join(e.value for kind in ("caption", "info") for e in getattr(at, kind))
        if snap.recent is None:
            expect = "전체 기간이 최근 30일과 같습니다"
        elif gap is None:
            expect = "맞춰 보지 못했습니다"
        elif abs(gap) <= VOLUME_TOLERANCE:
            expect = "0.1% 안에서 맞습니다"
        elif gap > 0:
            expect = "많습니다"
        else:
            expect = "적어"
        r["all_time_note"] = expect
        if expect not in said:
            r["problems"].append(f"전체 기간 안내('{expect}')가 없음")
        if gap is not None and gap < -VOLUME_TOLERANCE and "구분할 수 없습니다" in said:
            r["problems"].append("전체 기간인데 90일용 '구분할 수 없습니다' 안내가 같이 뜸")
    r["views"] = len(views)
    return r


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("dir", type=Path)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    results, bad = {}, 0
    for f in sorted(args.dir.glob("W??.json")):
        r = check(f)
        results[f.stem] = r
        bad += len(r["problems"])
        secs = " · ".join(f"{k} {v}s" for k, v in r["seconds"].items())
        print(f"[{f.stem}] {r['address']} · 보기 {r['views']} · 문제 {len(r['problems'])} · {secs}", flush=True)
        for p in r["problems"]:
            print("    " + p)
    print(f"\n문제 합계 {bad}")
    if args.out:
        args.out.write_text(json.dumps(results, ensure_ascii=False, indent=1))
    return 0 if bad == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
