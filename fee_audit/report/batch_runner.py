"""批次执行器：断点续跑 + 重复投递幂等 + 耗时/峰值内存度量。

形态：取数（文件投递）→ 逐笔判定（每笔完成即落检查点）→ 聚合写结论。

  · 断点续跑：每完成一笔就把该笔结论追加进 ``<batch_dir>/checkpoint.jsonl``；
    中途失败（异常/进程退出）后重跑只补做未完成笔次，不重复产出已完成笔次的结论。
  · 幂等投递：同批次输入指纹相同且结论已存在时，重复投递直接返回已有结论
    （``duplicate_delivery=True``，不重写结论、不产生第二批结论、不产生第二张核查单）。
  · 规模验收：记录整批耗时（秒）与峰值内存（tracemalloc 峰值，KB）。
"""

from __future__ import annotations

import hashlib
import json
import os
import time
import tracemalloc
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from ..adapters.file_drop import load_batch_from_dir
from ..catalog.schema import Catalog
from ..engine.audit import audit_batch
from .conclusion import write_conclusion
from .summary import log_run_summary, summarize_conclusion

CHECKPOINT_NAME = "checkpoint.jsonl"


class BatchRunError(RuntimeError):
    """批次执行失败（含注入的中途失败）。"""


@dataclass
class RunResult:
    batch_id: str
    batch_dir: str
    conclusion_path: str
    manifest_path: str
    stay_count: int
    verdict_count: int
    elapsed_sec: float
    peak_memory_kb: int
    processed_this_run: int
    resumed_from: int
    duplicate_delivery: bool
    writeback_count: int = 0
    tickets_created: int = 0
    writeback_note: str = "未经人工确认，出站写回 0 次、未产生核查单"
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def input_fingerprint(stays: list[Any]) -> str:
    """批次输入指纹：按住院号排序后的规范化 JSON 的 sha256（与投递顺序无关）。"""
    payload = [s.to_dict() if hasattr(s, "to_dict") else s for s in stays]
    payload.sort(key=lambda x: str(x.get("stay_no", "")))
    text = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_checkpoint(path: Path) -> dict[str, list[dict[str, Any]]]:
    done: dict[str, list[dict[str, Any]]] = {}
    if not path.exists():
        return done
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue  # 崩溃时可能留下半行，忽略该半行（该笔视为未完成，重跑补做）
        stay_no = item.get("stay_no")
        if stay_no:
            done[stay_no] = item.get("verdicts") or []
    return done


def _append_checkpoint(path: Path, stay_no: str, verdicts: list[dict[str, Any]], durable: bool = True) -> None:
    with open(path, "a", encoding="utf-8") as f:
        f.write(json.dumps({"stay_no": stay_no, "verdicts": verdicts}, ensure_ascii=False) + "\n")
        f.flush()
        if durable:
            os.fsync(f.fileno())


def run_batch(
    batch_dir: str | Path,
    out_root: str | Path,
    catalog: Catalog,
    *,
    batch_id: str | None = None,
    fail_after: int | None = None,
    resume: bool = True,
    measure: bool = True,
    durable: bool = True,
    logger: Any | None = None,
) -> RunResult:
    """执行一个投递批次的完整流程（幂等、可断点续跑、带耗时与峰值内存）。

    ``fail_after``：仅用于验收断点续跑 —— 本次运行再完成 N 笔后抛 ``BatchRunError``。
    """
    batch_path = Path(batch_dir)
    batch_id = batch_id or batch_path.name
    out_root = Path(out_root)
    target_dir = out_root / batch_id

    stays_objs, report = load_batch_from_dir(str(batch_path))
    stays = [s.to_dict() for s in stays_objs]
    fingerprint = input_fingerprint(stays)
    manifest_path = target_dir / "run_manifest.json"
    conclusion_path = target_dir / "conclusion.json"

    # 幂等：同批次（输入指纹相同）已出结论 → 直接返回已有结论，不重算、不重写、不出第二张单
    if manifest_path.exists() and conclusion_path.exists():
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("input_fingerprint") == fingerprint:
            existing = json.loads(conclusion_path.read_text(encoding="utf-8"))
            if logger is not None:
                logger.log("duplicate_delivery", batch_id=batch_id, stage="idempotency",
                           elapsed_ms=0, verdict_count=len(existing))
            return RunResult(
                batch_id=batch_id,
                batch_dir=str(target_dir.resolve()),
                conclusion_path=str(conclusion_path.resolve()),
                manifest_path=str(manifest_path.resolve()),
                stay_count=len(stays),
                verdict_count=len(existing),
                elapsed_sec=0.0,
                peak_memory_kb=0,
                processed_this_run=0,
                resumed_from=len(existing),
                duplicate_delivery=True,
                writeback_count=int(manifest.get("writeback_count") or 0),
                tickets_created=int(manifest.get("tickets_created") or 0),
            )

    target_dir.mkdir(parents=True, exist_ok=True)
    checkpoint_path = target_dir / CHECKPOINT_NAME
    done = _read_checkpoint(checkpoint_path) if resume else {}
    if not resume and checkpoint_path.exists():
        checkpoint_path.unlink()
        done = {}
    resumed_from = sum(1 for s in stays if s["stay_no"] in done)

    if measure:
        tracemalloc.start()
    started = time.perf_counter()
    processed = 0
    if logger is not None:
        logger.log("batch_started", batch_id=batch_id, stage="load", elapsed_ms=0,
                   stay_count=len(stays))
    try:
        with open(checkpoint_path, "a", encoding="utf-8") as ckpt:
            for stay in stays:
                stay_no = stay["stay_no"]
                if stay_no in done:
                    continue
                if fail_after is not None and processed >= fail_after:
                    raise BatchRunError(f"模拟中途失败：已完成 {processed} 笔后中断（检查点已保留）")
                stay_started = time.perf_counter()
                verdicts = audit_batch([stay], catalog)
                stay_elapsed_ms = (time.perf_counter() - stay_started) * 1000.0
                if logger is not None:
                    for verdict in verdicts:
                        logger.log(
                            "verdict_judged", batch_id=batch_id, stay_no=stay_no,
                            item_code=verdict.get("item_code"), rule_id=verdict.get("rule_id"),
                            stage="judge", elapsed_ms=stay_elapsed_ms,
                            verdict=verdict.get("verdict"),
                        )
                # 每完成一笔立即落检查点（flush；durable=True 时 fsync）
                ckpt.write(json.dumps({"stay_no": stay_no, "verdicts": verdicts}, ensure_ascii=False) + "\n")
                ckpt.flush()
                if durable:
                    os.fsync(ckpt.fileno())
                done[stay_no] = verdicts
                processed += 1
        elapsed = time.perf_counter() - started
        peak = tracemalloc.get_traced_memory()[1] if measure else 0
    except Exception:
        if measure:
            tracemalloc.stop()
        raise
    else:
        if measure:
            tracemalloc.stop()

    all_verdicts: list[dict[str, Any]] = []
    for stay_no in sorted(done):
        all_verdicts.extend(done[stay_no])

    steps_dir = target_dir / "steps"
    steps_dir.mkdir(parents=True, exist_ok=True)
    (steps_dir / "step_1.json").write_text(
        json.dumps({"step_1": stays}, ensure_ascii=False), encoding="utf-8")

    conclusion_path_str, manifest_path_str = write_conclusion(
        str(out_root), batch_id, all_verdicts,
        catalog_version=catalog.catalog_version, load_report=report.to_dict(),
    )
    manifest = json.loads(Path(manifest_path_str).read_text(encoding="utf-8"))
    manifest.update({
        "input_fingerprint": fingerprint,
        "stay_count": len(stays),
        "processed_this_run": processed,
        "resumed_from": resumed_from,
        "elapsed_sec": round(elapsed, 4),
        "peak_memory_kb": int(peak // 1024),
        "tickets_created": 0,
        "restartable": True,
    })
    Path(manifest_path_str).write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if checkpoint_path.exists():
        checkpoint_path.unlink()  # 完成后清理检查点，避免残留状态

    conclusion_obj = json.loads(Path(conclusion_path_str).read_text(encoding="utf-8"))
    if logger is not None:
        summary = summarize_conclusion(
            conclusion_obj, batch_id=batch_id, elapsed_sec=elapsed,
            writeback_count=0, tickets_created=0,
        )
        log_run_summary(summary, logger, stage="report")
        logger.log("batch_completed", batch_id=batch_id, stage="report",
                   elapsed_ms=summary["elapsed_ms"], verdict_count=len(conclusion_obj))

    return RunResult(
        batch_id=batch_id,
        batch_dir=str(target_dir.resolve()),
        conclusion_path=str(Path(conclusion_path_str).resolve()),
        manifest_path=str(Path(manifest_path_str).resolve()),
        stay_count=len(stays),
        verdict_count=len(conclusion_obj),
        elapsed_sec=round(elapsed, 4),
        peak_memory_kb=int(peak // 1024),
        processed_this_run=processed,
        resumed_from=resumed_from,
        duplicate_delivery=False,
    )
