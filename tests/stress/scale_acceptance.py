"""规模与复算验收（任务 26）：单批 ≥2000 笔耗时/峰值内存 + replay + 幂等 + 断点续跑。

运行::

    python tests/stress/scale_acceptance.py

产物：``reports/scale-acceptance.json``（验收数：N 笔耗时 M 秒、峰值内存、replay/幂等/续跑结论）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

STRESS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = STRESS_DIR.parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
if str(STRESS_DIR) not in sys.path:
    sys.path.insert(0, str(STRESS_DIR))

from fee_audit.adapters.file_drop import load_batch_from_dir  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.catalog.versioning import replay_batch  # noqa: E402
from fee_audit.engine.aggregator import compare_conclusions  # noqa: E402
from fee_audit.report.batch_runner import BatchRunError, run_batch  # noqa: E402
import generate_batch  # noqa: E402

REPORT_PATH = PROJECT_ROOT / "reports" / "scale-acceptance.json"
RESUME_AFTER = 300


def run_acceptance(count: int = 2000, seed: int = 20261215, out_report: str | Path | None = None) -> dict:
    batch_dir = STRESS_DIR / f"batch_synth_{count}_{seed}"
    if not (batch_dir / "settlement_list.csv").exists():
        generate_batch.generate_batch(count, seed, generate_batch.DEFAULT_DIRTY_RATIO, out_dir=batch_dir)
    catalog = load_catalog()
    work = Path(tempfile.mkdtemp(prefix="fee_scale_"))
    try:
        # 1) 全批判定：耗时 + 峰值内存
        wall_start = time.perf_counter()
        result = run_batch(batch_dir, work / "run_main", catalog, batch_id="scale_batch",
                           measure=True, durable=True)
        wall_sec = round(time.perf_counter() - wall_start, 4)
        conclusion_path = Path(result.conclusion_path)
        stored = json.loads(conclusion_path.read_text(encoding="utf-8"))
        distribution = {"违规": 0, "合规": 0, "不可判定": 0}
        for verdict in stored.values():
            if verdict.get("verdict") in distribution:
                distribution[verdict["verdict"]] += 1

        # 2) 同参 replay 两次：结论逐字段相等
        replay_1 = replay_batch(conclusion_path.parent)
        replay_2 = replay_batch(conclusion_path.parent)
        replay_equal = bool(replay_1["equal"] and replay_2["equal"]
                            and replay_1["stored_count"] == replay_1["recomputed_count"] == len(stored))

        # 3) 重复投递同一批次（幂等）：不产生第二批结论、不产生第二张核查单
        before_bytes = conclusion_path.read_bytes()
        before_mtime = conclusion_path.stat().st_mtime_ns
        dup = run_batch(batch_dir, work / "run_main", catalog, batch_id="scale_batch",
                        measure=False, durable=False)
        after_bytes = conclusion_path.read_bytes()
        idempotent = bool(
            dup.duplicate_delivery and dup.processed_this_run == 0
            and dup.verdict_count == len(stored)
            and after_bytes == before_bytes and conclusion_path.stat().st_mtime_ns == before_mtime
            and dup.tickets_created == 0 and dup.writeback_count == 0
        )

        # 4) 中途失败后断点续跑：不重复产出已完成笔次
        resume_root = work / "run_resume"
        failed_at = None
        try:
            run_batch(batch_dir, resume_root, catalog, batch_id="scale_resume",
                      fail_after=RESUME_AFTER, measure=False, durable=True)
        except BatchRunError as exc:
            failed_at = str(exc)
        checkpoint = resume_root / "scale_resume" / "checkpoint.jsonl"
        ckpt_lines = len([ln for ln in checkpoint.read_text(encoding="utf-8").splitlines() if ln.strip()]) if checkpoint.exists() else 0
        resumed = run_batch(batch_dir, resume_root, catalog, batch_id="scale_resume",
                            measure=False, durable=False)
        resumed_conclusion = json.loads(Path(resumed.conclusion_path).read_text(encoding="utf-8"))
        resume_equal = compare_conclusions(stored, resumed_conclusion)
        resume_ok = bool(
            failed_at and ckpt_lines == RESUME_AFTER
            and resumed.resumed_from == RESUME_AFTER
            and resumed.processed_this_run == result.stay_count - RESUME_AFTER
            and resume_equal and len(resumed_conclusion) == len(stored)
            and not checkpoint.exists()
        )
    finally:
        shutil.rmtree(work, ignore_errors=True)

    summary = {
        "batch": batch_dir.name,
        "stay_count": result.stay_count,
        "verdict_count": result.verdict_count,
        "conclusion_keys": len(stored),
        "elapsed_sec": result.elapsed_sec,
        "wall_sec": wall_sec,
        "peak_memory_kb": result.peak_memory_kb,
        "acceptance_line": f"{result.stay_count} 笔耗时 {result.elapsed_sec} 秒（峰值内存 {result.peak_memory_kb} KB）",
        "verdict_distribution": distribution,
        "replay": {
            "runs": 2,
            "equal": replay_equal,
            "stored_count": replay_1["stored_count"],
            "recomputed_count": replay_1["recomputed_count"],
            "diffs_1": replay_1["diffs"][:5],
            "diffs_2": replay_2["diffs"][:5],
        },
        "duplicate_delivery": {
            "duplicate_delivery": dup.duplicate_delivery,
            "processed_this_run": dup.processed_this_run,
            "verdict_count": dup.verdict_count,
            "conclusion_unchanged": after_bytes == before_bytes,
            "tickets_created": dup.tickets_created,
            "writeback_count": dup.writeback_count,
            "idempotent": idempotent,
        },
        "resume": {
            "failed_at": failed_at,
            "checkpoint_lines_after_failure": ckpt_lines,
            "resumed_from": resumed.resumed_from,
            "processed_this_run": resumed.processed_this_run,
            "conclusion_equal_to_full_run": resume_equal,
            "checkpoint_cleaned": not checkpoint.exists(),
            "ok": resume_ok,
        },
        "gate_passed": bool(replay_equal and idempotent and resume_ok and result.stay_count >= 2000
                            and result.elapsed_sec > 0 and result.peak_memory_kb > 0),
        "repro_command": "python tests/stress/scale_acceptance.py",
    }
    target = Path(out_report) if out_report else REPORT_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="规模与复算验收（≥2000 笔）")
    parser.add_argument("--count", type=int, default=2000)
    parser.add_argument("--seed", type=int, default=20261215)
    parser.add_argument("--report", default=None)
    args = parser.parse_args(argv)
    summary = run_acceptance(args.count, args.seed, args.report)
    print(summary["acceptance_line"])
    print(f"replay(×2) 逐字段相等={summary['replay']['equal']} · 重复投递幂等={summary['duplicate_delivery']['idempotent']} · "
          f"断点续跑={summary['resume']['ok']}（resumed_from={summary['resume']['resumed_from']}，"
          f"本轮补做 {summary['resume']['processed_this_run']} 笔）")
    print(f"门槛{'通过' if summary['gate_passed'] else '未过'} → {REPORT_PATH if not args.report else args.report}")
    return 0 if summary["gate_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
