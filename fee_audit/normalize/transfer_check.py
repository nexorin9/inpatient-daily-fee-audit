"""R3 合法转科交叉校验（拦下误报）。

规则依据：`domain/cases/fraud_review_cases.json` → fraud-002（confidence: official，
依据负面清单 §3.1 第 1 项：正常转科、未重新办理出入院的，不构成分解住院）。

判定逻辑：
  · 分段区间互不重叠（端点相接允许）
  · 各段可计天数之和 sum(billable_days) 与 actual_stay_days 交叉比对
  · delta = sum(billable_days) - actual_stay_days > 0 且存在转科 → 合法转科
    （转科当日两科室各计一天），不判 R1 违规
  · 分段存在真重叠（同一天被两段同时占用）时**不得**被 R3 豁免
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from ..adapters.base import StayRecord
from ..catalog.schema import Caliber
from .caliber import Segment, segment_billable_days
from .stay_segments import segments_overlap

R3_NOTE = "转科当日两科室各计一天属合法，不判 R1 违规"


@dataclass(frozen=True)
class TransferCrossCheck:
    """R3 交叉校验结果。"""

    total_billable: int
    actual_stay_days: int
    delta: int
    segment_count: int
    non_overlapping: bool
    has_transfers: bool
    legal_transfer: bool
    note: str | None

    def to_dict(self) -> dict:
        return {
            "total_billable": self.total_billable,
            "actual_stay_days": self.actual_stay_days,
            "delta": self.delta,
            "segment_count": self.segment_count,
            "non_overlapping": self.non_overlapping,
            "has_transfers": self.has_transfers,
            "legal_transfer": self.legal_transfer,
            "note": self.note,
        }


def cross_check_transfer(
    stay: StayRecord,
    segments: Iterable[Segment],
    caliber: Caliber,
) -> TransferCrossCheck:
    """对一次住院的全部住院段做 R3 交叉校验。"""
    seg_list = list(segments)
    total = sum(
        segment_billable_days(seg, caliber, admission_at=stay.in_at, op_dates=stay.op_dates)
        for seg in seg_list
    )
    delta = total - stay.actual_stay_days
    non_overlapping = not segments_overlap(seg_list)
    has_transfers = len(stay.transfers) > 0
    legal = bool(has_transfers and non_overlapping and delta > 0)
    return TransferCrossCheck(
        total_billable=total,
        actual_stay_days=stay.actual_stay_days,
        delta=delta,
        segment_count=len(seg_list),
        non_overlapping=non_overlapping,
        has_transfers=has_transfers,
        legal_transfer=legal,
        note=R3_NOTE if legal else None,
    )


def r3_exempt_allowed(segments: Iterable[Segment] | None) -> bool:
    """R3 豁免的前提：分段区间必须互不重叠（传入 None 视为单段，无重叠）。"""
    if segments is None:
        return True
    return not segments_overlap(list(segments))
