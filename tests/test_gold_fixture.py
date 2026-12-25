"""任务 4：金标准夹具契约测试。

断言：≥60 例、负样本 ≥50%、应判不出 ≥12、应判错（合法负样本）≥18、
官方种子来源齐全、字段齐全、双人标注记录在场、与 tests/stress 物理隔离、
编写脚本不引用判定引擎（防自证循环）。
"""

from __future__ import annotations

import json
import os
import re
from collections import Counter

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GOLD_DIR = os.path.join(PROJECT_ROOT, "tests", "gold")
CASES_FILE = os.path.join(GOLD_DIR, "cases.json")

REQUIRED_FIELDS = (
    "case_id",
    "input",
    "expected_verdict",
    "expected_basis",
    "is_negative",
    "source",
    "annotator",
    "rule_id",
)
VALID_VERDICTS = {"违规", "合规", "不可判定"}


def _load():
    with open(CASES_FILE, encoding="utf-8") as f:
        return json.load(f)


def test_金标准文件存在且规模达标():
    cases = _load()
    assert len(cases) >= 60
    assert len(cases) == 88


def test_每条字段齐全且case_id唯一():
    cases = _load()
    ids = [c["case_id"] for c in cases]
    assert len(set(ids)) == len(ids)
    for case in cases:
        for field in REQUIRED_FIELDS:
            assert field in case, f"{case.get('case_id')} 缺少字段 {field}"
        assert case["expected_verdict"] in VALID_VERDICTS
        assert isinstance(case["is_negative"], bool)
        assert case["expected_verdict"] != "违规" or case["is_negative"] is False
        assert case["expected_verdict"] == "违规" or case["is_negative"] is True
        assert case["expected_basis"].strip()
        assert "收费处日结岗" in case["annotator"] and "医保办结算审核岗" in case["annotator"]
        inp = case["input"]
        for key in ("stay_no", "in_at", "out_at", "actual_stay_days", "fee_items"):
            assert key in inp, f"{case['case_id']} input 缺少 {key}"
        assert inp["fee_items"], f"{case['case_id']} 没有费用明细"
        assert case["expected_key"].startswith(inp["stay_no"] + "+")


def test_负样本占比不低于一半():
    cases = _load()
    negatives = [c for c in cases if c["is_negative"]]
    assert len(negatives) / len(cases) >= 0.5
    assert len(negatives) == 44


def test_应判不出与应判错数量达标():
    cases = _load()
    undetermined = [c for c in cases if c["expected_verdict"] == "不可判定"]
    compliant = [c for c in cases if c["expected_verdict"] == "合规"]
    assert len(undetermined) >= 12, f"应判不出只有 {len(undetermined)} 例"
    assert len(compliant) >= 18, f"应判错（合法）只有 {len(compliant)} 例"
    # 应判不出的四类原因均覆盖
    prefixes = Counter(c.get("expected_reject_prefix") for c in undetermined)
    assert prefixes["来源部分缺失"] >= 5
    assert prefixes["口径未配置"] >= 4
    assert prefixes["缺少科室归属字段"] >= 2
    assert prefixes["实体绑定歧义"] >= 1


def test_三类官方种子均已收录并标明来源():
    cases = _load()
    by_source = {c["source"]: c for c in cases}
    fraud004 = by_source["domain/cases/fraud_review_cases.json#fraud-004"]
    assert fraud004["expected_verdict"] == "违规" and fraud004["is_negative"] is False
    fraud002 = by_source["domain/cases/fraud_review_cases.json#fraud-002"]
    assert fraud002["expected_verdict"] == "合规" and fraud002["is_negative"] is True
    assert fraud002["rule_id"] == "R3"
    qc004 = by_source["domain/cases/settlement_qc_cases.json#qc-004"]
    assert qc004["expected_verdict"] == "违规" and qc004["is_negative"] is False
    assert "§3.3" in fraud004["expected_basis"]
    assert "§3.1" in fraud002["expected_basis"]
    assert "§4" in qc004["expected_basis"]


def test_负样本覆盖转科双计与跨零点等关键合法形态():
    cases = _load()
    titles = " ".join(c["title"] for c in cases if c["is_negative"])
    for needle in ("转科", "跨零点", "手术日", "出院当日不计", "缺失", "口径"):
        assert needle in titles, f"负样本未覆盖 {needle}"


def test_金标准与压力集物理隔离():
    cases = _load()
    for case in cases:
        assert "stress" not in case["source"].lower()
    gold_files = os.listdir(GOLD_DIR)
    assert not any("stress" in name.lower() for name in gold_files)


def test_编写脚本不引用判定引擎防自证循环():
    src = open(os.path.join(GOLD_DIR, "_author_fixture.py"), encoding="utf-8").read()
    assert not re.search(r"^\s*(from|import)\s+fee_audit", src, flags=re.M)
    assert "audit_stay" not in src and "audit_batch" not in src and "evaluate_window" not in src
    # 编写脚本可重复执行且产物确定（同输入字节一致）
    import subprocess
    import sys

    before = open(CASES_FILE, "rb").read()
    subprocess.run([sys.executable, os.path.join(GOLD_DIR, "_author_fixture.py")],
                   check=True, cwd=PROJECT_ROOT)
    after = open(CASES_FILE, "rb").read()
    assert before == after
