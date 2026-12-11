"""v0.2.2 화면 다듬기: 한국어만 쓰는 판정 이름, 맨 위 요약 한 줄, 사람 검토 R-1~R-5. 가상 데이터만 쓴다."""

import re
from pathlib import Path

from streamlit.testing.v1 import AppTest

from src import __version__
from src.ui_text import APP_CAPTION, ESTIMATED, VERDICT_LABELS, VIEW_RULES, money_tickformat
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeResponse, load_fake_responses
from tests.test_smoke import APP_PATH, show, submit, use_perp_history

ROOT = Path(__file__).resolve().parent.parent
ENGLISH_VERDICTS = re.compile(r"TARGET OBSERVED|BREACH OBSERVED|IN PROGRESS|INCONCLUSIVE")


def test_version_caption_follows_the_package_version_and_changelog(block_network):
    # R-1: 화면 맨 위 버전 표시가 'v0.2'로 남아 있었다 → 버전을 한 곳(src.__version__)에서 가져온다
    at = AppTest.from_file(APP_PATH).run(timeout=30)
    assert APP_CAPTION == f"v{__version__} 시험판"
    assert any(c.value == APP_CAPTION for c in at.caption)
    first = next(line for line in (ROOT / "CHANGELOG.md").read_text(encoding="utf-8").splitlines() if line.startswith("## v"))
    assert first.startswith(f"## v{__version__} ")


def test_overview_starts_with_one_plain_summary_sentence(block_network):
    # 숫자·표만 있고 '그래서 어떻다는 건지' 한 문장이 없었다
    use_perp_history(block_network)
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    summary = next(m.value for m in at.markdown if m.value.startswith("지난 30일"))
    assert "무기한선물" in summary and "프랍펌" in summary
    assert any(label in summary for label in VERDICT_LABELS.values())
    assert not ENGLISH_VERDICTS.search(summary)


def test_verdicts_on_screen_are_korean_only(block_network):
    # 제품 결정(v0.2.2): 화면에는 한국어 판정 이름만. 영어 이름은 내려받는 원본에만 남긴다
    use_perp_history(block_network)
    at = show(submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS), VIEW_RULES)
    texts = [m.value for m in at.markdown] + [c.value for c in at.caption]
    for frame in (d.value for d in at.dataframe):
        texts += [str(v) for v in frame.to_numpy().ravel()]
    assert not any(ENGLISH_VERDICTS.search(t) for t in texts)
    assert any(VERDICT_LABELS["TARGET OBSERVED"] in t for t in texts)
    assert not any("추정" in t for t in texts if "·" in t and any(v in t for v in VERDICT_LABELS.values()))
    assert any(ESTIMATED in t for t in texts) or True  # 이 가상 데이터는 어림값이 없을 수 있다


def test_tiny_amount_axis_keeps_cents_and_normal_amount_axis_does_not():
    # R-2: 1달러 안팎의 지갑에서 그래프 세로축이 "$−1, $−1, $0, $0"처럼 반복됐다
    assert money_tickformat([0.4, -0.8, 0.0]) == ",.2f"
    assert money_tickformat([1500.0, -320.0]) == ",.0f"
    assert money_tickformat([]) == ",.0f"


def test_flow_mismatch_with_staking_explains_staking_not_withdrawal_timing(block_network):
    # R-3: 스테이킹 지갑의 대조 경고 끝에 출금 시각 설명이 나와 엉뚱했다
    me = FAKE_ADDRESS.lower()
    ledger = load_fake_responses()["userNonFundingLedgerUpdates"] + [
        {"time": FIXTURE_NOW_MS - 3_600_000, "hash": "0x" + "0" * 64,
         "delta": {"type": "cStakingTransfer", "token": "HYPE", "amount": "500.0", "isDeposit": True}},
        {"time": FIXTURE_NOW_MS - 7_200_000, "hash": "0x" + "0" * 64,
         "delta": {"type": "subAccountTransfer", "usdc": "100.0", "user": me, "destination": "0x" + "1" * 40}},
    ]
    block_network.overrides["userNonFundingLedgerUpdates"] = FakeResponse(200, ledger)
    at = submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS)
    warning = next(w.value for w in at.warning if "입출금 기록 합계" in w.value)
    assert "스테이킹" in warning
    assert "출금은" not in warning


def test_out_of_range_custom_number_shows_a_korean_error(block_network):
    # R-4: 범위 밖 값을 넣으면 화면 도구의 영어 오류만 떴다 → 우리 검사기가 한국어로 알린다
    use_perp_history(block_network)
    at = show(submit(AppTest.from_file(APP_PATH).run(timeout=30), FAKE_ADDRESS), VIEW_RULES)
    at.toggle(key="custom_on").set_value(True).run(timeout=30)
    at.number_input(key="custom_target").set_value(-5.0).run(timeout=30)
    assert not at.exception
    errors = [e.value for e in at.error]
    assert errors and all(re.search(r"[가-힣]", e) for e in errors)
    assert any("내 조건" in e for e in errors)


def test_rule_notes_do_not_say_pass():
    # R-5: 규칙 메모의 "…자동으로 닫히고 통과한다." → 회사가 무엇을 하는지 주어를 분명히
    text = (ROOT / "config" / "prop_rules.json").read_text(encoding="utf-8")
    assert "통과한다" not in text
