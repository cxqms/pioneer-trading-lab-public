"""v0.2 프랍펌 규칙 대입을 실지갑 원본으로 독립 점검한다 (Day 14).

사용법:
    python scripts/verify_eligibility.py data/qa/day14 [data/qa ...] [--out 보고서.md]

폴더마다 W??.json(snapshot_to_dict 형식, git 제외)을 읽어
엔진(src/eligibility)의 결과와 독립 계산기(scripts/independent_eval.py, 엔진 코드를 쓰지 않음)의 결과를 맞춰 본다.
지갑 주소는 줄여서만 출력한다.

점검
1. 평가 곡선: 실제 기록·가상 계좌($100K) 곡선의 표본 시각·자산·흔들림(추정) 표시가 같은가
2. 판정: 규칙 DB 프로그램 + 시험용 내 조건 3종 × (가상 계좌·실제 기록)의 판정·정한 규칙·시각·추정·선
3. 리플레이: 시작 시각 목록과 시작마다의 판정·정한 규칙·시각·추정
4. 규모 불변: 가상 계좌 $5K와 $200K(판매하는 프로그램만)의 판정·시각이 같은가
5. 재현성: 같은 입력을 두 번 평가하면 결과가 같은가, 결과에 규칙 DB 버전이 남는가
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

import independent_eval as ind  # noqa: E402
from src.analytics.equity import build_series  # noqa: E402
from src.eligibility.engine import evaluate, path_for_account_size, path_from_series  # noqa: E402
from src.eligibility.replay import replay  # noqa: E402
from src.eligibility.rules import custom_program, load_rules  # noqa: E402
from src.hyperliquid.client import mask_address  # noqa: E402
from src.hyperliquid.collector import RawSnapshot, snapshot_from_dict  # noqa: E402

SIZE = Decimal("100000")
SMALL, LARGE = Decimal("5000"), Decimal("200000")


def test_customs():
    """규칙 DB에 없는 계산 경로(따라 올라가는 손실·최소 거래일·기한·다른 시간대)를 실지갑에서 돌려 보는 시험용 조건."""
    return [
        ("C1 장중 최고점 추적·최소 3거래일", custom_program(
            "8", "5", None, max_loss_type="trailing_intraday", min_trading_days=3)),
        ("C2 마감 최고점 추적·뉴욕 17시·기한 14일", custom_program(
            "10", "6", "4", max_loss_type="trailing_eod", daily_reference="day_start_equity",
            daily_amount_base="initial_balance", reset_time="17:00", reset_timezone="America/New_York",
            time_limit_days=14)),
        ("C3 고정·서울 9시·잔고 큰 값·최소 5거래일·기한 30일", custom_program(
            "6", "4", "2", daily_reference="day_start_higher", reset_time="09:00",
            reset_timezone="Asia/Seoul", min_trading_days=5, time_limit_days=30)),
    ]


def fill_times(snap: RawSnapshot) -> tuple[tuple[int, ...], bool]:
    """화면(app.eval_common)과 같은 규칙: 받은 체결 시각과, 체결을 일부만 받았는지."""
    sources = ("userFillsByTime", "userTwapSliceFillsByTime")
    partial = any(c.name in sources and not c.complete for c in snap.coverage) or any(n in snap.errors for n in sources)
    seen, out = set(), []
    for f in (snap.data.get("userFillsByTime") or []) + (snap.data.get("userTwapSliceFillsByTime") or []):
        key = (f.get("tid"), f.get("oid"))
        if key not in seen and isinstance(f.get("time"), int):
            seen.add(key)
            out.append(f["time"])
    return tuple(sorted(out)), partial


def engine_view(ev) -> dict:
    ml = ev.check("max_loss")
    tg = ev.check("profit_target")
    return {
        "verdict": ev.verdict, "by": ev.decided_by, "at": ev.decided_at_ms, "est": ev.estimated,
        "target": tg.line if tg else None, "ml": ml.line if ml else None,
    }


def ind_view(r: ind.Result) -> dict:
    return {"verdict": r.verdict, "by": r.decided_by, "at": r.decided_at, "est": r.estimated,
            "target": r.target_line, "ml": r.max_loss_line}


def diff(a: dict, b: dict, keys=("verdict", "by", "at", "est", "target", "ml")) -> list[str]:
    return [f"{k}: 엔진 {a[k]} / 독립 {b[k]}" for k in keys if a[k] != b[k]]


def curve_diff(path, curve: ind.Curve) -> list[str]:
    out = []
    if path.initial != curve.initial:
        out.append(f"처음 자산: 엔진 {path.initial} / 독립 {curve.initial}")
    if len(path.points) != len(curve.points):
        out.append(f"표본 수: 엔진 {len(path.points)} / 독립 {len(curve.points)}")
    for a, b in zip(path.points, curve.points):
        # 자산은 계산 순서에 따른 끝자리 차이(상대 1e-12 미만)는 같은 값으로 본다
        close = abs(a.equity - b.equity) <= max(abs(a.equity), Decimal(1)) * Decimal("1e-12")
        if a.time_ms != b.t or not close or a.uncertain != b.shaky:
            out.append(f"표본 {a.time_ms}: 엔진 ({a.equity}, 추정 {a.uncertain}) / 독립 ({b.t}, {b.equity}, 추정 {b.shaky})")
            break
    if path.complete != curve.complete:
        out.append(f"구간을 다 덮는가: 엔진 {path.complete} / 독립 {curve.complete}")
    return out


def check_wallet(snap: RawSnapshot, db, programs) -> dict:
    r = {"address": mask_address(snap.address), "start": snap.start_ms, "end": snap.end_ms,
         "evals": 0, "replay_runs": 0, "mismatches": [], "verdicts": {}, "estimated": 0, "scale_checked": 0}
    portfolio = snap.data.get("portfolio")
    if not portfolio:
        r["note"] = "포트폴리오 이력 없음"
        return r
    series = build_series(portfolio, "perp")
    fills, partial = fill_times(snap)
    common = dict(data_complete="portfolio" not in snap.errors, fill_times_ms=fills, fills_partial=partial)
    s, e = snap.start_ms, snap.end_ms
    mism = r["mismatches"]

    actual = path_from_series(series, s, e, **common)
    scenario = path_for_account_size(series, SIZE, s, e, **common)
    ok = common["data_complete"]
    a_curve, s_curve = ind.actual_curve(series.points, s, e, ok), ind.scenario_curve(series.points, SIZE, s, e, ok)
    mism += [f"[곡선·실제] {m}" for m in curve_diff(actual, a_curve)]
    mism += [f"[곡선·가상] {m}" for m in curve_diff(scenario, s_curve)]
    r["samples"] = len(actual.points)

    for label, p in programs:
        for mode, path, curve in (("가상", scenario, s_curve), ("실제", actual, a_curve)):
            ev = evaluate(p, path, db.db_version)
            mine = ind.evaluate(p, curve, fills, partial)
            r["evals"] += 1
            if mode == "가상":
                r["verdicts"][label] = ev.verdict + (" · 추정" if ev.estimated else "")
                r["estimated"] += ev.estimated
            if ev.db_version != db.db_version:
                mism.append(f"[{label}·{mode}] 결과에 규칙 DB 버전이 없음")
            again = evaluate(p, path, db.db_version)
            if engine_view(again) != engine_view(ev):
                mism.append(f"[{label}·{mode}] 같은 입력인데 두 번째 결과가 다름")
            d = diff(engine_view(ev), ind_view(mine), ("verdict", "by", "at", "est", "target")
                     + (("ml",) if p.max_loss.type == "static" else ()))
            if d:
                mism.append(f"[{label}·{mode}] " + "; ".join(d))

        # 규모 불변 (그 규모를 파는 프로그램만)
        sizes = [z for z in (SMALL, LARGE) if p.verification == "custom" or z in p.account_sizes_usd]
        if len(sizes) == 2:
            evs = [evaluate(p, path_for_account_size(series, z, s, e, **common), db.db_version) for z in sizes]
            pick = [(x.verdict, x.decided_by, x.decided_at_ms, x.estimated) for x in evs]
            r["scale_checked"] += 1
            if pick[0] != pick[1]:
                mism.append(f"[{label}·규모] $5K {pick[0]} / $200K {pick[1]}")

        # 리플레이
        summary = replay(p, series, SIZE, s, e, **common)
        mine_starts = ind.replay_starts(series.points, p, s, e)
        eng_starts = [run.start_ms for run in summary.runs]
        if eng_starts != mine_starts:
            only_e = sorted(set(eng_starts) - set(mine_starts))[:3]
            only_m = sorted(set(mine_starts) - set(eng_starts))[:3]
            mism.append(f"[{label}·리플레이] 시작 {len(eng_starts)} / {len(mine_starts)}개 · 엔진만 {only_e} · 독립만 {only_m}")
        for run in summary.runs:
            if run.start_ms not in mine_starts:
                continue
            mine = ind.evaluate(p, ind.scenario_curve(series.points, SIZE, run.start_ms, e), fills, partial)
            r["replay_runs"] += 1
            d = diff(engine_view(run.evaluation), ind_view(mine), ("verdict", "by", "at", "est"))
            if d:
                mism.append(f"[{label}·리플레이 {run.start_ms}] " + "; ".join(d))
    return r


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("dirs", nargs="+", type=Path)
    parser.add_argument("--out", type=Path, default=None, help="결과 JSON (git 제외 위치에 둘 것)")
    args = parser.parse_args()
    db = load_rules()
    programs = [(p.label, p) for p in db.enabled_programs] + test_customs()
    everything = {"db_version": db.db_version, "sets": {}}
    total_mism = 0
    for folder in args.dirs:
        results = {}
        started = time.time()
        for f in sorted(folder.glob("W??.json")):
            snap = snapshot_from_dict(json.loads(f.read_text())).for_rules  # 90일 원본이면 규칙 구간(최근 30일)만(v0.3.0)
            digest = hashlib.sha256(f.read_bytes()).hexdigest()[:16]
            r = check_wallet(snap, db, programs)
            r["digest"] = digest
            results[f.stem] = r
            total_mism += len(r["mismatches"])
            print(f"[{folder.name}/{f.stem}] {r['address']} · 평가 {r['evals']} · 리플레이 {r['replay_runs']} · "
                  f"어긋남 {len(r['mismatches'])}", flush=True)
            for m in r["mismatches"][:8]:
                print("    " + m)
        everything["sets"][str(folder)] = {"seconds": round(time.time() - started, 1), "wallets": results}
    print(f"\n규칙 DB {db.db_version} · 어긋남 합계 {total_mism}")
    if args.out:
        args.out.write_text(json.dumps(everything, ensure_ascii=False, indent=1, default=str))
    return 0 if total_mism == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
