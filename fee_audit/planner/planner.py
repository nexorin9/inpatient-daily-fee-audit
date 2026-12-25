"""批次步骤计划器：核查目录 + 批次 → 确定性有序步骤。

参考实现的「目录 → 有序步骤计划」形态被改写为院内形态：
  · 目录（toolset.json 描述可用工具）→ 本院《按日计费核查项目目录》
  · 计划（LLM 生成的自由计划）→ 确定性展开的两步计划（取数步 → 判定步）
  · 计划校验（三条硬约束）→ 工具在目录内 / 依赖不前向引用 / 判定步必须引用上游

判定步不接自由文本，只接上游产物；本轮不移植源产品的运行时代码生成。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from .validate import validate_plan

if TYPE_CHECKING:  # pragma: no cover - 仅类型提示
    from ..catalog.schema import Catalog


@dataclass(frozen=True)
class Step:
    """一个批次步骤。

    kind: quantitative = 取数步（产出数据），qualitative = 判定步（产出结论）
    input_type: 依赖的步骤 id 列表，0 表示批次输入本身
    output_path: 步骤产物文件名（相对批次产物目录）
    output_type: 产物类型；`final indicator` 表示最终判定产物
    """

    id: int
    kind: str
    tool: str
    action: str = ""
    input_type: list[int] = field(default_factory=list)
    output_path: str = ""
    output_type: str = ""

    @property
    def output_key(self) -> str:
        """步骤产物在 JSON 中的键名。

        沿用参考实现「证据并进同一 JSON 键」的形态：键名固定为 `step_<id>`，
        下游按依赖 id 直接取 `step_<dep_id>`。
        """
        return f"step_{self.id}"


def build_plan(catalog: "Catalog") -> list[Step]:
    """由核查目录展开本批次的确定性步骤计划。"""
    steps = [
        Step(
            id=1,
            kind="quantitative",
            tool="load_batch",
            action="读取批次投递目录，归一为统一内部结构 StayRecord",
            input_type=[0],
            output_path="step_1.json",
            output_type="stay records",
        ),
        Step(
            id=2,
            kind="qualitative",
            tool="audit_items",
            action="按目录口径逐笔判定，给出违规 / 合规 / 不可判定与依据行",
            input_type=[1],
            output_path="step_2.json",
            output_type="final indicator",
        ),
    ]
    validate_plan(steps, catalog.tool_names)
    return steps
