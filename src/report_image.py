"""결과 이미지 한 장 (v0.3.5). 화면에 나온 글과 숫자를 그대로 받아 PNG로 그린다.

여기서는 계산도 판정도 하지 않는다. 내용(ReportCard)은 app.py가 화면과 같은 값으로 채우고, 이 파일은 자리만 잡는다.
- layout(): 글 조각의 자리만 정한다(그리지 않음). 테스트가 잘림·겹침·빠진 글을 여기서 확인한다.
- render_png(): layout() 결과를 그대로 그린다. 파일에 숨은 글(메타데이터)을 남기지 않는다.
글꼴은 assets/fonts의 Pretendard(SIL OFL 1.1)라서 서버에 한글 글꼴이 없어도 같은 그림이 나온다.
"""

from __future__ import annotations

import io
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from src.hyperliquid.client import mask_addresses

FONT_DIR = Path(__file__).resolve().parent.parent / "assets" / "fonts"
REGULAR, BOLD = "Regular", "SemiBold"
FONT_FILES = {weight: FONT_DIR / f"Pretendard-{weight}.otf" for weight in (REGULAR, BOLD)}

WIDTH = 1080
MARGIN = 64
INNER = WIDTH - MARGIN * 2
PAD = 32  # 상자 안쪽 여백
GAP = 24  # 글과 글 사이 최소 간격

# 화면 테마(.streamlit/config.toml)와 같은 색
BACKGROUND, PANEL, LINE = "#181818", "#1F1F1F", "#313131"
TEXT, MUTED, ACCENT = "#FAFAFA", "#A8A8A8", "#5E8BDE"
VERDICT_COLORS = {"TARGET OBSERVED": "#5FBF87", "BREACH OBSERVED": "#E5736B", "IN PROGRESS": "#C9C9C9",
                  "INCONCLUSIVE": "#E0A458"}

SMALL, BODY, HEAD, VALUE, TITLE = 24, 30, 36, 48, 60


@dataclass(frozen=True)
class RuleRow:
    program: str
    verdict: str | None  # 엔진의 판정 이름(색 고르기용). 이 크기 계좌가 없으면 None
    label: str  # 화면에 쓰는 판정 글. 예: "목표 도달 · 어림값"
    detail: str  # 결과가 난 규칙·시각 또는 이유


@dataclass(frozen=True)
class ReportCard:
    """이미지에 들어갈 글 전부. 모두 화면에 나온 문자열이고 주소는 줄인 것만 있다."""

    title: str
    period: str
    fetched: str
    summary: str
    metrics: tuple[tuple[str, str], ...]
    rules_title: str
    rules_note: str
    rows: tuple[RuleRow, ...]
    alerts: tuple[str, ...]  # 숫자보다 먼저 읽어야 하는 경고(오류·일부 빠짐)
    warnings: tuple[str, ...]  # 그 밖의 안내
    footnotes: tuple[str, ...]
    version: str
    file_name: str


@dataclass(frozen=True)
class TextItem:
    text: str
    x: float
    y: float
    width: float
    height: float
    size: int
    weight: str
    color: str


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    width: float
    height: float
    fill: str
    radius: int = 0


def plain(text: str) -> str:
    """화면 문장에서 강조 표시(**)를 떼고, 혹시 섞인 지갑 전체 주소는 줄인다."""
    return mask_addresses(text.replace("**", "").replace("&nbsp;", " "))


@lru_cache(maxsize=None)
def load_font(weight: str, size: int) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(FONT_FILES[weight]), size, layout_engine=ImageFont.Layout.BASIC)


def line_height(size: int) -> int:
    return round(size * 1.5) if size <= BODY else round(size * 1.3)


def wrap(text: str, weight: str, size: int, width: float) -> list[str]:
    """폭에 맞춰 낱말 단위로 줄을 나눈다. 한 낱말이 폭보다 길면 글자 단위로 나눈다. 글을 버리지 않는다."""
    font = load_font(weight, size)
    lines, line = [], ""
    for word in text.split():
        trial = f"{line} {word}" if line else word
        if font.getlength(trial) <= width:
            line = trial
            continue
        if line:
            lines.append(line)
        line = ""
        for ch in word:
            if line and font.getlength(line + ch) > width:
                lines.append(line)
                line = ""
            line += ch
    if line:
        lines.append(line)
    # 마지막 줄에 낱말 하나만 남으면 앞줄 끝 낱말을 같이 내린다
    if len(lines) > 1 and " " not in lines[-1] and " " in lines[-2]:
        head, word = lines[-2].rsplit(" ", 1)
        if font.getlength(f"{word} {lines[-1]}") <= width:
            lines[-2:] = [head, f"{word} {lines[-1]}"]
    return lines


class _Page:
    def __init__(self):
        self.y: float = MARGIN
        self.items: list[TextItem] = []
        self.boxes: list[Box] = []

    def put(self, text: str, x: float, y: float, size: int, weight: str = REGULAR, color: str = TEXT,
            width: float = INNER, right: bool = False) -> float:
        """글 한 덩이를 놓고 끝난 y를 돌려준다. right면 x를 오른쪽 끝으로 본다."""
        font, height = load_font(weight, size), line_height(size)
        for line in wrap(text, weight, size, width):
            length = font.getlength(line)
            self.items.append(TextItem(line, x - length if right else x, y, length, height, size, weight, color))
            y += height
        return y

    def text(self, text: str, size: int, weight: str = REGULAR, color: str = TEXT, after: int = 0):
        self.y = self.put(text, MARGIN, self.y, size, weight, color) + after

    def rule(self, before: int, after: int):
        self.y += before
        self.boxes.append(Box(MARGIN, self.y, INNER, 2, LINE))
        self.y += 2 + after


def _metrics(page: _Page, metrics):
    """숫자 칸: 두 칸씩, 마지막이 홀수면 한 줄을 다 쓴다."""
    column = (INNER - GAP) / 2
    for start in range(0, len(metrics), 2):
        pair = metrics[start:start + 2]
        width = column if len(pair) == 2 else INNER
        top, bottom = page.y, page.y
        for n, (label, value) in enumerate(pair):
            x = MARGIN + n * (column + GAP) + PAD
            y = page.put(label, x, top + GAP, SMALL, color=MUTED, width=width - PAD * 2)
            bottom = max(bottom, page.put(value, x, y, VALUE, BOLD, width=width - PAD * 2) + GAP)
        for n in range(len(pair)):
            page.boxes.append(Box(MARGIN + n * (column + GAP), top, width, bottom - top, PANEL, 16))
        page.y = bottom + GAP


def _rows(page: _Page, rows):
    """프로그램마다 왼쪽에 이름, 오른쪽에 판정, 아래 줄에 결과가 난 규칙·시각이나 이유."""
    column = (INNER - GAP) / 2
    for n, row in enumerate(rows):
        if n:
            page.rule(16, 16)
        left = page.put(row.program, MARGIN, page.y, BODY, BOLD, width=column)
        color = VERDICT_COLORS.get(row.verdict, MUTED)
        right = page.put(row.label, WIDTH - MARGIN, page.y, BODY, BOLD, color, width=column, right=True)
        page.y = max(left, right)
        if row.detail != "-":
            page.text(row.detail, SMALL, color=MUTED)


def _place(card: ReportCard) -> tuple[_Page, int]:
    page = _Page()
    top = page.y
    page.text("Pioneer Trading Lab", BODY, BOLD, ACCENT)
    page.put(card.version, WIDTH - MARGIN, top, BODY, color=MUTED, width=INNER / 2, right=True)
    page.y += 16
    page.text(card.title, TITLE, BOLD, after=8)
    page.text(card.period, SMALL, color=MUTED)
    page.text(card.fetched, SMALL, color=MUTED, after=32)
    page.text(card.summary, BODY, after=32)
    for text in card.alerts:
        page.text(text, BODY, color=VERDICT_COLORS["INCONCLUSIVE"], after=32)
    _metrics(page, card.metrics)
    page.y += 24
    page.text(card.rules_title, HEAD, BOLD, after=8)
    page.text(card.rules_note, SMALL, color=MUTED, after=32)
    _rows(page, card.rows)
    if card.warnings:
        page.y += 48
        page.text("알아 둘 점", HEAD, BOLD, after=16)
        for text in card.warnings:
            page.text(text, SMALL, after=16)
    page.rule(32, 24)
    for text in card.footnotes:
        page.text(text, SMALL, color=MUTED, after=8)
    return page, round(page.y + MARGIN - 8)


def layout(card: ReportCard) -> tuple[list[TextItem], int]:
    """글 조각의 자리와 이미지 높이."""
    page, height = _place(card)
    return page.items, height


def render_png(card: ReportCard) -> bytes:
    page, height = _place(card)
    image = Image.new("RGB", (WIDTH, height), BACKGROUND)
    draw = ImageDraw.Draw(image)
    for b in page.boxes:
        area = (b.x, b.y, b.x + b.width - 1, b.y + b.height - 1)
        draw.rounded_rectangle(area, b.radius, fill=b.fill)
    for item in page.items:
        draw.text((item.x, item.y + item.height / 2), item.text, fill=item.color,
                  font=load_font(item.weight, item.size), anchor="lm")
    out = io.BytesIO()
    image.save(out, "PNG", optimize=True)
    return out.getvalue()
