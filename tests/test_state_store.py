"""任务 33：SQLite 状态存储（六类记录 / 迁移幂等 / 入库校验拒收计数 / 审计行回放）。"""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.state import store  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    REQUIRED_TRACE_FIELDS,
    SCHEMA_VERSION,
    TABLES,
    StoreValidationError,
    connect,
    get_batch,
    get_receipt,
    get_verdict,
    list_confirmations,
    list_receipts,
    list_transitions,
    list_verdicts,
    migrate,
    open_store,
    record_confirmation,
    record_receipt,
    record_transition,
    replay_audit,
    save_batch,
    save_verdicts,
    schema_version,
    table_names,
    write_audit,
)


def _verdict(**overrides):
    record = {
        "stay_no": "S2026-0001",
        "item_code": "ZL0010",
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
    }
    record.update(overrides)
    return record


def test_六类表齐全且迁移可重复执行不破坏已有数据(tmp_path):
    db_path = tmp_path / "state.sqlite3"
    conn = open_store(db_path)
    assert schema_version(conn) == SCHEMA_VERSION == 1
    tables = set(table_names(conn))
    assert set(TABLES) <= tables
    assert "schema_migrations" in tables

    save_batch(conn, "batch_A", catalog_version="2026-12-01", stay_count=1, verdict_count=1)
    written = save_verdicts(conn, "batch_A", [_verdict()])
    assert written.accepted == 1
    write_audit(conn, operator="E1001", action="batch_ingested", batch_id="batch_A")
    conn.close()

    # 重开再迁移：不重复应用版本、已有数据与表结构不变
    conn2 = connect(db_path)
    assert migrate(conn2) == []
    assert migrate(conn2) == []
    assert schema_version(conn2) == 1
    assert get_batch(conn2, "batch_A")["verdict_count"] == 1
    assert len(list_verdicts(conn2, "batch_A")) == 1
    assert len(replay_audit(conn2, "batch_A")) == 1
    conn2.close()

    # 第三次打开（全新连接）仍幂等
    conn3 = open_store(db_path)
    assert schema_version(conn3) == 1
    assert len(table_names(conn3)) == len(tables)
    conn3.close()


def test_六类记录都可落库并取回(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    batch = save_batch(
        conn, "batch_20260315", catalog_version="2026-12-01", input_fingerprint="fp-1",
        stay_count=2, verdict_count=2, status="judged", meta={"source": "file_drop"},
    )
    assert batch["batch_id"] == "batch_20260315" and batch["meta"] == {"source": "file_drop"}

    written = save_verdicts(conn, "batch_20260315", [
        _verdict(),
        _verdict(stay_no="S2026-0002", item_code="HL0040", verdict="合规",
                 row_ref=["csv:daily_fee_detail!F11"], billed_days=3, billable_days=3, diff_days=0),
    ])
    assert written.accepted == 2 and written.rejected == 0
    assert len(list_verdicts(conn, "batch_20260315")) == 2

    tid = record_transition(conn, "batch_20260315", "S2026-0001", "ZL0010",
                            from_state="judged", to_state="confirmed",
                            operator="E1001", reason="核对依据行无误")
    assert tid >= 1
    transitions = list_transitions(conn, "batch_20260315", stay_no="S2026-0001")
    assert len(transitions) == 1 and transitions[0]["from_state"] == "judged"
    assert transitions[0]["to_state"] == "confirmed" and transitions[0]["operator"] == "E1001"

    confirm = record_confirmation(conn, "batch_20260315", "S2026-0001", "ZL0010",
                                  decision="confirmed", confirmed_by="E1001",
                                  explanation="同意写回")
    assert confirm["decision"] == "confirmed" and confirm["confirmed_by"] == "E1001"
    # 同键重复确认幂等：只有一条确认记录
    again = record_confirmation(conn, "batch_20260315", "S2026-0001", "ZL0010",
                                decision="confirmed", confirmed_by="E1001")
    assert again["id"] == confirm["id"]
    assert len(list_confirmations(conn, "batch_20260315")) == 1

    receipt = record_receipt(conn, batch_id="batch_20260315", stay_no="S2026-0001",
                             item_code="ZL0010", idempotency_key="S2026-0001+ZL0010+batch_20260315",
                             ticket_no="T-0001", status="ok", http_status=201,
                             response={"ticket_no": "T-0001"})
    assert receipt["ticket_no"] == "T-0001" and receipt["response"] == {"ticket_no": "T-0001"}
    dup = record_receipt(conn, batch_id="batch_20260315", stay_no="S2026-0001",
                         item_code="ZL0010", idempotency_key="S2026-0001+ZL0010+batch_20260315",
                         ticket_no="T-9999", status="ok", http_status=201)
    assert dup["id"] == receipt["id"] and dup["ticket_no"] == "T-0001"
    assert len(list_receipts(conn, "batch_20260315")) == 1
    assert get_receipt(conn, "S2026-0001+ZL0010+batch_20260315")["ticket_no"] == "T-0001"

    audit_id = write_audit(conn, operator="E1001", action="confirmed", batch_id="batch_20260315",
                           target="S2026-0001+ZL0010", detail={"decision": "confirmed"})
    assert audit_id >= 1
    conn.close()


def test_缺追溯字段的结论被拒收并计数(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    records = [
        _verdict(),  # 合格
        _verdict(stay_no="S-BAD1", rule_id=""),
        _verdict(stay_no="S-BAD2", basis_ref=None),
        _verdict(stay_no="S-BAD3", row_ref=[]),
        _verdict(stay_no="S-BAD4", catalog_version=""),
        _verdict(stay_no="S-BAD5", rule_id="  ", basis_ref=None, row_ref=[], catalog_version=""),
    ]
    result = save_verdicts(conn, "batch_bad", records)
    assert result.accepted == 1
    assert result.rejected == 5
    assert result.rejected_by_field == {"rule_id": 2, "basis_ref": 2, "row_ref": 2, "catalog_version": 2}
    assert [r["stay_no"] for r in result.rejected_records] == [
        "S-BAD1", "S-BAD2", "S-BAD3", "S-BAD4", "S-BAD5"]
    stored = list_verdicts(conn, "batch_bad")
    assert [v["stay_no"] for v in stored] == ["S2026-0001"]
    assert set(result.rejected_by_field) == set(REQUIRED_TRACE_FIELDS)
    assert result.to_dict()["rejected"] == 5
    conn.close()


def test_不可判定结论以拒判原因作为依据落库但不得缺原因(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    undetermined = _verdict(
        stay_no="S-UND1", verdict="不可判定", basis_ref=None,
        reject_reason="来源部分缺失：转科科别代码、转科时间列",
        billed_days=10, billable_days=None, diff_days=None,
    )
    ok = save_verdicts(conn, "batch_und", [undetermined])
    assert ok.accepted == 1 and ok.rejected == 0
    stored = get_verdict(conn, "batch_und", "S-UND1", "ZL0010")
    assert stored["verdict"] == "不可判定"
    assert stored["basis_ref"].startswith(store.UNDETERMINED_BASIS_PREFIX)
    assert "来源部分缺失" in stored["basis_ref"]
    assert stored["state"] == "undetermined" and stored["reject_reason"].startswith("来源部分缺失")

    # 拒判原因也缺失 → 仍按缺 basis_ref 拒收并计数
    broken = _verdict(stay_no="S-UND2", verdict="不可判定", basis_ref=None, reject_reason="")
    bad = save_verdicts(conn, "batch_und", [broken])
    assert bad.rejected == 1 and bad.rejected_by_field == {"basis_ref": 1}
    assert get_verdict(conn, "batch_und", "S-UND2", "ZL0010") is None
    conn.close()


def test_逐笔判定保留追溯字段与确认人时间(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    save_verdicts(conn, "batch_A", [_verdict()])
    stored = get_verdict(conn, "batch_A", "S2026-0001", "ZL0010")
    assert stored["rule_id"] == "R1"
    assert stored["basis_ref"] == "医保违规负面清单 §3.3"
    assert stored["row_ref"] == ["csv:daily_fee_detail!F2", "csv:settlement_list!N2"]
    assert stored["catalog_version"] == "2026-12-01"
    assert stored["state"] == "judged"
    assert stored["confirmed_by"] is None and stored["confirmed_at"] is None
    assert stored["payload"]["billed_days"] == 12 and stored["payload"]["diff_days"] == 3

    store.update_verdict_state(conn, "batch_A", "S2026-0001", "ZL0010", "confirmed",
                               confirmed_by="E1001", confirmed_at="2026-12-15T10:00:00Z")
    after = get_verdict(conn, "batch_A", "S2026-0001", "ZL0010")
    assert after["state"] == "confirmed"
    assert after["confirmed_by"] == "E1001" and after["confirmed_at"] == "2026-12-15T10:00:00Z"
    # 同批重写同一键不产生第二行
    save_verdicts(conn, "batch_A", [_verdict()])
    assert len(list_verdicts(conn, "batch_A")) == 1
    conn.close()


def test_审计行按批次完整回放操作序列(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    steps = [
        ("E1001", "batch_ingested", "batch_A", None, {"files": 2}, "2026-12-15T09:00:00Z"),
        ("SYSTEM", "batch_judged", "batch_A", None, {"verdict_count": 7}, "2026-12-15T09:00:05Z"),
        ("E1001", "confirmed", "batch_A", "S2026-0001+ZL0010", {"decision": "confirmed"},
         "2026-12-15T09:05:00Z"),
        ("E1001", "written_back", "batch_A", "S2026-0001+ZL0010", {"ticket_no": "T-0001"},
         "2026-12-15T09:05:02Z"),
    ]
    for operator, action, batch_id, target, detail, ts in steps:
        write_audit(conn, operator=operator, action=action, batch_id=batch_id,
                    target=target, detail=detail, now=ts)
    write_audit(conn, operator="E2002", action="batch_ingested", batch_id="batch_B",
                now="2026-12-15T10:00:00Z")

    replay = replay_audit(conn, "batch_A")
    assert [r["action"] for r in replay] == [
        "batch_ingested", "batch_judged", "confirmed", "written_back"]
    assert [r["operator"] for r in replay] == ["E1001", "SYSTEM", "E1001", "E1001"]
    assert [r["created_at"] for r in replay] == [s[5] for s in steps]
    assert replay[2]["target"] == "S2026-0001+ZL0010"
    assert replay[3]["detail"] == {"ticket_no": "T-0001"}
    assert replay_audit(conn, "batch_B")[0]["operator"] == "E2002"
    assert len(replay_audit(conn, "batch_B")) == 1
    assert replay_audit(conn, "batch_missing") == []

    with pytest.raises(StoreValidationError):
        write_audit(conn, operator="", action="confirmed")
    with pytest.raises(StoreValidationError):
        write_audit(conn, operator="E1001", action="")
    conn.close()


def test_状态库默认路径与连接隔离(tmp_path, monkeypatch):
    monkeypatch.setenv("CF_STATE_DB", str(tmp_path / "env_state.sqlite3"))
    assert store.resolve_db_path() == str(tmp_path / "env_state.sqlite3")
    conn = open_store()
    save_batch(conn, "env_batch")
    assert get_batch(conn, "env_batch") is not None
    conn.close()
    assert os.path.exists(tmp_path / "env_state.sqlite3")
    # 非法端口/损坏文件不会被误当正常库
    bad = tmp_path / "broken.sqlite3"
    bad.write_text("not a database", encoding="utf-8")
    with pytest.raises(sqlite3.DatabaseError):
        c = connect(bad)
        migrate(c)
