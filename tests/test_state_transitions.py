"""任务 34：状态机（合法跃迁表 + 非法跃迁被拒并留痕 + undetermined 不可确认）。"""

from __future__ import annotations

import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.state import store  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    get_verdict,
    list_confirmations,
    list_transitions,
    open_store,
    replay_audit,
    save_verdicts,
)
from fee_audit.state.transitions import (  # noqa: E402
    IllegalTransitionError,
    StateMachine,
    confirm_block_reason,
    card_action_states,
    card_confirm_enabled,
    cli_confirm,
)

BATCH = "batch_20260315"
STAY = "S2026-0001"
ITEM = "ZL0010"


def _seed(conn, *, state="pending", verdict="违规", item_code=ITEM, stay_no=STAY, **overrides):
    record = {
        "stay_no": stay_no,
        "item_code": item_code,
        "item_name": "床位费",
        "dept_code": "0103",
        "verdict": verdict,
        "rule_id": "R1",
        "basis_ref": "医保违规负面清单 §3.3",
        "billed_days": 12,
        "billable_days": 9,
        "diff_days": 3,
        "row_ref": ["csv:daily_fee_detail!F2", "csv:settlement_list!N2"],
        "catalog_version": "2026-12-01",
        "reject_reason": None,
        "state": state,
    }
    record.update(overrides)
    result = save_verdicts(conn, BATCH, [record])
    assert result.accepted == 1 and result.rejected == 0


def test_合法生命周期每次跃迁都落迁移记录与审计行(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, state="pending", verdict="违规")
    machine = StateMachine(conn)

    step1 = machine.judge(BATCH, STAY, ITEM, verdict_value="违规", operator="SYSTEM",
                          now="2026-12-15T09:00:01Z")
    assert (step1["from_state"], step1["to_state"]) == ("pending", "judged")
    assert machine.state_of(BATCH, STAY, ITEM) == "judged"

    step2 = machine.confirm(BATCH, STAY, ITEM, operator="E1001", explanation="核对依据行无误",
                            now="2026-12-15T09:05:00Z")
    assert (step2["from_state"], step2["to_state"]) == ("judged", "confirmed")
    row = get_verdict(conn, BATCH, STAY, ITEM)
    assert row["state"] == "confirmed"
    assert row["confirmed_by"] == "E1001" and row["confirmed_at"] == "2026-12-15T09:05:00Z"
    confirms = list_confirmations(conn, BATCH)
    assert len(confirms) == 1 and confirms[0]["decision"] == "confirmed"
    assert confirms[0]["confirmed_by"] == "E1001" and confirms[0]["explanation"] == "核对依据行无误"

    step3 = machine.mark_written_back(BATCH, STAY, ITEM, operator="SYSTEM", reason="HIS 回执 T-0001",
                                      now="2026-12-15T09:05:02Z")
    assert (step3["from_state"], step3["to_state"]) == ("confirmed", "written_back")
    assert machine.state_of(BATCH, STAY, ITEM) == "written_back"

    transitions = list_transitions(conn, BATCH, stay_no=STAY, item_code=ITEM)
    assert [(t["from_state"], t["to_state"]) for t in transitions] == [
        ("pending", "judged"), ("judged", "confirmed"), ("confirmed", "written_back")]
    assert [t["operator"] for t in transitions] == ["SYSTEM", "E1001", "SYSTEM"]
    assert [t["created_at"] for t in transitions] == [
        "2026-12-15T09:00:01Z", "2026-12-15T09:05:00Z", "2026-12-15T09:05:02Z"]
    assert all(t["stay_no"] == STAY and t["item_code"] == ITEM for t in transitions)

    audit = replay_audit(conn, BATCH)
    assert [a["action"] for a in audit] == ["state_transition"] * 3
    assert audit[1]["operator"] == "E1001"
    conn.close()


def test_跳过judged直达written_back被拒并留痕(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, state="pending", verdict="违规")
    machine = StateMachine(conn)
    with pytest.raises(IllegalTransitionError) as exc_info:
        machine.transition(BATCH, STAY, ITEM, "written_back", operator="E1001",
                           now="2026-12-15T09:10:00Z")
    err = exc_info.value
    assert err.code == "ILLEGAL_TRANSITION"
    assert err.from_state == "pending" and err.to_state == "written_back"
    assert "pending → written_back" in str(err)
    assert "judged" in str(err)
    # 状态未被悄悄改掉；没有产生合法迁移记录
    assert machine.state_of(BATCH, STAY, ITEM) == "pending"
    assert list_transitions(conn, BATCH) == []
    # 留痕：一条 transition_rejected 审计行（谁、何时、企图从哪到哪）
    audit = replay_audit(conn, BATCH)
    assert len(audit) == 1
    assert audit[0]["action"] == "transition_rejected"
    assert audit[0]["operator"] == "E1001"
    assert audit[0]["created_at"] == "2026-12-15T09:10:00Z"
    assert audit[0]["target"] == f"{STAY}+{ITEM}"
    assert audit[0]["detail"]["from_state"] == "pending"
    assert audit[0]["detail"]["to_state"] == "written_back"
    assert audit[0]["detail"]["code"] == "ILLEGAL_TRANSITION"
    conn.close()


def test_confirmed之后改判被拒并留痕(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, state="pending", verdict="违规")
    machine = StateMachine(conn)
    machine.judge(BATCH, STAY, ITEM, verdict_value="违规", operator="SYSTEM",
                  now="2026-12-15T09:00:01Z")
    machine.confirm(BATCH, STAY, ITEM, operator="E1001", now="2026-12-15T09:05:00Z")
    before_transitions = len(list_transitions(conn, BATCH))

    attempts = [
        lambda: machine.transition(BATCH, STAY, ITEM, "judged", operator="E1002",
                                   reason="改判为合规", now="2026-12-15T09:06:00Z"),
        lambda: machine.judge(BATCH, STAY, ITEM, verdict_value="合规", operator="E1002",
                              now="2026-12-15T09:07:00Z"),
        lambda: machine.reject(BATCH, STAY, ITEM, operator="E1002", reason="改判退回",
                               now="2026-12-15T09:08:00Z"),
    ]
    for attempt in attempts:
        with pytest.raises(IllegalTransitionError) as exc_info:
            attempt()
        assert exc_info.value.from_state == "confirmed"
    # 状态仍是 confirmed，原确认记录不被改写，也没有新增合法迁移
    assert machine.state_of(BATCH, STAY, ITEM) == "confirmed"
    assert len(list_transitions(conn, BATCH)) == before_transitions
    assert len(list_confirmations(conn, BATCH)) == 1
    assert list_confirmations(conn, BATCH)[0]["decision"] == "confirmed"
    rejected = [a for a in replay_audit(conn, BATCH) if a["action"] == "transition_rejected"]
    assert len(rejected) == 3
    assert all(a["operator"] == "E1002" for a in rejected)
    assert [a["detail"]["to_state"] for a in rejected] == ["judged", "judged", "rejected"]
    conn.close()


def test_undetermined不可被确认且卡片按钮与CLI命令都拒绝(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, state="pending", verdict="不可判定", basis_ref=None,
          reject_reason="口径未配置：出院当日是否计入按日计费天数", billed_days=10,
          billable_days=None, diff_days=None)
    machine = StateMachine(conn)
    judged = machine.judge(BATCH, STAY, ITEM, verdict_value="不可判定", operator="SYSTEM",
                           now="2026-12-15T09:00:01Z")
    assert judged["to_state"] == "undetermined"
    row = get_verdict(conn, BATCH, STAY, ITEM)
    assert row["state"] == "undetermined" and row["verdict"] == "不可判定"

    # 卡片：确认按钮禁用（拒判笔永远禁用），退回按钮可点
    actions = card_action_states(row)
    assert actions["confirm"] is False and actions["reject"] is True
    assert card_confirm_enabled(row) is False
    reason = confirm_block_reason(row)
    assert reason and "不可判定" in reason and "不可被确认" in reason
    # 未判定但结论已是不可判定的映射也同样禁用确认
    assert card_confirm_enabled({"verdict": "不可判定", "state": "judged"}) is False
    assert card_action_states({"verdict": "违规", "state": "judged"}) == {
        "confirm": True, "reject": True}

    # 状态机直接确认 → 拒绝
    with pytest.raises(IllegalTransitionError) as exc_info:
        machine.confirm(BATCH, STAY, ITEM, operator="E1001", now="2026-12-15T09:05:00Z")
    assert exc_info.value.code == "UNDETERMINED_NOT_CONFIRMABLE"
    assert "不可判定" in str(exc_info.value) and "不可被确认" in str(exc_info.value)
    # CLI 兜底入口确认 → 同样拒绝
    with pytest.raises(IllegalTransitionError):
        cli_confirm(conn, BATCH, STAY, ITEM, operator="E1001", decision="confirm",
                    now="2026-12-15T09:06:00Z")
    assert machine.state_of(BATCH, STAY, ITEM) == "undetermined"
    assert list_confirmations(conn, BATCH) == []
    assert len(list_transitions(conn, BATCH)) == 1  # 只有 pending → undetermined
    rejected = [a for a in replay_audit(conn, BATCH) if a["action"] == "transition_rejected"]
    assert len(rejected) == 2
    assert all(a["detail"]["code"] == "UNDETERMINED_NOT_CONFIRMABLE" for a in rejected)
    assert all(a["detail"]["from_state"] == "undetermined" for a in rejected)

    # 不可判定可以退回（不可确认但可退回收费处/医保办补充），退回后不可写回
    rejected_step = cli_confirm(conn, BATCH, STAY, ITEM, operator="E1001", decision="reject",
                                explanation="退回补充转科科别字段", now="2026-12-15T09:07:00Z")
    assert rejected_step["to_state"] == "rejected"
    assert list_confirmations(conn, BATCH)[0]["decision"] == "rejected"
    assert machine.state_of(BATCH, STAY, ITEM) == "rejected"
    conn.close()


def test_rejected不写回且confirmed后重复确认被拒(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn, state="judged", verdict="合规", item_code="HL0040")
    machine = StateMachine(conn)
    rejected = machine.reject(BATCH, STAY, "HL0040", operator="E1001", reason="临床科室已提供说明",
                              now="2026-12-15T09:20:00Z")
    assert rejected["to_state"] == "rejected"
    with pytest.raises(IllegalTransitionError) as exc_info:
        machine.mark_written_back(BATCH, STAY, "HL0040", operator="SYSTEM")
    assert "rejected" in str(exc_info.value) and "written_back" in str(exc_info.value)
    assert machine.state_of(BATCH, STAY, "HL0040") == "rejected"
    assert [t["to_state"] for t in list_transitions(conn, BATCH)] == ["rejected"]
    conn.close()
