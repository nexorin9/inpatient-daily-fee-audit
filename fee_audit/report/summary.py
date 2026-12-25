"""批次运行摘要：笔数、判定分布、拒判原因分布、出站写回数、耗时。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from ..engine.verdicts import COMPLIANT, UNDETERMINED, VIOLATION
from .logging import StructuredLogger


def summarize_conclusion(
    conclusion: Mapping[str, Mapping[str, Any]],
    *,
    batch_id: str,
    elapsed_sec: float = 0.0,
    writeback_count: int = 0,
    tickets_created: int = 0,
) -> dict[str, Any]:
    """从结论字典汇总运行摘要（判定分布之和 == 结论条数）。"""
    distribution = {VIOLATION: 0, COMPLIANT: 0, UNDETERMINED: 0}
    reject_reasons: dict[str, int] = {}
    stays: set[str] = set()
    for verdict in conclusion.values():
        label = verdict.get("verdict")
        if label in distribution:
            distribution[label] += 1
        reason = verdict.get("reject_reason")
        if reason:
            key = str(reason).split("：")[0]
            reject_reasons[key] = reject_reasons.get(key, 0) + 1
        if verdict.get("stay_no"):
            stays.add(str(verdict["stay_no"]))
    return {
        "batch_id": batch_id,
        "stay_count": len(stays),
        "verdict_count": len(conclusion),
        "verdict_distribution": distribution,
        "reject_reason_distribution": reject_reasons,
        "writeback_count": int(writeback_count),
        "tickets_created": int(tickets_created),
        "elapsed_sec": round(float(elapsed_sec), 4),
        "elapsed_ms": round(float(elapsed_sec) * 1000.0, 3),
    }


def summarize_batch_dir(batch_dir: str | Path, *, batch_id: str | None = None) -> dict[str, Any]:
    """从已落盘的 conclusion.json + run_manifest.json 汇总运行摘要。"""
    directory = Path(batch_dir)
    conclusion_path = directory / "conclusion.json"
    manifest_path = directory / "run_manifest.json"
    conclusion = json.loads(conclusion_path.read_text(encoding="utf-8"))
    manifest: dict[str, Any] = {}
    if manifest_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    return summarize_conclusion(
        conclusion,
        batch_id=batch_id or manifest.get("batch") or directory.name,
        elapsed_sec=float(manifest.get("elapsed_sec") or 0.0),
        writeback_count=int(manifest.get("writeback_count") or 0),
        tickets_created=int(manifest.get("tickets_created") or 0),
    )


def log_run_summary(
    summary: Mapping[str, Any],
    logger: StructuredLogger | None = None,
    *,
    stage: str = "report",
) -> dict[str, Any] | None:
    """把运行摘要写进结构化日志（event=run_summary）。"""
    if logger is None:
        return None
    return logger.log(
        "run_summary",
        batch_id=str(summary.get("batch_id") or ""),
        stage=stage,
        elapsed_ms=summary.get("elapsed_ms"),
        summary=dict(summary),
    )
