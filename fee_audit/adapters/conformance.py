"""三形态 conformance：同一份样例经视图 / 文件 / 接口取数，产出 StayRecord 必须逐字段相等。

唯一允许不同的是**依据行锚点**（row_ref / stay_row_ref）：视图行 `view:`、表格单元格 `csv:`/`xlsx:`、
接口序号 `api:` 是三种形态各自的定位方式，但都必须可被 row_ref 解析器解析回源表位置。
"""

from __future__ import annotations

from typing import Any, Mapping

from ..engine.rowref import parse_row_ref
from .base import FeeItem, StayRecord, Transfer

#: 不参与相等比较的字段（形态各自的定位锚点）
IGNORED_FIELDS = ("stay_row_ref",)
IGNORED_ITEM_FIELDS = ("row_ref",)
ANCHOR_FIELD = "row_ref"


class ConformanceError(AssertionError):
    """三形态产出不一致（差异报告点名形态与字段）。"""


def _diff(expected: Any, actual: Any, path: str, left: str, right: str, out: list[str]) -> None:
    if type(expected) is not type(actual) and not (isinstance(expected, (int, float)) and isinstance(actual, (int, float))):
        out.append(f"{path}: {left}={expected!r} ≠ {right}={actual!r}")
        return
    if isinstance(expected, Mapping):
        for key in sorted(set(expected) | set(actual)):
            _diff(expected.get(key), actual.get(key), f"{path}.{key}" if path else str(key), left, right, out)
        return
    if isinstance(expected, (list, tuple)):
        if len(expected) != len(actual):
            out.append(f"{path}: 长度 {left}={len(expected)} ≠ {right}={len(actual)}")
        for idx, (e, a) in enumerate(zip(expected, actual)):
            _diff(e, a, f"{path}[{idx}]", left, right, out)
        return
    if expected != actual:
        out.append(f"{path}: {left}={expected!r} ≠ {right}={actual!r}")


def record_to_comparable(stay: StayRecord) -> dict[str, Any]:
    raw = stay.to_dict()
    for field in IGNORED_FIELDS:
        raw.pop(field, None)
    for item in raw.get("fee_items", []):
        for field in IGNORED_ITEM_FIELDS:
            item.pop(field, None)
    return raw


def diff_stay_records(left: StayRecord, right: StayRecord, left_name: str, right_name: str) -> list[str]:
    """逐字段比对两次取数结果，返回可读差异列表（空列表 = 一致）。"""
    return_diff: list[str] = []
    _diff(record_to_comparable(left), record_to_comparable(right), "", left_name, right_name, return_diff)
    return return_diff


def check_anchor(stay: StayRecord, expected_kinds: set[str]) -> list[str]:
    """锚点形态与可解析性检查（各形态自己的 row_ref 必须合法且属于本形态）。"""
    problems: list[str] = []
    anchors = [("stay_row_ref", stay.stay_row_ref)] + [
        (f"fee_items[{i}].row_ref", item.row_ref) for i, item in enumerate(stay.fee_items)
    ]
    for where, ref in anchors:
        try:
            parsed = parse_row_ref(ref)
        except Exception as exc:
            problems.append(f"{where}: 锚点不可解析 {ref!r}（{exc}）")
            continue
        if parsed.kind not in expected_kinds:
            problems.append(f"{where}: 锚点形态 {parsed.kind} 不属于期望 {sorted(expected_kinds)}")
    return problems


def compare_forms(
    named: Mapping[str, tuple[list[StayRecord], set[str]]],
    *,
    baseline: str | None = None,
) -> dict[str, Any]:
    """named: {形态名: (记录列表, 允许的锚点 kind 集合)}。返回一致性与可读差异报告。"""
    names = list(named)
    if not names:
        return {"conformant": True, "diffs": [], "checked": 0}
    base_name = baseline or names[0]
    base_records, base_kinds = named[base_name]
    diffs: list[dict[str, Any]] = []
    checked = 0

    for where, ref in [("stay_row_ref", r.stay_row_ref) for r in base_records] + [
        (f"fee_items[{i}].row_ref", item.row_ref)
        for r in base_records for i, item in enumerate(r.fee_items)
    ]:
        try:
            kind = parse_row_ref(ref).kind
            if kind not in base_kinds:
                diffs.append({"form": base_name, "field": where, "problem": f"锚点形态 {kind} 不属于 {sorted(base_kinds)}"})
        except Exception as exc:
            diffs.append({"form": base_name, "field": where, "problem": f"锚点不可解析：{ref!r} {exc}"})

    for name in names:
        if name == base_name:
            continue
        records, kinds = named[name]
        if len(records) != len(base_records):
            diffs.append({"form": name, "field": "stay_count",
                          "problem": f"{base_name}={len(base_records)} ≠ {name}={len(records)}"})
            continue
        for left, right in zip(base_records, records):
            if left.stay_no != right.stay_no:
                diffs.append({"form": name, "field": "stay_no", "problem": f"{base_name}={left.stay_no} ≠ {name}={right.stay_no}"})
                continue
            for message in diff_stay_records(left, right, base_name, name):
                field = message.split(":", 1)[0].strip()
                diffs.append({"form": f"{base_name} vs {name}", "stay_no": left.stay_no, "field": field, "problem": message})
            for problem in check_anchor(right, kinds):
                diffs.append({"form": name, "stay_no": right.stay_no, "field": problem.split(":", 1)[0], "problem": problem})
            checked += len(right.fee_items) + 1
    return {"conformant": not diffs, "baseline": base_name, "diffs": diffs, "checked": checked}


def assert_conformant(
    named: Mapping[str, tuple[list[StayRecord], set[str]]],
    *,
    baseline: str | None = None,
) -> dict[str, Any]:
    report = compare_forms(named, baseline=baseline)
    if not report["conformant"]:
        lines = [f"[{d.get('form')}] {d.get('field')}: {d.get('problem')}" for d in report["diffs"][:20]]
        raise ConformanceError("三形态 conformance 不一致：\n" + "\n".join(lines))
    return report
