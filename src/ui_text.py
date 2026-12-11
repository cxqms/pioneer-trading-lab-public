"""화면 문구 중 여러 곳(화면·테스트·화면 점검 스크립트)이 같이 쓰는 이름과 작은 표시 도우미 (v0.2.2).

여기 이름을 바꾸면 화면과 테스트, 점검 스크립트가 함께 따라간다. 계산은 하지 않는다.
판정 이름은 화면에서 한국어만 쓴다(제품 결정 v0.2.2). 영어 이름(TARGET OBSERVED 등)은 엔진과 내려받는 원본에만 남는다.
"""

from __future__ import annotations

import re

from src import __version__

APP_CAPTION = f"v{__version__} 시험판"

VERDICT_LABELS = {
    "TARGET OBSERVED": "목표 도달",
    "BREACH OBSERVED": "규칙 위반",
    "IN PROGRESS": "결론 안 남",
    "INCONCLUSIVE": "판단 불가",
}
ESTIMATED = "어림값"  # 판정에 어림한 값이 섞였다는 표시 (전: '추정')

OUTCOME_LABELS = {"hit": "도달", "breached": "위반", "clear": "안 닿음", "not_checked": "확인 못 함"}

VIEW_PERF, VIEW_RULES, VIEW_RAW = "성과", "프랍펌 규칙 적용", "원본 데이터"
RESULT_VIEWS = [VIEW_PERF, VIEW_RULES, VIEW_RAW]
MODE_ONCE, MODE_DAILY = "한 번 시작", "날마다 새로 시작"
EVAL_MODES = [MODE_ONCE, MODE_DAILY]
CURVE_SCENARIO, CURVE_ACTUAL = "환산 계좌", "실제 금액"
PERIOD_ALL = "all"  # 전체 기간(계정 첫 기록부터, v0.3.1)
PERIOD_CHOICES = {30: "30일", 90: "90일", PERIOD_ALL: "전체"}  # 조회 기간(v0.3.0). 프랍펌 규칙은 늘 최근 30일

OVERVIEW_TITLE = "**프랍펌 규칙 적용**"
COL_ACTUAL = "실제 금액 그대로"
COL_CLOSEST = "선까지 가장 가까웠던 차이"
NO_SIZE = "이 크기 계좌 없음"
METRIC_DATA = "기록 받기"
WARN_PARTIAL = "일부 기록을 다 받지 못했습니다"
WARN_WHERE = "무엇이 빠졌는지는 '원본 데이터'에서 볼 수 있습니다."  # 화면에만 쓴다(이미지만 받은 사람은 그 화면을 못 본다)
NOTE_SUB_ACCOUNT = "하위 계정과 돈을 주고받은 기록"

# v0.3.5 결과 이미지
REPORT_BUTTON = "결과 이미지 받기"
NOT_A_PASS = "지난 기록으로 '그 조건이었다면'을 대 본 결과입니다. 실제 합격이나 앞으로 합격할 확률을 뜻하지 않습니다."
FIRST_EVENT_ONLY = "목표와 손실선 중 먼저 닿은 쪽으로 결과를 정하고, 그 뒤 기록은 보지 않습니다."
NO_AFFILIATION = "위 프랍펌 회사들과 제휴 관계가 없고, 그 회사에서 실제로 평가받은 결과가 아닙니다."


def col_scenario(size_label: str) -> str:
    """판정 표의 환산 계좌 열 이름. 예: "$100,000 계좌로 환산"."""
    return f"{size_label} 계좌로 환산"


def verdict_text(verdict: str, estimated: bool) -> str:
    """화면에 쓰는 판정 문구. 예: "목표 도달 · 어림값"."""
    return VERDICT_LABELS[verdict] + (f" · {ESTIMATED}" if estimated else "")


def money_tickformat(values) -> str:
    """그래프 금액 축 형식. 1달러 안팎의 작은 금액은 센트까지 보여 '$−1, $−1, $0'처럼 겹치지 않게 한다(R-2)."""
    nums = [abs(float(v)) for v in values if v is not None]
    return ",.2f" if nums and max(nums) < 10 else ",.0f"


# v0.3.4: 화면 문장은 습니다체로 끝맺는다. 해요체로 끝나는 문장(…요. …요? …요")을 찾는 검사.
# 필요·중요·주요·수요·개요처럼 '요'로 끝나는 낱말은 문장 끝이 아니라서 뺀다.
# 글자 '요'는 \uC694로 적는다(이 줄 자체가 해요체 검사에 걸리지 않게).
_INFORMAL_END = re.compile(r"(?<![필중주수개])\uC694(?=[.?!…,:;()\[\]{}\"'”\\]|\s|$)")


def informal_endings(text: str) -> list[str]:
    """해요체로 끝나는 곳마다 앞 글자 몇 개를 붙여 돌려준다. 없으면 빈 목록."""
    return [text[max(0, m.start() - 12):m.end()].strip() for m in _INFORMAL_END.finditer(text)]
