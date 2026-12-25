"""任务 30：HIS 查询接口适配器 + 失败语义（404 / 401 / 超时 / 429 / 部分成功）。"""

from __future__ import annotations

import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from adapter_fixtures import STUB_TOKEN, canonical_stays, start_his_stub  # noqa: E402
from fee_audit.adapters.base import AdapterError, build_conclusion_guard  # noqa: E402
from fee_audit.adapters.his_api import fetch_batch, fetch_stay  # noqa: E402


@pytest.fixture()
def stub():
    stays = canonical_stays()
    state, server, url = start_his_stub(stays)
    yield state, url, stays
    server.shutdown()


def test_凭据只从环境变量读(stub, monkeypatch):
    _state, url, _stays = stub
    monkeypatch.delenv("CF_HIS_BASE_URL", raising=False)
    monkeypatch.delenv("CF_HIS_TOKEN", raising=False)
    with pytest.raises(AdapterError) as exc_info:
        fetch_stay("S2026-9001")
    assert exc_info.value.code == "MISSING_CREDENTIAL" and "CF_HIS_BASE_URL" in str(exc_info.value)
    with pytest.raises(AdapterError) as exc_info:
        fetch_stay("S2026-9001", base_url=url)
    assert exc_info.value.code == "MISSING_CREDENTIAL" and "CF_HIS_TOKEN" in str(exc_info.value)
    # 环境变量提供凭据即可取到（Bearer 正确）
    monkeypatch.setenv("CF_HIS_BASE_URL", url)
    monkeypatch.setenv("CF_HIS_TOKEN", STUB_TOKEN)
    payload, attempts = fetch_stay("S2026-9001")
    assert payload["stay_no"] == "S2026-9001" and attempts == 1
    assert _state.auth_seen[-1] == f"Bearer {STUB_TOKEN}"


def test_404住院号不存在不重试(stub):
    state, url, _stays = stub
    state.plan["S-NOPE"] = [404]
    with pytest.raises(AdapterError) as exc_info:
        fetch_stay("S-NOPE", base_url=url, token=STUB_TOKEN, sleep=lambda s: None)
    assert exc_info.value.code == "NOT_FOUND"
    assert state.calls["S-NOPE"] == 1  # 不重试


def test_401凭据失效不重试(stub):
    state, url, _stays = stub
    state.plan["S2026-9001"] = [401]
    with pytest.raises(AdapterError) as exc_info:
        fetch_stay("S2026-9001", base_url=url, token=STUB_TOKEN, backoff=0.01, sleep=lambda s: None)
    assert exc_info.value.code == "UNAUTHORIZED"
    assert "不重试" in str(exc_info.value)
    assert state.calls["S2026-9001"] == 1


def test_超时走退避重试且有上限(stub):
    state, url, _stays = stub
    slept: list[float] = []
    state.plan["S2026-9001"] = ["sleep:0.4", "ok"]
    payload, attempts = fetch_stay("S2026-9001", base_url=url, token=STUB_TOKEN, timeout=0.1,
                                   max_attempts=3, backoff=0.02, sleep=slept.append)
    assert payload["stay_no"] == "S2026-9001" and attempts == 2
    assert slept == [pytest.approx(0.02)]
    # 持续超时 → 达上限后抛 TIMEOUT，重试次数有上限
    state.plan["S2026-9002"] = ["sleep:0.4"]
    state.calls["S2026-9002"] = 0
    slept2: list[float] = []
    with pytest.raises(AdapterError) as exc_info:
        fetch_stay("S2026-9002", base_url=url, token=STUB_TOKEN, timeout=0.1,
                   max_attempts=3, backoff=0.02, sleep=slept2.append)
    assert exc_info.value.code == "TIMEOUT"
    assert state.calls["S2026-9002"] == 3
    assert slept2 == [pytest.approx(0.02), pytest.approx(0.04)]


def test_429限流退避重试至上限(stub):
    state, url, _stays = stub
    slept: list[float] = []
    state.plan["S2026-9001"] = ["rate_limit", "ok"]
    payload, attempts = fetch_stay("S2026-9001", base_url=url, token=STUB_TOKEN, max_attempts=3,
                                   backoff=0.02, sleep=slept.append)
    assert payload["stay_no"] == "S2026-9001" and attempts == 2
    assert len(slept) == 1
    state.plan["S2026-9002"] = ["rate_limit"]
    state.calls["S2026-9002"] = 0
    with pytest.raises(AdapterError) as exc_info:
        fetch_stay("S2026-9002", base_url=url, token=STUB_TOKEN, max_attempts=3, backoff=0.01,
                   sleep=lambda s: None)
    assert exc_info.value.code == "RATE_LIMITED"
    assert state.calls["S2026-9002"] == 3


def test_部分成功判partial_source不出全批结论(stub):
    state, url, _stays = stub
    result = fetch_batch(["S2026-9001", "S2026-9002", "S-MISSING"], base_url=url, token=STUB_TOKEN,
                         backoff=0.01, sleep=lambda s: None)
    assert result.status == "partial_source" and not result.ok
    assert result.records == []  # 不按取到的那部分出全批结论
    assert result.loaded == ["S2026-9001", "S2026-9002"]
    assert result.missing == ["S-MISSING"]
    assert result.error_code == "NOT_FOUND"
    assert "部分成功" in (result.error_message or "") and "S-MISSING" in result.error_message
    assert result.details["errors"]["S-MISSING"]["code"] == "NOT_FOUND"
    assert result.details["parsed_records"] == 2
    guard = build_conclusion_guard(result)
    assert guard["allow"] is False and guard["conclusion"] is None
    assert guard["loaded"] == ["S2026-9001", "S2026-9002"] and guard["missing"] == ["S-MISSING"]
    # 全部失败 → failed
    failed = fetch_batch(["S-X1", "S-X2"], base_url=url, token=STUB_TOKEN, sleep=lambda s: None)
    assert failed.status == "failed" and failed.records == []
    assert failed.loaded == [] and failed.missing == ["S-X1", "S-X2"]


def test_全部取到按api序号作依据行且与样例一致(stub):
    _state, url, stays = stub
    result = fetch_batch([s.stay_no for s in stays], base_url=url, token=STUB_TOKEN)
    assert result.ok and result.status == "ok"
    assert [r.stay_no for r in result.records] == ["S2026-9001", "S2026-9002"]
    first = result.records[0]
    assert first.stay_row_ref == "api:S2026-9001#0"
    assert [i.row_ref for i in first.fee_items] == [
        "api:S2026-9001#1", "api:S2026-9001#2", "api:S2026-9001#3", "api:S2026-9001#4"]
    assert first.transfers == [] and result.records[1].transfers[0].dept_to == "0105"
    assert all(i.daily_flag == (i.item_code != "JC0020") for i in first.fee_items)
    assert first.field_sources["in_at"] == "settlement_list"
