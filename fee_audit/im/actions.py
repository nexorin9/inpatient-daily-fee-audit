"""卡片回调共用动作执行器：确认 / 退回走同一状态机与唯一写回出口。

飞书按钮回调（任务 40）、企业微信自建应用模板卡片回调（任务 41）、群内回复指令（任务 42）
与 CLI 确认（任务 45）共用本执行器：业务状态只会经 ``fee_audit.state.transitions`` 推进，
写回只会经 ``fee_audit.writeback.idempotency.confirm_and_write`` 出站，幂等键
``stay_no+item_code+audit_batch`` 保证重复确认不产生第二张单。
"""

from __future__ import annotations

from typing import Any, Callable, Mapping

from ..state import store
from ..state.transitions import (
    REJECTED,
    WRITTEN_BACK,
    IllegalTransitionError,
    StateMachine,
    TransitionError,
    UnknownVerdictError,
    confirm_block_reason,
)
from ..writeback import his_client
from ..writeback.batch import BATCH_STATUS_PARTIAL, BATCH_STATUS_WRITTEN_BACK
from ..writeback.his_client import WritebackError
from ..writeback.idempotency import IdempotencyError, confirm_and_write, idempotency_key

ACTION_CONFIRM = "confirm"
ACTION_REJECT = "reject"

OUTCOME_WRITTEN_BACK = "written_back"
OUTCOME_DUPLICATE = "duplicate"
OUTCOME_REJECTED = "rejected"
OUTCOME_BLOCKED = "blocked"
OUTCOME_WRITEBACK_FAILED = "writeback_failed"
OUTCOME_UNKNOWN_ITEM = "unknown_item"
OUTCOME_INVALID_EVENT = "invalid_event"
OUTCOME_IGNORED_EVENT = "ignored_event"
OUTCOME_IN_PROGRESS = "in_progress"
OUTCOME_HANDLER_ERROR = "handler_error"


class CardActionExecutor:
    """执行一次卡片动作并返回结果字段（不含卡片渲染与通道响应）。"""

    def __init__(
        self,
        conn: Any,
        *,
        outbound: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        now: Callable[[], str] | None = None,
    ) -> None:
        self.conn = conn
        self._outbound = outbound
        self._now = now or store.utc_now

    def state_of(self, batch_id: str, stay_no: str, item_code: str, fallback: str) -> str:
        latest = store.get_verdict(self.conn, batch_id, stay_no, item_code)
        return str(latest["state"]) if latest is not None else fallback

    def refresh_batch_status(self, batch_id: str) -> None:
        """单笔回调确认/退回后刷新批次汇总状态（与批量写回口径一致）。"""
        rows = store.list_verdicts(self.conn, batch_id)
        if not rows:
            return
        states = [str(r["state"]) for r in rows]
        if WRITTEN_BACK not in states:
            return
        if all(state in (WRITTEN_BACK, REJECTED) for state in states):
            store.set_batch_status(self.conn, batch_id, BATCH_STATUS_WRITTEN_BACK)
            return
        batch = store.get_batch(self.conn, batch_id)
        if batch is not None and batch.get("status") != BATCH_STATUS_WRITTEN_BACK:
            store.set_batch_status(self.conn, batch_id, BATCH_STATUS_PARTIAL)

    def unknown_result(
        self,
        *,
        action: str | None,
        batch_id: str,
        stay_no: str,
        item_code: str,
        operator: str | None,
    ) -> dict[str, Any]:
        return {
            "ok": False,
            "outcome": OUTCOME_UNKNOWN_ITEM,
            "action": action,
            "batch_id": batch_id,
            "stay_no": stay_no,
            "item_code": item_code,
            "operator": operator,
            "state_before": None,
            "state_after": None,
            "ticket_no": None,
            "outbound_calls": 0,
            "duplicate": False,
            "message": f"状态库里找不到这一笔：批次 {batch_id} · {stay_no}+{item_code}",
            "error_code": "UNKNOWN_VERDICT",
        }

    def execute(
        self,
        *,
        action: str,
        batch_id: str,
        stay_no: str,
        item_code: str,
        operator: str,
        timestamp: str,
        reject_reason: str | None = None,
        explanation: str | None = None,
    ) -> dict[str, Any]:
        """在状态机上执行确认或退回，返回统一结果字段。"""
        row = store.get_verdict(self.conn, batch_id, stay_no, item_code)
        if row is None:
            return self.unknown_result(
                action=action, batch_id=batch_id, stay_no=stay_no, item_code=item_code, operator=operator
            )
        if action == ACTION_CONFIRM:
            return self.confirm(row, operator=operator, timestamp=timestamp, explanation=explanation)
        if action == ACTION_REJECT:
            return self.reject(row, operator=operator, timestamp=timestamp, reason=reject_reason)
        return {
            "ok": False,
            "outcome": OUTCOME_INVALID_EVENT,
            "action": action,
            "batch_id": batch_id,
            "stay_no": stay_no,
            "item_code": item_code,
            "operator": operator,
            "state_before": str(row["state"]),
            "state_after": str(row["state"]),
            "ticket_no": None,
            "outbound_calls": 0,
            "duplicate": False,
            "message": f"未知卡片动作 {action!r}：只允许 confirm / reject",
            "error_code": "UNKNOWN_ACTION",
        }

    def confirm(
        self,
        row: Mapping[str, Any],
        *,
        operator: str,
        timestamp: str,
        explanation: str | None = None,
    ) -> dict[str, Any]:
        batch_id = str(row["batch_id"])
        stay_no = str(row["stay_no"])
        item_code = str(row["item_code"])
        state_before = str(row["state"])
        base = {
            "action": ACTION_CONFIRM,
            "batch_id": batch_id,
            "stay_no": stay_no,
            "item_code": item_code,
            "operator": operator,
            "state_before": state_before,
        }
        outbound = self._outbound or his_client.post_ticket
        try:
            payload = his_client.build_ticket_payload(
                row["payload"],
                audit_batch=batch_id,
                confirmed_by=operator,
                confirmed_at=timestamp,
                explanation=explanation,
            )
        except WritebackError as exc:
            return {
                **base,
                "ok": False,
                "outcome": OUTCOME_WRITEBACK_FAILED,
                "state_after": state_before,
                "ticket_no": None,
                "outbound_calls": 0,
                "duplicate": False,
                "message": f"写回失败：{exc}",
                "error_code": exc.code,
            }

        expected_key = idempotency_key(stay_no, item_code, batch_id)
        existing_receipt = store.get_receipt(self.conn, expected_key)
        already_written = (
            existing_receipt is not None
            and existing_receipt.get("status") == "ok"
            and bool(existing_receipt.get("ticket_no"))
        )
        if not already_written:
            # 已退回 / 不可判定 / 尚未判定等不可确认情形：先走同一状态机守卫写 transition_rejected 审计行
            block_reason = confirm_block_reason(row)
            if block_reason is not None:
                try:
                    StateMachine(self.conn).confirm(
                        batch_id, stay_no, item_code, operator=operator, explanation=explanation, now=timestamp
                    )
                except IllegalTransitionError as exc:
                    return {
                        **base,
                        "ok": False,
                        "outcome": OUTCOME_BLOCKED,
                        "state_after": self.state_of(batch_id, stay_no, item_code, state_before),
                        "ticket_no": None,
                        "outbound_calls": 0,
                        "duplicate": False,
                        "message": str(exc),
                        "error_code": exc.code,
                    }
                except TransitionError as exc:
                    return {
                        **base,
                        "ok": False,
                        "outcome": OUTCOME_BLOCKED,
                        "state_after": self.state_of(batch_id, stay_no, item_code, state_before),
                        "ticket_no": None,
                        "outbound_calls": 0,
                        "duplicate": False,
                        "message": str(exc),
                        "error_code": getattr(exc, "code", type(exc).__name__),
                    }

        calls = {"n": 0}

        def _send(key: str) -> Mapping[str, Any]:
            if key != expected_key:
                raise IdempotencyError(f"幂等键不一致：{key!r} != {expected_key!r}")
            calls["n"] += 1
            return outbound(payload)

        try:
            wb = confirm_and_write(
                self.conn,
                batch_id=batch_id,
                stay_no=stay_no,
                item_code=item_code,
                operator=operator,
                send=_send,
                explanation=explanation,
                audit_batch=batch_id,
                now=timestamp,
            )
        except IllegalTransitionError as exc:
            return {
                **base,
                "ok": False,
                "outcome": OUTCOME_BLOCKED,
                "state_after": self.state_of(batch_id, stay_no, item_code, state_before),
                "ticket_no": None,
                "outbound_calls": calls["n"],
                "duplicate": False,
                "message": str(exc),
                "error_code": exc.code,
            }
        except (UnknownVerdictError, TransitionError, IdempotencyError) as exc:
            return {
                **base,
                "ok": False,
                "outcome": OUTCOME_BLOCKED,
                "state_after": self.state_of(batch_id, stay_no, item_code, state_before),
                "ticket_no": None,
                "outbound_calls": calls["n"],
                "duplicate": False,
                "message": str(exc),
                "error_code": getattr(exc, "code", type(exc).__name__),
            }

        state_after = self.state_of(batch_id, stay_no, item_code, state_before)
        if wb.get("ok"):
            is_duplicate = bool(wb.get("duplicate"))
            ticket_no = str(wb.get("ticket_no"))
            self.refresh_batch_status(batch_id)
            return {
                **base,
                "ok": True,
                "outcome": OUTCOME_DUPLICATE if is_duplicate else OUTCOME_WRITTEN_BACK,
                "state_after": state_after,
                "ticket_no": ticket_no,
                "outbound_calls": int(wb.get("outbound_calls") or 0),
                "duplicate": is_duplicate,
                "message": (
                    f"该笔此前已确认并写回，回执号 {ticket_no}"
                    if is_duplicate
                    else f"已确认并写回，回执号 {ticket_no}"
                ),
                "error_code": None,
            }
        return {
            **base,
            "ok": False,
            "outcome": OUTCOME_WRITEBACK_FAILED,
            "state_after": state_after,
            "ticket_no": None,
            "outbound_calls": int(wb.get("outbound_calls") or 0),
            "duplicate": False,
            "message": f"写回失败：{wb.get('error')}",
            "error_code": wb.get("error_code") or "WRITEBACK_FAILED",
        }

    def reject(
        self,
        row: Mapping[str, Any],
        *,
        operator: str,
        timestamp: str,
        reason: str | None = None,
    ) -> dict[str, Any]:
        batch_id = str(row["batch_id"])
        stay_no = str(row["stay_no"])
        item_code = str(row["item_code"])
        state_before = str(row["state"])
        base = {
            "action": ACTION_REJECT,
            "batch_id": batch_id,
            "stay_no": stay_no,
            "item_code": item_code,
            "operator": operator,
            "state_before": state_before,
        }
        machine = StateMachine(self.conn)
        try:
            machine.reject(
                batch_id, stay_no, item_code, operator=operator, reason=reason or "卡片退回", now=timestamp
            )
        except IllegalTransitionError as exc:
            return {
                **base,
                "ok": False,
                "outcome": OUTCOME_BLOCKED,
                "state_after": self.state_of(batch_id, stay_no, item_code, state_before),
                "ticket_no": None,
                "outbound_calls": 0,
                "duplicate": False,
                "message": str(exc),
                "error_code": exc.code,
            }
        except TransitionError as exc:
            return {
                **base,
                "ok": False,
                "outcome": OUTCOME_BLOCKED,
                "state_after": self.state_of(batch_id, stay_no, item_code, state_before),
                "ticket_no": None,
                "outbound_calls": 0,
                "duplicate": False,
                "message": str(exc),
                "error_code": getattr(exc, "code", type(exc).__name__),
            }
        state_after = self.state_of(batch_id, stay_no, item_code, state_before)
        self.refresh_batch_status(batch_id)
        return {
            **base,
            "ok": True,
            "outcome": OUTCOME_REJECTED,
            "state_after": state_after,
            "ticket_no": None,
            "outbound_calls": 0,
            "duplicate": False,
            "message": "已退回，不写回 HIS",
            "error_code": None,
        }


__all__ = [
    "ACTION_CONFIRM",
    "ACTION_REJECT",
    "OUTCOME_BLOCKED",
    "OUTCOME_DUPLICATE",
    "OUTCOME_HANDLER_ERROR",
    "OUTCOME_IGNORED_EVENT",
    "OUTCOME_IN_PROGRESS",
    "OUTCOME_INVALID_EVENT",
    "OUTCOME_REJECTED",
    "OUTCOME_UNKNOWN_ITEM",
    "OUTCOME_WRITEBACK_FAILED",
    "OUTCOME_WRITTEN_BACK",
    "CardActionExecutor",
]
