"""任务 26：规模与复算验收（≥2000 笔耗时/峰值内存、replay 复现、幂等、断点续跑）。"""

from __future__ import annotations

import json
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRESS_DIR = os.path.join(PROJECT_ROOT, "tests", "stress")
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, STRESS_DIR)

import scale_acceptance  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.report.batch_runner import BatchRunError, run_batch  # noqa: E402


def test_两千笔批次耗时峰值replay幂等续跑全部过关(tmp_path):
    summary = scale_acceptance.run_acceptance(2000, 20261215, tmp_path / "scale.json")
    assert summary["stay_count"] == 2000
    assert summary["verdict_count"] == summary["conclusion_keys"] == 3140
    assert summary["verdict_count"] >= summary["stay_count"]
    assert summary["elapsed_sec"] > 0 and summary["elapsed_sec"] < 60
    assert summary["peak_memory_kb"] > 0
    assert summary["acceptance_line"].startswith("2000 笔耗时 ")
    assert "峰值内存" in summary["acceptance_line"]
    assert summary["verdict_distribution"] == {"违规": 372, "合规": 2531, "不可判定": 237}

    replay = summary["replay"]
    assert replay["equal"] is True and replay["runs"] == 2
    assert replay["stored_count"] == replay["recomputed_count"] == 3140
    assert replay["diffs_1"] == [] and replay["diffs_2"] == []

    dup = summary["duplicate_delivery"]
    assert dup["duplicate_delivery"] is True and dup["processed_this_run"] == 0
    assert dup["conclusion_unchanged"] is True and dup["idempotent"] is True
    assert dup["tickets_created"] == 0 and dup["writeback_count"] == 0

    resume = summary["resume"]
    assert resume["ok"] is True
    assert resume["checkpoint_lines_after_failure"] == 300
    assert resume["resumed_from"] == 300 and resume["processed_this_run"] == 1700
    assert resume["conclusion_equal_to_full_run"] is True
    assert resume["checkpoint_cleaned"] is True
    assert summary["gate_passed"] is True
    # 仓库 reports/scale-acceptance.json 已由验收脚本落盘
    repo = json.loads(open(os.path.join(PROJECT_ROOT, "reports", "scale-acceptance.json"), encoding="utf-8").read())
    assert repo["gate_passed"] is True and repo["stay_count"] >= 2000
    assert summary["repro_command"] == "python tests/stress/scale_acceptance.py"


def test_检查点半行容错且续跑不重复产出(tmp_path):
    batch = os.path.join(PROJECT_ROOT, "tests", "samples", "batch_20260315")
    catalog = load_catalog()
    out = tmp_path / "out"
    try:
        run_batch(batch, out, catalog, batch_id="b", fail_after=2, measure=False, durable=False)
    except BatchRunError:
        pass
    ckpt = out / "b" / "checkpoint.jsonl"
    lines = [ln for ln in ckpt.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    # 模拟崩溃留下的半行
    with open(ckpt, "a", encoding="utf-8") as f:
        f.write('{"stay_no": "S2026-0003", "verdicts": [')
    resumed = run_batch(batch, out, catalog, batch_id="b", measure=False, durable=False)
    assert resumed.resumed_from == 2
    assert resumed.processed_this_run == resumed.stay_count - 2
    conclusion = json.loads(open(resumed.conclusion_path, encoding="utf-8").read())
    assert len(conclusion) == resumed.verdict_count
    assert len(conclusion) == len(set(conclusion))
    assert not ckpt.exists()
