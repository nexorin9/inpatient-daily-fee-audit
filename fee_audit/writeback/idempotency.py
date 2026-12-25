"""写回幂等：键 ``stay_no + item_code + audit_batch``、唯一约束与单飞写回。

产品承诺「同一批重投、同一笔重复点确认，只产生一张核查单并返回同一回执号」在这里落地：

  · 幂等键：``{stay_no}+{item_code}+{audit_batch}``，写回回执表对幂等键建 UNIQUE 约束；
  · 单飞写回 ``attempt_write``：``BEGIN IMMEDIATE`` 串行化同键并发写，命中已有成功回执时
    直接返回首次回执号（``called=False``、不再调用出站发送）；发送失败落 ``failed`` 回执
    （可同键重试），成功落 ``ok`` 回执；
  · 确认并写回 ``confirm_and_write``：先查首次回执（重复确认直接返回，不发第二次请求），
    再校验确认守卫（不可判定不可确认），发送成功后按状态机走 ``judged → confirmed →
    written_back``；发送失败保持原状态（judged）并写明失败原因，不把整批标成已写回。
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from ..state import store
from ..state.store import utc_now
from ..state.transitions import (
    CONFIRMED,
    JUDGED,
    PENDING,
    UNDETERMINED,
    UNDETERMINED_VERDICT,
    WRITTEN_BACK,
    IllegalTransitionError,
    StateMachine,
    UnknownVerdictError,
    confirm_block_reason,
)

IDEMPOTENCY_SEP = "+"
TICKET_NO_FIELDS = ("ticket_no", "receipt_no", "ticket_id")


class IdempotencyError(RuntimeError):
    """幂等键非法或写回结果不可识别。"""


def idempotency_key(stay_no: str, item_code: str, audit_batch: str) -> str:
    """构造幂等键：stay_no + item_code + audit_batch（三段都不能为空）。"""
    parts = [stay_no, item_code, audit_batch]
    if any(not isinstance(p, str) or not p.strip() for p in parts):
        raise IdempotencyError(f"幂等键三段均不能为空：stay_no={stay_no!r} item_code={item_code!r} "
                               f"audit_batch={audit_batch!r}")
    if any(IDEMPOTENCY_SEP in p for p in parts):
        raise IdempotencyError(f"幂等键各段不得含分隔符 {IDEMPOTENCY_SEP!r}：{parts!r}")
    return IDEMPOTENCY_SEP.join(p.strip() for p in parts)


def parse_idempotency_key(key: str) -> tuple[str, str, str]:
    parts = key.split(IDEMPOTENCY_SEP)
    if len(parts) != 3 or any(not p.strip() for p in parts):
        raise IdempotencyError(f"幂等键格式应为 stay_no+item_code+audit_batch：{key!r}")
    return parts[0], parts[1], parts[2]


@dataclass
class WritebackAttempt:
    """一次幂等写回尝试的结果。"""

    key: str
    ok: bool
    created: bool
    called: bool
    ticket_no: str | None = None
    status: str = "ok"
    receipt: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None
    outbound_calls: int = 0
    http_status: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "ok": self.ok,
            "created": self.created,
            "called": self.called,
            "ticket_no": self.ticket_no,
            "status": self.status,
            "receipt": self.receipt,
            "error": self.error,
            "error_code": self.error_code,
            "outbound_calls": self.outbound_calls,
            "http_status": self.http_status,
        }


def _extract_ticket_no(response: Any) -> str | None:
    if isinstance(response, Mapping):
        for name in TICKET_NO_FIELDS:
            value = response.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip()
        data = response.get("data")
        if isinstance(data, Mapping):
            for name in TICKET_NO_FIELDS:
                value = data.get(name)
                if isinstance(value, str) and value.strip():
                    return value.strip()
    return None


def _set_receipt(
    conn: sqlite3.Connection,
    *,
    key: str,
    batch_id: str,
    stay_no: str,
    item_code: str,
    status: str,
    ticket_no: str | None,
    http_status: int | None,
    response: Mapping[str, Any] | None,
    timestamp: str,
    insert: bool,
) -> None:
    response_json = json.dumps(dict(response or {}), ensure_ascii=False, sort_keys=True)
    if insert:
        conn.execute(
            """
            INSERT INTO writeback_receipts(batch_id, stay_no, item_code, idempotency_key,
                                           ticket_no, status, http_status, response_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (batch_id, stay_no, item_code, key, ticket_no, status, http_status, response_json, timestamp),
        )
    else:
        conn.execute(
            """
            UPDATE writeback_receipts
               SET status = ?, ticket_no = ?, http_status = ?, response_json = ?
             WHERE idempotency_key = ?
            """,
            (status, ticket_no, http_status, response_json, key),
        )


def attempt_write(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    stay_no: str,
    item_code: str,
    audit_batch: str,
    send: Callable[[str], Mapping[str, Any]],
    now: str | None = None,
) -> WritebackAttempt:
    """按幂等键单飞写回：已有成功回执直接返回（不调用 send），并发同键只落一条记录。"""
    key = idempotency_key(stay_no, item_code, audit_batch)
    timestamp = now or utc_now()
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = store.get_receipt(conn, key)
        if existing is not None and existing.get("status") == "ok" and existing.get("ticket_no"):
            conn.commit()
            return WritebackAttempt(
                key=key, ok=True, created=False, called=False,
                ticket_no=str(existing["ticket_no"]), status="ok", receipt=existing,
                outbound_calls=0, http_status=existing.get("http_status"),
            )
        need_insert = existing is None
        _set_receipt(
            conn, key=key, batch_id=batch_id, stay_no=stay_no, item_code=item_code,
            status="in_flight", ticket_no=None, http_status=None, response={},
            timestamp=timestamp, insert=need_insert,
        )
        try:
            response = send(key)
        except Exception as exc:  # 出站失败：落 failed 回执（不占成功回执），原状态不变
            error_code = getattr(exc, "code", None) or type(exc).__name__
            http_status = getattr(exc, "status", None) or getattr(exc, "http_status", None)
            _set_receipt(
                conn, key=key, batch_id=batch_id, stay_no=stay_no, item_code=item_code,
                status="failed", ticket_no=None, http_status=http_status,
                response={"error": str(exc), "error_code": error_code},
                timestamp=timestamp, insert=False,
            )
            conn.commit()
            receipt = store.get_receipt(conn, key)
            return WritebackAttempt(
                key=key, ok=False, created=True, called=True, ticket_no=None, status="failed",
                receipt=receipt, error=str(exc), error_code=str(error_code),
                outbound_calls=1, http_status=http_status,
            )
        ticket_no = _extract_ticket_no(response)
        if not ticket_no:
            message = f"HIS 写回响应缺少回执号（ticket_no）：{response!r}"
            _set_receipt(
                conn, key=key, batch_id=batch_id, stay_no=stay_no, item_code=item_code,
                status="failed", ticket_no=None, http_status=None,
                response={"error": message, "error_code": "MISSING_TICKET_NO"},
                timestamp=timestamp, insert=False,
            )
            conn.commit()
            receipt = store.get_receipt(conn, key)
            return WritebackAttempt(
                key=key, ok=False, created=True, called=True, ticket_no=None, status="failed",
                receipt=receipt, error=message, error_code="MISSING_TICKET_NO",
                outbound_calls=1,
            )
        http_status = response.get("http_status") if isinstance(response, Mapping) else None
        _set_receipt(
            conn, key=key, batch_id=batch_id, stay_no=stay_no, item_code=item_code,
            status="ok", ticket_no=ticket_no, http_status=http_status,
            response=response if isinstance(response, Mapping) else {},
            timestamp=timestamp, insert=False,
        )
        conn.commit()
        receipt = store.get_receipt(conn, key)
        return WritebackAttempt(
            key=key, ok=True, created=True, called=True, ticket_no=ticket_no, status="ok",
            receipt=receipt, outbound_calls=1, http_status=http_status,
        )
    except Exception:
        if conn.in_transaction:
            conn.rollback()
        raise


def confirm_and_write(
    conn: sqlite3.Connection,
    *,
    batch_id: str,
    stay_no: str,
    item_code: str,
    operator: str,
    send: Callable[[str], Mapping[str, Any]],
    explanation: str | None = None,
    audit_batch: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """确认一笔并幂等写回：重复确认返回首次回执号且不再出站；成功后状态到 written_back。

    失败（出站失败）时该笔保持原状态（judged），返回 ``ok=False`` 与失败原因，
    由批处理编排（任务 37）逐个汇总，不把整批标成已写回。
    """
    key = idempotency_key(stay_no, item_code, audit_batch or batch_id)
    timestamp = now or utc_now()
    row = store.get_verdict(conn, batch_id, stay_no, item_code)
    if row is None:
        raise UnknownVerdictError(
            f"状态库中找不到逐笔判定：batch={batch_id} stay={stay_no} item={item_code}"
        )
    existing = store.get_receipt(conn, key)
    if existing is not None and existing.get("status") == "ok" and existing.get("ticket_no"):
        return {
            "ok": True,
            "duplicate": True,
            "key": key,
            "ticket_no": str(existing["ticket_no"]),
            "outbound_calls": 0,
            "receipt": existing,
            "state": row["state"],
            "error": None,
        }
    guard = confirm_block_reason(row)
    if guard is not None:
        code = (
            "UNDETERMINED_NOT_CONFIRMABLE"
            if row.get("verdict") == UNDETERMINED_VERDICT or row.get("state") == UNDETERMINED
            else "ILLEGAL_TRANSITION"
        )
        raise IllegalTransitionError(
            guard, from_state=str(row["state"]), to_state=CONFIRMED,
            stay_no=stay_no, item_code=item_code, code=code,
        )
    attempt = attempt_write(
        conn, batch_id=batch_id, stay_no=stay_no, item_code=item_code,
        audit_batch=audit_batch or batch_id, send=send, now=timestamp,
    )
    if not attempt.ok:
        store.write_audit(
            conn, operator=operator, action="writeback_failed", batch_id=batch_id,
            target=f"{stay_no}+{item_code}",
            detail={"key": key, "error": attempt.error, "error_code": attempt.error_code,
                    "state": row["state"]},
            now=timestamp,
        )
        return {
            "ok": False,
            "duplicate": False,
            "key": key,
            "ticket_no": None,
            "outbound_calls": attempt.outbound_calls,
            "receipt": attempt.receipt,
            "state": row["state"],
            "error": attempt.error,
            "error_code": attempt.error_code,
        }
    if not attempt.created:
        # 并发确认撞上同一幂等键：另一请求已写入成功回执并推进状态，这里只返回首次回执号
        latest = store.get_verdict(conn, batch_id, stay_no, item_code)
        return {
            "ok": True,
            "duplicate": True,
            "key": key,
            "ticket_no": attempt.ticket_no,
            "outbound_calls": 0,
            "receipt": attempt.receipt,
            "state": latest["state"] if latest is not None else row["state"],
            "error": None,
        }
    machine = StateMachine(conn)
    state = str(row["state"])
    if state in (JUDGED, PENDING):
        if state == PENDING:
            machine.judge(batch_id, stay_no, item_code, verdict_value=str(row["verdict"]),
                          operator="SYSTEM", reason="确认前未判定兜底", now=timestamp)
        machine.confirm(batch_id, stay_no, item_code, operator=operator,
                        explanation=explanation, now=timestamp)
        state = CONFIRMED
    if state == CONFIRMED:
        machine.mark_written_back(
            batch_id, stay_no, item_code, operator=operator,
            reason=f"HIS 回执号 {attempt.ticket_no}", now=timestamp,
        )
        state = WRITTEN_BACK
    return {
        "ok": True,
        "duplicate": not attempt.created,
        "key": key,
        "ticket_no": attempt.ticket_no,
        "outbound_calls": attempt.outbound_calls,
        "receipt": attempt.receipt,
        "state": state,
        "error": None,
    }
