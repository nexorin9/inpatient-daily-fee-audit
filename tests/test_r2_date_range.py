"""任务 15：R2 费用日期越界 + 一次性补传加权标记。"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.evaluate import evaluate_case, load_gold_cases  # noqa: E402
from helpers import make_stay  # noqa: E402


def _stay_with_items(items):
    # 住院 2026-03-01 08:00 ~ 2026-03-10 09:00
    return make_stay(
        "S-R2", "2026-03-01 08:00", "2026-03-10 09:00", 9,
        dept_path=["0103"],
        items=items,
        stay_row_ref="csv:settlement_list!N3",
    )


def test_费用日期晚于出院日或早于入院日判违规():
    catalog = load_catalog()
    for fee_date in ("2026-03-15", "2026-02-25"):
        stay = _stay_with_items([("HX0030", "0103", fee_date, 1, "csv:daily_fee_detail!E4")])
        verdict = audit_batch([stay.to_dict()], catalog)[0]
        assert verdict["verdict"] == "违规"
        assert verdict["rule_id"] == "R2"
        assert verdict["basis_ref"] and "§4" in verdict["basis_ref"] and "费用日期" in verdict["basis_ref"]
        assert verdict["reject_reason"] is None
        assert verdict["diff_days"] is None
        # 越界行的 row_ref + 住院行 row_ref
        assert "csv:daily_fee_detail!E4" in verdict["row_ref"]
        assert "csv:settlement_list!N3" in verdict["row_ref"]
        assert fee_date in verdict["note"]


def test_费用日期在住院区间内不产生R2():
    catalog = load_catalog()
    # 诊察费不在按日目录、日期在区间内 → 不参与核查，无结论
    stay = _stay_with_items([("JC0020", "0103", "2026-03-05", 1)])
    assert audit_batch([stay.to_dict()], catalog) == []
    # 边界日 03-01 / 03-10 在区间内
    for fee_date in ("2026-03-01", "2026-03-10"):
        stay = _stay_with_items([("HX0030", "0103", fee_date, 1)])
        assert audit_batch([stay.to_dict()], catalog) == []


def test_同项目多行集中出院后追加一次性补传标记():
    catalog = load_catalog()
    stay = _stay_with_items([
        ("HX0030", "0103", "2026-03-12", 1, "csv:daily_fee_detail!E1"),
        ("HX0030", "0103", "2026-03-13", 1, "csv:daily_fee_detail!E2"),
    ])
    verdict = audit_batch([stay.to_dict()], catalog)[0]
    assert verdict["verdict"] == "违规"
    assert verdict["rule_id"] == "R2"
    assert verdict["flags"] == ["一次性补传"]
    # 两条越界行都在 row_ref 里
    assert {"csv:daily_fee_detail!E1", "csv:daily_fee_detail!E2"} <= set(verdict["row_ref"])
    # 标记不作违规定性：不产生额外 diff_days，也不产生额外结论
    assert verdict["diff_days"] is None and verdict["billed_days"] == 2
    assert len(audit_batch([stay.to_dict()], catalog)) == 1


def test_出院后单行数量为1不追加补传标记():
    catalog = load_catalog()
    stay = _stay_with_items([("HX0030", "0103", "2026-03-12", 1)])
    verdict = audit_batch([stay.to_dict()], catalog)[0]
    assert verdict["verdict"] == "违规" and verdict["rule_id"] == "R2"
    assert verdict["flags"] == []


def test_出院后单行数量大于等于2追加补传标记():
    catalog = load_catalog()
    stay = _stay_with_items([("JC0020", "0103", "2026-03-13", 3)])
    verdict = audit_batch([stay.to_dict()], catalog)[0]
    assert verdict["rule_id"] == "R2"
    assert verdict["flags"] == ["一次性补传"]


def test_按日项目日期越界且数量未超按R2判违规():
    catalog = load_catalog()
    # 床位费只计 1 天（未超可计天数），但日期 03-12 越界 → R2 违规而不是 R1
    stay = _stay_with_items([("ZL0010", "0103", "2026-03-12", 1)])
    verdict = audit_batch([stay.to_dict()], catalog)[0]
    assert verdict["verdict"] == "违规"
    assert verdict["rule_id"] == "R2"
    assert verdict["flags"] == []


def test_R2金标准用例全部一致():
    catalog = load_catalog()
    cases = [c for c in load_gold_cases() if c.get("rule_id") == "R2"]
    assert len(cases) == 11
    for case in cases:
        result = evaluate_case(catalog, case)
        assert result["passed"], (case["case_id"], result)
        assert result["actual_verdict"] == case["expected_verdict"]
        if case.get("expected_flags"):
            assert result["actual"]["flags"] == case["expected_flags"], case["case_id"]
