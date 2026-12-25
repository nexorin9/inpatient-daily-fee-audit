"""任务 10：归一引擎边界五 —— count_discharge_day / count_op_day 口径取值。"""

from __future__ import annotations

import os
import sys
from dataclasses import replace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_stay  # noqa: E402
from helpers import make_stay  # noqa: E402


def _catalog_with(**caliber_kwargs):
    catalog = load_catalog()
    return replace(catalog, caliber=replace(catalog.caliber, **caliber_kwargs))


def test_count_discharge_day两个取值结论随之变化():
    catalog = load_catalog()
    # 03-01 08:00 入院 / 03-05 09:00 出院（日期差 4，日历含 5 天），计费 5 天
    stay = make_stay("C1", "2026-03-01 08:00", "2026-03-05 09:00", 4,
                     items=[("ZL0010", "0103", "2026-03-03", 5)])
    v_false = audit_stay(stay, catalog)[0]
    v_true = audit_stay(stay, _catalog_with(count_discharge_day=True))[0]
    assert v_false.verdict == "违规" and v_false.billable_days == 4 and v_false.diff_days == 1
    assert v_true.verdict == "合规" and v_true.billable_days == 5 and v_true.diff_days == 0
    assert v_false.catalog_version == v_true.catalog_version == "2026-12-01"


def test_count_op_day两个取值结论随之变化():
    catalog = load_catalog()
    # 手术日恰逢出院日 03-03：count_op_day=true 时计入（可计 3），false 时按出院日不计（可计 2）
    stay = make_stay("C2", "2026-03-01 08:00", "2026-03-03 10:00", 2,
                     items=[("ZL0010", "0103", "2026-03-02", 3)],
                     op_dates=["2026-03-03"])
    v_true = audit_stay(stay, catalog)[0]
    v_false = audit_stay(stay, _catalog_with(count_op_day=False))[0]
    assert v_true.verdict == "合规" and v_true.billable_days == 3
    assert v_false.verdict == "违规" and v_false.billable_days == 2 and v_false.diff_days == 1


def test_组合取值可独立变化且都写口径版本():
    stay = make_stay("C3", "2026-03-01 08:00", "2026-03-05 09:00", 4,
                     items=[("ZL0010", "0103", "2026-03-03", 5)],
                     op_dates=["2026-03-05"])
    combos = [
        ({"count_discharge_day": False, "count_op_day": False}, 4, "违规"),
        ({"count_discharge_day": False, "count_op_day": True}, 5, "合规"),
        ({"count_discharge_day": True, "count_op_day": False}, 5, "合规"),
        ({"count_discharge_day": True, "count_op_day": True}, 5, "合规"),
    ]
    for kwargs, billable, verdict in combos:
        result = audit_stay(stay, _catalog_with(**kwargs))[0]
        assert result.billable_days == billable, (kwargs, result)
        assert result.verdict == verdict, (kwargs, result)
        assert result.catalog_version == "2026-12-01"


def test_口径为空时undetermined不兜底():
    catalog = load_catalog()
    stay = make_stay("C4", "2026-03-01 08:00", "2026-03-05 09:00", 4,
                     items=[("ZL0010", "0103", "2026-03-03", 5)])
    for key in ("count_discharge_day", "count_op_day"):
        bad = replace(catalog, caliber=replace(catalog.caliber, **{key: None}))
        verdict = audit_stay(stay, bad)[0]
        assert verdict.verdict == "不可判定"
        assert verdict.reject_reason.startswith("口径未配置")
        assert key in verdict.reject_reason
        assert verdict.diff_days is None and verdict.billable_days is None


def test_金标准出院当日与手术日用例一致():
    from fee_audit.engine.evaluate import evaluate_case, load_gold_cases

    catalog = load_catalog()
    cases = [c for c in load_gold_cases() if ("出院当日" in c["title"] or "手术日" in c["title"])]
    assert len(cases) >= 8
    for case in cases:
        item = evaluate_case(catalog, case)
        assert item["passed"], (case["case_id"], item["mismatches"])
