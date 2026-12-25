"""取数形态 C：HIS 查询接口适配器。

    GET {CF_HIS_BASE_URL}/api/v1/inpatient/stays/{stay_no}
    Authorization: Bearer {CF_HIS_TOKEN}（只从环境变量读，无硬编码）

失败语义（都不能静默）：
  · 404 住院号不存在        → NOT_FOUND（不重试）
  · 401 凭据失效            → UNAUTHORIZED（不重试：重试无用，提示换凭据）
  · 超时                    → 退避重试，达上限后 TIMEOUT
  · 429 限流                → 退避重试，达上限后 RATE_LIMITED
  · 部分成功                → status=partial_source：不出全批结论，只报取到与未取到的住院号清单
  · 5xx / 连接失败          → 退避重试，达上限后 HTTP_ERROR / CONNECT_FAILED
"""

from __future__ import annotations

import json
import os
import socket
import time
import urllib.error
import urllib.request
from typing import Any, Callable

from .base import (
    AdapterError,
    AdapterResult,
    AdapterSpec,
    FeeItem,
    LoadReport,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_PARTIAL,
    StayRecord,
    Transfer,
    finalize_stay,
    register_adapter,
)

PATH_TEMPLATE = "/api/v1/inpatient/stays/{stay_no}"
DEFAULT_TIMEOUT = 5.0
DEFAULT_MAX_ATTEMPTS = 3
DEFAULT_BACKOFF = 0.05
RETRYABLE_CODES = ("TIMEOUT", "RATE_LIMITED", "HTTP_ERROR", "CONNECT_FAILED")


class _Transport:
    """真实 HTTP 传输（urllib）；测试可替换 opener 做本地替身。"""

    def __init__(self, opener: Callable[..., Any] | None = None):
        self.opener = opener or urllib.request.urlopen

    def get(self, url: str, headers: dict[str, str], timeout: float) -> tuple[int, bytes]:
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self.opener(request, timeout=timeout) as resp:
                return int(getattr(resp, "status", 200)), resp.read()
        except urllib.error.HTTPError as exc:
            body = b""
            try:
                body = exc.read()
            except Exception:
                pass
            return int(exc.code), body
        except (socket.timeout, TimeoutError) as exc:
            raise AdapterError("TIMEOUT", f"请求超时：{exc}") from exc
        except urllib.error.URLError as exc:
            reason = exc.reason
            if isinstance(reason, (socket.timeout, TimeoutError)):
                raise AdapterError("TIMEOUT", f"请求超时：{reason}") from exc
            raise AdapterError("CONNECT_FAILED", f"无法连接 HIS 接口：{reason}") from exc


def _credentials(base_url: str | None, token: str | None) -> tuple[str, str]:
    base = (base_url if base_url is not None else os.environ.get("CF_HIS_BASE_URL", "")).strip().rstrip("/")
    tok = (token if token is not None else os.environ.get("CF_HIS_TOKEN", "")).strip()
    if not base:
        raise AdapterError("MISSING_CREDENTIAL", "缺少环境变量 CF_HIS_BASE_URL（HIS 接口地址）")
    if not tok:
        raise AdapterError("MISSING_CREDENTIAL", "缺少环境变量 CF_HIS_TOKEN（Bearer 凭据）")
    return base, tok


def fetch_stay(
    stay_no: str,
    *,
    base_url: str | None = None,
    token: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff: float = DEFAULT_BACKOFF,
    transport: _Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], int]:
    """取一次住院，返回 (JSON, 实际尝试次数)。401/404 不重试；超时/429/5xx 退避重试至多 max_attempts 次。"""
    base, tok = _credentials(base_url, token)
    url = base + PATH_TEMPLATE.format(stay_no=stay_no)
    headers = {"Authorization": f"Bearer {tok}", "Accept": "application/json"}
    http = transport or _Transport()
    attempts = 0
    last_code = "UNKNOWN"
    last_message = ""
    while attempts < max(1, max_attempts):
        attempts += 1
        try:
            status, body = http.get(url, headers, timeout)
        except AdapterError as exc:
            if exc.code not in RETRYABLE_CODES or attempts >= max_attempts:
                raise AdapterError(exc.code, f"住院 {stay_no}：{exc.message}（尝试 {attempts} 次）") from exc
            last_code, last_message = exc.code, exc.message
            sleep(backoff * attempts)
            continue
        if status == 200:
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                raise AdapterError("ENCODING_ERROR", f"住院 {stay_no} 接口响应不是合法 UTF-8 JSON：{exc}") from exc
            if not isinstance(payload, dict):
                raise AdapterError("BAD_PAYLOAD", f"住院 {stay_no} 接口返回不是对象")
            return payload, attempts
        if status == 404:
            raise AdapterError("NOT_FOUND", f"住院号 {stay_no} 不存在（HTTP 404）")
        if status in (401, 403):
            raise AdapterError("UNAUTHORIZED", f"凭据失效或无权限（HTTP {status}），不重试，请更新 CF_HIS_TOKEN")
        if status == 429:
            last_code, last_message = "RATE_LIMITED", "HTTP 429 限流"
        elif status >= 500:
            last_code, last_message = "HTTP_ERROR", f"HTTP {status}"
        else:
            raise AdapterError("HTTP_ERROR", f"住院 {stay_no} 返回未预期状态 HTTP {status}")
        if attempts >= max_attempts:
            raise AdapterError(last_code, f"住院 {stay_no}：{last_message}（已尝试 {attempts} 次达上限）")
        sleep(backoff * attempts)
    raise AdapterError(last_code, f"住院 {stay_no}：{last_message}（已尝试 {attempts} 次）")


def parse_stay_record(stay_no: str, payload: dict[str, Any], catalog: Any = None) -> StayRecord:
    """接口 JSON → StayRecord（row_ref = api:<stay_no>#<序号>，至少含 1 个依据行）。"""
    try:
        in_at = _dt(payload.get("in_at"))
        out_at = _dt(payload.get("out_at"))
        actual = int(payload.get("actual_stay_days"))
    except (TypeError, ValueError) as exc:
        raise AdapterError("FIELD_VALIDATION", f"住院 {stay_no} 接口字段解析失败：{exc}") from exc
    transfers: list[Transfer] = []
    for idx, raw in enumerate(payload.get("transfers") or [], start=1):
        try:
            transfers.append(Transfer(out_at=_dt(raw.get("out_at")), dept_from=str(raw.get("dept_from") or ""),
                                      in_at=_dt(raw.get("in_at")), dept_to=str(raw.get("dept_to") or "")))
        except (TypeError, ValueError) as exc:
            raise AdapterError("FIELD_VALIDATION", f"住院 {stay_no} 转科第 {idx} 条解析失败：{exc}") from exc
    dept_path = [str(d) for d in (payload.get("dept_path") or [])]
    for t in transfers:
        if t.dept_to and t.dept_to not in dept_path:
            dept_path.append(t.dept_to)
    fee_items: list[FeeItem] = []
    for idx, raw in enumerate(payload.get("fee_items") or [], start=1):
        try:
            fee_items.append(FeeItem(
                item_code=str(raw.get("item_code") or ""),
                item_name=str(raw.get("item_name") or ""),
                dept_code=str(raw.get("dept_code") or ""),
                fee_date=_d(raw.get("fee_date")),
                billed_qty=int(raw.get("billed_qty") or 0),
                unit=str(raw.get("unit") or ""),
                row_ref=str(raw.get("row_ref") or f"api:{stay_no}#{idx}"),
            ))
        except (TypeError, ValueError) as exc:
            raise AdapterError("FIELD_VALIDATION", f"住院 {stay_no} 费用第 {idx} 条解析失败：{exc}") from exc
    stay = StayRecord(
        stay_no=str(payload.get("stay_no") or stay_no),
        in_at=in_at, out_at=out_at, actual_stay_days=actual,
        dept_path=dept_path, transfers=transfers, fee_items=fee_items,
        missing_columns=[str(c) for c in (payload.get("missing_columns") or [])],
        stay_row_ref=str(payload.get("stay_row_ref") or f"api:{stay_no}#0"),
        op_dates=[_d(d) for d in (payload.get("op_dates") or [])],
    )
    if catalog is None:
        from ..catalog.schema import load_catalog

        catalog = load_catalog()
    return finalize_stay(stay, catalog)


def _dt(value: Any) -> Any:
    from datetime import datetime

    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).strip().replace("T", " "))


def _d(value: Any) -> Any:
    from datetime import date

    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def fetch_batch(
    stay_nos: list[str],
    *,
    base_url: str | None = None,
    token: str | None = None,
    timeout: float = DEFAULT_TIMEOUT,
    max_attempts: int = DEFAULT_MAX_ATTEMPTS,
    backoff: float = DEFAULT_BACKOFF,
    transport: _Transport | None = None,
    sleep: Callable[[float], None] = time.sleep,
    catalog: Any = None,
) -> AdapterResult:
    """逐个住院号取数：全取到 → ok；取到一部分 → partial_source（records 留空，不出全批结论）；全失败 → failed。"""
    report = LoadReport(batch_dir="his_api")
    loaded: list[str] = []
    missing: list[str] = []
    errors: dict[str, dict[str, str]] = {}
    records: list[StayRecord] = []
    attempts_log: dict[str, int] = {}
    for stay_no in stay_nos:
        try:
            payload, attempts = fetch_stay(stay_no, base_url=base_url, token=token, timeout=timeout,
                                           max_attempts=max_attempts, backoff=backoff, transport=transport, sleep=sleep)
            record = parse_stay_record(stay_no, payload, catalog)
        except AdapterError as exc:
            missing.append(stay_no)
            errors[stay_no] = {"code": exc.code, "message": exc.message}
            continue
        loaded.append(stay_no)
        attempts_log[stay_no] = attempts
        records.append(record)

    if not missing:
        status = STATUS_OK
    elif loaded:
        status = STATUS_PARTIAL
    else:
        status = STATUS_FAILED
    first_error = next(iter(errors.values()), None)
    report.stay_count = len(loaded)
    report.fee_item_count = sum(len(r.fee_items) for r in records)
    report.files = [PATH_TEMPLATE.format(stay_no="*")]
    return AdapterResult(
        status=status,
        # partial_source：不按取到的那部分出全批结论 → records 留空
        records=records if status == STATUS_OK else [],
        report=report,
        error_code=(first_error["code"] if first_error else None),
        error_message=(
            f"部分成功：取到 {len(loaded)} 笔、未取到 {len(missing)} 笔 {missing}；不按部分数据出全批结论"
            if status == STATUS_PARTIAL else (first_error["message"] if first_error else None)
        ),
        loaded=loaded,
        missing=missing,
        details={"errors": errors, "attempts": attempts_log,
                 "parsed_records": len(records)},
    )


def load_api(inputs: list[str], save_dir: str, save_name: str) -> list[dict[str, Any]]:
    """注册表统一签名：inputs[0] 为住院号清单文件（JSON 列表或逗号分隔）。"""
    if not inputs:
        raise AdapterError("BAD_INPUT", "HIS 接口适配器需要住院号清单（inputs[0]）")
    source = inputs[0]
    if os.path.exists(source):
        text = open(source, encoding="utf-8").read().strip()
    else:
        text = source
    if text.startswith("["):
        stay_nos = [str(x).strip() for x in json.loads(text) if str(x).strip()]
    else:
        stay_nos = [x.strip() for x in text.replace("\n", ",").split(",") if x.strip()]
    if not stay_nos:
        raise AdapterError("BAD_INPUT", "住院号清单为空")
    result = fetch_batch(stay_nos)
    if not result.ok:
        raise AdapterError(result.error_code or "ADAPTER_FAILED", result.error_message or "接口取数未完整")
    return [s.to_dict() for s in result.records]


register_adapter(AdapterSpec(name="his_api", source="api", load_fn=load_api))
