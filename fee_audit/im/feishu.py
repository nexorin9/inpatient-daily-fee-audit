"""任务 40：飞书主通道 —— 长连接订阅 + 交互卡片发送 + 回调幂等去重 + 状态机桥接。

协议要点（research.md §4.2 / plan.md「IM 通道与卡片装配」）：

* 长连接订阅 ``card.action.trigger``；**不与** ``card.action.trigger_v1`` 同订，
  否则同一动作会收到两遍事件（:func:`validate_event_subscription` 在订阅配置层拦截）。
* 发卡片：``POST {base}/open-apis/im/v1/messages?receive_id_type=chat_id``（Bearer
  ``CF_FEISHU_BOT_TOKEN``），``msg_type=interactive``，``content`` 是卡片 JSON 的**字符串**。
* 按钮 ``action_value`` 放业务键 ``{"action", "stay_no", "item_code", "audit_batch"}``。
* 回调先按 ``header.event_id`` 幂等去重（:class:`fee_audit.im.dedup.EventDeduper` 持久化
  首次结果）：同一 event_id 重复投递直接回放首次结果，不重复推进状态、不重复写回。
* 回写卡片文案用回调返回的 ``token`` 调 ``POST /open-apis/interactive/v1/card/update``：
  完整新卡片 JSON（不支持局部更新），token 30 分钟内有效、最多 2 次；Card 1.0 还须至少
  一个 open_id（否则飞书返回 300090）—— :class:`CardTokenLimiter` 在本地先行拦截。
* 断线自动重连 + 退避；缺 ``websockets`` 或凭据时非重试性降级，由群内回复指令 / CLI 确认
  兜底：三条入口共用同一状态机（:mod:`fee_audit.state.transitions`），行为一致。

凭据只从环境变量读：``CF_FEISHU_APP_ID`` / ``CF_FEISHU_APP_SECRET`` / ``CF_FEISHU_BOT_TOKEN``
（可选 ``CF_FEISHU_BASE_URL`` 覆盖开放平台基址，默认 ``https://open.feishu.cn``）。
源码与日志里不出现凭据值与明文住院号。
"""

from __future__ import annotations

import copy
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from ..report.logging import mask_stay_no
from ..state import store
from .actions import (
    ACTION_CONFIRM,
    ACTION_REJECT,
    OUTCOME_BLOCKED,
    OUTCOME_DUPLICATE,
    OUTCOME_HANDLER_ERROR,
    OUTCOME_IGNORED_EVENT,
    OUTCOME_IN_PROGRESS,
    OUTCOME_INVALID_EVENT,
    OUTCOME_REJECTED,
    OUTCOME_UNKNOWN_ITEM,
    OUTCOME_WRITEBACK_FAILED,
    OUTCOME_WRITTEN_BACK,
    CardActionExecutor,
)
from .dedup import EventDeduper

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://open.feishu.cn"
BASE_URL_ENV = "CF_FEISHU_BASE_URL"
APP_ID_ENV = "CF_FEISHU_APP_ID"
APP_SECRET_ENV = "CF_FEISHU_APP_SECRET"
BOT_TOKEN_ENV = "CF_FEISHU_BOT_TOKEN"
REQUIRED_CREDENTIAL_ENVS: tuple[str, ...] = (APP_ID_ENV, APP_SECRET_ENV, BOT_TOKEN_ENV)

MESSAGES_PATH = "/open-apis/im/v1/messages"
CARD_UPDATE_PATH = "/open-apis/interactive/v1/card/update"
WS_ENDPOINT_PATH = "/callback/ws/endpoint"

DEFAULT_TIMEOUT_S = 5.0
TOKEN_MAX_USES = 2
TOKEN_TTL_SECONDS = 30 * 60
CARD_SCHEMA_V2 = "2.0"

ACTION_BUTTON = "button"

EVENT_CARD_ACTION = "card.action.trigger"
FORBIDDEN_EVENT_CARD_ACTION_V1 = "card.action.trigger_v1"
SUBSCRIBED_EVENTS: tuple[str, ...] = (EVENT_CARD_ACTION,)

FRAME_METHOD_CONTROL = 0
FRAME_METHOD_DATA = 1

DEFAULT_PING_INTERVAL_S = 120.0
DEFAULT_BACKOFF: tuple[float, ...] = (0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0)

#: 长连接不可用时的降级入口（回复指令与 CLI 共用同一状态机）
DEGRADED_FALLBACKS: tuple[str, ...] = ("reply_command", "cli_confirm")
DEGRADED_HINT = (
    "长连接不可用：降级到群内回复指令（确认 N / 退回 N）或 CLI（fee_audit confirm）；"
    "两条入口与卡片按钮共用同一状态机"
)

_HEADER_TEMPLATE_BY_OUTCOME: dict[str, tuple[str, str]] = {
    OUTCOME_WRITTEN_BACK: ("已确认并写回", "green"),
    OUTCOME_DUPLICATE: ("已确认并写回（重复操作）", "green"),
    OUTCOME_REJECTED: ("已退回（不写回 HIS）", "grey"),
    OUTCOME_BLOCKED: ("操作被拒，状态未变", "orange"),
    OUTCOME_WRITEBACK_FAILED: ("写回失败，状态未推进", "red"),
    OUTCOME_UNKNOWN_ITEM: ("找不到对应结论", "red"),
    OUTCOME_INVALID_EVENT: ("回调无法处理", "red"),
    OUTCOME_IGNORED_EVENT: ("已忽略的回调", "grey"),
}

# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class FeishuError(RuntimeError):
    """飞书通道错误基类：带稳定错误码，可序列化。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        api_code: Any = None,
        status: int | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.api_code = api_code
        self.status = status
        self.details = dict(details or {})

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": self.message,
            "api_code": self.api_code,
            "status": self.status,
            "details": self.details,
        }


class FeishuConfigError(FeishuError):
    """配置/凭据/订阅错误。"""


class FeishuUnavailableError(FeishuError):
    """非重试性不可用（缺依赖/缺凭据）：调用方应降级而非无限重连。"""


class FeishuDependencyError(FeishuUnavailableError):
    """缺少运行依赖（websockets / httpx）。"""


class FeishuAPIError(FeishuError):
    """开放平台返回非 0 code 或 HTTP 错误。"""


class FeishuEventError(FeishuError):
    """回调载荷或按钮业务键不合法。"""


class FeishuCardTokenError(FeishuError):
    """卡片回调 token 缺失 / 过期 / 次数用尽 / Card 1.0 缺 open_id。"""


# ---------------------------------------------------------------------------
# 凭据与 HTTP 传输
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FeishuCredentials:
    """飞书应用凭据（全部来自环境变量，``repr`` 不泄露值）。"""

    app_id: str
    app_secret: str
    bot_token: str
    base_url: str = DEFAULT_BASE_URL

    def __repr__(self) -> str:  # pragma: no cover - 防泄露的表示
        return (
            f"FeishuCredentials(app_id={self.app_id!r}, app_secret='***', "
            f"bot_token='***', base_url={self.base_url!r})"
        )


def _env_text(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def resolve_credentials(env: Mapping[str, str] | None = None) -> FeishuCredentials:
    """从环境变量解析凭据；缺任一项抛 ``FeishuConfigError(MISSING_CREDENTIAL)``。"""
    source = os.environ if env is None else env
    values = {name: _env_text(source, name) for name in REQUIRED_CREDENTIAL_ENVS}
    missing = [name for name in REQUIRED_CREDENTIAL_ENVS if not values[name]]
    if missing:
        raise FeishuConfigError(
            "MISSING_CREDENTIAL",
            f"缺少飞书凭据环境变量：{', '.join(missing)}",
            details={"missing": missing},
        )
    base_url = _env_text(source, BASE_URL_ENV) or DEFAULT_BASE_URL
    return FeishuCredentials(
        app_id=str(values[APP_ID_ENV]),
        app_secret=str(values[APP_SECRET_ENV]),
        bot_token=str(values[BOT_TOKEN_ENV]),
        base_url=base_url.rstrip("/"),
    )


def _resolve_bearer(
    credentials: FeishuCredentials | None,
    bearer_token: str | None,
    base_url: str | None,
) -> tuple[str, str]:
    if bearer_token:
        resolved_base = (base_url or (credentials.base_url if credentials else None) or DEFAULT_BASE_URL).rstrip("/")
        return bearer_token, resolved_base
    creds = credentials or resolve_credentials()
    return creds.bot_token, (base_url or creds.base_url).rstrip("/")


def _default_post(url: str, body: Mapping[str, Any], headers: Mapping[str, str], timeout: float) -> tuple[int, str]:
    """默认 HTTP 传输（httpx）；测试可注入同签名函数返回 ``(status, text)``。"""
    try:
        import httpx

        resp = httpx.post(url, json=dict(body), headers=dict(headers), timeout=timeout)
    except ImportError as exc:
        raise FeishuDependencyError("DRIVER_MISSING", "飞书通道需要 httpx：python -m pip install httpx") from exc
    except Exception as exc:  # noqa: BLE001 - 网络异常归一为稳定错误码
        code = "TIMEOUT" if "Timeout" in type(exc).__name__ else "CONNECT_FAILED"
        raise FeishuError(code, f"飞书接口请求失败：{type(exc).__name__}: {exc}") from exc
    return int(resp.status_code), resp.text


def _parse_body(text: Any) -> dict[str, Any]:
    if isinstance(text, Mapping):
        return dict(text)
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", errors="replace")
    if not text:
        return {}
    try:
        parsed = json.loads(text)
    except ValueError:
        return {"raw": str(text)}
    return dict(parsed) if isinstance(parsed, Mapping) else {"raw": parsed}


def _call_api(
    path: str,
    body: Mapping[str, Any],
    *,
    bearer: str,
    base_url: str,
    post: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    extra_headers: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Content-Type": "application/json; charset=utf-8",
    }
    if extra_headers:
        headers.update(extra_headers)
    post_fn = post or _default_post
    try:
        status, text = post_fn(url, dict(body), headers, timeout)
    except FeishuError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise FeishuError("CONNECT_FAILED", f"飞书接口请求失败：{type(exc).__name__}: {exc}") from exc
    payload = _parse_body(text)
    api_code = payload.get("code")
    if int(status) >= 400 or api_code not in (0, None):
        msg = payload.get("msg") or payload.get("message") or payload.get("raw") or ""
        raise FeishuAPIError(
            "FEISHU_API_ERROR",
            f"飞书接口返回错误：http={status} code={api_code} msg={msg}",
            api_code=api_code,
            status=int(status),
        )
    return payload


# ---------------------------------------------------------------------------
# 发消息 / 更新卡片
# ---------------------------------------------------------------------------


def send_card(
    chat_id: str,
    card: Mapping[str, Any],
    *,
    credentials: FeishuCredentials | None = None,
    bearer_token: str | None = None,
    base_url: str | None = None,
    post: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """发送交互卡片：``POST /open-apis/im/v1/messages?receive_id_type=chat_id``。"""
    if not isinstance(chat_id, str) or not chat_id.strip():
        raise FeishuError("INVALID_ARGUMENT", "chat_id 不能为空")
    if not isinstance(card, Mapping) or not card:
        raise FeishuError("INVALID_ARGUMENT", "卡片 JSON 不能为空")
    bearer, resolved_base = _resolve_bearer(credentials, bearer_token, base_url)
    body = {
        "receive_id": chat_id.strip(),
        "msg_type": "interactive",
        "content": json.dumps(dict(card), ensure_ascii=False),
    }
    payload = _call_api(
        MESSAGES_PATH + "?receive_id_type=chat_id",
        body,
        bearer=bearer,
        base_url=resolved_base,
        post=post,
        timeout=timeout,
    )
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    message_id = data.get("message_id")
    if not message_id:
        raise FeishuAPIError("FEISHU_BAD_RESPONSE", "发消息响应缺 message_id", api_code=payload.get("code"))
    return {
        "ok": True,
        "message_id": str(message_id),
        "chat_id": chat_id.strip(),
        "msg_type": "interactive",
        "api_code": 0,
        "request_id": data.get("request_id") or payload.get("request_id"),
    }


def send_text(
    chat_id: str,
    text: str,
    *,
    credentials: FeishuCredentials | None = None,
    bearer_token: str | None = None,
    base_url: str | None = None,
    post: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """发送纯文本消息（降级提示 / 运维通知用；不承载确认入口）。"""
    if not isinstance(chat_id, str) or not chat_id.strip():
        raise FeishuError("INVALID_ARGUMENT", "chat_id 不能为空")
    if not isinstance(text, str) or not text.strip():
        raise FeishuError("INVALID_ARGUMENT", "文本内容不能为空")
    bearer, resolved_base = _resolve_bearer(credentials, bearer_token, base_url)
    body = {
        "receive_id": chat_id.strip(),
        "msg_type": "text",
        "content": json.dumps({"text": text}, ensure_ascii=False),
    }
    payload = _call_api(
        MESSAGES_PATH + "?receive_id_type=chat_id",
        body,
        bearer=bearer,
        base_url=resolved_base,
        post=post,
        timeout=timeout,
    )
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    message_id = data.get("message_id")
    if not message_id:
        raise FeishuAPIError("FEISHU_BAD_RESPONSE", "发消息响应缺 message_id", api_code=payload.get("code"))
    return {"ok": True, "message_id": str(message_id), "chat_id": chat_id.strip(), "msg_type": "text", "api_code": 0}


class CardTokenLimiter:
    """卡片回调 token 本地配额：30 分钟有效、最多 2 次（协议约束的先手拦截）。"""

    def __init__(
        self,
        *,
        max_uses: int = TOKEN_MAX_USES,
        ttl_seconds: float = TOKEN_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_uses = int(max_uses)
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._entries: dict[str, dict[str, float]] = {}

    def register(self, token: str, *, now: float | None = None) -> None:
        if token not in self._entries:
            current = self._clock() if now is None else float(now)
            self._entries[token] = {"first_seen": current, "uses": 0}

    def remaining(self, token: str, *, now: float | None = None) -> int:
        entry = self._entries.get(token)
        if entry is None:
            return self._max_uses
        current = self._clock() if now is None else float(now)
        if current - entry["first_seen"] > self._ttl_seconds:
            return 0
        return max(0, self._max_uses - int(entry["uses"]))

    def consume(self, token: str, *, now: float | None = None) -> int:
        """消耗一次更新额度并返回已用次数；过期或超次抛 ``FeishuCardTokenError``。"""
        if not isinstance(token, str) or not token.strip():
            raise FeishuCardTokenError("MISSING_CARD_TOKEN", "更新卡片必须带回调返回的 token")
        current = self._clock() if now is None else float(now)
        entry = self._entries.get(token)
        if entry is None:
            entry = {"first_seen": current, "uses": 0}
            self._entries[token] = entry
        if current - entry["first_seen"] > self._ttl_seconds:
            raise FeishuCardTokenError(
                "CARD_TOKEN_EXPIRED",
                f"卡片回调 token 已超过 {self._ttl_seconds:.0f} 秒有效期，不能再用它更新卡片",
            )
        if int(entry["uses"]) >= self._max_uses:
            raise FeishuCardTokenError(
                "CARD_TOKEN_EXHAUSTED",
                f"卡片回调 token 最多使用 {self._max_uses} 次，已用完",
            )
        entry["uses"] = int(entry["uses"]) + 1
        return int(entry["uses"])


def update_card(
    card_token: str,
    card: Mapping[str, Any],
    *,
    open_ids: Iterable[str] | None = None,
    credentials: FeishuCredentials | None = None,
    bearer_token: str | None = None,
    base_url: str | None = None,
    post: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    limiter: CardTokenLimiter | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """用回调 token 回写整张新卡片（``/open-apis/interactive/v1/card/update``）。"""
    if not isinstance(card_token, str) or not card_token.strip():
        raise FeishuCardTokenError("MISSING_CARD_TOKEN", "更新卡片必须带回调返回的 token")
    if not isinstance(card, Mapping) or not card:
        raise FeishuError("INVALID_ARGUMENT", "更新卡片必须提供完整的新卡片 JSON")
    if limiter is not None:
        limiter.consume(card_token, now=now)
    open_id_list = [str(oid) for oid in (open_ids or []) if str(oid).strip()]
    if card.get("schema") != CARD_SCHEMA_V2 and not open_id_list:
        raise FeishuCardTokenError(
            "OPEN_IDS_REQUIRED",
            "Card 1.0 更新卡片至少需要一个 open_id（否则飞书返回 300090）",
        )
    bearer, resolved_base = _resolve_bearer(credentials, bearer_token, base_url)
    body: dict[str, Any] = {"token": card_token, "card": dict(card)}
    if open_id_list:
        body["open_ids"] = open_id_list
    payload = _call_api(
        CARD_UPDATE_PATH,
        body,
        bearer=bearer,
        base_url=resolved_base,
        post=post,
        timeout=timeout,
    )
    return {"ok": True, "api_code": 0, "open_ids": open_id_list, "request_id": payload.get("request_id")}


# ---------------------------------------------------------------------------
# 按钮业务键
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ActionValue:
    """按钮回传的业务键（stay_no + item_code + audit_batch）。"""

    action: str
    stay_no: str
    item_code: str
    audit_batch: str


def build_action_value(action: str, *, stay_no: str, item_code: str, audit_batch: str) -> dict[str, str]:
    """构造按钮 ``action_value``：动作 + 三元素业务键。"""
    if action not in (ACTION_CONFIRM, ACTION_REJECT):
        raise ValueError(f"未知卡片动作：{action!r}（只允许 confirm / reject）")
    cleaned: dict[str, str] = {}
    for name, value in (("stay_no", stay_no), ("item_code", item_code), ("audit_batch", audit_batch)):
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"业务键 {name} 不能为空")
        cleaned[name] = value.strip()
    return {"action": action, **cleaned}


def parse_action_value(raw: Any) -> ActionValue:
    """解析按钮回调 ``action_value``（JSON 字符串或对象）；不合法抛 ``FeishuEventError``。"""
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise FeishuEventError("MISSING_BUSINESS_KEY", "按钮回调没有带业务键（action_value 为空）")
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise FeishuEventError("INVALID_ACTION_VALUE", f"action_value 不是合法 JSON：{exc}") from exc
    elif isinstance(raw, Mapping):
        value = dict(raw)
    else:
        raise FeishuEventError("INVALID_ACTION_VALUE", "action_value 必须是 JSON 对象或 JSON 字符串")
    if not isinstance(value, dict):
        raise FeishuEventError("INVALID_ACTION_VALUE", "action_value 必须是 JSON 对象")

    action = value.get("action")
    if action not in (ACTION_CONFIRM, ACTION_REJECT):
        raise FeishuEventError("UNKNOWN_ACTION", f"未知卡片动作 {action!r}：只允许 confirm / reject")
    stay_no = value.get("stay_no", value.get("item"))
    item_code = value.get("item_code", value.get("code"))
    audit_batch = value.get("audit_batch", value.get("batch"))
    missing = [
        name
        for name, candidate in (
            ("stay_no", stay_no),
            ("item_code", item_code),
            ("audit_batch", audit_batch),
        )
        if not isinstance(candidate, str) or not candidate.strip()
    ]
    if missing:
        raise FeishuEventError("MISSING_BUSINESS_KEY", f"按钮回调业务键缺失：{', '.join(missing)}")
    return ActionValue(
        action=str(action),
        stay_no=str(stay_no).strip(),
        item_code=str(item_code).strip(),
        audit_batch=str(audit_batch).strip(),
    )


def bind_card_actions(
    card: Mapping[str, Any],
    *,
    stay_no: str,
    item_code: str,
    audit_batch: str,
) -> dict[str, Any]:
    """把卡片里回调按钮的 ``action_value`` 绑上业务键（返回深拷贝，不改原卡片）。

    映射规则：``confirm`` → 确认；``reject`` / ``secondary`` → 退回；其余动作原样保留。
    """
    bound = copy.deepcopy(dict(card))
    body = bound.get("body") if isinstance(bound.get("body"), Mapping) else {}
    for element in body.get("elements") or []:
        if not isinstance(element, dict) or element.get("tag") != "action":
            continue
        for button in element.get("actions") or []:
            if not isinstance(button, dict):
                continue
            for behavior in button.get("behaviors") or []:
                if not isinstance(behavior, dict) or behavior.get("type") != "callback":
                    continue
                current = behavior.get("value") if isinstance(behavior.get("value"), Mapping) else {}
                raw_action = current.get("action")
                if raw_action == ACTION_CONFIRM:
                    mapped = ACTION_CONFIRM
                elif raw_action in (ACTION_REJECT, "secondary"):
                    mapped = ACTION_REJECT
                else:
                    continue
                behavior["value"] = build_action_value(
                    mapped, stay_no=stay_no, item_code=item_code, audit_batch=audit_batch
                )
    return bound


# ---------------------------------------------------------------------------
# 回调事件解析与订阅校验
# ---------------------------------------------------------------------------


def validate_event_subscription(events: Iterable[str]) -> tuple[str, ...]:
    """校验长连接订阅列表：只允许 ``card.action.trigger``，禁止与 ``_v1`` 同订。"""
    names = [str(name).strip() for name in (events or ()) if str(name).strip()]
    if EVENT_CARD_ACTION in names and FORBIDDEN_EVENT_CARD_ACTION_V1 in names:
        raise FeishuConfigError(
            "EVENT_SUBSCRIPTION_CONFLICT",
            "card.action.trigger 与 card.action.trigger_v1 不能同时订阅：同一动作会收到两遍事件",
        )
    if FORBIDDEN_EVENT_CARD_ACTION_V1 in names:
        raise FeishuConfigError(
            "EVENT_SUBSCRIPTION_CONFLICT",
            "只订阅 card.action.trigger；card.action.trigger_v1 是旧版事件，不与新版同订",
        )
    unknown = [name for name in names if name not in SUBSCRIBED_EVENTS]
    if unknown:
        raise FeishuConfigError(
            "UNKNOWN_EVENT_SUBSCRIPTION",
            f"未知订阅事件：{', '.join(unknown)}；本通道只订阅 card.action.trigger",
        )
    if EVENT_CARD_ACTION not in names:
        raise FeishuConfigError(
            "EVENT_SUBSCRIPTION_MISSING",
            "长连接必须订阅 card.action.trigger，否则收不到卡片按钮回调",
        )
    return tuple(names)


@dataclass(frozen=True)
class CardActionEvent:
    """解析后的卡片按钮回调。"""

    event_id: str
    event_type: str
    token: str | None = None
    action_value: Any = None
    action_tag: str | None = None
    operator_open_id: str | None = None
    chat_id: str | None = None
    message_id: str | None = None
    schema: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_id": self.event_id,
            "event_type": self.event_type,
            "token_present": bool(self.token),
            "action_tag": self.action_tag,
            "operator_open_id": self.operator_open_id,
            "chat_id": self.chat_id,
            "message_id": self.message_id,
            "schema": self.schema,
        }


def parse_event(payload: Any) -> CardActionEvent:
    """解析 ``card.action.trigger`` 回调载荷（兼容 v2 信封与扁平字段）。"""
    if not isinstance(payload, Mapping):
        raise FeishuEventError("INVALID_EVENT", "回调载荷必须是 JSON 对象")
    header = payload.get("header") if isinstance(payload.get("header"), Mapping) else {}
    event = payload.get("event") if isinstance(payload.get("event"), Mapping) else {}

    event_type = header.get("event_type") or event.get("type") or payload.get("type") or payload.get("event_type")
    if not isinstance(event_type, str) or not event_type.strip():
        raise FeishuEventError("INVALID_EVENT", "回调载荷缺 event_type")
    event_id = header.get("event_id") or event.get("event_id") or payload.get("event_id")
    if not isinstance(event_id, str) or not event_id.strip():
        raise FeishuEventError("MISSING_EVENT_ID", "回调载荷缺 event_id，无法做幂等去重")

    action = event.get("action") if isinstance(event.get("action"), Mapping) else {}
    flat_action = payload.get("action") if isinstance(payload.get("action"), Mapping) else {}
    action_value = action.get("value")
    if action_value is None:
        action_value = event.get("action_value", payload.get("action_value", flat_action.get("value")))
    action_tag = action.get("tag") or event.get("action_tag") or payload.get("action_tag") or flat_action.get("tag")

    operator = event.get("operator") if isinstance(event.get("operator"), Mapping) else {}
    operator_open_id = (
        operator.get("open_id")
        or event.get("operator_id")
        or payload.get("operator_id")
        or payload.get("open_id")
    )
    context = event.get("context") if isinstance(event.get("context"), Mapping) else {}
    token = event.get("token") or payload.get("token")
    chat_id = context.get("open_chat_id") or event.get("chat_id") or payload.get("chat_id")
    message_id = context.get("open_message_id") or event.get("message_id") or payload.get("message_id")

    return CardActionEvent(
        event_id=event_id.strip(),
        event_type=event_type.strip(),
        token=str(token).strip() if isinstance(token, str) and token.strip() else None,
        action_value=action_value,
        action_tag=str(action_tag) if action_tag else None,
        operator_open_id=(
            str(operator_open_id).strip()
            if isinstance(operator_open_id, str) and operator_open_id.strip()
            else None
        ),
        chat_id=str(chat_id) if isinstance(chat_id, str) and chat_id else None,
        message_id=str(message_id) if isinstance(message_id, str) and message_id else None,
        schema=str(payload.get("schema")) if payload.get("schema") is not None else None,
    )


# ---------------------------------------------------------------------------
# 结果卡片与 toast
# ---------------------------------------------------------------------------


def build_result_card(result: Mapping[str, Any], row: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """回写卡片的新文案：结论条 + 当前状态 + 回执号（无按钮，操作已结束）。"""
    outcome = str(result.get("outcome") or "")
    headline, template = _HEADER_TEMPLATE_BY_OUTCOME.get(outcome, ("操作未执行", "blue"))
    batch_id = result.get("batch_id") or "未指定批次"
    lines: list[str] = [f"**{headline}**"]
    message = result.get("message")
    if message:
        lines.append(str(message))
    if row is not None:
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
        stay_no = mask_stay_no(row.get("stay_no"))
        item_name = payload.get("item_name") or ""
        lines.append(
            f"{stay_no} · {item_name}（{row.get('item_code', '')}） · "
            f"计费 {payload.get('billed_days', '—')} 天 / 可计 {payload.get('billable_days', '—')} 天 / "
            f"差 {payload.get('diff_days', '—')} 天"
        )
        if row.get("verdict"):
            lines.append(f"判定：{row['verdict']}")
    if result.get("state_before") or result.get("state_after"):
        lines.append(f"状态：{result.get('state_before') or '—'} → {result.get('state_after') or '—'}")
    if result.get("ticket_no"):
        lines.append(f"回执号：{result['ticket_no']}")
    if result.get("operator"):
        lines.append(f"操作人：{result['operator']} · 时间：{result.get('timestamp') or ''}")
    if outcome == OUTCOME_BLOCKED:
        lines.append("下一步：按提示调整后重试；或在群里回复指令 / 用 CLI 确认（同一状态机）")
    if outcome == OUTCOME_WRITEBACK_FAILED:
        lines.append("下一步：核对 HIS 接口后重新确认；状态未推进，重试不会产生第二张单")
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": f"住院按日计费核查 · 批次 {batch_id}"},
        },
        "body": {"elements": [{"tag": "markdown", "content": line} for line in lines if line]},
    }


def _toast_for(result: Mapping[str, Any]) -> dict[str, str]:
    outcome = str(result.get("outcome") or "")
    message = str(result.get("message") or ("操作成功" if result.get("ok") else "操作失败"))
    if result.get("ok"):
        kind = "success" if outcome in (OUTCOME_WRITTEN_BACK, OUTCOME_DUPLICATE) else "info"
    elif outcome in (OUTCOME_BLOCKED, OUTCOME_WRITEBACK_FAILED, OUTCOME_UNKNOWN_ITEM):
        kind = "warning"
    else:
        kind = "error"
    return {"type": kind, "content": message}


# ---------------------------------------------------------------------------
# 回调 → 状态机桥接 + 幂等去重
# ---------------------------------------------------------------------------


def _default_card_updater(card_token: str, card: Mapping[str, Any], open_ids: list[str] | None) -> dict[str, Any]:
    """默认卡片更新：走 :func:`update_card`（凭据从环境变量读）。"""
    return update_card(card_token, card, open_ids=open_ids)


def _empty_result_template(event: CardActionEvent | None, timestamp: str) -> dict[str, Any]:
    return {
        "ok": False,
        "outcome": OUTCOME_INVALID_EVENT,
        "action": None,
        "batch_id": None,
        "stay_no": None,
        "item_code": None,
        "operator": None,
        "state_before": None,
        "state_after": None,
        "ticket_no": None,
        "outbound_calls": 0,
        "duplicate": False,
        "message": "",
        "error_code": None,
        "card_updated": False,
        "card_update_error": None,
        "card": None,
        "toast": None,
        "response": None,
        "replayed": False,
        "event_replayed": False,
        "event_id": event.event_id if event is not None else None,
        "timestamp": timestamp,
    }


class FeishuCallbackHandler:
    """飞书卡片按钮回调处理器：``event_id`` 幂等去重 → 业务键 → 状态机 → 回写卡片。

    依赖注入（全部可替换，便于脱网验证）：

    * ``outbound(payload) -> dict``：写回 HIS 出口，默认 ``his_client.post_ticket``；
    * ``operator_resolver(event) -> str``：回调 open_id → 审核员工号，默认用 open_id；
    * ``card_updater(token, card, open_ids) -> dict``：回写卡片，默认 :func:`update_card`；
    * ``deduper``：事件幂等器，默认状态库 ``im_event_dedup``（namespace=feishu）；
    * ``now()``：时间戳函数，默认 ``store.utc_now``。
    """

    def __init__(
        self,
        conn: Any,
        *,
        deduper: EventDeduper | None = None,
        outbound: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        operator_resolver: Callable[[CardActionEvent], str | None] | None = None,
        card_updater: Callable[[str, Mapping[str, Any], list[str] | None], Any] | None = None,
        limiter: CardTokenLimiter | None = None,
        now: Callable[[], str] | None = None,
    ) -> None:
        self.conn = conn
        self._deduper = deduper or EventDeduper(conn, namespace="feishu")
        self._outbound = outbound
        self._operator_resolver = operator_resolver or (lambda event: event.operator_open_id)
        self._card_updater = card_updater
        self._limiter = limiter if limiter is not None else CardTokenLimiter()
        self._now = now or store.utc_now
        self._executor = CardActionExecutor(conn, outbound=outbound, now=self._now)

    # -- 入口 ---------------------------------------------------------------

    def handle(self, payload: Any) -> dict[str, Any]:
        """处理一条回调载荷；同一 ``event_id`` 第二次投递只回放首次结果。"""
        try:
            event = parse_event(payload)
        except FeishuEventError as exc:
            result = _empty_result_template(None, self._now())
            result.update({"message": str(exc), "error_code": exc.code, "card": None})
            result["toast"] = _toast_for(result)
            result["response"] = {"toast": result["toast"]}
            return result

        if event.event_type != EVENT_CARD_ACTION:
            message = (
                f"不支持的事件类型 {event.event_type!r}：只处理 {EVENT_CARD_ACTION}"
                "（旧版 card.action.trigger_v1 不与新版同订）"
            )
            result = _empty_result_template(event, self._now())
            result.update({"outcome": OUTCOME_IGNORED_EVENT, "message": message, "error_code": "UNSUPPORTED_EVENT_TYPE"})
            result["toast"] = _toast_for(result)
            result["response"] = {"toast": result["toast"]}
            return result

        result, replayed = self._deduper.run_once(event.event_id, lambda: self._process_event(event))
        if replayed:
            result = dict(result)
            result["replayed"] = True
            result["event_replayed"] = True
        return result

    # -- 事件处理 -----------------------------------------------------------

    def _process_event(self, event: CardActionEvent) -> dict[str, Any]:
        timestamp = self._now()
        result = _empty_result_template(event, timestamp)

        if event.action_tag and event.action_tag != ACTION_BUTTON:
            result.update({
                "message": f"不支持的交互类型 {event.action_tag!r}：只处理按钮回调",
                "error_code": "UNSUPPORTED_ACTION_TAG",
            })
            return self._finalize(event, result, timestamp)

        try:
            action = parse_action_value(event.action_value)
        except FeishuEventError as exc:
            result.update({"message": str(exc), "error_code": exc.code})
            return self._finalize(event, result, timestamp)

        operator_raw = self._operator_resolver(event)
        operator = operator_raw.strip() if isinstance(operator_raw, str) else ""
        if not operator:
            result.update({
                "action": action.action,
                "batch_id": action.audit_batch,
                "stay_no": action.stay_no,
                "item_code": action.item_code,
                "message": "回调缺少操作人身份（operator open_id），无法留痕，未执行",
                "error_code": "MISSING_OPERATOR",
            })
            return self._finalize(event, result, timestamp)

        if action.action == ACTION_REJECT:
            fields = self._executor.execute(
                action=ACTION_REJECT,
                batch_id=action.audit_batch,
                stay_no=action.stay_no,
                item_code=action.item_code,
                operator=operator,
                timestamp=timestamp,
            )
        else:
            fields = self._executor.execute(
                action=action.action,
                batch_id=action.audit_batch,
                stay_no=action.stay_no,
                item_code=action.item_code,
                operator=operator,
                timestamp=timestamp,
            )
        result.update(fields)
        return self._finalize(event, result, timestamp)

    def _finalize(self, event: CardActionEvent, result: dict[str, Any], timestamp: str) -> dict[str, Any]:
        result["timestamp"] = timestamp
        row = None
        if result.get("batch_id") and result.get("stay_no") and result.get("item_code"):
            row = store.get_verdict(self.conn, result["batch_id"], result["stay_no"], result["item_code"])
        card = build_result_card(result, row)
        result["card"] = card
        result["toast"] = _toast_for(result)
        # 卡片文案通过回调 token 显式更新（update_card），回调响应只带 toast，避免双重更新
        result["response"] = {"toast": result["toast"]}
        updated, update_error = self._push_card(event, card)
        result["card_updated"] = updated
        result["card_update_error"] = update_error
        return result

    def _push_card(self, event: CardActionEvent, card: Mapping[str, Any]) -> tuple[bool, str | None]:
        if not event.token:
            return False, "MISSING_CARD_TOKEN"
        try:
            self._limiter.consume(event.token)
        except FeishuCardTokenError as exc:
            return False, f"{exc.code}: {exc}"
        updater = self._card_updater or _default_card_updater
        open_ids = [event.operator_open_id] if event.operator_open_id else None
        try:
            updater(event.token, card, open_ids)
        except FeishuError as exc:
            return False, f"{exc.code}: {exc}"
        except Exception as exc:  # noqa: BLE001 - 回写卡片失败不覆盖已落库的业务结果
            return False, f"{type(exc).__name__}: {exc}"
        return True, None


# ---------------------------------------------------------------------------
# 长连接：pbbp2 帧编解码 + 端点 + 重连退避 + 降级
# ---------------------------------------------------------------------------


class Pbbp2FrameCodec:
    """飞书长连接 pbbp2 帧编解码（标准库实现，不依赖 protobuf 运行时）。

    ``Frame`` 字段：1 SeqID(uint64) / 2 LogID(uint64) / 3 service(int32) / 4 method(int32) /
    5 headers(repeated ``{1 key, 2 value}``) / 6 payload_encoding / 7 payload_type /
    8 payload(bytes) / 9 LogIDNew(string)。``method``：0 控制帧、1 数据帧（回调事件）。
    """

    @staticmethod
    def _varint(value: int) -> bytes:
        if value < 0:
            value &= (1 << 64) - 1
        out = bytearray()
        while True:
            byte = value & 0x7F
            value >>= 7
            if value:
                out.append(byte | 0x80)
            else:
                out.append(byte)
                break
        return bytes(out)

    @staticmethod
    def _key(field_no: int, wire_type: int) -> bytes:
        return Pbbp2FrameCodec._varint((field_no << 3) | wire_type)

    @staticmethod
    def _field_varint(field_no: int, value: int) -> bytes:
        return Pbbp2FrameCodec._key(field_no, 0) + Pbbp2FrameCodec._varint(int(value))

    @staticmethod
    def _field_bytes(field_no: int, data: bytes) -> bytes:
        return Pbbp2FrameCodec._key(field_no, 2) + Pbbp2FrameCodec._varint(len(data)) + data

    @staticmethod
    def _decode_varint(raw: bytes, pos: int) -> tuple[int, int]:
        shift = 0
        result = 0
        while True:
            if pos >= len(raw):
                raise ValueError("pbbp2: 截断的 varint")
            byte = raw[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result, pos
            shift += 7
            if shift > 70:
                raise ValueError("pbbp2: varint 过长")

    @classmethod
    def encode(cls, frame: Mapping[str, Any]) -> bytes:
        out = bytearray()
        for field_no, name in ((1, "seq_id"), (2, "log_id"), (3, "service"), (4, "method")):
            value = int(frame.get(name) or 0)
            if value:
                out += cls._field_varint(field_no, value)
        headers = frame.get("headers") or {}
        items = headers.items() if isinstance(headers, Mapping) else headers
        for key, value in items:
            header_bytes = cls._field_bytes(1, str(key).encode("utf-8")) + cls._field_bytes(
                2, str(value).encode("utf-8")
            )
            out += cls._field_bytes(5, header_bytes)
        for field_no, name in ((6, "payload_encoding"), (7, "payload_type")):
            text = frame.get(name)
            if text:
                out += cls._field_bytes(field_no, str(text).encode("utf-8"))
        payload = frame.get("payload")
        if payload:
            data = payload if isinstance(payload, (bytes, bytearray)) else str(payload).encode("utf-8")
            out += cls._field_bytes(8, bytes(data))
        log_id_new = frame.get("log_id_new")
        if log_id_new:
            out += cls._field_bytes(9, str(log_id_new).encode("utf-8"))
        return bytes(out)

    @classmethod
    def decode(cls, raw: bytes) -> dict[str, Any]:
        data = bytes(raw)
        frame: dict[str, Any] = {
            "seq_id": 0,
            "log_id": 0,
            "service": 0,
            "method": 0,
            "headers": {},
            "payload_encoding": "",
            "payload_type": "",
            "payload": b"",
            "log_id_new": "",
        }
        pos = 0
        while pos < len(data):
            key, pos = cls._decode_varint(data, pos)
            field_no, wire_type = key >> 3, key & 0x07
            if wire_type == 0:
                value, pos = cls._decode_varint(data, pos)
                if field_no == 1:
                    frame["seq_id"] = value
                elif field_no == 2:
                    frame["log_id"] = value
                elif field_no == 3:
                    frame["service"] = value
                elif field_no == 4:
                    frame["method"] = value
            elif wire_type == 2:
                length, pos = cls._decode_varint(data, pos)
                if pos + length > len(data):
                    raise ValueError("pbbp2: 截断的长度字段")
                chunk = data[pos : pos + length]
                pos += length
                if field_no == 5:
                    header = cls._decode_header(chunk)
                    frame["headers"][header[0]] = header[1]
                elif field_no == 6:
                    frame["payload_encoding"] = chunk.decode("utf-8", errors="replace")
                elif field_no == 7:
                    frame["payload_type"] = chunk.decode("utf-8", errors="replace")
                elif field_no == 8:
                    frame["payload"] = chunk
                elif field_no == 9:
                    frame["log_id_new"] = chunk.decode("utf-8", errors="replace")
            elif wire_type == 1:
                pos += 8
            elif wire_type == 5:
                pos += 4
            else:
                raise ValueError(f"pbbp2: 不支持的 wire type {wire_type}")
            if pos > len(data):
                raise ValueError("pbbp2: 截断的帧")
        return frame

    @classmethod
    def _decode_header(cls, chunk: bytes) -> tuple[str, str]:
        key = ""
        value = ""
        pos = 0
        while pos < len(chunk):
            tag, pos = cls._decode_varint(chunk, pos)
            field_no, wire_type = tag >> 3, tag & 0x07
            if wire_type != 2:
                raise ValueError("pbbp2: header 字段必须是长度前缀")
            length, pos = cls._decode_varint(chunk, pos)
            if pos + length > len(chunk):
                raise ValueError("pbbp2: header 截断")
            text = chunk[pos : pos + length].decode("utf-8", errors="replace")
            pos += length
            if field_no == 1:
                key = text
            elif field_no == 2:
                value = text
        return key, value


def _load_websocket_connect() -> Callable[..., Any]:
    """延迟导入 websockets（未安装时给可降级的明确错误，不在模块导入期崩溃）。"""
    try:
        from websockets.sync.client import connect as ws_connect
    except Exception as exc:  # ImportError 或版本过旧缺 sync 客户端
        raise FeishuDependencyError(
            "DRIVER_MISSING",
            "飞书长连接需要 websockets>=12：python -m pip install websockets；"
            "缺失时降级到群内回复指令 / CLI 确认",
        ) from exc
    return ws_connect


def _default_ws_connect(url: str, *, ping_interval: float = DEFAULT_PING_INTERVAL_S) -> Any:
    ws_connect = _load_websocket_connect()
    try:
        return ws_connect(url, ping_interval=ping_interval, ping_timeout=ping_interval, close_timeout=5.0)
    except Exception as exc:  # noqa: BLE001
        raise ConnectionError(f"飞书长连接失败：{type(exc).__name__}: {exc}") from exc


def _websocket_dependency_available() -> bool:
    try:
        _load_websocket_connect()
    except FeishuUnavailableError:
        return False
    return True


def fetch_ws_endpoint(
    credentials: FeishuCredentials,
    *,
    base_url: str | None = None,
    post: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """取长连接接入点：``POST {base}/callback/ws/endpoint``（AppID + AppSecret）。"""
    base = (base_url or credentials.base_url).rstrip("/")
    url = base + WS_ENDPOINT_PATH
    body = {"AppID": credentials.app_id, "AppSecret": credentials.app_secret}
    headers = {"Content-Type": "application/json; charset=utf-8", "locale": "zh"}
    post_fn = post or _default_post
    status, text = post_fn(url, body, headers, timeout)
    payload = _parse_body(text)
    api_code = payload.get("code")
    if int(status) >= 400 or api_code not in (0, None):
        raise FeishuAPIError(
            "FEISHU_API_ERROR",
            f"取长连接端点失败：http={status} code={api_code} msg={payload.get('msg') or payload.get('message') or ''}",
            api_code=api_code,
            status=int(status),
        )
    data = payload.get("data") if isinstance(payload.get("data"), Mapping) else {}
    ws_url = data.get("URL") or data.get("url")
    if not isinstance(ws_url, str) or not ws_url.strip():
        raise FeishuAPIError("FEISHU_BAD_RESPONSE", "长连接端点响应缺 URL", api_code=api_code)
    config = data.get("ClientConfig") or data.get("client_config") or {}
    return {
        "url": ws_url.strip(),
        "client_config": dict(config) if isinstance(config, Mapping) else {},
        "api_code": api_code,
    }


def long_connection_availability(
    *,
    credentials: FeishuCredentials | None = None,
    env: Mapping[str, str] | None = None,
    connect: Callable[..., Any] | None = None,
    dependency_check: Callable[[], bool] | None = None,
    base_url: str | None = None,
) -> dict[str, Any]:
    """检查长连接可用性（doctor 自检与降级判定共用）。"""
    check = dependency_check or _websocket_dependency_available
    if connect is None and not check():
        return {
            "available": False,
            "code": "DRIVER_MISSING",
            "message": "缺少 websockets 依赖：python -m pip install websockets；可先降级到回复指令 / CLI 确认",
            "fallback": list(DEGRADED_FALLBACKS),
        }
    try:
        creds = credentials or resolve_credentials(dict(env) if env is not None else None)
    except FeishuConfigError as exc:
        return {
            "available": False,
            "code": exc.code,
            "message": str(exc),
            "fallback": list(DEGRADED_FALLBACKS),
        }
    return {
        "available": True,
        "code": None,
        "message": "ok",
        "base_url": base_url or creds.base_url,
        "fallback": [],
    }


class FeishuLongConnection:
    """飞书长连接：取端点 → 建连 → 收帧分发 → 断线退避重连；不可用时明确降级。

    ``connect(url, ping_interval=...)`` 可注入替身（返回带 ``recv()/send()/close()`` 的对象）；
    默认走 ``websockets.sync.client.connect``。缺 ``websockets`` 或凭据时置
    ``state="unavailable"``、``degraded_reason=<code>`` 并回调 ``on_degraded`` 后返回统计，
    由调用方继续以降级入口（回复指令 / CLI）工作，不无限重试。
    """

    def __init__(
        self,
        handler: FeishuCallbackHandler,
        *,
        credentials: FeishuCredentials | None = None,
        base_url: str | None = None,
        post: Callable[..., tuple[int, Any]] | None = None,
        connect: Callable[..., Any] | None = None,
        sleep: Callable[[float], Any] = time.sleep,
        backoff: Iterable[float] = DEFAULT_BACKOFF,
        max_cycles: int | None = None,
        on_degraded: Callable[[Mapping[str, Any]], Any] | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.handler = handler
        self._credentials = credentials
        self._base_url = base_url
        self._post = post
        self._connect = connect
        self._sleep = sleep
        schedule = tuple(float(x) for x in backoff) if not isinstance(backoff, (int, float)) else (float(backoff),)
        self._backoff = schedule or DEFAULT_BACKOFF
        self._max_cycles = max_cycles
        self._on_degraded = on_degraded
        self._timeout = timeout
        self.state = "idle"
        self.degraded_reason: str | None = None

    def _next_delay(self, index: int) -> float:
        return self._backoff[min(index, len(self._backoff) - 1)]

    def _degrade(self, stats: dict[str, Any], code: str, message: str) -> dict[str, Any]:
        stats["degraded"] = True
        stats["degraded_code"] = code
        stats["last_error"] = message
        stats["fallback"] = list(DEGRADED_FALLBACKS)
        self.state = "unavailable"
        self.degraded_reason = code
        if self._on_degraded is not None:
            self._on_degraded({
                "code": code,
                "message": message,
                "hint": DEGRADED_HINT,
                "fallback": list(DEGRADED_FALLBACKS),
            })
        return stats

    def run_forever(self, stop: Any = None) -> dict[str, Any]:
        """常驻循环（``stop`` 可为 ``threading.Event`` 或返回布尔值的函数）；返回统计。"""
        stats: dict[str, Any] = {
            "connects": 0,
            "connect_failed": 0,
            "disconnects": 0,
            "cycles": 0,
            "frames": 0,
            "events": 0,
            "errors": 0,
            "decode_errors": 0,
            "sleeps": [],
            "degraded": False,
            "degraded_code": None,
            "last_error": None,
            "fallback": [],
        }

        def _stopped() -> bool:
            if stop is None:
                return False
            if hasattr(stop, "is_set"):
                return bool(stop.is_set())
            return bool(stop())

        try:
            credentials = self._credentials or resolve_credentials()
            if self._connect is None:
                _load_websocket_connect()
        except (FeishuUnavailableError, FeishuConfigError) as exc:
            return self._degrade(stats, exc.code, str(exc))

        endpoint: dict[str, Any] | None = None
        delay_index = 0
        while not _stopped():
            if self._max_cycles is not None and stats["cycles"] >= self._max_cycles:
                break
            stats["cycles"] += 1
            try:
                if endpoint is None:
                    endpoint = fetch_ws_endpoint(
                        credentials, base_url=self._base_url, post=self._post, timeout=self._timeout
                    )
                ping_raw = (endpoint.get("client_config") or {}).get("PingInterval", DEFAULT_PING_INTERVAL_S)
                try:
                    ping_interval = float(ping_raw)
                except (TypeError, ValueError):
                    ping_interval = DEFAULT_PING_INTERVAL_S
                connector = self._connect or _default_ws_connect
                transport = connector(endpoint["url"], ping_interval=ping_interval)
            except (FeishuUnavailableError, FeishuConfigError) as exc:
                return self._degrade(stats, exc.code, str(exc))
            except Exception as exc:  # noqa: BLE001 - 端点/建连失败按退避重试
                stats["connect_failed"] += 1
                stats["last_error"] = f"{type(exc).__name__}: {exc}"
                self.state = "reconnecting"
                if self._max_cycles is not None and stats["cycles"] >= self._max_cycles:
                    break
                delay = self._next_delay(delay_index)
                delay_index += 1
                stats["sleeps"].append(delay)
                self._sleep(delay)
                continue

            stats["connects"] += 1
            self.state = "connected"
            delay_index = 0
            try:
                self._serve(transport, stats)
            except FeishuUnavailableError as exc:
                return self._degrade(stats, exc.code, str(exc))
            except Exception as exc:  # noqa: BLE001 - 断线后重连
                stats["last_error"] = f"{type(exc).__name__}: {exc}"
            finally:
                try:
                    transport.close()
                except Exception:  # noqa: BLE001
                    pass
            stats["disconnects"] += 1
            self.state = "reconnecting"
            if _stopped():
                break
            if self._max_cycles is not None and stats["cycles"] >= self._max_cycles:
                break
            delay = self._next_delay(delay_index)
            delay_index += 1
            stats["sleeps"].append(delay)
            self._sleep(delay)
        return stats

    def _serve(self, transport: Any, stats: dict[str, Any]) -> None:
        while True:
            raw = transport.recv()
            if raw is None:
                return
            self._handle_inbound(raw, transport, stats)

    def _handle_inbound(self, raw: Any, transport: Any, stats: dict[str, Any]) -> None:
        frame: dict[str, Any] | None = None
        try:
            if isinstance(raw, Mapping):
                envelope: Any = raw
            elif isinstance(raw, (bytes, bytearray)):
                try:
                    frame = Pbbp2FrameCodec.decode(bytes(raw))
                except ValueError:
                    envelope = json.loads(bytes(raw).decode("utf-8"))
                else:
                    if int(frame.get("method") or 0) != FRAME_METHOD_DATA:
                        stats["frames"] += 1
                        return
                    payload_bytes = frame.get("payload") or b""
                    if isinstance(payload_bytes, (bytes, bytearray)):
                        envelope = json.loads(bytes(payload_bytes).decode("utf-8"))
                    else:
                        envelope = json.loads(str(payload_bytes))
            elif isinstance(raw, str):
                envelope = json.loads(raw)
            else:
                raise ValueError(f"未知帧类型：{type(raw).__name__}")
        except Exception as exc:  # noqa: BLE001 - 坏帧不拖垮连接
            stats["decode_errors"] += 1
            stats["errors"] += 1
            stats["last_error"] = f"decode: {type(exc).__name__}: {exc}"
            return

        stats["frames"] += 1
        try:
            result = self.handler.handle(envelope)
        except Exception as exc:  # noqa: BLE001 - 处理器异常归一为 ack，不断连
            stats["errors"] += 1
            stats["last_error"] = f"handler: {type(exc).__name__}: {exc}"
            result = {
                "ok": False,
                "outcome": OUTCOME_HANDLER_ERROR,
                "error_code": type(exc).__name__,
                "message": str(exc),
                "response": {"toast": {"type": "error", "content": "处理回调失败"}},
                "event_replayed": False,
            }
        if not result.get("event_replayed"):
            stats["events"] += 1
        ack = result.get("response") or {}
        try:
            if frame is not None:
                headers = dict(frame.get("headers") or {})
                headers["biz_rt"] = "0"
                reply = {
                    "seq_id": frame.get("seq_id", 0),
                    "log_id": frame.get("log_id", 0),
                    "service": frame.get("service", 0),
                    "method": int(frame.get("method") or FRAME_METHOD_DATA),
                    "headers": headers,
                    "payload": json.dumps(ack, ensure_ascii=False).encode("utf-8"),
                }
                transport.send(Pbbp2FrameCodec.encode(reply))
            else:
                transport.send(json.dumps(ack, ensure_ascii=False))
        except Exception as exc:  # noqa: BLE001
            stats["errors"] += 1
            stats["last_error"] = f"ack: {type(exc).__name__}: {exc}"


__all__ = [
    "ACTION_BUTTON",
    "ACTION_CONFIRM",
    "ACTION_REJECT",
    "APP_ID_ENV",
    "APP_SECRET_ENV",
    "BOT_TOKEN_ENV",
    "BASE_URL_ENV",
    "CARD_UPDATE_PATH",
    "DEFAULT_BASE_URL",
    "DEFAULT_BACKOFF",
    "DEGRADED_FALLBACKS",
    "DEGRADED_HINT",
    "EVENT_CARD_ACTION",
    "FORBIDDEN_EVENT_CARD_ACTION_V1",
    "MESSAGES_PATH",
    "REQUIRED_CREDENTIAL_ENVS",
    "SUBSCRIBED_EVENTS",
    "TOKEN_MAX_USES",
    "TOKEN_TTL_SECONDS",
    "ActionValue",
    "CardActionEvent",
    "CardTokenLimiter",
    "FeishuAPIError",
    "FeishuCallbackHandler",
    "FeishuCardTokenError",
    "FeishuConfigError",
    "FeishuCredentials",
    "FeishuDependencyError",
    "FeishuError",
    "FeishuEventError",
    "FeishuLongConnection",
    "FeishuUnavailableError",
    "Pbbp2FrameCodec",
    "bind_card_actions",
    "build_action_value",
    "build_result_card",
    "fetch_ws_endpoint",
    "long_connection_availability",
    "parse_action_value",
    "parse_event",
    "resolve_credentials",
    "send_card",
    "send_text",
    "update_card",
    "validate_event_subscription",
]
