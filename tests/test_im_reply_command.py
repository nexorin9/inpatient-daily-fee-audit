"""任务 42：群内回复指令确认 —— 解析容错 + 工号白名单核验 + 可操作提示 + 共用状态机。"""

from __future__ import annotations

import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.im.reply_command import (  # noqa: E402
    AUDIT_REPLY_DENIED,
    WHITELIST_ENV,
    ReplyCommandError,
    ReplyCommandHandler,
    ReplyMessage,
    format_number_hint,
    parse_reply_command,
    parse_whitelist,
    resolve_whitelist,
)
from fee_audit.report.logging import mask_stay_no  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    get_batch,
    get_verdict,
    list_confirmations,
    list_receipts,
    list_transitions,
    open_store,
    replay_audit,
    save_batch,
    save_verdicts,
)

BATCH = "batch_20260315"
S1, S2, S3 = "S2026-0001", "S2026-0002", "S2026-0003"
OP = "OP1001"
NOW = "2026-03-15T15:00:00Z"


# ---------------------------------------------------------------------------
# 夹具与替身
# ---------------------------------------------------------------------------


def _verdict(stay_no: str, item_code: str, *, verdict: str = "违规", state: str = "judged", **overrides):
    record = {
        "stay_no": stay_no,
        "item_code": item_code,
        "item_name": "压疮护理" if item_code in ("ZL0010", "ZL0020") else "特级护理",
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


def _counting_outbound(*, tickets=None):
    calls: list[dict] = []

    def outbound(payload):
        calls.append(dict(payload))
        key = f"{payload['stay_no']}+{payload['item_code']}"
        ticket = (tickets or {}).get(key, f"T-{len(calls):04d}")
        return {"ticket_no": ticket, "http_status": 201}

    return outbound, calls


def _handler(conn, *, whitelist=("OP1001",), tickets=None):
    outbound, calls = _counting_outbound(tickets=tickets)
    handler = ReplyCommandHandler(
        conn, whitelist=set(whitelist), outbound=outbound, now=lambda: NOW,
    )
    return handler, calls


# ---------------------------------------------------------------------------
# 1. 指令解析
# ---------------------------------------------------------------------------


def test_回复指令解析容忍全角数字与夹带文本():
    assert parse_reply_command("确认 12").action == "confirm"
    assert parse_reply_command("确认 12").item_no == 12
    assert parse_reply_command("退回12").action == "reject"
    assert parse_reply_command("退回12").item_no == 12
    assert parse_reply_command("查 3").action == "query"
    assert parse_reply_command("查 3").item_no == 3
    assert parse_reply_command("查询 2").action == "query" and parse_reply_command("查询 2").item_no == 2

    # 全角数字 / 全角空格 / 全角冒号 / 夹带文本
    full_width = parse_reply_command("确认　１２")
    assert (full_width.action, full_width.item_no) == ("confirm", 12)
    embedded = parse_reply_command("@机器人 王老师，请帮忙确认第 7 笔，谢谢！")
    assert (embedded.action, embedded.item_no) == ("confirm", 7)
    assert embedded.matched_text
    reject_full = parse_reply_command("＠审核岗 退回 ５ 号")
    assert (reject_full.action, reject_full.item_no) == ("reject", 5)
    query_embedded = parse_reply_command("麻烦查第3号")
    assert (query_embedded.action, query_embedded.item_no) == ("query", 3)
    colon = parse_reply_command("确认: 9")
    assert (colon.action, colon.item_no) == ("confirm", 9)
    # 重复同一指令不算歧义
    repeated = parse_reply_command("确认 1，确认 1")
    assert (repeated.action, repeated.item_no) == ("confirm", 1)

    with pytest.raises(ReplyCommandError) as ambiguous:
        parse_reply_command("确认 1 退回 2")
    assert ambiguous.value.code == "AMBIGUOUS_COMMAND"
    assert "确认 1" in str(ambiguous.value) and "reject 2" in str(ambiguous.value)

    with pytest.raises(ReplyCommandError) as missing_number:
        parse_reply_command("确认")
    assert missing_number.value.code == "TARGET_MISSING"
    assert "确认 N" in str(missing_number.value)
    with pytest.raises(ReplyCommandError) as non_numeric:
        parse_reply_command("确认 abc")
    assert non_numeric.value.code == "TARGET_MISSING"
    with pytest.raises(ReplyCommandError) as intent_only:
        parse_reply_command("我确认一下这个事情")
    assert intent_only.value.code == "TARGET_MISSING"

    with pytest.raises(ReplyCommandError) as zero:
        parse_reply_command("确认 0")
    assert zero.value.code == "INVALID_ITEM_NO"
    with pytest.raises(ReplyCommandError) as chat:
        parse_reply_command("今天天气不错，大家辛苦了")
    assert chat.value.code == "NO_COMMAND"
    with pytest.raises(ReplyCommandError) as empty:
        parse_reply_command("   ")
    assert empty.value.code == "EMPTY_MESSAGE"


def test_工号白名单解析与未配置fail_closed():
    assert parse_whitelist(" OP1001, OP1002；OP1003\nOP1004 ") == {
        "OP1001", "OP1002", "OP1003", "OP1004",
    }
    assert parse_whitelist("") == frozenset() and parse_whitelist(None) == frozenset()
    assert resolve_whitelist({}) == frozenset()
    assert resolve_whitelist({WHITELIST_ENV: "OP1；OP2"}) == {"OP1", "OP2"}

    conn = open_store(":memory:")
    handler = ReplyCommandHandler(conn, whitelist=" OP1001，OP1002 ")
    assert handler.whitelist == {"OP1001", "OP1002"}


# ---------------------------------------------------------------------------
# 2. 合法确认 / 查 / 全角确认
# ---------------------------------------------------------------------------


def test_合法确认写回并支持查与全角数字(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(S1, "ZL0010"), _verdict(S2, "HL0040")])
    handler, calls = _handler(
        conn, whitelist=("OP1001",), tickets={f"{S1}+ZL0010": "T-R-0001", f"{S2}+HL0040": "T-R-0002"},
    )

    confirmed = handler.handle(
        ReplyMessage(text="王老师，请确认 1，谢谢", sender_id=OP, message_id="m-1", chat_id="oc_group")
    )
    assert confirmed["ok"] is True and confirmed["handled"] is True
    assert confirmed["outcome"] == "written_back"
    assert confirmed["action"] == "confirm" and confirmed["item_no"] == 1
    assert confirmed["stay_no"] == S1 and confirmed["item_code"] == "ZL0010"
    assert confirmed["ticket_no"] == "T-R-0001"
    assert confirmed["state_before"] == "judged" and confirmed["state_after"] == "written_back"
    assert confirmed["operator"] == OP
    reply = confirmed["reply"]
    assert "已确认并写回" in reply and "T-R-0001" in reply
    assert mask_stay_no(S1) in reply and S1 not in reply
    assert "压疮护理（ZL0010）" in reply
    assert len(calls) == 1
    assert calls[0]["stay_no"] == S1 and calls[0]["item_code"] == "ZL0010"
    assert calls[0]["audit_batch"] == BATCH and calls[0]["confirmed_by"] == OP
    assert [(t["from_state"], t["to_state"], t["operator"]) for t in list_transitions(conn, BATCH)] == [
        ("judged", "confirmed", OP),
        ("confirmed", "written_back", OP),
    ]
    confirmations = list_confirmations(conn, BATCH)
    assert len(confirmations) == 1
    assert confirmations[0]["decision"] == "confirmed" and confirmations[0]["confirmed_by"] == OP
    assert list_receipts(conn, BATCH)[0]["ticket_no"] == "T-R-0001"
    # 两笔中只确认了一笔 → 批次 partial_writeback
    assert get_batch(conn, BATCH)["status"] == "partial_writeback"

    # 查 N：只读，不改状态、不出站
    queried = handler.handle(ReplyMessage(text="查 2", sender_id=OP, message_id="m-2"))
    assert queried["ok"] is True and queried["handled"] is True
    assert queried["outcome"] == "queried" and queried["action"] == "query"
    assert queried["item_no"] == 2 and queried["stay_no"] == S2
    q_reply = queried["reply"]
    assert "第 2 笔" in q_reply and mask_stay_no(S2) in q_reply and S2 not in q_reply
    assert "判定：违规" in q_reply and "状态：judged" in q_reply
    assert "计费 12 天 / 可计 9 天 / 差 3 天" in q_reply
    assert "规则 R1" in q_reply and "口径版本 2026-12-01" in q_reply
    assert "依据行锚点" in q_reply and BATCH in q_reply
    assert len(calls) == 1
    assert get_verdict(conn, BATCH, S2, "HL0040")["state"] == "judged"
    assert len(list_transitions(conn, BATCH)) == 2

    # 全角数字夹带文本 → 确认第 2 笔；两笔都写回 → 批次 written_back
    full = handler.handle(ReplyMessage(text="好的，确认　２", sender_id=OP, message_id="m-3"))
    assert full["ok"] is True and full["outcome"] == "written_back"
    assert full["item_no"] == 2 and full["ticket_no"] == "T-R-0002"
    assert len(calls) == 2
    assert get_verdict(conn, BATCH, S2, "HL0040")["state"] == "written_back"
    assert get_batch(conn, BATCH)["status"] == "written_back"

    # 键值映射形态的群消息也能处理
    mapped = handler.handle({"content": "查 1", "FromUserName": OP, "MessageId": "m-map"})
    assert mapped["ok"] is True and mapped["outcome"] == "queried"
    assert mapped["stay_no"] == S1


# ---------------------------------------------------------------------------
# 3. 非法工号 / 缺工号 / 未配置白名单：拒绝并留痕
# ---------------------------------------------------------------------------


def test_非白名单工号拒绝确认并写审计行(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(S1, "ZL0010")])
    handler, calls = _handler(conn, whitelist=("OP1001",))

    denied = handler.handle(
        ReplyMessage(text="确认 1", sender_id="OP9999", message_id="m-deny-1", chat_id="oc_group")
    )
    assert denied["ok"] is False and denied["handled"] is True
    assert denied["outcome"] == "denied" and denied["error_code"] == "NOT_IN_WHITELIST"
    assert denied["action"] == "confirm" and denied["item_no"] == 1
    assert denied["operator"] == "OP9999"
    assert "不在确认人白名单" in denied["reply"] and "OP9999" in denied["reply"]
    assert "留痕" in denied["reply"]
    assert len(calls) == 0
    assert get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "judged"
    assert list_transitions(conn, BATCH) == []
    assert list_confirmations(conn, BATCH) == []
    assert list_receipts(conn, BATCH) == []
    assert denied["audit_id"] is not None

    audits = replay_audit(conn, BATCH)
    assert len(audits) == 1
    audit = audits[0]
    assert audit["id"] == denied["audit_id"]
    assert audit["action"] == AUDIT_REPLY_DENIED and audit["operator"] == "OP9999"
    assert audit["created_at"] == NOW
    assert audit["target"] == "reply:m-deny-1"
    detail = audit["detail"]
    assert detail["sender_id"] == "OP9999"
    assert detail["action"] == "confirm" and detail["item_no"] == 1
    assert detail["text"] == "确认 1"
    assert detail["reason"] == "NOT_IN_WHITELIST"
    assert detail["whitelist_configured"] is True
    assert detail["chat_id"] == "oc_group" and detail["message_id"] == "m-deny-1"

    # 非白名单的普通聊天：忽略、不回复、不审计
    chat = handler.handle(ReplyMessage(text="大家早上好", sender_id="OP9999", message_id="m-chat"))
    assert chat["ok"] is True and chat["handled"] is False
    assert chat["outcome"] == "ignored" and chat["reply"] is None
    assert len(replay_audit(conn, BATCH)) == 1

    # 缺工号：同样拒绝并留痕（operator 记 UNKNOWN）
    anonymous = handler.handle(ReplyMessage(text="确认 1", sender_id=None, message_id="m-anon"))
    assert anonymous["ok"] is False and anonymous["outcome"] == "denied"
    assert anonymous["error_code"] == "MISSING_OPERATOR"
    assert "无法识别发送人工号" in anonymous["reply"]
    audits = replay_audit(conn, BATCH)
    assert len(audits) == 2
    assert audits[1]["operator"] == "UNKNOWN"
    assert audits[1]["detail"]["reason"] == "MISSING_OPERATOR"
    assert audits[1]["detail"]["sender_id"] is None
    assert len(calls) == 0 and get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "judged"

    # 未配置白名单：fail-closed 一律拒绝并留痕
    outbound2, calls2 = _counting_outbound()
    unconfigured = ReplyCommandHandler(conn, whitelist=set(), outbound=outbound2, now=lambda: NOW)
    blocked = unconfigured.handle(ReplyMessage(text="确认 1", sender_id=OP, message_id="m-unconf"))
    assert blocked["ok"] is False and blocked["outcome"] == "denied"
    assert blocked["error_code"] == "NOT_IN_WHITELIST"
    assert "未配置确认人工号白名单" in blocked["reply"]
    assert WHITELIST_ENV in blocked["reply"]
    audits = replay_audit(conn, BATCH)
    assert len(audits) == 3
    assert audits[2]["detail"]["whitelist_configured"] is False
    assert audits[2]["operator"] == OP
    assert len(calls2) == 0 and get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "judged"

    # 通过环境变量配置白名单：白名单内的确认可正常写回
    env = {WHITELIST_ENV: "OP2001, OP2002"}
    outbound3, calls3 = _counting_outbound(tickets={f"{S1}+ZL0010": "T-ENV-0001"})
    env_handler = ReplyCommandHandler(conn, env=env, outbound=outbound3, now=lambda: NOW)
    assert env_handler.whitelist == {"OP2001", "OP2002"}
    allowed = env_handler.handle(ReplyMessage(text="确认 1", sender_id="OP2001", message_id="m-env"))
    assert allowed["ok"] is True and allowed["outcome"] == "written_back"
    assert allowed["ticket_no"] == "T-ENV-0001" and len(calls3) == 1
    assert get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "written_back"


# ---------------------------------------------------------------------------
# 4. 笔号不存在 / 解析不出目标笔：给可选笔号列表，不静默忽略
# ---------------------------------------------------------------------------


def test_笔号不存在与解析失败都给可选笔号提示(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [
        _verdict(S1, "ZL0010"),
        _verdict(S2, "HL0040"),
        _verdict(S3, "ZL0020", verdict="不可判定", state="undetermined",
                 reject_reason="caliber_missing", basis_ref=None),
    ])
    handler, calls = _handler(conn, whitelist=("OP1001",))

    missing = handler.handle(ReplyMessage(text="确认 99", sender_id=OP, message_id="m-99"))
    assert missing["ok"] is False and missing["handled"] is True
    assert missing["outcome"] == "item_not_found" and missing["error_code"] == "ITEM_NOT_FOUND"
    assert missing["action"] == "confirm" and missing["item_no"] == 99
    reply = missing["reply"]
    assert "没有第 99 笔" in reply
    assert "可选笔号（共 3 笔）" in reply
    assert f"1. {mask_stay_no(S1)} · 压疮护理（ZL0010） · 违规 · judged" in reply
    assert f"2. {mask_stay_no(S2)} · 特级护理（HL0040） · 违规 · judged" in reply
    assert f"3. {mask_stay_no(S3)} · 压疮护理（ZL0020） · 不可判定 · undetermined" in reply
    assert "用法：确认 N / 退回 N / 查 N" in reply
    assert S1 not in reply and S2 not in reply and S3 not in reply
    assert len(calls) == 0
    assert list_transitions(conn, BATCH) == []
    assert get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "judged"

    # 有指令词但缺笔号：不静默忽略，给提示
    for text, expected_code in (("确认", "TARGET_MISSING"), ("确认 abc", "TARGET_MISSING"),
                                ("我确认一下", "TARGET_MISSING")):
        parsed_fail = handler.handle(ReplyMessage(text=text, sender_id=OP, message_id="m-parse"))
        assert parsed_fail["ok"] is False and parsed_fail["handled"] is True
        assert parsed_fail["outcome"] == "parse_error"
        assert parsed_fail["error_code"] == expected_code
        assert "可选笔号（共 3 笔）" in parsed_fail["reply"]
        assert "用法：确认 N / 退回 N / 查 N" in parsed_fail["reply"]
    assert len(calls) == 0 and list_transitions(conn, BATCH) == []

    # 一条消息多个不同指令：判为歧义并给提示，不猜测
    ambiguous = handler.handle(ReplyMessage(text="确认 1 退回 2", sender_id=OP, message_id="m-amb"))
    assert ambiguous["ok"] is False and ambiguous["outcome"] == "parse_error"
    assert ambiguous["error_code"] == "AMBIGUOUS_COMMAND"
    assert "多个不同指令" in ambiguous["reply"]
    assert "可选笔号（共 3 笔）" in ambiguous["reply"]
    assert len(calls) == 0 and list_transitions(conn, BATCH) == []

    # 普通聊天：静默忽略（无 reply）
    ignored = handler.handle(ReplyMessage(text="收到，辛苦了", sender_id=OP, message_id="m-chat"))
    assert ignored["ok"] is True and ignored["handled"] is False and ignored["reply"] is None

    # 可选笔号列表过长时截断（不刷屏）
    many = [
        {"no": i, "stay_no": f"S2026-{i:04d}", "item_name": "压疮护理",
         "item_code": "ZL0010", "verdict": "违规", "state": "judged"}
        for i in range(1, 26)
    ]
    hint = format_number_hint(many, batch_id=BATCH)
    assert "共 25 笔" in hint and "仅列前 20 笔" in hint
    assert "20. " in hint and "21. " not in hint
    assert "用法：确认 N / 退回 N / 查 N" in hint


# ---------------------------------------------------------------------------
# 5. 重复确认 / 退回 / 不可判定 / 无批次
# ---------------------------------------------------------------------------


def test_重复确认返回首次回执且不重复写回(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, [_verdict(S1, "ZL0010")])
    handler, calls = _handler(
        conn, whitelist=("OP1001", "OP1002"), tickets={f"{S1}+ZL0010": "T-DUP-0001"},
    )

    first = handler.handle(ReplyMessage(text="确认 1", sender_id="OP1001", message_id="m-1"))
    assert first["ok"] is True and first["outcome"] == "written_back"
    assert first["ticket_no"] == "T-DUP-0001" and len(calls) == 1
    assert get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "written_back"
    assert len(list_transitions(conn, BATCH)) == 2
    assert len(list_receipts(conn, BATCH)) == 1
    assert len(list_confirmations(conn, BATCH)) == 1

    # 同一人重复发「确认 1」：返回首次回执号，不再出站
    second = handler.handle(ReplyMessage(text="确认 1", sender_id="OP1001", message_id="m-2"))
    assert second["ok"] is True and second["outcome"] == "duplicate"
    assert second["duplicate"] is True and second["ticket_no"] == "T-DUP-0001"
    assert second["outbound_calls"] == 0
    assert "此前已确认并写回" in second["reply"] and "T-DUP-0001" in second["reply"]
    assert "不重复写回" in second["reply"]
    assert len(calls) == 1
    assert len(list_transitions(conn, BATCH)) == 2
    assert len(list_receipts(conn, BATCH)) == 1
    assert len(list_confirmations(conn, BATCH)) == 1

    # 另一位白名单审核岗再发「确认 1」：仍是同一回执号，不产生第二张单/第二条确认
    third = handler.handle(ReplyMessage(text="确认 1", sender_id="OP1002", message_id="m-3"))
    assert third["ok"] is True and third["outcome"] == "duplicate"
    assert third["ticket_no"] == "T-DUP-0001" and len(calls) == 1
    assert len(list_receipts(conn, BATCH)) == 1
    confirmations = list_confirmations(conn, BATCH)
    assert len(confirmations) == 1 and confirmations[0]["confirmed_by"] == "OP1001"
    assert get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "written_back"


def test_退回与不可判定确认及无批次提示(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    handler, calls = _handler(conn, whitelist=("OP1001", "OP1002"))

    # 没有任何批次时给出提示而不是静默
    empty = handler.handle(ReplyMessage(text="确认 1", sender_id=OP, message_id="m-0"))
    assert empty["ok"] is False and empty["handled"] is True
    assert empty["outcome"] == "no_batch" and empty["error_code"] == "NO_BATCH"
    assert "当前没有待确认的核查批次" in empty["reply"]
    assert len(calls) == 0

    _seed(conn, [
        _verdict(S1, "ZL0010"),
        _verdict(S2, "ZL0020", verdict="不可判定", state="undetermined",
                 reject_reason="caliber_missing", basis_ref=None),
    ])
    handler2, calls2 = _handler(conn, whitelist=("OP1001", "OP1002"))
    # 注意 handler 构造时 conn 已有库；重新建处理器以复用同一 outbound 计数器
    rejected = handler2.handle(ReplyMessage(text="退回 1 吧", sender_id="OP1001", message_id="m-r1"))
    assert rejected["ok"] is True and rejected["outcome"] == "rejected"
    assert rejected["state_before"] == "judged" and rejected["state_after"] == "rejected"
    assert "已退回（不写回 HIS）" in rejected["reply"]
    assert mask_stay_no(S1) in rejected["reply"] and S1 not in rejected["reply"]
    assert len(calls2) == 0
    assert get_verdict(conn, BATCH, S1, "ZL0010")["state"] == "rejected"
    assert [(t["from_state"], t["to_state"]) for t in list_transitions(conn, BATCH)] == [
        ("judged", "rejected")
    ]
    assert list_confirmations(conn, BATCH)[0]["decision"] == "rejected"
    assert list_receipts(conn, BATCH) == []
    assert get_batch(conn, BATCH)["status"] == "judged"

    # 已退回再确认：状态机拒绝并留 transition_rejected 审计，不出站
    blocked = handler2.handle(ReplyMessage(text="确认 1", sender_id="OP1002", message_id="m-r2"))
    assert blocked["ok"] is False and blocked["outcome"] == "blocked"
    assert blocked["error_code"] == "ILLEGAL_TRANSITION"
    assert "操作被拒" in blocked["reply"]
    assert blocked["state_after"] == "rejected"
    assert len(calls2) == 0
    rejected_audit = [a for a in replay_audit(conn, BATCH) if a["action"] == "transition_rejected"]
    assert len(rejected_audit) == 1
    assert rejected_audit[0]["operator"] == "OP1002"

    # 不可判定笔：确认被拒（UNDETERMINED_NOT_CONFIRMABLE），状态不变
    undetermined = handler2.handle(ReplyMessage(text="确认 2", sender_id="OP1001", message_id="m-u1"))
    assert undetermined["ok"] is False and undetermined["outcome"] == "blocked"
    assert undetermined["error_code"] == "UNDETERMINED_NOT_CONFIRMABLE"
    assert "不可判定" in undetermined["reply"] and "操作被拒" in undetermined["reply"]
    assert undetermined["state_after"] == "undetermined"
    assert get_verdict(conn, BATCH, S2, "ZL0020")["state"] == "undetermined"
    assert len(calls2) == 0

    # 不可判定笔可以退回
    undo = handler2.handle(ReplyMessage(text="退回 2", sender_id="OP1001", message_id="m-u2"))
    assert undo["ok"] is True and undo["outcome"] == "rejected"
    assert undo["state_before"] == "undetermined" and undo["state_after"] == "rejected"
    assert get_verdict(conn, BATCH, S2, "ZL0020")["state"] == "rejected"


# ---------------------------------------------------------------------------
# 6. 源码纪律
# ---------------------------------------------------------------------------


def test_回复指令通道复用共用执行器且无预留桩():
    path = os.path.join(PROJECT_ROOT, "fee_audit", "im", "reply_command.py")
    with open(path, encoding="utf-8") as handle:
        source = handle.read()
    assert "CardActionExecutor" in source
    assert "confirm_and_write" not in source  # 不绕开共用执行器直连写回
    assert "NotImplementedError" not in source
    assert WHITELIST_ENV in source and "os.environ" in source
    # 源码里没有写死工号白名单（白名单只来自参数/环境变量）
    assert "OP1001" not in source and "OP9999" not in source
