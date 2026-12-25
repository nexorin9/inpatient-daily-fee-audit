"""步骤执行器：按计划逐步执行，证据并进同一 JSON。

形态沿用参考实现（`Case_level.py` 定量步 / 定性步两段 + `utils.py` 读上游产物）：
  · 定量步：解析依赖 → 调用执行器（固定签名 fn(inputs, save_dir, save_name)）→ 写产物
  · 定性步：按依赖 id 从上游 JSON 取 `step_<dep_id>` → 出结论 → 写产物
  · 每个步骤的产物都写进同一个批次产物目录，文件名与键名一一对应

本产品不做运行时业务代码生成：执行器必须在目录里声明，且只读取数、只写结论。
"""

from __future__ import annotations

import json
import os
from typing import Any, Callable

from .planner import Step

# 固定签名的执行器：(inputs, save_dir, save_name) -> payload
ToolFn = Callable[[list[str], str, str], Any]


def read_prev_output(save_dir: str, filename: str, dep_id: int) -> tuple[Any, str | None]:
    """读取上游步骤产物。

    对齐参考实现 `utils.read_prev_output` 的行为：JSON 文件优先取 `step_<dep_id>` 键，
    取不到时退回整个文件；文件缺失返回 (None, None)；读取异常不抛出，返回可读错误文本。
    """
    if not filename:
        return None, None
    path = os.path.join(save_dir, filename)
    if not os.path.exists(path):
        return None, None

    if filename.lower().endswith(".json"):
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            key = f"step_{dep_id}"
            val = data.get(key, data)
            return val, None
        except Exception as exc:  # 读取失败不中断批次，留可读错误
            return f"[error reading {filename}: {exc}]", None

    try:
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            return f.read().strip(), None
    except Exception as exc:
        return f"[error reading {filename}: {exc}]", None


def write_step_output(save_dir: str, filename: str, step_id: int, payload: Any) -> str:
    """把步骤产物写进批次产物目录，键名为 `step_<step_id>`。"""
    os.makedirs(save_dir, exist_ok=True)
    path = os.path.join(save_dir, filename)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({f"step_{step_id}": payload}, f, ensure_ascii=False, indent=2)
    return path


def run_plan(
    plan: list[Step],
    *,
    batch_input: str,
    save_dir: str,
    tool_fns: dict[str, ToolFn],
) -> dict[int, Any]:
    """按计划逐步执行，返回 {步骤 id: 产物}。"""
    by_id = {step.id: step for step in plan}
    results: dict[int, Any] = {}

    for step in plan:
        if step.kind == "quantitative":
            resolved: list[str] = []
            for dep in step.input_type:
                if dep == 0:
                    resolved.append(batch_input)
                else:
                    resolved.append(os.path.join(save_dir, by_id[dep].output_path))
            fn = tool_fns.get(step.tool)
            if fn is None:
                raise KeyError(f"执行器未注册：{step.tool}")
            payload = fn(resolved, save_dir, step.output_path)
        else:
            # 定性步：按依赖 id 取上游产物（与参考实现一致）
            upstream: list[Any] = []
            for dep in step.input_type:
                if dep == 0:
                    upstream.append(batch_input)
                    continue
                value, _ = read_prev_output(save_dir, by_id[dep].output_path, dep)
                upstream.append(value)
            fn = tool_fns.get(step.tool)
            if fn is None:
                raise KeyError(f"执行器未注册：{step.tool}")
            payload = fn(upstream, save_dir, step.output_path)

        write_step_output(save_dir, step.output_path, step.id, payload)
        results[step.id] = payload

    return results
