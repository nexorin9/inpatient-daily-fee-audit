"""任务 14：R1 按日计费超天数区间包含算子（billed_days(Window) > billable_days(StaySeg)）。"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.evaluate import evaluate_case, load_gold_cases  # noqa: E402
from fee_audit.engine.rules import evaluate_window  # noqa: E402
from fee_audit.normalize.item_windows import build_windows  # noqa: E402
from fee_audit.normalize.stay_segments import split_stay  # noqa: E402
from helpers import make_stay  # noqa: E402


def _single_dept_stay(billed: int, *, fee_date: str = "2026-03-05"):
    """住院 03-02 08:00 ~ 03-11 09:00，实际 9 天，00:00 口径且出院日不计 → 可计 9 天。"""
    return make_stay(
        "S-R1", "2026-03-02 08:00", "2026-03-11 09:00", 9,
        dept_path=["0103"],
        items=[("ZL0010", "0103", fee_date, billed, "csv:daily_fee_detail!E7")],
        stay_row_ref="csv:settlement_list!N2",
    )


def test_收费天数大于可计天数判违规():
    catalog = load_catalog()
    verdict = audit_batch([_single_dept_stay(12).to_dict()], catalog)[0]
    assert verdict["verdict"] == "违规"
    assert verdict["rule_id"] == "R1"
    assert verdict["billed_days"] == 12
    assert verdict["billable_days"] == 9
    assert verdict["diff_days"] == 3
    assert verdict["reject_reason"] is None


def test_收费等于或小于可计天数判合规():
    catalog = load_catalog()
    for billed in (9, 7):
        verdict = audit_batch([_single_dept_stay(billed).to_dict()], catalog)[0]
        assert verdict["verdict"] == "合规", billed
        assert verdict["rule_id"] == "R1"
        assert verdict["billed_days"] == billed
        assert verdict["billable_days"] == 9
        assert verdict["diff_days"] == 0


def test_R1结论带rule_id_basis_ref与两段row_ref():
    catalog = load_catalog()
    stay = _single_dept_stay(12)
    segments = split_stay(stay)
    window = build_windows(stay.stay_no, stay.fee_items, segments=segments)[0]
    verdict = evaluate_window(window, stay, catalog, segments=segments)
    assert verdict.rule_id == "R1"
    assert verdict.basis_ref and "§3.3" in verdict.basis_ref and "超标准收费" in verdict.basis_ref
    # 两段 row_ref：费用行 + 住院天数行
    assert verdict.row_ref == ("csv:daily_fee_detail!E7", "csv:settlement_list!N2")
    assert verdict.catalog_version == catalog.catalog_version


def test_窗口越出住院段边界由R2处理而不是R1():
    catalog = load_catalog()
    # 天数没超（只计 2 天），但费用日期 03-20 已越出住院区间 03-02~03-11
    stay = _single_dept_stay(2, fee_date="2026-03-20")
    verdict = audit_batch([stay.to_dict()], catalog)[0]
    assert verdict["verdict"] == "违规"
    assert verdict["rule_id"] == "R2"
    assert verdict["diff_days"] is None
    assert "03-20" in verdict["note"]


def test_分段归属各自比较天数():
    catalog = load_catalog()
    # 两段：转出段 0103（03-01~03-04，可计 3），转入段 0105（03-04~03-11，可计 7）
    stay = make_stay(
        "S-R1T", "2026-03-01 08:00", "2026-03-11 10:00", 10,
        dept_path=["0103", "0105"],
        transfers=[("2026-03-04 09:00", "0103", "0105")],
        items=[
            ("ZL0010", "0103", "2026-03-04", 4),  # 转出段超 1 天 → R3 豁免 1 天 → 合规
            ("HL0040", "0105", "2026-03-08", 9),  # 转入段可计 7，超 2 天 → 违规
        ],
    )
    verdicts = {v["item_code"]: v for v in audit_batch([stay.to_dict()], catalog)}
    assert verdicts["ZL0010"]["verdict"] == "合规"
    assert verdicts["ZL0010"]["exempted_days"] == 1
    assert verdicts["HL0040"]["verdict"] == "违规"
    assert verdicts["HL0040"]["rule_id"] == "R1"
    assert verdicts["HL0040"]["billed_days"] == 9
    assert verdicts["HL0040"]["billable_days"] == 7
    assert verdicts["HL0040"]["diff_days"] == 2


def test_fraud_004同族正样本判违规且与金标准一致():
    catalog = load_catalog()
    cases = [c for c in load_gold_cases() if "fraud-004" in c["source"] and c["expected_verdict"] == "违规"]
    assert cases, "缺少 fraud-004 正样本"
    for case in cases:
        result = evaluate_case(catalog, case)
        assert result["passed"], result
        assert result["actual_verdict"] == "违规"
        assert result["actual"]["rule_id"] == "R1"
        assert result["actual"]["diff_days"] == case["expected_diff_days"]
        assert result["actual"]["billed_days"] > result["actual"]["billable_days"]
