"""테스트 공용 도구: 진짜 네트워크 대신 가짜 응답을 돌려주는 세션."""

import json
from pathlib import Path

import pytest
import requests

from src.database import storage as storage_module
from src.hyperliquid import client as client_module
from src.hyperliquid import collector as collector_module
from src.hyperliquid.ratelimit import WeightRateLimiter

FIXTURES = Path(__file__).resolve().parent / "fixtures"
FAKE_ADDRESS = "0x" + "ab12" * 10  # 가상 주소 (42자)
FIXTURE_NOW_MS = 1764547200000  # 가상 데이터 기준 "지금" (2025-12-01 09:00 KST)


def load_fake_responses() -> dict:
    data = json.loads((FIXTURES / "fake_api_responses.json").read_text(encoding="utf-8"))
    data.pop("_note", None)
    return data


class FakeResponse:
    def __init__(self, status_code=200, body=None, text=None, headers=None):
        self.status_code = status_code
        self._body = body
        self.text = text if text is not None else json.dumps(body)
        self.headers = headers or {}

    def json(self, **kwargs):
        return json.loads(self.text, **kwargs)


class FakeSession:
    """payload의 type에 맞는 가짜 응답을 돌려주고, 받은 요청을 기록한다."""

    def __init__(self, responses=None, overrides=None):
        self.responses = responses if responses is not None else load_fake_responses()
        self.overrides = overrides or {}
        self.calls = []

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls.append(json)
        kind = json["type"]
        if kind in self.overrides:
            override = self.overrides[kind]
            if isinstance(override, list):  # 차례대로 하나씩, 마지막 것은 계속
                override = override.pop(0) if len(override) > 1 else override[0]
            if isinstance(override, Exception):
                raise override
            return override
        return FakeResponse(200, self.responses[kind])


@pytest.fixture(autouse=True)
def no_real_waiting(monkeypatch):
    """테스트가 실제로 잠들지 않게 하고, 공용 요청 제한기를 테스트마다 새로 만든다."""
    slept = []
    monkeypatch.setattr(client_module, "_default_sleep", slept.append)
    monkeypatch.setattr(client_module, "_SHARED_LIMITER", WeightRateLimiter(budget_per_minute=10**9))
    return slept


@pytest.fixture
def fake_session():
    return FakeSession()


@pytest.fixture
def block_network(monkeypatch, tmp_path):
    """앱 테스트에서 진짜 Hyperliquid로 요청이 나가지 않게 막고 가짜 응답으로 바꾼다.

    저장소는 실제 data/pioneer.db 대신 테스트마다 새 임시 파일을 쓰고,
    "지금"은 가상 데이터 날짜에 맞춘다.
    """
    fake = FakeSession()
    monkeypatch.delenv("PIONEER_DB_PATH", raising=False)
    monkeypatch.setattr(storage_module, "DEFAULT_DB_PATH", tmp_path / "test.db")
    monkeypatch.setattr(collector_module, "_now_ms", lambda: FIXTURE_NOW_MS)

    def fake_post(self, url, json=None, timeout=None, headers=None, **kwargs):
        return fake.post(url, json=json, timeout=timeout, headers=headers)

    monkeypatch.setattr(requests.Session, "post", fake_post)
    return fake
