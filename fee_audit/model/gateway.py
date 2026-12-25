"""单一可替换 ModelGateway：OpenAI-compatible 协议（httpx），业务层零厂商 SDK 依赖。

两次调用（口径语义归并 / 病区一句话说明）都只做**建议与附属字段**：
  · 不修改目录、不自动切口径版本；
  · 不参与数值比较 / 定性 / 状态推进 / 写回；
  · 结构化输出校验失败或模型不可达 → 记 MODEL_OUTPUT_INVALID（或对应错误码），
    确定性降级为 ``explanation_state = unavailable``，判定结论照常产出。

配置全从环境变量读：CF_MODEL_BASE_URL / CF_MODEL_API_KEY / CF_MODEL_NAME / CF_MODEL_TIMEOUT_S。
重试语义：超时与 5xx 指数退避、总尝试 ≤2 次；4xx 与鉴权失败不重试。
审计元数据只落 model / host / prompt_hash / latency_ms / tokens / outcome（+kind/attempts/error_code），
绝不落 API key。
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

from ..state import store
from .prompts import (
    KIND_CALIBER_MERGE,
    KIND_EXPLANATION,
    PromptSchemaError,
    build_caliber_messages,
    build_explanation_messages,
    prompt_hash,
    validate_caliber_response,
    validate_explanation_response,
)

BASE_URL_ENV = "CF_MODEL_BASE_URL"
API_KEY_ENV = "CF_MODEL_API_KEY"
MODEL_NAME_ENV = "CF_MODEL_NAME"
TIMEOUT_ENV = "CF_MODEL_TIMEOUT_S"

CHAT_COMPLETIONS_PATH = "/chat/completions"
DEFAULT_TIMEOUT_S = 20.0
MAX_ATTEMPTS = 2
DEFAULT_BACKOFF = 0.1

#: 传输函数签名：(url, headers, body, timeout) -> (status_code, body_text)
Transport = Callable[[str, dict[str, str], dict[str, Any], float], tuple[int, str]]


class ModelGatewayError(RuntimeError):
    """模型网关调用失败（凭据缺失 / 超时 / 5xx / 4xx / 坏响应）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status: int | None = None,
        attempts: int = 0,
        retryable: bool = False,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status = status
        self.attempts = attempts
        self.retryable = retryable

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "message": str(self),
            "status": self.status,
            "attempts": self.attempts,
            "retryable": self.retryable,
        }


@dataclass(frozen=True)
class ModelConfig:
    """模型网关配置（凭据只在环境变量/构造参数里，不写进日志与审计）。"""

    base_url: str
    api_key: str
    model: str
    timeout_s: float = DEFAULT_TIMEOUT_S

    @property
    def host(self) -> str:
        parsed = urlparse(self.base_url)
        return parsed.netloc or self.base_url

    @property
    def endpoint(self) -> str:
        return self.base_url.rstrip("/") + CHAT_COMPLETIONS_PATH

    def __repr__(self) -> str:  # 避免 repr 泄露 key
        return f"ModelConfig(base_url={self.base_url!r}, model={self.model!r}, timeout_s={self.timeout_s!r})"


def load_model_config(env: Mapping[str, str] | None = None) -> ModelConfig:
    """从环境变量读取模型网关配置；缺任一凭据位抛 MISSING_CREDENTIAL。"""
    source = os.environ if env is None else env
    base_url = str(source.get(BASE_URL_ENV) or "").strip()
    api_key = str(source.get(API_KEY_ENV) or "").strip()
    model = str(source.get(MODEL_NAME_ENV) or "").strip()
    missing = []
    if not base_url:
        missing.append(BASE_URL_ENV)
    if not api_key:
        missing.append(API_KEY_ENV)
    if not model:
        missing.append(MODEL_NAME_ENV)
    if missing:
        raise ModelGatewayError(
            "MISSING_CREDENTIAL", f"缺少环境变量 {', '.join(missing)}（模型网关配置）"
        )
    timeout_raw = str(source.get(TIMEOUT_ENV) or "").strip()
    try:
        timeout = float(timeout_raw) if timeout_raw else DEFAULT_TIMEOUT_S
        if timeout <= 0:
            timeout = DEFAULT_TIMEOUT_S
    except ValueError:
        timeout = DEFAULT_TIMEOUT_S
    return ModelConfig(base_url=base_url, api_key=api_key, model=model, timeout_s=timeout)


def _extract_envelope(body_text: str) -> tuple[str, int]:
    """解析 OpenAI-compatible chat completion 响应：返回 (assistant content, total tokens)。"""
    try:
        envelope = json.loads(body_text) if body_text else {}
    except (TypeError, ValueError) as exc:
        raise ModelGatewayError("MODEL_BAD_RESPONSE", f"模型响应不是合法 JSON：{exc}") from exc
    if not isinstance(envelope, dict):
        raise ModelGatewayError("MODEL_BAD_RESPONSE", "模型响应必须是 JSON 对象")
    choices = envelope.get("choices")
    if not isinstance(choices, list) or not choices:
        raise ModelGatewayError("MODEL_BAD_RESPONSE", "模型响应缺少 choices")
    first = choices[0]
    message = first.get("message") if isinstance(first, dict) else None
    content = message.get("content") if isinstance(message, dict) else None
    if not isinstance(content, str) or not content.strip():
        raise ModelGatewayError("MODEL_BAD_RESPONSE", "模型响应 choices[0].message.content 为空或非文本")
    usage = envelope.get("usage") if isinstance(envelope.get("usage"), dict) else {}
    total = usage.get("total_tokens")
    if isinstance(total, int) and not isinstance(total, bool):
        tokens = total
    else:
        prompt_tokens = usage.get("prompt_tokens") if isinstance(usage.get("prompt_tokens"), int) else 0
        completion_tokens = usage.get("completion_tokens") if isinstance(usage.get("completion_tokens"), int) else 0
        tokens = int(prompt_tokens) + int(completion_tokens)
    return content, tokens


def _parse_content(content_text: str) -> Any:
    try:
        return json.loads(content_text)
    except ValueError as exc:
        raise PromptSchemaError(f"模型 content 不是合法 JSON：{exc}") from exc


def _is_timeout(exc: BaseException) -> bool:
    return isinstance(exc, TimeoutError) or "timeout" in type(exc).__name__.lower()


def _httpx_post(
    url: str, headers: dict[str, str], body: dict[str, Any], timeout: float
) -> tuple[int, str]:
    """正式传输实现：httpx POST /chat/completions；异常归一为 TimeoutError / ConnectionError。"""
    import httpx

    try:
        response = httpx.post(url, headers=headers, json=body, timeout=timeout)
        return response.status_code, response.text
    except httpx.TimeoutException as exc:
        raise TimeoutError(str(exc)) from exc
    except httpx.HTTPError as exc:
        raise ConnectionError(str(exc)) from exc


class ModelGateway:
    """OpenAI-compatible 单一网关；可替换传输（测试替身）而业务层无感。"""

    def __init__(
        self,
        config: ModelConfig | None = None,
        *,
        transport: Transport | None = None,
        sleep: Callable[[float], Any] = time.sleep,
        audit_conn: Any | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        backoff: float = DEFAULT_BACKOFF,
    ) -> None:
        self.config = config
        self.transport = transport
        self.sleep = sleep
        self.audit_conn = audit_conn
        self.max_attempts = max(1, min(int(max_attempts), MAX_ATTEMPTS))
        self.backoff = float(backoff)

    def _resolve_config(self) -> ModelConfig:
        if self.config is not None:
            return self.config
        return load_model_config()

    def _metadata(
        self,
        config: ModelConfig | None,
        *,
        kind: str,
        messages: list[dict[str, Any]],
        latency_ms: float,
        tokens: int,
        outcome: str,
        attempts: int,
        error_code: str | None = None,
    ) -> dict[str, Any]:
        meta: dict[str, Any] = {
            "model": config.model if config is not None else "",
            "host": config.host if config is not None else "",
            "prompt_hash": prompt_hash(messages),
            "latency_ms": round(float(latency_ms), 3),
            "tokens": int(tokens or 0),
            "outcome": outcome,
            "kind": kind,
            "attempts": int(attempts),
        }
        if error_code:
            meta["error_code"] = error_code
        return meta

    def _audit(
        self,
        meta: dict[str, Any],
        *,
        kind: str,
        batch_id: str | None,
        operator: str,
    ) -> None:
        if self.audit_conn is None:
            return
        store.write_audit(
            self.audit_conn,
            operator=operator,
            action="model_call",
            batch_id=batch_id,
            target=f"model:{kind}",
            detail=meta,
        )

    def _chat(self, config: ModelConfig, messages: list[dict[str, str]], *, kind: str) -> dict[str, Any]:
        url = config.endpoint
        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
        }
        body = {
            "model": config.model,
            "messages": messages,
            "temperature": 0,
            "response_format": {"type": "json_object"},
        }
        send = self.transport or _httpx_post
        attempts = 0
        while attempts < self.max_attempts:
            attempts += 1
            try:
                status, text = send(url, headers, body, config.timeout_s)
                status = int(status)
            except Exception as exc:  # 超时 / 连接失败：指数退避重试
                is_timeout = _is_timeout(exc)
                code = "MODEL_TIMEOUT" if is_timeout else "MODEL_UNAVAILABLE"
                if attempts >= self.max_attempts:
                    raise ModelGatewayError(
                        code,
                        f"模型网关{'超时' if is_timeout else '不可达'}：{exc}（已尝试 {attempts} 次）",
                        attempts=attempts, retryable=True,
                    ) from exc
                self.sleep(self.backoff * (2 ** (attempts - 1)))
                continue
            if status in (401, 403):
                raise ModelGatewayError(
                    "MODEL_AUTH_FAILED",
                    f"模型网关鉴权失败 HTTP {status}（不重试）：{text[:200]}",
                    status=status, attempts=attempts, retryable=False,
                )
            if 400 <= status < 500:
                raise ModelGatewayError(
                    "MODEL_REQUEST_REJECTED",
                    f"模型网关请求被拒 HTTP {status}（4xx 不重试）：{text[:200]}",
                    status=status, attempts=attempts, retryable=False,
                )
            if 500 <= status < 600:
                if attempts >= self.max_attempts:
                    raise ModelGatewayError(
                        "MODEL_SERVER_ERROR",
                        f"模型网关服务端错误 HTTP {status}（已尝试 {attempts} 次）：{text[:200]}",
                        status=status, attempts=attempts, retryable=True,
                    )
                self.sleep(self.backoff * (2 ** (attempts - 1)))
                continue
            if not (200 <= status < 300):
                raise ModelGatewayError(
                    "MODEL_BAD_RESPONSE",
                    f"模型网关返回非预期状态码 HTTP {status}：{text[:200]}",
                    status=status, attempts=attempts, retryable=False,
                )
            content_text, tokens = _extract_envelope(text)
            return {
                "content_text": content_text,
                "tokens": tokens,
                "status": status,
                "attempts": attempts,
                "kind": kind,
            }
        raise ModelGatewayError(
            "MODEL_UNAVAILABLE", f"模型网关重试 {attempts} 次仍失败", attempts=attempts
        )

    def suggest_caliber(
        self,
        free_text: str,
        *,
        catalog: Any | None = None,
        catalog_caliber: Mapping[str, Any] | None = None,
        batch_id: str | None = None,
        operator: str = "SYSTEM",
    ) -> dict[str, Any]:
        """口径语义归并：自由文本 → 目录枚举建议（只建议，不自动改目录）。"""
        started = time.perf_counter()
        current = catalog_caliber
        if current is None and catalog is not None and hasattr(catalog, "caliber"):
            current = catalog.caliber.to_dict()
        messages = build_caliber_messages(free_text, catalog_caliber=current)
        config: ModelConfig | None = None
        tokens = 0
        attempts = 0
        try:
            config = self._resolve_config()
            chat = self._chat(config, messages, kind=KIND_CALIBER_MERGE)
            attempts, tokens = chat["attempts"], chat["tokens"]
            parsed = _parse_content(chat["content_text"])
            validated = validate_caliber_response(parsed)
        except PromptSchemaError as exc:
            meta = self._metadata(
                config, kind=KIND_CALIBER_MERGE, messages=messages,
                latency_ms=(time.perf_counter() - started) * 1000.0, tokens=tokens,
                outcome="invalid", attempts=attempts, error_code="MODEL_OUTPUT_INVALID",
            )
            self._audit(meta, kind=KIND_CALIBER_MERGE, batch_id=batch_id, operator=operator)
            return {
                "ok": False, "suggested_param": None, "confidence": None, "reason": None,
                "auto_applied": False, "outcome": "invalid", "error_code": "MODEL_OUTPUT_INVALID",
                "message": str(exc), "meta": meta,
            }
        except ModelGatewayError as exc:
            meta = self._metadata(
                config, kind=KIND_CALIBER_MERGE, messages=messages,
                latency_ms=(time.perf_counter() - started) * 1000.0, tokens=tokens,
                outcome="unavailable", attempts=exc.attempts or attempts, error_code=exc.code,
            )
            self._audit(meta, kind=KIND_CALIBER_MERGE, batch_id=batch_id, operator=operator)
            return {
                "ok": False, "suggested_param": None, "confidence": None, "reason": None,
                "auto_applied": False, "outcome": "unavailable", "error_code": exc.code,
                "message": str(exc), "meta": meta,
            }
        meta = self._metadata(
            config, kind=KIND_CALIBER_MERGE, messages=messages,
            latency_ms=(time.perf_counter() - started) * 1000.0, tokens=tokens,
            outcome="ok", attempts=attempts,
        )
        self._audit(meta, kind=KIND_CALIBER_MERGE, batch_id=batch_id, operator=operator)
        return {
            "ok": True,
            "suggested_param": validated["suggested_param"],
            "confidence": validated["confidence"],
            "reason": validated["reason"],
            "auto_applied": False,
            "outcome": "ok",
            "error_code": None,
            "meta": meta,
        }

    def explain(
        self,
        verdict: Mapping[str, Any],
        *,
        batch_id: str | None = None,
        operator: str = "SYSTEM",
    ) -> dict[str, Any]:
        """病区一句话说明（附属字段）；失败/非法结构化输出降级 explanation_state=unavailable。"""
        started = time.perf_counter()
        messages = build_explanation_messages(verdict)
        config: ModelConfig | None = None
        tokens = 0
        attempts = 0
        try:
            config = self._resolve_config()
            chat = self._chat(config, messages, kind=KIND_EXPLANATION)
            attempts, tokens = chat["attempts"], chat["tokens"]
            parsed = _parse_content(chat["content_text"])
            validated = validate_explanation_response(parsed)
        except PromptSchemaError as exc:
            meta = self._metadata(
                config, kind=KIND_EXPLANATION, messages=messages,
                latency_ms=(time.perf_counter() - started) * 1000.0, tokens=tokens,
                outcome="invalid", attempts=attempts, error_code="MODEL_OUTPUT_INVALID",
            )
            self._audit(meta, kind=KIND_EXPLANATION, batch_id=batch_id, operator=operator)
            return {
                "ok": False, "explanation_state": "unavailable", "explanation": None,
                "outcome": "invalid", "error_code": "MODEL_OUTPUT_INVALID",
                "message": str(exc), "meta": meta,
            }
        except ModelGatewayError as exc:
            meta = self._metadata(
                config, kind=KIND_EXPLANATION, messages=messages,
                latency_ms=(time.perf_counter() - started) * 1000.0, tokens=tokens,
                outcome="unavailable", attempts=exc.attempts or attempts, error_code=exc.code,
            )
            self._audit(meta, kind=KIND_EXPLANATION, batch_id=batch_id, operator=operator)
            return {
                "ok": False, "explanation_state": "unavailable", "explanation": None,
                "outcome": "unavailable", "error_code": exc.code, "message": str(exc),
                "meta": meta,
            }
        meta = self._metadata(
            config, kind=KIND_EXPLANATION, messages=messages,
            latency_ms=(time.perf_counter() - started) * 1000.0, tokens=tokens,
            outcome="ok", attempts=attempts,
        )
        self._audit(meta, kind=KIND_EXPLANATION, batch_id=batch_id, operator=operator)
        return {
            "ok": True,
            "explanation_state": "ok",
            "explanation": validated["explanation"],
            "outcome": "ok",
            "error_code": None,
            "meta": meta,
        }


def apply_model_explanation(
    conn: Any,
    *,
    batch_id: str,
    stay_no: str,
    item_code: str,
    result: Mapping[str, Any],
) -> dict[str, Any] | None:
    """把 explain() 结果挂到状态库附属字段：只改 payload，不推进任何状态。"""
    state = str(result.get("explanation_state") or "unavailable")
    text = result.get("explanation") if state == "ok" else None
    return store.attach_explanation(
        conn, batch_id, stay_no, item_code, text, explanation_state=state
    )
