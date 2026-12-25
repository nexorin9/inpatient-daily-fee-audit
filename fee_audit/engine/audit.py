"""逐笔判定编排：把一次住院的取数结果变成逐笔三态结论。

判定顺序（每笔）：
  1. 口径字段不完整（源表缺列）      → 不可判定：来源部分缺失
  2. 口径参数未配置                  → 不可判定：口径未配置
  3. 按日计费项目：R1 区间包含 + R3 合法转科豁免
  4. 全部项目：R2 费用日期越界（按日项目同时命中时 R1 优先，R2 进标记）

不参与核查的范围：不在《按日计费项目目录》内、且费用日期未越界的项目 —— 这不是拒判。
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING, Any

from ..adapters.base import StayRecord
from ..normalize.item_windows import build_windows
from ..normalize.provenance import R5_BASIS_REF, check_caliber_provenance
from ..normalize.stay_segments import SegmentError, split_stay
from .rules import evaluate_date_range, evaluate_window
from .severity import apply_severity
from .verdicts import UNDETERMINED, VIOLATION, Verdict

if TYPE_CHECKING:  # pragma: no cover - 仅类型提示
    from ..catalog.schema import Catalog


def audit_stay(stay: StayRecord, catalog: "Catalog") -> list[Verdict]:
    """对一次住院内的按日计费项目出结论。"""
    daily_items = {
        item.item_code: item
        for item in stay.fee_items
        if catalog.is_daily_item(item.item_code)
    }
    if not stay.fee_items:
        return []

    # R5：口径字段只能取结算清单住院诊疗分区，不得取病案首页
    provenance = check_caliber_provenance(stay.field_sources)
    if not provenance.ok:
        return [
            Verdict(
                stay_no=stay.stay_no,
                item_code=item.item_code,
                item_name=item.item_name,
                dept_code=item.dept_code,
                verdict=UNDETERMINED,
                rule_id="R5",
                basis_ref=R5_BASIS_REF,
                billed_days=item.billed_qty,
                billable_days=None,
                diff_days=None,
                row_ref=(item.row_ref, stay.stay_row_ref) if stay.stay_row_ref else (item.row_ref,),
                catalog_version=catalog.catalog_version,
                reject_reason="来源部分缺失：违 R5 口径字段仅可取结算清单侧（" + "、".join(provenance.blocked_fields) + "）",
                note="不得从病案首页取口径字段；" + R5_BASIS_REF,
            )
            for item in sorted(daily_items.values(), key=lambda f: f.item_code)
        ]

    missing = list(stay.missing_columns)
    if missing:
        return [
            Verdict(
                stay_no=stay.stay_no,
                item_code=item.item_code,
                item_name=item.item_name,
                dept_code=item.dept_code,
                verdict=UNDETERMINED,
                rule_id="R1",
                basis_ref=None,
                billed_days=item.billed_qty,
                billable_days=None,
                diff_days=None,
                row_ref=(item.row_ref,),
                catalog_version=catalog.catalog_version,
                reject_reason="来源部分缺失：" + "、".join(missing) + "列",
            )
            for item in sorted(daily_items.values(), key=lambda f: f.item_code)
        ]

    caliber_missing = catalog.caliber.missing_keys()
    if caliber_missing:
        return [
            Verdict(
                stay_no=stay.stay_no,
                item_code=item.item_code,
                item_name=item.item_name,
                dept_code=item.dept_code,
                verdict=UNDETERMINED,
                rule_id="R1",
                basis_ref=None,
                billed_days=item.billed_qty,
                billable_days=None,
                diff_days=None,
                row_ref=(item.row_ref,),
                catalog_version=catalog.catalog_version,
                reject_reason="口径未配置：" + "、".join(caliber_missing),
            )
            for item in sorted(daily_items.values(), key=lambda f: f.item_code)
        ]

    try:
        segments = split_stay(stay)
    except SegmentError as exc:
        return [
            Verdict(
                stay_no=stay.stay_no,
                item_code=item.item_code,
                item_name=item.item_name,
                dept_code=item.dept_code,
                verdict=UNDETERMINED,
                rule_id="R1",
                basis_ref=None,
                billed_days=item.billed_qty,
                billable_days=None,
                diff_days=None,
                row_ref=(item.row_ref,),
                catalog_version=catalog.catalog_version,
                reject_reason="来源部分缺失：转科记录与住院起止时间矛盾",
                note=str(exc),
            )
            for item in sorted(daily_items.values(), key=lambda f: f.item_code)
        ]

    windows = build_windows(stay.stay_no, stay.fee_items, segments=segments)
    # 同一住院同一项目可能跨科室分成多个窗口（转科场景），按项目合并成一条结论，
    # 取「决定性」窗口（超出最多的 / 判不了的 / 豁免最多的）作为该笔结论。
    by_item: dict[str, list[Verdict]] = {}
    for window in windows:
        is_daily = catalog.is_daily_item(window.item_code)
        r2 = evaluate_date_range(window, stay, catalog)
        if not is_daily:
            if r2 is not None:
                by_item.setdefault(window.item_code, []).append(r2)
            continue

        r1 = evaluate_window(window, stay, catalog, segments=segments)
        if r1.verdict == VIOLATION and r2 is not None:
            r1 = replace(
                r1,
                row_ref=tuple(dict.fromkeys(r1.row_ref + r2.row_ref)),
                flags=tuple(r1.flags) + ("同时命中 R2",),
            )
        elif r1.verdict != VIOLATION and r2 is not None:
            r1 = r2
        by_item.setdefault(window.item_code, []).append(r1)

    verdicts: list[Verdict] = []
    for item_code, group in by_item.items():
        verdicts.append(_merge_item_verdicts(group))
    if provenance.notes:
        trace = "；".join(provenance.notes)
        verdicts = [
            replace(v, note=(v.note + "；" + trace) if v.note else trace) for v in verdicts
        ]
    verdicts.sort(key=lambda v: (v.stay_no, v.item_code))
    return verdicts


def _merge_item_verdicts(group: list[Verdict]) -> Verdict:
    """把同一项目的多个窗口结论合并成一条（业务键 = 住院号 + 项目编码）。"""
    if len(group) == 1:
        return group[0]

    violations = [v for v in group if v.verdict == VIOLATION]
    if violations:
        decisive = max(violations, key=lambda v: (v.diff_days or 0))
        all_refs = tuple(dict.fromkeys(r for v in group for r in v.row_ref))
        return replace(decisive, row_ref=all_refs)

    undetermined = [v for v in group if v.verdict == UNDETERMINED]
    if undetermined:
        decisive = undetermined[0]
        all_refs = tuple(dict.fromkeys(r for v in group for r in v.row_ref))
        return replace(decisive, row_ref=all_refs)

    decisive = max(group, key=lambda v: v.exempted_days)
    all_refs = tuple(dict.fromkeys(r for v in group for r in v.row_ref))
    return replace(decisive, row_ref=all_refs)


def audit_batch(stay_dicts: list[dict[str, Any]], catalog: "Catalog") -> list[dict[str, Any]]:
    """判定执行器（固定签名 fn(inputs, save_dir, save_name) 的载荷侧）。

    inputs[0] 是上游步骤产物（StayRecord 列表）。
    """
    verdicts: list[Verdict] = []
    for raw in stay_dicts:
        stay = StayRecord.from_dict(raw)
        verdicts.extend(audit_stay(stay, catalog))
    verdicts = apply_severity(verdicts, catalog)
    return [v.to_dict() for v in verdicts]
