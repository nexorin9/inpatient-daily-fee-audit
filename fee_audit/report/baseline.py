"""合规按日计费基准清单（第二出口）：``reports/<batch>/baseline.json``。

面向收费处「开单前自查」：按 ``stay_no + item_code`` 查该患者该按日项目**最多可计天数**。
只读产物：不写回 HIS、不触发核查单、不改状态机。

最多可计天数口径：``billable_days + exempted_days``
（``exempted_days`` 是合法豁免，如转科当日两科室各计一天，已在判定内核按 R3 核过）。
不可判定（拒判）与非按日天数口径的违规不反推，``max_billable_days`` 明确置 ``null`` 并给出原因，
不猜、不兜底。非按日计费项目不进本清单（在 ``summary.skipped_non_daily`` 计数）。
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from ..catalog.schema import Catalog
from ..state.store import utc_now

BASELINE_FILENAME = "baseline.json"
BASELINE_KIND = "daily_fee_baseline"

STATUS_OK = "ok"
STATUS_UNDETERMINED = "undetermined"
STATUS_UNAVAILABLE = "unavailable"

VALID_VERDICTS = ("违规", "合规", "不可判定")

PURPOSE = (
    "合规按日计费基准清单（第二出口）：收费处开单前按 住院号+项目编码 自查该患者该项目最多可计天数；"
    "只读产物，不写回 HIS、不触发核查单"
)
MAX_DAYS_RULE = (
    "max_billable_days = billable_days + exempted_days（合法豁免，如转科当日两科室各计一天）；"
    "不可判定与非按日天数口径的违规不反推，置 null 并给出原因"
)


class BaselineError(RuntimeError):
    """基准清单生成失败（带稳定错误码）。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def _key(record: Mapping[str, Any]) -> str:
    return f"{record['stay_no']}+{record['item_code']}"


def _max_billable_days(record: Mapping[str, Any]) -> tuple[int | None, str, str | None]:
    """返回 (最多可计天数, 状态, 不可用原因)。"""
    verdict = str(record.get("verdict") or "")
    billable = record.get("billable_days")
    if verdict == "不可判定":
        reason = record.get("reject_reason") or "拒判原因未记录"
        return None, STATUS_UNDETERMINED, str(reason)
    if billable is None:
        note = record.get("note")
        rule_id = record.get("rule_id")
        reason = str(note) if note else f"规则 {rule_id or '未标注'} 不按天数口径核减，不反推最多可计天数"
        return None, STATUS_UNAVAILABLE, reason
    try:
        exempted = int(record.get("exempted_days") or 0)
        total = int(billable) + exempted
    except (TypeError, ValueError) as exc:
        raise BaselineError(
            "INVALID_CONCLUSION",
            f"结论记录天数不是整数：{_key(record)}（billable_days={billable!r}, exempted_days={record.get('exempted_days')!r}）",
        ) from exc
    return total, STATUS_OK, None


def _entry(record: Mapping[str, Any]) -> tuple[dict[str, Any], bool]:
    verdict = str(record.get("verdict") or "")
    if verdict not in VALID_VERDICTS:
        raise BaselineError("UNKNOWN_VERDICT", f"结论记录判定值非法：{_key(record)} → {verdict!r}")
    max_days, status, reason = _max_billable_days(record)
    overdue = record.get("diff_days")
    entry = {
        "stay_no": record.get("stay_no"),
        "item_code": record.get("item_code"),
        "item_name": record.get("item_name"),
        "max_billable_days": max_days,
        "status": status,
        "unavailable_reason": reason,
        "verdict": verdict,
        "billed_days": record.get("billed_days"),
        "billable_days": record.get("billable_days"),
        "exempted_days": int(record.get("exempted_days") or 0),
        "diff_days": overdue,
        "rule_id": record.get("rule_id"),
        "catalog_version": record.get("catalog_version"),
        "basis_ref": record.get("basis_ref"),
        "row_ref": list(record.get("row_ref") or []),
        "reject_reason": record.get("reject_reason"),
    }
    return entry, status


def build_baseline(
    conclusion: Mapping[str, Any],
    *,
    batch_id: str,
    catalog: Catalog,
    generated_at: str | None = None,
    source_path: str | None = None,
) -> dict[str, Any]:
    """把一批 ``conclusion.json``（键 → 记录）转成合规按日计费基准清单。"""
    if not isinstance(conclusion, Mapping) or not conclusion:
        raise BaselineError("INVALID_CONCLUSION", f"批次 {batch_id} 的结论文件为空或格式非法")
    batch_id = str(batch_id or "").strip()
    if not batch_id:
        raise BaselineError("MISSING_BATCH_ID", "缺少批次号")

    daily_items = catalog.daily_items
    entries: dict[str, dict[str, Any]] = {}
    skipped_non_daily: list[str] = []
    counts = {STATUS_OK: 0, STATUS_UNDETERMINED: 0, STATUS_UNAVAILABLE: 0}
    versions: set[str] = set()

    for key in sorted(conclusion):
        record = conclusion[key]
        if not isinstance(record, Mapping):
            raise BaselineError("INVALID_CONCLUSION", f"结论记录不是映射：{key}")
        for field_name in ("stay_no", "item_code", "verdict"):
            if not record.get(field_name):
                raise BaselineError("INVALID_CONCLUSION", f"结论记录缺少字段 {field_name}：{key}")
        item_code = str(record["item_code"])
        if item_code not in daily_items:
            skipped_non_daily.append(str(key))
            continue
        entry, status = _entry(record)
        entries[_key(record)] = entry
        counts[status] += 1
        if record.get("catalog_version"):
            versions.add(str(record["catalog_version"]))

    verdict_distribution: dict[str, int] = {name: 0 for name in VALID_VERDICTS}
    for entry in entries.values():
        verdict_distribution[entry["verdict"]] = verdict_distribution.get(entry["verdict"], 0) + 1

    return {
        "kind": BASELINE_KIND,
        "batch": str(batch_id),
        "catalog_version": catalog.catalog_version,
        "generated_at": generated_at or utc_now(),
        "source": source_path or f"reports/{batch_id}/conclusion.json",
        "purpose": PURPOSE,
        "max_billable_days_rule": MAX_DAYS_RULE,
        "daily_items": {str(k): str(v) for k, v in daily_items.items()},
        "entries": entries,
        "summary": {
            "entries": len(entries),
            "with_max_days": counts[STATUS_OK],
            "undetermined": counts[STATUS_UNDETERMINED],
            "unavailable": counts[STATUS_UNAVAILABLE],
            "skipped_non_daily": len(skipped_non_daily),
            "skipped_non_daily_keys": skipped_non_daily,
            "verdict_distribution": verdict_distribution,
            "record_catalog_versions": sorted(versions),
        },
    }


def write_baseline(path: str | os.PathLike[str], baseline: Mapping[str, Any]) -> str:
    """写出基准清单（键排序、UTF-8、两格缩进），返回文件路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(baseline, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return str(target)


def export_baseline(
    reports_root: str | os.PathLike[str],
    batch_id: str,
    catalog: Catalog,
    *,
    out_path: str | os.PathLike[str] | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """读 ``reports/<batch>/conclusion.json`` 并写出 ``baseline.json``。

    返回 ``{"path", "baseline", "summary"}``；结论文件缺失 / 非法抛 :class:`BaselineError`。
    """
    batch_id = str(batch_id or "").strip()
    if not batch_id:
        raise BaselineError("MISSING_BATCH_ID", "缺少批次号")
    reports_dir = Path(reports_root)
    conclusion_path = reports_dir / batch_id / "conclusion.json"
    if not conclusion_path.exists():
        raise BaselineError(
            "CONCLUSION_NOT_FOUND",
            f"找不到批次结论文件：{conclusion_path}；先跑 run 生成本批结论再 export",
        )
    try:
        conclusion = json.loads(conclusion_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BaselineError("INVALID_CONCLUSION", f"结论文件无法解析：{conclusion_path}（{exc}）") from exc

    baseline = build_baseline(
        conclusion,
        batch_id=batch_id,
        catalog=catalog,
        generated_at=now,
        source_path=str(conclusion_path).replace("\\", "/"),
    )
    target = Path(out_path) if out_path else reports_dir / batch_id / BASELINE_FILENAME
    path = write_baseline(target, baseline)
    return {"path": path, "baseline": baseline, "summary": baseline["summary"]}


def format_baseline_summary(baseline: Mapping[str, Any]) -> list[str]:
    """终端摘要（逐笔一行：住院号 项目 → 最多可计天数）。"""
    lines = [
        f"批次 {baseline['batch']} · 口径版本 {baseline['catalog_version']} · "
        f"合规按日计费基准清单（第二出口）",
        "-" * 72,
    ]
    for key, entry in (baseline.get("entries") or {}).items():
        days = entry.get("max_billable_days")
        if days is None:
            shown = f"最多可计：—（{entry.get('status')}：{entry.get('unavailable_reason')}）"
        else:
            exempted = entry.get("exempted_days") or 0
            suffix = f"（含合法豁免 {exempted} 天）" if exempted else ""
            shown = f"最多可计 {days} 天{suffix}"
        lines.append(f"[{entry['stay_no']}] {entry['item_code']} {entry.get('item_name') or ''}  {shown}")
    lines.append("-" * 72)
    summary = baseline.get("summary") or {}
    lines.append(
        f"共 {summary.get('entries', 0)} 条按日项目：可计 {summary.get('with_max_days', 0)} / "
        f"不可判定 {summary.get('undetermined', 0)} / 不反推 {summary.get('unavailable', 0)}；"
        f"跳过非按日项目 {summary.get('skipped_non_daily', 0)} 条"
    )
    return lines


__all__ = [
    "BASELINE_FILENAME",
    "BASELINE_KIND",
    "BaselineError",
    "build_baseline",
    "export_baseline",
    "format_baseline_summary",
    "write_baseline",
]
