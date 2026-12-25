"""任务 42：IM 通道三 —— 群内回复指令确认（工号白名单核验）。

长连接 / 卡片回调不可用时的兜底：在群里直接打字「确认 12」/「退回 12」/「查 12」完成操作。

纪律：

* **解析容错**：NFKC 归一（全角数字 `１２` → `12`、全角空格/冒号 → 半角），容忍夹带文本
  （「王老师，请确认第 7 笔，谢谢」→ 确认 7）；一条消息命中多个不同指令判为歧义，不猜测；
  带指令词但缺笔号（「确认」「确认 abc」）给出可操作提示而不是静默忽略。
* **解析不出目标笔不静默**：笔号越界 / 缺笔号 / 歧义 / 未解析出，都回复当前批次「可选笔号列表」
  （脱敏住院号 + 项目 + 判定 + 状态），不触碰状态机、不出站。
* **工号白名单**：确认人必须是医保办结算审核岗工号（环境变量 ``CF_REPLY_WHITELIST``，
  逗号/分号/空白分隔；未配置时 fail-closed 一律拒绝）。非白名单 / 缺工号发来的指令**一律拒绝**
  并写 ``reply_command_denied`` 审计行（谁、何时、拒绝了什么：sender_id / action / item_no /
  原文摘要 / reason / 白名单是否已配置）。
* **同一状态机**：白名单内的确认 / 退回经 :class:`fee_audit.im.actions.CardActionExecutor`
  推进，与飞书按钮、企微模板卡片、CLI 完全等价；重复确认返回首次回执号且不重复出站。
"""

from __future__ import annotations

import os
import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from ..report.logging import mask_stay_no
from ..state import store
from .actions import (
    ACTION_CONFIRM,
    ACTION_REJECT,
    OUTCOME_BLOCKED,
    OUTCOME_DUPLICATE,
    OUTCOME_REJECTED,
    OUTCOME_WRITEBACK_FAILED,
    OUTCOME_WRITTEN_BACK,
    CardActionExecutor,
)

WHITELIST_ENV = "CF_REPLY_WHITELIST"
AUDIT_REPLY_DENIED = "reply_command_denied"

ACTION_QUERY = "query"

CMD_CONFIRM = "确认"
CMD_REJECT = "退回"
CMD_QUERY = "查询"
CMD_QUERY_SHORT = "查"

USAGE_HINT = "用法：确认 N / 退回 N / 查 N（N 为上面列出的笔号）"

#: NFKC 归一后匹配：指令词 + 可选冒号/「第」 + 数字 + 可选「号/笔」；允许前后夹带任意文本
_COMMAND_RE = re.compile(r"(确认|退回|查询|查)\s*:?\s*第?\s*(\d+)\s*(?:号|笔)?")
#: 带指令意图但没有合法数字（给可操作提示）
_INTENT_RE = re.compile(r"(确认|退回|查询|查)")

_ACTION_BY_WORD = {
    CMD_CONFIRM: "confirm",
    CMD_REJECT: "reject",
    CMD_QUERY: ACTION_QUERY,
    CMD_QUERY_SHORT: ACTION_QUERY,
}


class ReplyCommandError(ValueError):
    """回复指令解析失败（带稳定错误码与可读原因）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class ReplyCommand:
    """解析后的回复指令：动作 + 笔号（批次内 1-based 序号）。"""

    action: str
    item_no: int
    matched_text: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"action": self.action, "item_no": self.item_no, "matched_text": self.matched_text}


@dataclass(frozen=True)
class ReplyMessage:
    """群消息（指令载体）：文本 + 发送人工号 + 可选消息/群标识。"""

    text: str
    sender_id: str | None = None
    message_id: str | None = None
    chat_id: str | None = None


# ---------------------------------------------------------------------------
# 白名单
# ---------------------------------------------------------------------------


def parse_whitelist(raw: str | None) -> frozenset[str]:
    """把 ``CF_REPLY_WHITELIST`` 文本拆成工号集合（支持中英文逗号、分号、空白分隔）。"""
    if not raw:
        return frozenset()
    text = unicodedata.normalize("NFKC", str(raw))
    parts = re.split(r"[\s,;，；、|]+", text)
    return frozenset(part.strip() for part in parts if part and part.strip())


def resolve_whitelist(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """从环境变量读取确认人工号白名单；未配置返回空集合（调用方 fail-closed）。"""
    source = os.environ if env is None else env
    return parse_whitelist(source.get(WHITELIST_ENV))


# ---------------------------------------------------------------------------
# 指令解析
# ---------------------------------------------------------------------------


def parse_reply_command(text: Any) -> ReplyCommand:
    """解析群消息中的「确认 N」/「退回 N」/「查 N」（容忍全角数字与夹带文本）。

    异常码：``EMPTY_MESSAGE`` / ``NO_COMMAND``（普通聊天，可忽略）/
    ``TARGET_MISSING``（有指令词缺笔号）/ ``INVALID_ITEM_NO``（笔号 < 1）/
    ``AMBIGUOUS_COMMAND``（一条消息多个不同指令，不猜测）。
    """
    if text is None:
        raise ReplyCommandError("EMPTY_MESSAGE", "消息为空")
    normalized = unicodedata.normalize("NFKC", str(text))
    # 去掉不可见零宽字符，避免「确认\u200b12」被拆开
    cleaned = normalized.replace("\u200b", "").replace("\ufeff", "").strip()
    if not cleaned:
        raise ReplyCommandError("EMPTY_MESSAGE", "消息为空")

    matches = list(_COMMAND_RE.finditer(cleaned))
    if not matches:
        intent = _INTENT_RE.search(cleaned)
        if intent is None:
            raise ReplyCommandError("NO_COMMAND", "没有识别到指令（普通群聊消息，已忽略）")
        raise ReplyCommandError(
            "TARGET_MISSING",
            f"识别到「{intent.group(1)}」但没带笔号；请按「{intent.group(1)} N」发送，例如「{intent.group(1)} 12」",
        )

    distinct: dict[tuple[str, int], re.Match[str]] = {}
    for match in matches:
        word, digits = match.group(1), match.group(2)
        action = _ACTION_BY_WORD[word]
        item_no = int(digits)
        distinct.setdefault((action, item_no), match)
    if len(distinct) > 1:
        examples = "、".join(f"{action} {no}" for action, no in sorted(distinct))
        raise ReplyCommandError(
            "AMBIGUOUS_COMMAND",
            f"一条消息里出现多个不同指令（{examples}），未执行；请只发一条，例如「确认 12」",
        )
    (action, item_no), match = next(iter(distinct.items()))
    if item_no < 1:
        raise ReplyCommandError("INVALID_ITEM_NO", f"笔号必须从 1 开始：{item_no}")
    return ReplyCommand(action=action, item_no=item_no, matched_text=match.group(0))


# ---------------------------------------------------------------------------
# 批次笔号与提示文案
# ---------------------------------------------------------------------------


def resolve_current_batch(conn: Any) -> str | None:
    """取当前批次：最近创建的一个批次（无批次返回 None）。"""
    batches = store.list_batches(conn)
    if not batches:
        return None
    return str(batches[-1]["batch_id"])


def numbered_items(conn: Any, batch_id: str) -> list[dict[str, Any]]:
    """给批次内逐笔判定编号（1-based，按状态库稳定顺序 stay_no + item_code）。"""
    items: list[dict[str, Any]] = []
    for index, row in enumerate(store.list_verdicts(conn, batch_id), start=1):
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
        items.append({
            "no": index,
            "batch_id": batch_id,
            "stay_no": str(row.get("stay_no") or ""),
            "item_code": str(row.get("item_code") or ""),
            "item_name": str(payload.get("item_name") or ""),
            "verdict": row.get("verdict"),
            "state": row.get("state"),
            "reject_reason": row.get("reject_reason"),
            "rule_id": row.get("rule_id"),
            "basis_ref": row.get("basis_ref"),
            "row_ref": payload.get("row_ref") or row.get("row_ref"),
            "catalog_version": row.get("catalog_version"),
            "billed_days": payload.get("billed_days"),
            "billable_days": payload.get("billable_days"),
            "diff_days": payload.get("diff_days"),
            "payload": dict(payload),
        })
    return items


def format_number_hint(items: Iterable[Mapping[str, Any]], *, batch_id: str, max_items: int = 20) -> str:
    """解析不出目标笔时的可操作提示：当前批次可选笔号列表（脱敏住院号）。"""
    item_list = list(items)
    if not item_list:
        return f"当前批次 {batch_id} 没有可核查明细；请先用 fee_audit run 运行核查。"
    lines = [f"当前批次 {batch_id} 可选笔号（共 {len(item_list)} 笔）："]
    for item in item_list[:max_items]:
        lines.append(
            f"{item['no']}. {mask_stay_no(item.get('stay_no'))} · {item.get('item_name') or ''}"
            f"（{item.get('item_code') or ''}） · {item.get('verdict') or ''} · {item.get('state') or ''}"
        )
    if len(item_list) > max_items:
        lines.append(f"… 共 {len(item_list)} 笔，仅列前 {max_items} 笔（完整列表见批次导出清单）")
    lines.append(USAGE_HINT)
    return "\n".join(lines)


def format_item_detail(target: Mapping[str, Any], *, batch_id: str) -> str:
    """「查 N」的回复：单笔结论摘要（脱敏住院号 + 判定 + 依据 + 状态）。"""
    stay_masked = mask_stay_no(target.get("stay_no"))
    item_name = target.get("item_name") or ""
    lines = [
        f"第 {target.get('no')} 笔 · {stay_masked} · {item_name}（{target.get('item_code') or ''}）",
        f"判定：{target.get('verdict') or '—'} · 状态：{target.get('state') or '—'}"
        + (f"（拒判原因：{target.get('reject_reason')}）" if target.get("reject_reason") else ""),
        f"计费 {target.get('billed_days', '—')} 天 / 可计 {target.get('billable_days', '—')} 天 / "
        f"差 {target.get('diff_days', '—')} 天",
    ]
    if target.get("basis_ref"):
        lines.append(f"依据：{target.get('basis_ref')}")
    row_ref = target.get("row_ref")
    if isinstance(row_ref, (list, tuple)):
        row_ref_text = "；".join(str(x) for x in row_ref if x)
    else:
        row_ref_text = str(row_ref or "")
    lines.append(
        f"规则 {target.get('rule_id') or '—'} · 依据行锚点 {row_ref_text or '—'} · "
        f"口径版本 {target.get('catalog_version') or '—'}"
    )
    lines.append(f"批次：{batch_id}")
    return "\n".join(lines)


def _format_action_reply(target: Mapping[str, Any], fields: Mapping[str, Any]) -> str:
    no = target.get("no")
    masked = mask_stay_no(target.get("stay_no"))
    item = f"{target.get('item_name') or ''}（{target.get('item_code') or ''}）"
    outcome = fields.get("outcome")
    if outcome == OUTCOME_WRITTEN_BACK:
        return (
            f"已确认并写回：第 {no} 笔 · {masked} · {item} · 回执号 {fields.get('ticket_no')}"
            f"（操作人 {fields.get('operator')}）"
        )
    if outcome == OUTCOME_DUPLICATE:
        return (
            f"该笔此前已确认并写回，回执号 {fields.get('ticket_no')}，本次不重复写回"
            f"（第 {no} 笔 · {masked} · {item}）"
        )
    if outcome == OUTCOME_REJECTED:
        return f"已退回（不写回 HIS）：第 {no} 笔 · {masked} · {item}（操作人 {fields.get('operator')}）"
    if outcome == OUTCOME_BLOCKED:
        return f"操作被拒：{fields.get('message')}（第 {no} 笔 · {masked}）"
    if outcome == OUTCOME_WRITEBACK_FAILED:
        return (
            f"写回失败：{fields.get('message')}（第 {no} 笔 · {masked}；状态未推进，可重试）"
        )
    return f"操作结果：{fields.get('message')}"


# ---------------------------------------------------------------------------
# 处理器
# ---------------------------------------------------------------------------


def _pick(mapping: Mapping[str, Any], *names: str) -> Any:
    lowered = {str(key).lower(): value for key, value in mapping.items()}
    for name in names:
        value = mapping.get(name)
        if value is not None and value != "":
            return value
        value = lowered.get(name.lower())
        if value is not None and value != "":
            return value
    return None


def _coerce_message(message: Any) -> ReplyMessage:
    if isinstance(message, ReplyMessage):
        return message
    if isinstance(message, str):
        return ReplyMessage(text=message)
    if isinstance(message, Mapping):
        text = _pick(message, "text", "content", "Content", "body")
        sender = _pick(
            message, "sender_id", "sender", "from_user", "FromUserName", "employee_no",
            "工号", "userid", "from",
        )
        message_id = _pick(message, "message_id", "MessageId", "msg_id", "id")
        chat_id = _pick(message, "chat_id", "ChatId", "conversation_id", "room_id")
        return ReplyMessage(
            text=str(text) if text is not None else "",
            sender_id=str(sender).strip() if isinstance(sender, (str, int)) and str(sender).strip() else None,
            message_id=str(message_id) if message_id is not None else None,
            chat_id=str(chat_id) if chat_id is not None else None,
        )
    raise TypeError(f"不支持的群消息类型：{type(message).__name__}")


class ReplyCommandHandler:
    """群回复指令处理器：解析 → 白名单核验 → 共用状态机 → 可操作回复文案。"""

    def __init__(
        self,
        conn: Any,
        *,
        whitelist: Iterable[str] | str | None = None,
        env: Mapping[str, str] | None = None,
        outbound: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        now: Callable[[], str] | None = None,
        max_hint_items: int = 20,
    ) -> None:
        self.conn = conn
        if whitelist is None:
            self._whitelist = resolve_whitelist(env)
        elif isinstance(whitelist, str):
            self._whitelist = parse_whitelist(whitelist)
        else:
            self._whitelist = frozenset(
                unicodedata.normalize("NFKC", str(item)).strip()
                for item in whitelist
                if str(item).strip()
            )
        self._now = now or store.utc_now
        self._executor = CardActionExecutor(conn, outbound=outbound, now=self._now)
        self._max_hint_items = int(max_hint_items)

    @property
    def whitelist(self) -> frozenset[str]:
        return self._whitelist

    def handle(self, message: Any, *, batch_id: str | None = None) -> dict[str, Any]:
        msg = _coerce_message(message)
        timestamp = self._now()
        text = msg.text or ""
        result: dict[str, Any] = {
            "ok": False,
            "handled": False,
            "outcome": "ignored",
            "action": None,
            "item_no": None,
            "batch_id": batch_id,
            "stay_no": None,
            "item_code": None,
            "sender_id": msg.sender_id,
            "operator": None,
            "state_before": None,
            "state_after": None,
            "ticket_no": None,
            "message": "",
            "reply": None,
            "error_code": None,
            "audit_id": None,
            "timestamp": timestamp,
        }

        # 1) 解析指令（普通聊天直接忽略，不回复、不审计）
        parsed: ReplyCommand | None = None
        parse_error: ReplyCommandError | None = None
        try:
            parsed = parse_reply_command(text)
        except ReplyCommandError as exc:
            parse_error = exc
        if parse_error is not None and parse_error.code in ("NO_COMMAND", "EMPTY_MESSAGE"):
            result.update({"ok": True, "handled": False, "outcome": "ignored", "message": parse_error.message})
            return result

        # 2) 工号白名单核验（非白名单 / 缺工号一律拒绝并留痕）
        sender = (msg.sender_id or "").strip()
        if not sender or sender not in self._whitelist:
            reason = "MISSING_OPERATOR" if not sender else "NOT_IN_WHITELIST"
            audit_batch = batch_id or resolve_current_batch(self.conn)
            detail = {
                "sender_id": msg.sender_id,
                "action": parsed.action if parsed is not None else None,
                "item_no": parsed.item_no if parsed is not None else None,
                "text": text[:200],
                "reason": reason,
                "whitelist_configured": bool(self._whitelist),
                "chat_id": msg.chat_id,
                "message_id": msg.message_id,
                "parse_error": parse_error.code if parse_error is not None else None,
            }
            audit_id = store.write_audit(
                self.conn,
                operator=sender or "UNKNOWN",
                action=AUDIT_REPLY_DENIED,
                batch_id=audit_batch,
                target=f"reply:{msg.message_id or '-'}",
                detail=detail,
                now=timestamp,
            )
            if reason == "MISSING_OPERATOR":
                reply = "无法识别发送人工号，指令已拒绝并留痕；请用医保办结算审核岗工号发送「确认 N / 退回 N / 查 N」。"
                error_code = "MISSING_OPERATOR"
            elif not self._whitelist:
                reply = (
                    f"当前未配置确认人工号白名单（{WHITELIST_ENV}），指令已拒绝并留痕；"
                    "请联系管理员配置医保办结算审核岗工号。"
                )
                error_code = "NOT_IN_WHITELIST"
            else:
                reply = (
                    f"工号 {sender} 不在确认人白名单（医保办结算审核岗）内，本次指令已拒绝并留痕。"
                )
                error_code = "NOT_IN_WHITELIST"
            result.update({
                "ok": False,
                "handled": True,
                "outcome": "denied",
                "batch_id": audit_batch,
                "action": parsed.action if parsed is not None else None,
                "item_no": parsed.item_no if parsed is not None else None,
                "operator": sender or None,
                "message": "非白名单或缺少工号，指令被拒绝并写审计行",
                "reply": reply,
                "error_code": error_code,
                "audit_id": audit_id,
            })
            return result

        # 3) 确定批次与当前笔号表
        resolved_batch = batch_id or resolve_current_batch(self.conn)
        if not resolved_batch:
            result.update({
                "ok": False,
                "handled": True,
                "outcome": "no_batch",
                "error_code": "NO_BATCH",
                "message": "当前没有可操作的核查批次",
                "reply": "当前没有待确认的核查批次；请先运行核查（fee_audit run）生成批次与笔号后再发指令。",
            })
            return result
        result["batch_id"] = resolved_batch
        items = numbered_items(self.conn, resolved_batch)

        # 4) 带指令词但解析不出目标笔：给可选笔号列表（不静默忽略）
        if parse_error is not None:
            hint = format_number_hint(items, batch_id=resolved_batch, max_items=self._max_hint_items)
            result.update({
                "ok": False,
                "handled": True,
                "outcome": "parse_error",
                "error_code": parse_error.code,
                "message": parse_error.message,
                "reply": f"{parse_error.message}\n{hint}",
            })
            return result
        assert parsed is not None

        # 5) 笔号不存在：同样给可选笔号列表
        by_no = {item["no"]: item for item in items}
        target = by_no.get(parsed.item_no)
        if target is None:
            hint = format_number_hint(items, batch_id=resolved_batch, max_items=self._max_hint_items)
            result.update({
                "ok": False,
                "handled": True,
                "outcome": "item_not_found",
                "action": parsed.action,
                "item_no": parsed.item_no,
                "operator": sender,
                "error_code": "ITEM_NOT_FOUND",
                "message": f"当前批次 {resolved_batch} 没有第 {parsed.item_no} 笔",
                "reply": f"当前批次 {resolved_batch} 没有第 {parsed.item_no} 笔。\n{hint}",
            })
            return result

        result.update({
            "action": parsed.action,
            "item_no": parsed.item_no,
            "operator": sender,
            "stay_no": target["stay_no"],
            "item_code": target["item_code"],
        })

        # 6) 查 N：只读查询
        if parsed.action == ACTION_QUERY:
            result.update({
                "ok": True,
                "handled": True,
                "outcome": "queried",
                "state_before": target["state"],
                "state_after": target["state"],
                "message": "查询成功",
                "reply": format_item_detail(target, batch_id=resolved_batch),
            })
            return result

        # 7) 确认 / 退回：走与卡片按钮共用的状态机与写回出口
        exec_action = ACTION_CONFIRM if parsed.action == "confirm" else ACTION_REJECT
        fields = self._executor.execute(
            action=exec_action,
            batch_id=resolved_batch,
            stay_no=target["stay_no"],
            item_code=target["item_code"],
            operator=sender,
            timestamp=timestamp,
            reject_reason="群内回复指令退回",
        )
        result.update(fields)
        result.update({
            "handled": True,
            "action": parsed.action,
            "item_no": parsed.item_no,
            "sender_id": msg.sender_id,
            "timestamp": timestamp,
            "reply": _format_action_reply(target, fields),
        })
        return result


__all__ = [
    "ACTION_QUERY",
    "AUDIT_REPLY_DENIED",
    "USAGE_HINT",
    "WHITELIST_ENV",
    "ReplyCommand",
    "ReplyCommandError",
    "ReplyCommandHandler",
    "ReplyMessage",
    "format_item_detail",
    "format_number_hint",
    "numbered_items",
    "parse_reply_command",
    "parse_whitelist",
    "resolve_current_batch",
    "resolve_whitelist",
]
