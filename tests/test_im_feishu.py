"""任务 40：飞书主通道 —— 长连接订阅 + 卡片发送 + 回调 event_id 幂等去重 + 状态机桥接。

脱网验证：HTTP 传输与 WebSocket 连接均为同签名替身，协议字段（路径 / Bearer / 卡片字符串 /
pbbp2 帧）逐项断言；未实连飞书开放平台（无真实应用凭据）。
"""

from __future__ import annotations

import json
import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.card import templates  # noqa: E402
from fee_audit.im import feishu  # noqa: E402
from fee_audit.im.dedup import EVENT_DEDUP_TABLE, STATUS_IN_FLIGHT, EventDeduper  # noqa: E402
from fee_audit.im.feishu import (  # noqa: E402
    ACTION_CONFIRM,
    ACTION_REJECT,
    EVENT_CARD_ACTION,
    FORBIDDEN_EVENT_CARD_ACTION_V1,
    CardTokenLimiter,
    FeishuCallbackHandler,
    FeishuCardTokenError,
    FeishuConfigError,
    FeishuCredentials,
    FeishuDependencyError,
    FeishuEventError,
    FeishuLongConnection,
    Pbbp2FrameCodec,
    bind_card_actions,
    build_action_value,
    long_connection_availability,
    parse_action_value,
    parse_event,
    resolve_credentials,
    send_card,
    update_card,
    validate_event_subscription,
)
from fee_audit.report.logging import mask_stay_no  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    get_batch,
    get_receipt,
    get_verdict,
    list_confirmations,
    list_receipts,
    list_transitions,
    open_store,
    replay_audit,
    save_batch,
    save_verdicts,
    table_names,
)
from fee_audit.state.transitions import cli_confirm  # noqa: E402
from fee_audit.writeback.his_client import WritebackError  # noqa: E402

BATCH = "batch_20260315"
STAY = "S2026-0001"
ITEM = "ZL0010"
SECRET_ENV = {
    "CF_FEISHU_APP_ID": "cli_test_app",
    "CF_FEISHU_APP_SECRET": "test-app-secret-value",
    "CF_FEISHU_BOT_TOKEN": "test-bot-token-value",
}


# ---------------------------------------------------------------------------
# 夹具与替身
# ---------------------------------------------------------------------------


def _verdict(stay_no: str, item_code: str, *, verdict: str = "违规", state: str = "judged", **overrides):
    record = {
        "stay_no": stay_no,
        "item_code": item_code,
        "item_name": "压疮护理",
        "dept_code": "0103",
        "verdict": verdict,
        "rule_id": "R1",
        "basis_ref": "医保违规负面清单 §3.3",
        "billed_days": 12,
        "billable_days": 9,
        "diff_days": 3,
        "row_ref": ["view:v_inpatient_daily_fee" + "#" + "118"],
        "catalog_version": "2026-12-01",
        "reject_reason": None,
        "state": state,
    }
    record.update(overrides)
    return record


def _seed(conn, records, batch_id: str = BATCH):
    save_batch(
        conn,
        batch_id,
        catalog_version="2026-12-01",
        stay_count=len({r["stay_no"] for r in records}),
        verdict_count=len(records),
        status="judged",
    )
    result = save_verdicts(conn, batch_id, records)
    assert result.accepted == len(records), result.rejected_records


def _envelope(
    event_id: str,
    *,
    action: str = ACTION_CONFIRM,
    stay_no: str = STAY,
    item_code: str = ITEM,
    batch_id: str = BATCH,
    operator_open_id: str = "ou_operator_1",
    token: str | None = "card-token-1",
    event_type: str = EVENT_CARD_ACTION,
    action_value=None,
    action_tag: str = "button",
):
    if action_value is None:
        action_value = {
            "action": action,
            "stay_no": stay_no,
            "item_code": item_code,
            "audit_batch": batch_id,
        }
    return {
        "schema": "2.0",
        "header": {
            "event_id": event_id,
            "event_type": event_type,
            "create_time": "1742000000000",
            "token": "verification-token",
            "app_id": "cli_test_app",
        },
        "event": {
            "operator": {"open_id": operator_open_id},
            "token": token,
            "action": {"tag": action_tag, "value": action_value, "form_value": {}},
            "host": "im_message",
            "context": {"open_message_id": "om_test_message", "open_chat_id": "oc_test_chat"},
        },
    }


def _counting_outbound(*, fail_items=(), tickets=None):
    calls: list[dict] = []
    fail_set = set(fail_items)

    def outbound(payload):
        calls.append(dict(payload))
        key = f"{payload['stay_no']}+{payload['item_code']}"
        if key in fail_set:
            raise WritebackError(
                "WRITEBACK_REJECTED",
                "HIS 拒绝：项目编码未在收费目录",
                status=422,
                body='{"error":"unknown item"}',
                attempts=1,
                retryable=False,
            )
        ticket = (tickets or {}).get(key, f"T-{len(calls):04d}")
        return {"ticket_no": ticket, "http_status": 201}

    return outbound, calls


class _Updater:
    """卡片更新替身：记录 token / 新卡片 / open_ids，不触网。"""

    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, token, card, open_ids):
        self.calls.append({"token": token, "card": card, "open_ids": open_ids})
        return {"ok": True}


def _card_text(card) -> str:
    return "\n".join(el.get("content", "") for el in card["body"]["elements"])


class _FakeTransport:
    """长连接替身：按顺序吐出帧，然后抛 ConnectionError 模拟断线。"""

    def __init__(self, frames):
        self._frames = list(frames)
        self.sent: list[object] = []
        self.closed = False

    def recv(self):
        if self._frames:
            return self._frames.pop(0)
        raise ConnectionError("模拟长连接断开")

    def send(self, data):
        self.sent.append(data)

    def close(self):
        self.closed = True


def _endpoint_post(captured: list):
    def post(url, body, headers, timeout):
        captured.append({"url": url, "body": body, "headers": headers, "timeout": timeout})
        return 200, json.dumps({
            "code": 0,
            "msg": "ok",
            "data": {
                "URL": "wss://ws.feishu.test/ws?service_id=1&device_id=dev-1",
                "ClientConfig": {"PingInterval": 30, "ReconnectInterval": 120, "ReconnectNonce": 30},
            },
        })

    return post


# ---------------------------------------------------------------------------
# 1. 发送卡片 / 更新卡片协议字段
# ---------------------------------------------------------------------------


def test_发送卡片走im_v1_messages并带Bearer与卡片字符串():
    calls = []

    def post(url, body, headers, timeout):
        calls.append({"url": url, "body": body, "headers": headers, "timeout": timeout})
        return 200, json.dumps({"code": 0, "msg": "success", "data": {"message_id": "om_card_001"}})

    creds = resolve_credentials(SECRET_ENV)
    card = templates.render_feishu_card(templates.skeleton_full())
    bound = bind_card_actions(card, stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    result = send_card("oc_chat_001", bound, credentials=creds, post=post)

    assert result["ok"] is True and result["message_id"] == "om_card_001"
    assert len(calls) == 1
    sent = calls[0]
    assert sent["url"] == "https://open.feishu.cn/open-apis/im/v1/messages?receive_id_type=chat_id"
    assert sent["headers"]["Authorization"] == "Bearer test-bot-token-value"
    assert sent["headers"]["Content-Type"].startswith("application/json")
    assert sent["body"]["receive_id"] == "oc_chat_001"
    assert sent["body"]["msg_type"] == "interactive"
    # content 必须是卡片 JSON 的字符串（飞书要求），且按钮带业务键
    assert isinstance(sent["body"]["content"], str)
    parsed = json.loads(sent["body"]["content"])
    assert parsed == bound
    action_element = [el for el in parsed["body"]["elements"] if el.get("tag") == "action"][0]
    values = [btn["behaviors"][0]["value"] for btn in action_element["actions"]]
    assert values[0] == {
        "action": ACTION_CONFIRM,
        "stay_no": STAY,
        "item_code": ITEM,
        "audit_batch": BATCH,
    }
    assert any(v.get("action") == ACTION_REJECT and v.get("stay_no") == STAY for v in values)

    # 缺凭据 → MISSING_CREDENTIAL（不落任何默认 mock 凭据）
    with pytest.raises(FeishuConfigError) as excinfo:
        resolve_credentials({})
    assert excinfo.value.code == "MISSING_CREDENTIAL"
    assert "CF_FEISHU_APP_ID" in str(excinfo.value)
    assert "test-bot-token-value" not in repr(creds)
    assert "test-app-secret-value" not in repr(creds)

    # 开放平台返回非 0 code → FeishuAPIError
    def bad_post(url, body, headers, timeout):
        return 200, json.dumps({"code": 230001, "msg": "invalid receive_id"})

    with pytest.raises(feishu.FeishuAPIError) as api_err:
        send_card("oc_chat_001", bound, credentials=creds, post=bad_post)
    assert api_err.value.code == "FEISHU_API_ERROR"
    assert api_err.value.api_code == 230001


def test_按钮业务键绑定与解析往返():
    card = templates.render_feishu_card(templates.skeleton_full())
    original = json.loads(json.dumps(card))
    bound = bind_card_actions(card, stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    # 深拷贝：原卡片不被修改
    assert card == original

    # 业务键构造与解析（JSON 字符串 / 对象两种形态）
    value = build_action_value(ACTION_CONFIRM, stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    parsed_dict = parse_action_value(value)
    parsed_json = parse_action_value(json.dumps(value, ensure_ascii=False))
    assert (parsed_dict.action, parsed_dict.stay_no, parsed_dict.item_code, parsed_dict.audit_batch) == (
        ACTION_CONFIRM, STAY, ITEM, BATCH,
    )
    assert parsed_json == parsed_dict

    # 研究稿里的短键别名 batch / item 也可解析
    alias = parse_action_value('{"action":"reject","batch":"B1","item":"S9","code":"HL0040"}')
    assert (alias.action, alias.audit_batch, alias.stay_no, alias.item_code) == ("reject", "B1", "S9", "HL0040")

    with pytest.raises(FeishuEventError) as missing_key:
        parse_action_value({"action": "confirm", "stay_no": STAY, "item_code": ITEM})
    assert missing_key.value.code == "MISSING_BUSINESS_KEY"
    assert "audit_batch" in str(missing_key.value)

    with pytest.raises(FeishuEventError) as unknown_action:
        parse_action_value({"action": "view_all", "stay_no": STAY, "item_code": ITEM, "audit_batch": BATCH})
    assert unknown_action.value.code == "UNKNOWN_ACTION"

    with pytest.raises(FeishuEventError) as bad_json:
        parse_action_value("{not-json")
    assert bad_json.value.code == "INVALID_ACTION_VALUE"

    with pytest.raises(ValueError):
        build_action_value("confirm", stay_no="", item_code=ITEM, audit_batch=BATCH)


def test_卡片更新用回调token且最多两次三十分钟过期():
    calls = []

    def post(url, body, headers, timeout):
        calls.append({"url": url, "body": body, "headers": headers})
        return 200, json.dumps({"code": 0, "msg": "ok"})

    creds = resolve_credentials(SECRET_ENV)
    clock = {"t": 1000.0}
    limiter = CardTokenLimiter(clock=lambda: clock["t"])
    card = templates.render_feishu_card(templates.skeleton_full())
    result = update_card(
        "card-token-abc", card, open_ids=["ou_operator_1"],
        credentials=creds, post=post, limiter=limiter,
    )
    assert result["ok"] is True
    sent = calls[0]
    assert sent["url"] == "https://open.feishu.cn/open-apis/interactive/v1/card/update"
    assert sent["headers"]["Authorization"] == "Bearer test-bot-token-value"
    assert sent["body"]["token"] == "card-token-abc"
    assert sent["body"]["card"] == card  # 完整新卡片，不是局部更新
    assert sent["body"]["open_ids"] == ["ou_operator_1"]

    # 同一 token 最多 2 次
    update_card("card-token-abc", card, open_ids=["ou_operator_1"], credentials=creds, post=post, limiter=limiter)
    with pytest.raises(FeishuCardTokenError) as exhausted:
        update_card("card-token-abc", card, open_ids=["ou_operator_1"], credentials=creds, post=post, limiter=limiter)
    assert exhausted.value.code == "CARD_TOKEN_EXHAUSTED"

    # 30 分钟有效期：过期后即使只用过 0 次也拒绝
    limiter.register("card-token-expiring", now=1000.0)
    clock["t"] = 4000.0
    with pytest.raises(FeishuCardTokenError) as expired:
        update_card("card-token-expiring", card, open_ids=["ou_operator_1"], credentials=creds, post=post, limiter=limiter)
    assert expired.value.code == "CARD_TOKEN_EXPIRED"

    # Card 1.0 缺 open_id：本地先拦截（飞书侧会报 300090）
    card_v1 = {"config": {"wide_screen_mode": True}, "header": {"title": {"tag": "plain_text", "content": "旧版卡片"}}}
    with pytest.raises(FeishuCardTokenError) as need_open_id:
        update_card("card-token-v1", card_v1, credentials=creds, post=post)
    assert need_open_id.value.code == "OPEN_IDS_REQUIRED"
    # schema 2.0 不强制 open_ids
    ok_v2 = update_card("card-token-v2", card, credentials=creds, post=post)
    assert ok_v2["ok"] is True and ok_v2["open_ids"] == []


def test_订阅只允许card_action_trigger不与v1同订():
    assert validate_event_subscription([EVENT_CARD_ACTION]) == (EVENT_CARD_ACTION,)
    for bad in (
        [EVENT_CARD_ACTION, FORBIDDEN_EVENT_CARD_ACTION_V1],
        [FORBIDDEN_EVENT_CARD_ACTION_V1],
    ):
        with pytest.raises(FeishuConfigError) as conflict:
            validate_event_subscription(bad)
        assert conflict.value.code == "EVENT_SUBSCRIPTION_CONFLICT"
        assert "两遍" in str(conflict.value) or "旧版" in str(conflict.value)
    with pytest.raises(FeishuConfigError) as missing:
        validate_event_subscription([])
    assert missing.value.code == "EVENT_SUBSCRIPTION_MISSING"
    with pytest.raises(FeishuConfigError) as unknown:
        validate_event_subscription([EVENT_CARD_ACTION, "im.message.receive_v1"])
    assert unknown.value.code == "UNKNOWN_EVENT_SUBSCRIPTION"


# ---------------------------------------------------------------------------
# 2. event_id 幂等去重 + 回调桥接
# ---------------------------------------------------------------------------


def test_同一event_id重复投递只处理一次返回首次结果(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(STAY, ITEM), _verdict("S2026-0002", "HL0040")])
    outbound, calls = _counting_outbound()
    updater = _Updater()
    handler = FeishuCallbackHandler(
        conn, outbound=outbound, card_updater=updater, now=lambda: "2026-03-15T10:00:00Z"
    )
    payload = _envelope("evt-0001", action=ACTION_CONFIRM)

    first = handler.handle(payload)
    assert first["ok"] is True
    assert first["outcome"] == "written_back"
    assert first["ticket_no"] == "T-0001"
    assert first["event_replayed"] is False
    assert first["replayed"] is False
    assert len(calls) == 1
    assert len(updater.calls) == 1
    assert len(list_transitions(conn, BATCH)) == 2
    assert len(list_receipts(conn, BATCH)) == 1
    assert len(list_confirmations(conn, BATCH)) == 1
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "written_back"

    # 同一 event_id 第二次投递（即使载荷被改了动作 / token）：回放首次结果，不重复写回
    replay_payload = _envelope("evt-0001", action=ACTION_REJECT, token="card-token-2")
    second = handler.handle(replay_payload)
    assert second["ok"] is True
    assert second["event_replayed"] is True and second["replayed"] is True
    assert second["outcome"] == first["outcome"] == "written_back"
    assert second["ticket_no"] == first["ticket_no"] == "T-0001"
    assert len(calls) == 1  # 不重复出站
    assert len(updater.calls) == 1  # 不重复更新卡片
    assert len(list_transitions(conn, BATCH)) == 2
    assert len(list_receipts(conn, BATCH)) == 1
    assert len(list_confirmations(conn, BATCH)) == 1
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "written_back"

    # 去重结果持久化在独立表 im_event_dedup：换一个处理器实例仍然回放
    assert EVENT_DEDUP_TABLE in table_names(conn)
    handler2 = FeishuCallbackHandler(conn, outbound=outbound, card_updater=updater)
    third = handler2.handle(_envelope("evt-0001", action=ACTION_CONFIRM))
    assert third["event_replayed"] is True and third["ticket_no"] == "T-0001"
    assert len(calls) == 1 and len(updater.calls) == 1

    # 不同 event_id 同一笔再次确认 → 走幂等回执，返回首次回执号但不重复出站
    fourth = handler.handle(_envelope("evt-0002", action=ACTION_CONFIRM))
    assert fourth["ok"] is True
    assert fourth["outcome"] == "duplicate"
    assert fourth["duplicate"] is True
    assert fourth["ticket_no"] == "T-0001"
    assert fourth["outbound_calls"] == 0
    assert len(calls) == 1
    assert len(list_transitions(conn, BATCH)) == 2
    assert len(list_receipts(conn, BATCH)) == 1
    assert len(updater.calls) == 2  # 新事件会回写一次卡片（文案变为重复操作）
    assert "此前已确认并写回" in _card_text(updater.calls[-1]["card"])

    # 事件已在处理中（并发重复投递）：不重复执行
    deduper = EventDeduper(conn, namespace="feishu")
    assert deduper.claim("evt-inflight") is True
    assert (deduper.get("evt-inflight") or {})["status"] == STATUS_IN_FLIGHT
    inflight = handler.handle(_envelope("evt-inflight", stay_no="S2026-0002", item_code="HL0040"))
    assert inflight["ok"] is False
    assert inflight["outcome"] == "in_progress"
    assert inflight["event_replayed"] is True
    assert inflight["error_code"] == "EVENT_IN_FLIGHT"
    assert get_verdict(conn, BATCH, "S2026-0002", "HL0040")["state"] == "judged"
    assert len(calls) == 1
    deduper.release("evt-inflight")
    after_release = handler.handle(_envelope("evt-inflight", stay_no="S2026-0002", item_code="HL0040"))
    assert after_release["ok"] is True and after_release["event_replayed"] is False
    assert after_release["outcome"] == "written_back"
    assert len(calls) == 2


def test_回调桥接确认走状态机并回写卡片文案(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(STAY, ITEM)])
    outbound, calls = _counting_outbound(tickets={f"{STAY}+{ITEM}": "T-2026-0007"})
    updater = _Updater()
    handler = FeishuCallbackHandler(
        conn, outbound=outbound, card_updater=updater, operator_resolver=lambda e: "OP1001",
        now=lambda: "2026-03-15T10:00:00Z",
    )
    result = handler.handle(_envelope("evt-confirm-1", action=ACTION_CONFIRM))

    assert result["ok"] is True and result["outcome"] == "written_back"
    assert result["ticket_no"] == "T-2026-0007"
    assert result["operator"] == "OP1001"
    assert result["state_before"] == "judged" and result["state_after"] == "written_back"
    assert result["card_updated"] is True and result["card_update_error"] is None
    assert result["response"] == {"toast": {"type": "success", "content": result["message"]}}
    assert "card" not in result["response"]  # 卡片走 token 显式更新，回调响应只带 toast

    # 写回载荷字段完整（审计批次 = 回调业务键里的 audit_batch）
    assert len(calls) == 1
    assert calls[0]["stay_no"] == STAY and calls[0]["item_code"] == ITEM
    assert calls[0]["audit_batch"] == BATCH
    assert calls[0]["confirmed_by"] == "OP1001"
    assert calls[0]["confirmed_at"] == "2026-03-15T10:00:00Z"

    # 状态机：judged → confirmed → written_back，操作者为回调解析出的工号
    transitions = list_transitions(conn, BATCH)
    assert [(t["from_state"], t["to_state"], t["operator"]) for t in transitions] == [
        ("judged", "confirmed", "OP1001"),
        ("confirmed", "written_back", "OP1001"),
    ]
    confirmations = list_confirmations(conn, BATCH)
    assert len(confirmations) == 1 and confirmations[0]["decision"] == "confirmed"
    assert confirmations[0]["confirmed_by"] == "OP1001"
    receipts = list_receipts(conn, BATCH)
    assert len(receipts) == 1 and receipts[0]["ticket_no"] == "T-2026-0007"
    assert receipts[0]["status"] == "ok"
    assert get_batch(conn, BATCH)["status"] == "written_back"

    # 卡片文案回写：token、open_ids、新文案包含回执号与脱敏住院号，不含明文住院号
    assert len(updater.calls) == 1
    update_call = updater.calls[0]
    assert update_call["token"] == "card-token-1"
    assert update_call["open_ids"] == ["ou_operator_1"]
    text = _card_text(update_call["card"])
    assert "已确认并写回" in text
    assert "T-2026-0007" in text
    assert mask_stay_no(STAY) in text
    assert STAY not in text
    assert "judged → written_back" in text
    assert update_call["card"]["header"]["template"] == "green"
    # 操作完成后卡片不带按钮（不再可点）
    assert all(el.get("tag") != "action" for el in update_call["card"]["body"]["elements"])

    # 审计：两次 state_transition + 一次 batch_writeback_completed，均带操作者
    actions = [a["action"] for a in replay_audit(conn, BATCH)]
    assert actions.count("state_transition") == 2
    assert "batch_writeback_completed" not in actions  # 单笔回调走 confirm_and_write，不伪造批量审计


def test_回调退回不写回且之后确认被拒(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(STAY, ITEM), _verdict("S2026-0002", "HL0040")])
    outbound, calls = _counting_outbound()
    updater = _Updater()
    handler = FeishuCallbackHandler(conn, outbound=outbound, card_updater=updater, now=lambda: "2026-03-15T10:05:00Z")

    rejected = handler.handle(_envelope("evt-reject-1", action=ACTION_REJECT))
    assert rejected["ok"] is True and rejected["outcome"] == "rejected"
    assert rejected["state_before"] == "judged" and rejected["state_after"] == "rejected"
    assert rejected["ticket_no"] is None and rejected["outbound_calls"] == 0
    assert len(calls) == 0
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "rejected"
    confirmations = list_confirmations(conn, BATCH)
    assert len(confirmations) == 1 and confirmations[0]["decision"] == "rejected"
    transitions = list_transitions(conn, BATCH)
    assert [(t["from_state"], t["to_state"]) for t in transitions] == [("judged", "rejected")]
    assert "已退回" in _card_text(updater.calls[0]["card"])
    assert updater.calls[0]["card"]["header"]["template"] == "grey"
    # 另一笔未写回，批次不会因为一笔退回就标成 written_back
    assert get_batch(conn, BATCH)["status"] == "judged"

    # 退回后再确认 → 非法跃迁被拒，写 transition_rejected 审计，不写回
    blocked = handler.handle(_envelope("evt-confirm-after-reject", action=ACTION_CONFIRM))
    assert blocked["ok"] is False and blocked["outcome"] == "blocked"
    assert blocked["error_code"] == "ILLEGAL_TRANSITION"
    assert blocked["state_after"] == "rejected"
    assert len(calls) == 0
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "rejected"
    assert len(list_transitions(conn, BATCH)) == 1
    assert "操作被拒" in _card_text(updater.calls[-1]["card"])
    audit_rejected = [a for a in replay_audit(conn, BATCH) if a["action"] == "transition_rejected"]
    assert len(audit_rejected) == 1
    assert audit_rejected[0]["operator"] == "ou_operator_1"
    assert audit_rejected[0]["detail"]["to_state"] == "confirmed"


def test_不可判定笔确认被拒且状态不变(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [
        _verdict(
            STAY, ITEM, verdict="不可判定", state="undetermined",
            reject_reason="caliber_missing", basis_ref=None,
        )
    ])
    outbound, calls = _counting_outbound()
    updater = _Updater()
    handler = FeishuCallbackHandler(
        conn, outbound=outbound, card_updater=updater, operator_resolver=lambda e: "OP1001",
        now=lambda: "2026-03-15T10:10:00Z",
    )

    blocked = handler.handle(_envelope("evt-undetermined-confirm", action=ACTION_CONFIRM))
    assert blocked["ok"] is False and blocked["outcome"] == "blocked"
    assert blocked["error_code"] == "UNDETERMINED_NOT_CONFIRMABLE"
    assert blocked["state_before"] == "undetermined" and blocked["state_after"] == "undetermined"
    assert len(calls) == 0 and blocked["outbound_calls"] == 0
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "undetermined"
    assert list_transitions(conn, BATCH) == []
    assert list_confirmations(conn, BATCH) == []
    text = _card_text(updater.calls[0]["card"])
    assert "不可判定" in text and "state_after" not in text
    assert "操作被拒" in text
    rejected_audit = [a for a in replay_audit(conn, BATCH) if a["action"] == "transition_rejected"]
    assert len(rejected_audit) == 1
    assert rejected_audit[0]["detail"]["code"] == "UNDETERMINED_NOT_CONFIRMABLE"
    assert rejected_audit[0]["operator"] == "OP1001"

    # 不可判定支线仍可退回：退回后状态 rejected，不写回
    rejected = handler.handle(_envelope("evt-undetermined-reject", action=ACTION_REJECT))
    assert rejected["ok"] is True and rejected["outcome"] == "rejected"
    assert rejected["state_before"] == "undetermined" and rejected["state_after"] == "rejected"
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "rejected"
    assert len(calls) == 0
    assert [(t["from_state"], t["to_state"]) for t in list_transitions(conn, BATCH)] == [
        ("undetermined", "rejected")
    ]


def test_找不到的笔与非法业务键都给可操作结果(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(STAY, ITEM)])
    outbound, calls = _counting_outbound()
    updater = _Updater()
    handler = FeishuCallbackHandler(conn, outbound=outbound, card_updater=updater, now=lambda: "2026-03-15T10:15:00Z")

    unknown = handler.handle(_envelope("evt-unknown-item", stay_no="S9999-9999", item_code="XX0000"))
    assert unknown["ok"] is False and unknown["outcome"] == "unknown_item"
    assert unknown["error_code"] == "UNKNOWN_VERDICT"
    assert "找不到这一笔" in unknown["message"]
    assert "找不到对应结论" in _card_text(updater.calls[-1]["card"])
    assert len(calls) == 0

    invalid_key = handler.handle(_envelope("evt-bad-key", action_value={"action": "confirm", "stay_no": STAY}))
    assert invalid_key["ok"] is False and invalid_key["outcome"] == "invalid_event"
    assert invalid_key["error_code"] == "MISSING_BUSINESS_KEY"
    assert "item_code" in invalid_key["message"] and "audit_batch" in invalid_key["message"]
    assert len(calls) == 0
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "judged"

    # 旧版事件类型不与新版同订：到达也直接忽略，不触碰状态机
    v1 = handler.handle(_envelope("evt-v1", event_type=FORBIDDEN_EVENT_CARD_ACTION_V1))
    assert v1["ok"] is False and v1["outcome"] == "ignored_event"
    assert v1["error_code"] == "UNSUPPORTED_EVENT_TYPE"
    assert len(calls) == 0 and list_transitions(conn, BATCH) == []

    # 缺 event_id 无法去重：明确拒绝
    no_id = handler.handle({
        "header": {"event_type": EVENT_CARD_ACTION},
        "event": {"token": "t", "action": {"tag": "button", "value": build_action_value(
            ACTION_CONFIRM, stay_no=STAY, item_code=ITEM, audit_batch=BATCH)}},
    })
    assert no_id["ok"] is False and no_id["error_code"] == "MISSING_EVENT_ID"

    # 缺 operator：拒绝执行并说明原因
    no_operator = handler.handle(_envelope("evt-no-operator", operator_open_id=""))
    assert no_operator["ok"] is False and no_operator["error_code"] == "MISSING_OPERATOR"
    assert len(calls) == 0 and get_verdict(conn, BATCH, STAY, ITEM)["state"] == "judged"


def test_写回失败时状态不推进且卡片给下一步(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(STAY, ITEM)])
    outbound, calls = _counting_outbound(fail_items={f"{STAY}+{ITEM}"})
    updater = _Updater()
    handler = FeishuCallbackHandler(conn, outbound=outbound, card_updater=updater, now=lambda: "2026-03-15T10:20:00Z")

    failed = handler.handle(_envelope("evt-wb-fail", action=ACTION_CONFIRM))
    assert failed["ok"] is False and failed["outcome"] == "writeback_failed"
    assert failed["error_code"] == "WRITEBACK_REJECTED"
    assert failed["state_after"] == "judged"
    assert len(calls) == 1
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "judged"
    text = _card_text(updater.calls[0]["card"])
    assert "写回失败" in text and "下一步" in text
    # 失败回执留痕：重试同事件 id 回放失败结果；换事件 id 重试可再次出站
    replay = handler.handle(_envelope("evt-wb-fail", action=ACTION_CONFIRM))
    assert replay["event_replayed"] is True and len(calls) == 1
    retried = handler.handle(_envelope("evt-wb-fail-2", action=ACTION_CONFIRM))
    assert retried["outcome"] == "writeback_failed" and len(calls) == 2
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "judged"


# ---------------------------------------------------------------------------
# 3. 长连接：帧编解码 + 重连退避 + 降级
# ---------------------------------------------------------------------------


def test_pbbp2帧编解码往返():
    frame = {
        "seq_id": 123456789,
        "log_id": 987654321,
        "service": 42,
        "method": 1,
        "headers": {"type": "event", "message_id": "om_1", "sum": "3"},
        "payload_encoding": "utf-8",
        "payload_type": "json",
        "payload": json.dumps({"hello": "世界"}, ensure_ascii=False).encode("utf-8"),
        "log_id_new": "log-new-1",
    }
    raw = Pbbp2FrameCodec.encode(frame)
    decoded = Pbbp2FrameCodec.decode(raw)
    assert decoded["seq_id"] == frame["seq_id"]
    assert decoded["log_id"] == frame["log_id"]
    assert decoded["service"] == 42 and decoded["method"] == 1
    assert decoded["headers"] == frame["headers"]
    assert decoded["payload_encoding"] == "utf-8" and decoded["payload_type"] == "json"
    assert json.loads(decoded["payload"].decode("utf-8")) == {"hello": "世界"}
    assert decoded["log_id_new"] == "log-new-1"

    with pytest.raises(ValueError):
        Pbbp2FrameCodec.decode(b"\x08\x80")  # 截断 varint
    with pytest.raises(ValueError):
        Pbbp2FrameCodec.decode(b"\x12\x05abc")  # 长度字段越界


def test_长连接断线自动重连退避并处理回调帧(tmp_path, monkeypatch):
    for key, value in SECRET_ENV.items():
        monkeypatch.setenv(key, value)
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(STAY, ITEM)])
    outbound, calls = _counting_outbound(tickets={f"{STAY}+{ITEM}": "T-WS-0001"})
    updater = _Updater()
    handler = FeishuCallbackHandler(conn, outbound=outbound, card_updater=updater, now=lambda: "2026-03-15T11:00:00Z")

    payload = _envelope("evt-ws-1", action=ACTION_CONFIRM)
    frame_dup = Pbbp2FrameCodec.encode({
        "seq_id": 1, "log_id": 100, "service": 7, "method": 1,
        "headers": {"type": "event", "message_id": "om_1"},
        "payload": json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    })
    frame_again = Pbbp2FrameCodec.encode({
        "seq_id": 2, "log_id": 101, "service": 7, "method": 1,
        "headers": {"type": "event", "message_id": "om_1"},
        "payload": json.dumps(payload, ensure_ascii=False).encode("utf-8"),
    })
    control_frame = Pbbp2FrameCodec.encode({"seq_id": 3, "method": 0, "headers": {"type": "ping"}})

    transports = [_FakeTransport([control_frame, frame_dup, frame_again])]
    endpoint_calls: list = []
    connect_calls: list = []
    sleeps: list[float] = []

    def fake_connect(url, *, ping_interval):
        connect_calls.append({"url": url, "ping_interval": ping_interval})
        if len(connect_calls) == 1:
            raise ConnectionError("首次建连失败")
        return transports[0]

    connection = FeishuLongConnection(
        handler,
        post=_endpoint_post(endpoint_calls),
        connect=fake_connect,
        sleep=sleeps.append,
        backoff=(0.1, 0.2, 0.4),
        max_cycles=2,
    )
    stats = connection.run_forever()

    # 第一次建连失败 → 退避 0.1 秒后重连；第二次成功并收帧，断线后达到 max_cycles 不再睡
    assert [c["ping_interval"] for c in connect_calls] == [30.0, 30.0]
    assert connect_calls[0]["url"].startswith("wss://ws.feishu.test/ws?")
    assert sleeps == [0.1]
    assert stats["connect_failed"] == 1 and stats["connects"] == 1
    assert stats["disconnects"] == 1
    assert stats["cycles"] == 2
    assert stats["decode_errors"] == 0 and stats["errors"] == 0
    assert stats["degraded"] is False

    # 端点只取一次：POST /callback/ws/endpoint，body 带 AppID/AppSecret
    assert len(endpoint_calls) == 1
    assert endpoint_calls[0]["url"] == "https://open.feishu.cn/callback/ws/endpoint"
    assert endpoint_calls[0]["body"] == {"AppID": "cli_test_app", "AppSecret": "test-app-secret-value"}

    # 三帧到达（1 控制帧 + 2 数据帧），同一 event_id 只处理一次
    assert stats["frames"] == 3
    assert stats["events"] == 1
    assert len(calls) == 1 and len(updater.calls) == 1
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "written_back"
    assert transports[0].closed is True

    # 两帧各回一条 pbbp2 ack（同一 event_id 第二次回放首次结果，同样有 toast）；控制帧不回
    sent = transports[0].sent
    assert len(sent) == 2
    ack_frames = [Pbbp2FrameCodec.decode(item) for item in sent]
    assert [f["seq_id"] for f in ack_frames] == [1, 2]
    assert all(f["headers"].get("biz_rt") == "0" for f in ack_frames)
    for f in ack_frames:
        ack_payload = json.loads(f["payload"].decode("utf-8"))
        assert ack_payload["toast"]["type"] == "success"
        assert "T-WS-0001" in ack_payload["toast"]["content"]


def test_连续连接失败按退避序列重试(tmp_path, monkeypatch):
    for key, value in SECRET_ENV.items():
        monkeypatch.setenv(key, value)
    conn = open_store(tmp_path / "state.sqlite3")
    handler = FeishuCallbackHandler(conn, outbound=lambda p: {"ticket_no": "T-1"}, card_updater=_Updater())
    endpoint_calls: list = []
    sleeps: list[float] = []
    attempts = {"n": 0}

    def always_fail(url, *, ping_interval):
        attempts["n"] += 1
        raise OSError("院内网络不通")

    connection = FeishuLongConnection(
        handler,
        post=_endpoint_post(endpoint_calls),
        connect=always_fail,
        sleep=sleeps.append,
        backoff=(0.1, 0.2, 0.4),
        max_cycles=4,
    )
    stats = connection.run_forever()
    assert attempts["n"] == 4
    assert stats["connect_failed"] == 4 and stats["connects"] == 0
    # 退避依次 0.1 / 0.2 / 0.4 / 0.4（封顶最后一个），最后一次不再睡
    assert sleeps == [0.1, 0.2, 0.4]
    assert stats["degraded"] is False
    assert connection.state == "reconnecting"
    assert len(endpoint_calls) == 1

    # 端点取不到（HTTP 500）同样按重试处理
    def failing_post(url, body, headers, timeout):
        return 500, json.dumps({"code": 99, "msg": "gateway down"})

    sleeps.clear()
    conn2 = FeishuLongConnection(
        handler, post=failing_post, connect=always_fail, sleep=sleeps.append,
        backoff=(0.05,), max_cycles=3,
    )
    stats2 = conn2.run_forever()
    assert stats2["connect_failed"] == 3 and stats2["connects"] == 0
    assert sleeps == [0.05, 0.05]


def test_缺依赖时明确报DRIVER_MISSING且可降级(tmp_path, monkeypatch):
    monkeypatch.setattr(feishu, "_load_websocket_connect", lambda: (_ for _ in ()).throw(
        FeishuDependencyError("DRIVER_MISSING", "飞书长连接需要 websockets>=12")
    ))
    env_status = long_connection_availability(env=dict(SECRET_ENV))
    assert env_status["available"] is False
    assert env_status["code"] == "DRIVER_MISSING"
    assert "websockets" in env_status["message"]
    assert env_status["fallback"] == ["reply_command", "cli_confirm"]

    conn = open_store(tmp_path / "state.sqlite3")
    handler = FeishuCallbackHandler(conn, outbound=lambda p: {"ticket_no": "T-1"}, card_updater=_Updater())
    degraded_events: list = []
    waits: list[float] = []
    connection = FeishuLongConnection(
        handler,
        credentials=FeishuCredentials("cli_x", "secret_x", "token_x"),
        connect=None,
        sleep=waits.append,
        on_degraded=degraded_events.append,
    )
    stats = connection.run_forever()
    assert stats["degraded"] is True and stats["degraded_code"] == "DRIVER_MISSING"
    assert stats["fallback"] == ["reply_command", "cli_confirm"]
    assert stats["sleeps"] == [] and stats["cycles"] == 0
    assert waits == []
    assert connection.state == "unavailable"
    assert degraded_events and degraded_events[0]["code"] == "DRIVER_MISSING"
    assert "降级" in degraded_events[0]["hint"]


def test_长连接不可用降级且回复指令与CLI确认状态机一致(tmp_path, monkeypatch):
    # 1) 环境里没有飞书凭据：可用性明确报 MISSING_CREDENTIAL，不静默指向 mock
    for key in ("CF_FEISHU_APP_ID", "CF_FEISHU_APP_SECRET", "CF_FEISHU_BOT_TOKEN", "CF_FEISHU_BASE_URL"):
        monkeypatch.delenv(key, raising=False)
    status = long_connection_availability(dependency_check=lambda: True)
    assert status["available"] is False and status["code"] == "MISSING_CREDENTIAL"
    assert status["fallback"] == ["reply_command", "cli_confirm"]

    conn_a = open_store(tmp_path / "degraded.sqlite3")
    handler = FeishuCallbackHandler(conn_a, outbound=lambda p: {"ticket_no": "T-1"}, card_updater=_Updater())
    degraded_events: list = []
    connection = FeishuLongConnection(handler, sleep=lambda s: None, on_degraded=degraded_events.append)
    stats = connection.run_forever()
    assert stats["degraded"] is True and stats["degraded_code"] == "MISSING_CREDENTIAL"
    assert stats["sleeps"] == [] and degraded_events[0]["code"] == "MISSING_CREDENTIAL"

    # 2) 同一起点、同一动作：卡片回调（飞书长连接入口）与 CLI 确认（降级兜底 / 回复指令共用 cli_confirm）
    conn_card = open_store(tmp_path / "card_confirm.sqlite3")
    conn_cli = open_store(tmp_path / "cli_confirm.sqlite3")
    for c in (conn_card, conn_cli):
        _seed(c, [_verdict(STAY, ITEM)])
    outbound, calls = _counting_outbound(tickets={f"{STAY}+{ITEM}": "T-9001"})
    card_handler = FeishuCallbackHandler(
        conn_card, outbound=outbound, card_updater=_Updater(),
        operator_resolver=lambda e: "OP1001", now=lambda: "2026-03-15T12:00:00Z",
    )
    card_result = card_handler.handle(_envelope("evt-degrade-confirm", action=ACTION_CONFIRM))
    assert card_result["ok"] is True and len(calls) == 1
    cli_result = cli_confirm(
        conn_cli, BATCH, STAY, ITEM, operator="OP1001", decision="confirm",
        explanation=None, now="2026-03-15T12:00:00Z",
    )
    assert cli_result["to_state"] == "confirmed"

    card_transitions = list_transitions(conn_card, BATCH)
    cli_transitions = list_transitions(conn_cli, BATCH)
    # 第一步 judged → confirmed 的操作者、前后状态与确认记录完全一致
    assert (card_transitions[0]["from_state"], card_transitions[0]["to_state"], card_transitions[0]["operator"]) == (
        cli_transitions[0]["from_state"], cli_transitions[0]["to_state"], cli_transitions[0]["operator"]
    ) == ("judged", "confirmed", "OP1001")
    card_conf = list_confirmations(conn_card, BATCH)[0]
    cli_conf = list_confirmations(conn_cli, BATCH)[0]
    assert (card_conf["decision"], card_conf["confirmed_by"]) == (cli_conf["decision"], cli_conf["confirmed_by"]) == (
        "confirmed", "OP1001",
    )
    # 卡片入口确认后继续幂等写回 → written_back；CLI 兜底只推进到 confirmed（写回由写回出口按同一幂等键完成）
    assert get_verdict(conn_card, BATCH, STAY, ITEM)["state"] == "written_back"
    assert get_verdict(conn_cli, BATCH, STAY, ITEM)["state"] == "confirmed"
    assert [(t["from_state"], t["to_state"]) for t in card_transitions[1:]] == [("confirmed", "written_back")]

    # 3) 退回路径：卡片退回与 CLI 退回（回复指令「退回 N」同入口）状态机轨迹完全一致
    conn_card_r = open_store(tmp_path / "card_reject.sqlite3")
    conn_cli_r = open_store(tmp_path / "cli_reject.sqlite3")
    for c in (conn_card_r, conn_cli_r):
        _seed(c, [_verdict(STAY, ITEM)])
    outbound_r, calls_r = _counting_outbound()
    card_handler_r = FeishuCallbackHandler(
        conn_card_r, outbound=outbound_r, card_updater=_Updater(),
        operator_resolver=lambda e: "OP1001", now=lambda: "2026-03-15T12:05:00Z",
    )
    card_reject = card_handler_r.handle(_envelope("evt-degrade-reject", action=ACTION_REJECT))
    assert card_reject["ok"] is True and len(calls_r) == 0
    cli_reject = cli_confirm(
        conn_cli_r, BATCH, STAY, ITEM, operator="OP1001", decision="reject",
        explanation="卡片退回", now="2026-03-15T12:05:00Z",
    )
    assert cli_reject["to_state"] == "rejected"
    assert [
        (t["from_state"], t["to_state"], t["operator"]) for t in list_transitions(conn_card_r, BATCH)
    ] == [
        (t["from_state"], t["to_state"], t["operator"]) for t in list_transitions(conn_cli_r, BATCH)
    ] == [("judged", "rejected", "OP1001")]
    assert get_verdict(conn_card_r, BATCH, STAY, ITEM)["state"] == "rejected"
    assert get_verdict(conn_cli_r, BATCH, STAY, ITEM)["state"] == "rejected"
    assert list_receipts(conn_card_r, BATCH) == []


# ---------------------------------------------------------------------------
# 4. 源码纪律
# ---------------------------------------------------------------------------


def test_飞书通道源码不含凭据字面量与预留桩():
    import re

    source_dir = os.path.join(PROJECT_ROOT, "fee_audit", "im")
    suspicious = [
        re.compile(r"NotImplementedError"),
        re.compile(r"AKIA[0-9A-Z]{8,}"),
        re.compile(r"cli_[0-9a-f]{8,}"),
        re.compile(r"secret\s*=\s*['\"][^'\"]{8,}['\"]"),
    ]
    files = [name for name in os.listdir(source_dir) if name.endswith(".py")]
    assert "feishu.py" in files and "dedup.py" in files
    for name in files:
        with open(os.path.join(source_dir, name), encoding="utf-8") as handle:
            text = handle.read()
        for pattern in suspicious:
            assert pattern.search(text) is None, f"{name} 命中可疑模式 {pattern.pattern}"
        # 凭据只从环境变量读：环境变量名出现，真实凭据赋值不出现
    with open(os.path.join(source_dir, "feishu.py"), encoding="utf-8") as handle:
        feishu_source = handle.read()
    for env_name in ("CF_FEISHU_APP_ID", "CF_FEISHU_APP_SECRET", "CF_FEISHU_BOT_TOKEN"):
        assert env_name in feishu_source
    assert "os.environ" in feishu_source
    # 未导入 websockets 时不崩（延迟导入）；源码顶层无 websockets import
    assert "from websockets" not in feishu_source.split("def _load_websocket_connect")[0]
