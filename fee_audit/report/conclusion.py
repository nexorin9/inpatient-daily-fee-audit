"""批次结论文件与运行摘要。

产物：
  reports/<batch>/conclusion.json   每笔一个键（业务键 = 住院号 + 项目编码），
                                    每条带 rule_id / basis_ref / row_ref / catalog_version / 拒判原因
  reports/<batch>/run_manifest.json  本批运行摘要（笔数、判定分布、拒判分布、取数脏行统计）

键数恒等于判定条数 —— 少一条或多一条都说明聚合出了问题（断言见测试）。
"""

from __future__ import annotations

import json
import os
from typing import Any

from ..engine.aggregator import aggregate, check_key_count
from ..engine.verdicts import COMPLIANT, UNDETERMINED, VIOLATION


def write_conclusion(
    out_root: str,
    batch_id: str,
    verdicts: list[dict[str, Any]],
    *,
    catalog_version: str,
    load_report: dict[str, Any] | None = None,
) -> tuple[str, str]:
    """写出批次结论文件与运行摘要，返回 (结论文件路径, 运行摘要路径)。"""
    batch_dir = os.path.join(out_root, batch_id)
    os.makedirs(batch_dir, exist_ok=True)

    # 按业务键（stay_no + item_code）聚合；键数必须等于判定条数，否则抛 AggregationError
    expected = len(verdicts)
    conclusion = aggregate(verdicts)
    check_key_count(conclusion, expected)

    conclusion_path = os.path.join(batch_dir, "conclusion.json")
    with open(conclusion_path, "w", encoding="utf-8") as f:
        json.dump(conclusion, f, ensure_ascii=False, indent=2)

    manifest = build_manifest(batch_id, conclusion, catalog_version, load_report)
    manifest_path = os.path.join(batch_dir, "run_manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)

    return conclusion_path, manifest_path


def build_manifest(
    batch_id: str,
    conclusion: dict[str, Any],
    catalog_version: str,
    load_report: dict[str, Any] | None,
) -> dict[str, Any]:
    """运行摘要：笔数、判定分布、拒判原因分布、出站写回数（本轮为 0）。"""
    distribution = {VIOLATION: 0, COMPLIANT: 0, UNDETERMINED: 0}
    reject_reasons: dict[str, int] = {}
    for verdict in conclusion.values():
        label = verdict.get("verdict")
        if label in distribution:
            distribution[label] += 1
        reason = verdict.get("reject_reason")
        if reason:
            key = reason.split("：")[0]
            reject_reasons[key] = reject_reasons.get(key, 0) + 1

    return {
        "batch": batch_id,
        "catalog_version": catalog_version,
        "verdict_count": len(conclusion),
        "verdict_distribution": distribution,
        "reject_reason_distribution": reject_reasons,
        "writeback_count": 0,
        "writeback_note": "人工确认是唯一写回触发点；本轮未经确认，出站写回调用数 = 0",
        "load_report": load_report or {},
    }
