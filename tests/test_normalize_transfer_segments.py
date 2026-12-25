"""任务 7：归一引擎边界二 —— 转科多段切分（StaySeg 区间互不重叠）。"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.evaluate import evaluate_case, load_gold_cases  # noqa: E402
from fee_audit.normalize.caliber import segment_billable_days  # noqa: E402
from fee_audit.normalize.stay_segments import (  # noqa: E402
    SegmentError,
    covers_stay,
    segments_overlap,
    split_stay,
)
from helpers import make_stay  # noqa: E402


def test_一次转科切成两段且端点相接():
    stay = make_stay(
        "T1", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-04 09:00", "0103", "0105")],
        items=[("ZL0010", "0103", "2026-03-03", 3)],
    )
    segments = split_stay(stay)
    assert len(segments) == 2
    assert [s.dept_code for s in segments] == ["0103", "0105"]
    assert segments[0].start_at == stay.in_at
    assert segments[0].end_at == segments[1].start_at == stay.transfers[0].in_at
    assert segments[1].end_at == stay.out_at
    assert segments[0].ends_with_discharge is False
    assert segments[1].ends_with_discharge is True
    assert segments_overlap(segments) is False
    assert covers_stay(segments, stay) is True
    assert len({s.seg_id for s in segments}) == 2


def test_两次转科切成三段且并集覆盖无空洞无重叠():
    stay = make_stay(
        "T2", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105", "0201"],
        transfers=[
            ("2026-03-04 09:00", "0103", "0105"),
            ("2026-03-07 09:00", "0105", "0201"),
        ],
        items=[("ZL0010", "0103", "2026-03-03", 3)],
    )
    segments = split_stay(stay)
    assert len(segments) == 3
    assert [s.dept_code for s in segments] == ["0103", "0105", "0201"]
    assert segments_overlap(segments) is False
    assert covers_stay(segments, stay) is True
    for prev, cur in zip(segments, segments[1:]):
        assert prev.end_at == cur.start_at
    # 段并集时刻长度 == 住院总时长
    covered = sum((s.end_at - s.start_at).total_seconds() for s in segments)
    assert covered == (stay.out_at - stay.in_at).total_seconds()
    catalog = load_catalog()
    billables = [segment_billable_days(s, catalog.caliber, op_dates=stay.op_dates) for s in segments]
    assert billables == [3, 3, 4]
    assert sum(billables) == stay.actual_stay_days


def test_转科当日归属由count_transfer_day决定():
    stay = make_stay(
        "T3", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-04 09:00", "0103", "0105")],
        items=[("ZL0010", "0103", "2026-03-03", 3)],
    )
    segments = split_stay(stay)
    catalog = load_catalog()
    from dataclasses import replace

    c1 = catalog.caliber  # 默认：转科日归转入科室 1 天
    assert [segment_billable_days(s, c1, op_dates=stay.op_dates) for s in segments] == [3, 7]
    c0 = replace(c1, count_transfer_day=0)
    assert [segment_billable_days(s, c0, op_dates=stay.op_dates) for s in segments] == [3, 6]
    c2 = replace(c1, count_transfer_day=2)
    assert [segment_billable_days(s, c2, op_dates=stay.op_dates) for s in segments] == [4, 7]


def test_转科时间矛盾时报可读错误():
    stay = make_stay(
        "T4", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-15 09:00", "0103", "0105")],
        items=[("ZL0010", "0103", "2026-03-05", 10)],
    )
    try:
        split_stay(stay)
        raise AssertionError("应当抛 SegmentError")
    except SegmentError as exc:
        assert "落在住院区间之外" in str(exc)


def test_金标准多段转科用例全部一致():
    catalog = load_catalog()
    cases = [c for c in load_gold_cases() if "转科" in c["title"] or "转出" in c["title"] or "转入" in c["title"]]
    assert len(cases) >= 8
    for case in cases:
        item = evaluate_case(catalog, case)
        assert item["passed"], (case["case_id"], item["mismatches"])
