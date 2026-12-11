"""QA 스크립트(scripts/verify_wallets.py)가 가짜 데이터에서 제대로 도는지. 네트워크는 쓰지 않는다."""

import scripts.verify_wallets as vw
from src.database.storage import Storage
from src.hyperliquid.client import HyperliquidClient
from tests.conftest import FAKE_ADDRESS, FIXTURE_NOW_MS, FakeResponse, FakeSession


def run(tmp_path, session):
    vw.EVIDENCE_DIR = tmp_path
    return vw.check_wallet(HyperliquidClient(session=session), Storage(":memory:"), "W01", "가상", FAKE_ADDRESS, FIXTURE_NOW_MS)


def test_consistent_fake_wallet_passes_every_check(tmp_path, block_network):
    r = run(tmp_path, FakeSession())
    assert vw.verdict(r) == "통과", [c for c in r["checks"] if c["ok"] is not True]
    names = {c["name"] for c in r["checks"]}
    assert {"다시 받기(중복 수집)", "독립 재계산: 순실현손익", "공식 30일 거래량", "입출금 대조", "낙폭(total)"} <= names
    assert (tmp_path / "W01.json").exists() and len(r["digest"]) == 16
    assert r["evidence"]["deposits"] == 1 and r["evidence"]["perp_fills"] == 2


def test_hidden_volume_gap_is_reported_as_flagged_limit(tmp_path, block_network):
    responses = FakeSession().responses
    responses["portfolio"] = [["perpMonth", {"accountValueHistory": [], "pnlHistory": [], "vlm": "999999"}]]
    r = run(tmp_path, FakeSession(responses))
    volume = next(c for c in r["checks"] if c["name"] == "공식 30일 거래량")
    assert volume["ok"] is None and "일부 빠짐" in volume["actual"]  # 앱이 불완전으로 표시 → 한계
    assert vw.verdict(r) == "한계 표시"


def test_report_uses_na_and_masks_addresses(tmp_path, block_network):
    r = run(tmp_path, FakeSession())
    out = tmp_path / "day7.md"
    vw.write_report([r], out)
    text = out.read_text(encoding="utf-8")
    assert FAKE_ADDRESS not in text and "0xab12...ab12" in text
    assert "| N/A /" in text  # Perp 자산 이력이 없는 가상 지갑 → 낙폭 N/A (0 아님)


def test_refetch_after_a_stopped_first_collection_is_a_flagged_limit_not_a_defect():
    # Day 14 QA: 빈 저장소에서 체결이 아주 많은 지갑은 첫 수집이 상한에서 멈추고, 다시 받을 때 빠진 부분을 이어받는다
    class Snap:
        def __init__(self, complete):
            self.is_complete = complete

    before, more = {"userFillsByTime": 80_000, "userFunding": 300}, {"userFillsByTime": 103_000, "userFunding": 300}
    assert vw.refetch_check(Snap(False), 23_000, before, more)[2:] == (None, None)  # 한계(표시됨)
    assert vw.refetch_check(Snap(False), 0, before, {"userFillsByTime": 70_000, "userFunding": 300})[2:] == (False, "P1")
    assert vw.refetch_check(Snap(True), 5, before, more)[2:] == (False, "P1")  # 다 받았는데 새 기록 → 결함
    assert vw.refetch_check(Snap(True), 0, before, dict(before))[2:] == (True, None)


# ── v0.3.1 전체 기간 ───────────────────────────────────

DAY = 86_400_000


def old_account(perp_all_vlm="3000"):
    """가상 응답의 30일 기록 앞에 100일 전 시작(금액 0) 전체 기간 기록을 붙인 '오래된 계정'."""
    responses = FakeSession().responses
    periods = dict(responses["portfolio"])
    month = periods["allTime"]
    periods["allTime"] = {
        "accountValueHistory": [[FIXTURE_NOW_MS - 100 * DAY, "0.0"]] + month["accountValueHistory"],
        "pnlHistory": [[FIXTURE_NOW_MS - 100 * DAY, "0.0"]] + month["pnlHistory"],
        "vlm": month["vlm"],
    }
    periods["perpAllTime"] = dict(periods["perpAllTime"], vlm=perp_all_vlm)
    responses["portfolio"] = [[k, v] for k, v in periods.items()]
    return FakeSession(responses)


def test_days_option_accepts_all():
    assert vw.parse_days("all") is None and vw.parse_days("90") == 90


def test_all_time_wallet_is_checked_against_the_official_all_time_volume(tmp_path, block_network, monkeypatch):
    monkeypatch.setattr(vw, "LOOKBACK_DAYS", None)
    r = run(tmp_path, old_account())
    checks = {c["name"]: c for c in r["checks"]}
    assert checks["공식 전체 기간 거래량"]["ok"] is True
    assert checks["입출금 대조"]["ok"] is True  # 금액 0인 첫 자산 기록 앞 입금까지 센다
    assert r["start_ms"] == FIXTURE_NOW_MS - 100 * DAY
    assert not vw.verdict(r).startswith("결함"), [c for c in r["checks"] if c["ok"] is False]
    out = tmp_path / "v031.md"
    vw.write_report([r], out)
    text = out.read_text(encoding="utf-8")
    assert "계정 첫 기록부터" in text and "전체 순실현" in text and FAKE_ADDRESS not in text


def test_short_all_time_volume_is_a_flagged_limit(tmp_path, block_network, monkeypatch):
    monkeypatch.setattr(vw, "LOOKBACK_DAYS", None)
    r = run(tmp_path, old_account("12000"))
    checks = {c["name"]: c for c in r["checks"]}
    assert checks["공식 전체 기간 거래량"]["ok"] is None and "일부 빠짐" in checks["공식 전체 기간 거래량"]["actual"]
    assert checks["앞 구간 기록"]["ok"] is None and "앞 체결을 주지 않았습니다" in checks["앞 구간 기록"]["actual"]
    assert vw.verdict(r) == "한계 표시"


def test_young_account_all_time_is_reported_as_the_thirty_day_view(tmp_path, block_network, monkeypatch):
    monkeypatch.setattr(vw, "LOOKBACK_DAYS", None)
    r = run(tmp_path, FakeSession())  # 가상 응답의 전체 기간 기록은 30일 안에서 시작
    checks = {c["name"]: c for c in r["checks"]}
    assert "최근 30일과 같음" in checks["전체 기간"]["actual"] and checks["전체 기간"]["ok"] is True


def test_all_time_flow_mismatch_is_a_flagged_limit_because_the_screen_always_warns(tmp_path, block_network, monkeypatch):
    # 전체 기간 화면은 차이가 있으면 늘 '차이가 있습니다 … 이유는 확인하지 못했습니다' 경고를 띄운다(v0.3.1)
    monkeypatch.setattr(vw, "LOOKBACK_DAYS", None)
    session = old_account()
    session.responses["userNonFundingLedgerUpdates"] = [dict(e, delta=dict(e["delta"], usdc="9000.0"))
                                                        for e in session.responses["userNonFundingLedgerUpdates"]]
    r = run(tmp_path, session)
    flow = next(c for c in r["checks"] if c["name"] == "입출금 대조")
    assert flow["ok"] is None and "확인하지 못했습니다" in flow["actual"]
