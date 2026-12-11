"""v0.3.5 결과 이미지 한 장: 화면에 나온 값을 그대로 옮긴 PNG. 주소·응답·숫자는 전부 가상의 값이다."""

import io
import re
from decimal import Decimal
from pathlib import Path

import pytest
from PIL import Image
from streamlit.testing.v1 import AppTest

from src import report_image
from src.eligibility.rules import load_rules
from src.report_image import FONT_FILES, ReportCard, RuleRow, WIDTH, layout, plain, render_png
from src.ui_text import (
    COL_ACTUAL, ESTIMATED, FIRST_EVENT_ONLY, NO_AFFILIATION, NOT_A_PASS, REPORT_BUTTON, VERDICT_LABELS, VIEW_RULES,
    WARN_PARTIAL, WARN_WHERE, col_scenario,
)
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeResponse, load_fake_responses
from tests.test_smoke import APP_PATH, find_table, show, submit, use_perp_history

ROOT = Path(__file__).resolve().parent.parent
FULL_ADDRESS = re.compile(r"0[xX][0-9a-fA-F]{40}")


@pytest.fixture
def cards(monkeypatch):
    """app이 만든 이미지 내용(ReportCard)을 모은다. 마지막 것이 지금 화면의 것이다."""
    made = []

    def capture(*args, **kwargs):
        made.append(ReportCard(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(report_image, "ReportCard", capture)
    return made


def open_app() -> AppTest:
    at = AppTest.from_file(APP_PATH, default_timeout=60).run()
    return submit(at, FAKE_ADDRESS)


def all_text(card: ReportCard) -> str:
    return " ".join([card.title, card.period, card.fetched, card.summary, card.rules_title, card.rules_note, card.version,
                     *[x for m in card.metrics for x in m], *[f"{r.program} {r.label} {r.detail}" for r in card.rows],
                     *card.alerts, *card.warnings, *card.footnotes])


def drawn(card: ReportCard) -> str:
    items, _ = layout(card)
    return re.sub(r"\s+", "", "".join(i.text for i in items))


def squeeze(text: str) -> str:
    return re.sub(r"\s+", "", text)


# ── 화면 값과 이미지 값이 같다 ─────────────────────────────


def test_image_numbers_are_exactly_the_overview_numbers(block_network, cards):
    use_perp_history(block_network)
    at = open_app()
    on_screen = [(m.label, m.value) for m in at.metric][:5]
    assert on_screen[0][0] == "지금 계좌 금액"
    assert list(cards[-1].metrics) == on_screen
    summary = next(m.value for m in at.markdown if m.value.startswith("지난 30일"))
    assert cards[-1].summary == summary.replace("**", "")


def test_image_rule_rows_are_exactly_the_rules_table(block_network, cards):
    use_perp_history(block_network)
    at = show(open_app(), VIEW_RULES)
    table = find_table(at, COL_ACTUAL)
    expected = [(r["프로그램"], r[col_scenario("$100,000")], r["결과가 난 규칙·시각(한국)"]) for _, r in table.iterrows()]
    assert len(expected) == len(load_rules().enabled_programs)
    assert [(r.program, r.label, r.detail) for r in cards[-1].rows] == expected
    assert any(r.verdict == "TARGET OBSERVED" and "수익 목표" in r.detail for r in cards[-1].rows)


def test_image_follows_the_chosen_account_size_and_says_so(block_network, cards):
    use_perp_history(block_network)
    at = show(open_app(), VIEW_RULES)
    at.selectbox(key="eval_size").set_value(Decimal("200000")).run()
    card = cards[-1]
    assert "$200,000" in card.rules_title
    classic = next(r for r in card.rows if "1단계 표준" in r.program)
    assert classic.verdict is None and classic.label == "이 크기 계좌 없음"
    assert len(card.rows) == len(load_rules().enabled_programs)  # 없는 크기라고 조용히 빼지 않는다


def test_deposits_make_the_same_estimated_marks_on_screen_and_in_the_image(block_network, cards):
    day = 86_400_000
    values, pnl = (10000, 10500, 21100, 20400, 20450), (0, 500, 1100, 400, 450)  # 셋째 날 1만 달러 입금
    times = [FIXTURE_NOW_MS - (5 - i) * day for i in range(5)]
    body = {"accountValueHistory": [[t, str(v)] for t, v in zip(times, values)],
            "pnlHistory": [[t, str(v)] for t, v in zip(times, pnl)], "vlm": "0"}
    block_network.overrides["portfolio"] = FakeResponse(200, [["month", body], ["perpMonth", body]])
    at = show(open_app(), VIEW_RULES)
    table = find_table(at, COL_ACTUAL)
    assert [r.label for r in cards[-1].rows] == list(table[col_scenario("$100,000")])
    assert any(r.label.endswith(ESTIMATED) for r in cards[-1].rows)
    assert ESTIMATED in drawn(cards[-1])


def test_custom_conditions_are_not_put_in_the_image(block_network, cards):
    use_perp_history(block_network)
    show(open_app(), VIEW_RULES)
    assert {r.program for r in cards[-1].rows} == {p.label for p in load_rules().enabled_programs}


def test_every_warning_on_screen_is_also_in_the_image(block_network, cards):
    use_perp_history(block_network, vlm="99999999")  # 공식 거래량보다 받은 체결이 적다 → 일부 빠짐
    me = FAKE_ADDRESS.lower()
    block_network.overrides["userNonFundingLedgerUpdates"] = FakeResponse(
        200, load_fake_responses()["userNonFundingLedgerUpdates"] + [
            {"time": FIXTURE_NOW_MS - 3_600_000, "hash": "0x" + "0" * 64,
             "delta": {"type": "subAccountTransfer", "usdc": "5.0", "user": me, "destination": "0x" + "cd34" * 10}}])
    at = open_app()
    screen = [w.value for w in at.warning] + [i.value for i in at.info] + [e.value for e in at.error]
    assert any(WARN_PARTIAL in s for s in screen) and any("하위 계정" in s for s in screen)
    top = [s for s in screen if WARN_PARTIAL in s or "하위 계정" in s]
    for text in top:
        assert plain(text).replace(WARN_WHERE, "").strip() in cards[-1].alerts + cards[-1].warnings
    assert ("기록 받기", "일부 빠짐") in cards[-1].metrics
    assert "참고로만" in cards[-1].summary


def test_missing_data_warning_comes_before_the_numbers_and_never_points_to_the_app_screen(block_network, cards):
    # 실지갑 그림을 보고 고침: '아래 숫자는 …'이 숫자보다 아래에 있었고, 이미지만 받은 사람은 '원본 데이터' 화면을 볼 수 없다
    use_perp_history(block_network, vlm="99999999")
    at = open_app()
    card = cards[-1]
    assert any(WARN_WHERE in w.value for w in at.warning)  # 화면에는 그대로 있다
    assert len(card.alerts) == 1 and card.alerts[0].startswith(WARN_PARTIAL) and "원본 데이터" not in all_text(card)
    items, _ = layout(card)
    top = {i.text: i.y for i in reversed(items)}
    warning = next(y for text, y in top.items() if text.startswith(WARN_PARTIAL[:8]))
    assert warning < top[card.metrics[0][1]]


def test_image_says_the_first_event_decides_and_later_losses_are_not_looked_at(block_network, cards):
    # 실지갑 W06: 목표에 먼저 닿은 뒤 크게 잃은 지갑도 '목표 도달'이다. 설명 없이 이미지만 보면 잘못 읽는다
    use_perp_history(block_network)
    open_app()
    assert FIRST_EVENT_ONLY in cards[-1].rules_note
    assert "먼저" in FIRST_EVENT_ONLY and "그 뒤" in FIRST_EVENT_ONLY


def test_no_equity_history_says_so_instead_of_filling_numbers(block_network, cards):
    block_network.overrides["portfolio"] = FakeResponse(200, [])
    open_app()
    card = cards[-1]
    assert card.rows == ()
    assert "적용하지 못했습니다" in card.rules_note
    assert dict(card.metrics)["지금 계좌 금액"] == "-"
    Image.open(io.BytesIO(render_png(card))).verify()


# ── 남에게 보내도 되는 내용 ────────────────────────────────


def test_full_address_is_nowhere_in_the_image_or_the_file_name(block_network, cards):
    use_perp_history(block_network)
    open_app()
    card = cards[-1]
    assert card.title.startswith("0xab12...ab12")
    assert not FULL_ADDRESS.search(all_text(card)) and not FULL_ADDRESS.search(card.file_name)
    assert FAKE_ADDRESS[6:-4] not in card.file_name + all_text(card)
    png = render_png(card)
    assert FAKE_ADDRESS.encode() not in png
    assert Image.open(io.BytesIO(png)).info.keys() <= {"dpi"}  # 숨은 글(메타데이터)도 없다
    assert card.file_name.endswith(".png") and card.file_name.isascii()


def test_addresses_inside_messages_are_masked():
    assert plain(f"**오류** {FAKE_ADDRESS} 응답 없음") == "오류 0xab12...ab12 응답 없음"


def test_image_says_it_is_not_a_pass_and_not_affiliated(block_network, cards):
    use_perp_history(block_network)
    at = open_app()
    card = cards[-1]
    assert NOT_A_PASS in card.footnotes and NO_AFFILIATION in card.footnotes
    assert "합격" in NOT_A_PASS and "제휴 관계가 없" in NO_AFFILIATION
    assert "제휴 관계가 없습니다" in load_rules().disclaimer
    assert squeeze(NOT_A_PASS) in drawn(card) and squeeze(NO_AFFILIATION) in drawn(card)
    assert any(NOT_A_PASS in c.value for c in at.caption)  # 화면과 같은 문장
    assert any("규칙 DB" in f for f in card.footnotes)


def test_image_never_uses_english_verdicts_or_the_word_probability_of_passing(block_network, cards):
    use_perp_history(block_network)
    open_app()
    text = all_text(cards[-1])
    assert not re.search(r"TARGET OBSERVED|BREACH OBSERVED|IN PROGRESS|INCONCLUSIVE", text)
    assert "합격률" not in text
    assert any(label in text for label in VERDICT_LABELS.values())


def test_rules_period_is_written_even_when_the_screen_shows_the_whole_period(block_network, cards):
    use_perp_history(block_network)
    open_app()
    assert re.search(r"최근 30일\(\d{4}-\d{2}-\d{2} ~ \d{4}-\d{2}-\d{2}\)", cards[-1].rules_note)


def test_button_is_on_the_result_screen_only(block_network):
    use_perp_history(block_network)
    at = AppTest.from_file(APP_PATH, default_timeout=60).run()

    def labels():
        return [b.proto.label for b in at.get("download_button")]

    assert REPORT_BUTTON not in labels()
    submit(at, FAKE_ADDRESS)
    assert labels().count(REPORT_BUTTON) == 1


# ── 그림 ──────────────────────────────────────────────────

LONG_NOTICE = "Hyperliquid가 앞 체결을 주지 않아 그 앞 거래는 들어 있지 않습니다. " * 9
LONG = "기록이 부족해 결론을 낼 수 없습니다. " * 12


def sample_card(**over) -> ReportCard:
    base = dict(
        title="0xab12...ab12 · 전체 기간", period="2025-11-01 09:00:00 ~ 2025-12-01 09:00:00 (한국시간)",
        fetched="기록 받은 날짜 2025-12-01", summary="지난 30일 무기한선물 순손익 +$1,234.56. " * 3,
        metrics=(("지금 계좌 금액", "$10,450.00"), ("30일 순손익 (선물)", "-$123,456"),
                 ("가장 크게 잃은 폭 (선물) · 일부 기간", "-$1,234.56"), ("넣고 뺀 돈 (어림)", "+$12.34M"), ("기록 받기", "일부 빠짐")),
        rules_title="프랍펌 규칙 적용 · $100,000 계좌로 환산", rules_note="최근 30일(2025-11-01 ~ 2025-12-01)로 대 봤습니다.",
        rows=(RuleRow("예시 회사 A 1단계 표준", "TARGET OBSERVED", "목표 도달 · 어림값", "수익 목표 · 2025-11-28 09:00:00"),
              RuleRow("예시 회사 A 1단계 프로", "BREACH OBSERVED", "규칙 위반", "일일 손실 · 2025-11-28 09:00:00"),
              RuleRow("예시 회사 B 보수형", "INCONCLUSIVE", "판단 불가", LONG),
              RuleRow("예시 회사 B 안정형", "IN PROGRESS", "결론 안 남", "-"),
              RuleRow("예시 회사 B 균형형", None, "이 크기 계좌 없음", "-")),
        alerts=(WARN_PARTIAL + ". 아래 숫자는 받은 기록만으로 계산했으니 참고로만 보십시오.",), warnings=(LONG_NOTICE, "하위 계정 안내"), footnotes=(NOT_A_PASS, NO_AFFILIATION), version="v0.3.5 시험판",
        file_name="pioneer_lab_0xab12_ab12.png",
    )
    return ReportCard(**(base | over))


def test_every_word_is_drawn_and_nothing_is_cut_off():
    card = sample_card()
    out = drawn(card)
    for text in (card.title, card.period, card.fetched, card.summary, card.rules_title, card.rules_note, card.version, LONG,
                 *card.alerts, *card.warnings, *card.footnotes, *[x for m in card.metrics for x in m],
                 *[x for r in card.rows for x in (r.program, r.label, r.detail)]):
        assert squeeze(text) in out, text[:40]


def test_text_stays_inside_the_image_and_does_not_overlap():
    items, height = layout(sample_card(title="0xab12...ab12 · 전체 기간", summary="가" * 300))
    boxes = [(i.x, i.y, i.x + i.width, i.y + i.height, i.text) for i in items]
    for x0, y0, x1, y1, text in boxes:
        assert 0 < x0 and x1 < WIDTH and 0 < y0 and y1 < height, text
    for n, a in enumerate(boxes):
        for b in boxes[n + 1:]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], f"겹침: {a[4]} / {b[4]}"


def test_rows_without_a_detail_do_not_draw_a_lone_dash():
    items, _ = layout(sample_card())
    assert all(i.text != "-" for i in items)


def test_paragraphs_do_not_end_with_one_word_alone():
    from src.report_image import REGULAR, wrap
    for text in (NOT_A_PASS, NO_AFFILIATION, LONG, "가나다 라마바 사아자 " * 9):
        for width in range(400, 953, 23):
            lines = wrap(text, REGULAR, 24, width)
            assert len(lines) == 1 or " " in lines[-1], (width, lines)
            assert all(report_image.load_font(REGULAR, 24).getlength(line) <= width for line in lines)
            assert squeeze("".join(lines)) == squeeze(text)


def test_text_is_large_enough_to_read_in_a_chat_window():
    items, _ = layout(sample_card())
    assert min(i.size for i in items) >= 24  # 폭 1080 기준


def test_png_is_a_real_image_of_the_planned_size_and_repeatable():
    card = sample_card()
    png = render_png(card)
    with Image.open(io.BytesIO(png)) as image:
        assert image.format == "PNG" and image.size == (WIDTH, layout(card)[1])
    assert png == render_png(card)


def test_verdict_is_told_by_words_not_only_by_color():
    out = drawn(sample_card())
    assert all(squeeze(label) in out for label in VERDICT_LABELS.values())


def test_bundled_font_draws_every_character_we_use(block_network, cards):
    use_perp_history(block_network)
    open_app()
    text = all_text(cards[-1]) + all_text(sample_card())
    for path in FONT_FILES.values():
        font = report_image.load_font(path.stem.split("-")[1], 30)
        empty = font.getmask("\U000F0000").getbbox(), bytes(font.getmask("\U000F0000"))
        missing = sorted({ch for ch in text if not ch.isspace() and
                          (font.getmask(ch).getbbox(), bytes(font.getmask(ch))) == empty})
        assert missing == [], f"{path.name}에 없는 글자: {missing}"


def test_font_license_and_font_are_shipped_to_the_server():
    for path in FONT_FILES.values():
        assert path.is_file() and path.is_relative_to(ROOT / "assets" / "fonts")
    assert "SIL Open Font License" in (ROOT / "assets" / "fonts" / "LICENSE.txt").read_text(encoding="utf-8")
    assert re.search(r"^COPY assets\b", (ROOT / "Dockerfile").read_text(encoding="utf-8"), re.M)
    assert re.search(r"^pillow==", (ROOT / "requirements.txt").read_text(encoding="utf-8"), re.M)
