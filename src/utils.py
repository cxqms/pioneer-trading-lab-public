"""여러 모듈이 같이 쓰는 작은 도구."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any

KST = timezone(timedelta(hours=9), name="KST")


def ms_to_datetime(ms: int, tz: timezone = timezone.utc) -> datetime:
    """밀리초 타임스탬프 → 시간대가 붙은 datetime."""
    return datetime.fromtimestamp(ms / 1000, tz=tz)


def format_ms(ms: int | None, tz: timezone = KST) -> str:
    """화면 표시용. 기본은 한국시간."""
    if ms is None:
        return "-"
    return ms_to_datetime(ms, tz).strftime("%Y-%m-%d %H:%M")


def _json_default(value: Any) -> Any:
    # Decimal은 float로 바꾸면 자릿수가 틀어질 수 있어 문자열로 저장한다.
    if isinstance(value, Decimal):
        return str(value)
    raise TypeError(f"JSON으로 바꿀 수 없는 값: {type(value).__name__}")


def to_json_text(obj: Any, indent: int | None = 2) -> str:
    return json.dumps(obj, ensure_ascii=False, indent=indent, default=_json_default)
