"""企业微信群机器人 webhook：单向推送通道（只能发、不能收）。

官方群机器人 webhook 只支持发送（text / markdown / news / 模板卡片），模板卡片按钮只有
跳转 URL、没有点击回调 —— 因此本模块只承载**告警与日报**，不提供按钮、回调解析、确认
或退回入口，也不导入状态机 / 写回模块。确认动作只走飞书交互卡片、企业微信自建应用
模板卡片、群内回复指令或 CLI（共用同一状态机）。

凭据只从环境变量读：``CF_WECOM_WEBHOOK_URL``（含 key，日志与错误信息中一律脱敏）。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable, Mapping
from urllib.parse import parse_qs, urlsplit

WEBHOOK_URL_ENV = "CF_WECOM_WEBHOOK_URL"
DEFAULT_TIMEOUT_S = 5.0
WEBHOOK_PATH = "/cgi-bin/webhook/send"

#: 该类对外只暴露推送方法（自检用：不注册任何确认入口）
PUSH_METHODS: tuple[str, ...] = ("send_text", "send_markdown", "send_alert", "send_daily_report")


class WeComWebhookError(RuntimeError):
    """群机器人 webhook 错误（消息中不出现完整 webhook key）。"""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        errcode: Any = None,
        status: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.errcode = errcode
        self.status = status

    def to_dict(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "errcode": self.errcode, "status": self.status}


def mask_webhook_url(url: str) -> str:
    """脱敏 webhook URL：key 参数值替换为 ***，避免泄露到日志或异常里。"""
    text = str(url or "")
    if "key=" not in text:
        return text
    head, _, tail = text.partition("key=")
    key_value, sep, rest = tail.partition("&")
    return f"{head}key=***{sep}{rest}"


def _validate_webhook_url(url: Any) -> str:
    if not isinstance(url, str) or not url.strip():
        raise WeComWebhookError("INVALID_WEBHOOK_URL", "企业微信群机器人 webhook URL 不能为空")
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise WeComWebhookError(
            "INVALID_WEBHOOK_URL", f"webhook URL 不是合法的 http(s) 地址：{mask_webhook_url(cleaned)}"
        )
    if WEBHOOK_PATH not in parts.path:
        raise WeComWebhookError(
            "INVALID_WEBHOOK_URL",
            f"webhook URL 路径应包含 {WEBHOOK_PATH}：{mask_webhook_url(cleaned)}",
        )
    keys = parse_qs(parts.query).get("key") or []
    if not keys or not keys[0].strip():
        raise WeComWebhookError(
            "INVALID_WEBHOOK_URL", f"webhook URL 缺少 key 参数：{mask_webhook_url(cleaned)}"
        )
    return cleaned


def resolve_webhook_url(env: Mapping[str, str] | None = None) -> str:
    """从环境变量读取并校验 webhook URL；缺失抛 ``MISSING_CREDENTIAL``。"""
    source = os.environ if env is None else env
    raw = source.get(WEBHOOK_URL_ENV)
    if raw is None or not str(raw).strip():
        raise WeComWebhookError(
            "MISSING_CREDENTIAL",
            f"缺少企业微信群机器人 webhook 环境变量：{WEBHOOK_URL_ENV}",
        )
    return _validate_webhook_url(str(raw).strip())


def _default_http(url: str, body: Mapping[str, Any], timeout: float) -> tuple[int, str]:
    try:
        import httpx

        resp = httpx.post(url, json=dict(body), timeout=timeout)
    except ImportError as exc:
        raise WeComWebhookError("DRIVER_MISSING", "群机器人 webhook 推送需要 httpx：python -m pip install httpx") from exc
    except Exception as exc:  # noqa: BLE001
        code = "TIMEOUT" if "Timeout" in type(exc).__name__ else "CONNECT_FAILED"
        raise WeComWebhookError(
            code, f"群机器人 webhook 请求失败：{type(exc).__name__}（{mask_webhook_url(url)}）"
        ) from exc
    return int(resp.status_code), resp.text


def format_daily_report(summary: Mapping[str, Any]) -> str:
    """把运行摘要（T38 ``summarize_conclusion`` 结构）排成日报 markdown。"""
    batch_id = summary.get("batch_id") or "未指定批次"
    stay_count = summary.get("stay_count", 0)
    verdict_count = summary.get("verdict_count", 0)
    distribution = summary.get("verdict_distribution") or {}
    violation = distribution.get("违规", 0)
    compliant = distribution.get("合规", 0)
    undetermined = distribution.get("不可判定", 0)
    writeback_count = summary.get("writeback_count", 0)
    tickets_created = summary.get("tickets_created", 0)
    try:
        elapsed = float(summary.get("elapsed_sec") or 0.0)
    except (TypeError, ValueError):
        elapsed = 0.0
    return "\n".join(
        [
            f"**住院按日计费核查日报 · 批次 {batch_id}**",
            f"- 住院 {stay_count} 笔 / 结论 {verdict_count} 条",
            f"- 违规 {violation} · 合规 {compliant} · 不可判定 {undetermined}",
            f"- 已写回 {writeback_count} 笔 / 回执 {tickets_created} 张",
            f"- 耗时 {elapsed:.2f}s",
            "> 本通道仅推送告警与日报，不承载确认；确认请在交互卡片或群内回复指令中完成",
        ]
    )


class WeComWebhookClient:
    """群机器人单向推送客户端：只有推送方法，没有任何确认入口。"""

    def __init__(
        self,
        url: str | None = None,
        *,
        http: Callable[[str, Mapping[str, Any], float], tuple[int, Any]] | None = None,
        timeout: float = DEFAULT_TIMEOUT_S,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self._url = _validate_webhook_url(url) if url is not None else resolve_webhook_url(env)
        self._http = http
        self._timeout = timeout

    def _post(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        caller = self._http or _default_http
        try:
            status, text = caller(self._url, payload, self._timeout)
        except WeComWebhookError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise WeComWebhookError(
                "CONNECT_FAILED",
                f"群机器人 webhook 请求失败：{type(exc).__name__}（{mask_webhook_url(self._url)}）",
            ) from exc
        if isinstance(text, Mapping):
            body = dict(text)
        else:
            raw = bytes(text).decode("utf-8", errors="replace") if isinstance(text, (bytes, bytearray)) else str(text or "")
            try:
                parsed = json.loads(raw) if raw else {}
            except ValueError:
                parsed = {"raw": raw}
            body = dict(parsed) if isinstance(parsed, Mapping) else {"raw": parsed}
        errcode = body.get("errcode")
        if int(status) >= 400 or errcode not in (0, None):
            raise WeComWebhookError(
                "WECOM_WEBHOOK_ERROR",
                f"群机器人 webhook 返回错误：http={status} errcode={errcode} "
                f"errmsg={body.get('errmsg') or body.get('raw') or ''}（{mask_webhook_url(self._url)}）",
                errcode=errcode,
                status=int(status),
            )
        return {"ok": True, "errcode": 0, "msgtype": payload["msgtype"]}

    # -- 仅推送：告警 / 日报 / 纯文本 / markdown --------------------------------

    def send_text(self, content: str) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise WeComWebhookError("INVALID_ARGUMENT", "推送文本不能为空")
        return self._post({"msgtype": "text", "text": {"content": content.strip()}})

    def send_markdown(self, content: str) -> dict[str, Any]:
        if not isinstance(content, str) or not content.strip():
            raise WeComWebhookError("INVALID_ARGUMENT", "推送 markdown 不能为空")
        return self._post({"msgtype": "markdown", "markdown": {"content": content.strip()}})

    def send_alert(self, title: str, detail: str = "") -> dict[str, Any]:
        if not isinstance(title, str) or not title.strip():
            raise WeComWebhookError("INVALID_ARGUMENT", "告警标题不能为空")
        content = f"【住院按日计费核查告警】{title.strip()}"
        if detail:
            content += f"\n{detail}"
        return self.send_text(content)

    def send_daily_report(self, summary: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(summary, Mapping):
            raise WeComWebhookError("INVALID_ARGUMENT", "日报摘要必须是映射")
        return self.send_markdown(format_daily_report(summary))


__all__ = [
    "PUSH_METHODS",
    "WEBHOOK_PATH",
    "WEBHOOK_URL_ENV",
    "WeComWebhookClient",
    "WeComWebhookError",
    "format_daily_report",
    "mask_webhook_url",
    "resolve_webhook_url",
]
