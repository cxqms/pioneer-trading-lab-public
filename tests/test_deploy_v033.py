"""v0.3.3 배포 묶음: 서버(Docker + Cloudflare Tunnel·Access)에 올릴 준비.

- 조회 시각은 UTC 날짜 단위로만 적는다(접속 기록과 시각을 맞춰 이메일과 지갑을 잇기 어렵게). 14일 약속은 그대로.
- 보관 작업은 화면과 상관없이 따로 돈다(scripts/purge_expired.py). 지울 게 없어도 한 줄 남기고, 주소는 남기지 않는다.
- Docker·compose: 서버 밖으로 포트를 열지 않고, 저장소는 서버 디스크(/data), 사용 통계·오류 내용 표시를 끈다.
주소는 전부 가상의 값이다.
"""

import logging
import re
import sqlite3
from pathlib import Path

from scripts import purge_expired
from src.database import retention
from src.database.storage import Storage
from src.hyperliquid import collector as collector_module
from src.hyperliquid.client import mask_address
from tests.conftest import FIXTURE_NOW_MS

ROOT = Path(__file__).resolve().parent.parent
DAY = 86_400_000
HOUR = 3_600_000
NOW = FIXTURE_NOW_MS  # UTC 자정
A, B = ("0x" + h * 10 for h in ("a1b2", "c3d4"))


def put_wallet(store: Storage, address: str, viewed_ms: int):
    store.touch_wallet(address, viewed_ms)
    store.save_records(address, "userFillsByTime", [{"time": viewed_ms, "tid": 1, "coin": "ETH"}], viewed_ms)
    store.add_coverage(address, "userFillsByTime", viewed_ms - DAY, viewed_ms, viewed_ms)
    store.save_state(address, "clearinghouseState", {"v": 1}, viewed_ms)


# ── 조회 시각은 날짜 단위 ─────────────────────────────────────


def test_fixture_now_is_utc_midnight():
    assert NOW % DAY == 0


def test_view_time_is_kept_only_to_the_utc_day(tmp_path):
    store = Storage(tmp_path / "lab.db")
    store.touch_wallet(A, NOW + 5 * HOUR + 123)
    assert store.last_viewed(A) == NOW
    store.touch_wallet(A, NOW + 23 * HOUR)  # 같은 날 다시 봐도 같은 값
    assert store.last_viewed(A) == NOW
    store.touch_wallet(A, NOW + DAY + HOUR)
    assert store.last_viewed(A) == NOW + DAY


def test_day_rounding_never_keeps_records_longer_than_14_days(tmp_path):
    """날짜로 내려 적으면 지우는 시점이 최대 하루 앞당겨질 뿐, 14일보다 오래 남지 않는다."""
    store = Storage(tmp_path / "lab.db")
    put_wallet(store, A, NOW + 23 * HOUR)  # 그날 밤 11시에 조회 → 그날 0시로 적힘
    assert store.purge_expired(NOW + 14 * DAY, retention.RETENTION_MS).wallets == 0
    assert store.purge_expired(NOW + 14 * DAY + 1, retention.RETENTION_MS).wallets == 1  # 실제 조회 뒤 13일 1시간


def test_view_times_written_before_v033_are_left_as_they_were(tmp_path):
    """예전(v0.3.2)에 분 단위로 적힌 값은 그대로 두고, 다음 조회부터 날짜 단위가 된다."""
    path = tmp_path / "lab.db"
    Storage(path).close()
    conn = sqlite3.connect(path)
    conn.execute("INSERT INTO wallets VALUES (?, ?)", (A, NOW + 7 * HOUR))
    conn.commit()
    conn.close()
    store = Storage(path)
    assert store.last_viewed(A) == NOW + 7 * HOUR
    store.touch_wallet(A, NOW + DAY + 2 * HOUR)
    assert store.last_viewed(A) == NOW + DAY


# ── 보관 작업 스크립트 ─────────────────────────────────────────


def use_db(monkeypatch, path):
    monkeypatch.setenv("PIONEER_DB_PATH", str(path))
    monkeypatch.setattr(collector_module, "_now_ms", lambda: NOW)


def test_purge_script_once_deletes_expired_wallets_and_logs_counts_only(tmp_path, monkeypatch, caplog):
    db = tmp_path / "lab.db"
    store = Storage(db)
    put_wallet(store, A, NOW - 15 * DAY)
    put_wallet(store, B, NOW - DAY)
    use_db(monkeypatch, db)
    caplog.set_level(logging.INFO)

    assert purge_expired.main([]) == 0

    assert store.last_viewed(A) is None and store.stats() == {"wallets": 1, "records": 1}
    assert store.last_viewed(B) == NOW - DAY
    assert "지갑 1개" in caplog.text
    for address in (A, B):
        assert address not in caplog.text and mask_address(address) not in caplog.text


def test_purge_script_leaves_a_line_even_when_nothing_is_deleted(tmp_path, monkeypatch, caplog):
    """날마다 돌았는지 로그로 알 수 있게(배포 확인 D-7)."""
    db = tmp_path / "lab.db"
    put_wallet(Storage(db), B, NOW - DAY)
    use_db(monkeypatch, db)
    caplog.set_level(logging.INFO)
    assert purge_expired.main([]) == 0
    assert "지울 지갑이 없습니다" in caplog.text


def test_purge_script_loop_runs_at_start_and_then_every_day(tmp_path, monkeypatch):
    use_db(monkeypatch, tmp_path / "lab.db")
    runs, waits = [], []
    real = retention.purge_once
    monkeypatch.setattr(retention, "purge_once", lambda now, path=None: runs.append(now) or real(now, path))
    answers = iter([False, False, True])  # 하루 기다림 두 번 뒤 멈춤 신호

    def wait(seconds):
        waits.append(seconds)
        return next(answers)

    assert purge_expired.main(["--loop"], wait=wait) == 0
    assert len(runs) == 3  # 켜질 때 1 + 하루마다 2
    assert waits == [24 * 3600] * 3


def test_purge_script_once_reports_failure(tmp_path, monkeypatch, caplog):
    use_db(monkeypatch, tmp_path / "lab.db")

    def broken(now, path=None):
        raise sqlite3.OperationalError(f"disk I/O error near {A}")

    monkeypatch.setattr(retention, "purge_once", broken)
    assert purge_expired.main([]) == 1
    assert "disk I/O error" in caplog.text and A not in caplog.text


def test_purge_script_refuses_unknown_arguments(capsys):
    try:
        purge_expired.main(["--loop", "0x" + "ab" * 20])
    except SystemExit as exc:
        assert exc.code == 2
    else:
        raise AssertionError("알 수 없는 값을 받아들였습니다")
    assert "ab" * 20 not in capsys.readouterr().err


# ── Docker·compose ───────────────────────────────────────────


def compose() -> str:
    return (ROOT / "docker-compose.yml").read_text(encoding="utf-8")


def service_block(name: str) -> str:
    text = compose()
    match = re.search(rf"^  {name}:\n(.*?)(?=^  \S|^\S|\Z)", text, re.S | re.M)
    assert match, f"compose에 {name} 서비스가 없습니다"
    return match.group(1)


def test_compose_opens_no_port_to_the_outside():
    text = compose()
    assert not re.search(r"^\s*ports\s*:", text, re.M)
    assert "network_mode: host" not in text


def test_compose_has_app_retention_and_tunnel_services():
    app, keeper, tunnel = service_block("app"), service_block("retention"), service_block("cloudflared")
    for block in (app, keeper):
        assert "PIONEER_DB_PATH: /data/pioneer.db" in block
        assert re.search(r"- data:/data\b", block)
    assert "scripts.purge_expired" in keeper and "--loop" in keeper
    assert re.search(r"healthcheck:[^\n]*\n\s*disable: true", keeper)  # 이미지의 웹 상태 확인은 보관 작업엔 안 맞음(늘 '나쁨'이 됨)
    assert re.search(r"image: cloudflare/cloudflared:\d{4}\.\d+\.\d+\s", tunnel)  # 버전 고정(latest 아님)
    assert "TUNNEL_TOKEN: ${TUNNEL_TOKEN" in tunnel  # 토큰은 .env에서, 파일에 적지 않음
    assert "--no-autoupdate" in tunnel
    for block in (app, keeper, tunnel):
        assert "restart: unless-stopped" in block
        assert "*logging" in block


def test_compose_turns_off_usage_stats_and_error_details():
    app = service_block("app")
    assert 'STREAMLIT_BROWSER_GATHER_USAGE_STATS: "false"' in app
    assert 'STREAMLIT_CLIENT_SHOW_ERROR_DETAILS: "none"' in app  # 기본값 full은 스택 전체를 브라우저에 보여 줌
    assert 'STREAMLIT_SERVER_HEADLESS: "true"' in app
    assert re.search(r"max-size: \"?10m", compose()) and re.search(r"max-file: \"?3", compose())


def test_error_details_value_is_one_streamlit_knows():
    from streamlit import config

    text = config._config_options_template["client.showErrorDetails"].description
    assert '"none"' in text


def test_local_config_still_turns_off_usage_stats():
    assert re.search(r"^gatherUsageStats\s*=\s*false", (ROOT / ".streamlit" / "config.toml").read_text(), re.M)


def test_dockerfile_pins_python_312_and_runs_as_a_normal_user():
    text = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert re.search(r"^FROM python:3\.12-slim", text, re.M)
    users = re.findall(r"^USER (\S+)", text, re.M)
    assert users and users[-1] not in ("root", "0")
    assert "PIONEER_DB_PATH=/data/pioneer.db" in text
    assert "requirements.txt" in text
    for needed in ("app.py", "src", "scripts", "config", ".streamlit"):
        assert re.search(rf"^COPY {re.escape(needed)}\b", text, re.M), needed
    assert not re.search(r"^COPY \. ", text, re.M)  # 폴더 전체를 넣지 않음(data·.env가 섞이지 않게)


def test_dockerignore_and_gitignore_keep_secrets_and_wallet_data_out():
    ignored = (ROOT / ".dockerignore").read_text(encoding="utf-8").split()
    for item in ("data", ".env", ".venv", ".git", "tests"):
        assert item in ignored, item
    assert re.search(r"^\.env$", (ROOT / ".gitignore").read_text(), re.M)
