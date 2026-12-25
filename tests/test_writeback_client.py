"""任务 36：HIS 写回客户端（Bearer + Idempotency-Key + §2.3 字段规范 + 重试语义）。"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROUND_ROOT = os.path.dirname(PROJECT_ROOT)
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.writeback.his_client import (  # noqa: E402
    BODY_FIELDS,
    PAYLOAD_SCHEMA,
    TICKETS_PATH,
    WritebackError,
    build_ticket_payload,
    payload_schema_errors,
    post_ticket,
    resolve_credentials,
    send_ticket,
    validate_payload,
)

TEST_TOKEN = "stub-token-for-test"


def _verdict(**overrides):
    record = {
        "stay_no": "S2026-0001",
        "item_code": "ZL0010",
        "item_name": "床位费",
        "dept_code": "0103",
        "verdict": "违规",
        "rule_id": "R1",
        "basis_ref": "负面清单 §3.3 / 条例第38条第3项",
        "billed_days": 12,
        "billable_days": 9,
        "diff_days": 3,
        "row_ref": ["view:v_inpatient_daily_fee" + "#" + "118", "view:v_stay_days#42"],
        "catalog_version": "2026-12-01",
        "reject_reason": None,
    }
    record.update(overrides)
    return record


class _PostStub:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.plan: list[tuple[int, str]] = []
        self.lock = threading.Lock()

    def next_response(self) -> tuple[int, str]:
        with self.lock:
            if not self.plan:
                return 201, json.dumps({"ticket_no": "T-DEFAULT"})
            return self.plan.pop(0)


def _start_stub(state: _PostStub):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(length).decode("utf-8") if length else ""
            try:
                parsed = json.loads(raw) if raw else None
            except ValueError:
                parsed = raw
            state.requests.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "json": parsed,
            })
            status, body = state.next_response()
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *args):  # noqa: D401
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    url = f"http://127.0.0.1:{server.server_address[1]}"
    return state, server, url


@pytest.fixture()
def stub():
    state, server, url = _start_stub(_PostStub())
    try:
        yield state, url
    finally:
        server.shutdown()
        server.server_close()


def _spec_fields() -> list[str]:
    spec_path = os.path.join(ROUND_ROOT, "spec.md")
    text = open(spec_path, encoding="utf-8").read()
    match = re.search(r"### 2\.3.*?```json\s*(\{.*?\})\s*```", text, re.S)
    assert match, "spec.md §2.3 缺少 JSON 报文示例"
    example = json.loads(match.group(1))
    return list(example.keys())


def test_请求体字段名与spec2_3完全一致():
    spec_fields = _spec_fields()
    assert spec_fields == list(BODY_FIELDS)
    assert spec_fields == list(PAYLOAD_SCHEMA.keys())

    payload = build_ticket_payload(
        _verdict(), audit_batch="batch_20260315", confirmed_by="E1001",
        confirmed_at="2026-12-15T09:05:00Z", explanation="核对依据行无误",
    )
    assert list(payload.keys()) == spec_fields
    assert payload["stay_no"] == "S2026-0001" and payload["item_code"] == "ZL0010"
    assert payload["audit_batch"] == "batch_20260315"
    assert payload["billed_days"] == 12 and payload["billable_days"] == 9 and payload["diff_days"] == 3
    assert payload["rule_id"] == "R1" and payload["catalog_version"] == "2026-12-01"
    assert payload["row_ref"] == ["view:v_inpatient_daily_fee" + "#" + "118", "view:v_stay_days#42"]
    assert payload["confirmed_by"] == "E1001" and payload["confirmed_at"] == "2026-12-15T09:05:00Z"
    assert payload["explanation"] == "核对依据行无误"
    assert validate_payload(payload) is None
    assert payload_schema_errors(payload) == []

    # 少字段 / 多字段 / 类型不符都拒发（INVALID_PAYLOAD），不静默丢字段
    missing = dict(payload)
    missing.pop("basis_ref")
    assert any("basis_ref" in e for e in payload_schema_errors(missing))
    with pytest.raises(WritebackError) as exc_info:
        validate_payload(missing)
    assert exc_info.value.code == "INVALID_PAYLOAD"
    extra = dict(payload, total_amount=100)
    assert any("total_amount" in e for e in payload_schema_errors(extra))
    bad_days = dict(payload, billed_days="12")
    assert any("billed_days" in e for e in payload_schema_errors(bad_days))
    empty_refs = dict(payload, row_ref=[])
    assert any("row_ref" in e for e in payload_schema_errors(empty_refs))
    with pytest.raises(WritebackError) as exc_info:
        build_ticket_payload(_verdict(basis_ref=None), audit_batch="batch_20260315",
                             confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z")
    assert exc_info.value.code == "INVALID_PAYLOAD" and "basis_ref" in str(exc_info.value)


def test_Bearer与幂等键头与spec报文实际发出(stub, monkeypatch):
    state, url = stub
    monkeypatch.setenv("CF_HIS_BASE_URL", url)
    monkeypatch.setenv("CF_HIS_TOKEN", TEST_TOKEN)
    state.plan.append((201, json.dumps({"ticket_no": "T-2026-0001", "status": "accepted"})))

    result = send_ticket(
        _verdict(), audit_batch="batch_20260315", confirmed_by="E1001",
        confirmed_at="2026-12-15T09:05:00Z", explanation="核对依据行无误",
    )
    assert result["ok"] is True and result["ticket_no"] == "T-2026-0001"
    assert result["status_code"] == 201 and result["attempts"] == 1
    assert result["idempotency_key"] == "S2026-0001+ZL0010+batch_20260315"
    assert result["url"] == f"{url}{TICKETS_PATH}"
    assert len(state.requests) == 1
    request = state.requests[0]
    assert request["path"] == "/api/v1/inpatient/fee-audit/tickets"
    assert request["headers"]["authorization"] == f"Bearer {TEST_TOKEN}"
    assert request["headers"]["idempotency-key"] == "S2026-0001+ZL0010+batch_20260315"
    assert request["headers"]["content-type"].startswith("application/json")
    assert list(request["json"].keys()) == list(BODY_FIELDS)
    assert request["json"]["billed_days"] == 12 and request["json"]["confirmed_by"] == "E1001"
    assert request["json"]["row_ref"] == ["view:v_inpatient_daily_fee" + "#" + "118", "view:v_stay_days#42"]


def test_嵌套data回执号也能识别(stub, monkeypatch):
    state, url = stub
    monkeypatch.setenv("CF_HIS_BASE_URL", url)
    monkeypatch.setenv("CF_HIS_TOKEN", TEST_TOKEN)
    state.plan.append((200, json.dumps({"code": 0, "data": {"receipt_no": "T-NESTED-2"}})))
    result = send_ticket(_verdict(), audit_batch="batch_20260315", confirmed_by="E1001",
                         confirmed_at="2026-12-15T09:05:00Z")
    assert result["ticket_no"] == "T-NESTED-2" and result["status_code"] == 200


def _transport(responses):
    calls: list[dict] = []

    def send(url, headers, payload, timeout):
        calls.append({"url": url, "headers": headers, "payload": payload, "timeout": timeout})
        item = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(item, BaseException):
            raise item
        return item

    return send, calls


@pytest.mark.parametrize("status", [400, 401, 403, 409, 422, 429])
def test_4xx不重试调用次数为1(status):
    sleeps: list[float] = []
    transport, calls = _transport([(status, '{"error":"rejected"}')])
    with pytest.raises(WritebackError) as exc_info:
        post_ticket(
            build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                                 confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
            base_url="http://his.local", token=TEST_TOKEN, max_attempts=3, backoff=0.02,
            transport=transport, sleep=sleeps.append,
        )
    err = exc_info.value
    assert err.code == "WRITEBACK_REJECTED" and err.status == status
    assert err.attempts == 1 and err.retryable is False
    assert len(calls) == 1 and sleeps == []


def test_5xx退避重试且最多3次():
    sleeps: list[float] = []
    transport, calls = _transport([(503, "busy"), (500, "oops"), (502, "bad gateway")])
    with pytest.raises(WritebackError) as exc_info:
        post_ticket(
            build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                                 confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
            base_url="http://his.local", token=TEST_TOKEN, max_attempts=10, backoff=0.02,
            transport=transport, sleep=sleeps.append,
        )
    err = exc_info.value
    assert err.code == "WRITEBACK_SERVER_ERROR" and err.status == 502
    assert err.attempts == 3 and err.retryable is True
    assert len(calls) == 3  # 即使传 max_attempts=10 也封顶 3 次
    assert sleeps == [pytest.approx(0.02), pytest.approx(0.04)]

    # 瞬时 5xx 后成功：只重试到成功为止
    sleeps2: list[float] = []
    transport2, calls2 = _transport([(503, "busy"), (201, '{"ticket_no":"T-RETRY"}')])
    result = post_ticket(
        build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                             confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
        base_url="http://his.local", token=TEST_TOKEN, max_attempts=3, backoff=0.02,
        transport=transport2, sleep=sleeps2.append,
    )
    assert result["ticket_no"] == "T-RETRY" and result["attempts"] == 2
    assert len(calls2) == 2 and sleeps2 == [pytest.approx(0.02)]


def test_超时退避重试且最多3次():
    sleeps: list[float] = []
    transport, calls = _transport([TimeoutError("read timeout")])
    with pytest.raises(WritebackError) as exc_info:
        post_ticket(
            build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                                 confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
            base_url="http://his.local", token=TEST_TOKEN, max_attempts=10, backoff=0.02,
            transport=transport, sleep=sleeps.append,
        )
    err = exc_info.value
    assert err.code == "WRITEBACK_TIMEOUT" and err.attempts == 3
    assert err.retryable is True and len(calls) == 3
    assert sleeps == [pytest.approx(0.02), pytest.approx(0.04)]

    sleeps2: list[float] = []
    transport2, calls2 = _transport([TimeoutError("slow"), (201, '{"ticket_no":"T-SLOW"}')])
    result = post_ticket(
        build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                             confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
        base_url="http://his.local", token=TEST_TOKEN, max_attempts=3, backoff=0.02,
        transport=transport2, sleep=sleeps2.append,
    )
    assert result["ticket_no"] == "T-SLOW" and result["attempts"] == 2
    assert len(calls2) == 2 and sleeps2 == [pytest.approx(0.02)]


def test_连接失败重试与成功响应缺回执号不重试():
    sleeps: list[float] = []
    transport, calls = _transport([ConnectionError("refused")])
    with pytest.raises(WritebackError) as exc_info:
        post_ticket(
            build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                                 confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
            base_url="http://his.local", token=TEST_TOKEN, max_attempts=3, backoff=0.02,
            transport=transport, sleep=sleeps.append,
        )
    assert exc_info.value.code == "CONNECT_FAILED" and exc_info.value.attempts == 3
    assert len(calls) == 3 and len(sleeps) == 2

    transport2, calls2 = _transport([(200, '{"ok":true}')])
    with pytest.raises(WritebackError) as exc_info:
        post_ticket(
            build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                                 confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
            base_url="http://his.local", token=TEST_TOKEN, max_attempts=3,
            transport=transport2, sleep=lambda s: None,
        )
    assert exc_info.value.code == "WRITEBACK_BAD_RESPONSE" and exc_info.value.attempts == 1
    assert len(calls2) == 1


def test_凭据只从环境变量读且源码无凭据字面量(monkeypatch):
    monkeypatch.delenv("CF_HIS_BASE_URL", raising=False)
    monkeypatch.delenv("CF_HIS_TOKEN", raising=False)
    with pytest.raises(WritebackError) as exc_info:
        resolve_credentials()
    assert exc_info.value.code == "MISSING_CREDENTIAL" and "CF_HIS_BASE_URL" in str(exc_info.value)
    with pytest.raises(WritebackError) as exc_info:
        resolve_credentials(base_url="http://his.local")
    assert exc_info.value.code == "MISSING_CREDENTIAL" and "CF_HIS_TOKEN" in str(exc_info.value)

    called = {"n": 0}

    def transport(url, headers, payload, timeout):
        called["n"] += 1
        return 201, '{"ticket_no":"T"}'

    with pytest.raises(WritebackError) as exc_info:
        post_ticket(
            build_ticket_payload(_verdict(), audit_batch="batch_20260315",
                                 confirmed_by="E1001", confirmed_at="2026-12-15T09:05:00Z"),
            transport=transport, sleep=lambda s: None,
        )
    assert exc_info.value.code == "MISSING_CREDENTIAL" and called["n"] == 0

    client_path = os.path.join(PROJECT_ROOT, "fee_audit", "writeback", "his_client.py")
    config_path = os.path.join(PROJECT_ROOT, "fee_audit", "config.py")
    for path in (client_path, config_path):
        source = open(path, encoding="utf-8").read()
        assert not re.search(r"Bearer\s+[A-Za-z0-9._\-]{6,}", source)
        assert not re.search(r"sk-[A-Za-z0-9]{10,}", source)
        assert not re.search(r"(?:token|password|secret)\s*=\s*['\"][^'\"]{6,}['\"]", source, re.I)
    client_source = open(client_path, encoding="utf-8").read()
    assert "os.environ" in client_source and "CF_HIS_TOKEN" in client_source
