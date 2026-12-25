"""任务 37：未确认零出站写回 + 退回不出站 + 部分成功处理（全成功/部分/全失败）。"""

from __future__ import annotations

import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.report.batch_runner import run_batch  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    attach_explanation,
    get_receipt,
    get_verdict,
    list_confirmations,
    list_receipts,
    list_transitions,
    open_store,
    replay_audit,
    save_batch,
    save_verdicts,
)
from fee_audit.state.transitions import StateMachine  # noqa: E402
from fee_audit.writeback import batch as batch_module  # noqa: E402
from fee_audit.writeback import his_client  # noqa: E402
from fee_audit.writeback.batch import (  # noqa: E402
    BATCH_STATUS_FAILED,
    BATCH_STATUS_PARTIAL,
    BATCH_STATUS_WRITTEN_BACK,
    RESULT_ALL_FAILED,
    RESULT_ALL_SUCCEEDED,
    RESULT_NO_WRITEBACK,
    RESULT_PARTIAL,
    confirm_batch,
)
from fee_audit.writeback.his_client import WritebackError  # noqa: E402
from fee_audit.writeback.idempotency import idempotency_key  # noqa: E402

BATCH = "batch_20260315"
SAMPLE_BATCH = os.path.join(PROJECT_ROOT, "tests", "samples", "batch_20260315")


def _verdict(stay_no: str, item_code: str, *, verdict="违规", state="judged", **overrides):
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
    return record


def _seed_batch(conn, records, batch_id=BATCH):
    save_batch(conn, batch_id, catalog_version="2026-12-01",
               stay_count=len({r["stay_no"] for r in records}),
               verdict_count=len(records), status="judged")
    result = save_verdicts(conn, batch_id, records)
    assert result.accepted == len(records), result.rejected_records


def _counting_outbound(*, fail_items=(), tickets=None):
    calls: list[dict] = []
    fail_set = set(fail_items)

    def outbound(payload):
        calls.append(dict(payload))
        key = f"{payload['stay_no']}+{payload['item_code']}"
        if key in fail_set:
            raise WritebackError(
                "WRITEBACK_REJECTED", "HIS 拒绝：项目编码未在收费目录",
                status=422, body='{"error":"unknown item"}', attempts=1, retryable=False,
            )
        ticket = (tickets or {}).get(key, f"T-{len(calls):04d}")
        return {"ticket_no": ticket, "http_status": 201}

    return outbound, calls


def test_未经人工确认与模型explanation不触发出站且不推进任何状态(tmp_path, monkeypatch):
    # 1) 判定产出（run_batch）阶段：monkeypatch 出站客户端计数必须为 0
    counted = {"calls": 0}

    def forbidden_post(*args, **kwargs):
        counted["calls"] += 1
        raise AssertionError("未经人工确认不得调用出站写回客户端")

    monkeypatch.setattr(his_client, "post_ticket", forbidden_post)
    out_root = tmp_path / "reports"
    result = run_batch(SAMPLE_BATCH, out_root, load_catalog())
    assert result.verdict_count == 7
    assert result.writeback_count == 0 and result.tickets_created == 0
    assert counted["calls"] == 0
    assert "未经人工确认" in result.writeback_note

    # 2) 判定落库后：挂上模型 explanation 也只是附属字段，不推进状态
    conn = open_store(tmp_path / "state.sqlite3")
    _seed_batch(conn, [
        _verdict("S1", "ZL0010"),
        _verdict("S2", "HL0040"),
    ])
    updated = attach_explanation(conn, BATCH, "S1", "ZL0010",
                                 "床头卡显示 12 天，病区已核对", explanation_state="ok")
    assert updated["payload"]["explanation"] == "床头卡显示 12 天，病区已核对"
    assert updated["payload"]["explanation_state"] == "ok"
    assert updated["state"] == "judged"
    assert list_transitions(conn, BATCH) == []
    assert list_confirmations(conn, BATCH) == []
    assert list_receipts(conn, BATCH) == []
    assert replay_audit(conn, BATCH) == []
    assert counted["calls"] == 0
    # 也不存在自动推进：仍可被正常确认（说明状态未变）
    assert get_verdict(conn, BATCH, "S1", "ZL0010")["state"] == "judged"
    conn.close()


def test_退回与不可判定的笔不出站(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed_batch(conn, [
        _verdict("S1", "ZL0010"),
        _verdict("S2", "HL0040"),
        _verdict("S3", "ZL0010", verdict="不可判定", state="undetermined",
                 basis_ref=None, reject_reason="口径未配置：出院当日是否计入",
                 billable_days=None, diff_days=None),
    ])
    machine = StateMachine(conn)
    machine.reject(BATCH, "S2", "HL0040", operator="E1001", reason="临床已说明",
                   now="2026-12-15T09:00:00Z")
    outbound, calls = _counting_outbound()

    result = confirm_batch(conn, batch_id=BATCH, operator="E1001", outbound=outbound,
                           now="2026-12-15T09:05:00Z")
    by_key = {i["key"]: i for i in result.items}
    assert len(calls) == 1 and calls[0]["stay_no"] == "S1"
    assert result.succeeded == 1 and result.failed == 0
    assert by_key["S1+ZL0010"]["outcome"] == "written_back"
    assert by_key["S2+HL0040"]["outcome"] == "skipped_rejected"
    assert by_key["S2+HL0040"]["outbound_calls"] == 0
    assert by_key["S3+ZL0010"]["outcome"] == "skipped_undetermined"
    assert by_key["S3+ZL0010"]["outbound_calls"] == 0
    assert result.status == RESULT_ALL_SUCCEEDED
    assert result.batch_status == BATCH_STATUS_WRITTEN_BACK
    assert get_verdict(conn, BATCH, "S1", "ZL0010")["state"] == "written_back"
    assert get_verdict(conn, BATCH, "S2", "HL0040")["state"] == "rejected"
    assert get_verdict(conn, BATCH, "S3", "ZL0010")["state"] == "undetermined"
    assert len(list_receipts(conn, BATCH)) == 1
    assert get_receipt(conn, idempotency_key("S2", "HL0040", BATCH)) is None
    assert get_receipt(conn, idempotency_key("S3", "ZL0010", BATCH)) is None

    # 显式只选退回/不可判定 → 零出站、无写回资格、批次状态不被改写
    result2 = confirm_batch(conn, batch_id=BATCH, operator="E1001", outbound=outbound,
                            selected=[("S2", "HL0040"), "S3+ZL0010"])
    assert len(calls) == 1
    assert result2.status == RESULT_NO_WRITEBACK and result2.eligible == 0
    assert all(i["outcome"] in ("skipped_rejected", "skipped_undetermined") for i in result2.items)
    conn.close()


def test_全部成功批次状态写回且重复批量确认不再出站(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed_batch(conn, [
        _verdict("S1", "ZL0010"),
        _verdict("S2", "HL0040"),
        _verdict("S3", "ZL0010"),
    ])
    attach_explanation(conn, BATCH, "S1", "ZL0010", "床旁核对一致", explanation_state="ok")
    outbound, calls = _counting_outbound(tickets={
        "S1+ZL0010": "T-0001", "S2+HL0040": "T-0002", "S3+ZL0010": "T-0003"})

    result = confirm_batch(conn, batch_id=BATCH, operator="E1001", outbound=outbound,
                           now="2026-12-15T09:05:00Z")
    assert result.status == RESULT_ALL_SUCCEEDED
    assert result.batch_status == BATCH_STATUS_WRITTEN_BACK
    assert result.succeeded == 3 and result.failed == 0 and result.skipped == 0
    assert len(calls) == 3
    assert {i["ticket_no"] for i in result.items} == {"T-0001", "T-0002", "T-0003"}
    assert calls[0]["explanation"] == "床旁核对一致"
    for stay, item in (("S1", "ZL0010"), ("S2", "HL0040"), ("S3", "ZL0010")):
        assert get_verdict(conn, BATCH, stay, item)["state"] == "written_back"
        assert get_receipt(conn, idempotency_key(stay, item, BATCH))["status"] == "ok"
    assert len(list_receipts(conn, BATCH)) == 3
    assert len(list_confirmations(conn, BATCH)) == 3
    assert len(list_transitions(conn, BATCH)) == 6
    assert store_batch_status(conn) == BATCH_STATUS_WRITTEN_BACK
    audit_actions = [a["action"] for a in replay_audit(conn, BATCH)]
    assert "batch_writeback_completed" in audit_actions

    # 再点一次批量确认：全部命中首次回执号，不再出站
    result_again = confirm_batch(conn, batch_id=BATCH, operator="E1001", outbound=outbound,
                                 now="2026-12-15T09:06:00Z")
    assert len(calls) == 3
    assert result_again.status == RESULT_ALL_SUCCEEDED
    assert result_again.batch_status == BATCH_STATUS_WRITTEN_BACK
    assert result_again.succeeded == 3 and result_again.failed == 0
    assert all(i["outcome"] == "duplicate" and i["outbound_calls"] == 0 for i in result_again.items)
    assert len(list_receipts(conn, BATCH)) == 3
    assert len(list_transitions(conn, BATCH)) == 6
    conn.close()


def store_batch_status(conn):
    from fee_audit.state.store import get_batch

    return get_batch(conn, BATCH)["status"]


def test_部分成功时失败笔保留judged并写明原因且批次不改写为已写回(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed_batch(conn, [
        _verdict("S1", "ZL0010"),
        _verdict("S2", "HL0040"),
        _verdict("S3", "ZL0010"),
    ])
    outbound, calls = _counting_outbound(fail_items=("S2+HL0040",))
    result = confirm_batch(conn, batch_id=BATCH, operator="E1001", outbound=outbound,
                           now="2026-12-15T09:05:00Z")
    by_key = {i["key"]: i for i in result.items}
    assert result.status == RESULT_PARTIAL
    assert result.batch_status == BATCH_STATUS_PARTIAL
    assert result.succeeded == 2 and result.failed == 1 and result.skipped == 0
    assert len(calls) == 3
    assert store_batch_status(conn) == BATCH_STATUS_PARTIAL != BATCH_STATUS_WRITTEN_BACK

    failed = by_key["S2+HL0040"]
    assert failed["ok"] is False and failed["outcome"] == "failed"
    assert failed["error_code"] == "WRITEBACK_REJECTED" and "拒绝" in failed["error"]
    assert failed["state_before"] == "judged" and failed["state_after"] == "judged"
    assert failed["ticket_no"] is None
    assert get_verdict(conn, BATCH, "S2", "HL0040")["state"] == "judged"
    failed_receipt = get_receipt(conn, idempotency_key("S2", "HL0040", BATCH))
    assert failed_receipt["status"] == "failed" and failed_receipt["http_status"] == 422
    assert "拒绝" in failed_receipt["response"]["error"]

    for stay, item in (("S1", "ZL0010"), ("S3", "ZL0010")):
        assert get_verdict(conn, BATCH, stay, item)["state"] == "written_back"
        assert get_receipt(conn, idempotency_key(stay, item, BATCH))["status"] == "ok"
    assert len(list_receipts(conn, BATCH)) == 3
    assert len(list_confirmations(conn, BATCH)) == 2
    assert len(list_transitions(conn, BATCH)) == 4
    actions = [(a["action"], a["target"]) for a in replay_audit(conn, BATCH)]
    assert ("writeback_failed", "S2+HL0040") in actions
    completed = [a for a in replay_audit(conn, BATCH) if a["action"] == "batch_writeback_completed"]
    assert completed and completed[0]["detail"]["failed_keys"] == ["S2+HL0040"]
    assert completed[0]["detail"]["status"] == RESULT_PARTIAL

    # 失败笔重试：只补发失败的那一笔，成功笔走重复回执不出站
    outbound2, calls2 = _counting_outbound(tickets={"S2+HL0040": "T-RETRY-2"})
    result2 = confirm_batch(conn, batch_id=BATCH, operator="E1001", outbound=outbound2,
                            now="2026-12-15T09:10:00Z")
    assert len(calls2) == 1 and calls2[0]["stay_no"] == "S2"
    by_key2 = {i["key"]: i for i in result2.items}
    assert by_key2["S2+HL0040"]["outcome"] == "written_back"
    assert by_key2["S2+HL0040"]["ticket_no"] == "T-RETRY-2"
    assert by_key2["S1+ZL0010"]["outcome"] == "duplicate"
    assert result2.status == RESULT_ALL_SUCCEEDED
    assert result2.batch_status == BATCH_STATUS_WRITTEN_BACK
    assert get_verdict(conn, BATCH, "S2", "HL0040")["state"] == "written_back"
    conn.close()


def test_全部失败批次状态且逐笔保持judged(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed_batch(conn, [
        _verdict("S1", "ZL0010"),
        _verdict("S2", "HL0040"),
    ])
    outbound, calls = _counting_outbound(fail_items=("S1+ZL0010", "S2+HL0040"))
    result = confirm_batch(conn, batch_id=BATCH, operator="E1001", outbound=outbound,
                           now="2026-12-15T09:05:00Z")
    assert result.status == RESULT_ALL_FAILED
    assert result.batch_status == BATCH_STATUS_FAILED
    assert result.succeeded == 0 and result.failed == 2 and result.eligible == 2
    assert len(calls) == 2
    assert store_batch_status(conn) == BATCH_STATUS_FAILED != BATCH_STATUS_WRITTEN_BACK
    for stay, item in (("S1", "ZL0010"), ("S2", "HL0040")):
        assert get_verdict(conn, BATCH, stay, item)["state"] == "judged"
        receipt = get_receipt(conn, idempotency_key(stay, item, BATCH))
        assert receipt["status"] == "failed" and receipt["ticket_no"] is None
    assert list_confirmations(conn, BATCH) == []
    assert list_transitions(conn, BATCH) == []
    actions = [a["action"] for a in replay_audit(conn, BATCH)]
    assert actions.count("writeback_failed") == 2
    assert "batch_writeback_completed" in actions
    assert batch_module.BATCH_STATUS_FAILED == BATCH_STATUS_FAILED
    conn.close()
