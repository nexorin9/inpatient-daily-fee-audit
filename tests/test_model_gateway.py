"""任务 39：ModelGateway（OpenAI-compatible + 结构化输出 + 重试 + 审计 + 降级）。"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.model.gateway import (  # noqa: E402
    ModelConfig,
    ModelGateway,
    ModelGatewayError,
    apply_model_explanation,
    load_model_config,
)
from fee_audit.model.prompts import (  # noqa: E402
    KIND_CALIBER_MERGE,
    KIND_EXPLANATION,
    PromptSchemaError,
    build_caliber_messages,
    build_explanation_messages,
    prompt_hash,
    validate_caliber_response,
    validate_explanation_response,
)
from fee_audit.report.batch_runner import run_batch  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    get_verdict,
    list_transitions,
    open_store,
    replay_audit,
    save_batch,
    save_verdicts,
)

BATCH = "batch_20260315"
STAY = "S2026-0001"
ITEM = "ZL0010"
TEST_MODEL_KEY = "sk-model-test-key-9f3a2b7c8d1e"
TEST_MODEL_NAME = "test-model"


def _verdict(**overrides):
    record = {
        "stay_no": STAY,
        "item_code": ITEM,
        "item_name": "床位费",
        "dept_code": "0103",
        "verdict": "违规",
        "rule_id": "R1",
        "basis_ref": "医保违规负面清单 §3.3",
        "billed_days": 12,
        "billable_days": 9,
        "diff_days": 3,
        "row_ref": ["csv:daily_fee_detail!F2", "csv:settlement_list!N2"],
        "catalog_version": "2026-12-01",
        "reject_reason": None,
        "state": "judged",
    }
    record.update(overrides)
    return record


def _envelope(content, *, total_tokens: int = 42) -> str:
    text = content if isinstance(content, str) else json.dumps(content, ensure_ascii=False)
    return json.dumps({
        "id": "chatcmpl-test-1",
        "object": "chat.completion",
        "model": TEST_MODEL_NAME,
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 12, "completion_tokens": total_tokens - 12,
                  "total_tokens": total_tokens},
    }, ensure_ascii=False)


class _ChatStub:
    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.plan: list[tuple[int, str]] = []
        self.lock = threading.Lock()

    def next_response(self) -> tuple[int, str]:
        with self.lock:
            if not self.plan:
                return 200, _envelope({"explanation": "default"})
            return self.plan.pop(0)


def _start_stub(state: _ChatStub):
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
    return state, server, f"http://127.0.0.1:{server.server_address[1]}"


@pytest.fixture()
def model_stub(monkeypatch):
    state, server, url = _start_stub(_ChatStub())
    monkeypatch.setenv("CF_MODEL_BASE_URL", f"{url}/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", TEST_MODEL_KEY)
    monkeypatch.setenv("CF_MODEL_NAME", TEST_MODEL_NAME)
    monkeypatch.setenv("CF_MODEL_TIMEOUT_S", "2")
    try:
        yield state, url
    finally:
        server.shutdown()
        server.server_close()


def test_OpenAI协议实际请求与口径建议不自动改目录(model_stub, tmp_path):
    state, url = model_stub
    content = {
        "suggested_param": {
            "day_boundary": "00:00", "count_discharge_day": False, "count_transfer_day": 1,
        },
        "confidence": 0.92,
        "reason": "文本明确按自然日零点切分、出院当日不计、转科当日只算一天",
    }
    state.plan.append((200, _envelope(content, total_tokens=57)))

    conn = open_store(tmp_path / "state.sqlite3")
    save_batch(conn, BATCH, catalog_version="2026-12-01", status="judged")
    catalog_before = load_catalog()
    before_caliber = catalog_before.caliber.to_dict()
    gateway = ModelGateway(audit_conn=conn)
    result = gateway.suggest_caliber(
        "本院按自然日零点切分，出院当天不计费，转科当天只算一天",
        catalog=catalog_before, batch_id=BATCH, operator="E1001",
    )
    assert result["ok"] is True and result["outcome"] == "ok" and result["error_code"] is None
    assert result["suggested_param"] == content["suggested_param"]
    assert result["confidence"] == 0.92
    assert result["reason"] == content["reason"]
    assert result["auto_applied"] is False
    # 只给建议：目录口径与版本未被模型自动改写
    assert load_catalog().caliber.to_dict() == before_caliber
    assert load_catalog().catalog_version == catalog_before.catalog_version

    assert len(state.requests) == 1
    request = state.requests[0]
    assert request["path"] == "/v1/chat/completions"
    assert request["headers"]["authorization"] == f"Bearer {TEST_MODEL_KEY}"
    assert request["headers"]["content-type"].startswith("application/json")
    body = request["json"]
    assert body["model"] == TEST_MODEL_NAME
    assert body["temperature"] == 0 and body["response_format"] == {"type": "json_object"}
    assert [m["role"] for m in body["messages"]] == ["system", "user"]
    user_payload = json.loads(body["messages"][1]["content"])
    assert user_payload["free_text"].startswith("本院按自然日零点切分")
    assert user_payload["allowed_values"]["count_transfer_day"] == [0, 1, 2]
    assert user_payload["current_caliber"]["day_boundary"] == "00:00"

    # 审计元数据：model / host / prompt_hash / latency_ms / tokens / outcome，不含 API key
    rows = replay_audit(conn, BATCH)
    assert len(rows) == 1
    audit = rows[0]
    assert audit["action"] == "model_call" and audit["operator"] == "E1001"
    assert audit["target"] == "model:caliber_merge"
    detail = audit["detail"]
    for field in ("model", "host", "prompt_hash", "latency_ms", "tokens", "outcome"):
        assert field in detail
    assert detail["model"] == TEST_MODEL_NAME
    assert detail["host"] == url.split("//", 1)[1]
    assert re.fullmatch(r"[0-9a-f]{64}", detail["prompt_hash"])
    assert detail["latency_ms"] >= 0 and detail["tokens"] == 57 and detail["outcome"] == "ok"
    assert detail["kind"] == KIND_CALIBER_MERGE and detail["attempts"] == 1
    dumped = json.dumps(rows, ensure_ascii=False)
    assert "api_key" not in dumped and TEST_MODEL_KEY not in dumped
    db_bytes = (tmp_path / "state.sqlite3").read_bytes()
    assert TEST_MODEL_KEY.encode("utf-8") not in db_bytes
    assert TEST_MODEL_KEY not in repr(ModelConfig(
        base_url="http://model.local/v1", api_key=TEST_MODEL_KEY, model="m"))
    conn.close()


def test_一句话说明作为附属字段经同一网关且不推进状态(model_stub, tmp_path):
    state, url = model_stub
    explanation_text = "该按日项目计费 12 天，按本院口径可计 9 天，差 3 天，请病区核对第 10 至 12 天费用。"
    state.plan.append((200, _envelope({"explanation": explanation_text}, total_tokens=33)))

    conn = open_store(tmp_path / "state.sqlite3")
    save_batch(conn, BATCH, catalog_version="2026-12-01", status="judged")
    save_verdicts(conn, BATCH, [_verdict()])
    verdict = _verdict()
    verdict["patient_name"] = "张三不落入提示词"
    gateway = ModelGateway(audit_conn=conn)
    result = gateway.explain(verdict, batch_id=BATCH, operator="E1001")
    assert result["ok"] is True and result["explanation_state"] == "ok"
    assert result["explanation"] == explanation_text and result["error_code"] is None
    assert result["meta"]["kind"] == KIND_EXPLANATION
    assert result["meta"]["tokens"] == 33 and result["meta"]["outcome"] == "ok"

    request = state.requests[0]
    assert request["path"] == "/v1/chat/completions"
    user_payload = json.loads(request["json"]["messages"][1]["content"])
    assert "stay_no" not in user_payload and "patient_name" not in user_payload
    user_text = json.dumps(user_payload, ensure_ascii=False)
    assert STAY not in user_text and "张三" not in user_text

    # 挂到附属字段：只改 payload，不推进状态
    updated = apply_model_explanation(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM, result=result)
    assert updated["payload"]["explanation"] == explanation_text
    assert updated["payload"]["explanation_state"] == "ok"
    assert updated["state"] == "judged" and updated["verdict"] == "违规"
    assert list_transitions(conn, BATCH) == []
    rows = [a for a in replay_audit(conn, BATCH) if a["action"] == "model_call"]
    assert len(rows) == 1
    assert rows[0]["target"] == "model:explanation"
    assert rows[0]["detail"]["tokens"] == 33 and rows[0]["detail"]["outcome"] == "ok"
    assert TEST_MODEL_KEY not in json.dumps(rows, ensure_ascii=False)
    conn.close()


def _fake_transport(responses):
    calls: list[dict] = []

    def send(url, headers, body, timeout):
        calls.append({"url": url, "headers": headers, "body": body, "timeout": timeout})
        item = responses[min(len(calls) - 1, len(responses) - 1)]
        if isinstance(item, BaseException):
            raise item
        return item

    return send, calls


def _config():
    return ModelConfig(base_url="http://model.local/v1", api_key="unit-test-key-0001",
                       model=TEST_MODEL_NAME, timeout_s=1.0)


def test_结构化输出校验失败降级unavailable记MODEL_OUTPUT_INVALID(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    save_batch(conn, BATCH, catalog_version="2026-12-01", status="judged")
    save_verdicts(conn, BATCH, [_verdict(state="judged")])

    # 1) content 不是 JSON
    transport, calls = _fake_transport([(200, _envelope("这不是 JSON"))])
    gateway = ModelGateway(_config(), transport=transport, sleep=lambda s: None, audit_conn=conn)
    result = gateway.explain(_verdict(), batch_id=BATCH, operator="E1001")
    assert result["ok"] is False and result["explanation_state"] == "unavailable"
    assert result["explanation"] is None and result["error_code"] == "MODEL_OUTPUT_INVALID"
    assert result["outcome"] == "invalid" and result["meta"]["outcome"] == "invalid"
    assert result["meta"]["error_code"] == "MODEL_OUTPUT_INVALID"
    assert len(calls) == 1  # 结构化输出非法不重试
    updated = apply_model_explanation(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM, result=result)
    assert updated["payload"]["explanation"] is None
    assert updated["payload"]["explanation_state"] == "unavailable"
    assert updated["state"] == "judged"
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "judged"
    assert list_transitions(conn, BATCH) == []

    # 2) schema 不符（多余字段 / 类型错）
    transport2, _ = _fake_transport([(200, _envelope({"explanation": 123, "extra": "x"}))])
    gateway2 = ModelGateway(_config(), transport=transport2, sleep=lambda s: None, audit_conn=conn)
    result2 = gateway2.explain(_verdict(), batch_id=BATCH)
    assert result2["ok"] is False and result2["error_code"] == "MODEL_OUTPUT_INVALID"
    assert result2["explanation_state"] == "unavailable"

    # 3) 口径归并输出枚举越界 → 同样降级 invalid，不自动改目录
    bad_caliber = {"suggested_param": {"count_transfer_day": 3}, "confidence": 0.8, "reason": "乱猜"}
    transport3, calls3 = _fake_transport([(200, _envelope(bad_caliber))])
    gateway3 = ModelGateway(_config(), transport=transport3, sleep=lambda s: None, audit_conn=conn)
    result3 = gateway3.suggest_caliber("转科当天随便算", batch_id=BATCH)
    assert result3["ok"] is False and result3["outcome"] == "invalid"
    assert result3["error_code"] == "MODEL_OUTPUT_INVALID" and result3["auto_applied"] is False
    assert result3["suggested_param"] is None and len(calls3) == 1

    audits = [a for a in replay_audit(conn, BATCH) if a["action"] == "model_call"]
    assert len(audits) == 3
    assert all(a["detail"]["outcome"] == "invalid" for a in audits)
    assert all(a["detail"]["error_code"] == "MODEL_OUTPUT_INVALID" for a in audits)
    assert "unit-test-key-0001" not in json.dumps(audits, ensure_ascii=False)
    conn.close()


def test_prompts结构化schema与提示词指纹():
    assert validate_caliber_response({
        "suggested_param": {"day_boundary": "admission", "count_op_day": None},
        "confidence": 0.5, "reason": "只提到按入院时刻起算",
    }) == {
        "suggested_param": {"day_boundary": "admission", "count_op_day": None},
        "confidence": 0.5, "reason": "只提到按入院时刻起算",
    }
    bad_payloads = [
        {},
        {"suggested_param": {"count_transfer_day": 3}, "confidence": 0.5, "reason": "x"},
        {"suggested_param": {"unknown_param": 1}, "confidence": 0.5, "reason": "x"},
        {"suggested_param": {}, "confidence": 1.5, "reason": "x"},
        {"suggested_param": {}, "confidence": True, "reason": "x"},
        {"suggested_param": {}, "confidence": 0.5, "reason": ""},
        {"suggested_param": {}, "confidence": 0.5, "reason": "x", "extra": 1},
    ]
    for payload in bad_payloads:
        with pytest.raises(PromptSchemaError) as exc_info:
            validate_caliber_response(payload)
        assert exc_info.value.code == "MODEL_OUTPUT_INVALID"
    assert validate_explanation_response({"explanation": "  请核对计费天数  "}) == {
        "explanation": "请核对计费天数"}
    for payload in ({"explanation": ""}, {"explanation": "x" * 201}, {}, {"explanation": "ok", "x": 1},
                    {"explanation": 1}):
        with pytest.raises(PromptSchemaError) as exc_info:
            validate_explanation_response(payload)
        assert exc_info.value.code == "MODEL_OUTPUT_INVALID"

    messages1 = build_caliber_messages("口径文本甲", catalog_caliber={"day_boundary": "00:00"})
    messages2 = build_caliber_messages("口径文本甲", catalog_caliber={"day_boundary": "00:00"})
    messages3 = build_caliber_messages("口径文本乙", catalog_caliber={"day_boundary": "00:00"})
    assert prompt_hash(messages1) == prompt_hash(messages2)
    assert prompt_hash(messages1) != prompt_hash(messages3)
    assert len(prompt_hash(messages1)) == 64
    explain_messages = build_explanation_messages(_verdict())
    assert explain_messages[0]["role"] == "system"
    assert "stay_no" not in explain_messages[1]["content"]
    with pytest.raises(ValueError):
        build_caliber_messages("   ")


def test_重试语义超时与5xx退避最多2次4xx不重试(tmp_path):
    def run_explain(responses, *, audit_conn=None):
        sleeps: list[float] = []
        transport, calls = _fake_transport(responses)
        gateway = ModelGateway(_config(), transport=transport, sleep=sleeps.append,
                               audit_conn=audit_conn, backoff=0.05)
        result = gateway.explain(_verdict(), batch_id="b")
        return result, calls, sleeps

    # 持续 5xx：总尝试 ≤2，指数退避 1 次
    result, calls, sleeps = run_explain([(500, "err")])
    assert result["ok"] is False and result["explanation_state"] == "unavailable"
    assert result["error_code"] == "MODEL_SERVER_ERROR"
    assert len(calls) == 2 and sleeps == [pytest.approx(0.05)]
    assert result["meta"]["attempts"] == 2 and result["meta"]["outcome"] == "unavailable"

    # 持续超时：同样 ≤2 次
    result, calls, sleeps = run_explain([TimeoutError("slow")])
    assert result["ok"] is False and result["error_code"] == "MODEL_TIMEOUT"
    assert len(calls) == 2 and sleeps == [pytest.approx(0.05)]

    # 瞬时 5xx 后成功
    ok = _envelope({"explanation": "请核对计费天数与转科日。"})
    result, calls, sleeps = run_explain([(503, "busy"), (200, ok)])
    assert result["ok"] is True and result["explanation_state"] == "ok"
    assert len(calls) == 2 and sleeps == [pytest.approx(0.05)]
    assert result["meta"]["attempts"] == 2

    # 4xx 与鉴权失败不重试（各只调用 1 次）
    for status, code in ((400, "MODEL_REQUEST_REJECTED"), (401, "MODEL_AUTH_FAILED"),
                         (403, "MODEL_AUTH_FAILED"), (404, "MODEL_REQUEST_REJECTED"),
                         (429, "MODEL_REQUEST_REJECTED")):
        result, calls, sleeps = run_explain([(status, "denied")])
        assert result["ok"] is False and result["error_code"] == code
        assert result["explanation_state"] == "unavailable"
        assert len(calls) == 1 and sleeps == []

    # 2xx 但 enevelope 坏 → MODEL_BAD_RESPONSE，不重试
    result, calls, sleeps = run_explain([(200, '{"no_choices":true}')])
    assert result["ok"] is False and result["error_code"] == "MODEL_BAD_RESPONSE"
    assert len(calls) == 1 and sleeps == []

    # 审计在失败时也落元数据且 outcome 可区分
    conn = open_store(tmp_path / "audit.sqlite3")
    save_batch(conn, "b2", status="judged")
    transport, calls = _fake_transport([(500, "err")])
    gateway = ModelGateway(_config(), transport=transport, sleep=lambda s: None,
                           audit_conn=conn, backoff=0.01)
    gateway.explain(_verdict(), batch_id="b2", operator="E1001")
    rows = replay_audit(conn, "b2")
    assert len(rows) == 1 and rows[0]["action"] == "model_call"
    assert rows[0]["detail"]["outcome"] == "unavailable"
    assert rows[0]["detail"]["error_code"] == "MODEL_SERVER_ERROR"
    assert rows[0]["detail"]["attempts"] == 2 and rows[0]["detail"]["tokens"] == 0
    conn.close()


def test_凭据缺失降级且配置全环境变量(monkeypatch):
    for name in ("CF_MODEL_BASE_URL", "CF_MODEL_API_KEY", "CF_MODEL_NAME", "CF_MODEL_TIMEOUT_S"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(ModelGatewayError) as exc_info:
        load_model_config()
    assert exc_info.value.code == "MISSING_CREDENTIAL"

    called = {"n": 0}

    def transport(url, headers, body, timeout):
        called["n"] += 1
        return 200, _envelope({"explanation": "不应调用"})

    gateway = ModelGateway(transport=transport, sleep=lambda s: None)
    result = gateway.explain(_verdict(), batch_id="b")
    assert result["ok"] is False and result["explanation_state"] == "unavailable"
    assert result["error_code"] == "MISSING_CREDENTIAL" and called["n"] == 0
    assert result["meta"]["outcome"] == "unavailable"
    assert result["meta"]["tokens"] == 0 and result["meta"]["model"] == ""

    monkeypatch.setenv("CF_MODEL_BASE_URL", "http://model.local/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", TEST_MODEL_KEY)
    monkeypatch.setenv("CF_MODEL_NAME", TEST_MODEL_NAME)
    monkeypatch.setenv("CF_MODEL_TIMEOUT_S", "7.5")
    config = load_model_config()
    assert config.base_url == "http://model.local/v1" and config.model == TEST_MODEL_NAME
    assert config.timeout_s == 7.5 and config.endpoint == "http://model.local/v1/chat/completions"
    assert config.host == "model.local"
    assert TEST_MODEL_KEY not in repr(config)


def test_业务层无厂商SDK导入与无硬编码凭据():
    files = [
        os.path.join(PROJECT_ROOT, "fee_audit", "model", "gateway.py"),
        os.path.join(PROJECT_ROOT, "fee_audit", "model", "prompts.py"),
        os.path.join(PROJECT_ROOT, "fee_audit", "config.py"),
    ]
    vendor_pattern = re.compile(
        r"^\s*(?:import|from)\s+(openai|anthropic|google\.generativeai|dashscope|zhipuai|litellm)\b",
        re.M,
    )
    for path in files:
        source = open(path, encoding="utf-8").read()
        assert not vendor_pattern.search(source), f"发现厂商 SDK 导入：{path}"
        assert not re.search(r"Bearer\s+[A-Za-z0-9._\-]{6,}", source)
        assert not re.search(r"sk-[A-Za-z0-9]{10,}", source)
    gateway_source = open(files[0], encoding="utf-8").read()
    for env_name in ("CF_MODEL_BASE_URL", "CF_MODEL_API_KEY", "CF_MODEL_NAME", "CF_MODEL_TIMEOUT_S"):
        assert env_name in gateway_source
    assert "os.environ" in gateway_source
    assert "httpx" in gateway_source  # 单一可替换传输，非厂商 SDK


def test_样本批判定结论在模型不可达时仍照常产出(tmp_path, monkeypatch):
    monkeypatch.setenv("CF_MODEL_BASE_URL", "http://127.0.0.1:9/v1")
    monkeypatch.setenv("CF_MODEL_API_KEY", TEST_MODEL_KEY)
    monkeypatch.setenv("CF_MODEL_NAME", TEST_MODEL_NAME)
    monkeypatch.setenv("CF_MODEL_TIMEOUT_S", "0.2")
    result = run_batch(os.path.join(PROJECT_ROOT, "tests", "samples", "batch_20260315"),
                       tmp_path / "reports", load_catalog())
    assert result.verdict_count == 7
    conclusion = json.loads(open(result.conclusion_path, encoding="utf-8").read())
    assert conclusion["S2026-0001+ZL0010"]["verdict"] == "违规"
    # 模型不可达时网关确定性降级，不抛异常、不触碰任何状态
    gateway = ModelGateway(sleep=lambda s: None)
    degraded = gateway.explain(conclusion["S2026-0001+ZL0010"], batch_id="batch_20260315")
    assert degraded["ok"] is False and degraded["explanation_state"] == "unavailable"
    assert degraded["explanation"] is None
    assert degraded["error_code"] in ("MODEL_UNAVAILABLE", "MODEL_TIMEOUT")
    assert conclusion["S2026-0001+ZL0010"]["verdict"] == "违规"
