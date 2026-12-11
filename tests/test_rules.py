"""규칙 DB 읽기·검사 테스트. 'Example Prop'은 지어낸 회사다."""

import copy
import json
import subprocess
import sys
from decimal import Decimal as D
from pathlib import Path

import pytest

from src.eligibility.rules import (
    DEFAULT_RULES_PATH,
    ROOT,
    RuleError,
    content_hash,
    custom_program,
    load_rules,
    parse_rules,
)


def fake_db() -> dict:
    raw = {
        "schema_version": 1,
        "db_version": "2025-01-01.1",
        "updated_at": "2025-01-01",
        "disclaimer": "가상 규칙",
        "changes": [{"version": "2025-01-01.1", "date": "2025-01-01", "summary": "처음"}],
        "sources": {
            "example-official": {"name": "Example Prop 규칙", "kind": "official", "url": "https://example.com/rules", "retrieved_at": "2025-01-01",
                                 "terms": {"url": "https://example.com/terms", "checked_at": "2025-01-01", "summary": "가상 약관", "allows_quotes": True}},
            "example-dataset": {"name": "가상 데이터셋", "kind": "secondary", "url": "https://example.org/data.csv", "retrieved_at": "2025-01-01",
                                "license": "CC BY 4.0", "attribution": "Example Dataset, CC BY 4.0"},
        },
        "programs": [
            {
                "id": "example-standard-1",
                "firm": "Example Prop",
                "program": "Standard",
                "stage": "evaluation",
                "phase": 1,
                "phases_total": 2,
                "verification": "official",
                "checked_at": "2025-01-01",
                "rule_version": "2024-12-31",
                "effective_date": "2024-12-31",
                "account_model": "firm_simulated",
                "status": "enabled",
                "account_sizes_usd": ["5000", "10000"],
                "profit_target": {"pct": "8", "measured_on": "equity"},
                "max_loss": {"pct": "6", "type": "static", "amount_base": "initial_balance", "measured_on": "equity"},
                "daily_loss": {"pct": "3", "reference": "day_start_balance", "amount_base": "reference", "measured_on": "equity",
                               "reset_time": "00:30", "reset_timezone": "UTC"},
                "min_trading_days": None,
                "time_limit_days": 30,
                "trading_venue": "가상 거래소",
                "other_rules": [
                    {"name": "레버리지", "detail": "최대 5배", "can_check": True},
                    {"name": "뉴스 거래", "detail": "발표 전후 금지", "can_check": False},
                ],
                "citations": [
                    {"source": "example-official", "url": "https://example.com/rules#1", "supports": "목표·손실", "quote": "8% profit target"},
                    {"source": "example-dataset", "url": "https://example.org/data.csv", "supports": "대조"},
                ],
                "discrepancies": [
                    {"field": "daily_loss.pct", "chosen": "3", "other": "4", "other_source": "example-dataset", "resolution": "공식 원문 3%를 씀"},
                ],
            }
        ],
    }
    raw["content_sha256"] = content_hash(raw)
    return raw


def rehash(raw: dict) -> dict:
    raw["content_sha256"] = content_hash(raw)
    return raw


def program(raw: dict) -> dict:
    return raw["programs"][0]


# ── 정상 ────────────────────────────────────────────────


def test_valid_db_parses_with_decimals():
    db = parse_rules(fake_db())
    p = db.get("example-standard-1")
    assert p.profit_target.pct == D("8") and isinstance(p.max_loss.pct, D)
    assert p.daily_loss.reset_time == "00:30" and p.daily_loss.reference == "day_start_balance"
    assert p.account_sizes_usd == (D("5000"), D("10000"))
    assert p.label == "Example Prop Standard · 평가 1/2단계"
    assert [r.name for r in p.unchecked_rules] == ["뉴스 거래"]
    assert db.by_firm() == {"Example Prop": [p]}
    assert p.time_limit_days == 30 and p.min_trading_days is None
    assert p.discrepancies[0].chosen == "3" and p.discrepancies[0].other_source == "example-dataset"
    with pytest.raises(KeyError):
        db.get("없는-프로그램")


def test_time_limit_none_means_no_deadline_and_unstated_is_allowed():
    raw = fake_db()
    program(raw)["time_limit_days"] = "none"
    program(raw)["profit_target"]["measured_on"] = "unstated"
    p = parse_rules(rehash(raw)).programs[0]
    assert p.time_limit_days == "none" and p.profit_target.measured_on == "unstated"


# ── 버전 관리 ───────────────────────────────────────────


def test_editing_rules_without_bumping_version_is_rejected():
    raw = fake_db()
    program(raw)["profit_target"]["pct"] = "10"  # 지문을 다시 계산하지 않음
    with pytest.raises(RuleError, match="버전 기록이 갱신되지"):
        parse_rules(raw)


def test_editing_excluded_list_also_needs_a_version_bump():
    raw = fake_db()
    raw["excluded"] = ["새로 뺀 프로그램"]
    with pytest.raises(RuleError, match="버전 기록이 갱신되지"):
        parse_rules(raw)
    assert parse_rules(rehash(raw)).excluded == ("새로 뺀 프로그램",)


def test_last_change_must_match_db_version():
    raw = fake_db()
    raw["db_version"] = "2025-02-01.1"
    with pytest.raises(RuleError, match="db_version"):
        parse_rules(raw)


def test_bump_script_records_change_and_rehashes(tmp_path):
    path = tmp_path / "rules.json"
    raw = fake_db()
    program(raw)["profit_target"]["pct"] = "10"  # 고쳤지만 아직 버전 안 올림
    path.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    with pytest.raises(RuleError):
        load_rules(path)

    script = ROOT / "scripts" / "bump_rules.py"
    done = subprocess.run([sys.executable, str(script), "2025-02-01.1", "목표 8%→10%", "--path", str(path)],
                          capture_output=True, text=True)
    assert done.returncode == 0, done.stdout + done.stderr
    db = load_rules(path)
    assert db.db_version == "2025-02-01.1"
    assert [c.version for c in db.changes] == ["2025-01-01.1", "2025-02-01.1"]
    assert db.get("example-standard-1").profit_target.pct == D("10")

    again = subprocess.run([sys.executable, str(script), "2025-02-01.1", "중복", "--path", str(path)], capture_output=True, text=True)
    assert again.returncode == 1  # 같은 버전 두 번 금지


def test_bump_script_reverts_when_result_is_invalid(tmp_path):
    path = tmp_path / "rules.json"
    raw = fake_db()
    program(raw)["max_loss"]["type"] = "wobbly"
    original = json.dumps(raw, ensure_ascii=False, indent=2)
    path.write_text(original, encoding="utf-8")
    script = ROOT / "scripts" / "bump_rules.py"
    done = subprocess.run([sys.executable, str(script), "2025-02-01.1", "잘못된 수정", "--path", str(path)], capture_output=True, text=True)
    assert done.returncode == 1 and "되돌렸습니다" in done.stdout
    assert path.read_text(encoding="utf-8") == original


# ── 잘못된 값은 멈춘다 ───────────────────────────────────


def test_unquoted_float_in_file_is_rejected(tmp_path):
    path = tmp_path / "rules.json"
    text = json.dumps(fake_db(), ensure_ascii=False).replace('"pct": "8"', '"pct": 8.0')
    path.write_text(text, encoding="utf-8")
    with pytest.raises(RuleError, match="따옴표 없는 실수"):
        load_rules(path)


@pytest.mark.parametrize(
    "edit, message",
    [
        (lambda p: p["max_loss"].update(type="wobbly"), "허용되지 않습니다"),
        (lambda p: p["profit_target"].update(pct="0"), "0보다 크고"),
        (lambda p: p["profit_target"].update(pct="100"), "0보다 크고"),
        (lambda p: p["daily_loss"].update(reset_timezone="Mars/Base"), "알 수 없는 시간대"),
        (lambda p: p["daily_loss"].update(reset_time="24:00"), "HH:MM"),
        (lambda p: p.update(checked_at="29/11/2025"), "YYYY-MM-DD"),
        (lambda p: p.update(profit_target=None), "수익 목표"),
        (lambda p: p.update(phase=3), "phase"),
        (lambda p: p.update(account_sizes_usd=[]), "계좌 규모"),
        (lambda p: p.update(citations=[c for c in p["citations"] if c["source"] != "example-official"]), "공식 출처"),
        (lambda p: p["citations"].append({"source": "nowhere", "url": "https://x", "supports": "x"}), "출처 목록에 없는"),
        (lambda p: p["citations"][0].update(quote=" ".join(["word"] * 30)), "인용"),
        (lambda p: p["daily_loss"].update(pct="7"), "일일 손실이 최대 손실보다"),
        (lambda p: p.update(min_trading_days=-1), "0 이상의 정수"),
        (lambda p: p.update(account_model="somewhere"), "허용되지 않습니다"),
        (lambda p: p.update(status="maybe"), "허용되지 않습니다"),
        (lambda p: p.update(status="disabled"), "disabled_reason"),
        (lambda p: p.update(effective_date="2025-02-01"), "시행일"),
        (lambda p: p.pop("account_model"), "account_model"),
        (lambda p: p.update(time_limit_days=0), "none"),
        (lambda p: p.update(time_limit_days="forever"), "0 이상의 정수"),
    ],
)
def test_invalid_program_values_are_rejected(edit, message):
    raw = fake_db()
    edit(program(raw))
    with pytest.raises(RuleError, match=message):
        parse_rules(rehash(raw))


def test_cc_by_source_needs_attribution():
    raw = fake_db()
    del raw["sources"]["example-dataset"]["attribution"]
    with pytest.raises(RuleError, match="출처 표시"):
        parse_rules(rehash(raw))


def test_duplicate_program_ids_are_rejected():
    raw = fake_db()
    raw["programs"].append(copy.deepcopy(program(raw)))
    with pytest.raises(RuleError, match="같은 id"):
        parse_rules(rehash(raw))


def test_secondary_only_program_must_be_disabled_with_a_reason():
    # Day 8 착수 조건: 출처가 불명확하면 disabled
    raw = fake_db()
    p = program(raw)
    p["verification"] = "secondary"
    p["citations"] = [c for c in p["citations"] if c["source"] == "example-dataset"]
    with pytest.raises(RuleError, match="disabled로 둡니다"):
        parse_rules(rehash(raw))
    p.update(status="disabled", disabled_reason="공식 원문 미확인")
    db = parse_rules(rehash(raw))
    assert db.programs[0].status == "disabled" and db.programs[0].disabled_reason == "공식 원문 미확인"
    assert db.enabled_programs == ()


def test_official_source_needs_terms_and_quotes_follow_them():
    raw = fake_db()
    del raw["sources"]["example-official"]["terms"]
    with pytest.raises(RuleError, match="이용조건"):
        parse_rules(rehash(raw))
    raw = fake_db()
    raw["sources"]["example-official"]["terms"]["allows_quotes"] = False  # 인용 금지인데 인용이 있음
    with pytest.raises(RuleError, match="원문 인용을 저장하지 않습니다"):
        parse_rules(rehash(raw))
    program(raw)["citations"][0].pop("quote")
    db = parse_rules(rehash(raw))
    assert db.sources["example-official"].terms.allows_quotes is False


# ── 사용자 지정 조건 ─────────────────────────────────────


def test_custom_program():
    p = custom_program("10", "6", "3")
    assert p.verification == "custom" and p.checked_at is None
    assert p.status == "enabled" and p.account_model == "own_wallet" and p.effective_date is None
    assert p.profit_target.pct == D("10") and p.max_loss.type == "static"
    assert p.daily_loss.reset_timezone == "UTC"
    assert custom_program("10", "6", None).daily_loss is None
    with pytest.raises(RuleError):
        custom_program("0", "6", "3")
    with pytest.raises(RuleError):
        custom_program("10", "6", "3", max_loss_type="sideways")


# ── 실제 규칙 파일 ───────────────────────────────────────


def test_shipped_rule_file_is_valid():
    db = load_rules(DEFAULT_RULES_PATH)
    assert db.programs, "규칙이 하나도 없습니다"
    for p in db.programs:
        assert p.checked_at is not None
        assert p.citations
        if p.verification == "official":
            assert any(db.sources[c.source].kind == "official" for c in p.citations)
    assert db.changes[-1].version == db.db_version
    assert Path(DEFAULT_RULES_PATH).read_text(encoding="utf-8").endswith("\n")


def test_shipped_numbers_match_the_verified_plan_table():
    # 공개판 예시 규칙(지어낸 숫자). 실제 앱에서는 공식 원문 확인값을 적고, 바꾸려면 bump_rules.py로 버전을 올린다.
    db = load_rules(DEFAULT_RULES_PATH)
    expected = {
        "sample-a-standard": ("8", "5", "2.5", "01:00"),
        "sample-a-pro": ("11", "4", "2", "01:00"),
        "sample-a-fast": ("7", "3.5", "2.5", "01:00"),
        "sample-b-balanced": ("12", "8", "4", "00:00"),
    }
    for pid, (target, max_loss, daily, reset) in expected.items():
        p = db.get(pid)
        assert (p.profit_target.pct, p.max_loss.pct, p.daily_loss.pct) == (D(target), D(max_loss), D(daily)), pid
        assert p.max_loss.type == "static" and p.daily_loss.reset_time == reset and p.daily_loss.reset_timezone == "UTC"
        assert p.daily_loss.reference == "day_start_balance" and p.daily_loss.measured_on == "equity"
    # 예시 회사 A는 수익 목표 측정 기준이 안내에 없다 → 채우지 않는다
    assert db.get("sample-a-standard").profit_target.measured_on == "unstated"
    assert db.get("sample-b-balanced").profit_target.measured_on == "equity"
    # 공개판에는 실제 회사 링크가 없다: 출처는 모두 예시 주소
    assert all(s.url.startswith("https://example.com/") for s in db.sources.values())
    assert "지어낸" in db.disclaimer


def test_shipped_file_respects_terms_and_day8_fields():
    db = load_rules(DEFAULT_RULES_PATH)
    for p in db.programs:
        assert p.account_model == "firm_simulated" and p.status == "enabled"
        for c in p.citations:  # 이용조건상 인용 금지인 출처는 원문 문장이 없다
            terms = db.sources[c.source].terms
            assert terms is not None and (terms.allows_quotes or c.quote is None)
    assert db.get("sample-b-balanced").effective_date.isoformat() == "2026-12-01"
    assert db.get("sample-a-standard").effective_date is None  # 안내에 시행일 없음 → 비움
    assert db.usage_review and "법률 검토" in db.usage_review


def test_custom_program_defaults_day12():
    p = custom_program("10", "6", "3")
    assert p.daily_loss.reference == "day_start_equity"  # 기본은 리셋 시각의 자산
    assert p.min_trading_days == 0  # 0 = 최소 거래일 없음
    assert p.time_limit_days == "none"
    assert (p.day_reset_time, p.day_reset_timezone) == ("00:00", "UTC")
    assert p.label == "Pioneer Custom · 평가"


@pytest.mark.parametrize("given, expected", [(None, "none"), (0, "none"), (5, 5)])
def test_custom_time_limit_none_and_zero_become_none(given, expected):
    assert custom_program("10", "6", "3", time_limit_days=given).time_limit_days == expected


@pytest.mark.parametrize("bad", [-1, 2.5, True, False, "3", "abc"])
def test_custom_time_limit_rejects_bad_integers(bad):
    with pytest.raises(RuleError, match="정수"):
        custom_program("10", "6", "3", time_limit_days=bad)


@pytest.mark.parametrize("bad", [-1, 1.5, True, "2", None])
def test_custom_min_trading_days_rejects_bad_integers(bad):
    if bad is None:  # None은 '원문에 없음'이라 사용자 지정에선 쓰지 않지만 오류는 아니다
        assert custom_program("10", "6", "3", min_trading_days=None).min_trading_days is None
        return
    with pytest.raises(RuleError, match="정수"):
        custom_program("10", "6", "3", min_trading_days=bad)


@pytest.mark.parametrize("bad", ["NaN", "nan", "sNaN", "Infinity", "-Infinity", "inf"])
def test_custom_pct_rejects_nan_and_infinity_in_korean(bad):
    for args in [(bad, "6", "3"), ("10", bad, "3"), ("10", "6", bad)]:
        with pytest.raises(RuleError, match="NaN·무한대"):
            custom_program(*args)


@pytest.mark.parametrize("bad", ["-5", "0", "100", "150", "1e3"])
def test_custom_pct_rejects_out_of_range(bad):
    with pytest.raises(RuleError, match="0보다 크고 100보다 작아야"):
        custom_program(bad, "6", "3")


@pytest.mark.parametrize("bad", ["abc", "", 10.0, None])
def test_custom_pct_rejects_non_numbers(bad):
    with pytest.raises(RuleError):
        custom_program(bad, "6", "3")


def test_custom_keeps_reset_time_without_daily_loss():
    p = custom_program("10", "6", None, max_loss_type="trailing_eod", reset_time="17:00", reset_timezone="America/New_York")
    assert p.daily_loss is None
    assert (p.day_reset_time, p.day_reset_timezone) == ("17:00", "America/New_York")


@pytest.mark.parametrize("kw", [{"reset_time": "24:00"}, {"reset_time": "7:00"}, {"reset_timezone": "Mars/Base"}])
def test_custom_rejects_bad_reset(kw):
    with pytest.raises(RuleError):
        custom_program("10", "6", None, **kw)


def test_day_reset_must_match_daily_reset():
    from src.eligibility.rules import _parse_program

    raw = {
        "id": "x", "firm": "X", "program": "Y", "stage": "evaluation", "phase": 1, "phases_total": 1,
        "verification": "custom", "status": "enabled", "account_model": "own_wallet", "account_sizes_usd": [],
        "profit_target": {"pct": "10", "measured_on": "equity"},
        "max_loss": {"pct": "6", "type": "static", "amount_base": "initial_balance", "measured_on": "equity"},
        "daily_loss": {"pct": "3", "reference": "day_start_equity", "amount_base": "reference",
                       "measured_on": "equity", "reset_time": "00:00", "reset_timezone": "UTC"},
        "day_reset": {"time": "17:00", "timezone": "America/New_York"},
    }
    with pytest.raises(RuleError, match="일일 손실 리셋 시각과 다릅니다"):
        _parse_program(raw, {}, 0)


def test_rule_db_programs_get_day_reset_from_daily_loss():
    db = load_rules()
    for p in db.programs:
        assert (p.day_reset_time, p.day_reset_timezone) == (p.daily_loss.reset_time, p.daily_loss.reset_timezone)
