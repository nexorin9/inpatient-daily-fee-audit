"""任务 46：scripts/verify.sh 一键验收脚本（安装 → 运行 → 金标准回归 → bench）。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
VERIFY_SCRIPT = PROJECT_ROOT / "scripts" / "verify.sh"
BASH = shutil.which("bash")

pytestmark = pytest.mark.skipif(BASH is None, reason="本机没有 bash，无法执行 scripts/verify.sh")


def _msys(path: Path | str) -> str:
    """把 Windows 盘符路径转成 Git Bash 可读的 /c/... 形式；POSIX 路径原样返回。"""
    text = Path(path).as_posix()
    if len(text) > 2 and text[1] == ":" and text[0].isalpha():
        return f"/{text[0].lower()}{text[2:]}"
    return text


def _env(**extra: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("CF_")}
    env.pop("PYTHONPATH", None)
    env.update(extra)
    return env


def _run_verify(script: Path, cwd: Path, env: dict[str, str], *args: str, timeout: int = 480):
    return subprocess.run(
        [BASH, _msys(script), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        check=False,
        timeout=timeout,
    )


def _copy_minimal_project(dest: Path) -> Path:
    """拷贝 verify.sh 各步真正需要的最小项目树（不含 __pycache__/reports），用于失败路径测试。"""
    ignore = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache")
    shutil.copytree(PROJECT_ROOT / "scripts", dest / "scripts", ignore=ignore)
    shutil.copytree(PROJECT_ROOT / "fee_audit", dest / "fee_audit", ignore=ignore)
    for rel in ("samples", "gold", "bench"):
        shutil.copytree(PROJECT_ROOT / "tests" / rel, dest / "tests" / rel, ignore=ignore)
    shutil.copy2(PROJECT_ROOT / "requirements.txt", dest / "requirements.txt")
    return dest


def test_verify_help_列出四步用法且退出0():
    proc = _run_verify(VERIFY_SCRIPT, PROJECT_ROOT, _env(), "--help")
    assert proc.returncode == 0, proc.stderr
    for marker in ("安装", "运行", "金标准回归", "bench", "VERIFY_VENV", "VERIFY_SKIP_INSTALL"):
        assert marker in proc.stdout, f"--help 缺少 {marker}"
    assert "set -u" not in proc.stdout


def test_verify在干净环境跑通并验证失败环节返回非0(tmp_path: Path):
    """① 全新 venv（无任何预装依赖）一条命令跑通四步；② 失败步骤立即非 0 退出并指明环节。"""
    venv_dir = tmp_path / "clean-venv"
    log_dir = tmp_path / "logs-ok"
    assert not venv_dir.exists()

    ok = _run_verify(
        VERIFY_SCRIPT,
        PROJECT_ROOT,
        _env(VERIFY_VENV=_msys(venv_dir), VERIFY_LOG_DIR=_msys(log_dir)),
    )
    assert ok.returncode == 0, f"stdout:\n{ok.stdout[-3000:]}\nstderr:\n{ok.stderr[-3000:]}"

    # 四步齐全且顺序正确
    steps = [
        "== 环境准备：建 venv + 装依赖 ==",
        "== 运行：样例批次一条命令出结论（run） ==",
        "== 验证一：金标准回归（88 例） ==",
        "== 验证二：基线对比 benchmark（precision 门槛） ==",
        "验收全部通过：安装 → 运行 → 金标准回归 → bench",
    ]
    positions = [ok.stdout.find(step) for step in steps]
    assert all(pos >= 0 for pos in positions), f"缺少步骤输出：{steps}"
    assert positions == sorted(positions), "四步应按 安装→运行→金标准→bench 顺序输出"
    assert "计费 12 天 / 按本院口径可计 9 天 / 差 3 天" in ok.stdout
    assert "金标准 88 例：precision=1.0000" in ok.stdout and "门槛=通过" in ok.stdout
    assert "门槛通过" in ok.stdout
    for artifact in (
        "batch_20260315/conclusion.json",
        "batch_20260315/run_manifest.json",
        "gold-matrix.json",
        "gold-matrix.md",
        "bench-baseline-vs-engine.json",
        "bench-baseline-vs-engine.md",
    ):
        assert (PROJECT_ROOT / "reports" / artifact).is_file(), f"缺少产物 reports/{artifact}"

    # 日志：每步一份，非空
    logs = sorted(p.name for p in log_dir.glob("*.log"))
    assert logs == ["01-env.log", "02-run.log", "03-gold.log", "04-bench.log"]
    assert all((log_dir / name).stat().st_size > 0 for name in logs)

    # 干净 venv：依赖确实装进了这个新 venv（不是借宿主机 site-packages）
    venv_py = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    assert venv_py.is_file()
    probe = subprocess.run(
        [str(venv_py), "-c", "import httpx, openpyxl, pytest, websockets; print(pytest.__file__)"],
        capture_output=True, text=True, check=False, env=_env(),
    )
    assert probe.returncode == 0, probe.stderr
    assert str(venv_dir).lower() in probe.stdout.strip().lower().replace("\\", "/") or "clean-venv" in probe.stdout

    # ② 失败路径 A：运行环节失败（删掉投递目录）→ 非 0、指出失败环节、不继续后续步骤
    broken = _copy_minimal_project(tmp_path / "broken-run")
    shutil.rmtree(broken / "tests" / "samples" / "batch_20260315")
    fail_run = _run_verify(
        broken / "scripts" / "verify.sh",
        broken,
        _env(
            VERIFY_VENV=_msys(venv_dir),
            VERIFY_SKIP_INSTALL="1",
            VERIFY_LOG_DIR=_msys(tmp_path / "logs-fail-run"),
        ),
    )
    assert fail_run.returncode != 0
    assert "[OK] 环境准备" in fail_run.stdout, "失败前已完成的环节应标记 OK"
    assert "[FAIL] 环节「运行：样例批次一条命令出结论（run）」失败（退出码" in fail_run.stderr
    assert "BATCH_NOT_FOUND" in fail_run.stderr
    assert "验收全部通过" not in fail_run.stdout, "失败后不得打印验收通过，也不得继续后续步骤"
    assert not (broken / "reports" / "gold-matrix.json").exists()

    # ② 失败路径 B：环境准备环节失败（基础解释器非 0）→ 原样非 0 退出并指明环节
    fail_env = _run_verify(
        broken / "scripts" / "verify.sh",
        broken,
        _env(
            VERIFY_VENV=_msys(tmp_path / "never-created-venv"),
            VERIFY_PYTHON="/usr/bin/false",
            VERIFY_LOG_DIR=_msys(tmp_path / "logs-fail-env"),
        ),
    )
    assert fail_env.returncode != 0
    assert "[FAIL] 环节「环境准备：建 venv + 装依赖」失败（退出码" in fail_env.stderr
    assert "== 运行" not in fail_env.stdout
    assert not (tmp_path / "never-created-venv").exists()
