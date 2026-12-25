"""任务 6：归一引擎边界一 —— 单段住院与跨零点入出院（按时刻切分）。"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.adapters.base import StayRecord  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_stay  # noqa: E402
from fee_audit.normalize.caliber import Segment, segment_billable_days  # noqa: E402
from helpers import make_stay  # noqa: E402


def _verdict(stay: StayRecord, catalog):
    verdicts = audit_stay(stay, catalog)
    return {v.item_code: v for v in verdicts}["ZL0010"]


def test_单段住院入院日计1天出院日按口径取值():
    catalog = load_catalog()
    seg = Segment(seg_id="S#1", dept_code="0103", start_at=make_stay("S", "2026-03-01 08:00", "2026-03-10 09:00", 9)
                  .in_at, end_at=make_stay("S", "2026-03-01 08:00", "2026-03-10 09:00", 9).out_at,
                  ends_with_discharge=True)
    # 出院日不计（默认口径）：可计 9 天
    assert segment_billable_days(seg, catalog.caliber) == 9
    # 出院日计入：可计 10 天
    from dataclasses import replace

    assert segment_billable_days(seg, replace(catalog.caliber, count_discharge_day=True)) == 10


def test_跨零点按时刻切分不按日历天相减():
    stay = make_stay("S-X1", "2026-03-01 23:50", "2026-03-02 09:20", 1,
                     items=[("ZL0010", "0103", "2026-03-02", 1)])
    catalog = load_catalog()
    from fee_audit.normalize.stay_segments import split_stay

    segments = split_stay(stay)
    assert len(segments) == 1
    assert segment_billable_days(segments[0], catalog.caliber, op_dates=stay.op_dates) == 1
    verdict = _verdict(stay, catalog)
    assert verdict.verdict == "合规"
    assert verdict.billable_days == 1
    assert verdict.exempted_days == 0


def test_跨零点超计才判违规():
    stay = make_stay("S-X2", "2026-03-01 23:50", "2026-03-02 09:20", 1,
                     items=[("ZL0010", "0103", "2026-03-02", 2)])
    verdict = _verdict(stay, load_catalog())
    assert verdict.verdict == "违规"
    assert verdict.rule_id == "R1"
    assert verdict.billed_days == 2 and verdict.billable_days == 1 and verdict.diff_days == 1


def test_跨零点长住院可计天数与边界():
    cases = [
        ("2026-03-01 23:50", "2026-03-03 09:20", 2, 2),
        ("2026-03-01 23:50", "2026-03-02 00:10", 1, 1),
        ("2026-03-01 22:00", "2026-03-04 06:00", 3, 3),
    ]
    catalog = load_catalog()
    for i, (in_at, out_at, actual, expected) in enumerate(cases):
        stay = make_stay(f"S-X3{i}", in_at, out_at, actual, items=[("ZL0010", "0103", in_at[:10], expected)])
        verdict = _verdict(stay, catalog)
        assert verdict.verdict == "合规", (in_at, out_at, verdict)
        assert verdict.billable_days == expected
        assert verdict.diff_days == 0


def test_金标准跨零点用例全部一致():
    from fee_audit.catalog.schema import load_catalog as _load
    from fee_audit.engine.evaluate import evaluate_case, load_gold_cases

    catalog = _load()
    cross_cases = [c for c in load_gold_cases() if "跨零点" in c["title"]]
    assert len(cross_cases) >= 6  # 正样本 2 + 合法负样本 4
    for case in cross_cases:
        item = evaluate_case(catalog, case)
        assert item["passed"], (case["case_id"], item["mismatches"])
