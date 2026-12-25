"""可疑度分级：权重归一化 + 缺失均分 + 加权求和 + 阈值分级（模型不参与）。

来源参考改写：`Decider/Pro_Decider.py:96 decide()` / `:54 weights_from_model()` 的
「归一化 + 缺失均分 + 加权求和 + 阈值」形态；**权重与阈值来自院内核查目录**，模型不参与。

口径：
  · 权重来自目录各规则条目 ``severity_weight``；目录外规则名一律报错（不静默忽略）；
  · 缺失权重的规则按**已配置权重的均值**分摊（不是当 0 拉低、也不是当满分抬高）；
  · 归一化后各规则权重之和为 1；可疑度分值 = 命中规则（违规规则 + 标记命中的规则）权重之和，落在 [0,1]；
  · 分级阈值来自目录 ``severity_thresholds``；阈值缺失或权重全缺 / 全零时**退化为均匀分级**
    （三档各约 1/3），并置 ``degraded=true``，绝不默认全判高（淹没问题）或全判低（等于没做）。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Iterable, Mapping

from ..catalog.schema import Catalog
from .verdicts import VIOLATION, Verdict

LEVEL_HIGH = "高"
LEVEL_MEDIUM = "中"
LEVEL_LOW = "低"
LEVELS = (LEVEL_HIGH, LEVEL_MEDIUM, LEVEL_LOW)

UNIFORM_HIGH = 2.0 / 3.0
UNIFORM_MEDIUM = 1.0 / 3.0


class SeverityError(ValueError):
    """严重度权重 / 阈值不合法。"""


class UnknownRuleError(SeverityError):
    """权重表里出现目录外规则名。"""


class WeightsMissingError(SeverityError):
    """目录中没有可用权重（全缺或全零），须走均匀退化路径。"""


@dataclass(frozen=True)
class GradeResult:
    """一条结论的分级结果。"""

    key: str
    score: float
    level: str
    degraded: bool
    threshold_version: str
    thresholds: tuple[float, float]
    note: str | None = None


def normalize_weights(
    rules: Iterable[str],
    weights: Mapping[str, float | None],
    *,
    known_rules: Iterable[str],
) -> dict[str, float]:
    """按目录权重归一化；缺失项按已配置权重的均值分摊。"""
    rule_list = list(dict.fromkeys(rules))
    if not rule_list:
        raise SeverityError("没有需要归一化的规则")
    known = set(known_rules)
    unknown = [rule for rule in rule_list if rule not in known]
    if unknown:
        raise UnknownRuleError(f"权重表出现目录外规则（不静默忽略）：{'、'.join(unknown)}")

    configured: dict[str, float] = {}
    for rule in rule_list:
        value = weights.get(rule)
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise SeverityError(f"规则 {rule} 的权重不是数值：{value!r}")
        if not math.isfinite(float(value)) or float(value) < 0:
            raise SeverityError(f"规则 {rule} 的权重非法（须为有限非负数）：{value!r}")
        configured[rule] = float(value)

    if not configured:
        raise WeightsMissingError("目录中所有规则均未配置权重，走均匀退化路径")
    configured_sum = sum(configured.values())
    if configured_sum <= 0:
        raise WeightsMissingError("目录中规则权重全为零，走均匀退化路径")

    mean = configured_sum / len(configured)
    raw = {rule: configured.get(rule, mean) for rule in rule_list}
    total = sum(raw.values())
    normalized = {rule: raw[rule] / total for rule in rule_list}
    # 浮点误差收口，保证严格和为 1（在最后一项上吸收误差）
    drift = 1.0 - sum(normalized.values())
    if drift:
        last = rule_list[-1]
        normalized[last] = normalized[last] + drift
    return normalized


def weights_from_catalog(catalog: Catalog, rules: Iterable[str] | None = None) -> dict[str, float]:
    """从院内目录取规则权重并归一化。"""
    known = [entry.id for entry in catalog.entries]
    selected = list(rules) if rules is not None else known
    weights = {entry.id: entry.severity_weight for entry in catalog.entries}
    return normalize_weights(selected, weights, known_rules=known)


def score_hit_rules(verdict: "Verdict | dict[str, Any]", weights: Mapping[str, float]) -> float:
    """一条结论的命中规则权重和（落在 [0,1]）。"""
    if isinstance(verdict, dict):
        label = verdict.get("verdict")
        rule_id = verdict.get("rule_id")
        flags = list(verdict.get("flags") or [])
    else:
        label, rule_id, flags = verdict.verdict, verdict.rule_id, list(verdict.flags)
    if label != VIOLATION:
        return 0.0
    hits: list[str] = []
    if rule_id:
        hits.append(rule_id)
    for flag in flags:
        if flag.startswith("同时命中 "):
            hits.append(flag.replace("同时命中 ", "").strip())
    total = 0.0
    for rule in hits:
        if rule not in weights:
            raise UnknownRuleError(f"结论命中目录外规则：{rule}")
        total += weights[rule]
    return round(max(0.0, min(1.0, total)), 6)


def _validate_thresholds(thresholds: Mapping[str, Any] | None) -> tuple[float, float] | None:
    if not thresholds:
        return None
    try:
        high = float(thresholds["high"])
        medium = float(thresholds["medium"])
    except (KeyError, TypeError, ValueError):
        return None
    if not (0.0 <= medium < high <= 1.0):
        return None
    return high, medium


def grade_score(
    score: float,
    thresholds: tuple[float, float] | Mapping[str, Any] | None,
    *,
    threshold_version: str,
) -> GradeResult:
    """单条分值按阈值分级；阈值缺失/非法时退化为均匀阈值（1/3、2/3）。"""
    pair: tuple[float, float] | None
    if isinstance(thresholds, Mapping):
        pair = _validate_thresholds(thresholds)
    elif thresholds is None:
        pair = None
    else:
        try:
            high, medium = thresholds  # type: ignore[misc]
            pair = (float(high), float(medium)) if 0.0 <= float(medium) < float(high) <= 1.0 else None
        except (TypeError, ValueError):
            pair = None
    if pair is None:
        high, medium = UNIFORM_HIGH, UNIFORM_MEDIUM
        degraded = True
    else:
        high, medium = pair
        degraded = False
    if score >= high:
        level = LEVEL_HIGH
    elif score >= medium:
        level = LEVEL_MEDIUM
    else:
        level = LEVEL_LOW
    return GradeResult(
        key="",
        score=score,
        level=level,
        degraded=degraded,
        threshold_version=threshold_version,
        thresholds=(high, medium),
        note="阈值缺失，退化为均匀阈值（1/3、2/3）" if degraded else None,
    )


def _uniform_rank_levels(keys_scores: list[tuple[str, float]]) -> dict[str, str]:
    """全零权重退化：按分值降序（同分按 key）均匀分三档，各占约 1/3。"""
    ordered = sorted(keys_scores, key=lambda pair: (-pair[1], pair[0]))
    n = len(ordered)
    levels: dict[str, str] = {}
    for index, (key, _score) in enumerate(ordered):
        band = min(2, (index * 3) // n) if n else 2
        levels[key] = (LEVEL_HIGH, LEVEL_MEDIUM, LEVEL_LOW)[band]
    return levels


def grade_verdicts(
    verdicts: list["Verdict | dict[str, Any]"],
    catalog: Catalog,
) -> list[GradeResult]:
    """对一批结论做可疑度分级（权重与阈值来自目录）。"""
    keys = [f"{v['stay_no']}+{v['item_code']}" if isinstance(v, dict) else v.key for v in verdicts]
    if not verdicts:
        return []
    known = [entry.id for entry in catalog.entries]
    degraded_weight = False
    weight_note = None
    try:
        weights = weights_from_catalog(catalog)
    except WeightsMissingError as exc:
        weights = {}
        degraded_weight = True
        weight_note = str(exc)

    scores = {
        key: (score_hit_rules(v, weights) if weights else 0.0)
        for key, v in zip(keys, verdicts)
    }
    thresholds = _validate_thresholds(catalog.severity_thresholds)
    threshold_missing = thresholds is None
    version = catalog.catalog_version

    if degraded_weight:
        uniform_levels = _uniform_rank_levels(list(scores.items()))
        results = []
        for key, score in scores.items():
            results.append(
                GradeResult(
                    key=key,
                    score=score,
                    level=uniform_levels[key],
                    degraded=True,
                    threshold_version=version,
                    thresholds=(UNIFORM_HIGH, UNIFORM_MEDIUM),
                    note=weight_note or "权重全缺 / 全零，退化为均匀分级",
                )
            )
        return results

    results = []
    for key, score in scores.items():
        graded = grade_score(score, thresholds, threshold_version=version)
        results.append(replace(graded, key=key))
    if threshold_missing and results:
        results = [replace(r, degraded=True) for r in results]
    return results


def apply_severity(verdicts: list[Verdict], catalog: Catalog) -> list[Verdict]:
    """把分级结果回填到 Verdict 列表（audit_batch 调用）。"""
    grades = grade_verdicts(verdicts, catalog)
    out: list[Verdict] = []
    for verdict, grade in zip(verdicts, grades):
        out.append(
            replace(
                verdict,
                suspicion_level=grade.level,
                severity_score=grade.score,
                severity_degraded=grade.degraded,
                threshold_version=grade.threshold_version,
            )
        )
    return out
