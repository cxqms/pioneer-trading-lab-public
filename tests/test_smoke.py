"""화면·주소 검사 기본 점검 테스트.

주소와 응답은 전부 가상의 값이다. 앱 테스트는 진짜 Hyperliquid에 요청하지 않는다.
"""

import re
from decimal import Decimal
from pathlib import Path

import pandas as pd
from streamlit.testing.v1 import AppTest

from src.hyperliquid.client import is_valid_address, mask_address, normalize_address
from src.ui_text import (
    COL_ACTUAL, COL_CLOSEST, ESTIMATED, METRIC_DATA, MODE_DAILY, NOTE_SUB_ACCOUNT, OVERVIEW_TITLE, VERDICT_LABELS,
    VIEW_RULES, WARN_PARTIAL, col_scenario, verdict_text,
)
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeResponse, load_fake_responses

APP_PATH = str(Path(__file__).resolve().parent.parent / "app.py")


def test_valid_address_is_accepted():
    assert is_valid_address(FAKE_ADDRESS)
    assert is_valid_address("  " + FAKE_ADDRESS.upper().replace("0X", "0x") + "  ")


def test_invalid_addresses_are_rejected():
    assert not is_valid_address("")
    assert not is_valid_address("0x123")  # 너무 짧음
    assert not is_valid_address(FAKE_ADDRESS[2:])  # 0x 없음
    assert not is_valid_address(FAKE_ADDRESS + "0")  # 너무 김
    assert not is_valid_address("0x" + "zz" * 20)  # 16진수 아님


def test_normalize_and_mask():
    assert normalize_address("  0xABCDEF0123456789ABCDEF0123456789ABCDEF01 ") == (
        "0xabcdef0123456789abcdef0123456789abcdef01"
    )
    assert mask_address(FAKE_ADDRESS) == "0xab12...ab12"


def metric(at: AppTest, label: str) -> str:
    return next(m.value for m in at.metric if m.label == label)


def submit(at: AppTest, address: str) -> AppTest:
    at.text_input[0].input(address)
    at.button[0].click().run(timeout=30)
    return at


def show(at: AppTest, view: str, key: str = "result_view") -> AppTest:
    """결과 화면 구역(또는 규칙 대입 안의 보기)을 고른다. 고른 것만 화면에 그려진다(Day 13)."""
    at.segmented_control(key=key).set_value(view).run(timeout=30)
    assert not at.exception
    return at


def captions(at: AppTest) -> str:
    return " ".join(c.value for c in at.caption)


def overview_line(at: AppTest) -> str:
    """한눈에 보기의 규칙 대입 줄."""
    return next(m.value for m in at.markdown if m.value.startswith(OVERVIEW_TITLE))


def badge_counts(line: str) -> dict[str, int]:
    """":green-badge[목표 도달 2]" → {"목표 도달": 2}"""
    return {label: int(n) for label, n in re.findall(r"-badge\[(.+?) (\d+)\]", line)}


def test_app_renders_without_error(block_network):
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    assert not at.exception
    assert at.title[0].value == "Pioneer Trading Lab"
    assert block_network.calls == []  # 주소를 넣기 전에는 요청하지 않음


def test_app_shows_rule_db_with_versions_and_sources(block_network):
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    assert any(e.label.startswith("프랍펌 평가 규칙 · DB ") for e in at.expander)
    table = at.dataframe[0].value
    assert set(table["회사"]) == {"예시 회사 A", "예시 회사 B"}
    assert "공식 원문 확인" in set(table["확인 상태"])
    medium = table[table["프로그램"] == "균형형"].iloc[0]
    assert (medium["수익 목표"], medium["일일 손실"]) == ("12%", "4%")
    assert medium["하루 기준 시각"] == "00:00 UTC (한국 09:00)"
    assert set(table["상태"]) == {"사용"} and medium["시행일"] == "2026-12-01"
    assert table[table["회사"] == "예시 회사 A"]["시행일"].eq("원문에 없음").all()
    assert any("법률 검토" in i.value for i in at.info)

    at.selectbox(key="rule_program").set_value("예시 회사 B 균형형 · 평가").run(timeout=30)
    assert not at.exception
    text = " ".join(m.value for m in at.markdown)
    assert "example.com/firm-b/rules" in text
    assert "확인할 수 없는 조건" in text
    assert block_network.calls == []


def test_app_rejects_bad_address_without_request(block_network):
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), "0x123")
    assert not at.exception
    assert len(at.error) == 1
    assert block_network.calls == []


def test_app_shows_snapshot_for_good_address(block_network):
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    assert len(at.error) == 0
    assert {c["type"] for c in block_network.calls} == {
        "clearinghouseState",
        "portfolio",
        "userFillsByTime",
        "userTwapSliceFillsByTime",
        "userFunding",
        "userNonFundingLedgerUpdates",
        "delegatorSummary",
        "delegatorHistory",
    }
    assert any("0xab12...ab12" in s.value for s in at.subheader)
    # 한눈에 보기 (늘 보임)
    assert metric(at, "지금 계좌 금액") == "$10,010"  # 가상 portfolio month 마지막 값
    # 순실현손익 = 0 - 수수료 1.5 + 펀딩비 -0.0375 = -1.5375
    assert metric(at, "30일 순손익 (선물)") == "-$1.54"
    assert metric(at, METRIC_DATA) == "다 받음"
    assert "프로그램 6개" in overview_line(at)
    # 처음 구역은 성과: 같은 주문(oid 1001)이 두 번 체결 → 체결 2건, 주문 1개
    assert at.segmented_control(key="result_view").value == "성과"
    assert "체결 2건 · 주문 1개" in captions(at)
    perp_row = find_table(at, "지금 금액").iloc[0]
    assert perp_row["범위"].startswith("무기한선물") and pd.isna(perp_row["지금 금액"])  # 가상 portfolio의 perp 기록은 비어 있음
    assert not any(m.label == "기본 선물 계좌" for m in at.metric)  # 원본 데이터 구역은 아직 안 그림
    assert len(at.warning) == 0  # 한도에 닿지 않았으므로 경고 없음

    show(at, "원본 데이터")
    assert metric(at, "기본 선물 계좌") == "$10,010.00"  # 가상 응답의 accountValue
    assert metric(at, "받은 체결") == "2건"
    assert len(at.warning) == 0


def test_app_shows_source_error_but_keeps_other_data(block_network):
    block_network.overrides["portfolio"] = FakeResponse(429, text="")
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    assert len(at.error) == 1
    assert "자산 기록" in at.error[0].value and "한도" in at.error[0].value
    assert len(at.warning) == 1  # 일부 빠짐 경고
    assert metric(at, METRIC_DATA) == "일부 빠짐"
    assert "자산 기록이 없어" in overview_line(at)
    show(at, "원본 데이터")
    assert metric(at, "기본 선물 계좌") == "$10,010.00"  # 다른 데이터는 그대로 보임
    assert len(at.error) == 1 and len(at.warning) == 1  # 구역을 바꿔도 맨 위 경고는 그대로


def test_app_survives_malformed_fill_and_single_point_history(block_network):
    # Day 7 보완: 이상한 체결(side "X", 수량 없음)과 표본 1개짜리 자산 이력
    fills = load_fake_responses()["userFillsByTime"]
    bad_side = {**fills[0], "side": "X", "tid": 990001}
    no_size = {k: v for k, v in {**fills[0], "tid": 990002}.items() if k != "sz"}
    block_network.overrides["userFillsByTime"] = FakeResponse(200, fills + [bad_side, no_size])
    one_point = {"accountValueHistory": [[FIXTURE_NOW_MS - 3_600_000, "10010.0"]], "pnlHistory": [[FIXTURE_NOW_MS - 3_600_000, "10.0"]], "vlm": "0"}
    block_network.overrides["portfolio"] = FakeResponse(200, [["month", one_point]])

    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    assert any("형식이 이상한 기록 2건" in w.value for w in at.warning)
    assert "체결 2건 ·" in captions(at)  # 정상 체결만 셈
    assert metric(at, "가장 크게 잃은 폭 (선물)") == "계산 못 함"
    assert metric(at, "넣고 뺀 돈 (어림)") == "계산 못 함"
    table = next(df.value for df in at.dataframe if "잃은 기간" in df.value.columns)
    total = table[table["범위"].str.startswith("계좌 전체")].iloc[0]
    assert total["잃은 기간"] == "계산 불가" and pd.isna(total["가장 크게 잃은 폭"])  # 0이 아니라 빈칸
    assert "계좌 전체:" in captions(at) and "계산할 수 없습니다" in captions(at)


def test_app_renders_eligibility_and_replay_with_perp_history(block_network):
    # Day 11: Perp 자산 이력이 있어야 규칙 대입·리플레이 화면이 그려진다(기본 가상 응답은 Perp 기록이 비어 있음).
    # 같은 판정이 위 자세히 보기와 리플레이에 함께 나와도 화면 요소가 겹치지 않아야 한다.
    use_perp_history(block_network)

    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    show(at, VIEW_RULES)
    headings = [m.value for m in at.markdown]
    assert any(f"{VIEW_RULES} (시험판)" in h for h in headings)
    assert any("한 번 시작했다면" in h for h in headings)
    assert list(find_table(at, COL_ACTUAL).columns) == ["프로그램", col_scenario("$100,000"), "결과가 난 규칙·시각(한국)", COL_ACTUAL]

    # 한눈에 보기의 판정 개수 = 아래 판정 표의 가상 계좌 열을 센 것
    table = find_table(at, COL_ACTUAL)
    counts = badge_counts(overview_line(at))
    assert sum(counts.values()) == len(table) == 6
    for label in VERDICT_LABELS.values():
        assert counts[label] == table[col_scenario("$100,000")].str.startswith(label).sum()

    show(at, MODE_DAILY, key="eval_mode")
    headings = [m.value for m in at.markdown]
    assert any("날마다 새로 시작했다면" in h for h in headings)
    assert not any("한 번 시작했다면" in h for h in headings)


def test_eval_settings_survive_switching_sections(block_network):
    # Day 13: 다른 구역에 다녀와도 계좌 규모·보기 선택이 남고, 한눈에 보기도 그 규모를 따른다
    use_perp_history(block_network)
    at = show(submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS), VIEW_RULES)
    at.selectbox(key="eval_size").select_index(-1).run(timeout=30)  # 가장 큰 규모($200,000)
    show(at, MODE_DAILY, key="eval_mode")
    assert "$200,000 계좌로 환산 · 프로그램 5개" in overview_line(at)
    assert "이 크기 계좌가 없는 프로그램 1개" in overview_line(at)  # 예시 회사 A 1단계 표준은 $200,000 계좌가 없음

    show(at, "성과")
    assert not any(s.key == "eval_size" for s in at.selectbox)  # 규칙 대입 입력칸은 화면에 없음
    assert "$200,000 계좌로 환산" in overview_line(at)
    show(at, VIEW_RULES)
    assert at.selectbox(key="eval_size").value == Decimal("200000")
    assert at.segmented_control(key="eval_mode").value == MODE_DAILY


def use_perp_history(fake, values=(10000, 10500, 11100, 10400, 10450), vlm="0"):
    """하루 간격 Perp 자산 이력을 가상 응답에 넣는다(입출금 없음). 기본 곡선은 3일째 +11%.

    vlm을 크게 주면 공식 30일 거래량보다 받은 체결이 적어 '체결 일부 빠짐'이 된다."""
    day = 86_400_000
    times = [FIXTURE_NOW_MS - (len(values) - i) * day for i in range(len(values))]
    body = {
        "accountValueHistory": [[t, str(v)] for t, v in zip(times, values)],
        "pnlHistory": [[t, str(v - values[0])] for t, v in zip(times, values)],
        "vlm": vlm,
    }
    fake.overrides["portfolio"] = FakeResponse(200, [["month", body], ["perpMonth", body]])


def find_table(at: AppTest, column: str) -> pd.DataFrame:
    """그 열이 있는 첫 표."""
    return next(d.value for d in at.dataframe if column in d.value.columns)


def program_rows(at: AppTest, column: str) -> list[str]:
    return list(find_table(at, column)["프로그램"])


def detail_line(at: AppTest, rule: str = "수익 목표") -> str:
    """자세히 보기 규칙 표에서 그 규칙의 선."""
    checks = find_table(at, COL_CLOSEST).set_index("규칙")
    return checks.loc[rule, "선"]


def test_custom_program_row_follows_inputs_and_disappears_when_off(block_network):
    # Day 12: 내 조건을 켜면 판정 표·리플레이 표에 한 줄, 조건을 바꾸면 결과도 바뀌고, 끄면 남지 않는다
    # Day 13: 표가 두 보기로 나뉘고 목표선은 자세히 보기로 옮겨짐. 구역을 오가도 내 조건은 남는다.
    use_perp_history(block_network)
    at = show(submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS), VIEW_RULES)
    custom = "Pioneer Custom · 평가"
    assert custom not in program_rows(at, COL_ACTUAL)

    at.toggle(key="custom_on").set_value(True).run(timeout=30)
    assert not at.exception
    assert custom in program_rows(at, COL_ACTUAL)
    assert "프로그램 6개" in overview_line(at)  # 한눈에 보기는 내 조건을 세지 않음
    row = find_table(at, COL_ACTUAL).set_index("프로그램").loc[custom]
    assert row[col_scenario("$100,000")].startswith(VERDICT_LABELS["TARGET OBSERVED"])  # 3일째 +11%
    at.selectbox(key="eval_program").select(custom).run(timeout=30)
    assert detail_line(at) == "$110,000.00"  # 기본 목표 10%

    at.number_input(key="custom_target").set_value(50.0).run(timeout=30)
    row = find_table(at, COL_ACTUAL).set_index("프로그램").loc[custom]
    assert detail_line(at) == "$150,000.00"
    # 목표 50%면 3일째 +11%는 목표가 아니고, 4일째 −6.3%가 일일 손실 3%를 넘는다 → 이전 결과(목표 도달)가 남지 않음
    assert row[col_scenario("$100,000")].startswith(VERDICT_LABELS["BREACH OBSERVED"])

    show(at, MODE_DAILY, key="eval_mode")
    assert custom in program_rows(at, "목표 먼저 비율")
    at.selectbox(key="replay_program").select(custom).run(timeout=30)
    assert not at.exception

    # 다른 구역에 다녀와도 내 조건(켜짐·목표 50%)이 그대로
    show(at, "원본 데이터")
    show(at, VIEW_RULES)
    assert at.toggle(key="custom_on").value and at.number_input(key="custom_target").value == 50.0
    assert custom in program_rows(at, "목표 먼저 비율")

    # 리플레이 보기에서 끄고 한 번 시작 보기로 돌아와도 내 조건 줄·선택이 남지 않는다
    at.toggle(key="custom_on").set_value(False).run(timeout=30)
    assert not at.exception
    assert custom not in program_rows(at, "목표 먼저 비율")
    show(at, "한 번 시작", key="eval_mode")
    assert custom not in program_rows(at, COL_ACTUAL)
    assert at.selectbox(key="eval_program").value != custom


def test_min_trading_days_is_not_counted_when_fills_are_partial(block_network):
    # Day 14 QA D2: 체결을 일부만 받았으면 거래한 날이 적게 세질 수 있어 '확인 못 함 · 추정'으로 둔다
    use_perp_history(block_network, vlm="999999")
    at = show(submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS), VIEW_RULES)
    assert any(WARN_PARTIAL in w.value for w in at.warning)
    at.toggle(key="custom_on").set_value(True).run(timeout=30)
    at.number_input(key="custom_min_days").set_value(1).run(timeout=30)
    custom = "Pioneer Custom · 평가"
    at.selectbox(key="eval_program").select(custom).run(timeout=30)
    assert not at.exception
    checks = find_table(at, COL_CLOSEST).set_index("규칙")
    assert checks.loc["최소 거래일", "결과"] == f"확인 못 함 · {ESTIMATED}"
    row = find_table(at, COL_ACTUAL).set_index("프로그램").loc[custom]
    assert row[col_scenario("$100,000")] == verdict_text("TARGET OBSERVED", True)

    # 같은 자산 이력에서 5거래일을 요구하면 3일째 목표 인정이 불가능하고 4일째 손실이 먼저다.
    at.number_input(key="custom_min_days").set_value(5).run(timeout=30)
    assert not at.exception
    row = find_table(at, COL_ACTUAL).set_index("프로그램").loc[custom]
    assert row[col_scenario("$100,000")].startswith(VERDICT_LABELS["BREACH OBSERVED"])


def test_partial_fills_that_already_show_enough_days_count_as_met(block_network):
    # Day 15: 체결이 일부 빠져도, 목표에 닿기 전에 확인된 거래일이 기준 이상이면 '도달'(빠진 체결은 날을 늘릴 뿐)
    use_perp_history(block_network, vlm="999999")
    day = 86_400_000
    fill = load_fake_responses()["userFillsByTime"][0]
    early = [dict(fill, time=FIXTURE_NOW_MS - 4 * day - 3_600_000, tid=901, oid=901)]  # 둘째 표본 1시간 전
    block_network.overrides["userFillsByTime"] = FakeResponse(200, early)
    at = show(submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS), VIEW_RULES)
    assert any(WARN_PARTIAL in w.value for w in at.warning)
    at.toggle(key="custom_on").set_value(True).run(timeout=30)
    at.number_input(key="custom_min_days").set_value(1).run(timeout=30)
    at.selectbox(key="eval_program").select("Pioneer Custom · 평가").run(timeout=30)
    assert not at.exception
    checks = find_table(at, COL_CLOSEST).set_index("규칙")
    assert checks.loc["최소 거래일", "결과"] == "도달"


def test_flow_check_compares_only_samples_after_the_ledger_window_starts(block_network):
    # Day 16 (W04): 자산 표본은 30일 구간보다 일찍 시작할 수 있지만 원장은 구간 시작부터만 받는다.
    # 구간 시작 전 이체(원장에 없음) 때문에 '차이가 있습니다'라고 하면 안 된다.
    day = 86_400_000
    fixed = load_fake_responses()
    month = {
        "accountValueHistory": [[FIXTURE_NOW_MS - 30 * day - 6 * 3_600_000, "5000.0"],
                                [FIXTURE_NOW_MS - 29 * day, "1000.0"],  # 구간 시작 전에 4,000 출금(원장 밖)
                                [FIXTURE_NOW_MS, "11010.0"]],  # 이틀 전 10,000 입금(원장에 있음) + 손익 10
        "pnlHistory": [[FIXTURE_NOW_MS - 30 * day - 6 * 3_600_000, "0.0"], [FIXTURE_NOW_MS - 29 * day, "0.0"],
                       [FIXTURE_NOW_MS, "10.0"]],
        "vlm": "12000.0",
    }
    block_network.overrides["portfolio"] = FakeResponse(
        200, [[k, month] if k == "month" else [k, v] for k, v in fixed["portfolio"]])
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    found = []
    for view in ("성과", "원본 데이터"):
        at = show(at, view)
        assert not at.exception
        found += [m.value for m in list(at.success) + list(at.warning) if "입출금 기록 합계" in m.value]
    assert found and all("→ 맞습니다" in v for v in found)
    assert all("비교 기간" in v for v in found)


def test_staking_and_sub_account_notices_say_what_is_known(block_network):
    # Day 16 (W04): 하위 계정 이체는 대조 구간을 맞추자 1센트까지 맞았다. 남은 차이는 HYPE 스테이킹 쪽(원인 미확인).
    me = normalize_address(FAKE_ADDRESS)
    other = "0x" + "1" * 40
    ledger = load_fake_responses()["userNonFundingLedgerUpdates"] + [
        {"time": FIXTURE_NOW_MS - 3_600_000, "hash": "0x" + "0" * 64,
         "delta": {"type": "cStakingTransfer", "token": "HYPE", "amount": "500.0", "isDeposit": True}},
        {"time": FIXTURE_NOW_MS - 7_200_000, "hash": "0x" + "0" * 64,
         "delta": {"type": "subAccountTransfer", "usdc": "100.0", "user": me, "destination": other}},
    ]
    block_network.overrides["userNonFundingLedgerUpdates"] = FakeResponse(200, ledger)
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    infos = [i.value for i in at.info]
    staking = [v for v in infos if "스테이킹" in v]
    assert staking and "영향이 없습니다" in staking[0]  # v0.2.3: 원인 대신 받은 숫자로 말한다(이 가상 데이터는 스테이킹 API가 비어 있음)
    sub = [v for v in infos if NOTE_SUB_ACCOUNT in v]
    assert sub and "입출금 대조가 맞지 않을 수" not in sub[0]


def test_failed_new_query_does_not_leave_the_previous_wallet_on_screen(block_network):
    # Day 17: 새로 조회하다 실패하면 앞서 본 지갑 결과가 그 아래 그대로 남아 새 결과처럼 보이면 안 된다
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert any("일 성과 (무기한선물)" in m.value for m in at.markdown)
    at = submit(at, "0x1234")  # 형식이 틀린 주소
    assert any("주소 형식" in e.value for e in at.error)
    assert not any("일 성과 (무기한선물)" in m.value for m in at.markdown)


def test_unexpected_error_shows_a_plain_message_and_no_old_result(block_network):
    # 예상 못 한 오류: 내부 오류 내용(스택 트레이스) 대신 알기 쉬운 문장, 이전 결과도 남기지 않는다
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    block_network.overrides["clearinghouseState"] = RuntimeError("내부 오류 /Users/someone/secret/path")
    at = submit(at, FAKE_ADDRESS)
    assert not at.exception
    errors = [e.value for e in at.error]
    assert errors and all("/Users/" not in v and "Traceback" not in v for v in errors)
    assert not any("일 성과 (무기한선물)" in m.value for m in at.markdown)


# ── 사람 검토(v0.2.1)에서 자동 테스트로 대신한 항목 ─────────────


def test_switching_sections_does_not_fetch_again(block_network):
    # 체크리스트 4-4: 결과 화면에서 구역을 오가도 Hyperliquid에 다시 요청하지 않는다
    use_perp_history(block_network)
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    sent = len(block_network.calls)
    for view in (VIEW_RULES, "원본 데이터", "성과", VIEW_RULES):
        at = show(at, view)
    assert len(block_network.calls) == sent


def test_no_network_shows_plain_korean_errors(block_network):
    # 체크리스트 4-5: 인터넷이 끊기면 앱이 멈추지 않고, 데이터마다 알기 쉬운 한국어 오류만 보인다
    import requests

    for kind in ("clearinghouseState", "portfolio", "userFillsByTime", "userTwapSliceFillsByTime",
                 "userFunding", "userNonFundingLedgerUpdates"):
        block_network.overrides[kind] = requests.ConnectionError("network down /Users/someone/path")
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert not at.exception
    errors = [e.value for e in at.error]
    assert len(errors) == 6
    assert all("/Users/" not in v and "Traceback" not in v for v in errors)
    assert all(re.search(r"[가-힣]", v) for v in errors)


def test_second_wallet_replaces_the_first(block_network):
    # 체크리스트 1-7: 다른 지갑으로 다시 조회하면 새 지갑만 보이고 앞 지갑이 섞이지 않는다
    other = "0x" + "2" * 40
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    assert any(mask_address(FAKE_ADDRESS) in h.value for h in at.subheader)
    at = submit(at, other)
    heads = [h.value for h in at.subheader]
    assert any(mask_address(other) in h for h in heads)
    assert not any(mask_address(FAKE_ADDRESS) in h for h in heads)
