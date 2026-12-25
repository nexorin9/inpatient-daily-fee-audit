"""按日计费窗口（ItemWindow）：把同一住院、同一项目、同一科室的费用聚成一个窗口。

窗口是 R1 的比对单位：
  billed_days  窗口内收费数量之和（按日项目的计费天数）
  日期区间     窗口内费用发生日期的最小 / 最大值（用于 R2 越界与区间包含）

窗口归属：按费用所属科室匹配住院段。科室缺失或一个费用对多段有歧义时，
**拒判**（undetermined），不用患者当前科室兜底 —— 兜底会造出看似确定的错误结论。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING

from .caliber import Segment

if TYPE_CHECKING:  # pragma: no cover - 仅类型提示
    from ..adapters.base import FeeItem


class WindowError(ValueError):
    """窗口归属失败。"""


@dataclass(frozen=True)
class ItemWindow:
    """一个按日计费窗口。"""

    stay_no: str
    item_code: str
    item_name: str
    dept_code: str
    billed_days: int
    start_date: date
    end_date: date
    row_refs: tuple[str, ...]
    #: 归属住院段（None 表示归属失败 → 拒判）
    segment: Segment | None = None
    #: 归属失败原因
    ambiguous_reason: str | None = None

    @property
    def key(self) -> str:
        """业务键：住院号 + 项目编码。"""
        return f"{self.stay_no}+{self.item_code}"


def build_windows(
    stay_no: str,
    items: list["FeeItem"],
    *,
    segments: list[Segment] | None = None,
) -> list[ItemWindow]:
    """把费用明细聚成窗口，并按科室归属住院段。"""
    grouped: dict[tuple[str, str], list["FeeItem"]] = {}
    for item in items:
        grouped.setdefault((item.item_code, item.dept_code), []).append(item)

    windows: list[ItemWindow] = []
    for (item_code, dept_code), group in sorted(grouped.items()):
        dates = [f.fee_date for f in group]
        hits = [seg for seg in (segments or []) if seg.dept_code == dept_code]
        segment = hits[0] if len(hits) == 1 else None
        if segment is not None:
            reason = None
        elif not dept_code:
            reason = "缺少科室归属字段：费用行无科室编码"
        elif hits:
            reason = "实体绑定歧义：同一科室对应多个住院段"
        else:
            reason = "缺少科室归属字段：费用科室不在住院科室路径内"
        windows.append(
            ItemWindow(
                stay_no=stay_no,
                item_code=item_code,
                item_name=group[0].item_name,
                dept_code=dept_code,
                billed_days=sum(f.billed_qty for f in group),
                start_date=min(dates),
                end_date=max(dates),
                row_refs=tuple(f.row_ref for f in sorted(group, key=lambda f: (f.fee_date, f.row_ref))),
                segment=segment,
                ambiguous_reason=reason,
            )
        )
    return windows
