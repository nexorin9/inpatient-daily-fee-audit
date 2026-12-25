"""任务 23：反例 benchmark —— 朴素标量基线 vs 区间包含引擎。"""

from __future__ import annotations

import json
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BENCH_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "bench")
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, BENCH_DIR)

from baseline_scalar import baseline_verdict, benchmark_cases, fraud002_sibling_case, sum_daily_billed  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.benchmark import (  # noqa: E402
    ENGINE_PRECISION_MIN,
    REPRO_COMMAND,
    run_benchmark,
    write_bench_reports,
)
from fee_audit.engine.evaluate import load_gold_cases  # noqa: E402


def _run():
    catalog = load_catalog()
    cases = benchmark_cases()
    return catalog, cases, run_benchmark(catalog, cases, baseline_verdict)


def test_基线定义是不看分段的标量比较():
    catalog = load_catalog()
    cases = {c["case_id"]: c for c in load_gold_cases()}
    fraud002 = fraud002_sibling_case()
    # 转科当日两科室各计一天：4 + 7 = 11 > 实际 10 → 朴素基线判违规（误报）
    assert sum_daily_billed(fraud002, catalog.daily_items) == 11
    assert baseline_verdict(fraud002, catalog) == "违规"
    # 非按日项目不计入基线
    r2_case = cases["gold-022"]  # qc-004，仅血液透析费 1 次，无按日项目
    assert sum_daily_billed(r2_case, catalog.daily_items) == 0
    assert baseline_verdict(r2_case, catalog) == "合规"


def test_两组三数与混淆矩阵差分():
    catalog, cases, result = _run()
    engine, base = result["engine"], result["baseline"]
    assert engine["total"] == base["total"] == len(cases) == 89
    assert engine["precision"] == 1.0 and engine["recall"] == 1.0 and engine["fp"] == 0
    assert base["fp"] > 0 and base["fn"] > 0
    assert base["precision"] < engine["precision"]
    assert base["recall"] < engine["recall"]
    assert base["reject_rate"] == 0.0 and engine["reject_rate"] == round(13 / 89, 6)
    # 差分键指向基线多判的违规（期望非违规 → 实际违规）
    diff = result["confusion_diff_baseline_minus_engine"]
    assert diff.get("合规->违规", 0) > 0
    assert diff.get("违规->合规", 0) > 0
    assert result["precision_gap"] == round(engine["precision"] - base["precision"], 6)
    assert result["gate_passed"] is True


def test_点名差在哪条规则与样本():
    _, _, result = _run()
    fp = result["baseline_false_positives"]
    # 被基线误判为违规而引擎判合法的样本必须包含 fraud-002 同族（转科当日两科室各计一天）
    fraud002_fp = [x for x in fp if x["case_id"] == "bench-fraud002-sibling"]
    assert len(fraud002_fp) == 1
    assert len([x for x in fp if x["expected_verdict"] == "合规"]) == 3
    assert fraud002_fp[0]["expected_verdict"] == "合规"
    assert fraud002_fp[0]["engine_verdict"] == "合规"
    assert fraud002_fp[0]["engine_exempted_days"] == 1
    assert all(x["engine_verdict"] != "违规" for x in fp)
    # 引擎多认出的越界样本（基线漏判，无按日项目）必须包含 qc-004
    missed = result["baseline_missed_violations"]
    qc004 = [x for x in missed if x["source"].endswith("#qc-004")]
    assert len(qc004) == 1 and qc004[0]["engine_verdict"] == "违规"
    assert all(x["baseline_verdict"] != "违规" for x in missed)
    assert any(x["source"].endswith("#qc-004") for x in result["engine_only_violations"])
    assert result["baseline_only_violations"] == []


def test_门槛与报告落盘(tmp_path):
    _, _, result = _run()
    assert result["engine"]["precision"] >= ENGINE_PRECISION_MIN >= 0.95
    assert result["baseline"]["precision"] < result["engine"]["precision"]
    assert result["gate_passed"] is True
    paths = write_bench_reports(result, out_dir=tmp_path)
    saved = json.loads(open(paths["json"], encoding="utf-8").read())
    assert saved["engine"]["precision"] == 1.0 and saved["gate_passed"] is True
    assert saved["repro_command"] == REPRO_COMMAND
    md = open(paths["md"], encoding="utf-8").read()
    assert "复现命令" in md and REPRO_COMMAND in md
    assert "fraud-002" in md or "转科当日" in md
    # 仓库内 reports/ 也已由 tests/bench/baseline_scalar.py 落盘
    repo_json = os.path.join(PROJECT_ROOT, "reports", "bench-baseline-vs-engine.json")
    repo_md = os.path.join(PROJECT_ROOT, "reports", "bench-baseline-vs-engine.md")
    assert os.path.exists(repo_json) and os.path.exists(repo_md)
    repo = json.loads(open(repo_json, encoding="utf-8").read())
    assert repo["engine"]["precision"] == 1.0 and repo["baseline"]["precision"] < 1.0
