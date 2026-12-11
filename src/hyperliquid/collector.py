"""지갑 하나의 원본 데이터를 모은다.

시간 구간 데이터(체결·펀딩비·입출금)는 한 번에 최대 2,000건/500건만, 그것도 구간의 오래된 쪽부터 온다.
꽉 찬 응답의 가장 늦은 시각은 기록이 일부만 왔을 수 있어, 그 시각부터 다시 받고 경계에서 다시 온 기록은
중복으로 빼낸다(startTime·endTime 모두 그 시각을 포함).

Day 15: 요청 상한에 닿아도 빠지는 쪽이 오래된 쪽이 되게 최근 기록부터 받는다(collect_recent_first).

빠진 데이터를 채워 넣지 않는다. 끝까지 못 받았으면 complete=False와 이유(issues)를 남긴다.

Day 4: 받은 기록과 "빠짐없이 받은 구간"을 SQLite에 저장한다. 다시 조회할 때는
저장된 구간을 건너뛰고 빈 구간(보통 마지막 조회 이후)만 받는다.

v0.3.0: 30일보다 긴 기간(90일)은 sync_wallet_window가 최근 30일을 먼저 받고 그 앞을 이어 받는다.
최근 30일 스냅숏(recent)은 프랍펌 규칙 적용에 그대로 쓴다. 공식 거래량 대조는 늘 공식 30일 구간끼리 한다.

v0.3.1: 전체 기간(days=None)은 최근 30일을 먼저 받고 그 앞을 계정 맨 처음까지 이어 받는다. 실측(2026-11-30, 지갑 4개):
첫 입금·체결이 전체 기간 자산 기록의 첫 점보다 0~6일 앞서서, 자산 기록 첫 시각이 아니라 시각 0부터 받는다.
펀딩비·입출금은 계정 첫 기록부터 받아졌다(입출금 합계 = 자산 기록으로 본 입출금, 차이 $1~10). 체결은 지갑마다
옛날 것을 안 줄 수 있어서 공식 전체 기간 거래량(perpAllTime vlm)과 맞춰 본다. 앞 구간은 요청 상한을 따로 둔다.
"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from decimal import Decimal
from typing import Any, Callable

from src.database.storage import Storage, canonical_json, merge_intervals, missing_intervals
from src.hyperliquid.client import (
    FILLS_PAGE_LIMIT,
    TIME_RANGE_PAGE_LIMIT,
    HyperliquidAPIError,
    HyperliquidClient,
    normalize_address,
)
from src.utils import format_ms

DAY_MS = 24 * 60 * 60 * 1000

# 프랍펌 규칙 적용·공식 거래량(perpMonth) 대조에 쓰는 기간. 더 긴 기간을 봐도 이 구간은 따로 남긴다(v0.3.0).
RULE_DAYS = 30

# 방금 생긴 기록은 API에 늦게 잡힐 수 있어, 마지막 5분은 "받은 구간"으로 확정하지 않는다.
# 다음 조회 때 다시 받아 보고, 이미 있는 기록은 중복으로 걸러진다.
SETTLE_MS = 5 * 60 * 1000

# 그때그때 새로 받는 보조 정보(v0.2.3 스테이킹). 실패해도 snapshot.is_complete에는 넣지 않는다.
OPTIONAL_SOURCES = {"delegatorSummary", "delegatorHistory"}

# 데이터별 1회 응답 한도
TIME_RANGE_SOURCES = {
    "userFillsByTime": FILLS_PAGE_LIMIT,
    "userTwapSliceFillsByTime": FILLS_PAGE_LIMIT,
    "userFunding": TIME_RANGE_PAGE_LIMIT,
    "userNonFundingLedgerUpdates": TIME_RANGE_PAGE_LIMIT,
}

# 무한 반복을 막는 요청 횟수 상한.
# 실측(2026-11-29): 문서에는 체결이 최근 1만 건까지만 있다고 돼 있지만, 실제로는 더 오래된 체결도
# 온전히 받아졌다(4만 5천 건 지갑의 거래량이 공식 집계와 일치). 대신 지갑마다 가장 오래된 체결 시점이
# 있어 그 이전은 못 받는데, 이는 official_volume_gap()의 공식 거래량 대조로 잡는다. 30일에 수만 건을
# 거래하는 지갑도 있어 체결은 40번(가중치 최대 약 4,800 = 5분 남짓)까지 받는다. 최근 기록부터 받으므로
# 상한에 닿으면 오래된 쪽이 빠진다(Day 15, collect_recent_first).
# 펀딩비는 코인 수 × 시간마다 쌓여 많을 수 있어 넉넉히 둔다(500 × 60 = 30,000건).
MAX_PAGES = {
    "userFillsByTime": 40,
    "userTwapSliceFillsByTime": 40,
    "userFunding": 60,
    "userNonFundingLedgerUpdates": 60,
}

# 전체 기간 보기(v0.3.1)의 상한. 최근 30일과 그 앞(계정 처음까지)이 나눠 쓰고, 최근 30일이 먼저 쓴다.
# 실지갑 W05: 최근 30일만 체결 10만 건이 넘어 30일 상한(40번)으로는 30일 안쪽이 비었다 → 전체 기간이면 최근 30일부터
# 이 상한으로 채운다. Hyperliquid는 지갑마다 약 10만 건 지점보다 옛날 체결을 빈 응답으로 줘서(Day 7·15 실측)
# 체결은 그만큼 받을 수 있게 100번(다 받는 데 약 75번, 다 쓰면 가중치 약 12,000 = 13분 남짓)으로 둔다.
# 펀딩비는 2년 넘게 여러 코인을 들고 있던 지갑이면 많다.
ALL_TIME_MAX_PAGES = {
    "userFillsByTime": 100,
    "userTwapSliceFillsByTime": 100,
    "userFunding": 160,
    "userNonFundingLedgerUpdates": 60,
}
ALL_TIME_FROM_MS = 0  # 전체 기간은 계정 맨 처음부터. API는 구간의 오래된 쪽부터 주므로 빈 앞쪽은 첫 요청 한 번에 확인된다

# (데이터 이름, 지금까지 요청 횟수, 지금까지 받은 건수). 요청 횟수 0은 "시작"을 뜻한다.
ProgressFn = Callable[[str, int, int], None]


@dataclass
class RangeResult:
    items: list[dict[str, Any]]
    covered: list[tuple[int, int]]  # 빠짐없이 받은 구간들(양끝 포함)
    pages: int
    duplicates_removed: int
    stop_reason: str  # "end" | "max_pages" | "error"
    error: str | None = None
    crowded_ms: list[int] = field(default_factory=list)  # 한 시각에 한도 이상 몰려 다 받았는지 모르는 시각


@dataclass
class SourceCoverage:
    """데이터 한 종류를 얼마나 받았는지."""

    name: str
    count: int = 0
    first_ms: int | None = None
    last_ms: int | None = None
    page_limit: int | None = None
    pages: int = 0
    duplicates_removed: int = 0
    new_records: int = 0  # 이번 조회로 새로 저장된 건수
    reused: int = 0  # 이번 조회 전에 이미 저장돼 있던 구간 안 건수
    complete: bool = False
    issues: list[str] = field(default_factory=list)
    unfinished: bool = False  # 요청 상한·오류로 받지 못한 구간이 남음(다시 조회하면 이어 받음, v0.3.1)


@dataclass
class RawSnapshot:
    address: str
    fetched_at_ms: int
    start_ms: int
    end_ms: int
    data: dict[str, Any]
    coverage: list[SourceCoverage] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)
    recent: RawSnapshot | None = None  # 30일보다 긴 기간이면 같은 끝 시각의 최근 30일 스냅숏(v0.3.0)
    all_time: bool = False  # 전체 기간 보기(v0.3.1). start_ms = 계정 첫 기록. 계정이 30일 안이면 최근 30일 그대로

    @property
    def days(self) -> int:
        return round((self.end_ms - self.start_ms) / DAY_MS)

    @property
    def for_rules(self) -> RawSnapshot:
        """프랍펌 규칙 적용에 쓸 스냅숏. 기간이 30일보다 길면 최근 30일, 아니면 자기 자신."""
        return self.recent or self

    @property
    def is_complete(self) -> bool:
        # 스테이킹은 성과·판정 숫자에 쓰지 않는 보조 정보라, 그것만 실패했으면 '일부 빠짐'으로 보지 않는다(v0.2.3)
        return not (set(self.errors) - OPTIONAL_SOURCES) and all(c.complete for c in self.coverage)


def _now_ms() -> int:
    return int(time.time() * 1000)


def item_key(item: dict[str, Any]) -> str:
    """중복 판별 키. 모든 필드가 똑같은 기록만 같은 것으로 본다(서로 다른 기록을 지울 위험이 없다)."""
    return canonical_json(item)


# 최근부터 받을 때 한 구간에 담을 목표 쪽수와, 구간을 다시 나눌 기준.
# Day 15에 실지갑 체결 시각(Day 14 원본, 2천~10만 건 5개, 주소 없이 시각만)으로 규칙 7가지를 비교해 골랐다.
# 10만 건 지갑을 요청 40번에 받으면 5.7만 건, 그중 최근 4.9만 건이 끊김 없이 이어진다(예전 방식: 오래된 쪽 8만 건,
# 최근은 0). 대신 다 받는 데 요청이 52번 → 75번으로 늘고, 4.5만 건 지갑은 23번 → 27번이다. 2천 건 이하는 그대로 1번.
WINDOW_PAGES = 5  # 한 구간에 담을 목표 쪽수
WINDOW_FILL = 0.9  # 구간이 딱 한도만큼 차서 확인 요청이 한 번 더 드는 일을 줄인다
SPLIT_FACTOR = 1.5  # 구간 위쪽에 목표의 1.5배 넘게 남았다고 보이면 위쪽을 다시 나눈다


def _window_pages(budget_left: int) -> int:
    """남은 예산이 적으면 구간도 줄여 최근 쪽을 먼저 채운다."""
    return max(1, min(WINDOW_PAGES, budget_left // 2))


def collect_recent_first(
    fetch_page: Callable[[int, int], list[dict[str, Any]]],
    gaps: list[tuple[int, int]],
    page_limit: int,
    max_pages: int,
    on_page: Callable[[int, int], None] | None = None,
) -> RangeResult:
    """빈 구간들(gaps, 양끝 포함)을 가장 최근 쪽부터 받는다. 오류가 나면 그때까지 받은 것과 이유를 돌려준다.

    API는 [start, end] 구간의 오래된 쪽부터 한도만큼만 준다. 그래서
    1. 첫 요청은 빈 구간 전체로 보낸다. 덜 차서 오면 끝(가벼운 지갑은 지금처럼 요청 한 번).
    2. 꽉 차서 오면 받은 기록의 촘촘함으로 남은 양을 어림한다. 몇 쪽 안 남았으면 그대로 이어받고,
       많이 남았으면 위쪽(더 최근)을 먼저 받는다: 위쪽 절반이나 약 5쪽 분량 중 긴 쪽을 꼭대기에서 잘라 그 안을 이어받는다.
    3. 잘라 낸 구간이 다 끝나면 그 촘촘함으로 바로 아래(더 오래된) 구간 길이를 정한다(줄이지는 않고, 너무 촘촘하면 2로 나눈다).
       비어 있었으면 남은 구간 전체로 한 번에 확인해 빈 구간에 요청을 낭비하지 않는다.
    4. 꽉 찬 응답이 전부 한 시각이면 그 시각만 '모름'으로 남기고 계속 받는다.
    꽉 찬 응답의 마지막 시각은 기록이 일부만 왔을 수 있어 그 직전까지만 '받음'으로 확정하고 그 시각부터 다시 받는다.
    예산이 아주 적을 때(몇 번)는 구간 단위로만 최근 순서가 지켜진다.
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    covered: list[tuple[int, int]] = []
    crowded: list[int] = []
    duplicates = pages = 0
    # (아래 끝, 위 끝, 1ms당 기록 수 어림, 최소 구간 길이). 어림 None = 첫 요청(구간 전체).
    # 리스트 끝이 다음 차례 = 가장 최근 구간
    stack: list[tuple[int, int, float | None, int]] = [(lo, hi, None, 0) for lo, hi in sorted(gaps) if lo <= hi]

    def result(stop_reason: str, error: str | None = None) -> RangeResult:
        return RangeResult(_sorted(items), merge_intervals(covered), pages, duplicates, stop_reason, error, sorted(crowded))

    while stack:
        lo, hi, density, min_span = stack.pop()
        if density is None or density <= 0:
            win_lo = lo
        else:
            span = int(WINDOW_FILL * _window_pages(max_pages - pages) * page_limit / density)
            win_lo = max(lo, hi - max(span, min_span, 1) + 1)

        cursor, new_in_window, split = win_lo, 0, False
        while True:
            if pages >= max_pages:
                return result("max_pages")
            try:
                page = fetch_page(cursor, hi)
            except HyperliquidAPIError as exc:
                return result("error", str(exc))
            pages += 1
            for item in page:
                key = item_key(item)
                if key in seen:
                    duplicates += 1
                    continue
                seen.add(key)
                items.append(item)
                new_in_window += 1
            if on_page:
                on_page(pages, len(items))

            if len(page) < page_limit:
                covered.append((cursor, hi))
                break
            times = [item["time"] for item in page]
            first, last = min(times), max(times)
            covered.append((cursor, last - 1))
            if first == last:
                # 한 시각에 한도 이상 몰려 이어받을 수 없다. 그 시각만 비워 두고 넘어간다.
                crowded.append(last)
                if last >= hi:
                    break
                cursor = last + 1
                continue
            here = page_limit / (last - first + 1)
            if (hi - last) * here / page_limit > SPLIT_FACTOR * _window_pages(max_pages - pages):
                # 위쪽(더 최근)에 남은 게 많다 → 위쪽을 먼저, 꼭대기부터 다시 잘라 받는다
                if win_lo > lo:
                    stack.append((lo, win_lo - 1, here, 0))
                stack.append((last, hi, here, (hi - last + 1) // 2))
                split = True
                break
            cursor = last

        if not split and win_lo > lo:
            stack.append((lo, win_lo - 1, new_in_window / (hi - win_lo + 1), hi - win_lo + 1))

    return result("end")


def _sorted(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return sorted(items, key=lambda item: item.get("time", 0))


def _issues_for(result: RangeResult) -> list[str]:
    issues = []
    if result.crowded_ms:
        shown = ", ".join(format_ms(t) for t in result.crowded_ms[:3])
        more = f" 외 {len(result.crowded_ms) - 3}곳" if len(result.crowded_ms) > 3 else ""
        issues.append(f"같은 시각에 기록이 한도 이상 몰려 그 시각 기록은 다 받았는지 알 수 없음: {shown}{more}")
    if result.stop_reason == "max_pages" and result.pages == 0:
        issues.append("요청 상한을 더 최근 기록에 다 써서 이 구간은 받지 못함(다시 조회하면 이어 받음)")
    elif result.stop_reason == "max_pages":
        issues.append(f"요청 {result.pages}번 상한에 닿아 중단(최근 기록부터 받음, 오래된 쪽이 빠짐)")
    elif result.stop_reason == "error":
        issues.append(f"오류로 중단: {result.error}")
    return issues


def sync_wallet(
    client: HyperliquidClient,
    store: Storage,
    address: str,
    days: int = 30,
    now_ms: int | None = None,
    on_progress: ProgressFn | None = None,
    refresh: bool = False,
    fetched_from_ms: int | None = None,
    reuse_state_from: RawSnapshot | None = None,
    start_ms: int | None = None,
    max_pages: dict[str, int] | None = None,
    volume_period: str = "perpMonth",
) -> RawSnapshot:
    """최근 `days`일 데이터를 저장소와 맞춘 뒤 돌려준다.

    - 계좌 현황·포트폴리오: 매번 새로 받아 쌓는다. reuse_state_from을 주면 그 스냅숏의 것을 그대로 쓴다
      (두 구간을 이어 받을 때 같은 값을 쓰게, v0.3.0).
    - 체결·펀딩비·입출금: 저장소에 없는 구간만 받는다. refresh=True면 기간 전체를 다시 받는다
      (이미 있는 기록은 그대로 두고 빠진 것만 더한다). fetched_from_ms를 주면 그 시각부터 끝까지는 방금 받은
      것으로 보고 다시 받지 않는다(두 구간을 이어 받을 때, v0.3.0).
    - 한 종류가 실패해도 나머지는 계속 받고, 실패는 errors에 남긴다.
    - 전체 기간(v0.3.1): start_ms(보통 ALL_TIME_FROM_MS)를 주면 days 대신 그 시각부터 받는다. max_pages로 요청 상한을,
      volume_period="perpAllTime"으로 공식 전체 기간 거래량 대조를 고른다.
    """
    address = normalize_address(address)
    end_ms = int(now_ms if now_ms is not None else _now_ms())
    # 조회 시각부터 적는다(보관 기간 14일의 기준, v0.3.2). 무엇이든 읽고 저장하기 전에 적어야, 같은 순간 지우기가
    # 돌아도 이 지갑을 지우지 않거나(시각이 먼저 적힘) 다 지운 뒤에 처음부터 받는다.
    store.touch_wallet(address, end_ms)
    if start_ms is None:
        start_ms = end_ms - days * DAY_MS
    pages_cap = max_pages or MAX_PAGES
    settled_end = end_ms - SETTLE_MS

    data: dict[str, Any] = {}
    errors: dict[str, str] = {}

    for name, fetch in (("clearinghouseState", client.clearinghouse_state), ("portfolio", client.portfolio),
                        ("delegatorSummary", client.delegator_summary), ("delegatorHistory", client.delegator_history)):
        if reuse_state_from is not None:
            data[name] = reuse_state_from.data.get(name)
            if name in reuse_state_from.errors:
                errors[name] = reuse_state_from.errors[name]
            continue
        if on_progress:
            on_progress(name, 0, 0)
        try:
            data[name] = fetch(address)
            store.save_state(address, name, data[name], end_ms)
        except HyperliquidAPIError as exc:
            data[name] = None
            errors[name] = str(exc)

    # 공식 30일 거래량(perpMonth)의 구간은 표본 시각에 맞춰져 있어, 우리 30일 구간보다 몇 시간 일찍 시작하곤 한다.
    # 그 몇 시간치 체결도 받아 둬야 거래량 대조가 같은 구간끼리 비교된다(Day 7 QA). 분석에는 조회 구간만 쓴다.
    # 기간이 30일보다 길어도 대조는 공식 30일 구간끼리만 한다(v0.3.0). 그 앞은 공식 숫자가 없다.
    month_start = end_ms - RULE_DAYS * DAY_MS
    volume_from = month_start
    official_from = _official_month_start(data.get("portfolio"))
    if official_from is not None and month_start - MAX_VOLUME_LEAD_MS <= official_from < month_start:
        volume_from = official_from

    fetchers = {
        "userFillsByTime": client.user_fills_by_time,
        "userTwapSliceFillsByTime": client.user_twap_slice_fills_by_time,
        "userFunding": client.user_funding,
        "userNonFundingLedgerUpdates": client.user_non_funding_ledger_updates,
    }
    coverage = []
    for name, page_limit in TIME_RANGE_SOURCES.items():
        fetch = fetchers[name]
        if on_progress:
            on_progress(name, 0, 0)

        fetch_from = min(volume_from, start_ms) if name in VOLUME_SOURCES else start_ms
        reused = store.count_records(address, name, start_ms, end_ms)
        known = [] if refresh else store.covered_intervals(address, name)
        if fetched_from_ms is not None:
            known = merge_intervals(known + [(fetched_from_ms, end_ms)])
        gaps = missing_intervals(fetch_from, end_ms, known)

        result = collect_recent_first(
            lambda s, e, f=fetch: f(address, s, e),
            gaps,
            page_limit,
            pages_cap[name],
            on_page=(lambda p, n, nm=name: on_progress(nm, p, n)) if on_progress else None,
        )
        pages, duplicates = result.pages, result.duplicates_removed
        new_records = store.save_records(address, name, result.items, end_ms)
        issues = _issues_for(result)
        if result.error:
            errors[name] = result.error
        for from_ms, to_ms in result.covered:
            to_ms = min(to_ms, settled_end)  # 마지막 5분은 확정하지 않는다
            if from_ms <= to_ms:
                store.add_coverage(address, name, from_ms, to_ms, end_ms)

        remaining = missing_intervals(fetch_from, settled_end, store.covered_intervals(address, name))
        if remaining:
            shown = ", ".join(f"{_from_text(a)}~{format_ms(b)}" for a, b in remaining[:3])
            more = f" 외 {len(remaining) - 3}곳" if len(remaining) > 3 else ""
            issues.append(f"받지 못한 구간: {shown}{more}")

        items = store.load_records(address, name, start_ms, end_ms)
        data[name] = items
        coverage.append(
            SourceCoverage(
                name=name,
                count=len(items),
                first_ms=items[0]["time"] if items else None,
                last_ms=items[-1]["time"] if items else None,
                page_limit=page_limit,
                pages=pages,
                duplicates_removed=duplicates,
                new_records=new_records,
                reused=reused,
                complete=not remaining and name not in errors,
                issues=_unique(issues),
                unfinished=bool(remaining) or name in errors,
            )
        )

    # 30일 대조는 공식 30일 구간(volume_from~), 전체 기간 대조는 받은 체결 전부(start_ms~)와 맞춘다
    volume_data: dict[str, Any] = {"portfolio": data.get("portfolio")}
    volume_start = start_ms if volume_period == ALL_TIME_VOLUME else volume_from
    for name in VOLUME_SOURCES:
        volume_data[name] = store.load_records(address, name, volume_start, end_ms)
    volume_issue = official_volume_gap(volume_data, volume_period)
    if volume_issue:
        fills_cov = next(c for c in coverage if c.name == "userFillsByTime")
        fills_cov.issues.append(volume_issue)
        fills_cov.complete = False

    return RawSnapshot(
        address=address,
        fetched_at_ms=end_ms,
        start_ms=start_ms,
        end_ms=end_ms,
        data=data,
        coverage=coverage,
        errors=errors,
    )


VOLUME_TOLERANCE = Decimal("0.001")  # 0.1%
VOLUME_SOURCES = ("userFillsByTime", "userTwapSliceFillsByTime")
ALL_TIME_VOLUME = "perpAllTime"  # 공식 전체 기간 거래량(v0.3.1)
VOLUME_LABELS = {"perpMonth": "30일", ALL_TIME_VOLUME: "전체 기간"}
MAX_VOLUME_LEAD_MS = 2 * DAY_MS  # 표본 간격은 최대 하루 남짓. 이보다 더 일찍 시작하면 이상한 값으로 보고 무시


def _official_month_start(portfolio: Any) -> int | None:
    """portfolio perpMonth 기록의 첫 시각. 없으면 None."""
    if not portfolio:
        return None
    history = (dict(portfolio).get("perpMonth") or {}).get("pnlHistory") or []
    first = history[0][0] if history and history[0] else None
    return first if isinstance(first, int) else None


def _volume_pair(data: dict[str, Any], period: str) -> tuple[Decimal, Decimal] | None:
    """(받은 체결 Perp 거래량, 공식 거래량). 공식 거래량이 없으면 None.

    받은 체결은 일반 + TWAP 조각, 현물 제외. 공식 기록의 시각 구간 안 체결만 센다. 다만 전체 기간(perpAllTime)은
    아래 끝을 두지 않는다: 첫 입금·체결이 자산 기록 첫 점보다 앞서는데 공식 거래량에는 들어 있다(v0.3.1 실측).
    """
    portfolio = data.get("portfolio")
    if not portfolio:
        return None
    body = dict(portfolio).get(period) or {}
    if "vlm" not in body:
        return None
    history = body.get("pnlHistory") or []
    first, last = (history[0][0], history[-1][0]) if history else (None, None)
    if period == ALL_TIME_VOLUME:
        first = None
    official = Decimal(str(body["vlm"]))
    ours = Decimal(0)
    for name in VOLUME_SOURCES:
        for f in data.get(name) or []:
            coin, t = f.get("coin"), f.get("time")
            if not isinstance(coin, str) or not isinstance(t, int) or coin.startswith("@") or "/" in coin:
                continue  # 형식이 이상한 기록은 거래량에 넣지 않는다(빠진 만큼 차이로 드러난다)
            if (first is not None and t < first) or (last is not None and t > last):
                continue
            try:
                ours += Decimal(str(f["px"])) * Decimal(str(f["sz"]))
            except (KeyError, ArithmeticError, ValueError):
                continue
    return ours, official


def volume_gap_ratio(data: dict[str, Any], period: str = "perpMonth") -> Decimal | None:
    """받은 체결 거래량 / 공식 거래량 − 1 (음수 = 모자람). 공식 거래량이 없거나 0이면 None(v0.3.1, 화면 안내용)."""
    pair = _volume_pair(data, period)
    if pair is None or pair[1] == 0:
        return None
    return pair[0] / pair[1] - 1


def official_volume_gap(data: dict[str, Any], period: str = "perpMonth") -> str | None:
    """받은 체결(일반 + TWAP)의 Perp 거래량을 Hyperliquid 공식 거래량(perpMonth 또는 perpAllTime vlm)과 맞춰 본다.

    실측(2026-11-29): 빠짐없이 받은 지갑은 0.001% 안에서 일치했다. 그래서 0.1% 넘게 차이 나면
    어떤 이유로든 빠진 체결이 있다는 신호로 본다. 공식 거래량이 없으면 확인하지 않는다.
    공식 거래량은 있는데 시각 기록이 비어 있으면, 받은 체결 전체(조회 구간)와 비교한다(Day 7 QA: 예전엔 조용히 건너뜀).
    """
    pair = _volume_pair(data, period)
    if pair is None:
        return None
    ours, official = pair
    label = VOLUME_LABELS.get(period, period)
    if official == 0:
        return None if ours == 0 else f"Hyperliquid 공식 {label} 거래량은 0인데 받은 체결이 있음 (확인 필요)"
    gap = ours / official - 1
    if abs(gap) <= VOLUME_TOLERANCE:
        return None
    direction = "적음 → 빠진 체결이 있음" if gap < 0 else "많음 (확인 필요)"
    return f"받은 체결 거래량이 Hyperliquid 공식 {label} 거래량보다 {abs(gap) * 100:.2f}% {direction}"


def _from_text(ms: int) -> str:
    """받지 못한 구간의 앞 끝. 전체 기간의 맨 처음(시각 0)은 1970년이 아니라 '처음'으로 적는다(v0.3.1)."""
    return "처음" if ms <= ALL_TIME_FROM_MS else format_ms(ms)


def account_start_ms(data: dict[str, Any]) -> int | None:
    """계정의 첫 기록 시각: 전체 기간 자산 기록의 첫 점과 받은 체결·펀딩비·입출금 기록 중 가장 이른 것(v0.3.1)."""
    periods = dict(data.get("portfolio") or [])
    times = [t for name in ("allTime", "perpAllTime")
             for t, _ in (periods.get(name) or {}).get("accountValueHistory", []) if isinstance(t, int)]
    for name in TIME_RANGE_SOURCES:
        times += [r["time"] for r in data.get(name) or [] if isinstance(r.get("time"), int)]
    return min(times) if times else None


def _unique(items: list[str]) -> list[str]:
    return list(dict.fromkeys(items))


def sync_wallet_window(
    client: HyperliquidClient,
    store: Storage,
    address: str,
    days: int | None = RULE_DAYS,
    now_ms: int | None = None,
    on_progress: ProgressFn | None = None,
    refresh: bool = False,
) -> RawSnapshot:
    """`days`일을 받는다. 30일보다 길면 최근 30일을 먼저 받고(recent), 같은 끝 시각으로 그 앞을 이어 받는다.

    최근 30일을 먼저 받으므로 요청 상한에 닿아도 빠지는 쪽은 오래된 기록이다. 계좌 현황·포트폴리오는 한 번만
    받아 두 스냅숏이 같은 값을 쓴다. refresh면 최근 30일을 다시 받은 뒤 그 앞만 다시 받는다(두 번 받지 않음).

    days=None이면 전체 기간(v0.3.1): 최근 30일과 그 앞(계정 맨 처음, ALL_TIME_FROM_MS부터)이 ALL_TIME_MAX_PAGES를
    나눠 쓰고(최근 30일이 먼저),
    공식 전체 기간 거래량과 맞춰 본다. 스냅숏 시작은 계정 첫 기록(account_start_ms). 계정 기록이 모두 최근 30일
    안이면 최근 30일 스냅숏을 그대로 전체 기간으로 쓴다(두 보기가 같다).
    """
    # 전체 기간은 최근 30일도 늘린 상한으로 먼저 받고, 남은 요청으로 그 앞을 받는다(상한을 나눠 씀, 실지갑 W05)
    recent = sync_wallet(client, store, address, days=RULE_DAYS, now_ms=now_ms, on_progress=on_progress,
                         refresh=refresh, max_pages=ALL_TIME_MAX_PAGES if days is None else None)
    if days is not None and days <= RULE_DAYS:
        return recent
    if days is None:
        used = {c.name: c.pages for c in recent.coverage}
        left = {name: max(0, cap - used.get(name, 0)) for name, cap in ALL_TIME_MAX_PAGES.items()}
        snap = sync_wallet(client, store, address, now_ms=recent.end_ms, on_progress=on_progress, refresh=refresh,
                           fetched_from_ms=recent.start_ms, reuse_state_from=recent, start_ms=ALL_TIME_FROM_MS,
                           max_pages=left, volume_period=ALL_TIME_VOLUME)
        first = account_start_ms(snap.data)
        if first is None or first >= recent.start_ms:
            if not any(c.unfinished for c in snap.coverage):
                recent.all_time = True  # 앞 구간을 다 확인했는데 기록이 없다 = 계정이 30일 안에 생겼다
                return recent
            first = recent.start_ms  # 앞 구간을 못 받았다 → 새 계정이라고 단정하지 않고 못 받은 구간을 보인다
        snap.start_ms, snap.all_time = first, True
    else:
        snap = sync_wallet(client, store, address, days=days, now_ms=recent.end_ms, on_progress=on_progress,
                           refresh=refresh, fetched_from_ms=recent.start_ms, reuse_state_from=recent)
    snap.recent = recent
    for name, message in recent.errors.items():  # 최근 30일을 받다 난 오류도 긴 기간 결과에 보이게
        snap.errors.setdefault(name, message)
    return snap


def fetch_raw_snapshot(
    client: HyperliquidClient,
    address: str,
    days: int = 30,
    now_ms: int | None = None,
    on_progress: ProgressFn | None = None,
) -> RawSnapshot:
    """저장소 없이 한 번 받아 오기(메모리에만 저장). 동작은 sync_wallet과 같다."""
    store = Storage(":memory:")
    try:
        return sync_wallet(client, store, address, days=days, now_ms=now_ms, on_progress=on_progress)
    finally:
        store.close()


def snapshot_to_dict(snapshot: RawSnapshot) -> dict[str, Any]:
    """JSON 파일로 저장할 수 있는 형태. 원본 응답은 data에 그대로 둔다(겹친 기록만 빠짐)."""
    return {
        "meta": {
            "source": "Hyperliquid Info API (https://api.hyperliquid.xyz/info)",
            "address": snapshot.address,
            "fetched_at_ms": snapshot.fetched_at_ms,
            "window_start_ms": snapshot.start_ms,
            "window_end_ms": snapshot.end_ms,
            "complete": snapshot.is_complete,
            "all_time": snapshot.all_time,
            "coverage": [asdict(c) for c in snapshot.coverage],
            "errors": snapshot.errors,
            "note": "시간 구간 데이터는 저장소와 이어받기로 모았고 겹친 기록은 뺐다. complete=false면 issues를 확인할 것.",
        },
        "data": snapshot.data,
        **({"recent": snapshot_to_dict(snapshot.recent)} if snapshot.recent is not None else {}),
    }


def snapshot_from_dict(raw: dict[str, Any]) -> RawSnapshot:
    """snapshot_to_dict로 저장한 파일을 다시 RawSnapshot으로 (QA 원본을 네트워크 없이 다시 볼 때)."""
    meta = raw["meta"]
    return RawSnapshot(
        address=meta["address"],
        fetched_at_ms=meta["fetched_at_ms"],
        start_ms=meta["window_start_ms"],
        end_ms=meta["window_end_ms"],
        data=raw["data"],
        coverage=[SourceCoverage(**c) for c in meta["coverage"]],
        errors=dict(meta["errors"]),
        recent=snapshot_from_dict(raw["recent"]) if raw.get("recent") else None,
        all_time=bool(meta.get("all_time", False)),
    )
