"""任务 8：归一引擎边界三 —— 转科当日两科室各计一天（合法负样本原型）。"""

from __future__ import annotations

import json
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.adapters.base import StayRecord  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from helpers import make_stay  # noqa: E402


def _fraud002_like_stay():
    """转科当日两科室各计 1 天：转出段计 4（可计 3），转入段计 7（可计 7）。"""
    return make_stay(
        "S-F002", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-04 09:00", "0103", "0105")],
        items=[
            ("ZL0010", "0103", "2026-03-04", 4),
            ("ZL0010", "0105", "2026-03-08", 7),
        ],
    )


def test_转科当日两科室各计一天判合法不判R1():
    verdicts = audit_batch([_fraud002_like_stay().to_dict()], load_catalog())
    assert len(verdicts) == 1
    verdict = verdicts[0]
    assert verdict["verdict"] == "合规"
    assert verdict["rule_id"] == "R1"
    assert verdict["diff_days"] == 0
    assert verdict["exempted_days"] == 1
    assert "转科当日" in (verdict["note"] or "")
    assert "两科室各计一天" in (verdict["note"] or "")


def test_与fraud_002结论一致():
    from fee_audit.engine.evaluate import evaluate_case, load_gold_cases

    cases = [c for c in load_gold_cases() if c["source"].endswith("#fraud-002")]
    assert len(cases) == 1
    item = evaluate_case(load_catalog(), cases[0])
    assert item["passed"]
    assert item["actual_verdict"] == "合规"
    assert item["actual"]["exempted_days"] == 1


def test_该形态不在误判清单的误报列表():
    result = json.loads(open(os.path.join(PROJECT_ROOT, "reports", "gold-matrix.misses.json"),
                             encoding="utf-8").read())
    false_positives = [m for m in result["misses"] if m["expected_verdict"] == "合规"
                       and m["actual_verdict"] == "违规"]
    assert false_positives == []
    assert not any("fraud-002" in m["title"] or "转科当日" in m["title"] for m in false_positives)


def test_朴素标量比较在该样本上会误判():
    """作为任务 23 benchmark 的对照锚点：sum(billed) > actual 会把合法转科误报为违规。"""
    stay = _fraud002_like_stay()
    total_billed = sum(item.billed_qty for item in stay.fee_items if item.item_code == "ZL0010")
    assert total_billed == 11
    assert total_billed > stay.actual_stay_days  # 11 > 10 → 朴素基线判违规
    # 引擎判定为合规（同一输入）
    verdict = audit_batch([stay.to_dict()], load_catalog())[0]
    assert verdict["verdict"] == "合规"


def test_转科两段合计等于实际住院天数():
    from fee_audit.normalize.caliber import segment_billable_days
    from fee_audit.normalize.stay_segments import split_stay

    stay = _fraud002_like_stay()
    segments = split_stay(stay)
    billables = [segment_billable_days(s, load_catalog().caliber, op_dates=stay.op_dates) for s in segments]
    assert billables == [3, 7]
    assert sum(billables) == stay.actual_stay_days == 10
