"""住院事件分段：把一次住院按转科切成若干互不重叠的 StaySeg。

切错会让 R1 区间包含判定整体失真 —— 所以段区间必须：
  · 首尾相接、并集覆盖 [in_at, out_at]，无空洞无重叠
  · 每段带归属科室编码与段末性质（出院 / 转科）
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from .caliber import Segment

if TYPE_CHECKING:  # pragma: no cover - 仅类型提示
    from ..adapters.base import StayRecord


class SegmentError(ValueError):
    """分段失败（转科记录与住院起止时间矛盾）。"""


def split_stay(stay: "StayRecord") -> list[Segment]:
    """按转科记录把一次住院切成有序、互不重叠的住院段。"""
    transfers = sorted(stay.transfers, key=lambda t: t.in_at)
    segments: list[Segment] = []

    if not transfers:
        segments.append(
            Segment(
                seg_id=f"{stay.stay_no}#1",
                dept_code=stay.dept_path[0] if stay.dept_path else "",
                start_at=stay.in_at,
                end_at=stay.out_at,
                ends_with_discharge=True,
            )
        )
        return segments

    cursor = stay.in_at
    dept = stay.dept_path[0] if stay.dept_path else ""
    for i, transfer in enumerate(transfers, start=1):
        if transfer.in_at < cursor or transfer.in_at > stay.out_at:
            raise SegmentError(
                f"住院 {stay.stay_no} 的转科时刻 {transfer.in_at} 落在住院区间之外"
            )
        segments.append(
            Segment(
                seg_id=f"{stay.stay_no}#{i}",
                dept_code=dept,
                start_at=cursor,
                end_at=transfer.in_at,
                ends_with_discharge=False,
                transfer_out_at=transfer.in_at,
            )
        )
        cursor = transfer.in_at
        dept = transfer.dept_to

    segments.append(
        Segment(
            seg_id=f"{stay.stay_no}#{len(transfers) + 1}",
            dept_code=dept,
            start_at=cursor,
            end_at=stay.out_at,
            ends_with_discharge=True,
            transfer_in_at=transfers[-1].in_at,
        )
    )
    return segments


def segments_overlap(segments: list[Segment]) -> bool:
    """段区间是否互相重叠（转科当日分摊不算重叠 —— 端点相接是允许的）。"""
    ordered = sorted(segments, key=lambda s: s.start_at)
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.start_at < prev.end_at:
            return True
    return False


def covers_stay(segments: list[Segment], stay: "StayRecord") -> bool:
    """段并集是否完整覆盖住院区间（无空洞）。"""
    if not segments:
        return False
    ordered = sorted(segments, key=lambda s: s.start_at)
    if ordered[0].start_at > stay.in_at or ordered[-1].end_at < stay.out_at:
        return False
    for prev, cur in zip(ordered, ordered[1:]):
        if cur.start_at != prev.end_at:
            return False
    return True
