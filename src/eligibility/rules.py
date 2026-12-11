"""프랍펌 평가 규칙 DB를 읽고 검사한다.

규칙 원본은 config/prop_rules.json 한 파일이다. 이 모듈은
1) 파일을 읽어 파이썬 객체로 바꾸고,
2) 숫자·계산 방식·출처·날짜가 빠짐없이 들어 있는지 검사하고,
3) 규칙 내용이 바뀌었는데 버전 기록이 갱신되지 않았으면 멈춘다.

평가 계산(목표 도달·손실 위반)은 여기서 하지 않는다. 그건 engine.py(Day 9)의 일이다.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_RULES_PATH = ROOT / "config" / "prop_rules.json"
SCHEMA_VERSION = 1

# ── 허용하는 값 ───────────────────────────────────────────
# 무엇으로 판단하나: equity = 미실현손익 포함 자산, balance = 미실현손익 뺀 잔고,
# unstated = 공식 원문에 적혀 있지 않음(추측해서 채우지 않는다. 엔진은 보수적으로 다룬다)
MEASURED_ON = {"equity", "balance", "unstated"}
# 최대 손실 기준선이 어떻게 움직이나
MAX_LOSS_TYPES = {
    "static",  # 처음 잔고에서 고정
    "trailing_intraday",  # 실시간 최고 자산을 따라 올라감
    "trailing_eod",  # 하루 마감 최고값을 따라 올라감
}
# 일일 손실 기준값을 하루 시작(리셋) 때 무엇으로 잡나
DAILY_REFERENCES = {
    "day_start_balance",  # 리셋 시각의 잔고(미실현손익 제외)
    "day_start_equity",  # 리셋 시각의 자산(미실현손익 포함)
    "day_start_higher",  # 둘 중 큰 값
}
# 허용 손실액 = 비율 × 무엇
AMOUNT_BASES = {
    "initial_balance",  # 처음 계좌 규모
    "reference",  # 위의 기준값(하루 시작 값, 최고 자산 등)
}
VERIFICATION = {
    "official",  # 핵심 숫자를 공식 원문에서 직접 확인함
    "secondary",  # 외부 자료로만 확인함 → 화면에 '원문 미확인' 표시
    "custom",  # 사용자가 직접 정한 조건
}
STAGES = {"evaluation", "funded"}
SOURCE_KINDS = {"official", "secondary"}
# 평가가 어느 계좌에서 일어나나. 회사 계좌면 지갑 기록 대입은 "그 조건이었다면"이라는 가정이 된다.
ACCOUNT_MODELS = {
    "firm_simulated",  # 회사가 주는 모의 계좌(가상 자금)
    "firm_live",  # 회사가 주는 실계좌
    "own_wallet",  # 트레이더 본인 지갑 그대로
}
# enabled = 평가에 쓴다, disabled = 보여 주기만 하고 평가에 쓰지 않는다(출처가 불명확할 때 등)
STATUSES = {"enabled", "disabled"}

_ID_RE = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*$")
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_MAX_QUOTE_WORDS = 20  # 원문 인용은 짧게(저작권). 숫자 근거만 남긴다.


class RuleError(ValueError):
    """규칙 파일이 잘못됐을 때. 메시지는 한국어로, 어느 항목인지 적는다."""


# ── 객체 ─────────────────────────────────────────────────


@dataclass(frozen=True)
class Terms:
    """출처 사이트의 이용조건을 확인한 기록. 법률 판단이 아니라 무엇이 적혀 있었는지다."""

    url: str
    checked_at: date
    summary: str
    allows_quotes: bool  # False면 원문 인용을 저장하지 않는다(사실·링크·우리 말 설명만)
    version: str | None = None


@dataclass(frozen=True)
class Source:
    id: str
    name: str
    kind: str  # official | secondary
    url: str
    retrieved_at: date
    license: str | None = None
    attribution: str | None = None
    terms: Terms | None = None


@dataclass(frozen=True)
class Citation:
    source: str  # Source.id
    url: str
    supports: str  # 무엇의 근거인지 (예: "profit_target, max_loss")
    quote: str | None = None


@dataclass(frozen=True)
class ProfitTarget:
    pct: Decimal
    measured_on: str


@dataclass(frozen=True)
class MaxLoss:
    pct: Decimal
    type: str
    amount_base: str
    measured_on: str


@dataclass(frozen=True)
class DailyLoss:
    pct: Decimal
    reference: str
    amount_base: str
    measured_on: str
    reset_time: str  # "HH:MM"
    reset_timezone: str  # IANA 이름 (예: "UTC")


@dataclass(frozen=True)
class OtherRule:
    name: str
    detail: str
    can_check: bool  # 공개 지갑 데이터로 확인할 수 있나


@dataclass(frozen=True)
class Discrepancy:
    """자료끼리 다른 곳. chosen = 우리가 쓰는 값, other = 다르게 적힌 값."""

    field: str
    chosen: str
    other: str
    other_source: str  # Source.id 또는 설명
    resolution: str


@dataclass(frozen=True)
class Program:
    id: str
    firm: str
    program: str
    stage: str
    phase: int
    phases_total: int
    verification: str
    checked_at: date | None
    rule_version: str | None
    effective_date: date | None  # 회사가 밝힌 규칙 시행일. 원문에 없으면 None
    account_model: str
    status: str
    disabled_reason: str | None
    account_sizes_usd: tuple[Decimal, ...]
    profit_target: ProfitTarget | None
    max_loss: MaxLoss
    daily_loss: DailyLoss | None
    min_trading_days: int | None  # 0 = 최소 거래일 없음, None = 원문에 없음
    time_limit_days: int | str | None  # 숫자 = 기한(일), "none" = 기한 없음, None = 원문에 없음
    trading_venue: str | None
    other_rules: tuple[OtherRule, ...] = ()
    citations: tuple[Citation, ...] = ()
    discrepancies: tuple[Discrepancy, ...] = ()
    notes: tuple[str, ...] = ()
    # 하루 경계(리셋 시각). 일일 손실 규칙이 있으면 그 리셋 시각과 같아야 하고, 없을 때도
    # '마감 최고 자산을 따라 올라가는 최대 손실'과 최소 거래일 계산에 쓴다. None이면 UTC 00:00.
    day_reset_time: str | None = None
    day_reset_timezone: str | None = None

    @property
    def label(self) -> str:
        phase = f" {self.phase}/{self.phases_total}단계" if self.stage == "evaluation" and self.phases_total > 1 else ""
        stage = "평가" if self.stage == "evaluation" else "펀딩 계좌"
        return f"{self.firm} {self.program} · {stage}{phase}"

    @property
    def unchecked_rules(self) -> tuple[OtherRule, ...]:
        """공개 데이터로 확인할 수 없는 조건. 하나라도 있으면 통과를 단정하지 않는다."""
        return tuple(r for r in self.other_rules if not r.can_check)


@dataclass(frozen=True)
class Change:
    version: str
    date: date
    summary: str


@dataclass(frozen=True)
class RuleDB:
    db_version: str
    updated_at: date
    disclaimer: str
    sources: dict[str, Source]
    programs: tuple[Program, ...]
    changes: tuple[Change, ...]
    excluded: tuple[str, ...] = ()  # 일부러 넣지 않은 프로그램과 이유
    usage_review: str | None = None  # 출처 이용조건과 공개 전 검토가 필요한 점
    path: Path | None = field(default=None, compare=False)

    def get(self, program_id: str) -> Program:
        for p in self.programs:
            if p.id == program_id:
                return p
        raise KeyError(f"규칙 DB에 없는 프로그램: {program_id}")

    @property
    def enabled_programs(self) -> tuple[Program, ...]:
        return tuple(p for p in self.programs if p.status == "enabled")

    def by_firm(self) -> dict[str, list[Program]]:
        out: dict[str, list[Program]] = {}
        for p in self.programs:
            out.setdefault(p.firm, []).append(p)
        return out


# ── 작은 검사 도구 ────────────────────────────────────────


def _need(obj: dict, key: str, where: str) -> Any:
    if key not in obj:
        raise RuleError(f"{where}: '{key}' 항목이 없습니다.")
    return obj[key]


def _pct(value: Any, where: str) -> Decimal:
    if isinstance(value, float) or not isinstance(value, (str, int)):
        raise RuleError(f"{where}: 비율은 문자열로 적어야 합니다 (예: \"10\"). 받은 값: {value!r}")
    try:
        pct = Decimal(str(value))
    except InvalidOperation:
        raise RuleError(f"{where}: 숫자가 아닙니다: {value!r}") from None
    if not pct.is_finite():  # NaN은 크기 비교 자체가 안 돼서 여기서 먼저 막는다
        raise RuleError(f"{where}: NaN·무한대는 쓸 수 없습니다: {value!r}")
    if not (Decimal(0) < pct < Decimal(100)):
        raise RuleError(f"{where}: 비율은 0보다 크고 100보다 작아야 합니다: {value}")
    return pct


def _usd(value: Any, where: str) -> Decimal:
    if isinstance(value, float) or not isinstance(value, (str, int)):
        raise RuleError(f"{where}: 금액은 문자열로 적어야 합니다. 받은 값: {value!r}")
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise RuleError(f"{where}: 숫자가 아닙니다: {value!r}") from None
    if not amount.is_finite():
        raise RuleError(f"{where}: NaN·무한대는 쓸 수 없습니다: {value!r}")
    if amount <= 0:
        raise RuleError(f"{where}: 금액은 0보다 커야 합니다: {value}")
    return amount


def _choice(value: Any, allowed: set[str], where: str) -> str:
    if value not in allowed:
        raise RuleError(f"{where}: '{value}'는 허용되지 않습니다. 가능한 값: {', '.join(sorted(allowed))}")
    return value


def _date(value: Any, where: str) -> date:
    try:
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise RuleError(f"{where}: 날짜는 YYYY-MM-DD 형식이어야 합니다: {value!r}") from None


def _opt_int(value: Any, where: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise RuleError(f"{where}: 0 이상의 정수이거나 null이어야 합니다: {value!r}")
    return value


def _text(value: Any, where: str, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise RuleError(f"{where}: 빈 글자일 수 없습니다.")
    return value


# ── 각 부분 읽기 ─────────────────────────────────────────


def _parse_source(sid: str, raw: dict) -> Source:
    where = f"sources.{sid}"
    if not _ID_RE.match(sid):
        raise RuleError(f"{where}: id는 소문자·숫자·하이픈만 씁니다.")
    url = _text(_need(raw, "url", where), where + ".url")
    if not url.startswith("https://"):
        raise RuleError(f"{where}.url: https:// 로 시작해야 합니다.")
    kind = _choice(_need(raw, "kind", where), SOURCE_KINDS, where + ".kind")
    license_ = raw.get("license")
    attribution = raw.get("attribution")
    if license_ and license_.upper().startswith("CC BY") and not attribution:
        raise RuleError(f"{where}: CC BY 자료는 출처 표시(attribution)를 적어야 합니다.")
    terms = None
    if raw.get("terms") is not None:
        t = raw["terms"]
        allows = _need(t, "allows_quotes", where + ".terms")
        if not isinstance(allows, bool):
            raise RuleError(f"{where}.terms.allows_quotes: true 또는 false로 적으십시오.")
        terms = Terms(
            url=_text(_need(t, "url", where + ".terms"), where + ".terms.url"),
            checked_at=_date(_need(t, "checked_at", where + ".terms"), where + ".terms.checked_at"),
            summary=_text(_need(t, "summary", where + ".terms"), where + ".terms.summary"),
            allows_quotes=allows,
            version=t.get("version"),
        )
    elif kind == "official":
        raise RuleError(f"{where}: 공식 출처는 이용조건(terms)을 확인해 적어야 합니다.")
    return Source(
        id=sid,
        name=_text(_need(raw, "name", where), where + ".name"),
        kind=kind,
        url=url,
        retrieved_at=_date(_need(raw, "retrieved_at", where), where + ".retrieved_at"),
        license=license_,
        attribution=attribution,
        terms=terms,
    )


def _reset_time(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _TIME_RE.match(value):
        raise RuleError(f"{where}: HH:MM 형식이어야 합니다: {value!r}")
    return value


def _timezone(value: Any, where: str) -> str:
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError, TypeError):
        raise RuleError(f"{where}: 알 수 없는 시간대: {value!r}") from None
    return value


def _parse_daily(raw: dict | None, where: str) -> DailyLoss | None:
    if raw is None:
        return None
    reset_time = _reset_time(_need(raw, "reset_time", where), where + ".reset_time")
    tz = _timezone(_need(raw, "reset_timezone", where), where + ".reset_timezone")
    return DailyLoss(
        pct=_pct(_need(raw, "pct", where), where + ".pct"),
        reference=_choice(_need(raw, "reference", where), DAILY_REFERENCES, where + ".reference"),
        amount_base=_choice(_need(raw, "amount_base", where), AMOUNT_BASES, where + ".amount_base"),
        measured_on=_choice(_need(raw, "measured_on", where), MEASURED_ON, where + ".measured_on"),
        reset_time=reset_time,
        reset_timezone=tz,
    )


def _parse_program(raw: dict, sources: dict[str, Source], index: int) -> Program:
    pid = raw.get("id", f"#{index}")
    where = f"programs[{pid}]"
    if not isinstance(pid, str) or not _ID_RE.match(pid):
        raise RuleError(f"{where}: id는 소문자·숫자·하이픈만 씁니다.")

    stage = _choice(_need(raw, "stage", where), STAGES, where + ".stage")
    phase = _opt_int(_need(raw, "phase", where), where + ".phase")
    phases_total = _opt_int(_need(raw, "phases_total", where), where + ".phases_total")
    if not phase or not phases_total or phase > phases_total:
        raise RuleError(f"{where}: phase는 1 이상, phases_total 이하여야 합니다.")
    verification = _choice(_need(raw, "verification", where), VERIFICATION, where + ".verification")

    pt_raw = _need(raw, "profit_target", where)
    profit_target = None
    if pt_raw is not None:
        profit_target = ProfitTarget(
            pct=_pct(_need(pt_raw, "pct", where + ".profit_target"), where + ".profit_target.pct"),
            measured_on=_choice(_need(pt_raw, "measured_on", where), MEASURED_ON, where + ".profit_target.measured_on"),
        )
    if stage == "evaluation" and profit_target is None:
        raise RuleError(f"{where}: 평가 단계에는 수익 목표가 있어야 합니다.")

    ml_raw = _need(raw, "max_loss", where)
    max_loss = MaxLoss(
        pct=_pct(_need(ml_raw, "pct", where + ".max_loss"), where + ".max_loss.pct"),
        type=_choice(_need(ml_raw, "type", where), MAX_LOSS_TYPES, where + ".max_loss.type"),
        amount_base=_choice(_need(ml_raw, "amount_base", where), AMOUNT_BASES, where + ".max_loss.amount_base"),
        measured_on=_choice(_need(ml_raw, "measured_on", where), MEASURED_ON, where + ".max_loss.measured_on"),
    )
    daily_loss = _parse_daily(_need(raw, "daily_loss", where), where + ".daily_loss")
    if daily_loss and daily_loss.pct >= max_loss.pct and max_loss.type == "static":
        # 이상하지만 불가능하진 않다 → 막지 않고 메모만 요구
        if not raw.get("notes"):
            raise RuleError(f"{where}: 일일 손실이 최대 손실보다 크거나 같습니다. 맞다면 notes에 이유를 적으십시오.")

    sizes = tuple(_usd(v, f"{where}.account_sizes_usd") for v in _need(raw, "account_sizes_usd", where))
    if verification != "custom" and not sizes:
        raise RuleError(f"{where}: 계좌 규모가 하나도 없습니다.")

    citations = []
    for c in raw.get("citations", []):
        sid = _need(c, "source", where + ".citations")
        if sid not in sources:
            raise RuleError(f"{where}.citations: 출처 목록에 없는 source '{sid}'")
        quote = c.get("quote")
        terms = sources[sid].terms
        if quote and terms is not None and not terms.allows_quotes:
            raise RuleError(f"{where}.citations: '{sid}'는 이용조건상 원문 인용을 저장하지 않습니다. 우리 말 설명(supports)만 적으십시오.")
        if quote and len(quote.split()) > _MAX_QUOTE_WORDS:
            raise RuleError(f"{where}.citations: 인용은 {_MAX_QUOTE_WORDS}단어 이하로 줄이십시오.")
        citations.append(Citation(source=sid, url=_text(_need(c, "url", where), where + ".url"),
                                  supports=_text(_need(c, "supports", where), where + ".supports"), quote=quote))

    status = _choice(_need(raw, "status", where), STATUSES, where + ".status")
    disabled_reason = raw.get("disabled_reason")
    if status == "disabled" and not (isinstance(disabled_reason, str) and disabled_reason.strip()):
        raise RuleError(f"{where}: disabled면 disabled_reason에 이유를 적어야 합니다.")
    if verification == "secondary" and status != "disabled":
        raise RuleError(f"{where}: 공식 원문으로 확인하지 못한 규칙(secondary)은 disabled로 둡니다.")
    if verification == "custom" and status != "enabled":
        raise RuleError(f"{where}: 사용자 지정 조건은 enabled여야 합니다.")
    account_model = _choice(_need(raw, "account_model", where), ACCOUNT_MODELS, where + ".account_model")
    effective_date = None
    if raw.get("effective_date") is not None:
        effective_date = _date(raw["effective_date"], where + ".effective_date")

    checked_at = None
    if verification != "custom":
        checked_at = _date(_need(raw, "checked_at", where), where + ".checked_at")
        kinds = {sources[c.source].kind for c in citations}
        if verification == "official" and "official" not in kinds:
            raise RuleError(f"{where}: 'official'로 표시했으면 공식 출처 인용이 하나 이상 있어야 합니다.")
        if not citations:
            raise RuleError(f"{where}: 출처 인용이 하나도 없습니다.")
        if effective_date and effective_date > checked_at:
            raise RuleError(f"{where}: 시행일(effective_date)이 확인일보다 늦을 수 없습니다.")

    other_rules = tuple(
        OtherRule(
            name=_text(_need(r, "name", where), where + ".other_rules.name"),
            detail=_text(_need(r, "detail", where), where + ".other_rules.detail"),
            can_check=bool(_need(r, "can_check", where)),
        )
        for r in raw.get("other_rules", [])
    )
    discrepancies = tuple(
        Discrepancy(
            field=_text(_need(d, "field", where), where + ".discrepancies.field"),
            chosen=_text(_need(d, "chosen", where), where + ".discrepancies.chosen"),
            other=_text(_need(d, "other", where), where + ".discrepancies.other"),
            other_source=_text(_need(d, "other_source", where), where + ".discrepancies.other_source"),
            resolution=_text(_need(d, "resolution", where), where + ".discrepancies.resolution"),
        )
        for d in raw.get("discrepancies", [])
    )

    time_limit = raw.get("time_limit_days")
    if time_limit != "none":
        time_limit = _opt_int(time_limit, where + ".time_limit_days")
        if time_limit == 0:
            raise RuleError(f"{where}.time_limit_days: 기한이 없으면 0 대신 \"none\"으로 적으십시오.")

    # 하루 경계: 일일 손실이 있으면 그 리셋 시각, 없으면 day_reset(선택), 둘 다 없으면 None(UTC 00:00)
    day_time = day_tz = None
    if raw.get("day_reset") is not None:
        dr = raw["day_reset"]
        day_time = _reset_time(_need(dr, "time", where + ".day_reset"), where + ".day_reset.time")
        day_tz = _timezone(_need(dr, "timezone", where + ".day_reset"), where + ".day_reset.timezone")
    if daily_loss is not None:
        if day_time is not None and (day_time, day_tz) != (daily_loss.reset_time, daily_loss.reset_timezone):
            raise RuleError(f"{where}.day_reset: 하루 경계가 일일 손실 리셋 시각과 다릅니다.")
        day_time, day_tz = daily_loss.reset_time, daily_loss.reset_timezone

    return Program(
        id=pid,
        firm=_text(_need(raw, "firm", where), where + ".firm"),
        program=_text(_need(raw, "program", where), where + ".program"),
        stage=stage,
        phase=phase,
        phases_total=phases_total,
        verification=verification,
        checked_at=checked_at,
        rule_version=raw.get("rule_version"),
        effective_date=effective_date,
        account_model=account_model,
        status=status,
        disabled_reason=disabled_reason if status == "disabled" else None,
        account_sizes_usd=sizes,
        profit_target=profit_target,
        max_loss=max_loss,
        daily_loss=daily_loss,
        min_trading_days=_opt_int(raw.get("min_trading_days"), where + ".min_trading_days"),
        time_limit_days=time_limit,
        trading_venue=raw.get("trading_venue"),
        other_rules=other_rules,
        citations=tuple(citations),
        discrepancies=discrepancies,
        notes=tuple(raw.get("notes", [])),
        day_reset_time=day_time,
        day_reset_timezone=day_tz,
    )


# ── 버전 관리 ────────────────────────────────────────────


def content_hash(raw: dict) -> str:
    """규칙 내용(출처·프로그램·넣지 않은 것·이용 검토)의 지문. 한 글자라도 바뀌면 값이 달라진다."""
    body = {
        "sources": raw.get("sources"),
        "programs": raw.get("programs"),
        "excluded": raw.get("excluded", []),
        "usage_review": raw.get("usage_review"),
    }
    text = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_rules(raw: dict, path: Path | None = None) -> RuleDB:
    if raw.get("schema_version") != SCHEMA_VERSION:
        raise RuleError(f"schema_version이 {SCHEMA_VERSION}이 아닙니다: {raw.get('schema_version')!r}")

    db_version = _text(_need(raw, "db_version", "규칙 DB"), "db_version")
    changes = tuple(
        Change(version=_text(_need(c, "version", "changes"), "changes.version"),
               date=_date(_need(c, "date", "changes"), "changes.date"),
               summary=_text(_need(c, "summary", "changes"), "changes.summary"))
        for c in _need(raw, "changes", "규칙 DB")
    )
    if not changes or changes[-1].version != db_version:
        raise RuleError("changes의 마지막 항목 버전이 db_version과 같아야 합니다. 바꾼 내용을 changes에 적으십시오.")
    if len({c.version for c in changes}) != len(changes):
        raise RuleError("changes에 같은 버전이 두 번 있습니다.")

    expected = _need(raw, "content_sha256", "규칙 DB")
    actual = content_hash(raw)
    if expected != actual:
        raise RuleError(
            "규칙 내용이 바뀌었는데 버전 기록이 갱신되지 않았습니다. "
            "scripts/bump_rules.py로 새 버전과 바꾼 이유를 적으십시오."
        )

    sources = {sid: _parse_source(sid, s) for sid, s in _need(raw, "sources", "규칙 DB").items()}
    programs = tuple(_parse_program(p, sources, i) for i, p in enumerate(_need(raw, "programs", "규칙 DB")))
    ids = [p.id for p in programs]
    if len(set(ids)) != len(ids):
        raise RuleError("programs에 같은 id가 두 번 있습니다.")

    return RuleDB(
        db_version=db_version,
        updated_at=_date(_need(raw, "updated_at", "규칙 DB"), "updated_at"),
        disclaimer=_text(_need(raw, "disclaimer", "규칙 DB"), "disclaimer"),
        sources=sources,
        programs=programs,
        changes=changes,
        excluded=tuple(raw.get("excluded", [])),
        usage_review=raw.get("usage_review"),
        path=path,
    )


def load_rules(path: Path | str | None = None) -> RuleDB:
    path = Path(path) if path else DEFAULT_RULES_PATH
    try:
        raw = json.loads(path.read_text(encoding="utf-8"), parse_float=_reject_float)
    except FileNotFoundError:
        raise RuleError(f"규칙 파일이 없습니다: {path}") from None
    except json.JSONDecodeError as exc:
        raise RuleError(f"규칙 파일 JSON 형식 오류: {exc}") from None
    return parse_rules(raw, path)


def _reject_float(text: str):
    # 0.1 같은 실수는 이진수로 저장하면 오차가 생긴다. 규칙 숫자는 전부 문자열로 적는다.
    raise RuleError(f"규칙 파일에 따옴표 없는 실수가 있습니다: {text}. \"{text}\"처럼 문자열로 적으십시오.")


# ── 사용자 지정 조건 (Pioneer Custom) ────────────────────


def custom_program(
    profit_target_pct: str | Decimal,
    max_loss_pct: str | Decimal,
    daily_loss_pct: str | Decimal | None,
    max_loss_type: str = "static",
    daily_reference: str = "day_start_equity",
    daily_amount_base: str = "reference",
    reset_time: str = "00:00",
    reset_timezone: str = "UTC",
    min_trading_days: int = 0,
    time_limit_days: int | None = None,
) -> Program:
    """사용자가 직접 정한 평가 조건. 규칙 파일과 같은 검사를 거친다(틀리면 한국어 RuleError).

    - 측정 기준은 자산(미실현손익 포함)으로 고정한다. 우리 데이터가 자산 표본뿐이라서다.
    - 일일 기준값 기본은 리셋 시각의 자산(day_start_equity). 잔고·큰 값도 고를 수 있지만
      실제 잔고 데이터가 없어 자산으로 대신하므로 엔진이 늘 '추정'으로 표시한다.
    - min_trading_days=0 = 최소 거래일 없음. time_limit_days가 None이나 0이면 기한 없음("none").
    - 리셋 시각·시간대는 일일 손실을 꺼도 하루 경계로 남는다(마감 최고 자산 추적·거래일 계산).
    """
    no_limit = time_limit_days is None or (type(time_limit_days) is int and time_limit_days == 0)

    def _pct_arg(value):
        # 실수(float)는 이진수 오차가 있어 규칙 파일처럼 막는다(검사기가 한국어 오류를 낸다). Decimal·정수는 글자로.
        return value if value is None or isinstance(value, float) else str(value)
    raw = {
        "id": "pioneer-custom",
        "firm": "Pioneer",
        "program": "Custom",
        "stage": "evaluation",
        "phase": 1,
        "phases_total": 1,
        "verification": "custom",
        "status": "enabled",
        "account_model": "own_wallet",  # 내 지갑 기록을 내가 정한 조건에 대입
        "account_sizes_usd": [],
        "profit_target": {"pct": _pct_arg(profit_target_pct), "measured_on": "equity"},
        "max_loss": {"pct": _pct_arg(max_loss_pct), "type": max_loss_type, "amount_base": "initial_balance", "measured_on": "equity"},
        "daily_loss": None if daily_loss_pct is None else {
            "pct": _pct_arg(daily_loss_pct), "reference": daily_reference, "amount_base": daily_amount_base,
            "measured_on": "equity", "reset_time": reset_time, "reset_timezone": reset_timezone,
        },
        "day_reset": {"time": reset_time, "timezone": reset_timezone},
        "min_trading_days": min_trading_days,
        "time_limit_days": "none" if no_limit else time_limit_days,
        "notes": ["사용자 지정 조건"],
    }
    return _parse_program(raw, {}, 0)
