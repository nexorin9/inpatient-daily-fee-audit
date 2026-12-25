"""取数形态 A：HIS 只读视图适配器（v_inpatient_daily_fee / v_ip_admit_transfer / v_stay_days）。

凭据位：环境变量 ``CF_HIS_DSN``（无硬编码）；本地替身支持 ``sqlite:///path.db``，
生产为 ``oracle://user/pass@host:1521/service``（oracledb 驱动，未安装时报 DRIVER_MISSING）。

五类失败路径各自可观测（错误码稳定）：
  · CONNECT_FAILED         连不上
  · FIELD_MAPPING_MISMATCH 字段改名（列出缺失列 + 期望列，绝不猜列名）
  · ENCODING_ERROR         非 UTF-8 文本
  · PERMISSION_DENIED      只读账号无权限
  · PARTIAL_SOURCE         三视图只取到 2 个 → 批次不出结论（只报来源不完整，不按两视图凑结论）
"""

from __future__ import annotations

import os
import sqlite3
from typing import Any
from urllib.parse import urlparse

from .base import (
    AdapterError,
    AdapterResult,
    AdapterSpec,
    FieldMappingMismatchError,
    LoadReport,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_PARTIAL,
    StayRecord,
    Transfer,
    finalize_stay,
    register_adapter,
)

VIEWS = {
    "stay": "v_stay_days",
    "transfers": "v_ip_admit_transfer",
    "fee": "v_inpatient_daily_fee",
}

#: 每个视图的必填列（按目录 field_map 的中文字段名；缺任一列 → FIELD_MAPPING_MISMATCH）
REQUIRED_COLUMNS = {
    "stay": ["住院号", "入院时间", "出院时间", "实际住院天数", "入院科别代码"],
    "transfers": ["住院号", "转科时间", "转入科室代码"],
    "fee": ["住院号", "项目编码", "项目名称", "科室编码", "费用日期", "收费数量", "计价单位"],
}
OPTIONAL_COLUMNS = {
    "stay": ["转科科别代码", "转科时间", "手术日期"],
    "transfers": ["转出科室代码"],
    "fee": ["计价单位", "备注"],
}
MAPPING_HINT = "目录 daily_fee_catalog.json 各条目 field_map 的列名；如 HIS 升级改名，请信息科按《医疗保障基金结算清单填写规范》改 field_map，不猜列名"


def _parse_dsn(dsn: str | None) -> str:
    value = (dsn if dsn is not None else os.environ.get("CF_HIS_DSN", "")).strip()
    if not value:
        raise AdapterError("MISSING_CREDENTIAL", "缺少环境变量 CF_HIS_DSN（只读视图连接串），请配置后再跑")
    return value


def connect(dsn: str | None = None) -> tuple[Any, str]:
    """按 DSN 建立只读连接，返回 (连接, 方言)。凭据只从环境变量读。"""
    value = _parse_dsn(dsn)
    if value.startswith("sqlite:///"):
        path = value[len("sqlite:///"):]
        if not os.path.exists(path):
            raise AdapterError("CONNECT_FAILED", f"视图库文件不存在：{path}")
        try:
            conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        except sqlite3.Error as exc:
            raise AdapterError("CONNECT_FAILED", f"无法连接视图库：{exc}") from exc
        return conn, "sqlite"
    if value.startswith("oracle://") or value.startswith("oracledb://"):
        try:
            import oracledb  # type: ignore
        except Exception as exc:  # 驱动未装：明确报缺驱动，不静默降级
            raise AdapterError("DRIVER_MISSING", "未安装 oracledb 驱动，无法连接 Oracle 只读视图") from exc
        parsed = urlparse(value)
        dsn = f"{parsed.hostname}:{parsed.port or 1521}/{parsed.path.lstrip('/')}"
        try:
            conn = oracledb.connect(user=parsed.username, password=parsed.password or "", dsn=dsn)
        except Exception as exc:
            raise AdapterError("CONNECT_FAILED", f"Oracle 只读视图连接失败：{type(exc).__name__}") from exc
        return conn, "oracle"
    raise AdapterError("DSN_INVALID", "CF_HIS_DSN 仅支持 sqlite:///path.db（本地替身）或 oracle://user:pass@host:1521/service")


def _classify_db_error(exc: Exception, view: str) -> AdapterError:
    text = str(exc).lower()
    if isinstance(exc, UnicodeDecodeError) or "decode to utf-8" in text or "codec" in text:
        return AdapterError("ENCODING_ERROR", f"视图 {view} 返回非 UTF-8 文本：{exc}")
    if "permission" in text or "not authorized" in text or "authorization" in text or "ora-01031" in text or "ora-00942" in text:
        return AdapterError("PERMISSION_DENIED", f"只读账号无权读取视图 {view}：{exc}")
    return AdapterError("CONNECT_FAILED", f"读取视图 {view} 失败：{exc}")


def _list_relations(conn: Any, dialect: str) -> set[str]:
    try:
        if dialect == "sqlite":
            cur = conn.execute("SELECT name FROM sqlite_master WHERE type IN ('view','table')")
        else:
            cur = conn.execute("SELECT view_name FROM all_views")
        return {str(row[0]).lower() for row in cur.fetchall()}
    except sqlite3.Error as exc:
        raise _classify_db_error(exc, "(catalog)") from exc


def _view_columns(conn: Any, view: str, dialect: str) -> list[str]:
    try:
        if dialect == "sqlite":
            cur = conn.execute(f"SELECT * FROM {view} LIMIT 0")
        else:
            cur = conn.execute(f"SELECT * FROM {view} WHERE ROWNUM <= 1")
        return [str(d[0]) for d in (cur.description or [])]
    except Exception as exc:
        raise _classify_db_error(exc, view) from exc


def _view_rows(conn: Any, view: str, dialect: str) -> list[tuple[int, dict[str, Any]]]:
    try:
        if dialect == "sqlite":
            cur = conn.execute(f"SELECT rowid AS __rid, * FROM {view} ORDER BY rowid")
        else:
            cur = conn.execute(f"SELECT ROWNUM AS __rid, t.* FROM {view} t")
        names = [d[0] for d in (cur.description or [])]
        rows = []
        for raw in cur.fetchall():
            record = dict(zip(names, raw))
            rid = int(record.pop("__rid"))
            rows.append((rid, record))
        return rows
    except Exception as exc:
        raise _classify_db_error(exc, view) from exc


def check_view_schema(view: str, columns: list[str], expected: list[str]) -> None:
    """列名对不上时抛 FIELD_MAPPING_MISMATCH（列出缺失列与期望列，不猜列名）。"""
    missing = [col for col in expected if col not in columns]
    if missing:
        raise FieldMappingMismatchError(view, missing, list(expected), MAPPING_HINT)


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise AdapterError("ENCODING_ERROR", f"字段文本不是 UTF-8：{exc}") from exc
    return str(value).strip()


def _parse_dt(value: Any, field: str) -> Any:
    from .file_drop import _parse_datetime

    try:
        return _parse_datetime(_as_text(value))
    except ValueError as exc:
        raise AdapterError("FIELD_VALIDATION", f"{field} 时间解析失败：{exc}") from exc


def _parse_date(value: Any, field: str) -> Any:
    from .file_drop import _parse_date

    try:
        return _parse_date(_as_text(value))
    except ValueError as exc:
        raise AdapterError("FIELD_VALIDATION", f"{field} 日期解析失败：{exc}") from exc


def build_records(
    stay_rows: list[tuple[int, dict[str, Any]]],
    transfer_rows: list[tuple[int, dict[str, Any]]],
    fee_rows: list[tuple[int, dict[str, Any]]],
    catalog: Any,
) -> list[StayRecord]:
    """把三视图原始行组装成 StayRecord 列表（row_ref 形态 view:<view>#<row>）。"""
    transfers_by_stay: dict[str, list[dict[str, Any]]] = {}
    for rid, row in transfer_rows:
        stay_no = _as_text(row.get("住院号"))
        if not stay_no:
            continue
        transfers_by_stay.setdefault(stay_no, []).append({
            "row": row, "rid": rid, "at": _parse_dt(row.get("转科时间"), "转科时间"),
            "to": _as_text(row.get("转入科室代码")), "from": _as_text(row.get("转出科室代码")),
        })
    for items in transfers_by_stay.values():
        items.sort(key=lambda x: x["at"])

    fees_by_stay: dict[str, list[tuple[int, dict[str, Any]]]] = {}
    for rid, row in fee_rows:
        stay_no = _as_text(row.get("住院号"))
        if stay_no:
            fees_by_stay.setdefault(stay_no, []).append((rid, row))

    from ..catalog.schema import load_catalog

    catalog = catalog or load_catalog()
    view_stay, view_fee = VIEWS["stay"], VIEWS["fee"]
    stays: list[StayRecord] = []
    seen: set[str] = set()
    for rid, row in stay_rows:
        stay_no = _as_text(row.get("住院号"))
        if not stay_no or stay_no in seen:
            continue
        seen.add(stay_no)
        in_at = _parse_dt(row.get("入院时间"), "入院时间")
        out_at = _parse_dt(row.get("出院时间"), "出院时间")
        try:
            actual = int(float(_as_text(row.get("实际住院天数")) or 0))
        except ValueError as exc:
            raise AdapterError("FIELD_VALIDATION", f"实际住院天数不是数值：{exc}") from exc
        first_dept = _as_text(row.get("入院科别代码"))
        dept_path = [first_dept]
        transfers: list[Transfer] = []
        current = first_dept
        for t in transfers_by_stay.pop(stay_no, []):
            dept_to = t["to"] or _as_text(row.get("转科科别代码"))
            if not dept_to:
                continue
            transfers.append(Transfer(out_at=t["at"], dept_from=t["from"] or current, in_at=t["at"], dept_to=dept_to))
            dept_path.append(dept_to)
            current = dept_to
        op_dates = []
        if _as_text(row.get("手术日期")):
            op_dates.append(_parse_date(row.get("手术日期"), "手术日期"))
        fee_items = []
        for frid, fee in fees_by_stay.get(stay_no, []):
            try:
                qty = int(float(_as_text(fee.get("收费数量")) or 0))
            except ValueError as exc:
                raise AdapterError("FIELD_VALIDATION", f"收费数量不是数值：{exc}") from exc
            fee_items.append({
                "item_code": _as_text(fee.get("项目编码")),
                "item_name": _as_text(fee.get("项目名称")),
                "dept_code": _as_text(fee.get("科室编码")),
                "fee_date": _parse_date(fee.get("费用日期"), "费用日期"),
                "billed_qty": qty,
                "unit": _as_text(fee.get("计价单位")),
                "row_ref": f"view:{view_fee}#{frid}",
            })
        from ..adapters.base import FeeItem

        stay = StayRecord(
            stay_no=stay_no,
            in_at=in_at,
            out_at=out_at,
            actual_stay_days=actual,
            dept_path=dept_path,
            transfers=transfers,
            fee_items=[FeeItem(**item) for item in fee_items],
            missing_columns=[],
            stay_row_ref=f"view:{view_stay}#{rid}",
            op_dates=op_dates,
        )
        stays.append(finalize_stay(stay, catalog))
    return stays


def fetch_views(dsn: str | None = None, catalog: Any = None) -> AdapterResult:
    """读三视图并产出 AdapterResult；失败抛 AdapterError（带错误码）。"""
    conn, dialect = connect(dsn)
    report = LoadReport(batch_dir="his_views")
    try:
        existing = _list_relations(conn, dialect)
        present = {key: view for key, view in VIEWS.items() if view.lower() in existing}
        absent = {key: view for key, view in VIEWS.items() if view.lower() not in existing}
        if len(present) == 0:
            raise AdapterError("VIEWS_MISSING", f"三个只读视图均不存在：{list(VIEWS.values())}")
        if absent:
            # 三视图只取到 2 个 → partial_source：不出结论（记录留空），只报来源不完整
            return AdapterResult(
                status=STATUS_PARTIAL,
                records=[],
                report=report,
                error_code="PARTIAL_SOURCE",
                error_message=f"只取到 {len(present)}/3 个视图，缺 {list(absent.values())}；不按部分视图出结论",
                loaded=[],
                missing=[VIEWS[k] for k in absent],
                details={"views_present": list(present.values()), "views_missing": list(absent.values())},
            )
        columns: dict[str, list[str]] = {}
        rows: dict[str, list[tuple[int, dict[str, Any]]]] = {}
        for key, view in VIEWS.items():
            cols = _view_columns(conn, view, dialect)
            # 期望列：目录 field_map 用到该来源的列 + 该视图必填列
            check_view_schema(view, cols, REQUIRED_COLUMNS[key])
            columns[key] = cols
            rows[key] = _view_rows(conn, view, dialect)
            report.files.append(view)
    finally:
        try:
            conn.close()
        except Exception:
            pass

    from ..catalog.schema import load_catalog

    catalog = catalog or load_catalog()
    stays = build_records(rows["stay"], rows["transfers"], rows["fee"], catalog)
    report.stay_count = len(stays)
    report.fee_item_count = sum(len(s.fee_items) for s in stays)
    return AdapterResult(status=STATUS_OK, records=stays, report=report, loaded=[s.stay_no for s in stays])


def load_views(inputs: list[str], save_dir: str, save_name: str) -> list[dict[str, Any]]:
    """注册表统一签名适配器：inputs 为空则用 CF_HIS_DSN；非 ok 状态直接抛错阻止出结论。"""
    dsn = inputs[0] if inputs and inputs[0] else None
    result = fetch_views(dsn)
    if not result.ok:
        raise AdapterError(result.error_code or "ADAPTER_FAILED", result.error_message or "视图取数未完整")
    return [s.to_dict() for s in result.records]


register_adapter(AdapterSpec(name="his_views", source="settlement_list", load_fn=load_views))
