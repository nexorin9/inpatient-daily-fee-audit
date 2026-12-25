"""适配器测试夹具：同一份脱敏样例三种形态（CSV 文件 / SQLite 只读视图 / 本地 HTTP 桩）。"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from fee_audit.adapters.base import FeeItem, StayRecord, Transfer

STUB_TOKEN = "test-his-token"


def canonical_stays() -> list[StayRecord]:
    """覆盖全部字段的脱敏样例：转科、跨零点、按日 + 非按日、多行同项目。"""
    a = StayRecord(
        stay_no="S2026-9001", in_at=datetime(2026, 3, 2, 23, 50), out_at=datetime(2026, 3, 11, 9, 20),
        actual_stay_days=9, dept_path=["0103"], transfers=[],
        fee_items=[
            FeeItem("HL0040", "护理费", "0103", date(2026, 3, 3), 5, "天", "pending"),
            FeeItem("JC0020", "诊察费", "0103", date(2026, 3, 3), 1, "次", "pending"),
            FeeItem("ZL0010", "床位费", "0103", date(2026, 3, 3), 5, "天", "pending"),
            FeeItem("ZL0010", "床位费", "0103", date(2026, 3, 9), 4, "天", "pending"),
        ],
        stay_row_ref="pending",
    )
    b = StayRecord(
        stay_no="S2026-9002", in_at=datetime(2026, 3, 5, 8, 0), out_at=datetime(2026, 3, 15, 10, 0),
        actual_stay_days=10, dept_path=["0103", "0105"],
        transfers=[Transfer(out_at=datetime(2026, 3, 8, 9, 0), dept_from="0103",
                            in_at=datetime(2026, 3, 8, 9, 0), dept_to="0105")],
        fee_items=[
            FeeItem("ZL0010", "床位费", "0103", date(2026, 3, 8), 3, "天", "pending"),
            FeeItem("JC0020", "诊察费", "0105", date(2026, 3, 11), 1, "次", "pending"),
            FeeItem("ZL0010", "床位费", "0105", date(2026, 3, 11), 7, "天", "pending"),
        ],
        stay_row_ref="pending",
    )
    for stay in (a, b):
        stay.fee_items.sort(key=lambda f: (f.fee_date, f.item_code))
    return [a, b]


def write_sample_csv_batch(stays: list[StayRecord], batch_dir: str) -> str:
    """按医保局格式写 CSV 样例（结算清单 GB18030 / 费用明细 UTF-8-SIG）。"""
    import csv
    import io

    SETTLEMENT_HEADER = ["清单流水号", "住院号", "姓名", "性别", "出生日期", "入院时间", "转科时间", "出院时间",
                         "入院科别代码", "入院科别名称", "转科科别代码", "转科科别名称", "出院科别代码",
                         "实际住院天数", "主要诊断编码", "离院方式"]
    FEE_HEADER = ["住院号", "项目编码", "项目名称", "科室编码", "费用日期", "收费数量", "计价单位", "备注"]

    def _csv_bytes(header, rows, encoding):
        buf = io.StringIO(newline="")
        w = csv.writer(buf, lineterminator="\n")
        w.writerow(header)
        for row in rows:
            w.writerow(row)
        return buf.getvalue().encode(encoding)

    os.makedirs(batch_dir, exist_ok=True)
    s_rows, f_rows = [], []
    for seq, stay in enumerate(stays, start=1):
        first = stay.dept_path[0] if stay.dept_path else ""
        transfer = stay.transfers[0] if stay.transfers else None
        s_rows.append([
            f"LS{seq:08d}", stay.stay_no, f"测试{seq}", "男" if seq % 2 else "女", "1970-01-01",
            stay.in_at.strftime("%Y-%m-%d %H:%M:%S"),
            transfer.in_at.strftime("%Y-%m-%d %H:%M:%S") if transfer else "",
            stay.out_at.strftime("%Y-%m-%d %H:%M:%S"),
            first, "心血管内科",
            transfer.dept_to if transfer else "", "呼吸内科" if transfer else "",
            transfer.dept_to if transfer else first,
            str(stay.actual_stay_days), "I21.0", "1",
        ])
        for item in stay.fee_items:
            f_rows.append([stay.stay_no, item.item_code, item.item_name, item.dept_code,
                           item.fee_date.isoformat(), str(item.billed_qty), item.unit, ""])
    open(os.path.join(batch_dir, "settlement_list.csv"), "wb").write(
        _csv_bytes(SETTLEMENT_HEADER, s_rows, "gb18030"))
    open(os.path.join(batch_dir, "daily_fee_detail.csv"), "wb").write(
        _csv_bytes(FEE_HEADER, f_rows, "utf-8-sig"))
    return batch_dir


def build_views_database(stays: list[StayRecord], db_path: str, *, skip_views: tuple[str, ...] = ()) -> str:
    """把样例灌进 SQLite 只读视图库（三视图对应 HIS 只读视图），返回 sqlite DSN。"""
    if os.path.exists(db_path):
        os.remove(db_path)
    conn = sqlite3.connect(db_path)
    cur = conn.cursor()
    cur.execute("""CREATE TABLE v_stay_days (住院号 TEXT, 入院时间 TEXT, 出院时间 TEXT,
                   实际住院天数 INTEGER, 入院科别代码 TEXT, 转科科别代码 TEXT, 转科时间 TEXT)""")
    cur.execute("""CREATE TABLE v_ip_admit_transfer (住院号 TEXT, 转科时间 TEXT,
                   转出科室代码 TEXT, 转入科室代码 TEXT)""")
    cur.execute("""CREATE TABLE v_inpatient_daily_fee (住院号 TEXT, 项目编码 TEXT, 项目名称 TEXT,
                   科室编码 TEXT, 费用日期 TEXT, 收费数量 INTEGER, 计价单位 TEXT)""")
    for stay in stays:
        transfer = stay.transfers[0] if stay.transfers else None
        cur.execute("INSERT INTO v_stay_days VALUES (?,?,?,?,?,?,?)", (
            stay.stay_no, stay.in_at.strftime("%Y-%m-%d %H:%M:%S"), stay.out_at.strftime("%Y-%m-%d %H:%M:%S"),
            stay.actual_stay_days, stay.dept_path[0] if stay.dept_path else "",
            transfer.dept_to if transfer else "", transfer.in_at.strftime("%Y-%m-%d %H:%M:%S") if transfer else "",
        ))
        for t in stay.transfers:
            cur.execute("INSERT INTO v_ip_admit_transfer VALUES (?,?,?,?)", (
                stay.stay_no, t.in_at.strftime("%Y-%m-%d %H:%M:%S"), t.dept_from, t.dept_to))
        for item in sorted(stay.fee_items, key=lambda f: (f.fee_date, f.item_code)):
            cur.execute("INSERT INTO v_inpatient_daily_fee VALUES (?,?,?,?,?,?,?)", (
                stay.stay_no, item.item_code, item.item_name, item.dept_code,
                item.fee_date.isoformat(), item.billed_qty, item.unit))
    for view in skip_views:
        cur.execute(f"DROP TABLE {view}")
    conn.commit()
    conn.close()
    return f"sqlite:///{db_path}"


def stay_payload(stay: StayRecord) -> dict[str, Any]:
    raw = stay.to_dict()
    raw.pop("field_sources", None)
    raw.pop("missing_columns", None)
    raw.pop("stay_row_ref", None)
    for item in raw["fee_items"]:
        item.pop("row_ref", None)
        item.pop("daily_flag", None)
    raw["op_dates"] = []
    return raw


class StubState:
    def __init__(self, stays: list[StayRecord]):
        self.stays = {s.stay_no: stay_payload(s) for s in stays}
        self.plan: dict[str, list[Any]] = {}
        self.calls: dict[str, int] = {}
        self.auth_seen: list[str] = []
        self.base_url = ""

    def next_action(self, stay_no: str) -> Any:
        self.calls[stay_no] = self.calls.get(stay_no, 0) + 1
        actions = self.plan.get(stay_no)
        if actions:
            action = actions.pop(0) if len(actions) > 1 else actions[0]
            return action
        return "ok"


def start_his_stub(stays: list[StayRecord]) -> tuple[StubState, ThreadingHTTPServer, str]:
    """本地 HTTP 桩：GET /api/v1/inpatient/stays/{stay_no}，Bearer 校验；可按住院号编排失败序列。"""
    state = StubState(stays)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):  # 静默
            return

        def _send(self, code: int, body: dict | None = None, extra: dict | None = None):
            data = json.dumps(body or {}, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(data)
            except Exception:
                pass

        def do_GET(self):  # noqa: N802
            prefix = "/api/v1/inpatient/stays/"
            if not self.path.startswith(prefix):
                return self._send(404, {"error": "not found"})
            stay_no = self.path[len(prefix):].split("?")[0]
            auth = self.headers.get("Authorization", "")
            state.auth_seen.append(auth)
            if auth != f"Bearer {STUB_TOKEN}":
                return self._send(401, {"error": "unauthorized"})
            action = state.next_action(stay_no)
            if isinstance(action, str) and action.startswith("sleep:"):
                time.sleep(float(action.split(":", 1)[1]))
                action = "ok"
            if action == "ok":
                payload = state.stays.get(stay_no)
                if payload is None:
                    return self._send(404, {"error": "stay not found"})
                return self._send(200, payload)
            if action == "rate_limit":
                return self._send(429, {"error": "too many requests"}, {"Retry-After": "0"})
            if action == 401:
                return self._send(401, {"error": "unauthorized"})
            if action == 404:
                return self._send(404, {"error": "stay not found"})
            return self._send(int(action), {"error": "server error"})

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    state.base_url = f"http://127.0.0.1:{server.server_address[1]}"
    return state, server, state.base_url
