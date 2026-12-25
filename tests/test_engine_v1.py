"""任务 5：口径归一引擎 v1 + 判定内核首版（金标准混淆矩阵三数）。

断言：金标准上 precision ≥ 0.95、recall ≥ 0.85、拒判率 ≤ 0.15；
每条结论都带 row_ref 与 catalog_version；报告三件套落 reports/。
"""

from __future__ import annotations

import json
import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.evaluate import (  # noqa: E402
    evaluate_gold,
    load_gold_cases,
    write_gold_reports,
)


def test_金标准三数达到门槛():
    result = evaluate_gold(load_catalog(), load_gold_cases())
    assert result["total"] == 88
    assert result["precision"] >= 0.95, result
    assert result["recall"] >= 0.85, result
    assert result["reject_rate"] <= 0.15, result
    assert result["thresholds_met"] is True
    assert result["miss_count"] == 0, result["misses"][:5]
    assert result["fp"] == 0
    assert result["tp"] == 44


def test_每条结论带依据行与口径版本():
    result = evaluate_gold(load_catalog(), load_gold_cases())
    cases = load_gold_cases()
    # 重跑单例检查原始结论字段（不仅是评测摘要）
    from fee_audit.engine.evaluate import evaluate_case

    catalog = load_catalog()
    for case in cases:
        item = evaluate_case(catalog, case)
        assert item["actual"] is not None, f"{case['case_id']} 无结论"
        assert item["actual"]["row_ref"], f"{case['case_id']} 缺 row_ref"
        assert item["actual"]["catalog_version"] == "2026-12-01"
        assert all(item["actual"]["row_ref"])
    assert result["confusion"]["违规"]["违规"] == 44
    assert result["confusion"]["合规"]["合规"] == 31
    assert result["confusion"]["不可判定"]["不可判定"] == 13


def test_报告三件套落盘且带三个数字(tmp_path=None):
    result = evaluate_gold(load_catalog(), load_gold_cases())
    paths = write_gold_reports(result)
    for key in ("json", "md", "misses"):
        assert os.path.exists(paths[key])
    data = json.loads(open(paths["json"], encoding="utf-8").read())
    for field in ("precision", "recall", "reject_rate", "confusion", "by_rule", "thresholds_met"):
        assert field in data
    assert data["reject_rate"] == result["reject_rate"]
    md = open(paths["md"], encoding="utf-8").read()
    assert "precision" in md and "recall" in md and "拒判率" in md
    assert "混淆矩阵" in md
    misses = json.loads(open(paths["misses"], encoding="utf-8").read())
    assert misses["miss_count"] == 0 and misses["misses"] == []


def test_按规则拆分覆盖R1_R2_R3():
    result = evaluate_gold(load_catalog(), load_gold_cases())
    assert set(result["by_rule"]) == {"R1", "R2", "R3"}
    assert result["by_rule"]["R1"]["missed"] == 0
    assert result["by_rule"]["R2"]["missed"] == 0
    assert result["by_rule"]["R3"]["missed"] == 0
