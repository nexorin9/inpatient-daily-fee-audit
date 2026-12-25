"""批次聚合：把逐笔判定结果按业务键（stay_no + item_code）聚成结论字典。

形态参考：`github_ref/MedAgent-Pro/utils.py` 按依赖 id 归并证据（key = step_<dep_id>）；
本产品改为业务键 ``stay_no + item_code``，保证：

  · 结论文件键数 == 判定条数（少一条 / 多一条都视为聚合错误，直接抛错不静默）
  · 同批次重复聚合结果稳定：与输入顺序无关，按业务键排序后内容逐字段相等
  · 每条结论必带 rule_id / basis_ref / row_ref / catalog_version / reject_reason（可空）五个字段
"""

from __future__ import annotations

from typing import Any, Iterable, Mapping

#: 每条结论必须携带的留痕字段（reject_reason 允许为 None，但键必须存在）
REQUIRED_FIELDS = ("rule_id", "basis_ref", "row_ref", "catalog_version", "reject_reason")


class AggregationError(ValueError):
    """批次聚合出错（业务键缺失 / 重复冲突 / 键数与条数不一致 / 缺留痕字段）。"""


def business_key(verdict: Mapping[str, Any]) -> str:
    """业务键：住院号 + 项目编码。"""
    stay_no = str(verdict.get("stay_no") or "").strip()
    item_code = str(verdict.get("item_code") or "").strip()
    if not stay_no or not item_code:
        raise AggregationError(f"结论缺少业务键字段（stay_no / item_code）：{dict(verdict)!r}")
    return f"{stay_no}+{item_code}"


def _normalize(verdict: Mapping[str, Any]) -> dict[str, Any]:
    missing = [name for name in REQUIRED_FIELDS if name not in verdict]
    if missing:
        raise AggregationError(f"结论缺少留痕字段 {missing}：{verdict.get('stay_no')}+{verdict.get('item_code')}")
    if not verdict.get("row_ref"):
        raise AggregationError(f"结论缺少依据行 row_ref：{business_key(verdict)}")
    if not verdict.get("catalog_version"):
        raise AggregationError(f"结论缺少 catalog_version：{business_key(verdict)}")
    return dict(verdict)


def aggregate(verdicts: Iterable[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    """按业务键聚合；同键同内容去重，同键不同内容直接报错（绝不静默覆盖）。"""
    out: dict[str, dict[str, Any]] = {}
    for raw in verdicts:
        verdict = _normalize(raw)
        key = business_key(verdict)
        if key in out:
            if out[key] == verdict:
                continue  # 重复投递的同一条结论，去重
            raise AggregationError(f"业务键 {key} 出现内容不同的多条结论，无法聚合")
        out[key] = verdict
    # 固定键序（字典序），保证写出文件字节稳定
    return {key: out[key] for key in sorted(out)}


def aggregate_sorted(verdicts: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """返回按业务键排序的结论列表。"""
    return list(aggregate(verdicts).values())


def check_key_count(conclusion: Mapping[str, Any], verdict_count: int) -> int:
    """断言结论文件键数 == 判定条数，返回键数。"""
    if len(conclusion) != verdict_count:
        raise AggregationError(f"结论文件键数 {len(conclusion)} != 判定条数 {verdict_count}")
    return len(conclusion)


def compare_conclusions(left: Mapping[str, Any], right: Mapping[str, Any]) -> bool:
    """两份结论是否逐字段相等（键序无关）。"""
    if set(left) != set(right):
        return False
    return all(left[key] == right[key] for key in left)
