"""Pioneer Trading Lab — Streamlit 화면.

이 파일에는 화면만 둔다. API 호출·계산은 src/ 아래 모듈이 맡는다.
실행: streamlit run app.py
"""

import logging
import platform
import re
import traceback
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from importlib.metadata import version
from zoneinfo import ZoneInfo

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.hyperliquid.client import (
    HyperliquidClient,
    is_valid_address,
    mask_address,
    mask_addresses,
    normalize_address,
)
from src.analytics.equity import analyze_drawdown, build_series, classify_ledger, reconcile_flows
from src.analytics.pnl import PnLSummary, summarize
from src.analytics.staking import KIND_LABELS as STAKING_KIND_LABELS, StakingView, staking_view
from src.eligibility.engine import RULE_LABELS, EvalPath, Evaluation, evaluate_all, path_for_account_size, path_from_series
from src.eligibility.replay import ReplaySummary, replay_all
from src.eligibility.rules import Program, RuleDB, RuleError, custom_program, load_rules
from src.database.retention import RETENTION_DAYS, RetentionJob
from src.database.storage import Storage
from src.hyperliquid import collector as collector_module
from src.hyperliquid.collector import (
    ALL_TIME_MAX_PAGES, ALL_TIME_VOLUME, DAY_MS, MAX_PAGES, RULE_DAYS, SETTLE_MS, VOLUME_TOLERANCE, RawSnapshot,
    account_start_ms, snapshot_to_dict, sync_wallet_window, volume_gap_ratio,
)
from src.report_image import ReportCard, RuleRow, plain, render_png
from src.utils import KST, format_ms, to_json_text
from src.ui_text import (
    APP_CAPTION, COL_ACTUAL, COL_CLOSEST, CURVE_ACTUAL, CURVE_SCENARIO, ESTIMATED, EVAL_MODES, FIRST_EVENT_ONLY,
    METRIC_DATA, NO_AFFILIATION, NO_SIZE, NOT_A_PASS, NOTE_SUB_ACCOUNT, OUTCOME_LABELS, OVERVIEW_TITLE, PERIOD_ALL, PERIOD_CHOICES, REPORT_BUTTON,
    RESULT_VIEWS, VERDICT_LABELS, VIEW_RAW, VIEW_RULES, WARN_PARTIAL, WARN_WHERE, col_scenario, money_tickformat, verdict_text,
)

DEFAULT_DAYS = RULE_DAYS  # 30일 · 90일 · 전체 중 처음 고른 값(v0.3.0)
RAW_PREVIEW_ROWS = 20

SOURCE_LABELS = {
    "clearinghouseState": "계좌 현황",
    "portfolio": "자산 기록",
    "userFillsByTime": "체결",
    "userTwapSliceFillsByTime": "TWAP 체결",
    "userFunding": "펀딩비",
    "userNonFundingLedgerUpdates": "입출금·이체",
    "delegatorSummary": "스테이킹 잔고",
    "delegatorHistory": "스테이킹 기록",
}

st.set_page_config(page_title="Pioneer Trading Lab", layout="wide")
# 숫자 자릿수를 맞추고(표·지표), 본문 글 폭이 너무 넓어지지 않게 한다. 글꼴·색은 .streamlit/config.toml.
st.markdown(
    "<style>[data-testid=stMetricValue], [data-testid=stDataFrame] {font-variant-numeric: tabular-nums;}"
    "[data-testid=stMarkdownContainer] p, [data-testid=stCaptionContainer] p {max-width: 46rem;}</style>",
    unsafe_allow_html=True,
)


# ── 표시용 도우미 (계산 없음, 받은 값을 보기 좋게만) ──────────────


def span_text(snap: RawSnapshot) -> str:
    """화면에 쓰는 기간 이름: '지난 30일'·'지난 90일'·'전체 기간'(v0.3.1)."""
    return "전체 기간" if snap.all_time else f"지난 {snap.days}일"


def usd(value) -> str:
    try:
        return f"${Decimal(str(value)):,.2f}"
    except (InvalidOperation, TypeError):
        return "-"


def signed_usd(value: Decimal) -> str:
    sign = "+" if value > 0 else "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def short_usd(value: Decimal, signed: bool = True) -> str:
    """지표 칸이 좁아 100만 달러 이상은 $1.23M, 1만 달러 이상은 센트 없이 줄인다. 정확한 값은 도움말에 넣는다.

    v0.2.2: 한 줄에 '$3.32M'과 '-$345,104.32'가 섞여 읽기 어려웠다 → 큰 금액은 센트를 빼서 길이를 맞춘다.
    """
    sign = ("+" if value > 0 else "-" if value < 0 else "") if signed else ("-" if value < 0 else "")
    amount = abs(value)
    if amount >= 1_000_000:
        return f"{sign}${amount / 1_000_000:,.2f}M"
    if amount >= 10_000:
        return f"{sign}${amount:,.0f}"
    return f"{sign}${amount:,.2f}"


def exact(value: Decimal, signed: bool = True) -> str:
    return f"정확한 값 {signed_usd(value) if signed else usd(value)}"


MARKET_LABELS = {"perp": "무기한선물", "hip3": "HIP-3", "spot": "현물"}


# 날짜 축: 하루 넘게 보이면 월/일, 하루 안이면 월/일 시:분(v0.2.4 — '11/27 11/27 11/27'처럼 반복되던 것)
DATE_AXIS = dict(tickformatstops=[dict(dtickrange=[None, 86_400_000], value="%m/%d %H:%M"),
                                  dict(dtickrange=[86_400_000, None], value="%m/%d")])


def style_money_chart(fig: go.Figure, values, title: str, height: int, legend: dict | None = None) -> go.Figure:
    """그래프 공통 모양: 제목, 금액 축(작은 금액은 센트까지, R-2), 날짜 축은 월/일, 투명 배경."""
    fig.update_layout(
        title=dict(text=title, font=dict(size=14)), height=height, margin=dict(l=0, r=0, t=36, b=0),
        yaxis=dict(tickprefix="$", tickformat=money_tickformat(values)), xaxis=DATE_AXIS,
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        **({"legend": legend} if legend else {"showlegend": False}),
    )
    return fig


def all_fills(snap: RawSnapshot) -> list[dict]:
    """일반 체결 + TWAP 조각 체결(userFillsByTime에 안 나옴). 같은 체결이 겹치면 한 번만."""
    seen, merged = set(), []
    for fill in (snap.data.get("userFillsByTime") or []) + (snap.data.get("userTwapSliceFillsByTime") or []):
        key = (fill.get("tid"), fill.get("oid"))
        if key not in seen:
            seen.add(key)
            merged.append(fill)
    # 시각이 빠진 이상한 기록이 있어도 멈추지 않게 뒤로 보낸다(계산에서는 pnl.py가 빼고 센다)
    return sorted(merged, key=lambda f: (0, f["time"]) if isinstance(f.get("time"), int) else (1, 0))


def performance_of(snap: RawSnapshot) -> PnLSummary:
    """성과 계산은 src/analytics/pnl.py. 한눈에 보기와 성과 구역이 같은 결과를 쓴다."""
    return summarize(all_fills(snap), snap.data["userFunding"], snap.start_ms, snap.end_ms, complete=snap.is_complete)


def render_performance(perf: PnLSummary, span: str):
    """성과 요약. 계산은 src/analytics/pnl.py가 하고 여기서는 보여주기만 한다."""
    st.markdown(f"#### {span} 성과 (무기한선물)")
    a, b, c, d, e = st.columns(5)
    a.metric(
        "순손익",
        short_usd(perf.perp_net_realized),
        help=f"닫은 거래의 손익에서 수수료를 빼고 펀딩비를 더한 값입니다. 아직 안 닫은 포지션의 손익은 빠져 있습니다. {exact(perf.perp_net_realized)}",
    )
    b.metric("닫은 거래 손익 (수수료 빼기 전)", short_usd(perf.perp_closed_pnl), help=f"체결 기록에 적힌 손익(closedPnl)의 합입니다. {exact(perf.perp_closed_pnl)}")
    c.metric(
        "수수료",
        short_usd(-perf.perp_fees_usd),
        help=f"USDC로 낸 수수료입니다. 돌려받은 리베이트는 빼고, 빌더 수수료는 포함합니다. {exact(-perf.perp_fees_usd)}",
    )
    d.metric(
        "펀딩비",
        short_usd(perf.funding_net),
        help=f"받은 돈 {usd(perf.funding_received)} · 낸 돈 {usd(-perf.funding_paid)}. {exact(perf.funding_net)}",
    )
    e.metric(
        "거래량",
        short_usd(perf.perp_volume, signed=False),
        help=f"체결 가격 × 수량을 모두 더한 값입니다(무기한선물 + HIP-3). {exact(perf.perp_volume, signed=False)}",
    )

    fills = perf.fills_by_market.get("perp", 0) + perf.fills_by_market.get("hip3", 0)
    st.caption(
        f"체결 {fills:,}건 · 주문 {perf.perp_orders:,}개 · 포지션 닫은 횟수 {perf.closed_positions:,}번 · "
        f"강제 청산 체결 {perf.liquidation_fills:,}건  \n"
        "체결은 주문 하나가 여러 번 나눠 처리된 조각까지 센 수입니다. "
        "포지션 닫은 횟수는 포지션이 0이 되거나 방향이 바뀐 횟수입니다."
    )

    if perf.invalid_records:
        st.warning(f"형식이 이상한 기록 {perf.invalid_count:,}건은 계산에서 뺐습니다. 위 숫자에는 그만큼이 빠져 있습니다.")
    for note in perf.notes:
        st.caption(f"· {note}")

    if perf.daily:
        days = [x.date for x in perf.daily]
        nets = [float(x.net) for x in perf.daily]  # 그리기 용도로만 float
        fig = go.Figure(
            go.Bar(
                x=days,
                y=nets,
                marker_color=["#22c55e" if v >= 0 else "#ef4444" for v in nets],
                customdata=[[float(x.closed_pnl), float(-x.fees_usd), float(x.funding), x.fills] for x in perf.daily],
                hovertemplate="%{x} (UTC)<br>순손익 %{y:$,.2f}<br>닫은 거래 %{customdata[0]:$,.2f} · 수수료 %{customdata[1]:$,.2f}"
                "<br>펀딩 %{customdata[2]:$,.2f} · 체결 %{customdata[3]}건<extra></extra>",
            )
        )
        style_money_chart(fig, nets, "날짜별 순손익 (UTC 기준)", 280)
        st.plotly_chart(fig, width="stretch")

    if perf.coins:
        rows = [
            {
                "코인": c.coin,
                "시장": MARKET_LABELS[c.market],
                "체결": c.fills,
                "주문": c.orders,
                "포지션 닫은 횟수": c.closed_positions if c.market != "spot" else None,
                "거래량": float(c.volume),
                "닫은 거래 손익": float(c.closed_pnl),
                "수수료": float(-c.fees_usd),
                "펀딩비": float(c.funding),
                "순손익": float(c.net),
                "다른 토큰 수수료": ", ".join(f"{v} {k}" for k, v in c.fees_other.items()),
            }
            for c in perf.coins
        ]
        money = st.column_config.NumberColumn(format="dollar")
        with st.expander(f"코인별 성과 ({len(rows)}개)"):
            st.dataframe(
                pd.DataFrame(rows),
                hide_index=True,
                width="stretch",
                column_config={k: money for k in ("거래량", "닫은 거래 손익", "수수료", "펀딩비", "순손익")},
            )
    return perf


FLOW_LABELS = {
    "deposit": "입금",
    "withdraw": "출금",
    "send": "보내기·받기",
    "spotTransfer": "현물 이체",
    "internalTransfer": "내부 이체",
    "subAccountTransfer": "하위 계정 이체",
    "accountClassTransfer": "선물↔현물 이동",
    "cStakingTransfer": "스테이킹 이동",
    "borrowLend": "렌딩",
    "vaultDeposit": "볼트 입금",
    "spotGenesis": "토큰 배분",
    "liquidation": "청산 기록",
    "accountActivationGas": "계정 활성화 수수료",
}
DIRECTION_LABELS = {"in": "들어옴", "out": "나감", "internal": "내 계좌끼리", "none": "입출금 아님", "unknown": "판단 못 함"}


def hype(value) -> str:
    return f"{Decimal(str(value)):,.2f}"


def staking_of(snap: RawSnapshot) -> StakingView | None:
    """스테이킹 잔고·기록 정리(v0.2.3). 이 기능 전에 받은 기록이나 받기에 실패하면 None. 계산은 src/analytics/staking.py."""
    return staking_view(snap.data.get("delegatorSummary"), snap.data.get("delegatorHistory"), snap.start_ms, snap.end_ms)


def staking_notice(view: StakingView | None, ledger: list, span: str) -> str | None:
    """맨 위 스테이킹 안내. 스테이킹을 쓴 지갑에만, 받은 숫자로 말한다."""
    in_ledger = any(e["delta"].get("type") == "cStakingTransfer" for e in ledger)
    if view is None or not (view.events or view.total > 0):
        if not in_ledger:
            return None
        return ("HYPE를 스테이킹한 기록이 있습니다. 스테이킹한 HYPE는 입출금 기록 없이 '계좌 전체' 금액에서 빠질 수 있어서 "
                "입출금 맞춰 보기가 어긋날 수 있습니다. 무기한선물 성과와 프랍펌 규칙 적용에는 영향이 없습니다.")
    parts = [f"HYPE 스테이킹 기록이 있습니다. {span} 스테이킹으로 넣은 HYPE {hype(view.deposits)}개 · "
             f"뺀 HYPE {hype(view.withdrawals)}개 · 지금 스테이킹 잔고 {hype(view.total)}개."]
    if view.unrecorded_min:
        parts.append(f"넣은 양보다 적어도 {hype(view.unrecorded_min)}개가 줄었는데, Hyperliquid 스테이킹 기록에는 뺀 기록이 없어 "
                     "이유를 확인할 수 없습니다. 그래서 '계좌 전체' 입출금 맞춰 보기가 어긋납니다.")
    parts.append("무기한선물 성과와 프랍펌 규칙 적용에는 영향이 없습니다.")
    return " ".join(parts)


def kst_times(ms_list):
    return pd.to_datetime(ms_list, unit="ms", utc=True).tz_convert("Asia/Seoul")


@dataclass(frozen=True)
class EquityView:
    """자산 곡선 두 개(무기한선물·계좌 전체)와 관측 낙폭. 계산은 src/analytics/equity.py."""

    perp: object
    total: object
    dd_perp: object
    dd_total: object


def equity_of(snap: RawSnapshot) -> EquityView | None:
    """한눈에 보기와 성과 구역이 같은 결과를 쓴다. 포트폴리오 이력이 없으면 None."""
    portfolio = snap.data.get("portfolio")
    if not portfolio:
        return None
    # 30일보다 긴 기간이면 그 앞은 전체 기간 기록(일주일 간격)으로 잇는다(v0.3.0). 30일은 예전 그대로.
    since = snap.start_ms if snap.days > RULE_DAYS else None
    perp, total = build_series(portfolio, "perp", since), build_series(portfolio, "total", since)
    return EquityView(
        perp, total, analyze_drawdown(perp, snap.start_ms, snap.end_ms), analyze_drawdown(total, snap.start_ms, snap.end_ms)
    )


def add_series_line(fig: go.Figure, series, value_of, name: str, color: str, hover: str):
    """자산 기록 선 하나. 30일보다 앞 거친 구간(일주일 간격)은 점선으로 따로 그린다(v0.3.0)."""
    cut = series.coarse_until_ms
    groups = [([p for p in series.points if p.time_ms <= cut], True), ([p for p in series.points if p.time_ms >= cut], False)] \
        if cut else [(series.points, False)]
    for points, rough in groups:
        if len(points) < (2 if rough else 1):
            continue
        fig.add_trace(go.Scatter(
            x=kst_times([p.time_ms for p in points]), y=[float(value_of(p)) for p in points],
            name=name, legendgroup=name, showlegend=not rough, mode="lines+markers" if rough else "lines",
            line=dict(color=color, width=2, dash="dot" if rough else "solid"), marker=dict(size=5),
            hovertemplate="%{x|%m-%d %H:%M}<br>" + hover + "<extra></extra>",
        ))


def coarse_caption(*series_list) -> str | None:
    """거친 구간이 있으면 그래프 아래 한 줄."""
    steps = [s.coarse_step_ms for s in series_list if s.coarse_until_ms]
    if not steps:
        return None
    days = max(1, round(max(steps) / DAY_MS))
    return f"점선은 Hyperliquid 자산 기록이 약 {days}일에 한 번뿐인 구간입니다. 그 사이 오르내림은 보이지 않습니다."


def zero_caption(perp, total) -> str | None:
    """누적 손익 그래프의 0이 언제인지 한 줄(v0.3.6). 30일보다 앞을 이어 붙인 그래프에만 쓴다.

    두 선의 첫 기록이 다른 날이면 둘 다 적는다. 앞 기록이 없는 새 계정은 30일 기록의 첫 점이 '기간 시작에 찍힌 0'이라
    첫 기록이라고 할 수 없어 적지 않는다(실지갑 W06).
    """
    if not (perp.coarse_until_ms or total.coarse_until_ms):
        return None
    days = {name: format_ms(s.points[0].time_ms)[:10] for name, s in (("무기한선물", perp), ("계좌 전체", total)) if s.points}
    if len(set(days.values())) == 1:
        return f"누적 손익은 첫 기록({next(iter(days.values()))})을 0으로 두고 셉니다."
    return f"누적 손익은 각 선의 첫 기록({', '.join(f'{name} {day}' for name, day in days.items())})을 0으로 두고 셉니다."


def render_equity(snap: RawSnapshot, eq: EquityView | None):
    """자산 곡선·관측 낙폭·입출금 검증. 누적 손익 곡선만 펼쳐 두고 나머지는 '자세히'에 접는다."""
    st.markdown(f"#### {span_text(snap)} 손익 흐름")
    if eq is None:
        st.info("자산 기록을 받지 못해 그래프를 그릴 수 없습니다.")
        return
    perp, total, dd_perp, dd_total = eq.perp, eq.total, eq.dd_perp, eq.dd_total

    def row(label, series, dd):
        # 계산할 수 없는 값은 None(화면에 빈칸) — 0으로 채우지 않는다
        enough = len(series.points) >= 2
        return {
            "범위": label,
            "지금 금액": float(series.latest_value) if series.points else None,
            "기간 손익": float(series.pnl_change) if enough else None,
            "가장 크게 잃은 폭": float(-dd.amount) if dd.amount is not None else None,
            "잃은 폭(%)": float(dd.pct * 100) if dd.pct is not None else None,
            "% 계산": ("일부만" if dd.pct_partial else "전체") if dd.pct is not None else "계산 못 함",
            "잃은 기간": dd.period_label,
            "넣고 뺀 돈": float(series.net_flow) if enough else None,
            "기록 수": len(series.points),
            "기록 간격 최대(시간)": round(series.max_gap_ms / 3_600_000, 1) if enough else None,
        }

    fig = go.Figure()
    for series, name, color in ((perp, "무기한선물", "#5E8BDE"), (total, "계좌 전체", "#A3A3A3")):
        add_series_line(fig, series, lambda p: p.pnl, name, color, name + " 누적 손익 %{y:$,.0f}")
    if dd_perp.peak_ms and dd_perp.trough_ms:
        by_time = {p.time_ms: p for p in perp.points}
        fig.add_trace(go.Scatter(
            x=kst_times([dd_perp.peak_ms, dd_perp.trough_ms]),
            y=[float(by_time[dd_perp.peak_ms].pnl), float(by_time[dd_perp.trough_ms].pnl)],
            name="가장 크게 잃은 구간", mode="markers+lines", line=dict(color="#ef4444", dash="dot"),
            marker=dict(size=9, color="#ef4444"),
            hovertemplate="%{x|%m-%d %H:%M}<br>%{y:$,.2f}<extra>가장 크게 잃은 구간</extra>",
        ))
    pnl_values = [p.pnl for s in (perp, total) for p in s.points]
    style_money_chart(fig, pnl_values, "누적 손익 (입출금 빼고, 한국시간)", 300,
                      legend=dict(orientation="h", y=1.12, x=1, xanchor="right"))
    st.plotly_chart(fig, width="stretch")
    for caption in (coarse_caption(perp, total), zero_caption(perp, total)):
        if caption:
            st.caption(caption)

    ledger = snap.data.get("userNonFundingLedgerUpdates") or []
    flows = [classify_ledger(e, snap.address) for e in ledger]
    with st.expander(f"자세히: 잃은 폭 표 · 계좌 금액 · 입출금 기록 ({len(flows)}건)"):
        money = st.column_config.NumberColumn(format="dollar")
        st.dataframe(
            pd.DataFrame([row("무기한선물 (HIP-3 포함)", perp, dd_perp), row("계좌 전체 (현물 포함)", total, dd_total)]),
            hide_index=True,
            width="stretch",
            column_config={
                "지금 금액": money,
                "기간 손익": money,
                "가장 크게 잃은 폭": money,
                "넣고 뺀 돈": money,
                "잃은 폭(%)": st.column_config.NumberColumn(format="%.2f%%"),
            },
        )
        if perp.points and total.points and perp.latest_value < total.latest_value / 2:
            st.caption(
                "· 현물을 담보로 쓰는 계정이라 무기한선물 기준 %가 크게 나옵니다. 계좌 전체 기준 %를 같이 보십시오."
            )
        st.caption("· 무기한선물 기간 손익은 아직 안 닫은 포지션의 손익 변화까지 포함해서, 위 순손익과 다를 수 있습니다.")
        notes = [f"무기한선물: {n}" for n in dd_perp.notes] + [f"계좌 전체: {n}" for n in dd_total.notes]
        for note in dict.fromkeys(notes + perp.notes + total.notes):
            st.caption(f"· {note}")

        fig2 = go.Figure()
        for series, name, color in ((total, "계좌 전체", "#A3A3A3"), (perp, "무기한선물", "#5E8BDE")):
            add_series_line(fig2, series, lambda p: p.account_value, name, color, name + " 금액 %{y:$,.2f}")
        moves = [p for p in total.points[1:] if abs(p.flow) >= 1]
        if moves:
            fig2.add_trace(go.Scatter(
                x=kst_times([p.time_ms for p in moves]),
                y=[float(p.account_value) for p in moves],
                name="입출금", mode="markers",
                marker=dict(
                    size=11,
                    symbol=["triangle-up" if p.flow > 0 else "triangle-down" for p in moves],
                    color=["#22c55e" if p.flow > 0 else "#ef4444" for p in moves],
                ),
                customdata=[float(p.flow) for p in moves],
                hovertemplate="%{x|%m-%d %H:%M} 무렵<br>넣고 뺀 돈 %{customdata:$,.2f}<extra></extra>",
            ))
        style_money_chart(fig2, [p.account_value for s in (perp, total) for p in s.points],
                          "계좌 금액 (입출금 포함, ▲넣음 ▼뺌)", 300, legend=dict(orientation="h", y=1.12, x=1, xanchor="right"))
        st.plotly_chart(fig2, width="stretch")

        st.markdown(f"**입출금 기록과 맞춰 보기 ({len(flows)}건)**")
        # 원장은 조회 구간 시작부터만 받으므로, 그 뒤 자산 표본끼리만 비교한다(Day 16).
        # 전체 기간은 금액 0인 첫 자산 기록보다 앞 첫 입금까지 센다(v0.3.1)
        check = reconcile_flows(total, flows, ledger_from_ms=snap.start_ms, from_account_start=snap.all_time)
        if check:
            tolerance = max(Decimal("1"), abs(check.implied) * Decimal("0.0001"))
            line = (
                f"자산 기록으로 본 넣고 뺀 돈 {signed_usd(check.implied)} · 입출금 기록 합계 {signed_usd(check.ledger)} · "
                f"차이 {signed_usd(check.difference)} (비교 기간 {format_ms(check.start_ms)} ~ {format_ms(check.end_ms)})"
            )
            if abs(check.difference) <= tolerance and not check.unknown:
                st.success(line + " → 맞습니다")
            else:
                # R-3: 스테이킹 지갑이면 그쪽 이유를 말한다(출금 시각 설명은 엉뚱했다)
                staking = staking_of(snap)
                if staking is not None and staking.unrecorded_min:
                    why = (f"스테이킹 잔고가 기록 없이 적어도 HYPE {hype(staking.unrecorded_min)}개 줄어서 차이가 납니다"
                           "(이유는 Hyperliquid 기록에 없음, '원본 데이터 → 스테이킹' 참고).")
                elif snap.all_time:
                    # 전체 기간은 몇 년치라 원인이 여럿 섞일 수 있다. 실지갑 W07은 차이가 스테이킹 기록이 없는 한 주에서
                    # 났는데 예전 문장은 스테이킹을 이유로 짐작했다(v0.3.1). 확인한 것만 말한다
                    why = ("이유는 Hyperliquid 기록으로 확인하지 못했습니다. 전체 기간은 몇 년치라 원인이 여럿 섞일 수 있습니다. "
                           "무기한선물 성과와 프랍펌 규칙 적용에는 영향이 없습니다.")
                elif any(f.kind == "cStakingTransfer" for f in flows):
                    why = "HYPE 스테이킹 기록이 있어서, 스테이킹한 HYPE가 기록 없이 빠진 만큼 차이가 날 수 있습니다."
                else:
                    why = "출금은 금액이 먼저 빠지고 기록이 나중에 찍혀서 기간 끝에서 어긋날 수 있습니다."
                st.warning(line + f" → 차이가 있습니다(판단 못 한 기록 {check.unknown}건). " + why)
        if flows:
            st.dataframe(
                pd.DataFrame([
                    {
                        "시각(한국)": format_ms(f.time_ms),
                        "종류": FLOW_LABELS.get(f.kind, f.kind),
                        "방향": DIRECTION_LABELS[f.direction],
                        "금액(USD)": float(f.usd) if f.usd is not None else None,
                        "토큰": f.token,
                        "수량": str(f.amount) if f.amount is not None else "",
                    }
                    for f in flows
                ]),
                hide_index=True,
                width="stretch",
                column_config={"금액(USD)": st.column_config.NumberColumn(format="dollar")},
            )
        st.caption("선물↔현물처럼 내 계좌끼리 옮긴 돈은 기록에 없을 수 있어서, 맞춰 보기는 계좌 전체 기준으로만 합니다.")


def add_kst_time(df: pd.DataFrame) -> pd.DataFrame:
    if "time" in df.columns:
        df.insert(0, "시각(한국)", df["time"].map(format_ms))
    return df


def coverage_table(snap: RawSnapshot) -> pd.DataFrame:
    rows = []
    for c in snap.coverage:
        if c.issues:
            status = "일부만 받음 · " + " / ".join(c.issues)
        elif c.count == 0:
            status = "기록 없음"
        else:
            status = "다 받음"
        rows.append(
            {
                "데이터": SOURCE_LABELS.get(c.name, c.name),
                "상태": status,  # 중요한 칸을 앞으로(전에는 맨 끝이라 옆으로 밀어야 보였다)
                "구간 안 건수": c.count,
                "이번에 새로 받음": c.new_records,
                "요청 횟수": c.pages,
                "첫 기록": format_ms(c.first_ms),
                "마지막 기록": format_ms(c.last_ms),
            }
        )
    return pd.DataFrame(rows)


def raw_json_preview(items, label: str):
    with st.expander(f"원본 JSON 보기 ({label})"):
        if isinstance(items, list) and len(items) > RAW_PREVIEW_ROWS:
            st.caption(f"전체 {len(items):,}건 중 앞 {RAW_PREVIEW_ROWS}건만 보입니다. 전체는 위 'JSON 내려받기'로 받으십시오.")
            items = items[:RAW_PREVIEW_ROWS]
        st.json(to_json_text(items), expanded=False)


def render_list_tab(items: list, columns_front: list[str], label: str, span: str):
    if not items:
        st.info(f"{span} 안에 받은 {label} 기록이 없습니다.")
        return
    df = add_kst_time(pd.json_normalize(items))
    df.columns = [c.removeprefix("delta.") for c in df.columns]
    front = ["시각(한국)"] + [c for c in columns_front if c in df.columns]
    rest = [c for c in df.columns if c not in front and c not in ("time",)]
    st.dataframe(df[front + rest], hide_index=True, width="stretch")
    raw_json_preview(items, label)


VERDICT_BADGES = {"TARGET OBSERVED": "green", "BREACH OBSERVED": "red", "IN PROGRESS": "gray", "INCONCLUSIVE": "orange"}


def result_notices(snap: RawSnapshot) -> list[tuple[str, str]]:
    """결과 위쪽 안내·경고 → (종류, 문장). 화면과 결과 이미지(v0.3.5)가 같이 쓴다."""
    notices = []
    whole = all_time_notice(snap)
    if whole:
        notices.append(whole)
    for name, message in snap.errors.items():
        notices.append(("error", f"{SOURCE_LABELS.get(name, name)}: {message}"))
    if not snap.is_complete:
        notices.append(("warning", f"{WARN_PARTIAL}. 아래 숫자는 받은 기록만으로 계산했으니 참고로만 보십시오. "
                                   f"{WARN_WHERE}"))
    ledger = snap.data.get("userNonFundingLedgerUpdates") or []
    sub_moves = sum(1 for e in ledger if e["delta"].get("type") == "subAccountTransfer")
    if sub_moves:
        notices.append(("info", f"{NOTE_SUB_ACCOUNT}이 {sub_moves:,}건 있습니다. 실제 거래는 하위 계정에서 했을 수 있으니 "
                                "하위 계정 주소도 따로 조회해 보십시오."))
    # Day 16 (W04): 스테이킹한 HYPE가 기록 없이 '계좌 전체'에서 빠졌다. v0.2.3부터 스테이킹 잔고·기록으로 숫자를 말한다
    notice = staking_notice(staking_of(snap), ledger, span_text(snap))
    if notice:
        notices.append(("info", notice))
    late = late_first_fill(snap)
    if late:
        notices.append(("info", late))
    return notices


def render_snapshot(snap: RawSnapshot):
    """결과 화면: 머리말·경고 → 한눈에 보기 → 고른 구역 하나 (Day 13)."""
    st.subheader(f"{mask_address(snap.address)} · {span_text(snap)}")
    st.caption(f"{format_ms(snap.start_ms)} ~ {format_ms(snap.end_ms)} (한국시간)")
    rules = snap.for_rules
    if rules is not snap and snap.all_time:
        st.caption(
            f"프랍펌 규칙은 최근 {rules.days}일로만 대 봅니다. 그보다 앞은 자산 기록이 1~2주에 한 번뿐이라 "
            "하루 손실 한도 같은 조건을 확인할 수 없습니다."
        )
    elif rules is not snap:
        st.caption(
            f"프랍펌 규칙은 최근 {rules.days}일로만 대 봅니다. 그보다 앞은 Hyperliquid가 공식 거래량을 알려 주지 않아 "
            "빠진 체결이 있는지 맞춰 볼 수 없고, 자산 기록도 1~2주에 한 번뿐입니다."
        )
    notices = result_notices(snap)
    show = {"caption": st.caption, "info": st.info, "warning": st.warning, "error": st.error}
    for kind, text in notices:
        show[kind](text)

    perf, eq = performance_of(snap), equity_of(snap)
    rules_eq = eq if rules is snap else equity_of(rules)
    render_overview(snap, perf, eq, rules, rules_eq, notices)

    # st.tabs는 숨겨진 탭의 표 폭을 0으로 잡아 첫 열만 보이는 문제가 있어, 고른 구역만 그때 그린다.
    # 화면에서 빠진 구역의 입력값(계좌 규모·내 조건 등)은 각 위젯의 persist_state="page"가 지켜 준다.
    view = st.segmented_control(
        "구역", RESULT_VIEWS, default=RESULT_VIEWS[0], required=True, key="result_view", label_visibility="collapsed"
    )
    if view == VIEW_RULES:
        render_eligibility(rules, shown_days=snap.days)
    elif view == VIEW_RAW:
        render_raw(snap)
    else:
        render_performance(perf, span_text(snap))
        render_equity(snap, eq)


def late_first_fill(snap: RawSnapshot) -> str | None:
    """30일보다 긴 기간에서 앞 구간 기록이 비면 사실대로 말한다(v0.3.0).

    - 전체 기간 자산 기록이 구간 시작보다 늦게 시작하면(새 계정, 실지갑 W06) 그 날짜를 말한다.
    - 아니면 받은 일반 체결의 첫 시각이 구간 시작보다 2일 넘게 늦을 때, 거래가 없었는지 기록을 안 준 건지 가를 수
      없다고 말한다. 많이 거래하는 지갑은 Hyperliquid가 옛날 체결을 빈 응답으로 준다(실측 약 20~49일 앞까지만).
      TWAP 조각 체결은 따로 오고 더 앞까지 올 수 있어서(실지갑 W05) 일반 체결을 기준으로 본다.
    체결이 하나도 없으면 말하지 않는다(30일 보기와 같게).
    """
    if snap.days <= RULE_DAYS or snap.all_time:  # 전체 기간은 all_time_notice가 공식 거래량으로 말한다
        return None
    late = 2 * DAY_MS
    periods = dict(snap.data.get("portfolio") or [])
    starts = [t for name in ("allTime", "perpAllTime")
              for t, _ in (periods.get(name) or {}).get("accountValueHistory", []) if isinstance(t, int)]
    if starts and min(starts) - snap.start_ms > late:
        return (f"이 지갑의 Hyperliquid 자산 기록은 {format_ms(min(starts))[:10]}부터 시작합니다. "
                "그 전 기간은 기록이 없어서 숫자에 들어 있지 않습니다.")

    def first(name):
        times = [f["time"] for f in snap.data.get(name) or [] if isinstance(f.get("time"), int)]
        return min(times) if times else None

    normal, twap = first("userFillsByTime"), first("userTwapSliceFillsByTime")
    base = normal if normal is not None else twap
    if base is None or base - snap.start_ms <= late:
        return None
    extra = f"(TWAP 조각 체결은 {format_ms(twap)[:10]}부터)" if normal is not None and twap is not None and twap < base - late else ""
    return (f"받은 체결은 {format_ms(base)[:10]}부터입니다{extra}. 그 전에 거래가 없었는지, Hyperliquid가 옛날 기록을 주지 "
            "않은 건지는 구분할 수 없습니다. 많이 거래하는 지갑은 옛날 체결을 주지 않는 경우가 있습니다.")


def first_fill_ms(snap: RawSnapshot, name: str) -> int | None:
    times = [f["time"] for f in snap.data.get(name) or [] if isinstance(f.get("time"), int)]
    return min(times) if times else None


def all_time_notice(snap: RawSnapshot) -> tuple[str, str] | None:
    """전체 기간 보기 안내(v0.3.1) → ("caption" | "info", 문장). 다른 기간이면 None.

    전체 기간은 공식 전체 기간 거래량(perpAllTime vlm)이 있어서, 체결을 다 받았는지 사실대로 말할 수 있다.
    - 계정 기록이 모두 최근 30일 안: 전체 기간이 최근 30일과 같다고 말한다.
    - 0.1% 안에서 맞음: 계정 첫 거래부터 다 받았다고 한 줄.
    - 모자람: 첫 일반 체결이 계정 시작보다 늦으면 "Hyperliquid가 ○○ 앞 체결을 주지 않았습니다"(실측 W03: 약 2달 빠짐).
      요청 상한·오류로 못 받은 구간이 남았으면 그 이유로 말한다. 첫 일반 체결이 계정 시작 무렵이면 앞이 아니라 다른
      데(오래된 TWAP 조각 등)가 빠진 것이라 날짜를 대지 않는다.
    """
    if not snap.all_time:
        return None
    if snap.recent is None:
        first = account_start_ms(snap.data)
        since = f"{format_ms(first)[:10]}부터라" if first is not None else "최근 30일 안에서 시작해서"
        return "info", f"이 지갑의 Hyperliquid 기록은 {since} 전체 기간이 최근 30일과 같습니다."
    gap = volume_gap_ratio(snap.data, ALL_TIME_VOLUME)
    if gap is None:
        return "caption", "Hyperliquid가 전체 기간 거래량을 알려 주지 않아서, 빠진 체결이 있는지는 맞춰 보지 못했습니다."
    pct = f"{abs(gap) * 100:.2f}%"
    if abs(gap) <= VOLUME_TOLERANCE:
        return "caption", ("받은 체결 거래량이 Hyperliquid 공식 전체 기간 거래량과 0.1% 안에서 맞습니다. "
                           "계정 첫 거래부터 체결을 다 받았습니다.")
    if gap > 0:
        return "info", f"받은 체결 거래량이 Hyperliquid 공식 전체 기간 거래량보다 {pct} 많습니다. 왜 다른지 확인이 필요합니다."
    normal, twap = first_fill_ms(snap, "userFillsByTime"), first_fill_ms(snap, "userTwapSliceFillsByTime")
    base = normal if normal is not None else twap
    short = f"받은 체결 거래량이 공식 전체 기간 거래량보다 {pct} 적어서, 그 앞 거래는 성과 숫자에 들어 있지 않습니다."
    if base is None:
        return "info", "체결을 하나도 받지 못했는데 Hyperliquid 공식 전체 기간 거래량은 있습니다. 체결 기록이 빠져 있습니다."
    day = format_ms(base)[:10]
    extra = f"(TWAP 조각 체결은 {format_ms(twap)[:10]}부터)" if normal is not None and twap is not None and twap < normal - 2 * DAY_MS else ""
    if any(c.unfinished for c in snap.coverage if c.name in FILL_SOURCES):
        return "info", (f"요청 횟수 상한에 닿았거나 오류가 나서 {day} 앞 체결은 아직 받지 못했습니다{extra}. "
                        f"다시 분석하면 이어서 받습니다. {short}")
    if base - snap.start_ms <= 2 * DAY_MS:
        return "info", (f"받은 체결 거래량이 Hyperliquid 공식 전체 기간 거래량보다 {pct} 적습니다. 일반 체결은 계정 처음부터 받았지만 "
                        "빠진 체결이 있습니다. 오래된 TWAP 조각 체결은 Hyperliquid가 주지 않는 경우가 있습니다.")
    return "info", f"Hyperliquid가 {day} 앞 체결을 주지 않았습니다{extra}. {short}"


FILL_SOURCES = ("userFillsByTime", "userTwapSliceFillsByTime")


def eval_common(snap: RawSnapshot) -> dict:
    """평가 곡선을 만들 때 공통으로 넘기는 값: 데이터가 온전한지, 체결 시각(최소 거래일 계산용).

    체결을 일부만 받았으면 받은 체결 시각과 함께 fills_partial=True를 넘긴다(Day 15). 엔진은 확인된
    거래일만으로 기준을 채우면 충족으로, 못 채우면 '확인 못 함 · 추정'으로 둔다(Day 14 QA D2: 적게 센 날로
    '안 채움'이라 하지 않는다). 빠진 체결은 거래한 날을 늘릴 뿐 줄이지 않기 때문이다.
    """
    fills_known = all(c.complete for c in snap.coverage if c.name in FILL_SOURCES) and not any(
        n in snap.errors for n in FILL_SOURCES)
    return dict(
        data_complete="portfolio" not in snap.errors,
        fill_times_ms=tuple(f["time"] for f in all_fills(snap) if isinstance(f.get("time"), int)),
        fills_partial=not fills_known,
    )


def overview_report(snap: RawSnapshot, eq: EquityView | None):  # snap·eq는 규칙 적용 구간(최근 30일)
    """규칙 DB 프로그램을 환산 계좌 곡선에 적용한 결과 → ((보고서, 계좌 크기), None) 또는 (None, 못 한 이유).

    내 조건(Pioneer Custom)은 세지 않는다. 계좌 크기는 규칙 적용 구역에서 고른 값(구역을 떠나도 남는다).
    규칙이 모두 % 기준이라 크기는 결과를 바꾸지 않고, 그 크기를 팔지 않는 프로그램만 빠진다(아래 판정 표와 같음).
    """
    if eq is None:
        return None, "자산 기록이 없어 적용하지 못했습니다."
    try:
        db = load_rules()
    except RuleError:
        return None, "규칙 파일을 읽지 못했습니다."
    size = st.session_state.get("eval_size") or DEFAULT_ACCOUNT_SIZE
    path = path_for_account_size(eq.perp, size, snap.start_ms, snap.end_ms, **eval_common(snap))
    return (evaluate_all(db, path), size), None


def overview_verdicts(result, reason: str | None) -> str:
    """한눈에 보기의 규칙 적용 줄: 판정별 개수 배지."""
    if result is None:
        return f"{OVERVIEW_TITLE} · {reason}"
    report, size = result
    counts = Counter(ev.verdict for ev in report.results)
    badges = " ".join(f":{VERDICT_BADGES[v]}-badge[{label} {counts.get(v, 0)}]" for v, label in VERDICT_LABELS.items())
    extra = []
    estimated = sum(1 for ev in report.results if ev.estimated)
    if estimated:
        extra.append(f"그중 {ESTIMATED} {estimated}개")
    if report.skipped:
        extra.append(f"이 크기 계좌가 없는 프로그램 {len(report.skipped)}개")
    return (
        f"{OVERVIEW_TITLE} · ${size:,.0f} 계좌로 환산 · 프로그램 {len(report.results)}개&nbsp;&nbsp;{badges}"
        + ("".join(f" · {x}" for x in extra))
    )


def summary_sentence(snap: RawSnapshot, perf: PnLSummary, result, reason: str | None) -> str:
    """결과 맨 위 한 줄: 숫자와 표를 보기 전에 '그래서 어떻다는 건지'."""
    parts = [f"{span_text(snap)} 무기한선물 순손익 **{short_usd(perf.perp_net_realized)}**."]
    rules = snap.for_rules
    period = f"최근 {rules.days}일을 " if rules is not snap else ""
    if result is None:
        parts.append(f"프랍펌 규칙 적용은 하지 못했습니다({reason.rstrip('.')}).")
    else:
        report, _ = result
        counts = Counter(ev.verdict for ev in report.results)
        found = " · ".join(f"{label} {counts[v]}개" for v, label in VERDICT_LABELS.items() if counts.get(v))
        estimated = sum(1 for ev in report.results if ev.estimated)
        tail = f" (그중 {ESTIMATED} {estimated}개)" if estimated else ""
        parts.append(f"{period}프랍펌 프로그램 {len(report.results)}개 조건으로 보면 {found}{tail}.")
    if not snap.is_complete:
        parts.append("기록 일부가 빠진 상태라 참고로만 보십시오.")
    return " ".join(parts)


def overview_metrics(snap: RawSnapshot, perf: PnLSummary, eq: EquityView | None) -> list[tuple[str, str, str]]:
    """한눈에 보기 다섯 칸 → (이름, 값, 도움말). 화면과 결과 이미지가 같은 값을 쓴다(v0.3.5)."""
    total = eq.total if eq else None
    dd = eq.dd_perp if eq else None
    known = dd is not None and dd.amount is not None
    return [
        (
            "지금 계좌 금액",
            short_usd(total.latest_value, signed=False) if total and total.points else "-",
            "현물까지 합친 지금 금액입니다. 아직 안 닫은 포지션의 손익도 들어 있습니다.",
        ),
        (
            "전체 순손익 (선물)" if snap.all_time else f"{snap.days}일 순손익 (선물)",
            short_usd(perf.perp_net_realized),
            f"{span_text(snap)} 무기한선물에서 닫은 거래의 손익 − 수수료 + 펀딩비입니다. "
            f"아직 안 닫은 포지션의 손익은 빠져 있습니다. {exact(perf.perp_net_realized)}",
        ),
        (
            "가장 크게 잃은 폭 (선물)" + (" · 일부 기간" if known and dd.period_complete is False else ""),
            short_usd(-dd.amount) if known else "계산 못 함",
            "무기한선물 누적 손익이 가장 높았을 때에서 가장 많이 떨어진 금액입니다. 넣고 뺀 돈은 빼고 계산합니다. "
            "Hyperliquid 기록이 몇 시간 간격이라 그 사이에 더 떨어졌을 수 있습니다."
            + (" 30일보다 앞은 기록이 1~2주에 한 번뿐이라 더 거친 값입니다." if eq and eq.perp.coarse_until_ms else ""),
        ),
        (
            "넣고 뺀 돈 (어림)",
            short_usd(total.net_flow) if total and len(total.points) >= 2 else "계산 못 함",
            "계좌 전체 기준으로 금액 변화에서 손익 변화를 뺀 값입니다. 넣으면 +, 빼면 −.",
        ),
        (
            METRIC_DATA,
            "다 받음" if snap.is_complete else "일부 빠짐",
            "무엇을 얼마나 받았는지는 '원본 데이터'에서 볼 수 있습니다. 일부가 빠졌으면 위 숫자는 참고로만 보십시오.",
        ),
    ]


def report_card(snap: RawSnapshot, metrics, summary: str, result, reason: str | None, notices) -> ReportCard:
    """남에게 보낼 결과 이미지의 내용(v0.3.5). 새로 계산하지 않고 화면에 나온 값만 옮긴다. 주소는 줄인 것만 쓴다.

    프로그램 줄은 '프랍펌 규칙 적용' 표의 환산 계좌 열과 같다. 이 크기 계좌가 없는 프로그램도 빼지 않고 적는다.
    """
    rules = snap.for_rules
    span = f"최근 {rules.days}일({format_ms(rules.start_ms)[:10]} ~ {format_ms(rules.end_ms)[:10]})"
    rows, size_text, footnotes = [], "", [NOT_A_PASS, NO_AFFILIATION]
    if result is None:
        note = reason or "-"
    else:
        report, size = result
        size_text = f" · ${size:,.0f} 계좌로 환산"
        note = f"{span} 기록의 수익률을 이 크기 계좌에 옮겨, 처음부터 한 번 시작했다면 어땠을지 대 본 결과입니다. {FIRST_EVENT_ONLY}"
        done = {ev.program_label: ev for ev in report.results}
        for program in load_rules().enabled_programs:
            ev = done.get(program.label)
            rows.append(RuleRow(program.label, ev.verdict if ev else None, verdict_cell(ev), plain(decided_cell(ev))))
        footnotes.append(f"'{ESTIMATED}'은 어림한 값이 섞인 결과입니다. 규칙 DB {report.db_version}. "
                         "프랍펌 규칙은 예고 없이 바뀔 수 있습니다.")
    texts = [(kind, plain(text).replace(WARN_WHERE, "").strip()) for kind, text in notices]
    short = mask_address(snap.address)
    day = format_ms(snap.fetched_at_ms)[:10]
    span_id = "all" if snap.all_time else f"{snap.days}d"
    return ReportCard(
        title=f"{short} · {span_text(snap)}",
        period=f"{format_ms(snap.start_ms)} ~ {format_ms(snap.end_ms)} (한국시간)",
        fetched=f"기록 받은 날짜 {day} (한국시간)",
        summary=plain(summary),
        metrics=tuple((label, value) for label, value, _ in metrics),
        rules_title=plain(OVERVIEW_TITLE) + size_text,
        rules_note=plain(note),
        rows=tuple(rows),
        alerts=tuple(text for kind, text in texts if kind in ("error", "warning")),
        warnings=tuple(text for kind, text in texts if kind not in ("error", "warning")),
        footnotes=tuple(footnotes),
        version=APP_CAPTION,
        file_name=f"pioneer_lab_{short.replace('...', '_')}_{span_id}_{day.replace('-', '')}.png",
    )


def render_overview(snap: RawSnapshot, perf: PnLSummary, eq: EquityView | None, rules: RawSnapshot,
                    rules_eq: EquityView | None, notices):
    """한눈에 보기: 구역을 바꿔도 늘 보이는 요약. 숫자는 아래 구역과 같은 계산 결과를 그대로 쓴다.

    성과 숫자는 고른 기간(snap), 프랍펌 규칙 적용은 최근 30일(rules)로 한다(v0.3.0).
    """
    result, reason = overview_report(rules, rules_eq)
    summary, metrics = summary_sentence(snap, perf, result, reason), overview_metrics(snap, perf, eq)
    with st.container(border=True):
        st.markdown(summary)
        for column, (label, value, help_text) in zip(st.columns(len(metrics)), metrics):
            column.metric(label, value, help=help_text)
        st.markdown(overview_verdicts(result, reason))
        st.caption(f"{NOT_A_PASS} 자세한 내용은 '{VIEW_RULES}'에서 볼 수 있습니다.")
        card = report_card(snap, metrics, summary, result, reason, notices)
        st.download_button(  # 그림은 눌렀을 때만 그린다
            REPORT_BUTTON, data=lambda: render_png(card), file_name=card.file_name, mime="image/png", on_click="ignore",
            help="이 요약과 프로그램별 결과를 이미지 한 장으로 받습니다. 지갑 주소는 앞뒤만 남기고 가립니다.",
        )


def render_raw(snap: RawSnapshot):
    """원본 데이터 구역: 받은 데이터 요약·수집 상태·내려받기·데이터 한계·원본 표."""
    data = snap.data
    state = data.get("clearinghouseState") or {}
    margin = state.get("marginSummary", {})
    positions = state.get("assetPositions", [])
    cov = {c.name: c for c in snap.coverage}

    st.markdown("#### 받은 데이터")
    m1, m2, m3, m4, m5 = st.columns(5)
    m1.metric(
        "기본 선물 계좌",
        usd(margin.get("accountValue")),
        help="Hyperliquid 계좌 현황이 알려 준 기본 무기한선물 계좌 금액입니다. HIP-3 시장과 현물은 빠져 있습니다"
        "('성과'의 손익 흐름 참고).",
    )
    m2.metric("열린 포지션", f"{len(positions)}개" if data.get("clearinghouseState") else "-")
    fills_cov, twap_cov = cov["userFillsByTime"], cov["userTwapSliceFillsByTime"]
    m3.metric(
        "받은 체결",
        f"{fills_cov.count + twap_cov.count:,}건" + ("" if fills_cov.complete and twap_cov.complete else " (일부)"),
        help=f"일반 체결 {fills_cov.count:,}건 + 시간 나눠 넣은 주문(TWAP) 조각 {twap_cov.count:,}건",
    )
    for col, name in ((m4, "userFunding"), (m5, "userNonFundingLedgerUpdates")):
        c = cov[name]
        col.metric(f"받은 {SOURCE_LABELS[name]}", f"{c.count:,}건" + ("" if c.complete else " (일부)"))

    st.dataframe(coverage_table(snap), hide_index=True, width="stretch")

    stamp = datetime.now(KST).strftime("%Y%m%d-%H%M")
    st.download_button(
        "전체 원본 JSON 내려받기",
        data=to_json_text(snapshot_to_dict(snap)),
        file_name=f"hyperliquid_{snap.address[:6]}_{snap.address[-4:]}_{stamp}.json",
        mime="application/json",
    )

    with st.expander("알아 둘 점 (기록의 한계)"):
        st.markdown(
            "- 체결 수는 주문 하나가 여러 번 나눠 처리된 조각까지 센 수입니다. 끝난 거래 수가 아닙니다.\n"
            "- Hyperliquid는 지갑마다 너무 오래된 체결은 주지 않습니다. 그래서 받은 체결의 거래량을 Hyperliquid가 알려 준\n"
            "  30일 거래량과 맞춰 보고, 0.1% 넘게 모자라면 '일부만 받음'으로 표시합니다.\n"
            f"- 체결은 한 번 조회할 때 최대 {MAX_PAGES['userFillsByTime']}번까지 요청하고, **최근 기록부터** 받습니다. 그보다 많이 거래한 지갑은\n"
            "  오래된 쪽이 빠지고, 다시 분석하면 빠진 부분만 이어서 받습니다.\n"
            "- 시간을 나눠 넣는 주문(TWAP)의 조각 체결은 따로 받아 합칩니다. 오래된 조각은 Hyperliquid가 주지 않을 수 있습니다.\n"
            "- 계좌 현황은 기본 무기한선물 계좌만 보여 줍니다. HIP-3 시장과 현물은 '성과'의 손익 흐름에서 봅니다.\n"
            "- 자산 기록은 Hyperliquid가 2~26시간 간격으로 남긴 값입니다. 그 사이에 더 오르내렸을 수 있습니다.\n"
            f"- 최근 {SETTLE_MS // 60000}분 안의 기록은 늦게 잡힐 수 있어서 다음 조회 때 한 번 더 확인합니다.\n"
            "- 성과는 닫은 거래의 손익만 봅니다. 안 닫은 포지션까지 포함한 흐름은 '성과'의 손익 흐름에서 봅니다.\n"
            "- 체결 기록의 손익(closedPnl)은 수수료를 빼기 전 금액이라, 수수료는 한 번만 뺍니다.\n"
            "- 날짜는 UTC 기준입니다. 프랍펌 규칙 적용은 프로그램마다 하루가 바뀌는 시각에 따로 맞춥니다."
            + ("\n- 전체 기간은 계정 첫 기록부터 받습니다. 체결은 최근 30일과 그 앞을 합쳐 최대 "
               f"{ALL_TIME_MAX_PAGES['userFillsByTime']}번까지 최근부터 요청하고, 받은 체결 거래량을 Hyperliquid가 알려 준 "
               "전체 기간 거래량과 맞춰 봅니다. 자산 기록은 30일보다 앞이 1~2주에 한 번뿐입니다." if snap.all_time
               else "\n- 30일보다 앞은 Hyperliquid가 공식 거래량을 알려 주지 않아, 그 구간에 빠진 체결이 있는지 맞춰 볼 수 없습니다. "
               "자산 기록도 1~2주에 한 번뿐입니다." if snap.days > RULE_DAYS else "")
        )

    # st.tabs는 숨겨진 탭의 표 폭을 0으로 잡아 첫 열만 보이는 문제가 있어,
    # 선택한 화면만 그때 그리는 버튼 묶음을 쓴다.
    view = st.segmented_control(
        "보기",
        ["체결", "펀딩비", "입출금·이체", "스테이킹", "계좌 현황", "자산 기록"],
        default="체결",
        required=True,
        key="snapshot_view",
        label_visibility="collapsed",
        persist_state="page",
    )

    if view == "체결":
        render_list_tab(
            all_fills(snap),
            ["coin", "dir", "side", "px", "sz", "fee", "feeToken", "closedPnl", "oid", "tid", "twapId"],
            "체결",
            span_text(snap),
        )
    elif view == "펀딩비":
        render_list_tab(data["userFunding"], ["coin", "usdc", "szi", "fundingRate"], "펀딩비", span_text(snap))
    elif view == "입출금·이체":
        render_list_tab(data["userNonFundingLedgerUpdates"], ["type", "usdc", "usdcValue", "token", "amount"], "입출금·이체",
                        span_text(snap))
    elif view == "스테이킹":
        render_staking_tab(snap)
    elif view == "계좌 현황":
        if data.get("clearinghouseState") is None:
            st.info("계좌 현황을 받지 못했습니다.")
        elif positions:
            pos_df = pd.json_normalize([p.get("position", {}) for p in positions])
            front = ["coin", "szi", "entryPx", "positionValue", "unrealizedPnl", "leverage.value", "liquidationPx"]
            st.dataframe(pos_df[[c for c in front if c in pos_df.columns]], hide_index=True, width="stretch")
            raw_json_preview(state, "계좌 현황")
        else:
            st.info("지금 열린 무기한선물 포지션이 없습니다.")
            raw_json_preview(state, "계좌 현황")
    else:
        if data.get("portfolio") is None:
            st.info("자산 기록을 받지 못했습니다.")
            return
        rows = []
        for period, body in data["portfolio"]:
            history = body.get("accountValueHistory", [])
            rows.append(
                {
                    "기간": period,
                    "기록 수": len(history),
                    "첫 기록": format_ms(history[0][0]) if history else "-",
                    "마지막 기록": format_ms(history[-1][0]) if history else "-",
                    "거래량(vlm)": usd(body.get("vlm")),
                }
            )
        st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
        st.caption("그래프는 '성과'에서 볼 수 있습니다.")
        raw_json_preview(data["portfolio"], "자산 기록")


def render_staking_tab(snap: RawSnapshot):
    """원본 데이터 → 스테이킹 (v0.2.3): 지금 잔고와 이번 기간 기록. 검증인 주소는 보여 주지 않는다."""
    v = staking_of(snap)
    if v is None:
        st.info("스테이킹 잔고를 받지 못했습니다." if "delegatorSummary" in snap.errors
                else "스테이킹 정보가 없습니다(스테이킹을 받기 전에 저장한 기록입니다).")
        return
    a, b, c, d = st.columns(4)
    a.metric("지금 스테이킹 잔고", f"{hype(v.total)} HYPE")
    b.metric("검증인에게 맡김", f"{hype(v.delegated)} HYPE")
    c.metric("안 맡김", f"{hype(v.undelegated)} HYPE")
    d.metric("빼는 중", f"{hype(v.pending)} HYPE", help="빼기 시작하면 7일 뒤에 끝납니다. 그동안은 잔고에 남아 있습니다.")
    st.caption(f"{span_text(snap)}: 넣음 HYPE {hype(v.deposits)} · 뺌 HYPE {hype(v.withdrawals)} · "
               f"맡김·회수 {v.delegations}건 · 기간 밖까지 전체 기록 {v.all_events}건")
    if not v.history_known:
        st.warning("스테이킹 기록을 받지 못해 잔고만 보입니다.")
    if v.unrecorded_min:
        st.warning(f"넣은 양보다 적어도 HYPE {hype(v.unrecorded_min)}개가 줄었는데 뺀 기록이 없습니다. "
                   "Hyperliquid 스테이킹 기록에 그 움직임이 없어 이유를 확인할 수 없습니다.")
    if v.unknown:
        st.caption(f"종류를 알 수 없는 기록 {v.unknown}건이 있어, 기록 없이 줄어든 양은 말하지 않습니다.")
    if v.events:
        st.dataframe(pd.DataFrame([{
            "시각(한국)": format_ms(e.time_ms), "종류": STAKING_KIND_LABELS[e.kind],
            "HYPE": float(e.amount) if e.amount is not None else None,
        } for e in v.events]), hide_index=True, width="stretch")
    elif v.history_known:
        st.info(f"{span_text(snap)} 안의 스테이킹 기록이 없습니다.")
    st.caption("검증인 주소는 보여 주지 않습니다. 원본은 위 'JSON 내려받기'에 들어 있습니다.")


@st.cache_resource(show_spinner=False)
def retention_job() -> RetentionJob:
    """서버(프로세스)에 하나: 서버가 켜진 뒤 첫 화면이 열릴 때 한 번, 그 뒤 하루에 한 번 마지막 조회 뒤 14일 지난 지갑 기록을
    지운다(v0.3.2). 알파 서버에서는 화면과 상관없이 도는 retention 서비스(scripts/purge_expired.py --loop)가 따로 있다(v0.3.3).

    시계는 조회 시각을 적는 수집기와 같은 것을 쓴다(시험에서 가상 '지금'을 쓰면 둘이 같이 바뀌게).
    """
    return RetentionJob(now_fn=lambda: collector_module._now_ms()).start()


def get_storage() -> Storage:
    """화면(브라우저 탭)마다 저장소 연결 하나. 파일은 data/pioneer.db 하나를 같이 쓴다.

    v0.3.2 동시 쓰기 시험: 연결을 화면마다 따로 열어야 다른 화면이 오래 저장하는 동안에도 읽기가 기다리지 않는다(WAL).
    연결 하나를 모두가 같이 쓰면 그 연결의 잠금 때문에 읽기도 저장이 끝날 때까지 기다린다. 저장끼리는 SQLite가
    차례를 지키고(최대 30초 대기), 새 화면이 저장소를 여는 순간에는 아무것도 쓰지 않는다.
    """
    if "storage" not in st.session_state:
        st.session_state["storage"] = Storage()
    return st.session_state["storage"]


def load_snapshot(address: str, refresh: bool, days):
    """days: 30 · 90 · PERIOD_ALL(전체 기간, v0.3.1)."""
    whole = days == PERIOD_ALL
    # 전체 기간은 오래 걸릴 수 있어 진행 문구마다 붙여 둔다(한 번 받은 기록은 저장돼 다음엔 새 기록만 받음)
    wait = " · 전체 기간은 거래가 많으면 몇 분 넘게 걸립니다" if whole else ""
    title = "전체 기간" if whole else f"지난 {days}일"
    with st.status(f"Hyperliquid에서 {title} 기록을 가져오는 중…{wait}") as status:

        def on_progress(name: str, pages: int, items: int):
            label = SOURCE_LABELS.get(name, name)
            if pages == 0:
                status.update(label=f"{label} 가져오는 중…{wait}")
            else:
                status.update(label=f"{label} 가져오는 중… {pages}번째 요청, {items:,}건{wait}")

        snap = sync_wallet_window(
            HyperliquidClient(),
            get_storage(),
            address,
            days=None if whole else days,
            on_progress=on_progress,
            refresh=refresh,
        )
        if snap.is_complete:
            status.update(label="다 가져왔습니다", state="complete")
        else:
            status.update(label="가져오기 끝 · 일부 빠짐", state="error")
    st.session_state["snapshot"] = snap


# ── 프랍펌 규칙 DB ───────────────────────────────────────

MEASURED_LABELS = {"equity": "자산(안 닫은 손익 포함)", "balance": "잔고(안 닫은 손익 제외)", "unstated": "공식 원문에 없음"}
MAX_LOSS_LABELS = {
    "static": "고정 · 처음 잔고 기준",
    "trailing_intraday": "최고 금액을 따라 올라감(장중)",
    "trailing_eod": "하루 마감 최고 금액을 따라 올라감",
}
DAILY_REF_LABELS = {
    "day_start_balance": "하루 기준 시각의 잔고(안 닫은 손익 제외)",
    "day_start_equity": "하루 기준 시각의 자산(안 닫은 손익 포함)",
    "day_start_higher": "하루 기준 시각의 잔고·자산 중 큰 값",
}
AMOUNT_BASE_LABELS = {"initial_balance": "처음 계좌 크기", "reference": "그 기준값"}
VERIFICATION_LABELS = {"official": "공식 원문 확인", "secondary": "외부 자료만 · 원문 미확인", "custom": "직접 정함"}
ACCOUNT_MODEL_LABELS = {"firm_simulated": "회사 모의 계좌", "firm_live": "회사 실계좌", "own_wallet": "본인 지갑"}
STATUS_LABELS = {"enabled": "사용", "disabled": "사용 안 함"}


def pct(value: Decimal) -> str:
    return f"{value.normalize():f}%"


def size_label(sizes) -> str:
    def one(v):
        return f"${v / 1000:f}K".replace(".0K", "K") if v >= 1000 else f"${v:f}"
    return f"{one(sizes[0])} ~ {one(sizes[-1])} ({len(sizes)}종)" if sizes else "-"


def reset_label(daily) -> str:
    when = datetime.combine(datetime.now(ZoneInfo(daily.reset_timezone)).date(),
                            datetime.strptime(daily.reset_time, "%H:%M").time(), ZoneInfo(daily.reset_timezone))
    return f"{daily.reset_time} {daily.reset_timezone} (한국 {when.astimezone(KST):%H:%M})"


def time_limit_label(p) -> str:
    if p.time_limit_days == "none":
        return "없음"
    return "원문에 없음" if p.time_limit_days is None else f"{p.time_limit_days}일"


def rules_table(db: RuleDB) -> pd.DataFrame:
    rows = []
    for p in db.programs:
        rows.append({
            "회사": p.firm,
            "프로그램": p.program,
            "수익 목표": pct(p.profit_target.pct) if p.profit_target else "-",
            "최대 손실": f"{pct(p.max_loss.pct)} {MAX_LOSS_LABELS[p.max_loss.type].split(' · ')[0]}",
            "일일 손실": pct(p.daily_loss.pct) if p.daily_loss else "없음",
            "하루 기준 시각": reset_label(p.daily_loss) if p.daily_loss else "-",
            "계좌 크기": size_label(p.account_sizes_usd),
            "상태": STATUS_LABELS[p.status],
            "확인 상태": VERIFICATION_LABELS[p.verification],
            "규칙 버전": p.rule_version or "-",
            "시행일": p.effective_date.isoformat() if p.effective_date else "원문에 없음",
            "확인일": p.checked_at.isoformat() if p.checked_at else "-",
        })
    return pd.DataFrame(rows)


def render_program_detail(db: RuleDB, p):
    effective = p.effective_date.isoformat() if p.effective_date else "원문에 없음"
    st.markdown(
        f"**{p.label}** · {STATUS_LABELS[p.status]} · {VERIFICATION_LABELS[p.verification]} · "
        f"규칙 버전 {p.rule_version or '-'} · 시행일 {effective} · 확인일 {p.checked_at}"
    )
    if p.status == "disabled":
        st.warning(f"평가에 쓰지 않는 규칙입니다: {p.disabled_reason}")
    lines = [f"- **평가 계좌**: {ACCOUNT_MODEL_LABELS[p.account_model]}"]
    if p.profit_target:
        lines.append(f"- **수익 목표**: 처음 계좌 크기의 {pct(p.profit_target.pct)} · 재는 기준: {MEASURED_LABELS[p.profit_target.measured_on]}")
    ml = p.max_loss
    lines.append(
        f"- **최대 손실**: {AMOUNT_BASE_LABELS[ml.amount_base]}의 {pct(ml.pct)} · {MAX_LOSS_LABELS[ml.type]} · "
        f"위반 판단: {MEASURED_LABELS[ml.measured_on]}"
    )
    if p.daily_loss:
        d = p.daily_loss
        lines.append(
            f"- **일일 손실**: 기준값 = {DAILY_REF_LABELS[d.reference]}, 허용 손실 = {AMOUNT_BASE_LABELS[d.amount_base]}의 {pct(d.pct)} · "
            f"매일 {reset_label(d)}에 다시 계산 · 위반 판단: {MEASURED_LABELS[d.measured_on]}"
        )
    else:
        lines.append("- **일일 손실**: 없음")
    min_days = "원문에 없음" if p.min_trading_days is None else ("없음" if p.min_trading_days == 0 else f"{p.min_trading_days}일")
    lines.append(f"- **최소 거래일**: {min_days} · **기한**: {time_limit_label(p)}")
    if p.trading_venue:
        lines.append(f"- **거래 장소**: {p.trading_venue}")
    st.markdown("\n".join(lines))

    if p.unchecked_rules:
        st.markdown("**공개 지갑 기록으로 확인할 수 없는 조건** (이런 조건이 있으면 통과했다고 보지 않습니다)")
        st.markdown("\n".join(f"- {r.name}: {r.detail}" for r in p.unchecked_rules))
    if p.discrepancies:
        st.markdown("**자료끼리 다른 곳**")
        st.dataframe(
            pd.DataFrame([{"항목": d.field, "우리가 쓰는 값": d.chosen, "다르게 적힌 값": d.other,
                           "다른 값의 출처": db.sources[d.other_source].name if d.other_source in db.sources else d.other_source,
                           "판단": d.resolution} for d in p.discrepancies]),
            hide_index=True, width="stretch",
        )
    if p.notes:
        st.markdown("**메모**")
        st.markdown("\n".join(f"- {n}" for n in p.notes))
    st.markdown("**근거**")
    st.markdown("\n".join(
        f"- [{db.sources[c.source].name}]({c.url}) · {c.supports}" + (f" · “{c.quote}”" if c.quote else "")
        for c in p.citations
    ))


def render_rules():
    try:
        db = load_rules()
    except RuleError as exc:
        st.error(f"규칙 파일을 읽지 못했습니다: {exc}")
        return
    with st.expander(f"프랍펌 평가 규칙 · DB {db.db_version} · 프로그램 {len(db.programs)}개"):
        st.caption(db.disclaimer)
        st.dataframe(rules_table(db), hide_index=True, width="stretch")
        st.caption(
            "모든 %는 처음 계좌 크기 기준입니다(일일 손실은 표에 적은 기준값 기준). "
            "평가는 각 회사의 모의 계좌에서 하므로, 지갑 기록을 대 본 결과는 '이 지갑이 그 조건이었다면'이라는 가정입니다."
        )
        labels = {p.label: p for p in db.programs}
        choice = st.selectbox("자세히 볼 프로그램", list(labels), key="rule_program")
        render_program_detail(db, labels[choice])

        st.markdown("**출처**")
        st.markdown("\n".join(
            f"- [{s.name}]({s.url}) · {'공식' if s.kind == 'official' else '외부 자료'} · 확인 {s.retrieved_at}"
            + (f" · {s.license} · 출처 표시: {s.attribution}" if s.license else "")
            + (f"  \n  이용조건([원문]({s.terms.url}), 확인 {s.terms.checked_at}{' · ' + s.terms.version if s.terms.version else ''}): "
               f"{s.terms.summary}" if s.terms else "")
            for s in db.sources.values()
        ))
        if db.usage_review:
            st.info(db.usage_review)
        if db.excluded:
            st.markdown("**넣지 않은 것**")
            st.markdown("\n".join(f"- {e}" for e in db.excluded))
        st.markdown("**변경 기록**")
        st.dataframe(pd.DataFrame([{"버전": c.version, "날짜": c.date.isoformat(), "내용": c.summary} for c in db.changes]),
                     hide_index=True, width="stretch")


# ── 프랍펌 규칙 대입 (평가 엔진) ─────────────────────────



def margin_label(m) -> str:
    return "-" if m is None else f"{m:.2f}%p"


VERDICT_COLORS = {
    "TARGET OBSERVED": "#22c55e",
    "BREACH OBSERVED": "#ef4444",
    "IN PROGRESS": "#94a3b8",
    "INCONCLUSIVE": "#f59e0b",
}


def flat_line(fig: go.Figure, x0: int, x1: int, y, name: str, color: str, dash: str):
    fig.add_trace(go.Scatter(
        x=kst_times([x0, x1]), y=[float(y), float(y)], name=name, mode="lines",
        line=dict(color=color, width=1.5, dash=dash), hovertemplate=f"{name} %{{y:$,.2f}}<extra></extra>",
    ))


def path_chart(ev: Evaluation, path: EvalPath) -> go.Figure:
    """판정 과정 그래프: 평가용 곡선 + 목표선·최대 손실선·날짜별 일일 위반선 + 판정 지점. 계산 없음.

    실제 계좌라면 판정 순간 끝나므로 판정 뒤는 그리지 않는다(뒤 곡선이 크게 움직이면 앞부분이 납작해진다).
    """
    fig = go.Figure()
    cut = ev.decided_at_ms
    before = [p for p in path.points if cut is None or p.time_ms <= cut]
    fig.add_trace(go.Scatter(
        x=kst_times([p.time_ms for p in before]), y=[float(p.equity) for p in before],
        name="금액 (평가에 쓴 곡선)", mode="lines+markers", line=dict(color="#5E8BDE", width=2), marker=dict(size=5),
        hovertemplate="%{x|%m-%d %H:%M}<br>%{y:$,.2f}<extra>금액</extra>",
    ))
    x0, x1 = path.start_ms, (cut if cut is not None else path.end_ms)
    target, max_loss, daily = ev.check("profit_target"), ev.check("max_loss"), ev.check("daily_loss")
    if target and target.line is not None:
        flat_line(fig, x0, x1, target.line, "목표선", "#22c55e", "dash")
    if max_loss and max_loss.line is not None:
        flat_line(fig, x0, x1, max_loss.line, "최대 손실선", "#ef4444", "dash")
    if daily and daily.days:
        xs, ys = [], []
        for i, d in enumerate(daily.days):
            end = daily.days[i + 1].reset_ms if i + 1 < len(daily.days) else (cut or x1)
            end = min(end, d.reset_ms + 86_400_000, cut or x1)
            start = max(d.reset_ms, x0)
            if end > start:
                xs += [start, end, None]
                ys += [float(d.floor), float(d.floor), None]
        times = kst_times([x for x in xs if x is not None])
        it = iter(times)
        fig.add_trace(go.Scatter(
            x=[next(it) if x is not None else None for x in xs], y=ys, name="일일 손실선 (날마다)", mode="lines",
            line=dict(color="#f97316", width=1.5, dash="dot"), hovertemplate="일일 손실선 %{y:$,.2f}<extra></extra>",
        ))
    if cut is not None:
        deciding = ev.check(ev.decided_by) if ev.decided_by else None
        y = deciding.event_value if deciding and deciding.event_value is not None else (before[-1].equity if before else None)
        if y is not None:
            fig.add_trace(go.Scatter(
                x=kst_times([cut]), y=[float(y)], name=VERDICT_LABELS[ev.verdict], mode="markers",
                marker=dict(symbol="x", size=13, color=VERDICT_COLORS[ev.verdict], line=dict(width=2)),
                hovertemplate="%{x|%m-%d %H:%M}<br>%{y:$,.2f}<extra>결과</extra>",
            ))
    return style_money_chart(fig, [p.equity for p in before], "결과가 나기까지 (한국시간, 결과 뒤는 안 그림)", 320,
                             legend=dict(orientation="h", y=-0.15, x=0))


def render_evaluation_detail(ev: Evaluation, path: EvalPath | None = None, key: str = "eval", fold: bool = True):
    """판정 하나의 자세한 내용. 곡선과 규칙 표는 펼치고, 날짜별 일일 손실·메모·주의는 접는다.

    같은 판정이 화면에 두 번 나올 수 있어 key로 구분한다. Streamlit은 접기 안에 접기를 둘 수 없어서,
    이미 접기 안에서 부를 때(리플레이)는 fold=False로 그냥 그린다.
    """
    when = f" · {format_ms(ev.decided_at_ms)} (한국시간)" if ev.decided_at_ms else ""
    by = f" · {RULE_LABELS[ev.decided_by]}" if ev.decided_by else ""
    st.markdown(f"**{verdict_text(ev.verdict, ev.estimated)}**{by}{when}")
    if not ev.decided_by and ev.inconclusive_reason:
        st.caption(ev.inconclusive_reason)
    if path is not None and len(path.points) >= 2:
        st.plotly_chart(path_chart(ev, path), width="stretch", key=f"{key}_chart")
    if ev.checks:
        st.dataframe(pd.DataFrame([{
            "규칙": c.label,
            "결과": OUTCOME_LABELS[c.outcome] + (f" · {ESTIMATED}" if c.estimated else ""),
            "선": usd(c.line) if c.line is not None else "날마다 다름",
            "닿은 시각(한국)": format_ms(c.event_ms) if c.event_ms else "-",
            "그때 금액": usd(c.event_value) if c.event_value is not None else "-",
            COL_CLOSEST: margin_label(c.closest_margin_pct),
            "기준": c.basis,
        } for c in ev.checks]), hide_index=True, width="stretch", key=f"{key}_checks")
    if ev.unchecked_rules:
        st.caption("공개 지갑 기록으로 확인할 수 없는 조건: " + ", ".join(ev.unchecked_rules))

    daily = ev.check("daily_loss")
    days = daily.days if daily else ()
    with st.expander("날짜별 일일 손실 · 메모 · 주의할 점") if fold else st.container():
        if days:
            st.markdown("**날짜별 일일 손실** (차이는 처음 금액 대비 %p)")
            st.dataframe(pd.DataFrame([{
                "날짜(하루 기준 시각)": d.day,
                "기준값": usd(d.reference),
                "기준으로 쓴 기록": "처음 금액" if d.reference_ms > d.reset_ms else (
                    "기준 시각" if d.reference_ms == d.reset_ms else f"기준 시각 {d.reference_gap_hours:.1f}시간 전"),
                "손실선": usd(d.floor),
                "그날 최저": usd(d.low) if d.low is not None else "-",
                "기록 수": d.samples,
                "위반": "예" if d.breached else "",
            } for d in days]), hide_index=True, width="stretch", key=f"{key}_days")
        notes = [f"{c.label}: {n}" for c in ev.checks for n in c.notes]
        if notes:
            st.markdown("**메모**")
            st.markdown("\n".join(f"- {n}" for n in notes))
        st.markdown("**주의할 점**")
        st.markdown("\n".join(f"- {c}" for c in ev.caveats))


DEFAULT_ACCOUNT_SIZE = Decimal("100000")


def verdict_cell(ev: Evaluation | None) -> str:
    if ev is None:
        return NO_SIZE
    return verdict_text(ev.verdict, ev.estimated)


def decided_cell(ev: Evaluation | None) -> str:
    if ev is None:
        return "-"
    if ev.decided_by:
        return f"{RULE_LABELS[ev.decided_by]} · {format_ms(ev.decided_at_ms)}"
    return ev.inconclusive_reason or "-"


CUSTOM_TIMEZONES = {"UTC": "UTC", "Asia/Seoul": "한국 (Asia/Seoul)", "America/New_York": "뉴욕 (America/New_York)"}
CUSTOM_DAILY_REFS = ["day_start_equity", "day_start_balance", "day_start_higher"]  # 첫 값이 기본


CUSTOM_FIELDS = {"profit_target.pct": "수익 목표", "max_loss.pct": "최대 손실", "daily_loss.pct": "일일 손실",
                 "min_trading_days": "최소 거래일", "time_limit_days": "기한 일수"}


def custom_error_text(exc: RuleError) -> str:
    """규칙 검사기의 개발자 말투 오류(programs[pioneer-custom].profit_target.pct: …)를 화면 문장으로."""
    m = re.match(r"programs\[[^\]]+\]\.([\w.]+): (.+?)(?:: ([^:]+))?$", str(exc))
    if not m:
        return str(exc)
    field, why, value = CUSTOM_FIELDS.get(m.group(1), m.group(1)), m.group(2), m.group(3)
    why = why.replace("비율은 0보다 크고 100보다 작아야 합니다", "0보다 크고 100보다 작아야 합니다")
    why = why.replace("0 이상의 정수이거나 null이어야 합니다", "0 이상의 정수여야 합니다")
    return f"{field}: {why}" + (f" (넣은 값 {value})" if value else "")


def pct_text(value: float) -> str:
    """number_input의 실수 → 규칙 검사기가 받는 문자열 (예: 10.0 → "10", 6.5 → "6.5")."""
    return f"{Decimal(str(round(value, 2))).normalize():f}"


def render_custom_program() -> Program | None:
    """내 조건으로 평가 (Pioneer Custom, Day 12). 켜고 입력이 맞으면 Program, 아니면 None.

    입력값은 파일에 저장하지 않는다. 화면이 다시 그려질 때마다 지금 입력값으로 새로 만들므로
    조건을 바꾸거나 끄면 이전 결과가 남지 않는다.
    """
    on = st.session_state.get("custom_on", False)
    with st.expander("내 조건으로 보기 (Pioneer Custom)" + (" · 켜짐" if on else ""), expanded=on):
        on = st.toggle("내 조건도 같이 보기", key="custom_on", persist_state="page")
        st.caption(
            "내가 정한 조건으로 이 지갑 기록을 대 보고, 아래 표들에 한 줄 더 넣습니다. "
            "금액은 아직 안 닫은 포지션의 손익까지 넣어 재고, 최대 손실은 처음 금액 기준입니다. "
            "입력값은 저장하지 않습니다. 실제 합격이나 앞으로 합격할 확률을 뜻하지 않습니다."
        )
        if not on:
            return None
        keep = dict(persist_state="page")  # 다른 구역에 다녀와도 입력값이 남게
        # R-4: 칸에 범위를 걸면 화면 도구가 영어 오류를 띄운다 → 범위는 이름에 적고, 검사는 규칙 검사기가 한국어로
        c1, c2, c3 = st.columns(3)
        target = c1.number_input("수익 목표 (%, 0.1~99.9)", value=10.0, step=0.5, format="%.2f", key="custom_target", **keep)
        max_loss = c2.number_input("최대 손실 (%, 0.1~99.9)", value=6.0, step=0.5, format="%.2f", key="custom_max_loss", **keep)
        ml_type = c3.selectbox("최대 손실 방식", list(MAX_LOSS_LABELS), format_func=MAX_LOSS_LABELS.get,
                               key="custom_ml_type", **keep)
        d1, d2, d3 = st.columns(3)
        daily = d1.number_input("일일 손실 (%, 0~99.9, 0 = 없음)", value=3.0, step=0.5, format="%.2f", key="custom_daily", **keep)
        daily_ref = d2.selectbox(
            "일일 기준값", CUSTOM_DAILY_REFS, format_func=DAILY_REF_LABELS.get, key="custom_daily_ref", **keep,
            help=f"잔고나 큰 값을 고르면 실제 잔고 기록이 없어 하루 기준 시각 바로 전 금액으로 대신하므로 늘 '{ESTIMATED}'이 붙습니다.",
        )
        daily_base = d3.selectbox("일일 허용액 기준", ["reference", "initial_balance"],
                                  format_func=AMOUNT_BASE_LABELS.get, key="custom_daily_base", **keep)
        r1, r2, r3, r4 = st.columns(4)
        reset = r1.time_input("하루 기준 시각", time(0, 0), key="custom_reset", step=1800, **keep)
        tz = r2.selectbox("시간대", list(CUSTOM_TIMEZONES), format_func=CUSTOM_TIMEZONES.get, key="custom_tz", **keep)
        min_days = r3.number_input("최소 거래일 (0~365, 0 = 없음)", value=0, step=1, key="custom_min_days", **keep)
        limit = r4.number_input("기한 일수 (0~3650, 0 = 없음)", value=0, step=1, key="custom_limit", **keep)
        st.caption("하루 기준 시각은 일일 손실을 꺼도 날짜를 나누는 데 씁니다('하루 마감 최고 금액' 방식, 최소 거래일).")
        try:
            return custom_program(
                pct_text(target), pct_text(max_loss), pct_text(daily) if daily != 0 else None,
                max_loss_type=ml_type, daily_reference=daily_ref, daily_amount_base=daily_base,
                reset_time=reset.strftime("%H:%M"), reset_timezone=tz,
                min_trading_days=int(min_days), time_limit_days=int(limit),
            )
        except RuleError as exc:
            st.error(f"내 조건을 쓸 수 없습니다. {custom_error_text(exc)}")
            return None




def render_eligibility(snap: RawSnapshot, shown_days: int | None = None):
    """지갑 기록을 프랍펌 규칙에 대입한 결과 (시험판). 계산은 src/eligibility/engine.py·replay.py.

    맨 위 설정(가상 계좌 규모·내 조건)을 두 보기(한 번 시작·리플레이)가 같이 쓴다.
    snap은 늘 최근 30일이다. 화면이 더 긴 기간을 보고 있으면(shown_days) 그 이유를 한 줄로 말한다(v0.3.0).
    """
    st.markdown(f"#### {VIEW_RULES} (시험판)")
    if shown_days and shown_days > snap.days:
        st.caption(
            f"프랍펌 규칙은 최근 {snap.days}일({format_ms(snap.start_ms)[:10]} ~ {format_ms(snap.end_ms)[:10]})로만 대 봅니다. "
            "그보다 앞은 자산 기록이 1~2주에 한 번뿐이라 하루 손실 한도 같은 조건을 확인할 수 없습니다."
        )
    try:
        db = load_rules()
    except RuleError as exc:
        st.error(f"규칙 파일을 읽지 못했습니다: {exc}")
        return
    portfolio = snap.data.get("portfolio")
    if not portfolio:
        st.info("자산 기록이 없어 규칙을 적용할 수 없습니다.")
        return

    sizes = sorted({s for p in db.enabled_programs for s in p.account_sizes_usd})
    size = st.columns(3)[0].selectbox(
        "환산할 계좌 크기", sizes, key="eval_size", format_func=lambda v: f"${v:,.0f}", persist_state="page",
        index=sizes.index(DEFAULT_ACCOUNT_SIZE) if DEFAULT_ACCOUNT_SIZE in sizes else len(sizes) - 1,
    )
    custom = render_custom_program()
    programs = list(db.programs) + ([custom] if custom is not None else [])
    series = build_series(portfolio, "perp")
    common = eval_common(snap)

    st.caption(
        "이 지갑의 지난 기록이 그 프랍펌 조건이었다면 어땠을지 대 본 결과입니다. "
        "실제 합격이나 앞으로 합격할 확률을 뜻하지 않습니다."
    )
    with st.expander("이 결과를 읽는 법"):
        st.markdown(
            f"- **{CURVE_ACTUAL}** = 처음 금액에 그 뒤 손익을 더한 곡선입니다(넣고 뺀 돈은 뺍니다).\n"
            f"- **{CURVE_SCENARIO}** = 이 지갑의 수익률을 고른 크기의 계좌에 그대로 옮긴 곡선입니다. "
            "규칙이 모두 % 기준이라 크기를 바꿔도 결과는 같고 금액만 달라집니다.\n"
            "- 그 회사에서 실제로 평가받은 결과가 아니라 '이 기록이 그 조건이었다면'을 가정한 것입니다.\n"
            f"- 결과는 네 가지입니다: {' · '.join(VERDICT_LABELS.values())}. 어림한 값이 섞이면 '{ESTIMATED}'이 붙습니다.\n"
            f"- **{EVAL_MODES[1]}**은 {snap.days}일 안에서 날마다(프로그램의 하루 기준 시각) 평가를 새로 시작해 본 결과입니다. "
            "'목표 먼저 비율'은 결론이 난 시작 가운데 목표에 먼저 닿은 비율입니다. "
            "시작끼리 기간이 겹치고 지난 기록일 뿐이라 합격률이 아닙니다.\n"
            f"- 규칙 DB {db.db_version}. 회사별 원문과 확인 날짜는 맨 아래 '프랍펌 평가 규칙'에 있습니다."
        )
        if series.points:
            first = path_from_series(series, snap.start_ms, snap.end_ms, **common)
            if first.points:
                st.caption(
                    f"평가 시작 {format_ms(first.start_ms)} (한국시간) · 실제 처음 금액 {usd(first.initial)} · "
                    f"자산 기록 {len(first.points)}개 · 기록 간격 최대 {first.max_gap_ms / 3_600_000:.0f}시간"
                )

    mode = st.segmented_control(
        "보기", EVAL_MODES, default=EVAL_MODES[0], required=True, key="eval_mode", persist_state="page",
        label_visibility="collapsed",
    )
    if mode == EVAL_MODES[1]:
        render_replay(db, series, size, snap, common, programs)
    else:
        render_single_run(db, series, size, snap, common, programs)


def render_single_run(db: RuleDB, series, size: Decimal, snap: RawSnapshot, common: dict, programs: list[Program]):
    """조회 구간 처음부터 평가를 한 번 시작했다면 (Day 9·10). 판정 표 + 프로그램별 자세히 보기."""
    st.markdown("##### 처음부터 한 번 시작했다면")
    actual = path_from_series(series, snap.start_ms, snap.end_ms, **common)
    scenario = path_for_account_size(series, size, snap.start_ms, snap.end_ms, **common)
    actual_report, scenario_report = evaluate_all(db, actual, programs), evaluate_all(db, scenario, programs)
    if actual.uncertain_until(None) or scenario.uncertain_until(None):
        st.warning(
            f"돈을 자주 넣고 뺀 지갑입니다(넣고 뺀 금액 합계 {usd(actual.gross_flow)}). 그 뒤에 나온 결과는 '{ESTIMATED}'입니다. "
            f"'{CURVE_ACTUAL}'은 계좌 크기가 처음과 달라지고, '{CURVE_SCENARIO}'는 돈이 오간 정확한 시각을 몰라서입니다."
        )

    scenario_by_id = {ev.program_id: ev for ev in scenario_report.results}
    size_label_ = f"${size:,.0f}"
    rows = []
    for ev in actual_report.results:
        sc = scenario_by_id.get(ev.program_id)
        rows.append({
            "프로그램": ev.program_label,
            col_scenario(size_label_): verdict_cell(sc),
            "결과가 난 규칙·시각(한국)": decided_cell(sc),
            COL_ACTUAL: verdict_cell(ev),
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    st.caption("목표선·최대 손실선 금액, 결과가 난 시각, 확인할 수 없는 조건은 아래 '자세히 볼 프로그램'에서 볼 수 있습니다.")
    skipped = dict(actual_report.skipped) | dict(scenario_report.skipped)
    if skipped:
        st.caption("뺀 프로그램: " + " · ".join(f"{name} ({why})" for name, why in skipped.items()))

    labels = {ev.program_label: ev.program_id for ev in actual_report.results}
    left, right = st.columns([2, 1])
    choice = left.selectbox("자세히 볼 프로그램", list(labels), key="eval_program", persist_state="page")
    with right:
        view = st.segmented_control(
            "곡선", [CURVE_SCENARIO, CURVE_ACTUAL], default=CURVE_SCENARIO, required=True, key="eval_view", persist_state="page",
        )
    pid = labels[choice]
    if view == CURVE_SCENARIO:
        sc = scenario_by_id.get(pid)
        if sc is None:
            st.info(f"{choice}: " + skipped.get(choice, f"{size_label_} 계좌가 없습니다."))
        else:
            render_evaluation_detail(sc, scenario, key="eval_scenario")
    else:
        render_evaluation_detail(next(ev for ev in actual_report.results if ev.program_id == pid), actual, key="eval_actual")


def days_label(days: float | None) -> str:
    return "-" if days is None else f"{days:.1f}일"


def replay_strip(summary: ReplaySummary) -> go.Figure:
    """시작일별 판정 띠. 칸 하나 = 그날 시작한 평가 하나, 속이 빈 칸 = 추정."""
    fig = go.Figure()
    for verdict, label in VERDICT_LABELS.items():
        runs = [r for r in summary.runs if r.verdict == verdict]
        if not runs:
            continue
        hover = []
        for r in runs:
            ev = r.evaluation
            parts = [label + (f" · {ESTIMATED}" if ev.estimated else "")]
            if ev.decided_by:
                parts.append(f"{RULE_LABELS[ev.decided_by]} · {days_label(r.days_to_decision)} 뒤")
            hover.append("<br>".join(parts))
        color = VERDICT_COLORS[verdict]
        fig.add_trace(go.Scatter(
            x=kst_times([r.start_ms for r in runs]), y=[0] * len(runs), name=label, mode="markers", text=hover,
            marker=dict(symbol=["square-open" if r.evaluation.estimated else "square" for r in runs],
                        size=16, color=color, line=dict(width=2, color=color)),
            hovertemplate="%{x|%m-%d %H:%M} 시작<br>%{text}<extra></extra>",
        ))
    fig.update_layout(
        title=dict(text=f"시작한 날별 결과 (속이 빈 칸 = {ESTIMATED})", font=dict(size=14)),
        height=180, margin=dict(l=0, r=0, t=36, b=0), xaxis=DATE_AXIS,
        paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
        yaxis=dict(visible=False, range=[-1, 1]), legend=dict(orientation="h", y=-0.35, x=0),
    )
    return fig


def render_replay(db: RuleDB, series, size: Decimal, snap: RawSnapshot, common: dict, programs: list[Program]):
    """날마다 새로 시작했다면 (Day 11). 계산은 src/eligibility/replay.py. 시작별 판정 과정은 접는다."""
    st.markdown("##### 날마다 새로 시작했다면")
    summaries, skipped = replay_all(db, series, size, snap.start_ms, snap.end_ms, programs=programs, **common)
    st.caption(
        "날마다(하루 기준 시각) 평가를 새로 시작해 본 결과입니다. 시작끼리 기간이 겹치고, "
        "'목표 먼저 비율'은 지난 기록일 뿐 앞으로 합격할 확률이 아닙니다."
    )
    if not summaries:
        st.info("날마다 새로 시작해 볼 프로그램이 없습니다.")
        return
    rows = []
    for s in summaries:
        share = s.target_share
        rows.append({
            "프로그램": s.program_label,
            "시작": len(s.runs),
            "목표 먼저": s.target_first,
            "위반 먼저": s.breach_first,
            VERDICT_LABELS["IN PROGRESS"]: s.in_progress,
            "판단 불가": s.inconclusive,
            "목표 먼저 비율": f"{share * 100:.0f}% ({s.target_first}/{s.decided})" if share is not None else "-",
            "목표까지 (중앙값)": days_label(s.median_days_to_target),
            "위반까지 (중앙값)": days_label(s.median_days_to_breach),
            ESTIMATED: s.estimated_runs,
        })
    st.dataframe(pd.DataFrame(rows), hide_index=True, width="stretch")
    if skipped:
        st.caption("날마다 새로 시작에서 뺀 프로그램: " + " · ".join(f"{name} ({why})" for name, why in skipped))

    labels = {s.program_label: s for s in summaries}
    summary = labels[st.selectbox("자세히 볼 프로그램 (날마다 새로 시작)", list(labels), key="replay_program", persist_state="page")]
    st.caption("  \n".join(f"· {c}" for c in summary.caveats))
    if not summary.runs:
        return
    st.plotly_chart(replay_strip(summary), width="stretch")
    runs = summary.runs
    with st.expander(f"시작한 날마다 과정 보기 ({len(runs)}번)"):
        pick = st.selectbox(
            "과정을 볼 시작", list(range(len(runs))), key=f"replay_start_{summary.program_id}", persist_state="page",
            format_func=lambda i: f"{format_ms(runs[i].start_ms)} 시작 · {verdict_text(runs[i].verdict, runs[i].evaluation.estimated)}",
        )
        render_evaluation_detail(runs[pick].evaluation, runs[pick].path, key="replay", fold=False)


# ── 화면 ────────────────────────────────────────────────

retention_job()
st.caption(APP_CAPTION)
st.title("Pioneer Trading Lab")
st.write("Hyperliquid 지갑 주소를 넣으면 지난 30일·90일이나 계정 전체 기간의 거래 성과를 보여 주고, 프랍펌 평가 조건이었다면 어땠을지 대 봅니다.")

with st.form("wallet_form"):
    raw_address = st.text_input("Hyperliquid 지갑 주소", placeholder="0x로 시작하는 42자리 주소")
    days = st.segmented_control(
        "기간", list(PERIOD_CHOICES), format_func=PERIOD_CHOICES.get, default=DEFAULT_DAYS, required=True,
        key="lookback_days",
        help="90일은 30일보다 앞 기록까지 받습니다. 전체는 계정을 만든 때부터 받아서, 거래가 많은 지갑은 몇 분 넘게 "
        "걸릴 수 있습니다(한 번 받은 기록은 저장돼서 다음엔 새 기록만 받습니다). 많이 거래하는 지갑은 Hyperliquid가 옛날 "
        "체결을 주지 않을 수 있는데, 전체 기간은 Hyperliquid가 알려 준 전체 거래량과 맞춰 보고 빠졌으면 알려 드립니다. "
        "프랍펌 규칙은 어느 쪽이든 최근 30일로 대 봅니다.",
    )
    refresh = st.checkbox(
        "저장된 기록과 상관없이 고른 기간을 처음부터 다시 받기",
        help="평소에는 이미 받은 부분은 건너뛰고 새 기록만 받습니다. 다시 받아도 저장된 기록은 지워지지 않습니다.",
    )
    submitted = st.form_submit_button("분석하기", type="primary")
st.caption(f"조회한 지갑의 공개 기록은 마지막 조회 뒤 {RETENTION_DAYS}일 동안만 저장해 두고, 그 뒤엔 지웁니다.")

if submitted:
    # 새로 조회하면 앞서 본 지갑 결과부터 지운다. 실패했을 때 옛 결과가 새 결과처럼 남지 않게(Day 17)
    st.session_state.pop("snapshot", None)
    if not raw_address.strip():
        st.warning("지갑 주소를 넣어 주십시오.")
    elif not is_valid_address(raw_address):
        st.error("주소 형식이 맞지 않습니다. 0x 다음에 영문·숫자 40자리가 와야 합니다.")
    else:
        address = normalize_address(raw_address)
        try:
            load_snapshot(address, refresh, days or DEFAULT_DAYS)
        except Exception as exc:  # noqa: BLE001 — 화면에는 내부 내용(경로·스택)을 보이지 않고, 자세한 건 서버 로그에만
            # 서버 로그에도 지갑 전체 주소는 남기지 않는다(오류 문장·스택 속 주소까지 줄여서, v0.3.2)
            logging.getLogger("pioneer-lab").error(
                "분석 중 예상하지 못한 오류(지갑 %s)\n%s",
                mask_address(address), mask_addresses("".join(traceback.format_exception(exc))),
            )
            st.session_state.pop("snapshot", None)
            st.error("분석하다가 예상하지 못한 오류가 났습니다. 잠시 뒤 다시 해 보시고, 계속되면 개발자에게 알려 주십시오.")

snapshot = st.session_state.get("snapshot")

st.divider()
if snapshot is not None:
    render_snapshot(snapshot)
else:
    col_does, col_doesnt = st.columns(2)
    with col_does:
        st.subheader("하는 일")
        st.markdown(
            "- 지갑의 체결·펀딩비·입출금 기록을 공개 API로 가져오기\n"
            "- 닫은 거래 손익·수수료·손익 흐름 계산\n"
            "- 프랍펌 평가 조건이었다면 어땠을지 지난 기록에 대 보기"
        )
    with col_doesnt:
        st.subheader("하지 않는 일")
        st.markdown(
            "- 지갑 연결, 서명, 개인키 입력\n"
            "- 주문·실거래·결제\n"
            "- 기록이 모자란데 통과·탈락 단정"
        )

render_rules()

with st.expander("개발용 정보"):
    env = pd.DataFrame(
        {
            "항목": ["Python", "Streamlit", "Pandas", "Plotly", "Requests"],
            "버전": [
                platform.python_version(),
                version("streamlit"),
                version("pandas"),
                version("plotly"),
                version("requests"),
            ],
        }
    )
    st.dataframe(env, hide_index=True, width="content")
    db_stats = get_storage().stats()
    st.caption(f"저장소 {get_storage().path} · 지갑 {db_stats['wallets']}개 · 기록 {db_stats['records']:,}건 · "
               f"보관 마지막 조회 뒤 {RETENTION_DAYS}일")
