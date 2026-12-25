"""任务 12：归一引擎边界七 —— 窗口归属失败（科室缺失 / 归属歧义）→ 拒判。"""

from __future__ import annotations

import os
import re
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_stay  # noqa: E402
from fee_audit.normalize.item_windows import build_windows  # noqa: E402
from fee_audit.normalize.stay_segments import split_stay  # noqa: E402
from helpers import make_stay  # noqa: E402


def test_费用缺科室时不走当前科室兜底():
    stay = make_stay("W1", "2026-03-01 08:00", "2026-03-11 10:00", 10,
                     dept_path=["0103"],
                     items=[("ZL0010", "", "2026-03-05", 12)])
    windows = build_windows(stay.stay_no, stay.fee_items, segments=split_stay(stay))
    assert len(windows) == 1
    assert windows[0].segment is None
    assert windows[0].ambiguous_reason.startswith("缺少科室归属字段")
    verdict = audit_stay(stay, load_catalog())[0]
    assert verdict.verdict == "不可判定"
    assert verdict.reject_reason.startswith("缺少科室归属字段")
    assert "费用行无科室编码" in verdict.reject_reason


def test_费用科室不在住院段内同样拒判():
    stay = make_stay("W2", "2026-03-01 08:00", "2026-03-11 10:00", 10,
                     dept_path=["0103"],
                     items=[("ZL0010", "0999", "2026-03-05", 12)])
    verdict = audit_stay(stay, load_catalog())[0]
    assert verdict.verdict == "不可判定"
    assert verdict.reject_reason.startswith("缺少科室归属字段")
    assert "不在住院科室路径内" in verdict.reject_reason


def test_一费用科室对多段歧义拒判并说明歧义():
    stay = make_stay("W3", "2026-03-01 08:00", "2026-03-11 10:00", 10,
                     dept_path=["0103", "0105", "0103"],
                     transfers=[("2026-03-04 09:00", "0103", "0105"),
                                ("2026-03-07 09:00", "0105", "0103")],
                     items=[("ZL0010", "0103", "2026-03-05", 12)])
    verdict = audit_stay(stay, load_catalog())[0]
    assert verdict.verdict == "不可判定"
    assert verdict.reject_reason.startswith("实体绑定歧义")
    assert verdict.diff_days is None and verdict.billable_days is None


def test_归属失败结论明确拒判而不是违规或合规():
    for stay in (
        make_stay("W4", "2026-03-01 08:00", "2026-03-11 10:00", 10,
                  items=[("ZL0010", "", "2026-03-05", 99)]),
        make_stay("W5", "2026-03-01 08:00", "2026-03-11 10:00", 10,
                  dept_path=["0103", "0105", "0103"],
                  transfers=[("2026-03-04 09:00", "0103", "0105"),
                             ("2026-03-07 09:00", "0105", "0103")],
                  items=[("ZL0010", "0103", "2026-03-05", 99)]),
    ):
        verdict = audit_stay(stay, load_catalog())[0]
        assert verdict.verdict == "不可判定"
        assert verdict.verdict not in ("违规", "合规")
        assert verdict.flags == ()


def test_窗口归属代码不使用患者当前科室兜底():
    """代码检索 + 行为断言：item_windows / rules 不做「取 dept_path 最后一个科室」兜底。"""
    files = [
        os.path.join(PROJECT_ROOT, "fee_audit", "normalize", "item_windows.py"),
        os.path.join(PROJECT_ROOT, "fee_audit", "engine", "rules.py"),
        os.path.join(PROJECT_ROOT, "fee_audit", "engine", "audit.py"),
    ]
    for path in files:
        src = open(path, encoding="utf-8").read()
        assert "dept_path[-1]" not in src
        assert "dept_path[0]" not in src.replace("stay.dept_path[0] if stay.dept_path else \"\"", "")
    # 行为：即使住院有唯一当前科室，缺失科室的费用也绝不落到该段
    stay = make_stay("W6", "2026-03-01 08:00", "2026-03-11 10:00", 10,
                     dept_path=["0103"], items=[("ZL0010", "", "2026-03-05", 12)])
    assert audit_stay(stay, load_catalog())[0].verdict == "不可判定"


def test_金标准缺科室与歧义负样本一致():
    from fee_audit.engine.evaluate import evaluate_case, load_gold_cases

    catalog = load_catalog()
    cases = [c for c in load_gold_cases()
             if c.get("expected_reject_prefix") in ("缺少科室归属字段", "实体绑定歧义")]
    assert len(cases) == 3
    for case in cases:
        item = evaluate_case(catalog, case)
        assert item["passed"], (case["case_id"], item["mismatches"])
