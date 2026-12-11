"""v0.3.4 문체 바꾸기: 화면 문장을 해요체(~요)에서 습니다체(~습니다)로.

요청: 화면 문장을 해요체에서 습니다체로. 뜻·숫자·판정은 그대로 두고 끝맺음만 바꾼다.
버튼·표 머리·지표 이름 같은 짧은 이름(분석하기, 다 받음, 일부 빠짐)은 문장이 아니라서 그대로다.
주소와 응답은 전부 가상의 값이다.
"""

import ast
from pathlib import Path

from streamlit.testing.v1 import AppTest

from scripts.check_screens import texts
from src.ui_text import MODE_DAILY, VIEW_RAW, VIEW_RULES, informal_endings
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeResponse

ROOT = Path(__file__).resolve().parent.parent
APP_PATH = str(ROOT / "app.py")
DAY = 86_400_000
# 사람이 읽는 문장이 나오는 파일: 화면(app.py), 화면에 쓰이는 엔진·계산·오류 문장(src/), 운영 스크립트의 출력
SOURCES = [ROOT / "app.py", *sorted((ROOT / "src").rglob("*.py")),
           ROOT / "scripts" / "forget_wallet.py", ROOT / "scripts" / "purge_expired.py"]


def test_detector_finds_haeyo_but_not_words_that_end_in_yo():
    hits = informal_endings("대 봐요. 결과예요{x} 있어요, 지워요")
    assert [h.split()[-1] for h in hits] == ["봐요", "결과예요", "있어요", "지워요"]
    assert informal_endings("확인이 필요합니다. 필요 없음 · 주요 지표 · 수요 · 개요") == []
    assert informal_endings("대 봅니다. 결과입니다. 넣어 주십시오.") == []


def string_constants(path: Path):
    """docstring을 뺀 문자열 상수(f-string 조각 포함)와 줄 번호."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)) and node.body:
            first = node.body[0]
            if isinstance(first, ast.Expr) and isinstance(first.value, ast.Constant):
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings:
            yield node.lineno, node.value


def test_no_sentence_in_the_code_ends_in_haeyo():
    found = [f"{path.relative_to(ROOT)}:{line}: {hit}"
             for path in SOURCES for line, value in string_constants(path) for hit in informal_endings(value)]
    assert found == [], f"해요체 {len(found)}곳: " + " | ".join(found[:15])


def screen_hits(at: AppTest) -> list[str]:
    assert not at.exception, at.exception
    items = texts(at) + [s.value for s in at.subheader] + [e.label for e in at.expander]
    return [hit for item in items for hit in informal_endings(item)]


def submit(at: AppTest, address: str) -> AppTest:
    at.text_input[0].input(address)
    at.button[0].click().run()
    return at


def perp_history(fake, values=(10000, 10500, 11100, 10400, 10450)):
    times = [FIXTURE_NOW_MS - (len(values) - i) * DAY for i in range(len(values))]
    body = {"accountValueHistory": [[t, str(v)] for t, v in zip(times, values)],
            "pnlHistory": [[t, str(v - values[0])] for t, v in zip(times, values)], "vlm": "0"}
    fake.overrides["portfolio"] = FakeResponse(200, [["month", body], ["perpMonth", body]])


def test_every_screen_section_speaks_in_seumnida(block_network):
    perp_history(block_network)
    at = AppTest.from_file(APP_PATH, default_timeout=60).run()
    hits = screen_hits(at)  # 첫 화면
    submit(at, FAKE_ADDRESS)
    hits += screen_hits(at)  # 성과
    for key, value in (("result_view", VIEW_RULES), ("eval_mode", MODE_DAILY), ("result_view", VIEW_RAW)):
        at.segmented_control(key=key).set_value(value).run()
        hits += screen_hits(at)
    assert hits == [], f"해요체 {len(hits)}곳: {hits[:10]}"


def test_warnings_and_errors_speak_in_seumnida(block_network):
    at = submit(AppTest.from_file(APP_PATH, default_timeout=60).run(), "")
    hits = screen_hits(at)  # 주소 없이
    submit(at, "0x123")
    hits += screen_hits(at)  # 형식 오류
    block_network.overrides["portfolio"] = FakeResponse(429, text="")
    block_network.overrides["userFunding"] = FakeResponse(500, text="")
    submit(at, FAKE_ADDRESS)
    hits += screen_hits(at)  # 일부 빠짐·조회 오류
    assert hits == [], f"해요체 {len(hits)}곳: {hits[:10]}"


def test_screen_check_reports_haeyo_sentences():
    from scripts.check_screens import find_informal
    assert find_informal(["프랍펌 규칙은 최근 30일로만 대 봐요.", "다 받음", "대 봅니다."]) == ["프랍펌 규칙은 최근 30일로만 대 봐요."]
