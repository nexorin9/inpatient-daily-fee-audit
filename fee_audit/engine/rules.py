"""判定内核：R1 / R2 / R3 三条规则算子。

  R1 按日计费超天数   billed_days(窗口) > billable_days(住院段) → 违规
                     依据：医保违规负面清单 §3.3（超标准收费：按日计费项目收费数量大于实际住院天数；
                     《医疗保障基金使用监督管理条例》国务院令第 735 号 第 38 条第 3 项）
  R2 费用日期越界     fee_date ∉ [in_at.date(), out_at.date()] → 违规
                     依据：医保违规负面清单 §4 第 6 条；同项目多行集中在出院日之后 → 追加「一次性补传」标记
  R3 合法转科交叉校验 正常转科（未重新办理出入院）本身不违规：转科当日两科室各计一天是合法的，
                     分段天数与实际住院天数交叉校验后放行，**不**判 R1 违规
                     依据：domain/cases/fraud_review_cases.json → fraud-002（负面清单 §3.1 第 1 项）

三条算子都只做数值与区间比较，模型不参与；每条结论必须带依据行 row_ref 与口径版本。
"""

from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

from ..catalog.schema import Caliber, Catalog
from ..normalize.caliber import day_index, segment_billable_days
from ..normalize.item_windows import ItemWindow
from ..normalize.transfer_check import R3_NOTE, cross_check_transfer, r3_exempt_allowed
from .verdicts import COMPLIANT, UNDETERMINED, VIOLATION, Verdict

if TYPE_CHECKING:  # pragma: no cover - 仅类型提示
    from ..adapters.base import StayRecord


def _r1_violation_days(
    window: ItemWindow,
    billable_days: int,
    caliber: Caliber,
    *,
    admission_at,
    segments: list | None = None,
) -> tuple[int, int]:
    """算出这一窗口超出的天数与因合法转科豁免的天数。

    返回 (计入违规的天数, 豁免的天数)。

    转科当日两科室各计一天属合法（fraud-002），但只在**转出段**且口径为
    ``count_transfer_day=1``（转科日不计入转出段可计天数）时豁免 1 天：
      · 转入段的可计天数已包含转科日，再超计不得重复豁免；
      · ``count_transfer_day=2`` 时转出段可计天数已含转科日，也不得再豁免。
    """
    excess = window.billed_days - billable_days
    if excess <= 0:
        return 0, 0
    segment = window.segment
    if segment is None:
        return excess, 0
    if not r3_exempt_allowed(segments):
        # 分段真重叠（非转科当日分摊）时不得被 R3 豁免
        return excess, 0
    if (not segment.ends_with_discharge) and caliber.count_transfer_day == 1:
        assert caliber.day_boundary is not None
        transfer_day = day_index(
            segment.transfer_out_at or segment.end_at,
            caliber.day_boundary,
            admission_at,
        )
        if window.start_date <= transfer_day <= window.end_date:
            if excess <= 1:
                return 0, 1
            return excess - 1, 1
    return excess, 0


def evaluate_window(
    window: ItemWindow,
    stay: "StayRecord",
    catalog: Caliber | Catalog,
    *,
    caliber: Caliber | None = None,
    segments: list | None = None,
) -> Verdict:
    """对单个按日计费窗口出结论（R1 + R3）。"""
    cat = catalog.caliber if isinstance(catalog, Catalog) else (caliber or catalog)
    version = catalog.catalog_version if isinstance(catalog, Catalog) else ""

    if window.segment is None:
        return Verdict(
            stay_no=stay.stay_no,
            item_code=window.item_code,
            item_name=window.item_name,
            dept_code=window.dept_code,
            verdict=UNDETERMINED,
            rule_id="R1",
            basis_ref=None,
            billed_days=window.billed_days,
            billable_days=None,
            diff_days=None,
            row_ref=window.row_refs,
            catalog_version=version,
            reject_reason=window.ambiguous_reason or "缺少科室归属字段",
        )

    billable = segment_billable_days(
        window.segment, cat, admission_at=stay.in_at, op_dates=stay.op_dates
    )
    excess, exempted = _r1_violation_days(
        window, billable, cat, admission_at=stay.in_at, segments=segments
    )
    derivation = (
        "R3 转科当日两科室各计一天：转出段可计天数不含转科日，豁免 1 天" if exempted else None
    )

    if excess > 0:
        return Verdict(
            stay_no=stay.stay_no,
            item_code=window.item_code,
            item_name=window.item_name,
            dept_code=window.dept_code,
            verdict=VIOLATION,
            rule_id="R1",
            basis_ref=_basis(catalog, "R1"),
            billed_days=window.billed_days,
            billable_days=billable,
            diff_days=excess,
            exempted_days=exempted,
            row_ref=window.row_refs + (stay.stay_row_ref,),
            catalog_version=version,
            note="按日计费收费数量大于按本院口径可计天数",
            credibility="derived" if exempted else "direct",
            derivation=derivation,
        )

    note = None
    if exempted:
        note = R3_NOTE
    elif len(stay.transfers) > 0:
        note = "正常转科本身不违规"
        if segments is not None:
            check = cross_check_transfer(stay, segments, cat)
            if check.legal_transfer:
                note = R3_NOTE + "（分段可计合计超过实际住院天数，按 R3 合法转科放行）"
    return Verdict(
        stay_no=stay.stay_no,
        item_code=window.item_code,
        item_name=window.item_name,
        dept_code=window.dept_code,
        verdict=COMPLIANT,
        rule_id="R1",
        basis_ref=_basis(catalog, "R1"),
        billed_days=window.billed_days,
        billable_days=billable,
        diff_days=0,
        exempted_days=exempted,
        row_ref=window.row_refs + (stay.stay_row_ref,),
        catalog_version=version,
        note=note,
        credibility="derived" if exempted else "direct",
        derivation=derivation,
    )


def evaluate_date_range(
    window: ItemWindow,
    stay: "StayRecord",
    catalog: Caliber | Catalog,
) -> Verdict | None:
    """R2：费用发生日期越界检查。非按日项目也适用。

    返回 None 表示本窗口不在核查范围内（既不越界也不按日计费）。
    """
    cat = catalog.caliber if isinstance(catalog, Catalog) else catalog
    version = catalog.catalog_version if isinstance(catalog, Catalog) else ""
    stay_start: date = stay.in_at.date()
    stay_end: date = stay.out_at.date()

    if stay_start <= window.start_date and window.end_date <= stay_end:
        return None

    flags: list[str] = []
    if window.end_date > stay_end and window.billed_days >= 2:
        flags.append("一次性补传")
    return Verdict(
        stay_no=stay.stay_no,
        item_code=window.item_code,
        item_name=window.item_name,
        dept_code=window.dept_code,
        verdict=VIOLATION,
        rule_id="R2",
        basis_ref=_basis(catalog, "R2"),
        billed_days=window.billed_days,
        billable_days=None,
        diff_days=None,
        row_ref=window.row_refs + (stay.stay_row_ref,),
        catalog_version=version,
        flags=tuple(flags),
        note=f"费用发生日期 {window.start_date}~{window.end_date} 超出住院区间 {stay_start}~{stay_end}",
    )


def _basis(catalog: Caliber | Catalog, rule_id: str) -> str | None:
    if not isinstance(catalog, Catalog):
        return None
    try:
        return catalog.entry(rule_id).basis
    except Exception:
        return None
