"""取数形态 B：文件投递适配器。

对端：住院收费处把医保局格式的结算清单导出文件放进投递目录（`CF_BILLING_DROP_DIR`），
      目录里可能同时有住院诊疗分区（结算清单）与医疗收费分区（按日计费明细）。

现场的文件是脏的，适配器必须扛住并把脏处说出来，而不是静默补值：
  · 编码：UTF-8 与 GB18030 混投（医保平台要求 GB18030 是因为患者姓名有生僻字）
  · 脏行：列数对不上、空住院号 → 跳过并计数
  · 重复行：同一笔费用重复导出 → 幂等去重
  · 缺列：缺「转科科别」→ 该住院口径字段不完整，判定层必须拒判（**不用当前科室兜底**）
"""

from __future__ import annotations

import codecs
import csv
import io
import os
from datetime import date, datetime
from typing import Any, Iterable

from .base import (
    AdapterError,
    AdapterResult,
    AdapterSpec,
    FieldMappingMismatchError,
    FeeItem,
    LoadReport,
    STATUS_OK,
    StayRecord,
    Transfer,
    finalize_stay,
    register_adapter,
)

#: 住院诊疗分区（结算清单）表头特征
SETTLEMENT_HEADER = ("住院号", "入院时间", "出院时间")
#: 医疗收费分区（按日计费明细）表头特征
FEE_HEADER = ("住院号", "项目编码", "收费数量")
#: 口径字段：缺任一列，该住院的口径即不完整
SETTLEMENT_REQUIRED_COLUMNS = ("入院时间", "出院时间", "实际住院天数", "入院科别代码")
TRANSFER_COLUMN = "转科科别代码"
#: 转科时刻。医保局清单只给「转科科别」不给时刻，本列是**本院导出扩展列**
#:（非医保局清单字段）；缺此列则无法切分住院段 → 该住院口径不完整 → 拒判。
TRANSFER_TIME_COLUMN = "转科时间"

_ENCODINGS = ("utf-8-sig", "utf-8", "gb18030")


class FileDropError(ValueError):
    """投递目录不可用或文件完全无法解析。"""


def column_letter(index: int) -> str:
    """列序号（0 基）→ Excel 式列字母（0 → A）。"""
    letters = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        letters = chr(ord("A") + rem) + letters
    return letters


def sniff_text(path: str) -> tuple[str, str]:
    """嗅探文件编码，返回 (文本, 编码名)。UTF-8 优先，失败退回 GB18030。"""
    raw = open(path, "rb").read()
    if raw.startswith(codecs.BOM_UTF8):
        return raw.decode("utf-8-sig"), "utf-8-sig"
    last_error: Exception | None = None
    for encoding in _ENCODINGS:
        try:
            return raw.decode(encoding), encoding
        except UnicodeDecodeError as exc:
            last_error = exc
    raise FileDropError(f"文件既不是 UTF-8 也不是 GB18030：{path}（{last_error}）")


def _parse_datetime(value: str) -> datetime:
    value = (value or "").strip().replace("/", "-").replace("T", " ")
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    raise ValueError(f"无法解析时间：{value!r}")


def _parse_date(value: str) -> date:
    value = (value or "").strip().replace("/", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"无法解析日期：{value!r}")


def _read_rows(path: str) -> tuple[list[str], list[list[str]]]:
    text, encoding = sniff_text(path)
    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader]
    if not rows:
        raise FileDropError(f"文件为空：{path}")
    header = [h.strip() for h in rows[0]]
    return header, rows[1:]


def _is_settlement(header: list[str]) -> bool:
    return all(col in header for col in SETTLEMENT_HEADER)


def _is_fee_detail(header: list[str]) -> bool:
    return all(col in header for col in FEE_HEADER)


def _cell_ref(sheet: str, column: str, line_no: int, kind: str = "csv") -> str:
    """表格单元格锚点：`csv:<sheet>!<列字母><行号>` / `xlsx:<sheet>!<列字母><行号>`（行号含表头）。"""
    return f"{kind}:{sheet}!{column}{line_no}"


def _read_xlsx_units(path: str) -> list[tuple[str, str, list[str], list[tuple[int, list[str]]]]]:
    """读 xlsx 工作簿：支持多表头（标题行在上）与合并单元格（表头行合并向右展开）。

    返回 [(kind="xlsx", sheet, header, [(excel_row_no, cells)])]；无识别出表头的工作表按脏文件记。
    """
    try:
        from openpyxl import load_workbook
    except Exception as exc:  # 可选依赖缺失 → 该文件按脏文件记，不静默补值
        raise FileDropError(f"读取 xlsx 需要 openpyxl：{type(exc).__name__}") from exc
    try:
        wb = load_workbook(path, data_only=True)
    except Exception as exc:
        raise FileDropError(f"xlsx 无法打开：{type(exc).__name__}: {exc}") from exc

    units = []
    for ws in wb.worksheets:
        merged_spans: dict[int, list[tuple[int, int]]] = {}
        for rng in list(ws.merged_cells.ranges):
            merged_spans.setdefault(rng.min_row, []).append((rng.min_col, rng.max_col))
        all_rows: list[tuple[int, list[str]]] = []
        for row_cells in ws.iter_rows():
            if not row_cells:
                continue
            row_no = row_cells[0].row
            max_col = max(c.column for c in row_cells)
            values = ["" for _ in range(max_col)]
            for cell in row_cells:
                value = cell.value
                values[cell.column - 1] = "" if value is None else str(value).strip()
            # 合并单元格：左上角有值，向右/向下展开（表头行展开头部单元格，数据行铺开合并值）
            for min_col, max_col_m in merged_spans.get(row_no, []):
                top = values[min_col - 1] if min_col - 1 < len(values) else ""
                if top:
                    for c in range(min_col, min(max_col_m, len(values)) + 1):
                        values[c - 1] = top
            all_rows.append((row_no, values))
        header_idx = None
        for idx, (_row_no, values) in enumerate(all_rows):
            cleaned = [v.strip() for v in values]
            if "住院号" in cleaned and ("入院时间" in cleaned or "项目编码" in cleaned):
                header = cleaned
                header_idx = idx
                break
        if header_idx is None:
            continue
        header = _strip_trailing_empty(header)
        rows = []
        for row_no, values in all_rows[header_idx + 1:]:
            cells = values[: len(header)] + [""] * max(0, len(header) - len(values))
            if not any(c.strip() for c in cells):
                continue
            rows.append((row_no, cells))
        units.append(("xlsx", ws.title, header, rows))
    wb.close()
    return units


def _strip_trailing_empty(header: list[str]) -> list[str]:
    cut = len(header)
    while cut > 0 and not header[cut - 1]:
        cut -= 1
    return header[:cut]


def load_batch_from_dir(batch_dir: str) -> tuple[list[StayRecord], LoadReport]:
    """读取投递目录，返回 (StayRecord 列表, 取数摘要)。"""
    if not os.path.isdir(batch_dir):
        raise FileDropError(f"投递目录不存在：{batch_dir}")

    report = LoadReport(batch_dir=os.path.abspath(batch_dir))
    stays: dict[str, StayRecord] = {}
    order: list[str] = []
    seen_fee_rows: set[tuple[Any, ...]] = set()

    for name in sorted(os.listdir(batch_dir)):
        lower = name.lower()
        if not (lower.endswith(".csv") or lower.endswith(".xlsx")):
            continue
        path = os.path.join(batch_dir, name)
        if not os.path.isfile(path):
            continue
        report.files.append(name)
        if lower.endswith(".csv"):
            sheet = os.path.splitext(name)[0]
            header, raw_rows = _read_rows(path)
            report.encodings[name] = sniff_text(path)[1]
            units = [("csv", sheet, header, [(offset + 2, row) for offset, row in enumerate(raw_rows)])]
        else:
            report.encodings[name] = "xlsx"
            try:
                units = _read_xlsx_units(path)
            except FileDropError as exc:
                report.dirty_rows += 1
                report.skipped_rows.append({"file": name, "line": 1, "reason": str(exc)})
                continue
        for kind, sheet, header, rows in units:
            if _is_settlement(header):
                _load_settlement(sheet, header, rows, stays, order, report, kind=kind, file_name=name)
            elif _is_fee_detail(header):
                _load_fee_detail(sheet, header, rows, stays, order, report, seen_fee_rows, kind=kind, file_name=name)
            else:
                report.dirty_rows += 1
                report.skipped_rows.append(
                    {"file": name, "line": 1, "reason": "表头既非住院诊疗分区也非医疗收费分区"}
                )

    if not stays:
        raise FileDropError(f"投递目录内没有可识别的结算单与费用明细：{batch_dir}")

    from ..catalog.schema import load_catalog

    catalog = load_catalog()
    for stay in stays.values():
        stay.fee_items.sort(key=lambda f: (f.fee_date, f.item_code))
        finalize_stay(stay, catalog)
    report.stay_count = len(stays)
    report.fee_item_count = sum(len(s.fee_items) for s in stays.values())
    return [stays[key] for key in order], report


def _parse_row_cells(row: list[str], header: list[str]) -> tuple[list[str], bool]:
    """把一行对齐到表头长度；列数与表头不一致返回 (对齐后, True=列数不符)。"""
    if len(row) != len(header):
        # 多出的列截掉（脏行仍按列数不符计脏并跳过）；缺的列补空便于统一取值
        return (row + [""] * len(header))[: len(header)], True
    return row, False


def _load_settlement(
    sheet: str,
    header: list[str],
    rows: list[tuple[int, list[str]]],
    stays: dict[str, StayRecord],
    order: list[str],
    report: LoadReport,
    *,
    kind: str = "csv",
    file_name: str = "",
) -> None:
    idx = {name: i for i, name in enumerate(header)}
    missing = [col for col in SETTLEMENT_REQUIRED_COLUMNS if col not in idx]
    for col in (TRANSFER_COLUMN, TRANSFER_TIME_COLUMN):
        if col not in idx:
            missing.append(col)

    for line_no, raw_row in rows:
        if not any((cell or "").strip() for cell in raw_row):
            continue  # 空行不算脏行
        if len(raw_row) != len(header):
            report.dirty_rows += 1
            report.skipped_rows.append(
                {"file": file_name or sheet, "line": line_no,
                 "reason": f"列数 {len(raw_row)} 与表头 {len(header)} 不一致"}
            )
            continue
        row = raw_row
        stay_no = (row[idx["住院号"]] or "").strip()
        if not stay_no:
            report.dirty_rows += 1
            report.skipped_rows.append({"file": file_name or sheet, "line": line_no, "reason": "住院号为空"})
            continue

        try:
            in_at = _parse_datetime(row[idx["入院时间"]])
            out_at = _parse_datetime(row[idx["出院时间"]])
            actual_days = int(float((row[idx["实际住院天数"]] or "0").strip() or 0))
        except (ValueError, KeyError) as exc:
            report.dirty_rows += 1
            report.skipped_rows.append(
                {"file": file_name or sheet, "line": line_no, "reason": f"口径字段解析失败：{exc}"}
            )
            continue

        dept_path = [(row[idx["入院科别代码"]] or "").strip()]
        transfers: list[Transfer] = []
        if TRANSFER_COLUMN in idx and TRANSFER_TIME_COLUMN in idx:
            transfer_dept = (row[idx[TRANSFER_COLUMN]] or "").strip()
            transfer_time_raw = (row[idx[TRANSFER_TIME_COLUMN]] or "").strip()
            if transfer_dept and transfer_time_raw:
                try:
                    transfer_at = _parse_datetime(transfer_time_raw)
                except ValueError as exc:
                    report.dirty_rows += 1
                    report.skipped_rows.append(
                        {"file": file_name or sheet, "line": line_no, "reason": f"转科时间解析失败：{exc}"}
                    )
                    continue
                dept_path.append(transfer_dept)
                transfers.append(
                    Transfer(
                        out_at=transfer_at,
                        dept_from=dept_path[0],
                        in_at=transfer_at,
                        dept_to=transfer_dept,
                    )
                )

        days_col = column_letter(idx["实际住院天数"])
        row_ref = _cell_ref(sheet, days_col, line_no, kind)
        existing = stays.get(stay_no)
        if existing is not None:
            if existing.stay_row_ref:
                # 已有完整的住院诊疗行 → 重复导出行，保留先到的一条并记录
                report.duplicate_rows += 1
                report.skipped_rows.append(
                    {"file": file_name or sheet, "line": line_no, "reason": f"住院号 {stay_no} 重复导出，保留首条"}
                )
                continue
            # 费用先到、住院诊疗分区后到：把口径字段补进占位记录
            existing.in_at = in_at
            existing.out_at = out_at
            existing.actual_stay_days = actual_days
            existing.dept_path = dept_path
            existing.transfers = transfers
            existing.missing_columns = missing
            existing.stay_row_ref = row_ref
            continue

        stays[stay_no] = StayRecord(
            stay_no=stay_no,
            in_at=in_at,
            out_at=out_at,
            actual_stay_days=actual_days,
            dept_path=dept_path,
            transfers=transfers,
            fee_items=[],
            missing_columns=missing,
            stay_row_ref=row_ref,
        )
        order.append(stay_no)


def _load_fee_detail(
    sheet: str,
    header: list[str],
    rows: list[tuple[int, list[str]]],
    stays: dict[str, StayRecord],
    order: list[str],
    report: LoadReport,
    seen_fee_rows: set[tuple[Any, ...]],
    *,
    kind: str = "csv",
    file_name: str = "",
) -> None:
    idx = {name: i for i, name in enumerate(header)}
    for line_no, raw_row in rows:
        if not any((cell or "").strip() for cell in raw_row):
            continue
        if len(raw_row) != len(header):
            report.dirty_rows += 1
            report.skipped_rows.append(
                {"file": file_name or sheet, "line": line_no,
                 "reason": f"列数 {len(raw_row)} 与表头 {len(header)} 不一致"}
            )
            continue
        row = raw_row
        stay_no = (row[idx["住院号"]] or "").strip()
        item_code = (row[idx["项目编码"]] or "").strip()
        if not stay_no or not item_code:
            report.dirty_rows += 1
            report.skipped_rows.append(
                {"file": file_name or sheet, "line": line_no, "reason": "住院号或项目编码为空"}
            )
            continue
        try:
            fee_date = _parse_date(row[idx["费用日期"]])
            qty = int(float((row[idx["收费数量"]] or "0").strip() or 0))
        except (ValueError, KeyError) as exc:
            report.dirty_rows += 1
            report.skipped_rows.append(
                {"file": file_name or sheet, "line": line_no, "reason": f"费用字段解析失败：{exc}"}
            )
            continue

        dept_code = (row[idx["科室编码"]] or "").strip() if "科室编码" in idx else ""
        dedup_key = (stay_no, item_code, dept_code, fee_date.isoformat(), qty)
        if dedup_key in seen_fee_rows:
            report.duplicate_rows += 1
            report.skipped_rows.append(
                {"file": file_name or sheet, "line": line_no, "reason": "费用行重复导出，已去重"}
            )
            continue
        seen_fee_rows.add(dedup_key)

        qty_col = column_letter(idx["收费数量"])
        item = FeeItem(
            item_code=item_code,
            item_name=(row[idx["项目名称"]] or "").strip() if "项目名称" in idx else "",
            dept_code=dept_code,
            fee_date=fee_date,
            billed_qty=qty,
            unit=(row[idx["计价单位"]] or "").strip() if "计价单位" in idx else "",
            row_ref=_cell_ref(sheet, qty_col, line_no, kind),
        )
        if stay_no not in stays:
            # 费用先到、住院诊疗分区后到：先建占位住院记录，等分区行补齐口径
            stays[stay_no] = StayRecord(
                stay_no=stay_no,
                in_at=datetime(1970, 1, 1),
                out_at=datetime(1970, 1, 1),
                actual_stay_days=0,
                missing_columns=list(SETTLEMENT_REQUIRED_COLUMNS) + [TRANSFER_COLUMN, TRANSFER_TIME_COLUMN],
                stay_row_ref="",
            )
            order.append(stay_no)
        stays[stay_no].fee_items.append(item)


def load_batch(inputs: list[str], save_dir: str, save_name: str) -> list[dict[str, Any]]:
    """取数执行器（固定签名 fn(inputs, save_dir, save_name)）。

    inputs[0] = 批次投递目录；返回 StayRecord 的可序列化形式。
    """
    batch_dir = inputs[0]
    stays, report = load_batch_from_dir(batch_dir)
    import json
    import os

    os.makedirs(save_dir, exist_ok=True)
    with open(os.path.join(save_dir, "load_report.json"), "w", encoding="utf-8") as f:
        json.dump(report.to_dict(), f, ensure_ascii=False, indent=2)
    return [stay.to_dict() for stay in stays]


register_adapter(AdapterSpec(name="file_drop", source="settlement_list+daily_fee_detail", load_fn=load_batch))
