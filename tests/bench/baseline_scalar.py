"""反例基线：朴素标量比较判定器（只作 benchmark 对照，不是产品判定路径）。

口径：把一次住院内所有「按日计费项目」的收费天数直接相加（不看分段、不看口径、不做拒判），
``sum(billed_days) > actual_stay_days`` 即判违规，否则判合规。
"""

from __future__ import annotations

import os
import sys
from typing import Any

_BENCH_DIR = os.path.dirname(os.path.abspath(__file__))
_PROJECT_ROOT = os.path.dirname(os.path.dirname(_BENCH_DIR))
if _PROJECT_ROOT not in sys.path:
    sys.path.insert(0, _PROJECT_ROOT)


def sum_daily_billed(case: dict[str, Any], daily_items: dict[str, str]) -> int:
    """朴素基线：住院内按日项目收费天数直接求和（不分科室/段）。"""
    return sum(
        int(item.get("billed_qty") or 0)
        for item in case["input"].get("fee_items", [])
        if item.get("item_code") in daily_items
    )


def baseline_verdict(case: dict[str, Any], catalog: Any) -> str:
    """返回「违规」或「合规」；基线不做拒判（这正是它误报的来源）。"""
    total_billed = sum_daily_billed(case, catalog.daily_items)
    actual = int(case["input"].get("actual_stay_days") or 0)
    return "违规" if total_billed > actual else "合规"


def fraud002_sibling_case() -> dict[str, Any]:
    """fraud-002 同族扩展样本：转科当日两科室各计一天（转出 4 天 + 转入 7 天 = 11 > 实际 10）。

    金标准 gold-058 只保留了转出段一条费用行；这里按同一场景补齐转入段 7 天，
    使 ``sum(billed) > actual`` 成立 —— 朴素标量基线必判违规，而区间包含引擎按 R3 判合规。
    """
    return {
        "case_id": "bench-fraud002-sibling",
        "title": "fraud-002 同族扩展：转科当日两科室各计一天 4+7=11 > 实际 10，应合规",
        "input": {
            "stay_no": "B-F002",
            "in_at": "2026-03-01 08:00",
            "out_at": "2026-03-11 10:00",
            "actual_stay_days": 10,
            "dept_path": ["0103", "0105"],
            "transfers": [{"out_at": "2026-03-04 09:00", "dept_from": "0103",
                           "in_at": "2026-03-04 09:00", "dept_to": "0105"}],
            "missing_columns": [],
            "stay_row_ref": "csv:settlement_list!N91",
            "fee_items": [
                {"item_code": "ZL0010", "item_name": "床位费", "dept_code": "0103",
                 "fee_date": "2026-03-04", "billed_qty": 4, "unit": "天",
                 "row_ref": "csv:daily_fee_detail!E91"},
                {"item_code": "ZL0010", "item_name": "床位费", "dept_code": "0105",
                 "fee_date": "2026-03-08", "billed_qty": 7, "unit": "天",
                 "row_ref": "csv:daily_fee_detail!E92"},
            ],
        },
        "expected_key": "B-F002+ZL0010",
        "expected_verdict": "合规",
        "expected_basis": "domain/cases/fraud_review_cases.json → fraud-002（转科当日两科室各计一天合法）",
        "rule_id": "R3",
        "is_negative": True,
        "source": "tests/bench#fraud-002-sibling",
        "annotator": "benchmark 扩展（fraud-002 同族，自 gold-058 补齐转入段）",
    }


def benchmark_cases() -> list[dict[str, Any]]:
    """benchmark 语料 = 金标准 88 例 + fraud-002 同族扩展样本 1 例。"""
    from fee_audit.engine.evaluate import load_gold_cases

    return load_gold_cases() + [fraud002_sibling_case()]


def main() -> int:
    from fee_audit.catalog.schema import load_catalog
    from fee_audit.engine.benchmark import BenchmarkError, run_benchmark, write_bench_reports

    catalog = load_catalog()
    result = run_benchmark(catalog, benchmark_cases(), baseline_verdict)
    paths = write_bench_reports(result)
    e, b = result["engine"], result["baseline"]
    print(
        f"基线 precision={b['precision']:.4f} recall={b['recall']:.4f} 拒判率={b['reject_rate']:.4f} "
        f"(TP/FP/FN={b['tp']}/{b['fp']}/{b['fn']}) | 引擎 precision={e['precision']:.4f} "
        f"recall={e['recall']:.4f} 拒判率={e['reject_rate']:.4f} (TP/FP/FN={e['tp']}/{e['fp']}/{e['fn']})"
    )
    print(
        f"基线误报 {len(result['baseline_false_positives'])} 条 / 基线漏判违规 "
        f"{len(result['baseline_missed_violations'])} 条 / 门槛{'通过' if result['gate_passed'] else '未过'}"
    )
    print(f"报告：{paths['json']} / {paths['md']}")
    if not result["gate_passed"]:
        raise BenchmarkError("benchmark 门槛未过：引擎 precision 须 ≥0.95 且高于基线")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
