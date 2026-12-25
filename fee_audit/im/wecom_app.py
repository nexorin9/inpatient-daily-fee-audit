"""任务 41（通道二）：企业微信自建应用模板卡片 —— 发送 + 按钮回调 + response_code 更新。

协议要点（research.md §4.1 / §4.3）：

* 自建应用模板卡片（需企业微信 3.1.12+）：``POST {base}/cgi-bin/message/send?access_token=…``，
  ``msgtype=template_card``；按钮 ``key`` 放业务键（与飞书同一套
  ``{"action","stay_no","item_code","audit_batch"}`` 的紧凑 JSON 字符串）。
* 按钮回调：``Event=template_card_event``，业务键在 ``EventKey``，配对 ``TaskId`` 做事件幂等键
  （``EventKey+TaskId``，复用 :class:`fee_audit.im.dedup.EventDeduper`，namespace=wecom）。
* 更新卡片：``POST {base}/cgi-bin/message/update_template_card?access_token=…``，带
  ``response_code``（**72 小时内有效且只能使用一次**）与完整新 ``template_card``；
  :class:`ResponseCodeLimiter` 在本地先行拦截重复使用 / 过期。
* 凭据只从环境变量读：``CF_WECOM_CORP_ID`` / ``CF_WECOM_SECRET`` / ``CF_WECOM_AGENT_ID`` /
  ``CF_WECOM_CARD_TOKEN``（应用 access_token 凭据位；未配置时用 corpid+corpsecret 走
  ``cgi-bin/gettoken`` 交换）与可选 ``CF_WECOM_BASE_URL``。
* 确认 / 退回动作经 :class:`fee_audit.im.actions.CardActionExecutor` 写入与飞书通道**同一个
  状态机**与同一写回出口，落库结果一致。
"""

from __future__ import annotations

import copy
import json
import os
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import Any, Callable, Iterable, Mapping

from ..report.logging import mask_stay_no
from ..state import store
from .actions import (
    ACTION_CONFIRM,
    ACTION_REJECT,
    OUTCOME_BLOCKED,
    OUTCOME_DUPLICATE,
    OUTCOME_IGNORED_EVENT,
    OUTCOME_INVALID_EVENT,
    OUTCOME_REJECTED,
    OUTCOME_UNKNOWN_ITEM,
    OUTCOME_WRITEBACK_FAILED,
    OUTCOME_WRITTEN_BACK,
    CardActionExecutor,
)
from .dedup import EventDeduper
from .feishu import (
    ActionValue,
    FeishuError,
    build_action_value,
    parse_action_value,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

DEFAULT_BASE_URL = "https://qyapi.weixin.qq.com"
BASE_URL_ENV = "CF_WECOM_BASE_URL"
CORP_ID_ENV = "CF_WECOM_CORP_ID"
SECRET_ENV = "CF_WECOM_SECRET"
AGENT_ID_ENV = "CF_WECOM_AGENT_ID"
CARD_TOKEN_ENV = "CF_WECOM_CARD_TOKEN"
REQUIRED_APP_CREDENTIAL_ENVS: tuple[str, ...] = (CORP_ID_ENV, SECRET_ENV, AGENT_ID_ENV)

GET_TOKEN_PATH = "/cgi-bin/gettoken"
MESSAGE_SEND_PATH = "/cgi-bin/message/send"
UPDATE_TEMPLATE_CARD_PATH = "/cgi-bin/message/update_template_card"

DEFAULT_TIMEOUT_S = 5.0
EVENT_TEMPLATE_CARD = "template_card_event"
RESPONSE_CODE_MAX_USES = 1
RESPONSE_CODE_TTL_SECONDS = 72 * 3600
DEDUP_NAMESPACE = "wecom"

CARD_TYPES = (
    "text_notice",
    "news_notice",
    "button_interaction",
    "vote_interaction",
    "multiple_interaction",
)

_HEADER_BY_OUTCOME: dict[str, str] = {
    OUTCOME_WRITTEN_BACK: "已确认并写回",
    OUTCOME_DUPLICATE: "已确认并写回（重复操作）",
    OUTCOME_REJECTED: "已退回（不写回 HIS）",
    OUTCOME_BLOCKED: "操作被拒，状态未变",
    OUTCOME_WRITEBACK_FAILED: "写回失败，状态未推进",
    OUTCOME_UNKNOWN_ITEM: "找不到对应结论",
    OUTCOME_INVALID_EVENT: "回调无法处理",
    OUTCOME_IGNORED_EVENT: "已忽略的回调",
}


# ---------------------------------------------------------------------------
# 错误
# ---------------------------------------------------------------------------


class WeComError(RuntimeError):
    """企业微信通道错误基类。"""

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


class WeComConfigError(WeComError):
    """凭据/配置错误。"""


class WeComAPIError(WeComError):
    """企业微信接口返回非 0 errcode 或 HTTP 错误。"""


class WeComEventError(WeComError):
    """回调载荷或按钮业务键不合法。"""


class WeComResponseCodeError(WeComError):
    """response_code 缺失 / 过期 / 已使用 / 缺更新对象。"""


# ---------------------------------------------------------------------------
# 凭据与 HTTP 传输
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WeComCredentials:
    """企业微信自建应用凭据（全部来自环境变量，``repr`` 不泄露值）。"""

    corp_id: str
    secret: str
    agent_id: str
    card_token: str | None = None
    base_url: str = DEFAULT_BASE_URL

    def __repr__(self) -> str:  # pragma: no cover - 防泄露表示
        return (
            f"WeComCredentials(corp_id={self.corp_id!r}, secret='***', "
            f"agent_id={self.agent_id!r}, card_token={'***' if self.card_token else None}, "
            f"base_url={self.base_url!r})"
        )


def _env_text(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def resolve_app_credentials(env: Mapping[str, str] | None = None) -> WeComCredentials:
    """解析自建应用凭据；缺必填项抛 ``WeComConfigError(MISSING_CREDENTIAL)``。"""
    source = os.environ if env is None else env
    values = {name: _env_text(source, name) for name in REQUIRED_APP_CREDENTIAL_ENVS}
    missing = [name for name in REQUIRED_APP_CREDENTIAL_ENVS if not values[name]]
    if missing:
        raise WeComConfigError(
            "MISSING_CREDENTIAL",
            f"缺少企业微信应用凭据环境变量：{', '.join(missing)}",
            details={"missing": missing},
        )
    base_url = (_env_text(source, BASE_URL_ENV) or DEFAULT_BASE_URL).rstrip("/")
    return WeComCredentials(
        corp_id=str(values[CORP_ID_ENV]),
        secret=str(values[SECRET_ENV]),
        agent_id=str(values[AGENT_ID_ENV]),
        card_token=_env_text(source, CARD_TOKEN_ENV),
        base_url=base_url,
    )


def _agent_id_int(agent_id: Any) -> int:
    try:
        return int(str(agent_id).strip())
    except (TypeError, ValueError) as exc:
        raise WeComConfigError("INVALID_AGENT_ID", f"CF_WECOM_AGENT_ID 必须是整数：{agent_id!r}") from exc


def _default_http(
    method: str,
    url: str,
    *,
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> tuple[int, str]:
    """默认 HTTP 传输（httpx）；测试可注入 ``(method, url, **kwargs) -> (status, text)``。"""
    try:
        import httpx

        resp = httpx.request(
            method,
            url,
            params=dict(params) if params else None,
            json=dict(json_body) if json_body is not None else None,
            headers=dict(headers or {}),
            timeout=timeout,
        )
    except ImportError as exc:
        raise WeComError("DRIVER_MISSING", "企业微信通道需要 httpx：python -m pip install httpx") from exc
    except Exception as exc:  # noqa: BLE001
        code = "TIMEOUT" if "Timeout" in type(exc).__name__ else "CONNECT_FAILED"
        raise WeComError(code, f"企业微信接口请求失败：{type(exc).__name__}: {exc}") from exc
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
    method: str,
    path: str,
    *,
    base_url: str,
    params: Mapping[str, Any] | None = None,
    json_body: Mapping[str, Any] | None = None,
    http: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    url = base_url.rstrip("/") + path
    caller = http or _default_http
    try:
        status, text = caller(method, url, params=params, json_body=json_body, headers=None, timeout=timeout)
    except WeComError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise WeComError("CONNECT_FAILED", f"企业微信接口请求失败：{type(exc).__name__}: {exc}") from exc
    payload = _parse_body(text)
    errcode = payload.get("errcode")
    if int(status) >= 400 or errcode not in (0, None):
        errmsg = payload.get("errmsg") or payload.get("raw") or ""
        raise WeComAPIError(
            "WECOM_API_ERROR",
            f"企业微信接口返回错误：http={status} errcode={errcode} errmsg={errmsg}",
            api_code=errcode,
            status=int(status),
        )
    return payload


# ---------------------------------------------------------------------------
# access_token / 发送模板卡片 / 更新模板卡片
# ---------------------------------------------------------------------------


def fetch_access_token(
    credentials: WeComCredentials,
    *,
    http: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """用 corpid + corpsecret 换取应用 access_token（``GET /cgi-bin/gettoken``）。"""
    payload = _call_api(
        "GET",
        GET_TOKEN_PATH,
        base_url=credentials.base_url,
        params={"corpid": credentials.corp_id, "corpsecret": credentials.secret},
        http=http,
        timeout=timeout,
    )
    token = payload.get("access_token")
    if not isinstance(token, str) or not token.strip():
        raise WeComAPIError("WECOM_BAD_RESPONSE", "gettoken 响应缺 access_token", api_code=payload.get("errcode"))
    try:
        expires_in = int(payload.get("expires_in") or 0)
    except (TypeError, ValueError):
        expires_in = 0
    return {"access_token": token.strip(), "expires_in": expires_in, "errcode": 0}


def resolve_access_token(
    credentials: WeComCredentials,
    *,
    http: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> str:
    """取应用 access_token：配置了 ``CF_WECOM_CARD_TOKEN`` 直接用，否则走 gettoken 交换。"""
    if credentials.card_token:
        return credentials.card_token
    return fetch_access_token(credentials, http=http, timeout=timeout)["access_token"]


def build_button_key(action: str, *, stay_no: str, item_code: str, audit_batch: str) -> str:
    """按钮 ``key``（即回调 ``EventKey``）：业务键的紧凑 JSON 字符串。"""
    return json.dumps(
        build_action_value(action, stay_no=stay_no, item_code=item_code, audit_batch=audit_batch),
        ensure_ascii=False,
        separators=(",", ":"),
    )


def parse_button_key(raw: Any) -> ActionValue:
    """解析回调 ``EventKey``；不合法抛 ``WeComEventError``（错误码与飞书通道一致）。"""
    try:
        return parse_action_value(raw)
    except FeishuError as exc:
        raise WeComEventError(exc.code, str(exc)) from exc


def bind_template_card(
    card: Mapping[str, Any],
    *,
    stay_no: str,
    item_code: str,
    audit_batch: str,
) -> dict[str, Any]:
    """把模板卡片里的按钮 key 绑成业务键（深拷贝，不改原卡片）。

    支持 ``button_list``（``button_interaction``）、``jump_list`` 与 ``card_action.key``：
    原 key 为 ``confirm`` → 确认，``reject`` / ``secondary`` → 退回，其余保持不变。
    """
    bound = copy.deepcopy(dict(card))

    def _bind(items: Any) -> None:
        for item in items or []:
            if not isinstance(item, dict):
                continue
            key = item.get("key")
            if key == ACTION_CONFIRM:
                action = ACTION_CONFIRM
            elif key in (ACTION_REJECT, "secondary"):
                action = ACTION_REJECT
            else:
                continue
            item["key"] = build_button_key(
                action, stay_no=stay_no, item_code=item_code, audit_batch=audit_batch
            )

    _bind(bound.get("button_list"))
    _bind(bound.get("jump_list"))
    card_action = bound.get("card_action")
    if isinstance(card_action, dict) and card_action.get("key") in (ACTION_CONFIRM, ACTION_REJECT, "secondary"):
        key = card_action["key"]
        action = ACTION_CONFIRM if key == ACTION_CONFIRM else ACTION_REJECT
        card_action["key"] = build_button_key(action, stay_no=stay_no, item_code=item_code, audit_batch=audit_batch)
    return bound


def send_template_card(
    credentials: WeComCredentials,
    touser: str,
    template_card: Mapping[str, Any],
    *,
    http: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    agent_id: Any = None,
) -> dict[str, Any]:
    """发送自建应用模板卡片：``POST /cgi-bin/message/send?access_token=…``。"""
    if not isinstance(touser, str) or not touser.strip():
        raise WeComError("INVALID_ARGUMENT", "touser 不能为空（成员账号 / @all）")
    if not isinstance(template_card, Mapping) or not template_card:
        raise WeComError("INVALID_ARGUMENT", "template_card 不能为空")
    access_token = resolve_access_token(credentials, http=http, timeout=timeout)
    body = {
        "touser": touser.strip(),
        "msgtype": "template_card",
        "agentid": _agent_id_int(agent_id if agent_id is not None else credentials.agent_id),
        "template_card": dict(template_card),
    }
    payload = _call_api(
        "POST",
        MESSAGE_SEND_PATH,
        base_url=credentials.base_url,
        params={"access_token": access_token},
        json_body=body,
        http=http,
        timeout=timeout,
    )
    msgid = payload.get("msgid")
    if not msgid:
        raise WeComAPIError("WECOM_BAD_RESPONSE", "发送模板卡片响应缺 msgid", api_code=payload.get("errcode"))
    return {"ok": True, "msgid": str(msgid), "touser": touser.strip(), "msgtype": "template_card", "errcode": 0}


class ResponseCodeLimiter:
    """``response_code`` 本地配额：72 小时有效、只能使用一次（协议约束的先手拦截）。"""

    def __init__(
        self,
        *,
        max_uses: int = RESPONSE_CODE_MAX_USES,
        ttl_seconds: float = RESPONSE_CODE_TTL_SECONDS,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._max_uses = int(max_uses)
        self._ttl_seconds = float(ttl_seconds)
        self._clock = clock
        self._entries: dict[str, dict[str, float]] = {}

    def register(self, response_code: str, *, now: float | None = None) -> None:
        if response_code not in self._entries:
            current = self._clock() if now is None else float(now)
            self._entries[response_code] = {"first_seen": current, "uses": 0}

    def remaining(self, response_code: str, *, now: float | None = None) -> int:
        entry = self._entries.get(response_code)
        if entry is None:
            return self._max_uses
        current = self._clock() if now is None else float(now)
        if current - entry["first_seen"] > self._ttl_seconds:
            return 0
        return max(0, self._max_uses - int(entry["uses"]))

    def consume(self, response_code: str, *, now: float | None = None) -> int:
        if not isinstance(response_code, str) or not response_code.strip():
            raise WeComResponseCodeError(
                "MISSING_RESPONSE_CODE", "更新模板卡片必须带回调返回的 response_code"
            )
        current = self._clock() if now is None else float(now)
        entry = self._entries.get(response_code)
        if entry is None:
            entry = {"first_seen": current, "uses": 0}
            self._entries[response_code] = entry
        if current - entry["first_seen"] > self._ttl_seconds:
            raise WeComResponseCodeError(
                "RESPONSE_CODE_EXPIRED",
                f"response_code 已超过 {self._ttl_seconds:.0f} 秒（72 小时）有效期，不能再用它更新卡片",
            )
        if int(entry["uses"]) >= self._max_uses:
            raise WeComResponseCodeError(
                "RESPONSE_CODE_EXHAUSTED",
                f"response_code 最多使用 {self._max_uses} 次，已用完",
            )
        entry["uses"] = int(entry["uses"]) + 1
        return int(entry["uses"])


def update_template_card(
    credentials: WeComCredentials,
    response_code: str,
    template_card: Mapping[str, Any],
    *,
    userids: Iterable[str],
    http: Callable[..., tuple[int, Any]] | None = None,
    timeout: float = DEFAULT_TIMEOUT_S,
    agent_id: Any = None,
    limiter: ResponseCodeLimiter | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """用 ``response_code`` 更新模板卡片：``POST /cgi-bin/message/update_template_card``。"""
    if not isinstance(response_code, str) or not response_code.strip():
        raise WeComResponseCodeError("MISSING_RESPONSE_CODE", "更新模板卡片必须带回调返回的 response_code")
    if not isinstance(template_card, Mapping) or not template_card:
        raise WeComError("INVALID_ARGUMENT", "更新模板卡片必须提供完整的新 template_card")
    ids = [str(uid).strip() for uid in (userids or []) if str(uid).strip()]
    if not ids:
        raise WeComResponseCodeError(
            "USERIDS_REQUIRED", "更新模板卡片必须提供至少一个 userid（回调 FromUserName）"
        )
    if limiter is not None:
        limiter.consume(response_code, now=now)
    access_token = resolve_access_token(credentials, http=http, timeout=timeout)
    body = {
        "userids": ids,
        "agentid": _agent_id_int(agent_id if agent_id is not None else credentials.agent_id),
        "response_code": response_code,
        "template_card": dict(template_card),
    }
    payload = _call_api(
        "POST",
        UPDATE_TEMPLATE_CARD_PATH,
        base_url=credentials.base_url,
        params={"access_token": access_token},
        json_body=body,
        http=http,
        timeout=timeout,
    )
    return {"ok": True, "errcode": 0, "userids": ids, "request_id": payload.get("request_id")}


# ---------------------------------------------------------------------------
# 回调解析
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class WeComCardEvent:
    """解析后的 ``template_card_event`` 回调（支持 XML 与键值映射两种输入）。"""

    event_type: str
    event_key: str | None = None
    task_id: str = ""
    response_code: str | None = None
    card_type: str | None = None
    from_user: str | None = None
    agent_id: str | None = None

    @property
    def dedup_id(self) -> str:
        """事件幂等键：``EventKey+TaskId``（research.md §4 风险表）。"""
        return f"{self.event_key or ''}|{self.task_id}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "event_type": self.event_type,
            "task_id": self.task_id,
            "card_type": self.card_type,
            "from_user": self.from_user,
            "agent_id": self.agent_id,
            "response_code_present": bool(self.response_code),
        }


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


def _xml_to_mapping(raw: str | bytes) -> dict[str, Any]:
    try:
        data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
        root = ET.fromstring(data)
    except (ET.ParseError, ValueError) as exc:
        raise WeComEventError("INVALID_EVENT", f"回调 XML 解析失败：{exc}") from exc
    out: dict[str, Any] = {}
    for child in root:
        out[child.tag] = (child.text or "").strip()
    return out


def parse_template_card_event(payload: Any) -> WeComCardEvent:
    """解析企业微信回调（XML 字符串 / JSON 字符串 / 映射）。"""
    if isinstance(payload, (bytes, bytearray, str)):
        text = bytes(payload).decode("utf-8", errors="replace") if isinstance(payload, (bytes, bytearray)) else payload
        text = text.strip()
        if not text:
            raise WeComEventError("INVALID_EVENT", "回调载荷为空")
        if text.startswith("<"):
            data = _xml_to_mapping(text)
        elif text.startswith("{"):
            try:
                parsed = json.loads(text)
            except ValueError as exc:
                raise WeComEventError("INVALID_EVENT", f"回调 JSON 解析失败：{exc}") from exc
            if not isinstance(parsed, Mapping):
                raise WeComEventError("INVALID_EVENT", "回调 JSON 必须是对象")
            data = dict(parsed)
        else:
            raise WeComEventError("INVALID_EVENT", "无法识别的回调格式（既不是 XML 也不是 JSON）")
    elif isinstance(payload, Mapping):
        data = dict(payload)
    else:
        raise WeComEventError("INVALID_EVENT", "回调载荷必须是 XML 字符串或键值映射")

    event_type = _pick(data, "Event", "event", "event_type")
    if not isinstance(event_type, str) or not event_type.strip():
        raise WeComEventError("INVALID_EVENT", "回调载荷缺 Event 字段")
    event_key = _pick(data, "EventKey", "event_key")
    task_id = _pick(data, "TaskId", "task_id")
    response_code = _pick(data, "ResponseCode", "response_code")
    card_type = _pick(data, "CardType", "card_type")
    from_user = _pick(data, "FromUserName", "FromUser", "from_user", "userid")
    agent_id = _pick(data, "AgentID", "AgentId", "agentid", "agent_id")

    if event_type.strip() == EVENT_TEMPLATE_CARD:
        if not isinstance(event_key, str) or not event_key.strip():
            raise WeComEventError("MISSING_EVENT_KEY", "template_card_event 缺 EventKey（按钮 key）")
    return WeComCardEvent(
        event_type=event_type.strip(),
        event_key=str(event_key).strip() if isinstance(event_key, str) and event_key.strip() else None,
        task_id=str(task_id).strip() if task_id is not None else "",
        response_code=(
            str(response_code).strip()
            if isinstance(response_code, str) and response_code.strip()
            else None
        ),
        card_type=str(card_type).strip() if card_type is not None else None,
        from_user=str(from_user).strip() if isinstance(from_user, str) and from_user.strip() else None,
        agent_id=str(agent_id).strip() if agent_id is not None else None,
    )


# ---------------------------------------------------------------------------
# 结果卡片与回调处理器
# ---------------------------------------------------------------------------


def build_wecom_result_card(result: Mapping[str, Any], row: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """更新后的模板卡片文案（``text_notice``，无按钮）。"""
    outcome = str(result.get("outcome") or "")
    headline = _HEADER_BY_OUTCOME.get(outcome, "操作未执行")
    batch_id = result.get("batch_id") or "未指定批次"
    detail_lines: list[str] = []
    if result.get("message"):
        detail_lines.append(str(result["message"]))
    horizontal: list[dict[str, str]] = []
    if row is not None:
        payload = row.get("payload") if isinstance(row.get("payload"), Mapping) else {}
        item_text = f"{payload.get('item_name') or ''}（{row.get('item_code', '')}）"
        horizontal.append({"keyname": "项目", "value": item_text})
        stay_masked = mask_stay_no(row.get("stay_no"))
        detail_lines.append(
            f"{stay_masked} · 计费 {payload.get('billed_days', '—')} 天 / "
            f"可计 {payload.get('billable_days', '—')} 天 / 差 {payload.get('diff_days', '—')} 天"
        )
        if row.get("verdict"):
            horizontal.append({"keyname": "判定", "value": str(row["verdict"])})
    if result.get("state_before") or result.get("state_after"):
        horizontal.append({
            "keyname": "状态",
            "value": f"{result.get('state_before') or '—'} → {result.get('state_after') or '—'}",
        })
    if result.get("ticket_no"):
        horizontal.append({"keyname": "回执号", "value": str(result["ticket_no"])})
    if result.get("operator"):
        horizontal.append({
            "keyname": "操作人",
            "value": f"{result['operator']} · {result.get('timestamp') or ''}",
        })
    if outcome == OUTCOME_BLOCKED:
        detail_lines.append("下一步：按提示调整后重试；或在群里回复指令 / 用 CLI 确认（同一状态机）")
    if outcome == OUTCOME_WRITEBACK_FAILED:
        detail_lines.append("下一步：核对 HIS 接口后重新确认；状态未推进，重试不会产生第二张单")
    card: dict[str, Any] = {
        "card_type": "text_notice",
        "main_title": {
            "title": headline,
            "desc": f"住院按日计费核查 · 批次 {batch_id}",
        },
        "sub_title_text": "\n".join(line for line in detail_lines if line),
    }
    if horizontal:
        card["horizontal_content_list"] = horizontal
    return card


def _default_card_updater(
    response_code: str,
    card: Mapping[str, Any],
    userids: list[str],
    agent_id: Any,
) -> dict[str, Any]:
    credentials = resolve_app_credentials()
    return update_template_card(
        credentials,
        response_code,
        card,
        userids=userids,
        agent_id=agent_id if agent_id else credentials.agent_id,
    )


def _empty_result_template(event: WeComCardEvent | None, timestamp: str) -> dict[str, Any]:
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
        "response": None,
        "replayed": False,
        "event_replayed": False,
        "event_id": event.dedup_id if event is not None else None,
        "timestamp": timestamp,
    }


class WeComCardCallbackHandler:
    """企业微信模板卡片回调处理器：``EventKey+TaskId`` 去重 → 共用状态机 → response_code 更新卡片。"""

    def __init__(
        self,
        conn: Any,
        *,
        deduper: EventDeduper | None = None,
        outbound: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
        operator_resolver: Callable[[WeComCardEvent], str | None] | None = None,
        card_updater: Callable[[str, Mapping[str, Any], list[str], Any], Any] | None = None,
        limiter: ResponseCodeLimiter | None = None,
        now: Callable[[], str] | None = None,
    ) -> None:
        self.conn = conn
        self._deduper = deduper or EventDeduper(conn, namespace=DEDUP_NAMESPACE)
        self._operator_resolver = operator_resolver or (lambda event: event.from_user)
        self._card_updater = card_updater
        self._limiter = limiter if limiter is not None else ResponseCodeLimiter()
        self._now = now or store.utc_now
        self._executor = CardActionExecutor(conn, outbound=outbound, now=self._now)

    def handle(self, payload: Any) -> dict[str, Any]:
        try:
            event = parse_template_card_event(payload)
        except WeComEventError as exc:
            result = _empty_result_template(None, self._now())
            result.update({"message": str(exc), "error_code": exc.code})
            result["response"] = {"errcode": 0, "errmsg": "ignored"}
            return result

        if event.event_type != EVENT_TEMPLATE_CARD:
            result = _empty_result_template(event, self._now())
            result.update({
                "outcome": OUTCOME_IGNORED_EVENT,
                "message": f"不支持的事件类型 {event.event_type!r}：只处理 {EVENT_TEMPLATE_CARD}",
                "error_code": "UNSUPPORTED_EVENT_TYPE",
            })
            result["response"] = {"errcode": 0, "errmsg": "ignored"}
            return result

        result, replayed = self._deduper.run_once(event.dedup_id, lambda: self._process_event(event))
        if replayed:
            result = dict(result)
            result["replayed"] = True
            result["event_replayed"] = True
        return result

    def _process_event(self, event: WeComCardEvent) -> dict[str, Any]:
        timestamp = self._now()
        result = _empty_result_template(event, timestamp)

        try:
            action = parse_button_key(event.event_key)
        except WeComEventError as exc:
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
                "message": "回调缺少操作人身份（FromUserName），无法留痕，未执行",
                "error_code": "MISSING_OPERATOR",
            })
            return self._finalize(event, result, timestamp)

        fields = self._executor.execute(
            action=action.action,
            batch_id=action.audit_batch,
            stay_no=action.stay_no,
            item_code=action.item_code,
            operator=operator,
            timestamp=timestamp,
            reject_reason="卡片退回",
        )
        result.update(fields)
        return self._finalize(event, result, timestamp)

    def _finalize(self, event: WeComCardEvent, result: dict[str, Any], timestamp: str) -> dict[str, Any]:
        result["timestamp"] = timestamp
        row = None
        if result.get("batch_id") and result.get("stay_no") and result.get("item_code"):
            row = store.get_verdict(self.conn, result["batch_id"], result["stay_no"], result["item_code"])
        card = build_wecom_result_card(result, row)
        result["card"] = card
        updated, update_error = self._push_card(event, card)
        result["card_updated"] = updated
        result["card_update_error"] = update_error
        result["response"] = {"errcode": 0, "errmsg": "ok"}
        return result

    def _push_card(self, event: WeComCardEvent, card: Mapping[str, Any]) -> tuple[bool, str | None]:
        if not event.response_code:
            return False, "MISSING_RESPONSE_CODE"
        try:
            self._limiter.consume(event.response_code)
        except WeComResponseCodeError as exc:
            return False, f"{exc.code}: {exc}"
        updater = self._card_updater or _default_card_updater
        userids = [event.from_user] if event.from_user else []
        try:
            updater(event.response_code, card, userids, event.agent_id)
        except WeComError as exc:
            return False, f"{exc.code}: {exc}"
        except Exception as exc:  # noqa: BLE001 - 回写失败不覆盖已落库的业务结果
            return False, f"{type(exc).__name__}: {exc}"
        return True, None


__all__ = [
    "CARD_TOKEN_ENV",
    "CARD_TYPES",
    "CORP_ID_ENV",
    "DEFAULT_BASE_URL",
    "DEDUP_NAMESPACE",
    "EVENT_TEMPLATE_CARD",
    "GET_TOKEN_PATH",
    "MESSAGE_SEND_PATH",
    "RESPONSE_CODE_MAX_USES",
    "RESPONSE_CODE_TTL_SECONDS",
    "SECRET_ENV",
    "UPDATE_TEMPLATE_CARD_PATH",
    "WeComAPIError",
    "WeComCardCallbackHandler",
    "WeComCardEvent",
    "WeComConfigError",
    "WeComCredentials",
    "WeComError",
    "WeComEventError",
    "WeComResponseCodeError",
    "ResponseCodeLimiter",
    "build_button_key",
    "build_wecom_result_card",
    "bind_template_card",
    "fetch_access_token",
    "parse_button_key",
    "parse_template_card_event",
    "resolve_access_token",
    "resolve_app_credentials",
    "send_template_card",
    "update_template_card",
]
