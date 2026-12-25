"""金标准对拍：判定内核 vs 人工标注（混淆矩阵 + 三数 + 误判清单）。

产物（项目根 ``reports/``）：
  · ``gold-matrix.json``        指标、四类标签混淆矩阵、按规则拆分、门槛判定
  · ``gold-matrix.md``          人读版本（三数 + 混淆矩阵 + 按规则）
  · ``gold-matrix.misses.json`` 未命中清单（缺一项期望即计入，含期望与实际）

指标口径：
  precision = TP / (TP + FP)        （预测「违规」里真正是违规的比例）
  recall    = TP / (TP + FN)        （应判违规里被引擎判出违规的比例）
  拒判率     = 预测「不可判定」/ 总例数
  门槛（spec.md §6）：precision ≥ 0.95、recall ≥ 0.85、拒判率 ≤ 0.15
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..adapters.base import StayRecord
from ..catalog.schema import Caliber, Catalog
from .audit import audit_batch
from .verdicts import COMPLIANT, UNDETERMINED, VIOLATION

PROJECT_ROOT = Path(__file__).resolve().parents[2]
GOLD_CASES = PROJECT_ROOT / "tests" / "gold" / "cases.json"
REPORTS_DIR = PROJECT_ROOT / "reports"

LABELS = (VIOLATION, COMPLIANT, UNDETERMINED, "无结论")
THRESHOLDS = {"precision_min": 0.95, "recall_min": 0.85, "reject_rate_max": 0.15}


def load_gold_cases(path: str | Path | None = None) -> list[dict[str, Any]]:
    file_path = Path(path) if path else GOLD_CASES
    with open(file_path, encoding="utf-8") as f:
        return json.load(f)


def catalog_for_case(catalog: Catalog, case: dict[str, Any]) -> Catalog:
    """按案例的 caliber_override 生成本例口径（None 表示该参数未配置）。"""
    override = case["input"].get("caliber_override")
    if not override:
        return catalog
    merged = catalog.caliber.to_dict()
    merged.update(override)
    caliber = Caliber(
        day_boundary=merged.get("day_boundary"),
        count_discharge_day=merged.get("count_discharge_day"),
        count_transfer_day=merged.get("count_transfer_day"),
        count_op_day=merged.get("count_op_day"),
        op_day_source=merged.get("op_day_source"),
    )
    return replace(catalog, caliber=caliber)


def evaluate_case(catalog: Catalog, case: dict[str, Any]) -> dict[str, Any]:
    """跑一例并逐项对拍期望。"""
    cat = catalog_for_case(catalog, case)
    try:
        stays = [StayRecord.from_dict(case["input"]).to_dict()]
        verdicts = audit_batch(stays, cat)
        by_key = {f"{v['stay_no']}+{v['item_code']}": v for v in verdicts}
        actual = by_key.get(case["expected_key"])
    except Exception as exc:  # 引擎异常必须计入误判，不得吞掉
        actual = None
        error = f"{type(exc).__name__}: {exc}"
    else:
        error = None

    result: dict[str, Any] = {
        "case_id": case["case_id"],
        "title": case["title"],
        "expected_key": case["expected_key"],
        "expected_verdict": case["expected_verdict"],
        "expected_rule_id": case.get("rule_id"),
        "is_negative": case["is_negative"],
        "actual_verdict": actual["verdict"] if actual else "无结论",
        "expected_diff_days": case.get("expected_diff_days"),
        "actual_diff_days": actual.get("diff_days") if actual else None,
        "expected_reject_prefix": case.get("expected_reject_prefix"),
        "actual_reject_reason": actual.get("reject_reason") if actual else None,
        "expected_flags": case.get("expected_flags") or [],
        "actual_flags": actual.get("flags") if actual else [],
        "actual": actual,
        "error": error,
        "passed": True,
        "mismatches": [],
    }
    if actual is None:
        result["passed"] = False
        result["mismatches"].append(error or "未产出 expected_key 对应结论")
        return result

    if actual["verdict"] != case["expected_verdict"]:
        result["passed"] = False
        result["mismatches"].append(f"verdict 期望 {case['expected_verdict']} 实际 {actual['verdict']}")
    if case.get("expected_diff_days") is not None and actual.get("diff_days") != case["expected_diff_days"]:
        result["passed"] = False
        result["mismatches"].append(
            f"diff_days 期望 {case['expected_diff_days']} 实际 {actual.get('diff_days')}"
        )
    prefix = case.get("expected_reject_prefix")
    if prefix and not str(actual.get("reject_reason") or "").startswith(prefix):
        result["passed"] = False
        result["mismatches"].append(f"reject_reason 期望前缀 {prefix} 实际 {actual.get('reject_reason')}")
    for flag in case.get("expected_flags") or []:
        if flag not in (actual.get("flags") or []):
            result["passed"] = False
            result["mismatches"].append(f"缺少标记 {flag}")
    for ref in actual.get("row_ref") or []:
        if not ref:
            result["passed"] = False
            result["mismatches"].append("row_ref 含空锚点")
    return result


def evaluate_gold(catalog: Catalog, cases: list[dict[str, Any]]) -> dict[str, Any]:
    """跑完整金标准并汇总指标。"""
    results = [evaluate_case(catalog, case) for case in cases]

    confusion = {exp: {act: 0 for act in LABELS} for exp in LABELS}
    for item in results:
        exp = item["expected_verdict"]
        act = item["actual_verdict"] if item["actual_verdict"] in LABELS else "无结论"
        confusion[exp][act] += 1

    total = len(results)
    positives = sum(1 for r in results if r["expected_verdict"] == VIOLATION)
    negatives = total - positives
    tp = confusion[VIOLATION][VIOLATION]
    fp = sum(confusion[e][VIOLATION] for e in (COMPLIANT, UNDETERMINED, "无结论"))
    fn = positives - tp
    predicted_positive = tp + fp
    predicted_reject = sum(confusion[e][UNDETERMINED] for e in LABELS)

    precision = round(tp / predicted_positive, 6) if predicted_positive else 0.0
    recall = round(tp / positives, 6) if positives else 0.0
    reject_rate = round(predicted_reject / total, 6) if total else 0.0
    legal_total = confusion[COMPLIANT]
    legal_expected = sum(legal_total.values())
    legal_correct = legal_total[COMPLIANT]
    und_expected = sum(confusion[UNDETERMINED].values())
    und_correct = confusion[UNDETERMINED][UNDETERMINED]
    correct = sum(confusion[label][label] for label in LABELS)
    accuracy = round(correct / total, 6) if total else 0.0

    by_rule: dict[str, dict[str, int]] = {}
    for item in results:
        rule = item["expected_rule_id"] or "-"
        bucket = by_rule.setdefault(rule, {"total": 0, "passed": 0, "missed": 0})
        bucket["total"] += 1
        if item["passed"]:
            bucket["passed"] += 1
        else:
            bucket["missed"] += 1

    misses = [
        {
            "case_id": item["case_id"],
            "title": item["title"],
            "expected_key": item["expected_key"],
            "expected_verdict": item["expected_verdict"],
            "actual_verdict": item["actual_verdict"],
            "expected_diff_days": item["expected_diff_days"],
            "actual_diff_days": item["actual_diff_days"],
            "mismatches": item["mismatches"],
        }
        for item in results
        if not item["passed"]
    ]

    thresholds_met = (
        precision >= THRESHOLDS["precision_min"]
        and recall >= THRESHOLDS["recall_min"]
        and reject_rate <= THRESHOLDS["reject_rate_max"]
    )
    return {
        "catalog_version": catalog.catalog_version,
        "total": total,
        "positives": positives,
        "negatives": negatives,
        "precision": precision,
        "recall": recall,
        "reject_rate": reject_rate,
        "accuracy": accuracy,
        "legal_accuracy": round(legal_correct / legal_expected, 6) if legal_expected else 0.0,
        "undetermined_recall": round(und_correct / und_expected, 6) if und_expected else 0.0,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "predicted_reject": predicted_reject,
        "confusion": confusion,
        "by_rule": by_rule,
        "thresholds": THRESHOLDS,
        "thresholds_met": thresholds_met,
        "miss_count": len(misses),
        "misses": misses,
    }


def _markdown(result: dict[str, Any]) -> str:
    lines = [
        f"# 金标准对拍报告（口径版本 {result['catalog_version']}）",
        "",
        "## 三数与门槛",
        "",
        "| 指标 | 值 | 门槛 | 判定 |",
        "|---|---|---|---|",
        f"| precision | {result['precision']:.4f} | ≥ {result['thresholds']['precision_min']} | "
        f"{'通过' if result['precision'] >= result['thresholds']['precision_min'] else '未过'} |",
        f"| recall | {result['recall']:.4f} | ≥ {result['thresholds']['recall_min']} | "
        f"{'通过' if result['recall'] >= result['thresholds']['recall_min'] else '未过'} |",
        f"| 拒判率 | {result['reject_rate']:.4f} | ≤ {result['thresholds']['reject_rate_max']} | "
        f"{'通过' if result['reject_rate'] <= result['thresholds']['reject_rate_max'] else '未过'} |",
        f"| 整体准确率 | {result['accuracy']:.4f} | — | — |",
        "",
        f"共 {result['total']} 例：正样本 {result['positives']} / 负样本 {result['negatives']}；"
        f"TP={result['tp']} FP={result['fp']} FN={result['fn']}；误判清单 {result['miss_count']} 条"
        f"（`reports/gold-matrix.misses.json`）。",
        "",
        "## 混淆矩阵（行 = 期望，列 = 实际）",
        "",
        "| 期望 \\ 实际 | " + " | ".join(LABELS) + " |",
        "|---|" + "---|" * len(LABELS),
    ]
    for exp in LABELS:
        row = result["confusion"][exp]
        lines.append(f"| {exp} | " + " | ".join(str(row[act]) for act in LABELS) + " |")
    lines += [
        "",
        "## 按规则",
        "",
        "| 规则 | 例数 | 通过 | 未命中 |",
        "|---|---|---|---|",
    ]
    for rule, bucket in sorted(result["by_rule"].items()):
        lines.append(f"| {rule} | {bucket['total']} | {bucket['passed']} | {bucket['missed']} |")
    if result["misses"]:
        lines += ["", "## 未命中清单", "", "| case_id | 期望 | 实际 | 差异 |", "|---|---|---|---|"]
        for miss in result["misses"]:
            lines.append(
                f"| {miss['case_id']} | {miss['expected_verdict']} | {miss['actual_verdict']} | "
                f"{'；'.join(miss['mismatches'])} |"
            )
    lines.append("")
    return "\n".join(lines)


def write_gold_reports(result: dict[str, Any], out_dir: str | Path | None = None) -> dict[str, str]:
    """写出 gold-matrix.json / .md / .misses.json，返回三个路径。"""
    root = Path(out_dir) if out_dir else REPORTS_DIR
    root.mkdir(parents=True, exist_ok=True)
    json_path = root / "gold-matrix.json"
    md_path = root / "gold-matrix.md"
    misses_path = root / "gold-matrix.misses.json"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_markdown(result), encoding="utf-8")
    misses_path.write_text(
        json.dumps({"total": result["total"], "miss_count": result["miss_count"],
                    "misses": result["misses"]}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {"json": str(json_path), "md": str(md_path), "misses": str(misses_path)}


if __name__ == "__main__":  # pragma: no cover - 命令行入口
    from ..catalog.schema import load_catalog

    report = evaluate_gold(load_catalog(), load_gold_cases())
    paths = write_gold_reports(report)
    print(
        f"金标准 {report['total']} 例：precision={report['precision']:.4f} "
        f"recall={report['recall']:.4f} 拒判率={report['reject_rate']:.4f} "
        f"误判={report['miss_count']} 门槛={'通过' if report['thresholds_met'] else '未过'}"
    )
    print(f"报告：{paths['md']} / {paths['json']} / {paths['misses']}")
    raise SystemExit(0 if report["thresholds_met"] else 1)
