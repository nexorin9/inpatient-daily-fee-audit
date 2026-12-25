"""任务 41：企业微信自建应用模板卡片 + 群机器人单向推送（脱网替身验证协议字段）。"""

from __future__ import annotations

import json
import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.im import feishu, wecom_app, wecom_webhook  # noqa: E402
from fee_audit.im.actions import CardActionExecutor  # noqa: E402
from fee_audit.im.dedup import EVENT_DEDUP_TABLE  # noqa: E402
from fee_audit.im.feishu import CardTokenLimiter, FeishuCallbackHandler  # noqa: E402
from fee_audit.im.wecom_app import (  # noqa: E402
    EVENT_TEMPLATE_CARD,
    RESPONSE_CODE_TTL_SECONDS,
    ResponseCodeLimiter,
    WeComAPIError,
    WeComCardCallbackHandler,
    WeComConfigError,
    WeComCredentials,
    WeComEventError,
    WeComResponseCodeError,
    bind_template_card,
    build_button_key,
    build_wecom_result_card,
    fetch_access_token,
    parse_button_key,
    parse_template_card_event,
    resolve_app_credentials,
    send_template_card,
    update_template_card,
)
from fee_audit.im.wecom_webhook import (  # noqa: E402
    PUSH_METHODS,
    WeComWebhookClient,
    WeComWebhookError,
    format_daily_report,
    mask_webhook_url,
    resolve_webhook_url,
)
from fee_audit.report.logging import mask_stay_no  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    get_batch,
    get_verdict,
    list_confirmations,
    list_receipts,
    list_transitions,
    open_store,
    save_batch,
    save_verdicts,
    table_names,
)
from fee_audit.writeback.his_client import WritebackError  # noqa: E402

BATCH = "batch_20260315"
STAY = "S2026-0001"
ITEM = "ZL0010"

WECOM_ENV = {
    "CF_WECOM_CORP_ID": "ww_test_corp",
    "CF_WECOM_SECRET": "test-wecom-secret-value",
    "CF_WECOM_AGENT_ID": "1000002",
    "CF_WECOM_CARD_TOKEN": "preissued-card-token",
    "CF_WECOM_WEBHOOK_URL": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-webhook-key",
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


def _button_card():
    return {
        "card_type": "button_interaction",
        "main_title": {"title": "差 3 天", "desc": "计费 12 天 / 可计 9 天"},
        "sub_title_text": "本批 1 笔违规，待确认",
        "task_id": "task_card_1",
        "button_list": [
            {"text": "确认并写回", "style": 1, "key": "confirm"},
            {"text": "退回", "style": 2, "key": "reject"},
        ],
    }


def _counting_outbound(*, tickets=None):
    calls: list[dict] = []

    def outbound(payload):
        calls.append(dict(payload))
        key = f"{payload['stay_no']}+{payload['item_code']}"
        ticket = (tickets or {}).get(key, f"T-{len(calls):04d}")
        return {"ticket_no": ticket, "http_status": 201}

    return outbound, calls


class _CardUpdater:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, response_code, card, userids, agentid):
        self.calls.append({
            "response_code": response_code,
            "card": card,
            "userids": userids,
            "agentid": agentid,
        })
        return {"ok": True}


def _fake_http(captured: list, *, token="tok_from_secret", send_error=None, update_error=None):
    def http(method, url, *, params=None, json_body=None, headers=None, timeout=None):
        captured.append({"method": method, "url": url, "params": params, "json": json_body, "timeout": timeout})
        if "gettoken" in url:
            return 200, json.dumps({"errcode": 0, "errmsg": "ok", "access_token": token, "expires_in": 7200})
        if "message/send" in url:
            if send_error is not None:
                return 200, json.dumps(send_error)
            return 200, json.dumps({"errcode": 0, "errmsg": "ok", "msgid": "msgid_001"})
        if "update_template_card" in url:
            if update_error is not None:
                return 200, json.dumps(update_error)
            return 200, json.dumps({"errcode": 0, "errmsg": "ok"})
        return 404, json.dumps({"errcode": 404, "errmsg": "not found"})

    return http


def _xml_event(
    event_key: str,
    *,
    task_id: str = "task_1",
    response_code: str = "rc-1",
    event: str = EVENT_TEMPLATE_CARD,
    from_user: str = "zhangsan",
    agent_id: str = "1000002",
    card_type: str = "button_interaction",
):
    return (
        "<xml>"
        "<ToUserName><![CDATA[ww_test_corp]]></ToUserName>"
        f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
        "<CreateTime>1742000000</CreateTime>"
        "<MsgType><![CDATA[event]]></MsgType>"
        f"<Event><![CDATA[{event}]]></Event>"
        f"<EventKey><![CDATA[{event_key}]]></EventKey>"
        f"<TaskId><![CDATA[{task_id}]]></TaskId>"
        f"<ResponseCode><![CDATA[{response_code}]]></ResponseCode>"
        f"<CardType><![CDATA[{card_type}]]></CardType>"
        f"<AgentID>{agent_id}</AgentID>"
        "</xml>"
    )


def _card_text(card: dict) -> str:
    parts = [card.get("main_title", {}).get("title", ""), card.get("main_title", {}).get("desc", "")]
    parts.append(card.get("sub_title_text", ""))
    for item in card.get("horizontal_content_list", []) or []:
        parts.append(f"{item.get('keyname', '')}：{item.get('value', '')}")
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# 1. 自建应用：发送 / 更新协议字段
# ---------------------------------------------------------------------------


def test_发送模板卡片走message_send并绑定按钮业务键():
    captured: list = []
    creds = resolve_app_credentials(WECOM_ENV)
    card = _button_card()
    bound = bind_template_card(card, stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    result = send_template_card(creds, "zhangsan", bound, http=_fake_http(captured), timeout=4.0)

    assert result["ok"] is True and result["msgid"] == "msgid_001"
    assert len(captured) == 1
    sent = captured[0]
    assert sent["method"] == "POST"
    assert sent["url"] == "https://qyapi.weixin.qq.com/cgi-bin/message/send"
    assert sent["params"] == {"access_token": "preissued-card-token"}
    assert sent["timeout"] == 4.0
    body = sent["json"]
    assert body["touser"] == "zhangsan"
    assert body["msgtype"] == "template_card"
    assert body["agentid"] == 1000002
    buttons = body["template_card"]["button_list"]
    confirm_key = parse_button_key(buttons[0]["key"])
    reject_key = parse_button_key(buttons[1]["key"])
    assert (confirm_key.action, confirm_key.stay_no, confirm_key.item_code, confirm_key.audit_batch) == (
        "confirm", STAY, ITEM, BATCH,
    )
    assert (reject_key.action, reject_key.stay_no, reject_key.item_code, reject_key.audit_batch) == (
        "reject", STAY, ITEM, BATCH,
    )
    # 深拷贝：原卡片 key 不被改写
    assert [b["key"] for b in card["button_list"]] == ["confirm", "reject"]

    # 未配置 CF_WECOM_CARD_TOKEN：用 corpid+corpsecret 调 gettoken 换 access_token
    captured.clear()
    creds_no_token = WeComCredentials("ww_test_corp", "test-wecom-secret-value", "1000002", None)
    result2 = send_template_card(creds_no_token, "zhangsan", bound, http=_fake_http(captured, token="tok_exchanged"))
    assert result2["ok"] is True
    assert len(captured) == 2
    token_call, send_call = captured
    assert token_call["method"] == "GET"
    assert token_call["url"].endswith("/cgi-bin/gettoken")
    assert token_call["params"] == {"corpid": "ww_test_corp", "corpsecret": "test-wecom-secret-value"}
    assert send_call["params"] == {"access_token": "tok_exchanged"}
    assert fetch_access_token(creds_no_token, http=_fake_http([]))["expires_in"] == 7200

    # 缺凭据 / 脱敏 / 非法 agentid / 接口错误码
    with pytest.raises(WeComConfigError) as missing:
        resolve_app_credentials({})
    assert missing.value.code == "MISSING_CREDENTIAL"
    assert "CF_WECOM_CORP_ID" in str(missing.value)
    assert "test-wecom-secret-value" not in repr(creds)
    assert "preissued-card-token" not in repr(creds)

    bad_agent = WeComCredentials("ww_test_corp", "secret-x", "not-a-number", "tok")
    with pytest.raises(WeComConfigError) as invalid_agent:
        send_template_card(bad_agent, "zhangsan", bound, http=_fake_http([]))
    assert invalid_agent.value.code == "INVALID_AGENT_ID"

    with pytest.raises(WeComAPIError) as api_error:
        send_template_card(
            creds, "zhangsan", bound,
            http=_fake_http([], send_error={"errcode": 40056, "errmsg": "invalid agentid"}),
        )
    assert api_error.value.code == "WECOM_API_ERROR"
    assert api_error.value.api_code == 40056


def test_按钮key绑定与解析():
    card = _button_card()
    bound = bind_template_card(card, stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    key = bound["button_list"][0]["key"]
    assert isinstance(key, str) and " " not in key  # 紧凑 JSON 字符串
    parsed = parse_button_key(key)
    assert parsed.action == "confirm" and parsed.stay_no == STAY

    # jump_list 形式同样支持绑定
    notice = {
        "card_type": "text_notice",
        "main_title": {"title": "差 3 天"},
        "jump_list": [{"type": 0, "text": "确认", "key": "confirm"}, {"type": 0, "text": "退回", "key": "secondary"}],
    }
    bound_notice = bind_template_card(notice, stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    assert parse_button_key(bound_notice["jump_list"][0]["key"]).action == "confirm"
    assert parse_button_key(bound_notice["jump_list"][1]["key"]).action == "reject"
    assert notice["jump_list"][0]["key"] == "confirm"

    with pytest.raises(WeComEventError) as bad_json:
        parse_button_key("{broken")
    assert bad_json.value.code == "INVALID_ACTION_VALUE"
    with pytest.raises(WeComEventError) as missing_field:
        parse_button_key('{"action":"confirm","stay_no":"S1"}')
    assert missing_field.value.code == "MISSING_BUSINESS_KEY"
    with pytest.raises(WeComEventError) as unknown_action:
        parse_button_key(json.dumps({"action": "approve", "stay_no": "S1", "item_code": "X", "audit_batch": "B"}))
    assert unknown_action.value.code == "UNKNOWN_ACTION"

    resolved_key = build_button_key("reject", stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    assert parse_button_key(resolved_key).action == "reject"


def test_更新模板卡片用response_code且一次有效72小时():
    captured: list = []
    creds = resolve_app_credentials(WECOM_ENV)
    clock = {"t": 1000.0}
    limiter = ResponseCodeLimiter(clock=lambda: clock["t"])
    card = build_wecom_result_card(
        {
            "ok": True,
            "outcome": "written_back",
            "message": "已确认并写回，回执号 T-1",
            "batch_id": BATCH,
            "state_before": "judged",
            "state_after": "written_back",
            "ticket_no": "T-1",
            "operator": "zhangsan",
            "timestamp": "2026-03-15T10:00:00Z",
        },
        {"stay_no": STAY, "item_code": ITEM, "verdict": "违规",
         "payload": {"item_name": "压疮护理", "billed_days": 12, "billable_days": 9, "diff_days": 3}},
    )
    result = update_template_card(
        creds, "rc-1", card, userids=["zhangsan"], http=_fake_http(captured),
        agent_id="1000002", limiter=limiter,
    )
    assert result["ok"] is True
    sent = captured[0]
    assert sent["method"] == "POST"
    assert sent["url"] == "https://qyapi.weixin.qq.com/cgi-bin/message/update_template_card"
    assert sent["params"] == {"access_token": "preissued-card-token"}
    assert sent["json"]["userids"] == ["zhangsan"]
    assert sent["json"]["agentid"] == 1000002
    assert sent["json"]["response_code"] == "rc-1"
    assert sent["json"]["template_card"] == card

    # response_code 只能使用一次
    with pytest.raises(WeComResponseCodeError) as exhausted:
        update_template_card(
            creds, "rc-1", card, userids=["zhangsan"], http=_fake_http([]), limiter=limiter,
        )
    assert exhausted.value.code == "RESPONSE_CODE_EXHAUSTED"

    # 72 小时有效期
    limiter.register("rc-old", now=1000.0)
    clock["t"] = 1000.0 + RESPONSE_CODE_TTL_SECONDS + 1
    with pytest.raises(WeComResponseCodeError) as expired:
        update_template_card(
            creds, "rc-old", card, userids=["zhangsan"], http=_fake_http([]), limiter=limiter,
        )
    assert expired.value.code == "RESPONSE_CODE_EXPIRED"

    with pytest.raises(WeComResponseCodeError) as missing_code:
        update_template_card(creds, "", card, userids=["zhangsan"], http=_fake_http([]))
    assert missing_code.value.code == "MISSING_RESPONSE_CODE"
    with pytest.raises(WeComResponseCodeError) as missing_userids:
        update_template_card(creds, "rc-x", card, userids=[], http=_fake_http([]))
    assert missing_userids.value.code == "USERIDS_REQUIRED"
    with pytest.raises(WeComAPIError) as update_error:
        update_template_card(
            creds, "rc-y", card, userids=["zhangsan"],
            http=_fake_http([], update_error={"errcode": 42001, "errmsg": "response_code expired"}),
        )
    assert update_error.value.code == "WECOM_API_ERROR" and update_error.value.api_code == 42001


# ---------------------------------------------------------------------------
# 2. 模板卡片回调：解析 / 去重 / 共用状态机
# ---------------------------------------------------------------------------


def test_模板卡片回调解析XML与键值映射():
    event_key = build_button_key("confirm", stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    xml = _xml_event(event_key, task_id="task_abc", response_code="rc_xyz", from_user="zhangsan")
    parsed = parse_template_card_event(xml)
    assert parsed.event_type == EVENT_TEMPLATE_CARD
    assert parsed.event_key == event_key
    assert parsed.task_id == "task_abc"
    assert parsed.response_code == "rc_xyz"
    assert parsed.card_type == "button_interaction"
    assert parsed.from_user == "zhangsan"
    assert parsed.agent_id == "1000002"
    assert parsed.dedup_id == event_key + "|" + "task_abc"
    assert parse_button_key(parsed.event_key).stay_no == STAY

    # JSON 映射（小写键）同样可解析
    from_map = parse_template_card_event({
        "event": EVENT_TEMPLATE_CARD,
        "event_key": event_key,
        "task_id": "task_abc",
        "response_code": "rc_xyz",
        "card_type": "button_interaction",
        "from_user": "lisi",
        "agent_id": "1000002",
    })
    assert from_map.dedup_id == parsed.dedup_id and from_map.from_user == "lisi"

    with pytest.raises(WeComEventError) as bad_xml:
        parse_template_card_event("<xml><Event>")
    assert bad_xml.value.code == "INVALID_EVENT"
    with pytest.raises(WeComEventError) as no_event:
        parse_template_card_event({"FromUserName": "zhangsan"})
    assert no_event.value.code == "INVALID_EVENT"
    with pytest.raises(WeComEventError) as no_key:
        parse_template_card_event({"Event": EVENT_TEMPLATE_CARD, "TaskId": "t1"})
    assert no_key.value.code == "MISSING_EVENT_KEY"
    other = parse_template_card_event({"Event": "change_external_contact", "FromUserName": "zhangsan"})
    assert other.event_type == "change_external_contact"


def test_模板卡片确认走同一状态机并更新卡片(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [
        _verdict(STAY, ITEM),
        _verdict("S2026-0002", "HL0040"),
        _verdict(
            "S2026-0003", "ZL0020", verdict="不可判定", state="undetermined",
            reject_reason="caliber_missing", basis_ref=None,
        ),
    ])
    outbound, calls = _counting_outbound(tickets={f"{STAY}+{ITEM}": "T-WECOM-0001"})
    updater = _CardUpdater()
    handler = WeComCardCallbackHandler(
        conn, outbound=outbound, card_updater=updater, now=lambda: "2026-03-15T13:00:00Z",
    )

    confirm_key = build_button_key("confirm", stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    result = handler.handle(_xml_event(confirm_key, task_id="t1", response_code="rc-1", from_user="zhangsan"))
    assert result["ok"] is True and result["outcome"] == "written_back"
    assert result["ticket_no"] == "T-WECOM-0001"
    assert result["operator"] == "zhangsan"
    assert result["state_before"] == "judged" and result["state_after"] == "written_back"
    assert result["card_updated"] is True and result["card_update_error"] is None
    assert result["response"] == {"errcode": 0, "errmsg": "ok"}
    assert len(calls) == 1 and calls[0]["stay_no"] == STAY
    assert calls[0]["audit_batch"] == BATCH and calls[0]["confirmed_by"] == "zhangsan"
    assert [(t["from_state"], t["to_state"], t["operator"]) for t in list_transitions(conn, BATCH)] == [
        ("judged", "confirmed", "zhangsan"),
        ("confirmed", "written_back", "zhangsan"),
    ]
    assert list_confirmations(conn, BATCH)[0]["decision"] == "confirmed"
    assert list_receipts(conn, BATCH)[0]["ticket_no"] == "T-WECOM-0001"

    # 卡片通过 response_code 更新为完整新 template_card（text_notice，无按钮）
    assert len(updater.calls) == 1
    update_call = updater.calls[0]
    assert update_call["response_code"] == "rc-1"
    assert update_call["userids"] == ["zhangsan"]
    assert update_call["agentid"] == "1000002"
    new_card = update_call["card"]
    assert new_card["card_type"] == "text_notice"
    text = _card_text(new_card)
    assert "已确认并写回" in text
    assert "T-WECOM-0001" in text
    assert mask_stay_no(STAY) in text and STAY not in text
    assert "judged → written_back" in text
    assert "button_list" not in new_card

    # 退回：不写回、不产生回执
    reject_key = build_button_key("reject", stay_no="S2026-0002", item_code="HL0040", audit_batch=BATCH)
    rejected = handler.handle(_xml_event(reject_key, task_id="t2", response_code="rc-2", from_user="lisi"))
    assert rejected["ok"] is True and rejected["outcome"] == "rejected"
    assert rejected["state_after"] == "rejected" and len(calls) == 1
    assert get_verdict(conn, BATCH, "S2026-0002", "HL0040")["state"] == "rejected"
    assert "已退回" in _card_text(updater.calls[-1]["card"])

    # 不可判定：确认被拒、状态不变、写 transition_rejected 审计
    undetermined_key = build_button_key("confirm", stay_no="S2026-0003", item_code="ZL0020", audit_batch=BATCH)
    blocked = handler.handle(_xml_event(undetermined_key, task_id="t3", response_code="rc-3", from_user="wangwu"))
    assert blocked["ok"] is False and blocked["outcome"] == "blocked"
    assert blocked["error_code"] == "UNDETERMINED_NOT_CONFIRMABLE"
    assert blocked["state_after"] == "undetermined"
    assert get_verdict(conn, BATCH, "S2026-0003", "ZL0020")["state"] == "undetermined"
    assert len(calls) == 1
    assert "操作被拒" in _card_text(updater.calls[-1]["card"])
    assert len(updater.calls) == 3
    assert "transition_rejected" in [a["action"] for a in __import__("fee_audit.state.store", fromlist=["replay_audit"]).replay_audit(conn, BATCH)]


def test_EventKey与TaskId幂等去重(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(STAY, ITEM), _verdict("S2026-0002", "HL0040")])
    outbound, calls = _counting_outbound(tickets={f"{STAY}+{ITEM}": "T-DEDUP-1"})
    updater = _CardUpdater()
    handler = WeComCardCallbackHandler(conn, outbound=outbound, card_updater=updater)
    assert EVENT_DEDUP_TABLE in table_names(conn)

    confirm_key = build_button_key("confirm", stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    payload = _xml_event(confirm_key, task_id="task-1", response_code="rc-1")
    first = handler.handle(payload)
    assert first["ok"] is True and first["outcome"] == "written_back" and first["event_replayed"] is False
    assert len(calls) == 1 and len(updater.calls) == 1

    # 同一 EventKey+TaskId 重投（换 response_code 也仍是同一事件）：回放首次结果，不重复写回
    second = handler.handle(_xml_event(confirm_key, task_id="task-1", response_code="rc-9"))
    assert second["event_replayed"] is True and second["replayed"] is True
    assert second["outcome"] == first["outcome"] == "written_back"
    assert second["ticket_no"] == first["ticket_no"] == "T-DEDUP-1"
    assert len(calls) == 1 and len(updater.calls) == 1
    assert len(list_transitions(conn, BATCH)) == 2 and len(list_receipts(conn, BATCH)) == 1

    # 换一个处理器实例（重启）仍从 im_event_dedup 回放
    handler2 = WeComCardCallbackHandler(conn, outbound=outbound, card_updater=updater)
    third = handler2.handle(payload)
    assert third["event_replayed"] is True and third["ticket_no"] == "T-DEDUP-1"
    assert len(calls) == 1 and len(updater.calls) == 1

    # 新 TaskId 同按钮（新一次交互）→ 幂等回执，返回首次回执号且不再出站
    fourth = handler.handle(_xml_event(confirm_key, task_id="task-2", response_code="rc-2"))
    assert fourth["ok"] is True and fourth["outcome"] == "duplicate"
    assert fourth["ticket_no"] == "T-DEDUP-1" and fourth["outbound_calls"] == 0
    assert len(calls) == 1 and len(updater.calls) == 2
    assert "此前已确认并写回" in _card_text(updater.calls[-1]["card"])


def test_飞书与企微确认动作写入同一状态机且落库一致(tmp_path):
    conn_feishu = open_store(tmp_path / "feishu.sqlite3")
    conn_wecom = open_store(tmp_path / "wecom.sqlite3")
    for conn in (conn_feishu, conn_wecom):
        _seed(conn, [_verdict(STAY, ITEM), _verdict("S2026-0002", "HL0040")])
    tickets = {f"{STAY}+{ITEM}": "T-SAME-0001"}

    feishu_out, feishu_calls = _counting_outbound(tickets=tickets)
    wecom_out, wecom_calls = _counting_outbound(tickets=tickets)
    feishu_handler = FeishuCallbackHandler(
        conn_feishu, outbound=feishu_out, card_updater=lambda t, c, o: {"ok": True},
        operator_resolver=lambda e: "OP1001", now=lambda: "2026-03-15T14:00:00Z",
    )
    wecom_handler = WeComCardCallbackHandler(
        conn_wecom, outbound=wecom_out, card_updater=lambda rc, c, u, a: {"ok": True},
        operator_resolver=lambda e: "OP1001", now=lambda: "2026-03-15T14:00:00Z",
    )
    feishu_confirm_key = feishu.build_action_value("confirm", stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    feishu_result = feishu_handler.handle({
        "schema": "2.0",
        "header": {"event_id": "evt-parity-1", "event_type": feishu.EVENT_CARD_ACTION},
        "event": {
            "operator": {"open_id": "ou_1"},
            "token": "card-token-1",
            "action": {"tag": "button", "value": feishu_confirm_key},
            "context": {"open_chat_id": "oc_1", "open_message_id": "om_1"},
        },
    })
    wecom_event_key = build_button_key("confirm", stay_no=STAY, item_code=ITEM, audit_batch=BATCH)
    wecom_result = wecom_handler.handle(_xml_event(wecom_event_key, task_id="task-p1", response_code="rc-p1"))

    assert feishu_result["ok"] is True and wecom_result["ok"] is True
    assert feishu_result["outcome"] == wecom_result["outcome"] == "written_back"
    assert feishu_result["ticket_no"] == wecom_result["ticket_no"] == "T-SAME-0001"
    assert get_verdict(conn_feishu, BATCH, STAY, ITEM)["state"] == get_verdict(conn_wecom, BATCH, STAY, ITEM)["state"] == "written_back"

    def _trail(conn):
        return [
            (t["from_state"], t["to_state"], t["operator"]) for t in list_transitions(conn, BATCH)
        ]

    assert _trail(conn_feishu) == _trail(conn_wecom) == [
        ("judged", "confirmed", "OP1001"),
        ("confirmed", "written_back", "OP1001"),
    ]
    feishu_conf = list_confirmations(conn_feishu, BATCH)[0]
    wecom_conf = list_confirmations(conn_wecom, BATCH)[0]
    assert (feishu_conf["decision"], feishu_conf["confirmed_by"]) == (
        wecom_conf["decision"], wecom_conf["confirmed_by"]
    ) == ("confirmed", "OP1001")
    feishu_receipt = list_receipts(conn_feishu, BATCH)[0]
    wecom_receipt = list_receipts(conn_wecom, BATCH)[0]
    assert (feishu_receipt["ticket_no"], feishu_receipt["status"], feishu_receipt["idempotency_key"]) == (
        wecom_receipt["ticket_no"], wecom_receipt["status"], wecom_receipt["idempotency_key"]
    )
    # 两笔中只确认了一笔：两边批次状态一致为 partial_writeback
    assert get_batch(conn_feishu, BATCH)["status"] == get_batch(conn_wecom, BATCH)["status"] == "partial_writeback"
    assert len(feishu_calls) == len(wecom_calls) == 1

    # 退回动作一致：不进写回、状态与迁移轨迹相同
    feishu_reject = feishu_handler.handle({
        "schema": "2.0",
        "header": {"event_id": "evt-parity-2", "event_type": feishu.EVENT_CARD_ACTION},
        "event": {
            "operator": {"open_id": "ou_1"},
            "token": "card-token-2",
            "action": {"tag": "button", "value": feishu.build_action_value(
                "reject", stay_no="S2026-0002", item_code="HL0040", audit_batch=BATCH)},
            "context": {"open_chat_id": "oc_1", "open_message_id": "om_1"},
        },
    })
    wecom_reject = wecom_handler.handle(_xml_event(
        build_button_key("reject", stay_no="S2026-0002", item_code="HL0040", audit_batch=BATCH),
        task_id="task-p2", response_code="rc-p2",
    ))
    assert feishu_reject["outcome"] == wecom_reject["outcome"] == "rejected"
    assert _trail(conn_feishu) == _trail(conn_wecom)
    assert get_verdict(conn_feishu, BATCH, "S2026-0002", "HL0040")["state"] == (
        get_verdict(conn_wecom, BATCH, "S2026-0002", "HL0040")["state"]
    ) == "rejected"
    assert len(feishu_calls) == len(wecom_calls) == 1
    assert get_batch(conn_feishu, BATCH)["status"] == get_batch(conn_wecom, BATCH)["status"] == "written_back"


# ---------------------------------------------------------------------------
# 3. 群机器人 webhook：单向推送，不注册任何确认入口
# ---------------------------------------------------------------------------


def test_群机器人webhook只推送告警与日报不注册确认入口():
    captured: list = []

    def fake_http(url, body, timeout):
        captured.append({"url": url, "body": body, "timeout": timeout})
        return 200, json.dumps({"errcode": 0, "errmsg": "ok"})

    client = WeComWebhookClient(
        url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-webhook-key",
        http=fake_http,
        timeout=3.0,
    )
    public_methods = sorted(
        name for name in dir(client)
        if not name.startswith("_") and callable(getattr(client, name))
    )
    assert public_methods == sorted(PUSH_METHODS) == [
        "send_alert", "send_daily_report", "send_markdown", "send_text",
    ]
    forbidden_words = ("confirm", "reject", "handle", "callback", "register", "parse", "update", "verify", "on_")
    for name in public_methods:
        assert not any(word in name.lower() for word in forbidden_words), name
    assert not hasattr(client, "handle_callback") and not hasattr(client, "confirm")

    # 告警（纯文本）
    alert_result = client.send_alert("取数失败", "视图 v_inpatient_daily_fee 缺 fee_date")
    assert alert_result["ok"] is True and alert_result["msgtype"] == "text"
    sent_alert = captured[-1]["body"]
    assert sent_alert["msgtype"] == "text"
    assert "【住院按日计费核查告警】取数失败" in sent_alert["text"]["content"]
    assert "缺 fee_date" in sent_alert["text"]["content"]
    assert captured[-1]["timeout"] == 3.0

    # 日报（markdown）：给出批次、三态数量、写回/回执数、耗时；无确认按钮/患者明文
    summary = {
        "batch_id": BATCH,
        "stay_count": 5,
        "verdict_count": 7,
        "verdict_distribution": {"违规": 3, "合规": 3, "不可判定": 1},
        "writeback_count": 2,
        "tickets_created": 2,
        "elapsed_sec": 3.16,
    }
    report_result = client.send_daily_report(summary)
    assert report_result["ok"] is True and report_result["msgtype"] == "markdown"
    report_body = captured[-1]["body"]
    assert report_body["msgtype"] == "markdown"
    content = report_body["markdown"]["content"]
    assert BATCH in content and "违规 3 · 合规 3 · 不可判定 1" in content
    assert "已写回 2 笔 / 回执 2 张" in content and "3.16s" in content
    assert "仅推送告警与日报" in content
    assert "S2026" not in content
    assert "button" not in json.dumps(report_body, ensure_ascii=False).lower()
    assert format_daily_report(summary) == content

    # 纯文本 / 空文本
    assert client.send_text("hello")["msgtype"] == "text"
    with pytest.raises(WeComWebhookError) as empty_text:
        client.send_text("   ")
    assert empty_text.value.code == "INVALID_ARGUMENT"

    # webhook 失效：明确报错且 key 脱敏
    def bad_http(url, body, timeout):
        return 200, json.dumps({"errcode": 93000, "errmsg": "invalid webhook url"})

    bad_client = WeComWebhookClient(
        url="https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=test-webhook-key", http=bad_http
    )
    with pytest.raises(WeComWebhookError) as webhook_error:
        bad_client.send_alert("测试")
    assert webhook_error.value.code == "WECOM_WEBHOOK_ERROR"
    assert webhook_error.value.errcode == 93000
    assert "key=***" in str(webhook_error.value)
    assert "test-webhook-key" not in str(webhook_error.value)
    assert mask_webhook_url("https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc&x=1").endswith(
        "key=***&x=1"
    )

    # 凭据只从环境变量读；缺 URL / 缺 key / 非法 scheme 明确报错
    with pytest.raises(WeComWebhookError) as missing_url:
        resolve_webhook_url({})
    assert missing_url.value.code == "MISSING_CREDENTIAL"
    assert "CF_WECOM_WEBHOOK_URL" in str(missing_url.value)
    for bad_url in (
        "https://qyapi.weixin.qq.com/cgi-bin/webhook/send",
        "ftp://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=abc",
        "not-a-url",
    ):
        with pytest.raises(WeComWebhookError) as invalid:
            resolve_webhook_url({"CF_WECOM_WEBHOOK_URL": bad_url})
        assert invalid.value.code == "INVALID_WEBHOOK_URL"
    assert resolve_webhook_url({"CF_WECOM_WEBHOOK_URL": WECOM_ENV["CF_WECOM_WEBHOOK_URL"]}) == (
        WECOM_ENV["CF_WECOM_WEBHOOK_URL"]
    )

    # 源码层面：单向推送模块不引用状态机 / 写回 / 回调解析
    source_path = os.path.join(PROJECT_ROOT, "fee_audit", "im", "wecom_webhook.py")
    with open(source_path, encoding="utf-8") as handle:
        source = handle.read()
    for token_name in (
        "confirm_and_write", "StateMachine", "cli_confirm", "template_card_event",
        "response_code", "EventKey", "from fee_audit", "from ..", "fee_audit.state",
        "fee_audit.writeback",
    ):
        assert token_name not in source, token_name


def test_企微通道文件齐全且不触碰确认入口之外的写回():
    im_dir = os.path.join(PROJECT_ROOT, "fee_audit", "im")
    names = set(os.listdir(im_dir))
    assert {"feishu.py", "wecom_app.py", "wecom_webhook.py", "actions.py", "dedup.py", "__init__.py"} <= names

    # 动作执行器是通道共用的唯一实现：落库路径只此一处
    executor = CardActionExecutor
    assert callable(executor)
    with open(os.path.join(im_dir, "actions.py"), encoding="utf-8") as handle:
        actions_source = handle.read()
    assert "confirm_and_write" in actions_source and "confirm_block_reason" in actions_source
    with open(os.path.join(im_dir, "wecom_app.py"), encoding="utf-8") as handle:
        app_source = handle.read()
    # 企微通道不自行直连写回接口，而是复用共用执行器
    assert "confirm_and_write(" not in app_source
    assert "CardActionExecutor" in app_source
    for env_name in (
        "CF_WECOM_CORP_ID", "CF_WECOM_SECRET", "CF_WECOM_AGENT_ID", "CF_WECOM_CARD_TOKEN",
    ):
        assert env_name in app_source
    assert "NotImplementedError" not in app_source and "NotImplementedError" not in actions_source
