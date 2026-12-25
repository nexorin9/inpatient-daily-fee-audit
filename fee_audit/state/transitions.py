"""逐笔状态机：显式合法跃迁表 + 非法跃迁拒绝并留痕。

生命周期（spec.md §5）：

    pending → judged → confirmed → written_back
                    ↘ rejected（终态，不写回）
    pending → undetermined（不可判定支线；不可被确认，只可退回）

纪律：
  · 合法跃迁表显式写死（``LEGAL_TRANSITIONS``），表外一律拒绝；
  · 非法跃迁**不悄悄改状态**：写一条 ``transition_rejected`` 审计行（谁、何时、企图从哪到哪），
    抛出 ``IllegalTransitionError``，原状态与迁移记录均不变；
  · 每次合法跃迁写一条 ``transitions`` 记录（操作者、时间、前后状态）并落审计行；
  · ``undetermined`` 不可被确认 —— 卡片按钮（``card_action_states``）与 CLI（``cli_confirm`` /
    ``StateMachine.confirm``）两条入口都拒绝。
"""

from __future__ import annotations

import sqlite3
from typing import Any, Mapping

from . import store
from .store import utc_now

PENDING = "pending"
JUDGED = "judged"
CONFIRMED = "confirmed"
REJECTED = "rejected"
WRITTEN_BACK = "written_back"
UNDETERMINED = "undetermined"

STATES = (PENDING, JUDGED, CONFIRMED, REJECTED, WRITTEN_BACK, UNDETERMINED)
TERMINAL_STATES = (REJECTED, WRITTEN_BACK)

UNDETERMINED_VERDICT = "不可判定"

#: 显式合法跃迁表；表外一律拒绝
LEGAL_TRANSITIONS: dict[str, frozenset[str]] = {
    PENDING: frozenset({JUDGED, UNDETERMINED}),
    JUDGED: frozenset({CONFIRMED, REJECTED}),
    UNDETERMINED: frozenset({REJECTED}),
    CONFIRMED: frozenset({WRITTEN_BACK}),
    REJECTED: frozenset(),
    WRITTEN_BACK: frozenset(),
}

CARD_ACTION_CONFIRM = "confirm"
CARD_ACTION_REJECT = "reject"
CLI_DECISION_CONFIRM = "confirm"
CLI_DECISION_REJECT = "reject"

AUDIT_STATE_TRANSITION = "state_transition"
AUDIT_TRANSITION_REJECTED = "transition_rejected"


class TransitionError(RuntimeError):
    """状态机错误。"""


class UnknownVerdictError(TransitionError):
    """状态库中找不到该笔判定。"""


class IllegalTransitionError(TransitionError):
    """非法状态跃迁（已写审计行留痕，原状态不变）。"""

    def __init__(
        self,
        message: str,
        *,
        from_state: str | None,
        to_state: str,
        stay_no: str | None = None,
        item_code: str | None = None,
        code: str = "ILLEGAL_TRANSITION",
    ) -> None:
        super().__init__(message)
        self.from_state = from_state
        self.to_state = to_state
        self.stay_no = stay_no
        self.item_code = item_code
        self.code = code


def allowed_next_states(from_state: str) -> tuple[str, ...]:
    return tuple(sorted(LEGAL_TRANSITIONS.get(from_state, frozenset())))


def is_legal_transition(from_state: str, to_state: str) -> bool:
    return to_state in LEGAL_TRANSITIONS.get(from_state, frozenset())


def _resolve_state(verdict_like: Any) -> tuple[str, str | None]:
    """从判定映射 / 状态字符串中解析 (state, verdict)。"""
    if isinstance(verdict_like, Mapping):
        verdict = verdict_like.get("verdict")
        state = verdict_like.get("state")
        if not state:
            state = UNDETERMINED if verdict == UNDETERMINED_VERDICT else JUDGED
        return str(state), (str(verdict) if verdict is not None else None)
    text = str(verdict_like)
    if text == UNDETERMINED_VERDICT:
        return UNDETERMINED, text
    return text, None


def confirm_block_reason(verdict_like: Any) -> str | None:
    """该笔当前能否被确认；不能时返回可读原因（None 表示可确认）。"""
    state, verdict = _resolve_state(verdict_like)
    if verdict == UNDETERMINED_VERDICT or state == UNDETERMINED:
        reason = ""
        if isinstance(verdict_like, Mapping):
            reason = str(verdict_like.get("reject_reason") or "")
        tail = f"（{reason}）" if reason else ""
        return f"不可判定（undetermined）不可被确认{tail}；请补齐口径/科室归属/来源后重跑，或退回"
    if state == PENDING:
        return "尚未判定（pending），不可确认"
    if state == JUDGED:
        return None
    if state == CONFIRMED:
        return "已确认，不可重复确认"
    if state == REJECTED:
        return "已退回（rejected），不可确认"
    if state == WRITTEN_BACK:
        return "已写回（written_back），不可重复确认"
    return f"未知状态：{state}，不可确认"


def card_confirm_enabled(verdict_like: Any) -> bool:
    """卡片「确认」按钮是否可用（与 CLI 确认共用同一守卫）。"""
    return confirm_block_reason(verdict_like) is None


def card_action_states(verdict_like: Any) -> dict[str, bool]:
    """卡片按钮可用性：拒判笔「确认」永远禁用；「退回」在待确认与不可判定可点。"""
    state, verdict = _resolve_state(verdict_like)
    confirm_ok = confirm_block_reason(verdict_like) is None
    if verdict == UNDETERMINED_VERDICT or state == UNDETERMINED:
        reject_ok = state in (PENDING, JUDGED, UNDETERMINED)
    else:
        reject_ok = state == JUDGED
    return {CARD_ACTION_CONFIRM: confirm_ok, CARD_ACTION_REJECT: reject_ok}


class StateMachine:
    """逐笔状态机；所有跃迁落 ``transitions`` 表与 ``audit_log`` 审计行。"""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    def _row(self, batch_id: str, stay_no: str, item_code: str) -> dict[str, Any]:
        row = store.get_verdict(self.conn, batch_id, stay_no, item_code)
        if row is None:
            raise UnknownVerdictError(
                f"状态库中找不到逐笔判定：batch={batch_id} stay={stay_no} item={item_code}"
            )
        return row

    def state_of(self, batch_id: str, stay_no: str, item_code: str) -> str | None:
        row = store.get_verdict(self.conn, batch_id, stay_no, item_code)
        return str(row["state"]) if row is not None else None

    def _reject(
        self,
        batch_id: str,
        stay_no: str,
        item_code: str,
        *,
        from_state: str,
        to_state: str,
        operator: str,
        message: str,
        reason: str | None,
        code: str,
        now: str,
    ) -> None:
        """非法跃迁留痕（审计行）后抛错；不动 verdicts 与 transitions。"""
        store.write_audit(
            self.conn,
            operator=operator,
            action=AUDIT_TRANSITION_REJECTED,
            batch_id=batch_id,
            target=f"{stay_no}+{item_code}",
            detail={
                "from_state": from_state,
                "to_state": to_state,
                "reason": reason,
                "code": code,
                "message": message,
            },
            now=now,
        )
        raise IllegalTransitionError(
            message,
            from_state=from_state,
            to_state=to_state,
            stay_no=stay_no,
            item_code=item_code,
            code=code,
        )

    def transition(
        self,
        batch_id: str,
        stay_no: str,
        item_code: str,
        to_state: str,
        *,
        operator: str,
        reason: str | None = None,
        verdict_value: str | None = None,
        confirmation_decision: str | None = None,
        explanation: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        """执行一次状态跃迁；非法时写审计行并抛 IllegalTransitionError。"""
        if not isinstance(operator, str) or not operator.strip():
            raise TransitionError("状态跃迁必须带操作者工号")
        row = self._row(batch_id, stay_no, item_code)
        from_state = str(row["state"])
        effective_verdict = verdict_value or row["verdict"]
        timestamp = now or utc_now()

        message: str | None = None
        code = "ILLEGAL_TRANSITION"
        if to_state not in STATES:
            message = f"未知状态 {to_state!r}：合法状态为 {', '.join(STATES)}"
            code = "UNKNOWN_STATE"
        elif effective_verdict == UNDETERMINED_VERDICT and to_state == CONFIRMED:
            message = (
                f"不可判定（undetermined）不可被确认：{stay_no}+{item_code} "
                f"{row.get('reject_reason') or '原因未注明'}；请补齐后重跑或退回"
            )
            code = "UNDETERMINED_NOT_CONFIRMABLE"
        elif effective_verdict == UNDETERMINED_VERDICT and to_state == JUDGED:
            message = f"不可判定只能进入 undetermined 支线，不能改为 judged：{stay_no}+{item_code}"
            code = "UNDETERMINED_BRANCH_ONLY"
        elif not is_legal_transition(from_state, to_state):
            message = (
                f"非法状态跃迁：{from_state} → {to_state}（{stay_no}+{item_code}）；"
                f"允许的下一状态：{allowed_next_states(from_state) or '无（终态）'}"
            )
        if message is not None:
            self._reject(
                batch_id, stay_no, item_code, from_state=from_state, to_state=to_state,
                operator=operator, message=message, reason=reason, code=code, now=timestamp,
            )

        confirmed_by = operator if to_state == CONFIRMED else None
        confirmed_at = timestamp if to_state == CONFIRMED else None
        with self.conn:
            store.update_verdict_state(
                self.conn, batch_id, stay_no, item_code, to_state,
                confirmed_by=confirmed_by, confirmed_at=confirmed_at, commit=False,
            )
            transition_id = store.record_transition(
                self.conn, batch_id, stay_no, item_code,
                from_state=from_state, to_state=to_state, operator=operator,
                reason=reason, now=timestamp, commit=False,
            )
            audit_id = store.write_audit(
                self.conn, operator=operator, action=AUDIT_STATE_TRANSITION, batch_id=batch_id,
                target=f"{stay_no}+{item_code}",
                detail={"from_state": from_state, "to_state": to_state, "reason": reason},
                now=timestamp, commit=False,
            )
            if confirmation_decision is not None:
                store.record_confirmation(
                    self.conn, batch_id, stay_no, item_code,
                    decision=confirmation_decision, confirmed_by=operator,
                    explanation=explanation, now=timestamp, commit=False,
                )
        return {
            "id": transition_id,
            "audit_id": audit_id,
            "batch_id": batch_id,
            "stay_no": stay_no,
            "item_code": item_code,
            "from_state": from_state,
            "to_state": to_state,
            "operator": operator,
            "reason": reason,
            "created_at": timestamp,
        }

    # -- 业务动作（卡片按钮 / 群指令 / CLI 共用同一状态机） -----------------

    def judge(
        self,
        batch_id: str,
        stay_no: str,
        item_code: str,
        *,
        verdict_value: str,
        operator: str = "SYSTEM",
        reason: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        target = UNDETERMINED if verdict_value == UNDETERMINED_VERDICT else JUDGED
        return self.transition(
            batch_id, stay_no, item_code, target, operator=operator,
            reason=reason, verdict_value=verdict_value, now=now,
        )

    def confirm(
        self,
        batch_id: str,
        stay_no: str,
        item_code: str,
        *,
        operator: str,
        explanation: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        return self.transition(
            batch_id, stay_no, item_code, CONFIRMED, operator=operator,
            reason=explanation, confirmation_decision=store.CONFIRM_DECISION_CONFIRM,
            explanation=explanation, now=now,
        )

    def reject(
        self,
        batch_id: str,
        stay_no: str,
        item_code: str,
        *,
        operator: str,
        reason: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        return self.transition(
            batch_id, stay_no, item_code, REJECTED, operator=operator,
            reason=reason, confirmation_decision=store.CONFIRM_DECISION_REJECT,
            explanation=reason, now=now,
        )

    def mark_written_back(
        self,
        batch_id: str,
        stay_no: str,
        item_code: str,
        *,
        operator: str,
        reason: str | None = None,
        now: str | None = None,
    ) -> dict[str, Any]:
        return self.transition(
            batch_id, stay_no, item_code, WRITTEN_BACK, operator=operator,
            reason=reason, now=now,
        )


def cli_confirm(
    conn: sqlite3.Connection,
    batch_id: str,
    stay_no: str,
    item_code: str,
    *,
    operator: str,
    decision: str = CLI_DECISION_CONFIRM,
    explanation: str | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """CLI / 群指令确认兜底入口：与卡片按钮共用同一状态机与同一守卫。"""
    machine = StateMachine(conn)
    if decision in (CLI_DECISION_CONFIRM, store.CONFIRM_DECISION_CONFIRM):
        return machine.confirm(batch_id, stay_no, item_code, operator=operator,
                               explanation=explanation, now=now)
    if decision in (CLI_DECISION_REJECT, store.CONFIRM_DECISION_REJECT):
        return machine.reject(batch_id, stay_no, item_code, operator=operator,
                              reason=explanation, now=now)
    raise TransitionError(f"未知确认动作：{decision}（只允许 confirm / reject）")
