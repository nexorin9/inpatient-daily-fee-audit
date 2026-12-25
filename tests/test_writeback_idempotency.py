"""任务 35：写回幂等键（stay_no+item_code+audit_batch）、重复投递 / 重复确认 / 并发确认。"""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
import time

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.report.batch_runner import run_batch  # noqa: E402
from fee_audit.state import store  # noqa: E402
from fee_audit.state.store import (  # noqa: E402
    get_receipt,
    get_verdict,
    list_confirmations,
    list_receipts,
    list_transitions,
    open_store,
    save_verdicts,
)
from fee_audit.writeback.idempotency import (  # noqa: E402
    IdempotencyError,
    attempt_write,
    confirm_and_write,
    idempotency_key,
    parse_idempotency_key,
)

BATCH = "batch_20260315"
STAY = "S2026-0001"
ITEM = "ZL0010"
SAMPLE_BATCH = os.path.join(PROJECT_ROOT, "tests", "samples", "batch_20260315")


def _seed(conn, *, state="judged", verdict="违规", stay_no=STAY, item_code=ITEM):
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
    result = save_verdicts(conn, BATCH, [record])
    assert result.accepted == 1


def test_幂等键构造与解析():
    key = idempotency_key("S2026-0001", "ZL0010", "batch_20260315")
    assert key == "S2026-0001+ZL0010+batch_20260315"
    assert parse_idempotency_key(key) == ("S2026-0001", "ZL0010", "batch_20260315")
    for args in (("", "ZL0010", "batch"), ("S1", " ", "batch"), ("S1", "ZL0010", "")):
        with pytest.raises(IdempotencyError):
            idempotency_key(*args)
    with pytest.raises(IdempotencyError):
        idempotency_key("S+1", "ZL0010", "batch")
    with pytest.raises(IdempotencyError):
        parse_idempotency_key("S1+ZL0010")


def test_重复写回只产生一张核查单并返回首次回执号(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    key = idempotency_key(STAY, ITEM, BATCH)
    calls: list[str] = []

    def send(k: str):
        calls.append(k)
        return {"ticket_no": "T-0001", "http_status": 201}

    first = attempt_write(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM,
                          audit_batch=BATCH, send=send, now="2026-12-15T09:05:00Z")
    assert first.ok and first.created and first.called and first.outbound_calls == 1
    assert first.ticket_no == "T-0001" and calls == [key]

    second = attempt_write(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM,
                           audit_batch=BATCH, send=send, now="2026-12-15T09:06:00Z")
    assert second.ok and not second.created and not second.called and second.outbound_calls == 0
    assert second.ticket_no == "T-0001"
    assert calls == [key]  # 第二次没有发出站请求
    receipts = list_receipts(conn, BATCH)
    assert len(receipts) == 1
    assert receipts[0]["idempotency_key"] == key and receipts[0]["ticket_no"] == "T-0001"
    assert receipts[0]["status"] == "ok" and receipts[0]["created_at"] == "2026-12-15T09:05:00Z"
    # 数据库唯一约束兜底：同幂等键第二条记录插不进去
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO writeback_receipts(batch_id, stay_no, item_code, idempotency_key, "
            "ticket_no, status, http_status, response_json, created_at) VALUES (?,?,?,?,?,?,?,?,?)",
            (BATCH, STAY, ITEM, key, "T-9999", "ok", 201, "{}", "2026-12-15T09:07:00Z"),
        )
    conn.close()


def test_写回失败落failed回执后可同键重试成功(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    calls = {"n": 0}

    def flaky_send(key: str):
        calls["n"] += 1
        if calls["n"] == 1:
            raise TimeoutError("HIS 写回超时")
        return {"ticket_no": "T-0002", "http_status": 201}

    first = attempt_write(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM,
                          audit_batch=BATCH, send=flaky_send)
    assert not first.ok and first.status == "failed" and first.ticket_no is None
    assert first.outbound_calls == 1 and "超时" in (first.error or "")
    failed = get_receipt(conn, idempotency_key(STAY, ITEM, BATCH))
    assert failed["status"] == "failed" and failed["ticket_no"] is None
    retry = attempt_write(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM,
                          audit_batch=BATCH, send=flaky_send)
    assert retry.ok and retry.ticket_no == "T-0002" and calls["n"] == 2
    assert len(list_receipts(conn, BATCH)) == 1
    assert get_receipt(conn, idempotency_key(STAY, ITEM, BATCH))["status"] == "ok"
    conn.close()


def test_重复确认同一笔返回首次回执号且不发第二次出站请求(tmp_path):
    conn = open_store(tmp_path / "state.sqlite3")
    _seed(conn)
    calls: list[str] = []

    def send(key: str):
        calls.append(key)
        return {"ticket_no": "T-0003", "http_status": 201}

    first = confirm_and_write(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM,
                              operator="E1001", send=send, explanation="核对无误",
                              now="2026-12-15T09:05:00Z")
    assert first["ok"] and not first["duplicate"] and first["outbound_calls"] == 1
    assert first["ticket_no"] == "T-0003" and first["state"] == "written_back"
    assert len(calls) == 1
    row = get_verdict(conn, BATCH, STAY, ITEM)
    assert row["state"] == "written_back"
    assert row["confirmed_by"] == "E1001"
    assert len(list_confirmations(conn, BATCH)) == 1
    assert len(list_receipts(conn, BATCH)) == 1
    assert len(list_transitions(conn, BATCH)) == 2

    for attempt in range(2):
        again = confirm_and_write(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM,
                                  operator="E1001", send=send, now="2026-12-15T09:06:00Z")
        assert again["ok"] and again["duplicate"] is True
        assert again["ticket_no"] == "T-0003" and again["outbound_calls"] == 0
    assert len(calls) == 1  # 重复确认从未发出第二次出站请求
    assert len(list_receipts(conn, BATCH)) == 1
    assert len(list_confirmations(conn, BATCH)) == 1
    assert len(list_transitions(conn, BATCH)) == 2
    conn.close()


def test_并发两次确认同键只落一条记录只发一次出站(tmp_path):
    db_path = tmp_path / "state.sqlite3"
    seed_conn = open_store(db_path)
    _seed(seed_conn)
    seed_conn.close()

    barrier = threading.Barrier(2)
    calls: list[str] = []
    lock = threading.Lock()

    def send(key: str):
        time.sleep(0.2)  # 拉长发送窗口，迫使第二个确认并发撞上同一幂等键
        with lock:
            calls.append(key)
        return {"ticket_no": "T-CONC-1", "http_status": 201}

    results: list[dict] = []
    errors: list[BaseException] = []

    def worker():
        conn = open_store(db_path)
        try:
            barrier.wait()
            result = confirm_and_write(conn, batch_id=BATCH, stay_no=STAY, item_code=ITEM,
                                       operator="E1001", send=send, explanation="并发确认",
                                       now="2026-12-15T09:05:00Z")
            with lock:
                results.append(result)
        except BaseException as exc:  # noqa: BLE001 - 线程内错误收集后重抛
            errors.append(exc)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=15)

    assert not errors, f"并发确认抛错：{errors!r}"
    assert len(results) == 2
    assert all(r["ok"] and r["ticket_no"] == "T-CONC-1" for r in results)
    assert sorted(r["outbound_calls"] for r in results) == [0, 1]
    assert sum(1 for r in results if r["duplicate"]) == 1
    assert len(calls) == 1

    conn = open_store(db_path)
    receipts = list_receipts(conn, BATCH)
    assert len(receipts) == 1 and receipts[0]["ticket_no"] == "T-CONC-1"
    assert receipts[0]["idempotency_key"] == idempotency_key(STAY, ITEM, BATCH)
    assert len(list_confirmations(conn, BATCH)) == 1
    assert len(list_transitions(conn, BATCH)) == 2
    assert get_verdict(conn, BATCH, STAY, ITEM)["state"] == "written_back"
    conn.close()


def test_重复投递同一批次不产生第二批结论也不产生第二张核查单(tmp_path):
    catalog = load_catalog()
    out_root = tmp_path / "reports"
    first = run_batch(SAMPLE_BATCH, out_root, catalog)
    assert first.duplicate_delivery is False and first.verdict_count == 7
    assert first.processed_this_run == first.stay_count
    conclusion_path = tmp_path / "reports" / "batch_20260315" / "conclusion.json"
    first_bytes = conclusion_path.read_bytes()

    conn = open_store(tmp_path / "state.sqlite3")
    import json

    conclusion = json.loads(conclusion_path.read_text(encoding="utf-8"))
    calls: list[str] = []

    def send(key: str):
        calls.append(key)
        return {"ticket_no": f"T-{len(calls):04d}", "http_status": 201}

    tickets = {}
    for verdict in conclusion.values():
        if verdict["verdict"] == "不可判定":
            continue
        key = idempotency_key(verdict["stay_no"], verdict["item_code"], "batch_20260315")
        attempt = attempt_write(conn, batch_id="batch_20260315", stay_no=verdict["stay_no"],
                                item_code=verdict["item_code"], audit_batch="batch_20260315",
                                send=send)
        assert attempt.ok
        tickets[key] = attempt.ticket_no
    assert len(calls) == len(tickets) == 6
    assert len(list_receipts(conn, "batch_20260315")) == 6

    # 同批重投：不重算、不重写结论、不出第二张单
    second = run_batch(SAMPLE_BATCH, out_root, catalog)
    assert second.duplicate_delivery is True
    assert second.processed_this_run == 0
    assert second.tickets_created == 0 and second.writeback_count == 0
    assert conclusion_path.read_bytes() == first_bytes
    for key, ticket_no in tickets.items():
        stay_no, item_code, audit_batch = parse_idempotency_key(key)
        again = attempt_write(conn, batch_id="batch_20260315", stay_no=stay_no,
                              item_code=item_code, audit_batch=audit_batch, send=send)
        assert again.ok and again.ticket_no == ticket_no and again.outbound_calls == 0
    assert len(calls) == 6
    assert len(list_receipts(conn, "batch_20260315")) == 6
    conn.close()
