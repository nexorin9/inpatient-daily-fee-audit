#!/usr/bin/env bash
# 一键验收：安装 → 运行 → 金标准回归 → 基准对比（bench）
#
# 用法：
#   bash scripts/verify.sh          # Git Bash / Linux / macOS 均可
#   bash scripts/verify.sh --help
#
# 可选环境变量（默认值即可直接用）：
#   VERIFY_VENV           虚拟环境目录（默认 <项目根>/.venv）
#   VERIFY_PYTHON         建 venv 用的基础解释器（默认 python3，回退 python）
#   VERIFY_SKIP_INSTALL=1 跳过 pip install（离线复验；要求该 venv 已装好依赖）
#   VERIFY_LOG_DIR        各步日志目录（默认 <项目根>/logs/verify）
#
# 约定：每一步的完整输出落在日志里并在终端回显；任一步失败立即以非 0 退出，
#       并打印失败环节名称、退出码与日志尾部 —— 绝不吞掉失败继续往下跑。

set -u

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$ROOT" || exit 1

VENV_DIR="${VERIFY_VENV:-$ROOT/.venv}"
LOG_DIR="${VERIFY_LOG_DIR:-$ROOT/logs/verify}"
mkdir -p "$LOG_DIR"

if [ -n "${VERIFY_PYTHON:-}" ]; then
  BASE_PY="$VERIFY_PYTHON"
elif command -v python3 >/dev/null 2>&1; then
  BASE_PY="python3"
else
  BASE_PY="python"
fi

case "$(uname -s)" in
  MINGW*|MSYS*|CYGWIN*) VENV_PY="$VENV_DIR/Scripts/python.exe" ;;
  *) VENV_PY="$VENV_DIR/bin/python" ;;
esac

usage() {
  sed -n '2,/^set -u/p' "${BASH_SOURCE[0]}" | grep '^#' | sed 's/^# \{0,1\}//'
}

if [ "${1:-}" = "--help" ] || [ "${1:-}" = "-h" ]; then
  usage
  exit 0
fi

run_step() {
  local name="$1"
  local log_name="$2"
  shift 2
  local log="$LOG_DIR/$log_name.log"
  echo ""
  echo "== ${name} =="
  "$@" >"$log" 2>&1
  local code=$?
  if [ "$code" -ne 0 ]; then
    echo "[FAIL] 环节「${name}」失败（退出码 ${code}）；日志：$log" >&2
    echo "---- 日志最后 40 行 ----" >&2
    tail -n 40 "$log" >&2
    exit "$code"
  fi
  cat "$log"
  echo "[OK] ${name}（日志：$log）"
}

step_env() {
  if [ ! -x "$VENV_PY" ] && [ ! -f "$VENV_PY" ]; then
    echo "创建虚拟环境：$VENV_DIR（基础解释器：$BASE_PY）"
    "$BASE_PY" -m venv "$VENV_DIR" || return 1
  fi
  # venv 建好后按实际布局确定解释器路径
  if [ -x "$VENV_DIR/Scripts/python.exe" ]; then
    VENV_PY="$VENV_DIR/Scripts/python.exe"
  elif [ -x "$VENV_DIR/bin/python" ]; then
    VENV_PY="$VENV_DIR/bin/python"
  fi
  echo "虚拟环境解释器：$VENV_PY"
  if [ "${VERIFY_SKIP_INSTALL:-0}" = "1" ]; then
    echo "VERIFY_SKIP_INSTALL=1：跳过 pip install（要求该 venv 已装好 requirements.txt）"
  else
    echo "安装依赖：requirements.txt（httpx / openpyxl / websockets / pytest）"
    "$VENV_PY" -m pip install --disable-pip-version-check -q -r requirements.txt || return 1
  fi
  "$VENV_PY" - <<'PY' || return 1
import httpx
import openpyxl
import pytest

print(f"依赖自检通过：httpx {httpx.__version__} / openpyxl {openpyxl.__version__} / pytest {pytest.__version__}")
try:
    import websockets

    print(f"长连接依赖：websockets {websockets.__version__}（飞书长连接可用）")
except Exception as exc:  # 缺失不阻断验收：运行期明确降级到回复指令 / CLI 确认
    print(f"长连接依赖：websockets 未安装（{type(exc).__name__}）；飞书长连接将降级到回复指令 / CLI 确认")
PY
}

step_run() {
  echo "命令：python -m fee_audit.cli run --batch tests/samples/batch_20260315 --out reports/"
  "$VENV_PY" -m fee_audit.cli run --batch tests/samples/batch_20260315 --out reports/ || return 1
  "$VENV_PY" - <<'PY' || return 1
import json
from pathlib import Path

conclusion_path = Path("reports/batch_20260315/conclusion.json")
manifest_path = Path("reports/batch_20260315/run_manifest.json")
conclusion = json.loads(conclusion_path.read_text(encoding="utf-8"))
assert len(conclusion) == 7, f"结论笔数应为 7，实际 {len(conclusion)}"
verdict = conclusion["S2026-0001+ZL0010"]
assert (verdict["billed_days"], verdict["billable_days"], verdict["diff_days"]) == (12, 9, 3), verdict
assert all(item.get("catalog_version") for item in conclusion.values())
assert manifest_path.is_file()
print("核对：结论文件 7 笔；S2026-0001+ZL0010 计费 12 天 / 按本院口径可计 9 天 / 差 3 天；每笔带口径版本")
print(f"产物：{conclusion_path} / {manifest_path}")
PY
}

step_gold() {
  echo "命令：python -m fee_audit.engine.evaluate（金标准 88 例回归并落 reports/gold-matrix.*）"
  "$VENV_PY" -m fee_audit.engine.evaluate || return 1
  for artifact in reports/gold-matrix.json reports/gold-matrix.md reports/gold-matrix.misses.json; do
    if [ ! -f "$artifact" ]; then
      echo "缺少金标准回归产物：$artifact" >&2
      return 1
    fi
  done
  echo "产物：reports/gold-matrix.json / reports/gold-matrix.md / reports/gold-matrix.misses.json"
}

step_bench() {
  echo "命令：python -m fee_audit.cli bench --out reports"
  "$VENV_PY" -m fee_audit.cli bench --out reports || return 1
  for artifact in reports/bench-baseline-vs-engine.json reports/bench-baseline-vs-engine.md; do
    if [ ! -f "$artifact" ]; then
      echo "缺少 benchmark 产物：$artifact" >&2
      return 1
    fi
  done
  echo "产物：reports/bench-baseline-vs-engine.json / reports/bench-baseline-vs-engine.md"
}

print_summary() {
  echo ""
  echo "============================================================"
  echo "验收全部通过：安装 → 运行 → 金标准回归 → bench"
  echo "虚拟环境：$VENV_DIR"
  echo "产物："
  echo "  · 批次结论    reports/batch_20260315/conclusion.json"
  echo "  · 运行摘要    reports/batch_20260315/run_manifest.json"
  echo "  · 金标准矩阵  reports/gold-matrix.md / reports/gold-matrix.json"
  echo "  · 基准对比    reports/bench-baseline-vs-engine.md / reports/bench-baseline-vs-engine.json"
  echo "日志：$LOG_DIR"
  echo "============================================================"
}

run_step "环境准备：建 venv + 装依赖" "01-env" step_env
run_step "运行：样例批次一条命令出结论（run）" "02-run" step_run
run_step "验证一：金标准回归（88 例）" "03-gold" step_gold
run_step "验证二：基线对比 benchmark（precision 门槛）" "04-bench" step_bench

print_summary
exit 0
