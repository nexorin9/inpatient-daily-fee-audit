"""启动自检（doctor）：凭据位 / 视图连通性 / 长连接订阅状态 / 目录口径完整性。

只读自检：不发卡片、不写回 HIS、不改状态库、不触发写回。
每一项检查都给出稳定错误码（失败时），供信息科按码查《错误码表》处置；
**回调未订阅时必须明确报错**（EVENT_SUBSCRIPTION_MISSING / EVENT_SUBSCRIPTION_CONFLICT /
UNKNOWN_EVENT_SUBSCRIPTION / DRIVER_MISSING / MISSING_CREDENTIAL），绝不静默放行 ——
否则进程看起来在跑却永远收不到卡片按钮事件。
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from typing import Any

from .adapters import db_view
from .adapters.base import AdapterError
from .catalog.schema import Catalog, CatalogError, load_catalog
from .config import FEISHU_EVENTS_ENV, load_settings
from .im import feishu, wecom_app, wecom_webhook
from .writeback import his_client

#: doctor 检查项顺序（输出与测试均按此顺序）
CHECK_ORDER: tuple[str, ...] = (
    "catalog",
    "credentials.his_writeback",
    "credentials.feishu",
    "credentials.intake",
    "credentials.wecom",
    "views",
    "long_connection",
    "event_subscription",
)


def _check(
    name: str,
    ok: bool,
    code: str | None,
    message: str,
    **detail: Any,
) -> dict[str, Any]:
    check: dict[str, Any] = {"name": name, "ok": bool(ok), "code": code, "message": message}
    if detail:
        check["detail"] = detail
    return check


def _catalog_check(catalog_path: str | None, catalog: Catalog | None) -> tuple[dict[str, Any], Catalog | None]:
    try:
        loaded = catalog or load_catalog(catalog_path)
    except CatalogError as exc:
        return _check("catalog", False, "CATALOG_INVALID", str(exc)), None
    except (ValueError, OSError) as exc:  # 目录 JSON 损坏 / 不可读同样明确报错
        return _check("catalog", False, "CATALOG_INVALID", f"目录文件无法解析：{type(exc).__name__}: {exc}"), None
    missing = loaded.caliber.missing_keys()
    detail = {
        "catalog_version": loaded.catalog_version,
        "entries": len(loaded.entries),
        "daily_items": dict(loaded.daily_items),
        "missing_caliber": missing,
    }
    if missing:
        return (
            _check(
                "catalog",
                False,
                "CALIBER_INCOMPLETE",
                f"目录口径参数未配置：{', '.join(missing)}；依赖它们的判定一律拒判",
                **detail,
            ),
            loaded,
        )
    return (
        _check(
            "catalog",
            True,
            None,
            f"目录版本 {loaded.catalog_version} · 核查条目 {len(loaded.entries)} · 口径参数齐全",
            **detail,
        ),
        loaded,
    )


def _his_writeback_check(settings: Any) -> dict[str, Any]:
    missing = [
        name
        for name, value in (
            (his_client.BASE_URL_ENV, settings.his_base_url),
            (his_client.TOKEN_ENV, settings.his_token),
        )
        if not value
    ]
    if missing:
        return _check(
            "credentials.his_writeback",
            False,
            "MISSING_CREDENTIAL",
            f"缺少 HIS 写回凭据环境变量：{', '.join(missing)}（确认写回是唯一出站触发点）",
            missing=missing,
        )
    try:
        his_client.resolve_credentials(settings.his_base_url, settings.his_token)
    except Exception as exc:  # WritebackError / MISSING_CREDENTIAL
        return _check(
            "credentials.his_writeback",
            False,
            getattr(exc, "code", "MISSING_CREDENTIAL"),
            str(exc),
        )
    return _check(
        "credentials.his_writeback",
        True,
        None,
        f"HIS 写回凭据位齐全（{his_client.BASE_URL_ENV} / {his_client.TOKEN_ENV}）",
        base_url_configured=True,
    )


def _feishu_check(settings: Any, env: Mapping[str, str] | None) -> dict[str, Any]:
    try:
        feishu.resolve_credentials(dict(env) if env is not None else None)
    except feishu.FeishuConfigError as exc:
        details = getattr(exc, "details", None) or {}
        missing = list(details.get("missing") or [])
        return _check(
            "credentials.feishu",
            False,
            getattr(exc, "code", "MISSING_CREDENTIAL"),
            str(exc),
            **({"missing": missing} if missing else {}),
        )
    return _check(
        "credentials.feishu",
        True,
        None,
        "飞书长连接主通道凭据位齐全（APP_ID / APP_SECRET / BOT_TOKEN）",
    )


def _intake_check(settings: Any) -> dict[str, Any]:
    configured = [
        name
        for name, value in (
            ("CF_BILLING_DROP_DIR", settings.billing_drop_dir),
            ("CF_HIS_DSN", settings.his_dsn),
            ("CF_HIS_BASE_URL", settings.his_base_url),
        )
        if value
    ]
    if not configured:
        return _check(
            "credentials.intake",
            False,
            "MISSING_CREDENTIAL",
            "缺少取数来源配置：至少配置 CF_BILLING_DROP_DIR（文件投递）或 CF_HIS_DSN（只读视图）之一",
            missing=["CF_BILLING_DROP_DIR", "CF_HIS_DSN"],
        )
    return _check(
        "credentials.intake",
        True,
        None,
        f"取数来源已配置：{', '.join(configured)}",
        configured=configured,
    )


def _wecom_check(env: Mapping[str, str] | None) -> dict[str, Any]:
    source = dict(env) if env is not None else dict(os.environ)
    app_present = [
        name for name in wecom_app.REQUIRED_APP_CREDENTIAL_ENVS if str(source.get(name) or "").strip()
    ]
    webhook_present = bool(str(source.get(wecom_webhook.WEBHOOK_URL_ENV) or "").strip())
    if not app_present and not webhook_present:
        return _check(
            "credentials.wecom",
            True,
            None,
            "企业微信通道未配置（可选通道，不影响飞书主通道自检）",
            app_configured=False,
            webhook_configured=False,
        )
    if app_present:
        try:
            wecom_app.resolve_app_credentials(source)
        except wecom_app.WeComConfigError as exc:
            details = getattr(exc, "details", None) or {}
            missing = list(details.get("missing") or [])
            return _check(
                "credentials.wecom",
                False,
                getattr(exc, "code", "MISSING_CREDENTIAL"),
                str(exc),
                **({"missing": missing} if missing else {}),
            )
    parts = []
    if app_present:
        parts.append("自建应用凭据齐全")
    if webhook_present:
        parts.append("群机器人 webhook 已配置（单向推送）")
    return _check(
        "credentials.wecom",
        True,
        None,
        "；".join(parts),
        app_configured=bool(app_present),
        webhook_configured=webhook_present,
    )


def _views_check(
    settings: Any,
    catalog: Catalog | None,
    fetch_views: Callable[..., Any] | None,
) -> dict[str, Any]:
    if not settings.his_dsn:
        return _check(
            "views",
            False,
            "MISSING_CREDENTIAL",
            "缺少环境变量 CF_HIS_DSN：无法验证只读视图连通性（文件投递形态也须在部署时配置视图连接串）",
            missing=["CF_HIS_DSN"],
        )
    fetcher = fetch_views or db_view.fetch_views
    try:
        result = fetcher(dsn=settings.his_dsn, catalog=catalog)
    except AdapterError as exc:
        return _check("views", False, exc.code, exc.message)
    except Exception as exc:  # 驱动/网络等非预期异常同样明确报错，不静默
        return _check("views", False, "CONNECT_FAILED", f"视图取数失败：{type(exc).__name__}: {exc}")
    if not getattr(result, "ok", False):
        code = getattr(result, "error_code", None) or "PARTIAL_SOURCE"
        message = getattr(result, "error_message", None) or "视图取数未完整"
        missing = list(getattr(result, "missing", None) or [])
        detail: dict[str, Any] = {}
        if missing:
            detail["missing"] = missing
        return _check("views", False, code, message, **detail)
    report = getattr(result, "report", None)
    records = list(getattr(result, "records", None) or [])
    fee_items = getattr(report, "fee_item_count", 0) if report is not None else 0
    return _check(
        "views",
        True,
        None,
        f"三视图连通：住院 {len(records)} 份 · 费用行 {fee_items} 条",
        stay_count=len(records),
        fee_item_count=int(fee_items or 0),
    )


def _long_connection_check(
    env: Mapping[str, str] | None,
    availability: Callable[..., dict[str, Any]] | None,
) -> dict[str, Any]:
    checker = availability or feishu.long_connection_availability
    payload = dict(env) if env is not None else None
    try:
        status = checker(env=payload)
    except Exception as exc:  # 自检自身异常也要报出来
        return _check("long_connection", False, "LONG_CONNECTION_CHECK_FAILED", f"{type(exc).__name__}: {exc}")
    if not status.get("available"):
        code = str(status.get("code") or "UNAVAILABLE")
        detail: dict[str, Any] = {}
        if status.get("fallback"):
            detail["fallback"] = list(status["fallback"])
        return _check(
            "long_connection",
            False,
            code,
            str(status.get("message") or "长连接不可用：卡片按钮回调收不到，请按降级入口（回复指令 / CLI 确认）操作"),
            **detail,
        )
    return _check(
        "long_connection",
        True,
        None,
        "飞书长连接可用（凭据齐全、依赖就绪）",
    )


def _subscription_check(settings: Any) -> dict[str, Any]:
    events = tuple(settings.feishu_event_subscriptions or ())
    if not events:
        return _check(
            "event_subscription",
            False,
            "EVENT_SUBSCRIPTION_MISSING",
            f"回调事件未订阅：未配置 {FEISHU_EVENTS_ENV}=card.action.trigger，"
            "长连接收不到卡片按钮回调；请在开放平台订阅并声明该环境变量后重启",
            env=FEISHU_EVENTS_ENV,
        )
    try:
        validated = feishu.validate_event_subscription(events)
    except feishu.FeishuConfigError as exc:
        return _check(
            "event_subscription",
            False,
            getattr(exc, "code", "EVENT_SUBSCRIPTION_INVALID"),
            str(exc),
            declared=list(events),
        )
    return _check(
        "event_subscription",
        True,
        None,
        f"长连接已订阅回调事件：{', '.join(validated)}",
        subscribed=list(validated),
    )


def run_doctor(
    *,
    env: Mapping[str, str] | None = None,
    catalog_path: str | None = None,
    catalog: Catalog | None = None,
    fetch_views: Callable[..., Any] | None = None,
    availability: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """执行全部自检项，返回 ``{"ok", "checks", "failed", "summary"}``。"""
    source = os.environ if env is None else env
    settings = load_settings(source)

    catalog_check, loaded_catalog = _catalog_check(catalog_path, catalog)
    checks = [
        catalog_check,
        _his_writeback_check(settings),
        _feishu_check(settings, env),
        _intake_check(settings),
        _wecom_check(env),
        _views_check(settings, loaded_catalog, fetch_views),
        _long_connection_check(env, availability),
        _subscription_check(settings),
    ]
    failed = [
        {"name": c["name"], "code": c["code"], "message": c["message"]}
        for c in checks
        if not c["ok"]
    ]
    ok = not failed
    return {
        "ok": ok,
        "checks": checks,
        "failed": failed,
        "summary": {
            "total": len(checks),
            "passed": len(checks) - len(failed),
            "failed": len(failed),
            "exit_code": 0 if ok else 1,
        },
    }


def format_doctor_report(report: Mapping[str, Any]) -> list[str]:
    """把自检结果排版成便于信息科阅读的文本行。"""
    lines = ["启动自检（doctor）"]
    lines.append("-" * 72)
    for check in report.get("checks") or []:
        mark = "OK  " if check.get("ok") else "FAIL"
        code = f" [{check['code']}]" if check.get("code") else ""
        lines.append(f"[{mark}] {check.get('name')}{code}")
        lines.append(f"       {check.get('message')}")
    lines.append("-" * 72)
    summary = report.get("summary") or {}
    if report.get("ok"):
        lines.append(f"自检通过：{summary.get('passed', 0)}/{summary.get('total', 0)} 项全部就绪")
    else:
        codes = ", ".join(str(x.get("code")) for x in report.get("failed") or [])
        lines.append(
            f"自检未通过：{summary.get('failed', 0)}/{summary.get('total', 0)} 项失败（{codes}）"
        )
    return lines


__all__ = ["CHECK_ORDER", "format_doctor_report", "run_doctor"]
