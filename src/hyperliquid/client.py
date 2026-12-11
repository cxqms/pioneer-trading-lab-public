"""Hyperliquid Info API 클라이언트 (읽기 전용).

공식 문서 (2026-11-29 확인):
https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint

- 모든 요청은 POST https://api.hyperliquid.xyz/info 에 JSON 본문으로 보낸다.
- 서명·개인키가 필요 없는 공개 조회만 한다. 주문 API(/exchange)는 쓰지 않는다.
- 요청 한도(429)·서버 오류(5xx)·연결 문제는 잠깐 기다렸다가 다시 시도한다.
- 이어받기(페이지네이션)는 collector.py가 맡는다.
"""

from __future__ import annotations

import re
import time
from decimal import Decimal
from typing import Any, Callable

import requests

from src.hyperliquid.ratelimit import WeightRateLimiter, base_weight, extra_weight

INFO_URL = "https://api.hyperliquid.xyz/info"
DEFAULT_TIMEOUT_SECONDS = 15
USER_AGENT = "pioneer-trading-lab/0.1"
DEFAULT_MAX_RETRIES = 3  # 첫 시도 + 재시도 3번
MAX_BACKOFF_SECONDS = 60

# 한 번의 응답에 담기는 최대 개수 (공식 문서 기준)
FILLS_PAGE_LIMIT = 2000  # userFillsByTime
TIME_RANGE_PAGE_LIMIT = 500  # userFunding, userNonFundingLedgerUpdates 등
FILLS_HISTORY_LIMIT = 10000  # 문서상 숫자. 실측으로는 더 오래된 체결도 받아져서 이 숫자로 판단하지 않는다

# Hyperliquid 지갑 주소는 이더리움과 같은 형식: 0x + 16진수 40자리
_ADDRESS_PATTERN = re.compile(r"^0x[0-9a-fA-F]{40}$")


# 앱 전체(여러 화면·여러 클라이언트)가 같은 IP 예산을 나눠 쓴다.
_SHARED_LIMITER = WeightRateLimiter()


def _default_sleep(seconds: float) -> None:
    time.sleep(seconds)


class HyperliquidAPIError(Exception):
    """API 호출이 실패했을 때. message는 화면에 그대로 보여줄 수 있는 한국어 문장."""

    def __init__(self, message: str, status_code: int | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.retry_after: float | None = None


def _records(kind: str, result: Any, inner: str | None = None) -> list[dict[str, Any]]:
    """시간 구간 응답이 '시각이 있는 기록의 목록'인지 확인한다(Day 17).

    정상(200)인데 오류 객체·빈 값처럼 다른 모양이 오면, 그대로 넘겨 '기록 없음'으로 보이거나 엉뚱한 값이
    저장되지 않게 오류로 알린다. 빈 목록은 정말 기록이 없는 것이라 그대로 둔다.
    inner를 주면 기록마다 그 안(예: TWAP 응답의 "fill")에서 시각을 확인한다.
    """

    def has_time(item: Any) -> bool:
        target = item.get(inner) if inner and isinstance(item, dict) else item
        return isinstance(target, dict) and isinstance(target.get("time"), int) and not isinstance(target.get("time"), bool)

    if not isinstance(result, list) or not all(has_time(item) for item in result):
        shape = type(result).__name__ if not isinstance(result, list) else "시각 없는 기록이 섞인 목록"
        raise HyperliquidAPIError(f"Hyperliquid 응답 형식이 예상과 다릅니다({kind}: {shape}). 이 데이터는 받지 못한 것으로 둡니다.", 200)
    return result


def normalize_address(raw: str) -> str:
    """앞뒤 공백을 지우고 소문자로 맞춘다."""
    return raw.strip().lower()


def is_valid_address(raw: str) -> bool:
    """주소 형식만 검사한다. 실제로 거래 기록이 있는 주소인지는 알 수 없다."""
    return bool(_ADDRESS_PATTERN.fullmatch(raw.strip()))


def mask_address(address: str) -> str:
    """화면에 보여줄 때 0x1234...abcd 형태로 줄인다."""
    address = normalize_address(address)
    if len(address) <= 10:
        return address
    return f"{address[:6]}...{address[-4:]}"


_FULL_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{40}(?![0-9a-fA-F])")


def mask_addresses(text: str) -> str:
    """글 안의 지갑 전체 주소를 모두 줄인 주소로 바꾼다. 서버 로그에 전체 주소를 남기지 않으려고(v0.3.2)."""
    return _FULL_ADDRESS.sub(lambda m: mask_address(m.group(0)), text)


class _RetryableError(Exception):
    """다시 시도해 볼 만한 실패(429, 5xx, 시간 초과, 연결 끊김)를 감싼다. 바깥으로는 나가지 않는다."""

    def __init__(self, error: HyperliquidAPIError):
        super().__init__(str(error))
        self.error = error


def _retry_after_seconds(response: Any) -> float | None:
    headers = getattr(response, "headers", None) or {}
    value = headers.get("Retry-After")
    try:
        return float(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _require_address(raw: str) -> str:
    if not is_valid_address(raw):
        raise ValueError("지갑 주소 형식이 맞지 않습니다 (0x + 영문·숫자 40자리).")
    return normalize_address(raw)


class HyperliquidClient:
    """Info API를 부르는 얇은 래퍼. 응답 내용은 고치지 않고 그대로 돌려준다.

    숫자 중 JSON 실수(float)로 오는 값은 Decimal로 읽는다.
    (대부분의 금액은 원래 "123.45" 같은 문자열로 온다.)
    """

    def __init__(
        self,
        session: requests.Session | None = None,
        base_url: str = INFO_URL,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        max_retries: int = DEFAULT_MAX_RETRIES,
        limiter: WeightRateLimiter | None = None,
        sleep: Callable[[float], None] | None = None,
    ):
        self.session = session or requests.Session()
        self.base_url = base_url
        self.timeout = timeout
        self.max_retries = max_retries
        self.limiter = limiter or _SHARED_LIMITER
        self._sleep = sleep or (lambda seconds: _default_sleep(seconds))

    def post_info(self, payload: dict[str, Any]) -> Any:
        """요청 1건. 다시 시도할 만한 실패는 1초, 2초, 4초 기다리며 재시도한다."""
        kind = str(payload.get("type", ""))
        last_error: HyperliquidAPIError | None = None

        for attempt in range(self.max_retries + 1):
            if attempt > 0:
                self._sleep(self._backoff_seconds(attempt, last_error))
            self.limiter.acquire(base_weight(kind))
            try:
                return self._post_once(payload, kind)
            except _RetryableError as exc:
                last_error = exc.error

        assert last_error is not None
        raise last_error

    def _post_once(self, payload: dict[str, Any], kind: str) -> Any:
        try:
            response = self.session.post(
                self.base_url,
                json=payload,
                timeout=self.timeout,
                headers={"User-Agent": USER_AGENT},
            )
        except requests.Timeout as exc:
            raise _RetryableError(
                HyperliquidAPIError("Hyperliquid 응답이 너무 늦습니다. 잠시 뒤 다시 해 보십시오.")
            ) from exc
        except requests.RequestException as exc:
            raise _RetryableError(
                HyperliquidAPIError("Hyperliquid 서버에 연결하지 못했습니다. 인터넷 연결을 확인해 주십시오.")
            ) from exc

        status = response.status_code
        if status == 429:
            error = HyperliquidAPIError("요청 한도를 넘었습니다. 1분쯤 뒤에 다시 해 보십시오.", status)
            error.retry_after = _retry_after_seconds(response)
            raise _RetryableError(error)
        if status >= 500:
            raise _RetryableError(
                HyperliquidAPIError(f"Hyperliquid 서버 오류입니다 (HTTP {status}). 잠시 뒤 다시 해 보십시오.", status)
            )
        if status != 200:
            detail = (response.text or "").strip()[:200]
            raise HyperliquidAPIError(f"Hyperliquid가 요청을 거절했습니다 (HTTP {status}): {detail}", status)

        try:
            result = response.json(parse_float=Decimal)
        except ValueError as exc:
            raise HyperliquidAPIError("Hyperliquid 응답을 읽을 수 없습니다 (JSON 아님).", status) from exc

        if isinstance(result, list):
            self.limiter.add(extra_weight(kind, len(result)))
        return result

    @staticmethod
    def _backoff_seconds(attempt: int, error: HyperliquidAPIError | None) -> float:
        delay = float(2 ** (attempt - 1))  # 1, 2, 4초
        retry_after = getattr(error, "retry_after", None)
        if retry_after:
            delay = max(delay, retry_after)
        return min(delay, MAX_BACKOFF_SECONDS)

    # ── 엔드포인트 ──────────────────────────────────────────

    def clearinghouse_state(self, address: str) -> dict[str, Any]:
        """현재 Perp 계좌 요약과 열린 포지션 (기본 Perp DEX만)."""
        return self.post_info({"type": "clearinghouseState", "user": _require_address(address)})

    def portfolio(self, address: str) -> list[Any]:
        """기간별(day/week/month/allTime, perp*) 계좌 가치·손익 이력. 일정 간격으로 찍힌 표본이다."""
        return self.post_info({"type": "portfolio", "user": _require_address(address)})

    def user_fills_by_time(
        self,
        address: str,
        start_ms: int,
        end_ms: int | None = None,
        aggregate_by_time: bool = False,
    ) -> list[dict[str, Any]]:
        """체결 기록. 응답 1회 최대 2,000건, 오래된 것부터 온다.

        aggregate_by_time은 기본값 False: 부분 체결을 합치지 않은 원본을 받는다.
        """
        payload: dict[str, Any] = {
            "type": "userFillsByTime",
            "user": _require_address(address),
            "startTime": int(start_ms),
        }
        if end_ms is not None:
            payload["endTime"] = int(end_ms)
        if aggregate_by_time:
            payload["aggregateByTime"] = True
        return _records("userFillsByTime", self.post_info(payload))

    def user_twap_slice_fills_by_time(
        self, address: str, start_ms: int, end_ms: int | None = None
    ) -> list[dict[str, Any]]:
        """TWAP(시간 분할 주문) 조각 체결. 응답 1회 최대 2,000건, 오래된 것부터 온다.

        실측(2026-11-29): TWAP 조각 체결은 userFillsByTime에 나오지 않는다. 공식 거래량에는 들어간다.
        info 문서에는 최근 2,000건만 주는 userTwapSliceFills만 있고, 이 시간 구간 버전은
        요청 한도 문서에 이름만 나온다. 응답은 [{"fill": {...}, "twapId": n}] 모양이며,
        fill 안에도 twapId가 있어 fill만 꺼내 일반 체결과 같은 모양으로 돌려준다.
        """
        payload: dict[str, Any] = {
            "type": "userTwapSliceFillsByTime",
            "user": _require_address(address),
            "startTime": int(start_ms),
        }
        if end_ms is not None:
            payload["endTime"] = int(end_ms)
        raw = _records("userTwapSliceFillsByTime", self.post_info(payload), inner="fill")
        return [dict(item["fill"], twapId=item.get("twapId")) for item in raw]

    def user_funding(self, address: str, start_ms: int, end_ms: int | None = None) -> list[dict[str, Any]]:
        """펀딩비 지급·수령 기록. 응답 1회 최대 500건."""
        return self._time_range("userFunding", address, start_ms, end_ms)

    def user_non_funding_ledger_updates(
        self, address: str, start_ms: int, end_ms: int | None = None
    ) -> list[dict[str, Any]]:
        """입금·출금·이체 등 펀딩비 외 자금 이동 기록. 응답 1회 최대 500건."""
        return self._time_range("userNonFundingLedgerUpdates", address, start_ms, end_ms)

    def delegator_summary(self, address: str) -> dict[str, Any]:
        """HYPE 스테이킹 잔고(지금): 검증인에게 맡긴 양·안 맡긴 양·빼는 중. HYPE 단위 문자열(v0.2.3)."""
        result = self.post_info({"type": "delegatorSummary", "user": _require_address(address)})
        if not isinstance(result, dict) or not {"delegated", "undelegated"} <= set(result):
            raise HyperliquidAPIError("Hyperliquid 응답 형식이 예상과 다릅니다(delegatorSummary). 스테이킹 잔고는 받지 못한 것으로 둡니다.", 200)
        return result

    def delegator_history(self, address: str) -> list[dict[str, Any]]:
        """HYPE 스테이킹 기록 전체(넣음·뺌·맡김). 기간을 정해 받는 API가 아니다(v0.2.3)."""
        return _records("delegatorHistory", self.post_info({"type": "delegatorHistory", "user": _require_address(address)}))

    def _time_range(self, kind: str, address: str, start_ms: int, end_ms: int | None) -> list[dict[str, Any]]:
        payload: dict[str, Any] = {"type": kind, "user": _require_address(address), "startTime": int(start_ms)}
        if end_ms is not None:
            payload["endTime"] = int(end_ms)
        return _records(kind, self.post_info(payload))
