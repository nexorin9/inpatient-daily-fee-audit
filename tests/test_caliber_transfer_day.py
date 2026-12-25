"""任务 11：归一引擎边界六 —— count_transfer_day 与缺参 → undetermined。"""

from __future__ import annotations

import os
import sys
from dataclasses import replace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_stay  # noqa: E402
from fee_audit.normalize.caliber import segment_billable_days  # noqa: E402
from fee_audit.normalize.stay_segments import split_stay  # noqa: E402
from helpers import make_stay  # noqa: E402


def _transfer_stay(billed_dept: str, billed: int):
    return make_stay(
        "CT1", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-04 09:00", "0103", "0105")],
        items=[("ZL0010", billed_dept, "2026-03-04", billed)],
    )


def test_count_transfer_day三个取值分支():
    catalog = load_catalog()
    stay = _transfer_stay("0103", 4)
    segments = split_stay(stay)
    expected = {0: [3, 6], 1: [3, 7], 2: [4, 7]}
    for value, pair in expected.items():
        caliber = replace(catalog.caliber, count_transfer_day=value)
        actual = [segment_billable_days(s, caliber, op_dates=stay.op_dates) for s in segments]
        assert actual == pair, (value, actual)
    # 计费 4 天：值 2 时合规、值 1 时豁免 1 天合规、值 0 时超计 1 天违规
    verdicts = {}
    for value in (0, 1, 2):
        cat = replace(catalog, caliber=replace(catalog.caliber, count_transfer_day=value))
        verdicts[value] = audit_stay(stay, cat)[0]
    assert verdicts[0].verdict == "违规" and verdicts[0].diff_days == 1
    assert verdicts[1].verdict == "合规" and verdicts[1].exempted_days == 1
    assert verdicts[2].verdict == "合规" and verdicts[2].billable_days == 4


def test_缺count_transfer_day参数一律undetermined():
    catalog = load_catalog()
    bad = replace(catalog, caliber=replace(catalog.caliber, count_transfer_day=None))
    # 即使费用数字看起来明显超计，也不得猜默认值判违规
    for billed in (1, 4, 99):
        verdict = audit_stay(_transfer_stay("0103", billed), bad)[0]
        assert verdict.verdict == "不可判定"
        assert verdict.reject_reason.startswith("口径未配置")
        assert "count_transfer_day" in verdict.reject_reason
        assert verdict.diff_days is None and verdict.billable_days is None
        assert verdict.rule_id == "R1"
        # 不得携带违规标签 / 标记，也不得被当作合规
        assert verdict.flags == ()
        assert verdict.verdict != "合规" and verdict.verdict != "违规"


def test_金标准缺count_transfer_day负样本一致():
    from fee_audit.engine.evaluate import evaluate_case, load_gold_cases

    cases = [c for c in load_gold_cases()
             if c["input"].get("caliber_override") == {"count_transfer_day": None}]
    assert len(cases) == 1
    item = evaluate_case(load_catalog(), cases[0])
    assert item["passed"]
    assert item["actual"]["verdict"] == "不可判定"
    assert item["actual"]["reject_reason"].startswith("口径未配置")
