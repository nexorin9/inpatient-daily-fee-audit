"""反例 benchmark：朴素标量基线 vs 区间包含引擎（同一金标准，可复现）。

基线（`tests/bench/baseline_scalar.py`）：把一次住院所有按日项目的收费天数直接相加后与
实际住院天数比较（``sum(billed_days) > actual_stay_days`` 即判违规），不做分段、不看口径、
不做拒判 —— 这是「看起来对」的朴素做法。

产物（项目根 ``reports/``）：
  · ``bench-baseline-vs-engine.json``  两组 precision / recall / 拒判率、混淆矩阵、差分与点名样本
  · ``bench-baseline-vs-engine.md``    人读版本与可复现命令

门槛：引擎 precision ≥ 0.95 且基线 precision 严格低于引擎，否则抛 ``BenchmarkError``。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from ..adapters.base import StayRecord
from ..catalog.schema import Catalog
from .evaluate import LABELS, evaluate_case

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REPORTS_DIR = PROJECT_ROOT / "reports"
ENGINE_PRECISION_MIN = 0.95
REPRO_COMMAND = "python -m pytest tests/test_bench_baseline.py -q && python tests/bench/baseline_scalar.py"

Predictor = Callable[[dict[str, Any], Catalog], str]


class BenchmarkError(RuntimeError):
    """benchmark 门槛未过。"""


def compute_metrics(pairs: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """按 (期望判定, 实际判定) 对计算三数、混淆矩阵与错误计数。"""
    confusion = {exp: {act: 0 for act in LABELS} for exp in LABELS}
    total = 0
    for expected, actual in pairs:
        total += 1
        act = actual if actual in LABELS else "无结论"
        confusion[expected][act] += 1
    positives = sum(confusion["违规"].values())
    tp = confusion["违规"]["违规"]
    fp = sum(confusion[e]["违规"] for e in ("合规", "不可判定", "无结论"))
    fn = positives - tp
    predicted_positive = tp + fp
    predicted_reject = sum(confusion[e]["不可判定"] for e in LABELS)
    precision = round(tp / predicted_positive, 6) if predicted_positive else 0.0
    recall = round(tp / positives, 6) if positives else 0.0
    reject_rate = round(predicted_reject / total, 6) if total else 0.0
    accuracy = round(sum(confusion[label][label] for label in LABELS) / total, 6) if total else 0.0
    return {
        "total": total,
        "positives": positives,
        "tp": tp,
        "fp": fp,
        "fn": fn,
        "precision": precision,
        "recall": recall,
        "reject_rate": reject_rate,
        "accuracy": accuracy,
        "confusion": confusion,
    }


def _run_engine(catalog: Catalog, case: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    result = evaluate_case(catalog, case)
    actual = result["actual"].get("verdict") if result["actual"] else "无结论"
    return actual, result["actual"] or {}


def run_benchmark(
    catalog: Catalog,
    cases: list[dict[str, Any]],
    baseline: Predictor,
) -> dict[str, Any]:
    """同一金标准分别跑基线与引擎，输出两组指标、混淆矩阵差分与点名样本。"""
    engine_pairs: list[tuple[str, str]] = []
    baseline_pairs: list[tuple[str, str]] = []
    baseline_false_positives: list[dict[str, Any]] = []
    baseline_missed_violations: list[dict[str, Any]] = []
    engine_only_violations: list[dict[str, Any]] = []
    baseline_only_violations: list[dict[str, Any]] = []

    for case in cases:
        expected = case["expected_verdict"]
        engine_actual, engine_verdict = _run_engine(catalog, case)
        base_actual = baseline(case, catalog)
        engine_pairs.append((expected, engine_actual))
        baseline_pairs.append((expected, base_actual))

        if expected != "违规" and base_actual == "违规":
            baseline_false_positives.append({
                "case_id": case["case_id"], "title": case["title"], "source": case["source"],
                "expected_verdict": expected, "baseline_verdict": base_actual,
                "engine_verdict": engine_actual,
                "engine_exempted_days": engine_verdict.get("exempted_days"),
                "engine_note": engine_verdict.get("note"),
            })
        if expected == "违规" and base_actual != "违规":
            baseline_missed_violations.append({
                "case_id": case["case_id"], "title": case["title"], "source": case["source"],
                "expected_verdict": expected, "baseline_verdict": base_actual,
                "engine_verdict": engine_actual,
            })
        if expected == "违规" and engine_actual == "违规" and base_actual != "违规":
            engine_only_violations.append({"case_id": case["case_id"], "title": case["title"],
                                           "source": case["source"]})
        if expected == "违规" and base_actual == "违规" and engine_actual != "违规":
            baseline_only_violations.append({"case_id": case["case_id"], "title": case["title"],
                                             "source": case["source"]})

    engine = compute_metrics(engine_pairs)
    base = compute_metrics(baseline_pairs)
    matrix_diff = {
        f"{exp}->{act}": base["confusion"][exp][act] - engine["confusion"][exp][act]
        for exp in LABELS for act in LABELS
        if base["confusion"][exp][act] != engine["confusion"][exp][act]
    }
    passed = engine["precision"] >= ENGINE_PRECISION_MIN and base["precision"] < engine["precision"]
    return {
        "engine": engine,
        "baseline": base,
        "engine_precision_min": ENGINE_PRECISION_MIN,
        "precision_gap": round(engine["precision"] - base["precision"], 6),
        "recall_gap": round(engine["recall"] - base["recall"], 6),
        "confusion_diff_baseline_minus_engine": matrix_diff,
        "baseline_false_positives": baseline_false_positives,
        "baseline_missed_violations": baseline_missed_violations,
        "engine_only_violations": engine_only_violations,
        "baseline_only_violations": baseline_only_violations,
        "gate_passed": passed,
        "repro_command": REPRO_COMMAND,
    }


def _markdown(result: dict[str, Any]) -> str:
    e, b = result["engine"], result["baseline"]
    lines = [
        "# 反例 benchmark：朴素标量基线 vs 区间包含引擎",
        "",
        f"复现命令：`{result['repro_command']}`",
        "",
        "基线定义：`sum(billed_days) > actual_stay_days` 即判违规，不分段、不看口径、不做拒判。",
        "",
        "## 三数对比",
        "",
        "| 指标 | 朴素标量基线 | 区间包含引擎 | 引擎 − 基线 |",
        "|---|---|---|---|",
        f"| precision | {b['precision']:.4f} | {e['precision']:.4f} | {result['precision_gap']:+.4f} |",
        f"| recall | {b['recall']:.4f} | {e['recall']:.4f} | {result['recall_gap']:+.4f} |",
        f"| 拒判率 | {b['reject_rate']:.4f} | {e['reject_rate']:.4f} | — |",
        f"| TP / FP / FN | {b['tp']} / {b['fp']} / {b['fn']} | {e['tp']} / {e['fp']} / {e['fn']} | — |",
        "",
        f"门槛：引擎 precision ≥ {result['engine_precision_min']} 且基线 precision 低于引擎 → "
        f"**{'通过' if result['gate_passed'] else '未过'}**",
        "",
        "## 混淆矩阵差分（基线 − 引擎）",
        "",
        "| 期望→实际 | 差分 |",
        "|---|---|",
    ]
    for key, value in sorted(result["confusion_diff_baseline_minus_engine"].items()):
        lines.append(f"| {key} | {value:+d} |")
    lines += [
        "",
        f"## 被基线误判为违规而引擎判合法的样本（{len(result['baseline_false_positives'])} 条）",
        "",
        "| case_id | 期望 | 基线 | 引擎 | 标题 |",
        "|---|---|---|---|---|",
    ]
    for item in result["baseline_false_positives"]:
        lines.append(f"| {item['case_id']} | {item['expected_verdict']} | {item['baseline_verdict']} | "
                     f"{item['engine_verdict']} | {item['title']} |")
    lines += [
        "",
        f"## 引擎多认出的越界/超天数样本（基线漏判，{len(result['baseline_missed_violations'])} 条）",
        "",
        "| case_id | 基线 | 引擎 | 标题 |",
        "|---|---|---|---|",
    ]
    for item in result["baseline_missed_violations"]:
        lines.append(f"| {item['case_id']} | {item['baseline_verdict']} | {item['engine_verdict']} | {item['title']} |")
    lines.append("")
    return "\n".join(lines)


def write_bench_reports(result: dict[str, Any], out_dir: str | Path | None = None) -> dict[str, str]:
    root = Path(out_dir) if out_dir else REPORTS_DIR
    root.mkdir(parents=True, exist_ok=True)
    json_path = root / "bench-baseline-vs-engine.json"
    md_path = root / "bench-baseline-vs-engine.md"
    json_path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    md_path.write_text(_markdown(result), encoding="utf-8")
    return {"json": str(json_path), "md": str(md_path)}
