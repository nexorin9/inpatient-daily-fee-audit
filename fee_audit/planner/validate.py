"""批次步骤计划的硬校验。

沿用参考实现「计划先校验再执行」的做法：工具名必须在目录内、依赖不得前向引用、
判定步必须引用上游产物。三条任一不通过即报错，不做「静默跳过」。
"""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:  # pragma: no cover - 仅类型提示
    from .planner import Step


class PlanValidationError(ValueError):
    """步骤计划不合法。"""


def validate_plan(steps: list["Step"], tool_names: tuple[str, ...]) -> None:
    """校验步骤计划的依赖有序性与目录约束。"""
    known = {step.id for step in steps}
    by_id = {step.id: step for step in steps}

    for step in steps:
        # ① 工具必须在目录暴露的执行器内
        if step.tool not in tool_names:
            raise PlanValidationError(
                f"步骤 {step.id} 引用了目录中不存在的执行器：{step.tool}"
            )

        # ② 依赖不得前向引用（依赖的步骤必须已在前面执行完）
        for dep in step.input_type:
            if dep != 0 and dep not in known:
                raise PlanValidationError(f"步骤 {step.id} 依赖了不存在的步骤：{dep}")
            if dep != 0 and dep >= step.id:
                raise PlanValidationError(
                    f"步骤 {step.id} 前向引用了步骤 {dep}（依赖必须先于本步执行）"
                )

        # ③ 判定步（final indicator）必须引用上游产物，不得凭空出结论
        if step.output_type == "final indicator":
            upstream = [dep for dep in step.input_type if dep != 0]
            if not upstream:
                raise PlanValidationError(
                    f"判定步骤 {step.id} 没有引用任何上游产物，不能出结论"
                )
            for dep in upstream:
                if by_id[dep].output_type == "final indicator":
                    raise PlanValidationError(
                        f"判定步骤 {step.id} 依赖了另一个判定步骤 {dep}，依赖链不合法"
                    )
