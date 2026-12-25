"""任务 16：R3 合法转科交叉校验（不判违规；真重叠不得被豁免）。"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import replace
from datetime import datetime

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.rules import evaluate_window  # noqa: E402
from fee_audit.normalize.caliber import Segment  # noqa: E402
from fee_audit.normalize.item_windows import build_windows  # noqa: E402
from fee_audit.normalize.stay_segments import segments_overlap, split_stay  # noqa: E402
from fee_audit.normalize.transfer_check import (  # noqa: E402
    R3_NOTE,
    cross_check_transfer,
    r3_exempt_allowed,
)
from helpers import make_stay  # noqa: E402


def _fraud002_like_stay():
    return make_stay(
        "S-F002", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-04 09:00", "0103", "0105")],
        items=[
            ("ZL0010", "0103", "2026-03-04", 4),
            ("ZL0010", "0105", "2026-03-08", 7),
        ],
    )


def _overlap_segments():
    """人为构造的真重叠两段（下一段 03-04 09:00 开始，上一段拖到 03-04 12:00 才结束）。"""
    return [
        Segment(
            seg_id="S#1", dept_code="0103",
            start_at=datetime(2026, 3, 1, 8, 0), end_at=datetime(2026, 3, 4, 12, 0),
            ends_with_discharge=False, transfer_out_at=datetime(2026, 3, 4, 12, 0),
        ),
        Segment(
            seg_id="S#2", dept_code="0105",
            start_at=datetime(2026, 3, 4, 9, 0), end_at=datetime(2026, 3, 11, 10, 0),
            ends_with_discharge=True, transfer_in_at=datetime(2026, 3, 4, 9, 0),
        ),
    ]


def test_交叉校验合计可计天数与实际天数比对():
    stay = _fraud002_like_stay()
    catalog = load_catalog()
    check = cross_check_transfer(stay, split_stay(stay), catalog.caliber)
    assert check.segment_count == 2
    assert check.total_billable == 10
    assert check.actual_stay_days == 10
    assert check.delta == 0
    assert check.non_overlapping is True and check.has_transfers is True
    assert check.legal_transfer is False  # 差值不大于 0，未触发合法转科放行


def test_互不重叠且差值大于零判合法并写明文案():
    stay = _fraud002_like_stay()
    catalog = load_catalog()
    # count_transfer_day=2：转科当日两科室都计入 → 可计 [4, 7] = 11 > 实际 10，差值 1
    caliber2 = replace(catalog.caliber, count_transfer_day=2)
    check = cross_check_transfer(stay, split_stay(stay), caliber2)
    assert check.total_billable == 11 and check.delta == 1
    assert check.non_overlapping is True and check.legal_transfer is True
    assert check.note == R3_NOTE and "两科室各计一天" in check.note

    # 经引擎出结论时写明「转科当日两科室各计一天」
    catalog2 = replace(catalog, caliber=caliber2)
    verdicts = audit_batch([stay.to_dict()], catalog2)
    v = [x for x in verdicts if x["dept_code"] == "0103"][0]
    assert v["verdict"] == "合规"
    assert "转科当日两科室各计一天" in (v["note"] or "")


def test_真重叠分段不得被R3豁免():
    stay = make_stay(
        "S-OVL", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-04 09:00", "0103", "0105")],
        items=[("ZL0010", "0103", "2026-03-04", 4), ("ZL0010", "0105", "2026-03-08", 7)],
    )
    catalog = load_catalog()
    segments = _overlap_segments()
    assert segments_overlap(segments) is True
    assert r3_exempt_allowed(segments) is False

    check = cross_check_transfer(stay, segments, catalog.caliber)
    assert check.non_overlapping is False
    assert check.legal_transfer is False and check.note is None

    # 转出段可计 3 天、收费 4 天（超 1），窗口含转科日 03-04：正常会被豁免 1 天，但真重叠时不得豁免
    window = build_windows(stay.stay_no, stay.fee_items, segments=segments)[0]
    verdict = evaluate_window(window, stay, catalog, segments=segments)
    assert verdict.verdict == "违规"
    assert verdict.diff_days == 1
    assert verdict.exempted_days == 0
    # 对照：传入非重叠单段（None 视为单段）时同一窗口会被豁免 1 天 → 合规
    control = evaluate_window(window, stay, catalog, segments=None)
    assert control.verdict == "合规" and control.exempted_days == 1


def test_R3合法结论不在误报列表():
    path = os.path.join(PROJECT_ROOT, "reports", "gold-matrix.misses.json")
    result = json.loads(open(path, encoding="utf-8").read())
    assert result["miss_count"] == 0
    assert result["misses"] == []
    false_positives = [
        m for m in result["misses"]
        if m.get("expected_verdict") == "合规" and m.get("actual_verdict") == "违规"
    ]
    assert all("R3" not in json.dumps(m, ensure_ascii=False) for m in false_positives)


def test_合法转科经引擎判合规不判R1():
    catalog = load_catalog()
    verdicts = audit_batch([_fraud002_like_stay().to_dict()], catalog)
    assert len(verdicts) == 1
    v = verdicts[0]
    assert v["verdict"] == "合规"
    assert v["exempted_days"] == 1
    assert v["credibility"] == "derived" and "R3" in (v["derivation"] or "")
    assert "转科当日两科室各计一天" in (v["note"] or "")
