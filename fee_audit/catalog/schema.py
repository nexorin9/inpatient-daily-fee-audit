"""核查项目目录（catalog）与口径参数（caliber）的数据模型与加载。

目录是版本化资产：`catalog_version` 写进每一条结论，事后可复核「当时按哪套口径判的」。
口径参数可空 —— 可空即「本院还没定」，依赖它的判定一律拒判（undetermined），不得兜底。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CATALOG_FILE = Path(__file__).with_name("daily_fee_catalog.json")


class CatalogError(ValueError):
    """目录本身不合法（版本号缺失、条目缺字段等）。"""


@dataclass(frozen=True)
class Caliber:
    """本院按日计费口径参数。任一字段为 None 表示该口径未配置。"""

    day_boundary: str | None = None
    count_discharge_day: bool | None = None
    count_transfer_day: int | None = None
    count_op_day: bool | None = None
    op_day_source: str | None = None

    def missing_keys(self) -> list[str]:
        """返回未配置的口径参数名（供判定层判定「判不了」）。"""
        missing = []
        for name in (
            "day_boundary",
            "count_discharge_day",
            "count_transfer_day",
            "count_op_day",
        ):
            if getattr(self, name) is None:
                missing.append(name)
        return missing

    def to_dict(self) -> dict[str, Any]:
        return {
            "day_boundary": self.day_boundary,
            "count_discharge_day": self.count_discharge_day,
            "count_transfer_day": self.count_transfer_day,
            "count_op_day": self.count_op_day,
            "op_day_source": self.op_day_source,
        }


@dataclass(frozen=True)
class CatalogEntry:
    """一条核查项目：判定算子 + 依据条款号 + 严重度权重 + 取数字段映射。"""

    id: str
    kind: str
    source: str
    operator: str
    basis: str
    severity_weight: float | None
    output_type: str
    field_map: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True)
class Catalog:
    """核查项目目录：一个版本 + 一组口径参数 + 一组核查条目。"""

    catalog_version: str
    caliber: Caliber
    entries: tuple[CatalogEntry, ...]
    daily_items: dict[str, str]
    title: str = ""
    owner: str = ""
    #: 可疑度分级阈值（来自院内目录；缺失时判定层走均匀退化，不默认判高/判低）
    severity_thresholds: dict[str, float] | None = None

    def entry(self, entry_id: str) -> CatalogEntry:
        for entry in self.entries:
            if entry.id == entry_id:
                return entry
        raise CatalogError(f"目录中不存在核查项：{entry_id}")

    def is_daily_item(self, item_code: str) -> bool:
        """按日计费项目目录之外的项目不参与 R1（避免误判），且这不是拒判。"""
        return item_code in self.daily_items

    @property
    def tool_names(self) -> tuple[str, ...]:
        """目录暴露给计划器使用的执行器名称（对应参考实现的 toolset）。"""
        return ("load_batch", "audit_items")


def load_catalog(path: str | Path | None = None) -> Catalog:
    """从 JSON 载入目录并做结构校验。"""
    catalog_path = Path(path) if path else CATALOG_FILE
    if not catalog_path.exists():
        raise CatalogError(f"核查项目目录不存在：{catalog_path}")
    raw = json.loads(catalog_path.read_text(encoding="utf-8"))

    version = str(raw.get("catalog_version") or "").strip()
    if not version:
        raise CatalogError("目录缺少 catalog_version，无法留痕")
    if not any(ch.isdigit() for ch in version):
        raise CatalogError(f"catalog_version 格式非法（应为形如 2026-12-01 的版本号）：{version}")

    caliber_raw = raw.get("caliber") or {}
    caliber = Caliber(
        day_boundary=caliber_raw.get("day_boundary"),
        count_discharge_day=caliber_raw.get("count_discharge_day"),
        count_transfer_day=caliber_raw.get("count_transfer_day"),
        count_op_day=caliber_raw.get("count_op_day"),
        op_day_source=caliber_raw.get("op_day_source"),
    )

    entries: list[CatalogEntry] = []
    for item in raw.get("entries") or []:
        missing = [k for k in ("id", "kind", "source", "operator", "basis", "output_type") if not item.get(k)]
        if missing:
            raise CatalogError(f"目录条目缺少必填字段 {missing}：{item}")
        entries.append(
            CatalogEntry(
                id=str(item["id"]),
                kind=str(item["kind"]),
                source=str(item["source"]),
                operator=str(item["operator"]),
                basis=str(item["basis"]),
                severity_weight=item.get("severity_weight"),
                output_type=str(item["output_type"]),
                field_map=dict(item.get("field_map") or {}),
            )
        )
    if not entries:
        raise CatalogError("目录没有任何核查条目")

    daily_items = {str(k): str(v) for k, v in (raw.get("daily_items") or {}).items()}

    thresholds_raw = raw.get("severity_thresholds")
    severity_thresholds = None
    if isinstance(thresholds_raw, dict):
        try:
            severity_thresholds = {
                "high": float(thresholds_raw["high"]),
                "medium": float(thresholds_raw["medium"]),
            }
        except (KeyError, TypeError, ValueError):
            severity_thresholds = None

    return Catalog(
        catalog_version=version,
        caliber=caliber,
        entries=tuple(entries),
        daily_items=daily_items,
        title=str(raw.get("title") or ""),
        owner=str(raw.get("owner") or ""),
        severity_thresholds=severity_thresholds,
    )
