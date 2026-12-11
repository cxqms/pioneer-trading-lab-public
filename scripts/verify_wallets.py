"""실제 지갑 여러 개로 v0.1 분석 결과를 독립 점검하고 QA 보고서를 쓴다.

사용법:
    python scripts/verify_wallets.py 지갑목록.json 결과.md
    python scripts/verify_wallets.py 지갑목록.json 보고서.md --evidence-dir data/qa/day14 --db data/qa/day14/fresh.db
      (--db에 빈 파일 경로를 주면 저장된 기록 없이 30일치를 처음부터 새로 받는다. Day 14)
    python scripts/verify_wallets.py 지갑목록.json 보고서.md --days 90 ...
      (v0.3.0: 앱의 90일 보기와 같게 최근 30일을 먼저 받고 그 앞을 이어 받는다. 최근 30일이 90일 결과와 같은 기록인지도 본다)
    python scripts/verify_wallets.py 지갑목록.json 보고서.md --days all ...
      (v0.3.1: 앱의 전체 기간 보기와 같게 계정 맨 처음까지 받는다. 받은 체결 거래량을 공식 전체 기간 거래량
      (perpAllTime vlm)과 맞춰 보고, 입출금 원장 전체를 전체 기간 자산 기록과 맞춰 본다)

지갑목록.json 형식: [{"category": "설명", "address": "0x..."}, ...]
보고서에는 주소를 0x1234...abcd 형태로 줄여 적고, 원본 데이터는 data/qa/(git 제외)에만 둔다.

점검 방식
- 기준 시각(as-of)은 지갑마다 받기 직전 시각(분 단위)이다. 구간 = 그 시각 앞 30일(UTC).
  (Day 7엔 실행 시작 때 한 번 정해 같이 썼는데, 실행이 길어지면 뒤 지갑의 공식 30일 거래량이 우리 구간보다
  늦게 끝나 '일부 빠짐'으로 잘못 나왔다. Day 14 QA. 앱은 늘 '지금'을 기준으로 받아 이 문제가 없다.)
- "독립 재계산"은 앱의 계산 함수(summarize)를 쓰지 않고 원본 체결·펀딩 기록을 이 파일에서 직접 더한 값이다.
  앱 결과와 센트 단위가 아니라 Decimal 값이 완전히 같아야 통과다.
- 외부 기준값: Hyperliquid portfolio의 perpMonth(전체 기간이면 perpAllTime도) 거래량(vlm), 자산 이력(accountValue·pnl)과 원장 기록.
- 받지 못한 값은 N/A로 적고 0으로 채우지 않는다.

심각도
- P0: 보안(주소·비밀 노출) 또는 여러 지갑에서 틀린 숫자를 정상처럼 보여 줌
- P1: 숫자가 틀렸는데 화면이 알리지 않음, 또는 앱이 멈춤
- P2: 한계를 알리긴 하지만 표시가 부정확함
- P3: 문구·문서
- 한계(표시됨): 데이터가 모자란 것을 화면이 정확히 알려 줌. 결함이 아니다.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.analytics.equity import analyze_drawdown, build_series, classify_ledger, reconcile_flows  # noqa: E402
from src.analytics.pnl import ZERO, positions_match, signed_size, summarize, to_decimal  # noqa: E402
from src.database.storage import Storage  # noqa: E402
from src.hyperliquid.client import HyperliquidClient, mask_address  # noqa: E402
from src.hyperliquid.collector import (  # noqa: E402
    DAY_MS, RULE_DAYS, account_start_ms, snapshot_to_dict, sync_wallet_window,
)
from src.utils import to_json_text  # noqa: E402

LOOKBACK_DAYS: int | None = 30  # None = 전체 기간(v0.3.1)
VOLUME_TOLERANCE = Decimal("0.001")  # 0.1%
EVIDENCE_DIR = ROOT / "data" / "qa"


def _rel(path: Path) -> str:
    """보고서에 적을 원본 폴더(저장소 기준 상대 경로). 전에는 `data/qa`로 고정돼 Day 14·17 위치와 달랐다."""
    try:
        return str(Path(path).resolve().relative_to(ROOT))
    except ValueError:
        return str(path)


def parse_days(text: str) -> int | None:
    """--days 값: 숫자(30·90) 또는 all(전체 기간 → None)."""
    return None if text == "all" else int(text)


def period_name() -> str:
    return "계정 첫 기록부터" if LOOKBACK_DAYS is None else f"{LOOKBACK_DAYS}일"


def utc(ms: int | None) -> str:
    if ms is None:
        return "N/A"
    return datetime.fromtimestamp(ms / 1000, tz=timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def is_spot(coin: str) -> bool:
    # 앱의 market_type과 따로 적는다(독립 재계산).
    return coin.startswith("@") or "/" in coin


def merged_fills(data: dict) -> list[dict]:
    seen, out = set(), []
    for f in (data.get("userFillsByTime") or []) + (data.get("userTwapSliceFillsByTime") or []):
        key = (f.get("tid"), f.get("oid"))
        if key not in seen:
            seen.add(key)
            out.append(f)
    return sorted(out, key=lambda f: f.get("time") if isinstance(f.get("time"), int) else 0)


def independent_totals(fills: list[dict], funding: list[dict], start: int, end: int) -> dict:
    """앱 코드 없이 원본에서 바로 더한 값. 형식이 이상한 기록은 따로 센다."""
    out = {"closed": ZERO, "fee_usdc": ZERO, "fee_other": {}, "funding": ZERO, "volume": ZERO, "fills": 0, "bad": 0}
    for f in fills:
        t = f.get("time")
        if not isinstance(t, int) or not start <= t <= end:
            out["bad"] += 0 if isinstance(t, int) else 1
            continue
        if f.get("side") not in ("B", "A") or any(f.get(k) is None for k in ("px", "sz", "closedPnl", "fee", "coin")):
            out["bad"] += 1
            continue
        if is_spot(f["coin"]):
            continue
        out["fills"] += 1
        out["closed"] += Decimal(f["closedPnl"])
        out["volume"] += Decimal(f["px"]) * Decimal(f["sz"])
        if f.get("feeToken") == "USDC":
            out["fee_usdc"] += Decimal(f["fee"])
        else:
            token = f.get("feeToken") or "?"
            out["fee_other"][token] = out["fee_other"].get(token, ZERO) + Decimal(f["fee"])
    for e in funding:
        t = e.get("time")
        if isinstance(t, int) and start <= t <= end and e.get("delta", {}).get("usdc") is not None:
            out["funding"] += Decimal(e["delta"]["usdc"])
    out["net"] = out["closed"] - out["fee_usdc"] + out["funding"]
    return out


def fee_semantics(fills: list[dict]) -> tuple[int, Decimal | None, Decimal | None]:
    """코인별 0→열림→0 왕복에서 두 가정의 평균 오차. (왕복 수, '수수료 전' 오차, '수수료 후' 오차)"""
    cycles, err_gross, err_net = 0, ZERO, ZERO
    by_coin: dict[str, list[dict]] = {}
    for f in fills:
        if not is_spot(f["coin"]):
            by_coin.setdefault(f["coin"], []).append(f)
    for coin_fills in by_coin.values():
        cycle = None
        prev_end = None
        for f in coin_fills:
            start = to_decimal(f["startPosition"])
            q = signed_size(f)
            end = start + q
            if prev_end is not None and not positions_match(start, prev_end):
                cycle = None  # 앞 체결과 포지션이 안 이어짐 = 빠진 체결이 있는 왕복은 쓰지 않는다
            prev_end = end
            if positions_match(start, ZERO):
                cycle = {"cash": ZERO, "closed": ZERO, "fee": ZERO, "n": 0}
            if cycle is None:
                continue
            if start != 0 and end != 0 and (start > 0) != (end > 0):
                cycle = None
                continue
            cycle["cash"] += -q * to_decimal(f["px"])
            cycle["closed"] += to_decimal(f["closedPnl"])
            cycle["n"] += 1
            if f.get("feeToken") == "USDC":
                cycle["fee"] += to_decimal(f["fee"])
            if positions_match(end, ZERO):
                c, cycle = cycle, None
                if c["n"] >= 2 and c["fee"] > 0:
                    cycles += 1
                    err_gross += abs(c["closed"] - c["cash"])
                    err_net += abs(c["closed"] - (c["cash"] - c["fee"]))
    if not cycles:
        return 0, None, None
    return cycles, err_gross / cycles, err_net / cycles


def case_evidence(data: dict, fills: list[dict], flows) -> dict:
    """이 지갑이 어떤 사례를 담고 있는지 원본에서 센 값."""
    perp = [f for f in fills if not is_spot(f["coin"])]
    reversals = 0
    for f in perp:
        start = to_decimal(f["startPosition"])
        end = start + signed_size(f)
        if not positions_match(start, ZERO) and not positions_match(end, ZERO) and (start > 0) != (end > 0):
            reversals += 1
    state = data.get("clearinghouseState") or {}
    return {
        "perp_fills": sum(1 for f in perp if ":" not in f["coin"]),
        "hip3_fills": sum(1 for f in perp if ":" in f["coin"]),
        "spot_fills": len(fills) - len(perp),
        "twap_fills": len(data.get("userTwapSliceFillsByTime") or []),
        "rebate_fills": sum(1 for f in fills if Decimal(f["fee"]) < 0),
        "reversal_fills": reversals,
        "liquidation_fills": sum(1 for f in fills if f.get("liquidation")),
        "open_positions": len(state.get("assetPositions") or []),
        "funding_records": len(data.get("userFunding") or []),
        "deposits": sum(1 for f in flows if f.kind == "deposit"),
        "withdrawals": sum(1 for f in flows if f.kind == "withdraw"),
        "transfers": sum(1 for f in flows if f.kind not in ("deposit", "withdraw")),
    }


def check(checks: list, name: str, expected: str, actual: str, ok: bool | None, severity: str | None = None) -> None:
    """ok=True 통과, ok=False 결함(severity), ok=None 한계(표시됨)."""
    checks.append({"name": name, "expected": expected, "actual": actual, "ok": ok, "severity": severity})


def refetch_check(first, new_records: int, before: dict, after: dict) -> tuple[str, str, bool | None, str | None]:
    """다시 받기 점검의 (기대값, 실제값, 결과, 심각도).

    처음 수집이 다 됐으면 다시 받아도 새 기록 0, 건수 그대로여야 한다(중복 저장·누락 없음).
    처음 수집이 상한 등으로 멈췄으면(complete=False) 다시 받을 때 빠진 부분을 이어받는 게 설계다.
    그때는 건수가 줄지만 않으면 한계(표시됨)로 본다(Day 14 QA: 빈 저장소에서 체결 10만 건 지갑).
    """
    actual = f"새 기록 {new_records}, 건수 {'같음' if before == after else '다름'}"
    if first.is_complete:
        ok = new_records == 0 and before == after
        return "새 기록 0, 건수 같음", actual, ok, None if ok else "P1"
    grew = all(after[k] >= before[k] for k in before)
    expected = "처음 수집이 멈췄으므로 빠진 부분을 이어받음(건수가 줄지 않음)"
    return expected, actual + (" → 이어받음" if grew else " → 건수가 줄었음"), None if grew else False, None if grew else "P1"


def check_wallet(client, store, sample_id: str, category: str, address: str, as_of_ms: int,
                 on_progress=None) -> dict:
    """on_progress(단계, 데이터 이름, 요청 수, 받은 건수): 진행 막대용(Day 17). 단계는 "first" | "again"."""
    started = time.time()
    snap = sync_wallet_window(client, store, address, days=LOOKBACK_DAYS, now_ms=as_of_ms,
                              on_progress=(lambda n, p, c: on_progress("first", n, p, c)) if on_progress else None)
    elapsed = time.time() - started
    data = snap.data
    fills, funding = merged_fills(data), data.get("userFunding") or []
    checks: list[dict] = []

    # 원본 증거: 받은 그대로 저장하고 지문만 보고서에 적는다
    raw_text = to_json_text(snapshot_to_dict(snap), indent=None)
    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
    EVIDENCE_DIR.mkdir(parents=True, exist_ok=True)
    (EVIDENCE_DIR / f"{sample_id}.json").write_text(raw_text, encoding="utf-8")

    # 1. 수집 완전성
    cov_issues = [f"{c.name}: {i}" for c in snap.coverage for i in c.issues]
    for name, message in snap.errors.items():
        check(checks, "수집", "모든 API 응답 받음", f"{name} 실패: {message}", False, "P1")
    check(checks, "수집 완전성", f"{period_name()} 구간 전부 받음",
          "전부 받음" if snap.is_complete else "일부 빠짐 → 화면에 '일부 데이터 빠짐' 경고: " + " / ".join(cov_issues),
          True if snap.is_complete else None)

    # 2. 정렬·구간·중복
    times = [f["time"] for f in fills]
    dup = sum(v - 1 for v in Counter((f.get("tid"), f.get("oid")) for f in fills).values() if v > 1)
    outside = sum(1 for t in times if not snap.start_ms <= t <= snap.end_ms)
    ok = times == sorted(times) and not dup and not outside
    check(checks, "정렬·구간·중복", "시간순, 구간 밖 0, (tid,oid) 중복 0",
          f"시간순 {'예' if times == sorted(times) else '아니오'}, 구간 밖 {outside}, 중복 {dup}", ok, None if ok else "P1")

    # 3. 같은 구간 다시 받기
    again = sync_wallet_window(client, store, address, days=LOOKBACK_DAYS, now_ms=as_of_ms,
                               on_progress=(lambda n, p, c: on_progress("again", n, p, c)) if on_progress else None)
    keys = ("userFillsByTime", "userFunding", "userNonFundingLedgerUpdates")
    again_new = sum(c.new_records for s in (again, again.recent) if s is not None for c in s.coverage)
    check(checks, "다시 받기(중복 수집)", *refetch_check(
        snap, again_new,
        {k: len(data.get(k) or []) for k in keys}, {k: len(again.data.get(k) or []) for k in keys}))

    # 4. 기록 형식(이상한 side·빠진 필드)
    perf = summarize(fills, funding, snap.start_ms, snap.end_ms, snap.is_complete)
    check(checks, "기록 형식", "이상한 기록 0건", f"{perf.invalid_count}건 {dict(perf.invalid_records) or ''}".strip(),
          True if not perf.invalid_count else None)

    # 5. 독립 재계산 (앱 summarize vs 이 파일의 직접 합계)
    ind = independent_totals(fills, funding, snap.start_ms, snap.end_ms)
    pairs = [
        ("실현손익 closedPnl (Perp+HIP-3)", ind["closed"], perf.perp_closed_pnl),
        ("USDC 수수료 (Perp+HIP-3)", ind["fee_usdc"], perf.perp_fees_usd),
        ("펀딩비", ind["funding"], perf.funding_net),
        ("거래량 (Perp+HIP-3)", ind["volume"], perf.perp_volume),
        ("순실현손익", ind["net"], perf.perp_net_realized),
    ]
    for name, expected, actual in pairs:
        check(checks, f"독립 재계산: {name}", f"{expected:,.6f}", f"{actual:,.6f}", expected == actual, None if expected == actual else "P1")
    other_ok = ind["fee_other"] == perf.perp_fees_other
    check(checks, "독립 재계산: USDC 아닌 수수료(따로 둠)", str(ind["fee_other"] or "없음"), str(perf.perp_fees_other or "없음"),
          other_ok, None if other_ok else "P1")

    # 6. 합계 일치
    coin_sum = sum((c.net for c in perf.coins if c.market != "spot"), ZERO)
    day_sum = sum((d.net for d in perf.daily), ZERO)
    ok = coin_sum == perf.perp_net_realized == day_sum
    check(checks, "합계 일치", "코인별 = 날짜별 = 전체", f"{coin_sum:,.2f} / {day_sum:,.2f} / {perf.perp_net_realized:,.2f}",
          ok, None if ok else "P1")

    # 7. 공식 거래량 대조
    portfolio = dict(data["portfolio"]) if data.get("portfolio") else {}
    if "perpMonth" in portfolio:
        official = to_decimal(portfolio["perpMonth"].get("vlm", "0"))
        hist = portfolio["perpMonth"].get("pnlHistory") or []
        lo, hi = (hist[0][0], hist[-1][0]) if hist else (snap.start_ms, snap.end_ms)
        # 공식 구간 그대로 저장소에서 읽는다(30일 구간보다 몇 시간 일찍 시작할 수 있음)
        span = merged_fills({k: store.load_records(snap.address, k, lo, hi) for k in ("userFillsByTime", "userTwapSliceFillsByTime")})
        ours = sum((Decimal(f["px"]) * Decimal(f["sz"]) for f in span if not is_spot(f["coin"])), ZERO)
        expected = f"공식 {official:,.2f} ±0.1% ({utc(lo)} ~ {utc(hi)})"
        if official == 0:
            check(checks, "공식 30일 거래량", expected, f"우리 {ours:,.2f}", ours == 0, None if ours == 0 else "P1")
        else:
            diff = ours / official - 1
            actual = f"우리 {ours:,.2f} ({diff * 100:+.4f}%)"
            if abs(diff) <= VOLUME_TOLERANCE:
                check(checks, "공식 30일 거래량", expected, actual, True)
            elif not snap.is_complete:
                check(checks, "공식 30일 거래량", expected, actual + " → 화면에 '일부 빠짐' 표시", None)
            else:
                check(checks, "공식 30일 거래량", expected, actual + " (완전하다고 표시됨)", False, "P1")
    else:
        check(checks, "공식 30일 거래량", "portfolio perpMonth 있음", "N/A (받지 못함)", None)

    # 7-2. (전체 기간) 공식 전체 기간 거래량 대조. 아래 끝 없이 받은 체결 전부, 위 끝은 공식 기록 마지막 시각까지(v0.3.1)
    all_short = False
    if snap.all_time and snap.recent is not None:
        body = portfolio.get("perpAllTime") or {}
        if "vlm" in body:
            official = to_decimal(body["vlm"])
            hist = body.get("pnlHistory") or []
            hi = hist[-1][0] if hist else snap.end_ms
            ours = sum((Decimal(f["px"]) * Decimal(f["sz"]) for f in fills if not is_spot(f["coin"]) and f["time"] <= hi), ZERO)
            expected = f"공식 {official:,.2f} ±0.1% (~ {utc(hi)})"
            diff = ours / official - 1 if official else None
            actual = f"우리 {ours:,.2f}" + (f" ({diff * 100:+.4f}%)" if diff is not None else "")
            all_short = diff is not None and diff < -VOLUME_TOLERANCE
            if diff is None:
                check(checks, "공식 전체 기간 거래량", expected, actual, ours == 0, None if ours == 0 else "P1")
            elif abs(diff) <= VOLUME_TOLERANCE:
                check(checks, "공식 전체 기간 거래량", expected, actual, True)
            elif not snap.is_complete:
                check(checks, "공식 전체 기간 거래량", expected, actual + " → 화면에 '일부 빠짐' 표시", None)
            else:
                check(checks, "공식 전체 기간 거래량", expected, actual + " (완전하다고 표시됨)", False, "P1")
        else:
            check(checks, "공식 전체 기간 거래량", "portfolio perpAllTime vlm 있음", "N/A (받지 못함) → 화면에 '맞춰 보지 못했습니다'", None)

    # 8. 수수료 의미 (closedPnl = 수수료 전)
    cycles, err_gross, err_net = fee_semantics(fills)
    if cycles:
        ok = err_gross < err_net
        check(checks, "closedPnl은 수수료 전", "'수수료 전' 가정 오차 < '수수료 후' 가정 오차",
              f"왕복 {cycles}개: 전 ${err_gross:,.2f} / 후 ${err_net:,.2f}", ok, None if ok else "P1")
    else:
        check(checks, "closedPnl은 수수료 전", "비교할 왕복 있음", "N/A (끊김 없는 왕복 없음)", True)

    # 9. 입출금 대조 (같은 시간 범위). 30일보다 길면 앱처럼 그 앞을 전체 기간 기록(일주일 간격)으로 잇는다(v0.3.0).
    # 전체 기간은 금액 0인 첫 자산 기록보다 앞 첫 입금까지 센다(v0.3.1)
    since = snap.start_ms if snap.days > RULE_DAYS else None
    total = build_series(data["portfolio"], "total", since) if data.get("portfolio") else None
    perp = build_series(data["portfolio"], "perp", since) if data.get("portfolio") else None
    flows = [classify_ledger(e, snap.address) for e in data.get("userNonFundingLedgerUpdates") or []]
    flow_check = (reconcile_flows(total, flows, ledger_from_ms=snap.start_ms, from_account_start=snap.all_time)
                  if total else None)  # 원장 받은 구간만 (Day 16)
    if flow_check:
        tol = max(Decimal("1"), abs(flow_check.implied) * Decimal("0.0001"))
        expected = f"자산이력 {flow_check.implied:,.2f} = 원장 ±{tol:,.2f} ({utc(flow_check.start_ms)} ~ {utc(flow_check.end_ms)})"
        actual = f"원장 {flow_check.ledger:,.2f} (차이 {flow_check.difference:,.2f})"
        if abs(flow_check.difference) <= tol:
            check(checks, "입출금 대조", expected, actual, True)
        elif snap.all_time:
            # v0.3.1: 전체 기간 화면은 차이가 있으면 늘 경고하고 이유는 확인하지 못했다고 말한다(스테이킹으로 짐작하지 않음)
            check(checks, "입출금 대조", expected, actual + " → 화면에 '차이가 있습니다 … 이유는 확인하지 못했습니다' 경고", None)
        elif any(f.kind == "cStakingTransfer" for f in flows):
            # Day 16: 하위 계정 이체는 대조 구간을 맞추자 맞았다. 알려진 한계는 HYPE 스테이킹 쪽(원인 미확인)뿐
            check(checks, "입출금 대조", expected, actual + " → 스테이킹 안내·대조 경고 표시", None)
        else:
            check(checks, "입출금 대조", expected, actual + " (경고 없음)", False, "P1")
    else:
        check(checks, "입출금 대조", "자산 표본 2개 이상", "N/A (표본 부족)", None)

    # 10. 원장 종류
    unknown = sorted({f.kind for f in flows if f.direction == "unknown"})
    check(checks, "원장 종류", "판단 못 한 종류 0", ", ".join(unknown) or "0", not unknown, None if not unknown else "P2")

    # 11. 낙폭 (관측값, N/A·일부 구간 구분)
    dd = {}
    for scope, series in (("perp", perp), ("total", total)):
        d = analyze_drawdown(series, snap.start_ms, snap.end_ms) if series else None
        dd[scope] = d
        if d is None:
            check(checks, f"낙폭({scope})", "자산 이력 있음", "N/A (받지 못함)", None)
        else:
            amount = "N/A" if d.amount is None else f"${d.amount:,.2f}"
            pct = "N/A" if d.pct is None else f"{d.pct * 100:.2f}%" + (" (일부)" if d.pct_partial else "")
            check(checks, f"낙폭({scope})", "표본 2개 이상이면 값, 아니면 N/A · 구간 표시",
                  f"{amount} / {pct} · {d.period_label} · 표본 {len(series.points)}개", True)

    # 12. (90일) 최근 30일 스냅숏이 긴 기간 결과의 같은 구간과 같은 기록인지, 첫 체결이 늦으면 화면이 알리는지
    if snap.recent is not None:
        rec = snap.recent
        same = all(
            json.dumps([r for r in (data.get(k) or []) if rec.start_ms <= r["time"] <= rec.end_ms], sort_keys=True)
            == json.dumps(rec.data.get(k) or [], sort_keys=True)
            for k in ("userFillsByTime", "userTwapSliceFillsByTime", "userFunding", "userNonFundingLedgerUpdates")
        ) and rec.end_ms == snap.end_ms and rec.data.get("portfolio") == data.get("portfolio")
        check(checks, "최근 30일 = 긴 기간의 같은 구간", "기록·끝 시각·자산 이력 같음", "같음" if same else "다름",
              same, None if same else "P1")
        # 앱과 같은 기준: 계정 자산 기록이 늦게 시작하면 그 날짜, 아니면 일반 체결(TWAP 조각은 더 앞까지 올 수 있음, W05)
        periods = dict(data.get("portfolio") or [])
        starts = [t for n in ("allTime", "perpAllTime") for t, _ in (periods.get(n) or {}).get("accountValueHistory", [])]
        normal = [r["time"] for r in data.get("userFillsByTime") or []]
        if snap.all_time:
            # 전체 기간: 받은 데이터별 첫 기록(펀딩비·입출금이 계정 처음부터 왔는지 보이게)과, 거래량이 모자라면 화면 안내
            firsts = " · ".join(
                f"{label} {utc(min(r['time'] for r in data.get(k) or []))[:10] if data.get(k) else '-'}"
                for k, label in (("userFillsByTime", "체결"), ("userTwapSliceFillsByTime", "TWAP"),
                                 ("userFunding", "펀딩비"), ("userNonFundingLedgerUpdates", "입출금"))
            )
            check(checks, "데이터별 첫 기록", f"계정 첫 기록 {utc(snap.start_ms)[:10]}", firsts, True)
            if all_short and normal and min(normal) - snap.start_ms > 2 * DAY_MS:
                check(checks, "앞 구간 기록", f"계정 첫 기록({utc(snap.start_ms)[:10]}) 근처",
                      f"일반 체결이 {utc(min(normal))[:10]}부터 → 화면에 'Hyperliquid가 … 앞 체결을 주지 않았습니다' 안내", None)
            elif all_short:
                check(checks, "앞 구간 기록", "공식 전체 거래량과 맞음",
                      "일반 체결은 계정 처음부터인데 거래량이 모자람 → 화면에 '빠진 체결이 있습니다' 안내", None)
        elif starts and min(starts) - snap.start_ms > 2 * DAY_MS:
            check(checks, "앞 구간 기록", f"구간 시작({utc(snap.start_ms)[:10]}) 근처",
                  f"계정 자산 기록이 {utc(min(starts))[:10]}부터 → 화면에 '자산 기록은 …부터 시작합니다' 안내", None)
        elif normal and min(normal) - snap.start_ms > 2 * DAY_MS:
            check(checks, "앞 구간 기록", f"구간 시작({utc(snap.start_ms)[:10]}) 근처",
                  f"일반 체결이 {utc(min(normal))[:10]}부터 → 화면에 '구분할 수 없습니다' 안내", None)
        n_coarse = sum(1 for p in (perp.points if perp else []) if perp.coarse_until_ms and p.time_ms < perp.coarse_until_ms)
        check(checks, "30일보다 앞 자산 기록", "전체 기간 기록을 이어 붙임(일주일 간격)",
              f"{n_coarse}개 · 간격 약 {round(perp.coarse_step_ms / DAY_MS) if perp and perp.coarse_step_ms else '-'}일", True)

    if snap.all_time and snap.recent is None:
        check(checks, "전체 기간", "계정 기록이 30일 안이면 최근 30일과 같음",
              f"계정 첫 기록 {utc(account_start_ms(data))[:10]} → 최근 30일과 같음 (화면 안내)", True)

    return {
        "id": sample_id,
        "category": category,
        "wallet": mask_address(snap.address),
        "start_ms": snap.start_ms,
        "end_ms": snap.end_ms,
        "complete": snap.is_complete,
        "seconds": round(elapsed, 1),
        "requests": sum(c.pages for s in (snap, snap.recent) if s is not None for c in s.coverage),  # 최근 30일 + 그 앞
        "fills": len(fills),
        "orders": perf.orders,
        "closed_positions": perf.closed_positions,
        "net_realized": perf.perp_net_realized,
        "evidence": case_evidence(data, fills, flows),
        "digest": digest[:16],
        "drawdown": dd,
        "checks": checks,
    }


def verdict(r: dict) -> str:
    fails = [c for c in r["checks"] if c["ok"] is False]
    if fails:
        return "결함 " + ", ".join(sorted({c["severity"] for c in fails}))
    return "한계 표시" if any(c["ok"] is None for c in r["checks"]) else "통과"


def money(value: Decimal | None, complete: bool = True) -> str:
    if value is None:
        return "N/A"
    text = f"{'-' if value < 0 else ''}${abs(value):,.0f}"
    return text if complete else text + " (불완전)"


def write_report(results: list[dict], path: Path) -> None:
    counts = Counter(verdict(r).split()[0] for r in results)
    defects = [(r["id"], c) for r in results for c in r["checks"] if c["ok"] is False]
    blocking = [d for d in defects if d[1]["severity"] in ("P0", "P1")]
    lines = [
        "## 실지갑 검증 (자동 생성)",
        "",
        f"- 기준 시각(as-of): 지갑마다 받기 직전 · {utc(min(r['end_ms'] for r in results))} ~ "
        f"{utc(max(r['end_ms'] for r in results))} · "
        + ("구간은 계정 첫 기록부터 각 기준 시각까지 (전체 기간)" if LOOKBACK_DAYS is None else f"구간은 각 기준 시각 앞 {LOOKBACK_DAYS}일"),
        f"- 지갑 {len(results)}개 · 통과 {counts.get('통과', 0)} · 한계 표시 {counts.get('한계', 0)} · 결함 {counts.get('결함', 0)}",
        f"- 자동 점검에서 나온 결함: {len(defects)}건 (P0·P1 {len(blocking)}건)",
        "- 원본 지문: 받은 원본 전체(JSON)의 sha256 앞 16자리. 원본 파일은 "
        f"`{_rel(EVIDENCE_DIR)}/W??.json`(git 제외)에 있다.",
        "",
        f"| ID | 분류 | 지갑 | 구간(UTC) | 완전 | 체결 / 주문 / 닫힌 포지션 | {'전체' if LOOKBACK_DAYS is None else f'{LOOKBACK_DAYS}일'} 순실현 | 낙폭 Perp / 전체 | 결과 |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        dd = []
        for scope in ("perp", "total"):
            d = r["drawdown"][scope]
            dd.append("N/A" if d is None or d.amount is None else money(-d.amount) + ("" if d.period_complete else " (일부)"))
        lines.append(
            f"| {r['id']} | {r['category']} | {r['wallet']} | {utc(r['start_ms'])[:10]} ~ {utc(r['end_ms'])[:16]} | "
            f"{'예' if r['complete'] else '아니오'} | {r['fills']:,} / {r['orders']:,} / {r['closed_positions']:,} | "
            f"{money(r['net_realized'], r['complete'])} | {' / '.join(dd)} | {verdict(r)} |"
        )
    lines += ["", "### 사례 증거 (원본에서 센 건수)", "",
              "| ID | Perp | HIP-3 | 현물 | TWAP | 리베이트 | 포지션 반전 | 청산 | 열린 포지션 | 펀딩 기록 | 입금 / 출금 / 이동 | 원본 지문 |",
              "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |"]
    for r in results:
        e = r["evidence"]
        lines.append(
            f"| {r['id']} | {e['perp_fills']:,} | {e['hip3_fills']:,} | {e['spot_fills']:,} | {e['twap_fills']:,} | {e['rebate_fills']:,} | "
            f"{e['reversal_fills']:,} | {e['liquidation_fills']:,} | {e['open_positions']} | {e['funding_records']:,} | "
            f"{e['deposits']} / {e['withdrawals']} / {e['transfers']} | `{r['digest']}` |"
        )
    lines += ["", "### 지갑별 점검 (기대값 / 실제값)", ""]
    for r in results:
        lines += [f"#### {r['id']} · {r['category']} · {r['wallet']}", "",
                  f"구간 {utc(r['start_ms'])} ~ {utc(r['end_ms'])} · 요청 {r['requests']}번 · {r['seconds']}초", "",
                  "| 점검 | 기대값 | 실제값 | 결과 |", "| --- | --- | --- | --- |"]
        for c in r["checks"]:
            mark = "통과" if c["ok"] else ("한계(표시됨)" if c["ok"] is None else f"결함 {c['severity']}")
            lines.append(f"| {c['name']} | {c['expected']} | {c['actual']} | {mark} |")
        lines.append("")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    global EVIDENCE_DIR, LOOKBACK_DAYS
    parser = argparse.ArgumentParser(description="실지갑 분석 독립 점검")
    parser.add_argument("wallets", type=Path, help='[{"category": "설명", "address": "0x..."}, ...]')
    parser.add_argument("report", type=Path)
    parser.add_argument("--evidence-dir", type=Path, default=EVIDENCE_DIR, help="원본을 저장할 폴더 (git 제외 위치)")
    parser.add_argument("--db", type=Path, default=None, help="저장소 파일. 기본은 앱과 같은 data/pioneer.db")
    parser.add_argument("--progress", type=Path, default=None,
                        help='진행률을 적을 JSON 파일({"percent", "step", "status"}, 진행 막대용)')
    parser.add_argument("--days", type=parse_days, default=LOOKBACK_DAYS,
                        help="조회 기간: 30 또는 90(v0.3.0), all = 계정 첫 기록부터(v0.3.1)")
    args = parser.parse_args()
    EVIDENCE_DIR, LOOKBACK_DAYS = args.evidence_dir, args.days
    wallets = json.loads(args.wallets.read_text(encoding="utf-8"))
    out = args.report
    client, store = HyperliquidClient(), Storage(args.db)
    results = []

    def write_progress(percent: float, step: str, status: str = "running") -> None:
        if args.progress:
            tmp = args.progress.with_suffix(".tmp")
            tmp.write_text(json.dumps({"percent": round(percent, 1), "step": step, "status": status},
                                      ensure_ascii=False), encoding="utf-8")
            tmp.replace(args.progress)

    labels = {"userFillsByTime": "체결", "userTwapSliceFillsByTime": "TWAP", "userFunding": "펀딩비",
              "userNonFundingLedgerUpdates": "입출금", "clearinghouseState": "계좌", "portfolio": "자산 이력"}
    for i, w in enumerate(wallets, 1):
        sample_id = f"W{i:02d}"
        print(f"[{sample_id}] {w['category']} {mask_address(w['address'])} ...", flush=True)
        as_of_ms = (int(time.time() * 1000) // 60_000) * 60_000  # 이 지갑을 받기 직전(분 단위)

        def progress(phase, name, pages, count, i=i, sample_id=sample_id):
            # 지갑 하나 = 1칸. 첫 조회는 칸의 0~60%(체결 요청 40번 기준, 전체 기간은 80번), 다시 받기는 60~100%
            frac = min(pages / (80 if LOOKBACK_DAYS is None else 40), 1.0) if name == "userFillsByTime" else 0.0
            inner = 0.6 * frac if phase == "first" else 0.6 + 0.4 * frac
            tag = "첫 조회" if phase == "first" else "다시 받기"
            extra = f" · 요청 {pages}번 · {count:,}건" if pages else ""
            write_progress(100 * (i - 1 + inner) / len(wallets), f"{sample_id} ({i}/{len(wallets)}) {tag} · {labels.get(name, name)}{extra}")

        r = check_wallet(client, store, sample_id, w["category"], w["address"], as_of_ms, on_progress=progress)
        results.append(r)
        print(f"    {verdict(r)} · 체결 {r['fills']:,} · {r['seconds']}초", flush=True)
        write_progress(100 * i / len(wallets), f"{sample_id} 끝 · {verdict(r)}")
    store.close()
    write_report(results, out)
    print(f"보고서: {out}")
    bad = [r for r in results if verdict(r).startswith("결함")]
    write_progress(100, f"끝 · 결함 {len(bad)}개 지갑 · 보고서 {out.name}", "done" if not bad else "failed")
    return 0 if all(not verdict(r).startswith("결함") for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
