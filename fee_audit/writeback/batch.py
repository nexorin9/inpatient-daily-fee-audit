"""批量确认写回编排：人工确认才是唯一写回触发点 + 部分成功处理。

  · 未经人工确认（只判定、只挂模型 explanation）时，出站写回调用数 = 0；
  · 退回（rejected）与不可判定（undetermined）的笔不出站；
  · 逐笔独立写回：成功笔各自推进到 written_back，失败笔保留 judged 并写明失败原因；
  · 批次状态按结果汇总：``written_back``（全部成功）/ ``partial_writeback``（部分成功）/
    ``writeback_failed``（全部失败）/ 无出站资格时保持原状态 —— 不因部分成功把整批标成已写回。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping

from ..state import store
from ..state.store import StoreValidationError, utc_now
from ..state.transitions import (
    CONFIRMED,
    JUDGED,
    PENDING,
    REJECTED,
    UNDETERMINED,
    UNDETERMINED_VERDICT,
    WRITTEN_BACK,
    IllegalTransitionError,
)
from . import his_client
from .his_client import WritebackError
from .idempotency import IdempotencyError, confirm_and_write, idempotency_key

BATCH_STATUS_WRITTEN_BACK = "written_back"
BATCH_STATUS_PARTIAL = "partial_writeback"
BATCH_STATUS_FAILED = "writeback_failed"

RESULT_ALL_SUCCEEDED = "all_succeeded"
RESULT_PARTIAL = "partial"
RESULT_ALL_FAILED = "all_failed"
RESULT_NO_WRITEBACK = "no_writeback"

OUTCOME_WRITTEN_BACK = "written_back"
OUTCOME_DUPLICATE = "duplicate"
OUTCOME_FAILED = "failed"
OUTCOME_SKIPPED_REJECTED = "skipped_rejected"
OUTCOME_SKIPPED_UNDETERMINED = "skipped_undetermined"
OUTCOME_SKIPPED_PENDING = "skipped_pending"
OUTCOME_SKIPPED_UNKNOWN = "skipped_unknown"

AUDIT_BATCH_WRITEBACK = "batch_writeback_completed"


@dataclass
class BatchWritebackResult:
    batch_id: str
    operator: str
    status: str
    batch_status: str | None
    total: int
    eligible: int
    succeeded: int
    failed: int
    skipped: int
    items: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_id": self.batch_id,
            "operator": self.operator,
            "status": self.status,
            "batch_status": self.batch_status,
            "total": self.total,
            "eligible": self.eligible,
            "succeeded": self.succeeded,
            "failed": self.failed,
            "skipped": self.skipped,
            "items": list(self.items),
        }


def _default_outbound(payload: Mapping[str, Any]) -> dict[str, Any]:
    """默认出站写回：走 his_client.post_ticket（运行时属性查找，可被 monkeypatch 计数）。"""
    return his_client.post_ticket(payload)


def _normalize_selected(selected: Iterable[Any] | None) -> list[tuple[str, str]] | None:
    if selected is None:
        return None
    normalized: list[tuple[str, str]] = []
    for entry in selected:
        if isinstance(entry, str):
            parts = entry.split("+")
            if len(parts) != 2 or not parts[0] or not parts[1]:
                raise StoreValidationError(f"selected 条目应为 'stay_no+item_code' 或二元组：{entry!r}")
            normalized.append((parts[0], parts[1]))
        elif isinstance(entry, (tuple, list)) and len(entry) == 2:
            normalized.append((str(entry[0]), str(entry[1])))
        else:
            raise StoreValidationError(f"selected 条目应为 'stay_no+item_code' 或二元组：{entry!r}")
    return normalized


def confirm_batch(
    conn,
    *,
    batch_id: str,
    operator: str,
    outbound: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    selected: Iterable[Any] | None = None,
    explanation_map: Mapping[str, str | None] | None = None,
    now: str | None = None,
) -> BatchWritebackResult:
    """对批次内逐笔判定执行「确认并写回」，返回逐笔结果与批次汇总状态。"""
    if not isinstance(operator, str) or not operator.strip():
        raise StoreValidationError("批量确认必须带操作者工号")
    timestamp = now or utc_now()
    rows = store.list_verdicts(conn, batch_id)
    by_key = {(r["stay_no"], r["item_code"]): r for r in rows}
    targets = _normalize_selected(selected)
    if targets is None:
        targets = [(r["stay_no"], r["item_code"]) for r in rows]
    outbound_fn = outbound or _default_outbound
    explanations = dict(explanation_map or {})
    items: list[dict[str, Any]] = []

    for stay_no, item_code in targets:
        row = by_key.get((stay_no, item_code))
        display_key = f"{stay_no}+{item_code}"
        if row is None:
            items.append({
                "key": display_key, "stay_no": stay_no, "item_code": item_code,
                "outcome": OUTCOME_SKIPPED_UNKNOWN, "ok": None, "state_before": None,
                "state_after": None, "ticket_no": None, "error": "状态库中找不到该笔判定",
                "error_code": "UNKNOWN_VERDICT", "outbound_calls": 0,
            })
            continue
        state_before = str(row["state"])
        if state_before == REJECTED:
            items.append({
                "key": display_key, "stay_no": stay_no, "item_code": item_code,
                "outcome": OUTCOME_SKIPPED_REJECTED, "ok": None, "state_before": state_before,
                "state_after": state_before, "ticket_no": None, "error": "已退回不写回",
                "error_code": "REJECTED_NOT_WRITEBACK", "outbound_calls": 0,
            })
            continue
        if state_before == UNDETERMINED or row.get("verdict") == UNDETERMINED_VERDICT:
            items.append({
                "key": display_key, "stay_no": stay_no, "item_code": item_code,
                "outcome": OUTCOME_SKIPPED_UNDETERMINED, "ok": None, "state_before": state_before,
                "state_after": state_before, "ticket_no": None,
                "error": f"不可判定不可确认：{row.get('reject_reason') or '原因未注明'}",
                "error_code": "UNDETERMINED_NOT_CONFIRMABLE", "outbound_calls": 0,
            })
            continue
        if state_before == PENDING:
            items.append({
                "key": display_key, "stay_no": stay_no, "item_code": item_code,
                "outcome": OUTCOME_SKIPPED_PENDING, "ok": None, "state_before": state_before,
                "state_after": state_before, "ticket_no": None, "error": "尚未判定，不可确认",
                "error_code": "NOT_JUDGED", "outbound_calls": 0,
            })
            continue

        explanation = explanations.get(display_key, explanations.get(display_key.replace("+", "", 1)))
        if explanation is None:
            explanation = row["payload"].get("explanation")
        try:
            payload = his_client.build_ticket_payload(
                row["payload"], audit_batch=batch_id, confirmed_by=operator,
                confirmed_at=timestamp, explanation=explanation,
            )
        except WritebackError as exc:
            items.append({
                "key": display_key, "stay_no": stay_no, "item_code": item_code,
                "outcome": OUTCOME_FAILED, "ok": False, "state_before": state_before,
                "state_after": state_before, "ticket_no": None, "error": str(exc),
                "error_code": exc.code, "outbound_calls": 0,
            })
            continue

        expected_key = idempotency_key(stay_no, item_code, batch_id)

        def _send(key: str, *, _payload: dict[str, Any] = payload, _expected: str = expected_key) -> dict[str, Any]:
            if key != _expected:
                raise IdempotencyError(f"幂等键不一致：{key!r} != {_expected!r}")
            return outbound_fn(_payload)

        try:
            result = confirm_and_write(
                conn, batch_id=batch_id, stay_no=stay_no, item_code=item_code,
                operator=operator, send=_send, explanation=explanation,
                audit_batch=batch_id, now=timestamp,
            )
        except IllegalTransitionError as exc:
            items.append({
                "key": display_key, "stay_no": stay_no, "item_code": item_code,
                "outcome": OUTCOME_FAILED, "ok": False, "state_before": state_before,
                "state_after": store.get_verdict(conn, batch_id, stay_no, item_code)["state"],
                "ticket_no": None, "error": str(exc), "error_code": exc.code,
                "outbound_calls": 0,
            })
            continue
        except Exception as exc:  # noqa: BLE001 - 单笔失败不应中断整批，逐笔留错
            items.append({
                "key": display_key, "stay_no": stay_no, "item_code": item_code,
                "outcome": OUTCOME_FAILED, "ok": False, "state_before": state_before,
                "state_after": store.get_verdict(conn, batch_id, stay_no, item_code)["state"],
                "ticket_no": None, "error": str(exc), "error_code": type(exc).__name__,
                "outbound_calls": 0,
            })
            continue

        if result["ok"]:
            outcome = OUTCOME_DUPLICATE if result.get("duplicate") else OUTCOME_WRITTEN_BACK
        else:
            outcome = OUTCOME_FAILED
        items.append({
            "key": display_key, "stay_no": stay_no, "item_code": item_code,
            "outcome": outcome, "ok": bool(result["ok"]), "state_before": state_before,
            "state_after": result.get("state"), "ticket_no": result.get("ticket_no"),
            "error": result.get("error"), "error_code": result.get("error_code"),
            "outbound_calls": int(result.get("outbound_calls") or 0),
        })

    succeeded = sum(1 for i in items if i["outcome"] in (OUTCOME_WRITTEN_BACK, OUTCOME_DUPLICATE))
    failed = sum(1 for i in items if i["outcome"] == OUTCOME_FAILED)
    eligible = succeeded + failed
    skipped = len(items) - eligible

    batch_row = store.get_batch(conn, batch_id)
    if eligible == 0:
        status = RESULT_NO_WRITEBACK
        batch_status = batch_row["status"] if batch_row is not None else None
    elif failed == 0:
        status = RESULT_ALL_SUCCEEDED
        batch_status = BATCH_STATUS_WRITTEN_BACK
        store.set_batch_status(conn, batch_id, batch_status)
    elif succeeded == 0:
        status = RESULT_ALL_FAILED
        batch_status = BATCH_STATUS_FAILED
        store.set_batch_status(conn, batch_id, batch_status)
    else:
        status = RESULT_PARTIAL
        batch_status = BATCH_STATUS_PARTIAL
        store.set_batch_status(conn, batch_id, batch_status)

    if eligible > 0:
        store.write_audit(
            conn, operator=operator, action=AUDIT_BATCH_WRITEBACK, batch_id=batch_id,
            detail={
                "status": status,
                "batch_status": batch_status,
                "total": len(items),
                "succeeded": succeeded,
                "failed": failed,
                "skipped": skipped,
                "tickets": [
                    {"key": i["key"], "ticket_no": i["ticket_no"], "outcome": i["outcome"]}
                    for i in items if i["outcome"] in (OUTCOME_WRITTEN_BACK, OUTCOME_DUPLICATE)
                ],
                "failed_keys": [i["key"] for i in items if i["outcome"] == OUTCOME_FAILED],
            },
            now=timestamp,
        )
    return BatchWritebackResult(
        batch_id=batch_id, operator=operator, status=status, batch_status=batch_status,
        total=len(items), eligible=eligible, succeeded=succeeded, failed=failed,
        skipped=skipped, items=items,
    )
