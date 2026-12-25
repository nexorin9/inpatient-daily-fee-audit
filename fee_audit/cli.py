"""命令行入口：run / replay / export / doctor / bench / confirm 六个子命令。

CLI 是运维排障通道与确认兜底（日常核对工作流在 IM 卡片里完成）：
  run      跑一批投递文件 → 逐笔判定 → 落批次结论文件（reports/<batch>/conclusion.json）
  replay   同参复跑一批投递文件，与既有结论逐字段比对（复现性核对）
  export   产出合规按日计费基准清单 reports/<batch>/baseline.json（收费处开单前自查的「最多可计天数」）
  doctor   启动自检：凭据位 / 视图连通性 / 长连接订阅状态 / 目录口径完整性（只读，不写回）
  bench    朴素标量基线 vs 区间包含引擎的误报率对比（门槛 precision ≥ 0.95 且高于基线）
  confirm  长连接断线时的等价确认入口：与卡片按钮共用同一状态机与唯一写回出口

    python -m fee_audit.cli run --batch tests/samples/batch_20260315 --out reports/
    python -m fee_audit.cli replay --batch tests/samples/batch_20260315 --out reports/
    python -m fee_audit.cli export --batch batch_20260315 --reports reports/
    python -m fee_audit.cli doctor
    python -m fee_audit.cli bench
    python -m fee_audit.cli confirm --batch batch_20260315 --stay S2026-0001 --item ZL0010 --operator E1001

凭据一律从环境变量读（见 fee_audit/config.py），代码里不内置任何地址 / 令牌；
默认启动路径不指向任何 mock 端点 —— 缺凭据就明确报 MISSING_CREDENTIAL 非 0 退出。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from .adapters.base import AdapterError
from .adapters.file_drop import FileDropError, load_batch
from .card.assembly import CardAssemblyError, load_conclusion
from .catalog.schema import CatalogError, load_catalog
from .doctor import format_doctor_report, run_doctor
from .engine.audit import audit_batch
from .engine.benchmark import BenchmarkError, run_benchmark, write_bench_reports
from .im.actions import CardActionExecutor
from .planner.planner import build_plan
from .planner.runner import read_prev_output, run_plan
from .report.baseline import BaselineError, export_baseline, format_baseline_summary
from .report.batch_runner import BatchRunError, run_batch
from .report.conclusion import write_conclusion
from .state import store
from .state.store import StoreError

EXIT_OK = 0
EXIT_FAIL = 1

ACTION_CONFIRM = "confirm"
ACTION_REJECT = "reject"


class CliError(RuntimeError):
    """带稳定错误码的 CLI 失败（退出码非 0，stderr 打 ``[error] CODE: message``）。"""

    def __init__(self, code: str, message: str, *, exit_code: int = EXIT_FAIL):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.exit_code = exit_code


def _batch_id(batch_path: str) -> str:
    path = os.path.abspath(batch_path)
    if os.path.isdir(path):
        return os.path.basename(path.rstrip(os.sep))
    return os.path.splitext(os.path.basename(path))[0]


def _print_json(payload: Any) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, default=str))


def _print_verdicts(conclusion: dict[str, Any]) -> None:
    for key, verdict in conclusion.items():
        head = f"[{verdict['stay_no']}] {verdict['item_code']} {verdict.get('item_name') or ''}  {verdict['verdict']}"
        if verdict.get("rule_id"):
            head += f"  ({verdict['rule_id']})"
        print(head)
        if verdict["verdict"] == "违规" and verdict.get("billable_days") is not None:
            print(
                f"    计费 {verdict['billed_days']} 天 / 按本院口径可计 {verdict['billable_days']} 天 / "
                f"差 {verdict['diff_days']} 天"
            )
        elif verdict["verdict"] == "违规":
            print(f"    费用行 {verdict['billed_days']} 条 / 命中 {verdict.get('rule_id')}")
        elif verdict["verdict"] == "合规" and verdict.get("billable_days") is not None:
            print(
                f"    计费 {verdict['billed_days']} 天 / 按本院口径可计 {verdict['billable_days']} 天 / 差 0 天"
            )
        elif verdict["verdict"] == "不可判定":
            print(f"    判不了 —— {verdict.get('reject_reason')}")
        if verdict.get("note"):
            print(f"    说明：{verdict['note']}")
        if verdict.get("flags"):
            print(f"    标记：{'、'.join(verdict['flags'])}")
        refs = [r for r in verdict.get("row_ref") or [] if r]
        if refs:
            print(f"    依据行：{'、'.join(refs)}")
        if verdict.get("basis_ref"):
            print(f"    依据条款：{verdict['basis_ref']}")
        print(f"    口径版本：{verdict.get('catalog_version')}")


# ---------------------------------------------------------------------------
# run
# ---------------------------------------------------------------------------


def cmd_run(args: argparse.Namespace) -> int:
    batch_path = args.batch
    if not os.path.exists(batch_path):
        print(f"[error] BATCH_NOT_FOUND: 批次路径不存在：{batch_path}", file=sys.stderr)
        return EXIT_FAIL

    catalog = load_catalog(args.catalog)
    plan = build_plan(catalog)
    batch_id = _batch_id(batch_path)
    out_root = args.out
    batch_dir = os.path.join(out_root, batch_id)
    steps_dir = os.path.join(batch_dir, "steps")
    os.makedirs(steps_dir, exist_ok=True)

    def audit_tool(inputs: list[str], save_dir: str, save_name: str) -> list[dict[str, Any]]:
        upstream, _ = read_prev_output(save_dir, "step_1.json", 1)
        if not upstream:
            raise ValueError("上游取数产物为空，无法判定")
        return audit_batch(upstream, catalog)

    run_plan(
        plan,
        batch_input=batch_path,
        save_dir=steps_dir,
        tool_fns={"load_batch": load_batch, "audit_items": audit_tool},
    )

    verdicts, _ = read_prev_output(steps_dir, "step_2.json", 2)
    verdicts = verdicts or []
    load_report = {}
    report_path = os.path.join(steps_dir, "load_report.json")
    if os.path.exists(report_path):
        with open(report_path, "r", encoding="utf-8") as f:
            load_report = json.load(f)

    conclusion_path, manifest_path = write_conclusion(
        out_root,
        batch_id,
        verdicts,
        catalog_version=catalog.catalog_version,
        load_report=load_report,
    )

    with open(conclusion_path, "r", encoding="utf-8") as f:
        conclusion = json.load(f)

    print(f"批次 {batch_id} · 口径版本 {catalog.catalog_version}")
    print("-" * 72)
    _print_verdicts(conclusion)
    print("-" * 72)
    print(
        f"共 {len(conclusion)} 笔："
        f"违规 {sum(1 for v in conclusion.values() if v['verdict'] == '违规')} / "
        f"合规 {sum(1 for v in conclusion.values() if v['verdict'] == '合规')} / "
        f"不可判定 {sum(1 for v in conclusion.values() if v['verdict'] == '不可判定')}"
    )
    print(f"结论文件：{conclusion_path}")
    print(f"运行摘要：{manifest_path}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# replay
# ---------------------------------------------------------------------------


def _diff_conclusions(reference: dict[str, Any], replayed: dict[str, Any]) -> list[dict[str, Any]]:
    diffs: list[dict[str, Any]] = []
    for key in sorted(set(reference) | set(replayed)):
        if key not in replayed:
            diffs.append({"key": key, "kind": "missing_in_replay", "fields": []})
        elif key not in reference:
            diffs.append({"key": key, "kind": "extra_in_replay", "fields": []})
        elif reference[key] != replayed[key]:
            fields = sorted(
                name
                for name in set(reference[key]) | set(replayed[key])
                if reference[key].get(name) != replayed[key].get(name)
            )
            diffs.append({"key": key, "kind": "changed", "fields": fields})
    return diffs


def cmd_replay(args: argparse.Namespace) -> int:
    batch_path = args.batch
    if not os.path.exists(batch_path):
        raise CliError("BATCH_NOT_FOUND", f"批次路径不存在：{batch_path}")
    catalog = load_catalog(args.catalog)
    batch_id = args.batch_id or _batch_id(batch_path)
    ref_dir = Path(args.out) / batch_id
    ref_conclusion_path = ref_dir / "conclusion.json"
    if not ref_conclusion_path.is_file():
        raise CliError(
            "REPLAY_REFERENCE_NOT_FOUND",
            f"找不到既有结论文件：{ref_conclusion_path}；先执行 run 生成基线再 replay",
        )
    try:
        reference = json.loads(ref_conclusion_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise CliError("INVALID_CONCLUSION", f"既有结论文件无法解析：{ref_conclusion_path}（{exc}）") from exc

    ref_manifest: dict[str, Any] = {}
    ref_manifest_path = ref_dir / "run_manifest.json"
    if ref_manifest_path.is_file():
        try:
            ref_manifest = json.loads(ref_manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ref_manifest = {}

    with tempfile.TemporaryDirectory(prefix="fee-audit-replay-") as tmp_root:
        try:
            fresh = run_batch(
                batch_path,
                tmp_root,
                catalog,
                batch_id=batch_id,
                resume=False,
                measure=False,
                durable=False,
            )
        except BatchRunError as exc:
            raise CliError("REPLAY_FAILED", str(exc)) from exc
        replayed = json.loads(Path(fresh.conclusion_path).read_text(encoding="utf-8"))
        fresh_manifest = json.loads(Path(fresh.manifest_path).read_text(encoding="utf-8"))

    differences = _diff_conclusions(reference, replayed)
    result = {
        "batch": batch_id,
        "reference": str(ref_conclusion_path).replace("\\", "/"),
        "catalog_version": catalog.catalog_version,
        "keys_reference": len(reference),
        "keys_replay": len(replayed),
        "identical": not differences,
        "differences": differences,
        "input_fingerprint_reference": ref_manifest.get("input_fingerprint"),
        "input_fingerprint_replay": fresh_manifest.get("input_fingerprint"),
        "replayed_at": store.utc_now(),
    }
    if args.json:
        _print_json(result)
    else:
        if result["identical"]:
            print(
                f"复跑一致：批次 {batch_id} 共 {len(reference)} 笔，与既有结论逐字段一致"
                f"（口径版本 {catalog.catalog_version}）"
            )
            print(f"既有结论：{result['reference']}")
        else:
            print(f"复跑不一致：批次 {batch_id} 有 {len(differences)} 处差异")
            for diff in differences:
                if diff["kind"] == "changed":
                    print(f"  - {diff['key']}：字段 {'、'.join(diff['fields'])} 不一致")
                elif diff["kind"] == "missing_in_replay":
                    print(f"  - {diff['key']}：复跑缺少该键")
                else:
                    print(f"  - {diff['key']}：复跑多出该键")
            print(f"既有结论：{result['reference']}")
    if differences:
        print(
            f"[error] REPLAY_MISMATCH: 复跑结果与既有结论不一致（{len(differences)} 处差异）",
            file=sys.stderr,
        )
        return EXIT_FAIL
    return EXIT_OK


# ---------------------------------------------------------------------------
# export
# ---------------------------------------------------------------------------


def cmd_export(args: argparse.Namespace) -> int:
    catalog = load_catalog(args.catalog)
    try:
        exported = export_baseline(
            args.reports,
            args.batch,
            catalog,
            out_path=args.out,
        )
    except BaselineError as exc:
        raise CliError(exc.code, exc.message) from exc
    baseline = exported["baseline"]
    if args.json:
        _print_json({**baseline, "path": exported["path"]})
    else:
        for line in format_baseline_summary(baseline):
            print(line)
        print(f"基准清单：{exported['path']}")
    return EXIT_OK


# ---------------------------------------------------------------------------
# doctor
# ---------------------------------------------------------------------------


def cmd_doctor(args: argparse.Namespace) -> int:
    report = run_doctor(catalog_path=args.catalog)
    if args.json:
        _print_json(report)
    else:
        for line in format_doctor_report(report):
            print(line)
    if not report["ok"]:
        pairs = [f"{item['name']}={item['code']}" for item in report["failed"]]
        print(f"[error] DOCTOR_FAILED: 启动自检未通过：{'; '.join(pairs)}", file=sys.stderr)
        return EXIT_FAIL
    return EXIT_OK


# ---------------------------------------------------------------------------
# bench
# ---------------------------------------------------------------------------


def _load_bench_baseline() -> Any:
    """载入反例基线模块（tests/bench/baseline_scalar.py：只作 benchmark 对照，不是产品判定路径）。"""
    path = Path(__file__).resolve().parent.parent / "tests" / "bench" / "baseline_scalar.py"
    if not path.is_file():
        raise CliError(
            "BENCH_BASELINE_MISSING",
            f"找不到反例基线模块：{path}（bench 需要 tests/bench/baseline_scalar.py）",
        )
    spec = importlib.util.spec_from_file_location("_fee_audit_bench_baseline", path)
    if spec is None or spec.loader is None:
        raise CliError("BENCH_BASELINE_INVALID", f"无法载入反例基线模块：{path}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # 基线模块损坏同样明确报错
        raise CliError("BENCH_BASELINE_INVALID", f"反例基线模块载入失败：{type(exc).__name__}: {exc}") from exc
    return module


def cmd_bench(args: argparse.Namespace) -> int:
    catalog = load_catalog(args.catalog)
    baseline = _load_bench_baseline()
    cases = baseline.benchmark_cases()
    result = run_benchmark(catalog, cases, baseline.baseline_verdict)
    paths = write_bench_reports(result, args.out or None)
    engine, base = result["engine"], result["baseline"]
    payload = {
        "gate_passed": result["gate_passed"],
        "engine": engine,
        "baseline": base,
        "precision_gap": result["precision_gap"],
        "recall_gap": result["recall_gap"],
        "cases": len(cases),
        "paths": paths,
    }
    if args.json:
        _print_json(payload)
    else:
        print(
            f"基线 precision={base['precision']:.4f} recall={base['recall']:.4f} 拒判率={base['reject_rate']:.4f} "
            f"(TP/FP/FN={base['tp']}/{base['fp']}/{base['fn']}) | 引擎 precision={engine['precision']:.4f} "
            f"recall={engine['recall']:.4f} 拒判率={engine['reject_rate']:.4f} "
            f"(TP/FP/FN={engine['tp']}/{engine['fp']}/{engine['fn']})"
        )
        print(
            f"基线误报 {len(result['baseline_false_positives'])} 条 / 基线漏判违规 "
            f"{len(result['baseline_missed_violations'])} 条 / 门槛{'通过' if result['gate_passed'] else '未过'}"
        )
        print(f"报告：{paths['json']} / {paths['md']}")
    if not result["gate_passed"]:
        print(
            "[error] BENCH_GATE_FAILED: benchmark 门槛未过：引擎 precision 须 ≥0.95 且高于基线",
            file=sys.stderr,
        )
        return EXIT_FAIL
    return EXIT_OK


# ---------------------------------------------------------------------------
# confirm（长连接断线时的等价确认入口：与卡片按钮共用同一状态机与写回出口）
# ---------------------------------------------------------------------------


def _seed_state_from_reports(conn: Any, batch_id: str, reports_root: Path) -> dict[str, Any] | None:
    """状态库里还没有本批时，从 reports/<batch>/conclusion.json 幂等导入（不覆盖已有状态）。"""
    conclusion_path = reports_root / batch_id / "conclusion.json"
    if not conclusion_path.is_file():
        return None
    try:
        records = load_conclusion(conclusion_path)
    except CardAssemblyError as exc:
        raise CliError(exc.code, exc.message) from exc
    if not records:
        return None

    manifest: dict[str, Any] = {}
    manifest_path = reports_root / batch_id / "run_manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            manifest = {}

    if store.get_batch(conn, batch_id) is None:
        catalog_version = str(
            manifest.get("catalog_version")
            or next((r.get("catalog_version") for r in records if r.get("catalog_version")), "")
            or ""
        )
        stay_count = len({str(r["stay_no"]) for r in records})
        store.save_batch(
            conn,
            batch_id,
            catalog_version=catalog_version,
            input_fingerprint=str(manifest.get("input_fingerprint") or ""),
            stay_count=stay_count,
            verdict_count=len(records),
            status="judged",
            meta={
                "source": str(conclusion_path).replace("\\", "/"),
                "imported_from": "conclusion.json",
                "cli_import": True,
            },
        )
    written = store.save_verdicts(conn, batch_id, records)
    return {
        "source": str(conclusion_path).replace("\\", "/"),
        "accepted": written.accepted,
        "rejected": written.rejected,
        "rejected_by_field": dict(written.rejected_by_field),
    }


def run_confirm(
    *,
    batch_id: str,
    stay_no: str,
    item_code: str,
    operator: str,
    action: str = ACTION_CONFIRM,
    reason: str | None = None,
    explanation: str | None = None,
    state_db: str | None = None,
    reports_root: str = "reports/",
    outbound: Any | None = None,
    now: str | None = None,
) -> dict[str, Any]:
    """CLI 确认 / 退回：走 ``CardActionExecutor``（与卡片按钮同一状态机、同一幂等写回出口）。

    状态库里没有该批时先从 ``reports/<batch>/conclusion.json`` 幂等导入；默认出站只用环境变量凭据
    （``CF_HIS_BASE_URL`` / ``CF_HIS_TOKEN``），缺凭据返回 ``writeback_failed``（不指向任何 mock）。
    """
    batch_id = str(batch_id or "").strip()
    stay_no = str(stay_no or "").strip()
    item_code = str(item_code or "").strip()
    operator = str(operator or "").strip()
    if not batch_id:
        raise CliError("MISSING_ARGUMENT", "必须提供批次号 --batch")
    if not stay_no or not item_code:
        raise CliError("MISSING_ARGUMENT", "必须同时提供住院号 --stay 与项目编码 --item")
    if not operator:
        raise CliError("MISSING_OPERATOR", "必须提供操作人 --operator（工号/姓名），用于确认回执与审计留痕")
    if action not in (ACTION_CONFIRM, ACTION_REJECT):
        raise CliError("UNKNOWN_ACTION", f"未知确认动作 {action!r}：只允许 confirm / reject")

    conn = store.open_store(state_db)
    try:
        row = store.get_verdict(conn, batch_id, stay_no, item_code)
        imported: dict[str, Any] | None = None
        if row is None:
            imported = _seed_state_from_reports(conn, batch_id, Path(reports_root))
            row = store.get_verdict(conn, batch_id, stay_no, item_code)
        if row is None:
            raise CliError(
                "UNKNOWN_VERDICT",
                f"状态库与结论文件中都找不到这一笔：批次 {batch_id} · {stay_no}+{item_code}",
            )
        executor = CardActionExecutor(conn, outbound=outbound)
        result = executor.execute(
            action=action,
            batch_id=batch_id,
            stay_no=stay_no,
            item_code=item_code,
            operator=operator,
            timestamp=now or store.utc_now(),
            reject_reason=(reason or "CLI 退回") if action == ACTION_REJECT else None,
            explanation=explanation,
        )
        if imported is not None:
            result["imported"] = imported
        return result
    finally:
        conn.close()


def _format_confirm_result(result: dict[str, Any]) -> list[str]:
    lines = [f"批次 {result['batch_id']} · {result['stay_no']}+{result['item_code']}"]
    lines.append(f"操作人：{result['operator']}")
    lines.append(f"动作：{'退回' if result['action'] == ACTION_REJECT else '确认写回'}")
    lines.append(f"状态：{result.get('state_before')} → {result.get('state_after')}")
    lines.append(f"回执号：{result.get('ticket_no') or '—'}")
    lines.append(f"出站调用：{int(result.get('outbound_calls') or 0)} 次")
    imported = result.get("imported")
    if imported:
        lines.append(
            f"状态库导入：{imported['source']}（接收 {imported['accepted']} 笔 / 拒收 {imported['rejected']} 笔）"
        )
    lines.append(f"结果：{result.get('message')}")
    return lines


def cmd_confirm(args: argparse.Namespace) -> int:
    action = ACTION_REJECT if args.reject else ACTION_CONFIRM
    try:
        result = run_confirm(
            batch_id=args.batch,
            stay_no=args.stay,
            item_code=args.item,
            operator=args.operator,
            action=action,
            reason=args.reason,
            explanation=args.explanation,
            state_db=args.state_db,
            reports_root=args.reports,
        )
    except StoreError as exc:
        raise CliError("STATE_STORE_ERROR", str(exc)) from exc
    if args.json:
        _print_json(result)
    else:
        for line in _format_confirm_result(result):
            print(line)
    if not result.get("ok"):
        code = result.get("error_code") or "CONFIRM_FAILED"
        print(f"[error] {code}: {result.get('message')}", file=sys.stderr)
        return EXIT_FAIL
    return EXIT_OK


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m fee_audit.cli",
        description="住院按日计费核查系统 · 命令行入口（run / replay / export / doctor / bench / confirm）",
    )
    parser.add_argument("--catalog", default=None, help="核查项目目录路径（默认用内置目录）")
    sub = parser.add_subparsers(dest="command", required=True, metavar="{run,replay,export,doctor,bench,confirm}")

    run = sub.add_parser("run", help="跑一批投递文件，逐笔判定并落批次结论文件")
    run.add_argument("--batch", required=True, help="批次投递目录（或单个文件）")
    run.add_argument("--out", default="reports/", help="结论产物根目录（默认 reports/）")
    run.set_defaults(func=cmd_run)

    replay = sub.add_parser("replay", help="同参复跑一批投递文件，与既有结论逐字段比对（复现性核对）")
    replay.add_argument("--batch", required=True, help="批次投递目录（或单个文件），与首次 run 相同")
    replay.add_argument("--out", default="reports/", help="既有产物根目录（默认 reports/，读取其中 conclusion.json 作基准）")
    replay.add_argument("--batch-id", default=None, help="批次号（默认取投递目录名）")
    replay.add_argument("--json", action="store_true", help="输出 JSON 复跑比对结果")
    replay.set_defaults(func=cmd_replay)

    export = sub.add_parser("export", help="产出合规按日计费基准清单 reports/<batch>/baseline.json（最多可计天数）")
    export.add_argument("--batch", required=True, help="批次号（对应 reports/<batch>/conclusion.json）")
    export.add_argument("--reports", default="reports/", help="结论产物根目录（默认 reports/）")
    export.add_argument("--out", default=None, help="基准清单输出路径（默认 reports/<batch>/baseline.json）")
    export.add_argument("--json", action="store_true", help="输出 JSON 基准清单")
    export.set_defaults(func=cmd_export)

    doctor = sub.add_parser("doctor", help="启动自检：凭据位 / 视图连通性 / 长连接订阅状态 / 目录口径完整性")
    doctor.add_argument("--json", action="store_true", help="输出 JSON 自检报告")
    doctor.set_defaults(func=cmd_doctor)

    bench = sub.add_parser("bench", help="朴素标量基线 vs 区间包含引擎的误报率对比（门槛 precision ≥ 0.95 且高于基线）")
    bench.add_argument("--out", default=None, help="benchmark 报告输出目录（默认 项目 reports/）")
    bench.add_argument("--json", action="store_true", help="输出 JSON 对比结果")
    bench.set_defaults(func=cmd_bench)

    confirm = sub.add_parser(
        "confirm",
        help="长连接断线时的等价确认入口：与卡片按钮共用同一状态机与写回出口",
        description=(
            "确认 / 退回一笔逐笔判定。走与飞书卡片按钮、企微模板卡片、群回复指令相同的状态机与"
            "幂等写回出口；写回凭据只读环境变量 CF_HIS_BASE_URL / CF_HIS_TOKEN。"
        ),
    )
    confirm.add_argument("--batch", required=True, help="批次号")
    confirm.add_argument("--stay", required=True, help="住院号（stay_no）")
    confirm.add_argument("--item", required=True, help="项目编码（item_code）")
    confirm.add_argument("--operator", required=True, help="操作人工号或姓名（写入确认回执与审计留痕）")
    confirm.add_argument("--reject", action="store_true", help="退回该笔（不写回 HIS）；默认是确认写回")
    confirm.add_argument("--reason", default=None, help="退回原因（仅 --reject 时使用）")
    confirm.add_argument("--explanation", default=None, help="确认说明（写入写回报文，可空）")
    confirm.add_argument("--state-db", default=None, help="状态库路径（默认 环境变量 CF_STATE_DB，否则 state/fee_audit_state.sqlite3）")
    confirm.add_argument("--reports", default="reports/", help="结论产物根目录：状态库缺该批时从此导入 reports/<batch>/conclusion.json")
    confirm.add_argument("--json", action="store_true", help="输出 JSON 结果")
    confirm.set_defaults(func=cmd_confirm)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except CliError as exc:
        print(f"[error] {exc.code}: {exc.message}", file=sys.stderr)
        return exc.exit_code
    except (FileDropError, CatalogError, ValueError, StoreError, BaselineError, AdapterError, BenchmarkError) as exc:
        code = getattr(exc, "code", None) or type(exc).__name__
        print(f"[error] {code}: {exc}", file=sys.stderr)
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
