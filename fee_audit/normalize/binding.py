"""实体绑定：住院号 + 住院起止时间双因子绑定。

医院里存在住院号复用（出院后再入院沿用旧号）与补录场景，单靠 ``stay_no`` 会把两笔
住院的按日费用并成一段，判定全错。因此绑定采用 **stay_no + in_at + out_at** 三字段
（同一住院号 + 起止时刻），两个因子必须同时吻合：

  · 唯一匹配          → 绑定成功，返回该次住院
  · 号复用 / 多条候选 → **拒判**并列出候选的住院起止，交人工裁定
  · 起止时间缺失      → **拒判**（不能只凭住院号绑定）
  · 无匹配            → 不自动取第一条，返回未匹配

绑定失败时**绝不**回退为「取第一条匹配」。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, Iterable, Sequence

from ..adapters.base import FeeItem, StayRecord
from ..catalog.schema import Catalog
from ..engine.verdicts import UNDETERMINED, Verdict

STATUS_UNIQUE = "unique"
STATUS_AMBIGUOUS = "ambiguous"
STATUS_MISSING_TIME = "missing_time"
STATUS_UNMATCHED = "unmatched"


def _as_dt(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    text = str(value).strip()
    if not text:
        return None
    return datetime.fromisoformat(text.replace("T", " "))


@dataclass(frozen=True)
class BindingResult:
    """绑定结果（唯一匹配 / 歧义 / 缺时间 / 无匹配）。"""

    status: str
    stay_no: str
    record: StayRecord | None = None
    candidates: tuple[StayRecord, ...] = ()
    reason: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_UNIQUE and self.record is not None

    def candidate_spans(self) -> list[dict[str, str]]:
        return [
            {
                "stay_no": c.stay_no,
                "in_at": c.in_at.strftime("%Y-%m-%d %H:%M"),
                "out_at": c.out_at.strftime("%Y-%m-%d %H:%M"),
            }
            for c in self.candidates
        ]

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "stay_no": self.stay_no,
            "matched_stay": self.record.to_dict() if self.record else None,
            "candidates": self.candidate_spans(),
            "reason": self.reason,
        }


def bind_stay(
    candidates: Iterable[StayRecord],
    stay_no: str,
    in_at: Any,
    out_at: Any,
) -> BindingResult:
    """按 stay_no + in_at + out_at 双因子绑定一次住院。"""
    pool = [c for c in candidates if c.stay_no == stay_no]
    start = _as_dt(in_at)
    end = _as_dt(out_at)

    if not pool:
        return BindingResult(
            STATUS_UNMATCHED,
            stay_no,
            None,
            (),
            f"实体绑定歧义：住院号 {stay_no} 在权威源中不存在",
        )

    if len(pool) > 1:
        # 住院号复用（同号多次住院）：即使来件带了起止时间也不自动挑一条，交人工裁定
        spans = "；".join(f"{c.stay_no} {c.in_at:%Y-%m-%d %H:%M}~{c.out_at:%Y-%m-%d %H:%M}" for c in pool)
        return BindingResult(
            STATUS_AMBIGUOUS,
            stay_no,
            None,
            tuple(pool),
            f"实体绑定歧义：住院号 {stay_no} 复用（{len(pool)} 条候选住院起止不同），不取第一条：{spans}",
        )

    target = pool[0]
    if start is None or end is None:
        missing = [name for name, value in (("in_at", start), ("out_at", end)) if value is None]
        reason = f"实体绑定歧义：住院起止时间缺失（{'、'.join(missing)}），不能只凭住院号绑定"
        reason += f"；候选 1 条：{target.stay_no} {target.in_at:%Y-%m-%d %H:%M}~{target.out_at:%Y-%m-%d %H:%M}"
        return BindingResult(STATUS_MISSING_TIME, stay_no, None, (target,), reason)

    if target.in_at == start and target.out_at == end:
        return BindingResult(STATUS_UNIQUE, stay_no, target, (target,), None)

    return BindingResult(
        STATUS_AMBIGUOUS,
        stay_no,
        None,
        (target,),
        f"实体绑定歧义：住院号 {stay_no} 的住院起止与来件不一致："
        f"源 {target.in_at:%Y-%m-%d %H:%M}~{target.out_at:%Y-%m-%d %H:%M}，"
        f"来件 {start:%Y-%m-%d %H:%M}~{end:%Y-%m-%d %H:%M}",
    )


def binding_reject_verdicts(
    result: BindingResult,
    catalog: Catalog,
    *,
    item: FeeItem | None = None,
) -> list[Verdict]:
    """把绑定失败结果转成不可判定结论（绝不落成违规或合规）。"""
    if result.ok:
        return []
    if item is None:
        fee_date = result.candidates[0].in_at.date() if result.candidates else date(1970, 1, 1)
        row_ref = result.candidates[0].stay_row_ref if result.candidates else "csv:settlement_list!N2"
        item = FeeItem(
            item_code="ZL0010",
            item_name="床位费",
            dept_code="",
            fee_date=fee_date,
            billed_qty=0,
            unit="天",
            row_ref=row_ref,
        )
    refs = tuple(dict.fromkeys(c.stay_row_ref for c in result.candidates if c.stay_row_ref))
    reason = result.reason or "实体绑定歧义：绑定失败"
    if not reason.startswith("实体绑定歧义"):
        reason = "实体绑定歧义：" + reason
    return [
        Verdict(
            stay_no=result.stay_no,
            item_code=item.item_code,
            item_name=item.item_name,
            dept_code=item.dept_code,
            verdict=UNDETERMINED,
            rule_id="R1",
            basis_ref=None,
            billed_days=item.billed_qty,
            billable_days=None,
            diff_days=None,
            row_ref=refs or (item.row_ref,),
            catalog_version=catalog.catalog_version,
            reject_reason=reason,
            note="绑定失败不回退取第一条，请信息科按候选住院起止人工裁定",
        )
    ]
