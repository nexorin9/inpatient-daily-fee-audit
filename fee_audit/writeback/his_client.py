"""HIS 写回客户端：唯一业务状态变更出口。

``POST {CF_HIS_BASE_URL}/api/v1/inpatient/fee-audit/tickets``

  · 凭据：``CF_HIS_BASE_URL`` / ``CF_HIS_TOKEN``（Bearer，只从环境变量读，无字面量）；
  · 幂等：请求头 ``Idempotency-Key: {stay_no}+{item_code}+{audit_batch}``；
  · 字段：严格照 spec.md §2.3（``BODY_FIELDS`` 固定顺序，多一个少一个都拒发）；
  · 重试：4xx 不重试（调用 1 次）；5xx 与超时/连接失败指数退避重试，总尝试次数 ≤3；
  · 响应：2xx 必须带回执号，否则按坏响应报错（不虚构回执号）。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping

from .idempotency import idempotency_key

TICKETS_PATH = "/api/v1/inpatient/fee-audit/tickets"
BASE_URL_ENV = "CF_HIS_BASE_URL"
TOKEN_ENV = "CF_HIS_TOKEN"

#: spec.md §2.3 规定的请求体字段（顺序即报文顺序，多/少字段均拒发）
BODY_FIELDS = (
    "stay_no",
    "item_code",
    "audit_batch",
    "billed_days",
    "billable_days",
    "diff_days",
    "rule_id",
    "basis_ref",
    "row_ref",
    "catalog_version",
    "confirmed_by",
    "confirmed_at",
    "explanation",
)

#: 字段类型规范（schema 校验测试比对同一份定义）
PAYLOAD_SCHEMA: dict[str, str] = {
    "stay_no": "non_empty_str",
    "item_code": "non_empty_str",
    "audit_batch": "non_empty_str",
    "billed_days": "int_or_null",
    "billable_days": "int_or_null",
    "diff_days": "int_or_null",
    "rule_id": "non_empty_str",
    "basis_ref": "non_empty_str",
    "row_ref": "non_empty_str_list",
    "catalog_version": "non_empty_str",
    "confirmed_by": "non_empty_str",
    "confirmed_at": "non_empty_str",
    "explanation": "str_or_null",
}

DEFAULT_TIMEOUT = 5.0
DEFAULT_MAX_ATTEMPTS = 3
MAX_ATTEMPTS = 3
DEFAULT_BACKOFF = 0.1

TICKET_NO_FIELDS = ("ticket_no", "receipt_no", "ticket_id")

#: 4xx（报文/权限/冲突）不重试
NON_RETRYABLE_STATUS_RANGE = range(400, 500)
RETRYABLE_STATUS_RANGE = range(500, 600)

#: 传输函数签名：(url, headers, payload, timeout) -> (status_code, body_text)
Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]


class WritebackError(RuntimeError):
    """写回失败（带稳定错误码、HTTP 状态与尝试次数）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        status_code: int | None = None,
        body: str | None = None,
        attempts: int = 0,
        retryable: bool = False,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status if status is not None else status_code
        self.body = body
        self.attempts = attempts
        self.retryable = retryable
        self.details = dict(details or {})

    @property
    def status_code(self) -> int | None:
        return self.status

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "status": self.status,
            "body": self.body,
            "attempts": self.attempts,
            "retryable": self.retryable,
            "details": dict(self.details),
        }


@dataclass
class WritebackResponse:
    """一次成功写回的结果（回执号 + 尝试次数 + 实际响应）。"""

    ok: bool
    ticket_no: str
    status_code: int
    attempts: int
    idempotency_key: str
    url: str
    response: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "ticket_no": self.ticket_no,
            "status_code": self.status_code,
            "http_status": self.status_code,
            "attempts": self.attempts,
            "idempotency_key": self.idempotency_key,
            "url": self.url,
            "response": dict(self.response),
        }


def resolve_credentials(base_url: str | None = None, token: str | None = None) -> tuple[str, str]:
    """读凭据：显式参数（测试/内嵌场景）优先，否则只读环境变量；缺任一明确报错。"""
    url = (base_url if base_url is not None else os.environ.get(BASE_URL_ENV, "")).strip()
    tok = (token if token is not None else os.environ.get(TOKEN_ENV, "")).strip()
    if not url:
        raise WritebackError("MISSING_CREDENTIAL", f"缺少环境变量 {BASE_URL_ENV}（HIS 写回接口基址）")
    if not tok:
        raise WritebackError("MISSING_CREDENTIAL", f"缺少环境变量 {TOKEN_ENV}（HIS 写回 Bearer 令牌）")
    return url.rstrip("/"), tok


def _non_empty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _valid_int_or_none(value: Any) -> bool:
    return value is None or (isinstance(value, int) and not isinstance(value, bool))


def _valid_row_ref(value: Any) -> bool:
    return (
        isinstance(value, (list, tuple))
        and bool(value)
        and all(isinstance(v, str) and bool(v.strip()) for v in value)
    )


def payload_schema_errors(payload: Mapping[str, Any]) -> list[str]:
    """按 ``PAYLOAD_SCHEMA`` 校验字段名（多/少）与类型，返回可读错误列表。"""
    errors: list[str] = []
    if not isinstance(payload, Mapping):
        return ["报文必须是 JSON 对象"]
    missing = [name for name in BODY_FIELDS if name not in payload]
    extra = [name for name in payload if name not in BODY_FIELDS]
    if missing:
        errors.append(f"缺少字段：{', '.join(missing)}")
    if extra:
        errors.append(f"多余字段：{', '.join(extra)}")
    for name in BODY_FIELDS:
        if name not in payload:
            continue
        value = payload[name]
        kind = PAYLOAD_SCHEMA[name]
        if kind == "non_empty_str":
            if not _non_empty_str(value):
                errors.append(f"{name} 必须是非空字符串")
        elif kind == "int_or_null":
            if not _valid_int_or_none(value):
                errors.append(f"{name} 必须是整数或 null")
        elif kind == "str_or_null":
            if value is not None and not isinstance(value, str):
                errors.append(f"{name} 必须是字符串或 null")
        elif kind == "non_empty_str_list":
            if not _valid_row_ref(value):
                errors.append(f"{name} 必须是非空字符串列表")
    return errors


def validate_payload(payload: Mapping[str, Any]) -> None:
    errors = payload_schema_errors(payload)
    if errors:
        raise WritebackError("INVALID_PAYLOAD", "写回报文不符合 spec.md §2.3：" + "；".join(errors))


def build_ticket_payload(
    verdict: Mapping[str, Any] | Any,
    *,
    audit_batch: str | None = None,
    confirmed_by: str | None = None,
    confirmed_at: str | None = None,
    explanation: str | None = None,
) -> dict[str, Any]:
    """按 spec.md §2.3 组装写回报文（缺字段 / 错类型立即报 INVALID_PAYLOAD）。"""
    record = verdict.to_dict() if hasattr(verdict, "to_dict") else dict(verdict)
    batch = audit_batch or record.get("audit_batch") or record.get("batch_id")
    confirmed = confirmed_by or record.get("confirmed_by")
    confirmed_time = confirmed_at or record.get("confirmed_at")
    explain = explanation if explanation is not None else record.get("explanation")
    payload: dict[str, Any] = {
        "stay_no": record.get("stay_no"),
        "item_code": record.get("item_code"),
        "audit_batch": batch,
        "billed_days": record.get("billed_days"),
        "billable_days": record.get("billable_days"),
        "diff_days": record.get("diff_days"),
        "rule_id": record.get("rule_id"),
        "basis_ref": record.get("basis_ref"),
        "row_ref": list(record.get("row_ref") or []) if isinstance(record.get("row_ref"), (list, tuple)) else record.get("row_ref"),
        "catalog_version": record.get("catalog_version"),
        "confirmed_by": confirmed,
        "confirmed_at": confirmed_time,
        "explanation": explain,
    }
    validate_payload(payload)
    return payload


def _extract_ticket_no(body_text: str) -> tuple[str | None, dict[str, Any]]:
    try:
        parsed = json.loads(body_text) if body_text else {}
    except (TypeError, ValueError):
        return None, {}
    if not isinstance(parsed, dict):
        return None, {}
    for name in TICKET_NO_FIELDS:
        value = parsed.get(name)
        if isinstance(value, str) and value.strip():
            return value.strip(), parsed
    nested = parsed.get("data")
    if isinstance(nested, dict):
        for name in TICKET_NO_FIELDS:
            value = nested.get(name)
            if isinstance(value, str) and value.strip():
                return value.strip(), parsed
    return None, parsed


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()


def _httpx_post(
    url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float
) -> tuple[int, str]:
    """正式传输实现：httpx POST JSON。传输层异常归一为 TimeoutError / ConnectionError。"""
    import httpx

    try:
        response = httpx.post(url, headers=headers, json=payload, timeout=timeout)
        return response.status_code, response.text
    except httpx.TimeoutException as exc:
        raise TimeoutError(str(exc)) from exc
    except httpx.HTTPError as exc:
        raise ConnectionError(str(exc)) from exc


def post_ticket(
    payload: Mapping[str, Any],
    *,
    base_url: str | None = None,
    token: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff: float = DEFAULT_BACKOFF,
    transport: Transport | None = None,
    sleep: Callable[[float], Any] = time.sleep,
) -> dict[str, Any]:
    """发送写回请求并按重试语义处理；成功返回含 ``ticket_no`` 的结果字典。"""
    validate_payload(payload)
    url_base, bearer = resolve_credentials(base_url, token)
    key = idempotency_key(str(payload["stay_no"]), str(payload["item_code"]), str(payload["audit_batch"]))
    url = f"{url_base}{TICKETS_PATH}"
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Idempotency-Key": key,
        "Content-Type": "application/json",
    }
    attempts_limit = max(1, min(int(max_attempts), MAX_ATTEMPTS))
    send = transport or _httpx_post
    attempts = 0
    last_error: Exception | None = None
    last_status: int | None = None
    last_body: str | None = None
    while attempts < attempts_limit:
        attempts += 1
        try:
            status, body = send(url, headers, dict(payload), timeout)
            last_status, last_body = int(status), body
        except Exception as exc:  # 超时 / 连接失败：退避重试
            last_error = exc
            if attempts >= attempts_limit:
                code = "WRITEBACK_TIMEOUT" if _is_timeout(exc) else "CONNECT_FAILED"
                raise WritebackError(
                    code, f"HIS 写回{'超时' if code == 'WRITEBACK_TIMEOUT' else '连接失败'}："
                    f"{exc}（已尝试 {attempts} 次）",
                    attempts=attempts, retryable=True, body=None,
                ) from exc
            sleep(backoff * (2 ** (attempts - 1)))
            continue

        if status in RETRYABLE_STATUS_RANGE:
            if attempts >= attempts_limit:
                raise WritebackError(
                    "WRITEBACK_SERVER_ERROR",
                    f"HIS 写回服务端错误 HTTP {status}（已尝试 {attempts} 次）：{body[:300]}",
                    status=status, body=body, attempts=attempts, retryable=True,
                )
            sleep(backoff * (2 ** (attempts - 1)))
            continue

        if status in NON_RETRYABLE_STATUS_RANGE:
            raise WritebackError(
                "WRITEBACK_REJECTED",
                f"HIS 写回被拒 HTTP {status}（4xx 不重试）：{body[:300]}",
                status=status, body=body, attempts=attempts, retryable=False,
            )

        if not (200 <= status < 300):
            raise WritebackError(
                "WRITEBACK_BAD_RESPONSE",
                f"HIS 写回返回非预期状态码 HTTP {status}：{body[:300]}",
                status=status, body=body, attempts=attempts, retryable=False,
            )

        ticket_no, parsed = _extract_ticket_no(body)
        if not ticket_no:
            raise WritebackError(
                "WRITEBACK_BAD_RESPONSE",
                f"HIS 写回成功响应缺少回执号（ticket_no）：{body[:300]}",
                status=status, body=body, attempts=attempts, retryable=False,
            )
        result = WritebackResponse(
            ok=True, ticket_no=ticket_no, status_code=status, attempts=attempts,
            idempotency_key=key, url=url, response=parsed,
        )
        return result.to_dict()

    # 理论上到不了这里（循环内必有 return 或 raise）
    raise WritebackError(
        "WRITEBACK_FAILED", f"HIS 写回失败：{last_error or last_status}",
        status=last_status, body=last_body, attempts=attempts, retryable=False,
    )


def send_ticket(
    verdict: Mapping[str, Any] | Any,
    *,
    audit_batch: str | None = None,
    confirmed_by: str | None = None,
    confirmed_at: str | None = None,
    explanation: str | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """组装并发送写回报文（一次调用完成 §2.3 规范 + 重试语义）。"""
    payload = build_ticket_payload(
        verdict, audit_batch=audit_batch, confirmed_by=confirmed_by,
        confirmed_at=confirmed_at, explanation=explanation,
    )
    return post_ticket(payload, **kwargs)
