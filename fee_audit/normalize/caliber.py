"""口径归一：把「一天」按本院口径换算成天数。

口径参数来自核查目录，可为空 —— 可空即本院未定规矩，依赖它的判定必须拒判，
**不得**用默认值兜底（兜底会造出看似确定的错误结论，误报会直接变成对收费处的核查单）。

本模块是全系统**唯一**的天数换算入口：任何地方要算天数都必须走这里，
否则口径一变，各处算法会各说各话。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..catalog.schema import Caliber

#: 支持的 day_boundary 取值
DAY_BOUNDARIES = ("00:00", "12:00", "admission")


class CaliberError(ValueError):
    """口径参数取值非法或未配置。"""


@dataclass(frozen=True)
class Segment:
    """住院事件的一段（StaySeg）。"""

    seg_id: str
    dept_code: str
    start_at: datetime
    end_at: datetime
    #: 段末是否为出院（False 表示段末是转科）
    ends_with_discharge: bool
    #: 转入时刻（段首为转科时）
    transfer_in_at: datetime | None = None
    #: 转出时刻（段末为转科时）
    transfer_out_at: datetime | None = None


def day_index(moment: datetime, boundary: str, admission_at: datetime | None = None) -> date:
    """把一个时刻映射到它所属的「计费日」。

    boundary = "00:00"     自然日
    boundary = "12:00"     中午起算（12:00 前算前一天）
    boundary = "admission" 入院时刻起算（须给 admission_at）
    """
    if boundary == "00:00":
        return moment.date()
    if boundary == "12:00":
        return (moment - timedelta(hours=12)).date()
    if boundary == "admission":
        if admission_at is None:
            raise CaliberError("day_boundary=admission 时必须给出入院时刻")
        delta = moment - admission_at
        # 以入院日为第 0 计费日，按满 24 小时推进（不用日历日期相减）
        return admission_at.date() + timedelta(days=delta.days)
    raise CaliberError(f"不支持的 day_boundary：{boundary}（可选 {DAY_BOUNDARIES}）")


def days_between(start: date, end: date) -> list[date]:
    """闭区间 [start, end] 的日期序列。"""
    if end < start:
        return []
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _require(caliber: Caliber) -> None:
    missing = caliber.missing_keys()
    if missing:
        raise CaliberError(f"口径未配置：{'、'.join(missing)}")
    if caliber.day_boundary not in DAY_BOUNDARIES:
        raise CaliberError(
            f"day_boundary 取值非法：{caliber.day_boundary!r}（可选 {' / '.join(DAY_BOUNDARIES)}）"
        )
    if caliber.count_discharge_day not in (True, False):
        raise CaliberError(f"count_discharge_day 只能取 true / false，实际 {caliber.count_discharge_day!r}")
    if caliber.count_op_day not in (True, False):
        raise CaliberError(f"count_op_day 只能取 true / false，实际 {caliber.count_op_day!r}")
    if caliber.count_transfer_day not in (0, 1, 2):
        raise CaliberError(
            f"count_transfer_day 只能取 0 / 1 / 2（转科当日计 0 / 1 / 2 天），实际 {caliber.count_transfer_day!r}"
        )


def validate_caliber(caliber: Caliber) -> None:
    """公开的口径参数校验入口（单测与 doctor 自检用）。"""
    _require(caliber)


def segment_billable_days(
    segment: Segment,
    caliber: Caliber,
    *,
    admission_at: datetime | None = None,
    op_dates: tuple[date, ...] | list[date] | set[date] = (),
) -> int:
    """按本院口径算出这一段最多能计几天（billable_days）。

    口径含义：
      · day_boundary         一天从何时起算（00:00 / 12:00 / admission）
      · count_discharge_day  出院当日是否计入
      · count_transfer_day   转科当日计几天（0 = 谁都不计 / 1 = 转入科室计 / 2 = 两科室各计）
      · count_op_day         手术日是否计入（手术日恰逢出院日时：true 仍计入，false 按出院日规则不计）
    """
    _require(caliber)
    assert caliber.day_boundary is not None
    assert caliber.count_discharge_day is not None
    assert caliber.count_transfer_day is not None
    assert caliber.count_op_day is not None

    start_day = day_index(segment.start_at, caliber.day_boundary, admission_at)
    end_day = day_index(segment.end_at, caliber.day_boundary, admission_at)
    days = days_between(start_day, end_day)
    op_set = set(op_dates)

    if segment.ends_with_discharge:
        if not caliber.count_discharge_day and days:
            last_day = days[-1]
            # 手术日恰逢出院日且口径 count_op_day=true → 手术日仍计入
            if not (caliber.count_op_day and last_day in op_set):
                days = days[:-1]
    else:
        # 段末是转科：转科当日归属由 count_transfer_day 决定
        transfer_day = day_index(
            segment.transfer_out_at or segment.end_at, caliber.day_boundary, admission_at
        )
        if caliber.count_transfer_day in (0, 1):
            days = [d for d in days if d != transfer_day]

    # 段首是转科且转科当日谁都不计 → 该日也不属于本段
    if segment.transfer_in_at is not None and caliber.count_transfer_day == 0:
        incoming_day = day_index(segment.transfer_in_at, caliber.day_boundary, admission_at)
        days = [d for d in days if d != incoming_day]

    return len(days)


def segment_transfer_days(
    segment: Segment,
    caliber: Caliber,
    *,
    admission_at: datetime | None = None,
) -> set[date]:
    """本段涉及转科的计费日（转入日 / 转出日）。"""
    if caliber.day_boundary is None:
        raise CaliberError("口径未配置：day_boundary")
    days: set[date] = set()
    if segment.transfer_out_at is not None:
        days.add(day_index(segment.transfer_out_at, caliber.day_boundary, admission_at))
    if segment.transfer_in_at is not None:
        days.add(day_index(segment.transfer_in_at, caliber.day_boundary, admission_at))
    return days
