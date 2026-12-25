"""本机 SQLite 状态存储：六类记录 + 幂等迁移 + 结论入库校验 + 审计行回放。

六类记录（表名与业务含义一一对应）：

  · batches            批次（批次号、口径版本、输入指纹、笔数、状态）
  · verdicts           逐笔判定（规则 ID / 依据条款号 / row_ref / 口径版本 / 确认人与时间）
  · transitions        状态迁移（操作者、时间、前后状态）
  · confirmations      确认记录（确认 / 退回、操作者、时间、说明）
  · writeback_receipts 写回回执（幂等键、回执号、HTTP 状态）
  · audit_log          审计行（操作者工号、时间戳、动作类型、对象、明细）

纪律：缺 rule_id / basis_ref / row_ref / catalog_version 的结论不入库，拒收并计数
（``StoreWriteResult.rejected`` / ``rejected_by_field``）；不静默丢弃、不补造字段。
不可判定（undetermined）结论没有适用条款，其依据就是拒判原因，落库时 ``basis_ref``
记为 ``拒判依据：<reject_reason>``，拒判原因本身缺失仍按缺 basis_ref 拒收。
"""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

SCHEMA_VERSION = 1
DEFAULT_DB_ENV = "CF_STATE_DB"
DEFAULT_DB_RELATIVE = Path("state") / "fee_audit_state.sqlite3"

#: 六类业务记录（不含迁移版本表 schema_migrations）
TABLES = (
    "batches",
    "verdicts",
    "transitions",
    "confirmations",
    "writeback_receipts",
    "audit_log",
)

#: 每条结论必须落库的追溯字段（缺任一字段即拒收）
REQUIRED_TRACE_FIELDS = ("rule_id", "basis_ref", "row_ref", "catalog_version")

UNDETERMINED = "不可判定"
UNDETERMINED_BASIS_PREFIX = "拒判依据："

CONFIRM_DECISION_CONFIRM = "confirmed"
CONFIRM_DECISION_REJECT = "rejected"
CONFIRM_DECISIONS = (CONFIRM_DECISION_CONFIRM, CONFIRM_DECISION_REJECT)


class StoreError(RuntimeError):
    """状态存储错误。"""


class StoreValidationError(StoreError):
    """存储层校验失败（如非法枚举值）。"""


def utc_now() -> str:
    """统一时间戳：ISO 8601 UTC（秒精度，带 Z）。"""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_db_path(db_path: str | os.PathLike[str] | None = None) -> str:
    """解析状态库路径：显式路径 > 环境变量 CF_STATE_DB > 默认相对路径。"""
    if db_path is not None:
        return str(db_path)
    env = os.environ.get(DEFAULT_DB_ENV, "").strip()
    return env or str(DEFAULT_DB_RELATIVE)


def connect(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """打开连接并设置外键、忙等与行工厂；不自动建表（建表由 migrate 负责）。"""
    target = resolve_db_path(db_path)
    if target != ":memory:" and not target.startswith("file:"):
        parent = Path(target).expanduser().resolve().parent
        parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target, timeout=10.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    return conn


_SCHEMA_V1: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS batches (
        batch_id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        catalog_version TEXT,
        input_fingerprint TEXT,
        stay_count INTEGER NOT NULL DEFAULT 0,
        verdict_count INTEGER NOT NULL DEFAULT 0,
        status TEXT NOT NULL DEFAULT 'judged',
        meta_json TEXT NOT NULL DEFAULT '{}'
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS verdicts (
        batch_id TEXT NOT NULL,
        stay_no TEXT NOT NULL,
        item_code TEXT NOT NULL,
        rule_id TEXT NOT NULL,
        basis_ref TEXT NOT NULL,
        row_ref TEXT NOT NULL,
        catalog_version TEXT NOT NULL,
        verdict TEXT NOT NULL,
        reject_reason TEXT,
        state TEXT NOT NULL DEFAULT 'judged',
        confirmed_by TEXT,
        confirmed_at TEXT,
        payload_json TEXT NOT NULL,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (batch_id, stay_no, item_code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transitions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        stay_no TEXT NOT NULL,
        item_code TEXT NOT NULL,
        from_state TEXT,
        to_state TEXT NOT NULL,
        operator TEXT NOT NULL,
        reason TEXT,
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS confirmations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        stay_no TEXT NOT NULL,
        item_code TEXT NOT NULL,
        decision TEXT NOT NULL CHECK (decision IN ('confirmed', 'rejected')),
        confirmed_by TEXT NOT NULL,
        confirmed_at TEXT NOT NULL,
        explanation TEXT,
        UNIQUE (batch_id, stay_no, item_code)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS writeback_receipts (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT NOT NULL,
        stay_no TEXT NOT NULL,
        item_code TEXT NOT NULL,
        idempotency_key TEXT NOT NULL UNIQUE,
        ticket_no TEXT,
        status TEXT NOT NULL,
        http_status INTEGER,
        response_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS audit_log (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        batch_id TEXT,
        operator TEXT NOT NULL,
        action TEXT NOT NULL,
        target TEXT,
        detail_json TEXT NOT NULL DEFAULT '{}',
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_verdicts_batch ON verdicts(batch_id)",
    "CREATE INDEX IF NOT EXISTS idx_transitions_batch ON transitions(batch_id, id)",
    "CREATE INDEX IF NOT EXISTS idx_confirmations_batch ON confirmations(batch_id)",
    "CREATE INDEX IF NOT EXISTS idx_receipts_batch ON writeback_receipts(batch_id)",
    "CREATE INDEX IF NOT EXISTS idx_audit_batch ON audit_log(batch_id, id)",
)

_MIGRATIONS: dict[int, tuple[str, ...]] = {1: _SCHEMA_V1}


def migrate(conn: sqlite3.Connection) -> list[int]:
    """按版本执行未应用的迁移；重复执行是幂等的（返回本次新应用的版本号列表）。"""
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    applied = {int(row[0]) for row in conn.execute("SELECT version FROM schema_migrations")}
    newly: list[int] = []
    for version in sorted(_MIGRATIONS):
        if version in applied:
            continue
        statements = _MIGRATIONS[version]
        conn.execute("BEGIN IMMEDIATE")
        try:
            for sql in statements:
                conn.execute(sql)
            conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (version, utc_now()),
            )
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        newly.append(version)
    # 未提交的连接状态兜底（DDL 之外的调用可能留下事务）
    if conn.in_transaction:
        conn.commit()
    return newly


def open_store(db_path: str | os.PathLike[str] | None = None) -> sqlite3.Connection:
    """打开并迁移到最新 schema。"""
    conn = connect(db_path)
    migrate(conn)
    return conn


def schema_version(conn: sqlite3.Connection) -> int:
    rows = conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_migrations").fetchone()
    return int(rows[0]) if rows else 0


def table_names(conn: sqlite3.Connection) -> list[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
    )
    return [str(r[0]) for r in rows]


# ---------------------------------------------------------------------------
# 入库校验与拒收计数
# ---------------------------------------------------------------------------


def _as_record(record: Any) -> dict[str, Any]:
    if hasattr(record, "to_dict"):
        return dict(record.to_dict())
    if isinstance(record, Mapping):
        return dict(record)
    raise StoreValidationError(f"结论记录必须是映射或带 to_dict() 的对象：{type(record)!r}")


def _non_empty_text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_row_ref(value: Any) -> bool:
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, (list, tuple)):
        return bool(value) and all(_non_empty_text(v) for v in value)
    return False


def trace_basis_ref(record: Mapping[str, Any]) -> str:
    """结论的依据条款号；不可判定结论以拒判原因作为依据（无适用条款）。"""
    basis = record.get("basis_ref")
    if _non_empty_text(basis):
        return str(basis).strip()
    if record.get("verdict") == UNDETERMINED:
        reason = str(record.get("reject_reason") or "").strip()
        if reason:
            return UNDETERMINED_BASIS_PREFIX + reason
    return ""


def missing_trace_fields(record: Mapping[str, Any]) -> list[str]:
    """返回缺失/无效的追溯字段列表（按 REQUIRED_TRACE_FIELDS 顺序）。"""
    missing: list[str] = []
    if not _non_empty_text(record.get("rule_id")):
        missing.append("rule_id")
    if not trace_basis_ref(record):
        missing.append("basis_ref")
    if not _valid_row_ref(record.get("row_ref")):
        missing.append("row_ref")
    if not _non_empty_text(record.get("catalog_version")):
        missing.append("catalog_version")
    return missing


@dataclass
class StoreWriteResult:
    """结论入库结果：接收 / 拒收计数（按字段）。"""

    accepted: int = 0
    rejected: int = 0
    rejected_by_field: dict[str, int] = field(default_factory=dict)
    rejected_records: list[dict[str, Any]] = field(default_factory=list)
    written_keys: list[str] = field(default_factory=list)

    @property
    def rejected_total(self) -> int:
        return self.rejected

    def to_dict(self) -> dict[str, Any]:
        return {
            "accepted": self.accepted,
            "rejected": self.rejected,
            "rejected_by_field": dict(self.rejected_by_field),
            "rejected_records": list(self.rejected_records),
            "written_keys": list(self.written_keys),
        }


# ---------------------------------------------------------------------------
# 批次 / 逐笔判定
# ---------------------------------------------------------------------------


def save_batch(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    catalog_version: str = "",
    input_fingerprint: str = "",
    stay_count: int = 0,
    verdict_count: int = 0,
    status: str = "judged",
    meta: Mapping[str, Any] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """幂等写入批次记录（同 batch_id 重复写不产生第二行，保留首次 created_at）。"""
    if not _non_empty_text(batch_id):
        raise StoreValidationError("batch_id 不能为空")
    created_at = now or utc_now()
    meta_json = json.dumps(dict(meta or {}), ensure_ascii=False, sort_keys=True)
    conn.execute(
        """
        INSERT INTO batches(batch_id, created_at, catalog_version, input_fingerprint,
                            stay_count, verdict_count, status, meta_json)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(batch_id) DO UPDATE SET
            catalog_version = excluded.catalog_version,
            input_fingerprint = excluded.input_fingerprint,
            stay_count = excluded.stay_count,
            verdict_count = excluded.verdict_count,
            status = excluded.status,
            meta_json = excluded.meta_json
        """,
        (batch_id, created_at, catalog_version, input_fingerprint,
         int(stay_count), int(verdict_count), status, meta_json),
    )
    conn.commit()
    return get_batch(conn, batch_id)  # type: ignore[return-value]


def get_batch(conn: sqlite3.Connection, batch_id: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT * FROM batches WHERE batch_id = ?", (batch_id,)).fetchone()
    if row is None:
        return None
    return _batch_row(row)


def list_batches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute("SELECT * FROM batches ORDER BY created_at, batch_id").fetchall()
    return [_batch_row(r) for r in rows]


def _batch_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["meta"] = _loads_json(out.pop("meta_json", "{}"), {})
    return out


def save_verdicts(
    conn: sqlite3.Connection,
    batch_id: str,
    records: Iterable[Any],
    *,
    now: str | None = None,
) -> StoreWriteResult:
    """逐笔结论入库：缺追溯字段者拒收并计数，合格者幂等写入（同键覆盖判定内容）。"""
    if not _non_empty_text(batch_id):
        raise StoreValidationError("batch_id 不能为空")
    result = StoreWriteResult()
    recorded_at = now or utc_now()
    for raw in records:
        record = _as_record(raw)
        missing = missing_trace_fields(record)
        if missing:
            result.rejected += 1
            for name in missing:
                result.rejected_by_field[name] = result.rejected_by_field.get(name, 0) + 1
            result.rejected_records.append(
                {"stay_no": record.get("stay_no"), "item_code": record.get("item_code"),
                 "missing": missing}
            )
            continue
        stay_no = str(record.get("stay_no") or "").strip()
        item_code = str(record.get("item_code") or "").strip()
        if not stay_no or not item_code:
            result.rejected += 1
            missing_key: list[str] = []
            if not stay_no:
                missing_key.append("stay_no")
                result.rejected_by_field["stay_no"] = result.rejected_by_field.get("stay_no", 0) + 1
            if not item_code:
                missing_key.append("item_code")
                result.rejected_by_field["item_code"] = result.rejected_by_field.get("item_code", 0) + 1
            result.rejected_records.append(
                {"stay_no": record.get("stay_no"), "item_code": record.get("item_code"),
                 "missing": missing_key}
            )
            continue
        basis_ref = trace_basis_ref(record)
        row_ref = record.get("row_ref")
        row_ref_json = json.dumps(list(row_ref) if isinstance(row_ref, (list, tuple)) else [row_ref],
                                  ensure_ascii=False)
        verdict = str(record.get("verdict") or "").strip()
        default_state = "undetermined" if verdict == UNDETERMINED else "judged"
        state = str(record.get("state") or default_state)
        payload = dict(record)
        payload["basis_ref"] = basis_ref
        payload_json = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        conn.execute(
            """
            INSERT INTO verdicts(batch_id, stay_no, item_code, rule_id, basis_ref, row_ref,
                                 catalog_version, verdict, reject_reason, state,
                                 confirmed_by, confirmed_at, payload_json, recorded_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(batch_id, stay_no, item_code) DO UPDATE SET
                rule_id = excluded.rule_id,
                basis_ref = excluded.basis_ref,
                row_ref = excluded.row_ref,
                catalog_version = excluded.catalog_version,
                verdict = excluded.verdict,
                reject_reason = excluded.reject_reason,
                payload_json = excluded.payload_json
            """,
            (batch_id, stay_no, item_code, str(record["rule_id"]).strip(), basis_ref, row_ref_json,
             str(record["catalog_version"]).strip(), verdict, record.get("reject_reason"),
             state, record.get("confirmed_by"), record.get("confirmed_at"),
             payload_json, recorded_at),
        )
        result.accepted += 1
        result.written_keys.append(f"{stay_no}+{item_code}")
    conn.commit()
    return result


def _verdict_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["row_ref"] = _loads_json(out.get("row_ref"), [])
    out["payload"] = _loads_json(out.pop("payload_json", "{}"), {})
    return out


def get_verdict(conn: sqlite3.Connection, batch_id: str, stay_no: str, item_code: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM verdicts WHERE batch_id = ? AND stay_no = ? AND item_code = ?",
        (batch_id, stay_no, item_code),
    ).fetchone()
    return _verdict_row(row) if row is not None else None


def list_verdicts(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM verdicts WHERE batch_id = ? ORDER BY stay_no, item_code", (batch_id,)
    ).fetchall()
    return [_verdict_row(r) for r in rows]


def update_verdict_state(
    conn: sqlite3.Connection,
    batch_id: str,
    stay_no: str,
    item_code: str,
    state: str,
    *,
    confirmed_by: str | None = None,
    confirmed_at: str | None = None,
    commit: bool = True,
) -> None:
    """更新逐笔状态与确认追溯字段（状态合法性由 state.transitions 校验）。"""
    conn.execute(
        """
        UPDATE verdicts
           SET state = ?,
               confirmed_by = COALESCE(?, confirmed_by),
               confirmed_at = COALESCE(?, confirmed_at)
         WHERE batch_id = ? AND stay_no = ? AND item_code = ?
        """,
        (state, confirmed_by, confirmed_at, batch_id, stay_no, item_code),
    )
    if commit:
        conn.commit()


def set_batch_status(conn: sqlite3.Connection, batch_id: str, status: str, *, commit: bool = True) -> dict[str, Any] | None:
    """更新批次状态（不触碰逐笔状态与笔数）。"""
    conn.execute("UPDATE batches SET status = ? WHERE batch_id = ?", (status, batch_id))
    if commit:
        conn.commit()
    return get_batch(conn, batch_id)


def attach_explanation(
    conn: sqlite3.Connection,
    batch_id: str,
    stay_no: str,
    item_code: str,
    explanation: str | None,
    *,
    explanation_state: str = "ok",
    commit: bool = True,
) -> dict[str, Any] | None:
    """把模型/病区一句话说明挂到逐笔判定的附属字段上（绝不改 state / 不写迁移）。"""
    row = get_verdict(conn, batch_id, stay_no, item_code)
    if row is None:
        raise StoreError(f"找不到逐笔判定：{batch_id} {stay_no}+{item_code}")
    payload = dict(row["payload"])
    payload["explanation"] = explanation
    payload["explanation_state"] = explanation_state
    conn.execute(
        "UPDATE verdicts SET payload_json = ? WHERE batch_id = ? AND stay_no = ? AND item_code = ?",
        (json.dumps(payload, ensure_ascii=False, sort_keys=True), batch_id, stay_no, item_code),
    )
    if commit:
        conn.commit()
    return get_verdict(conn, batch_id, stay_no, item_code)


# ---------------------------------------------------------------------------
# 状态迁移 / 确认记录
# ---------------------------------------------------------------------------


def record_transition(
    conn: sqlite3.Connection,
    batch_id: str,
    stay_no: str,
    item_code: str,
    *,
    from_state: str | None,
    to_state: str,
    operator: str,
    reason: str | None = None,
    now: str | None = None,
    commit: bool = True,
) -> int:
    if not _non_empty_text(operator):
        raise StoreValidationError("状态迁移必须记录操作者工号")
    cur = conn.execute(
        """
        INSERT INTO transitions(batch_id, stay_no, item_code, from_state, to_state,
                                operator, reason, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (batch_id, stay_no, item_code, from_state, to_state, operator, reason, now or utc_now()),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid)


def list_transitions(
    conn: sqlite3.Connection,
    batch_id: str,
    *,
    stay_no: str | None = None,
    item_code: str | None = None,
) -> list[dict[str, Any]]:
    sql = "SELECT * FROM transitions WHERE batch_id = ?"
    args: list[Any] = [batch_id]
    if stay_no is not None:
        sql += " AND stay_no = ?"
        args.append(stay_no)
    if item_code is not None:
        sql += " AND item_code = ?"
        args.append(item_code)
    sql += " ORDER BY id"
    return [dict(r) for r in conn.execute(sql, args).fetchall()]


def record_confirmation(
    conn: sqlite3.Connection,
    batch_id: str,
    stay_no: str,
    item_code: str,
    *,
    decision: str,
    confirmed_by: str,
    explanation: str | None = None,
    now: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """写入确认记录；同键重复确认幂等返回首次记录（不产生第二条）。"""
    if decision not in CONFIRM_DECISIONS:
        raise StoreValidationError(f"非法确认动作：{decision}（只允许 confirmed / rejected）")
    if not _non_empty_text(confirmed_by):
        raise StoreValidationError("确认人不能为空")
    conn.execute(
        """
        INSERT INTO confirmations(batch_id, stay_no, item_code, decision, confirmed_by,
                                  confirmed_at, explanation)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(batch_id, stay_no, item_code) DO NOTHING
        """,
        (batch_id, stay_no, item_code, decision, confirmed_by, now or utc_now(), explanation),
    )
    if commit:
        conn.commit()
    row = conn.execute(
        "SELECT * FROM confirmations WHERE batch_id = ? AND stay_no = ? AND item_code = ?",
        (batch_id, stay_no, item_code),
    ).fetchone()
    return dict(row) if row is not None else {}


def list_confirmations(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM confirmations WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# 写回回执
# ---------------------------------------------------------------------------


def record_receipt(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    stay_no: str,
    item_code: str,
    idempotency_key: str,
    ticket_no: str | None = None,
    status: str = "ok",
    http_status: int | None = None,
    response: Mapping[str, Any] | None = None,
    now: str | None = None,
    commit: bool = True,
) -> dict[str, Any]:
    """写入写回回执；同幂等键重复写返回首次回执（不产生第二条）。"""
    if not _non_empty_text(idempotency_key):
        raise StoreValidationError("写回回执必须带幂等键")
    conn.execute(
        """
        INSERT INTO writeback_receipts(batch_id, stay_no, item_code, idempotency_key,
                                       ticket_no, status, http_status, response_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT(idempotency_key) DO NOTHING
        """,
        (batch_id, stay_no, item_code, idempotency_key, ticket_no, status, http_status,
         json.dumps(dict(response or {}), ensure_ascii=False, sort_keys=True), now or utc_now()),
    )
    if commit:
        conn.commit()
    row = conn.execute(
        "SELECT * FROM writeback_receipts WHERE idempotency_key = ?", (idempotency_key,)
    ).fetchone()
    return _receipt_row(row) if row is not None else {}


def _receipt_row(row: sqlite3.Row) -> dict[str, Any]:
    out = dict(row)
    out["response"] = _loads_json(out.pop("response_json", "{}"), {})
    return out


def get_receipt(conn: sqlite3.Connection, idempotency_key: str) -> dict[str, Any] | None:
    row = conn.execute(
        "SELECT * FROM writeback_receipts WHERE idempotency_key = ?", (idempotency_key,)
    ).fetchone()
    return _receipt_row(row) if row is not None else None


def list_receipts(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM writeback_receipts WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()
    return [_receipt_row(r) for r in rows]


# ---------------------------------------------------------------------------
# 审计行
# ---------------------------------------------------------------------------


def write_audit(
    conn: sqlite3.Connection,
    *,
    operator: str,
    action: str,
    batch_id: str | None = None,
    target: str | None = None,
    detail: Mapping[str, Any] | None = None,
    now: str | None = None,
    commit: bool = True,
) -> int:
    """写审计行：操作者工号 / 时间戳 / 动作类型（+批次、对象、明细）。"""
    if not _non_empty_text(operator):
        raise StoreValidationError("审计行必须记录操作者工号")
    if not _non_empty_text(action):
        raise StoreValidationError("审计行必须记录动作类型")
    cur = conn.execute(
        """
        INSERT INTO audit_log(batch_id, operator, action, target, detail_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (batch_id, operator, action, target,
         json.dumps(dict(detail or {}), ensure_ascii=False, sort_keys=True), now or utc_now()),
    )
    if commit:
        conn.commit()
    return int(cur.lastrowid)


def replay_audit(conn: sqlite3.Connection, batch_id: str) -> list[dict[str, Any]]:
    """按批次回放完整操作序列（按自增序号升序）。"""
    rows = conn.execute(
        "SELECT * FROM audit_log WHERE batch_id = ? ORDER BY id", (batch_id,)
    ).fetchall()
    out: list[dict[str, Any]] = []
    for row in rows:
        item = dict(row)
        item["detail"] = _loads_json(item.pop("detail_json", "{}"), {})
        out.append(item)
    return out


def _loads_json(raw: Any, default: Any) -> Any:
    if raw is None or raw == "":
        return default
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return default
