"""任务 20：严重度权重归一化 + 缺失均分（加权求和落在 [0,1]）。"""

from __future__ import annotations

import math
import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.severity import (  # noqa: E402
    SeverityError,
    UnknownRuleError,
    WeightsMissingError,
    normalize_weights,
    score_hit_rules,
    weights_from_catalog,
)
from fee_audit.engine.verdicts import Verdict  # noqa: E402

KNOWN = ("R1", "R2", "R3", "R5")


def _v(rule_id: str, verdict: str = "违规", flags=()) -> Verdict:
    return Verdict(
        stay_no="S20", item_code="ZL0010", item_name="床位费", dept_code="0103",
        verdict=verdict, rule_id=rule_id, flags=tuple(flags), row_ref=("view:v_fee#1",),
    )


def test_权重按目录取值除以总和归一():
    w = normalize_weights(["R1", "R2", "R3"], {"R1": 0.5, "R2": 0.3, "R3": 0.2}, known_rules=KNOWN)
    assert w == pytest.approx({"R1": 0.5, "R2": 0.3, "R3": 0.2})
    # 非归一化输入 → 除以总和
    w2 = normalize_weights(["R1", "R2"], {"R1": 6, "R2": 4}, known_rules=KNOWN)
    assert w2 == pytest.approx({"R1": 0.6, "R2": 0.4})
    assert math.isclose(sum(w2.values()), 1.0, abs_tol=1e-12)


def test_缺失权重按已配置均值分摊且总和仍为1():
    w = normalize_weights(["R1", "R2", "R5"], {"R1": 0.5, "R2": 0.3}, known_rules=KNOWN)
    # 缺失的 R5 取已配置均值 0.4，再整体归一（总和 1.2）
    assert w["R1"] == pytest.approx(0.5 / 1.2)
    assert w["R2"] == pytest.approx(0.3 / 1.2)
    assert w["R5"] == pytest.approx(0.4 / 1.2)
    assert math.isclose(sum(w.values()), 1.0, abs_tol=1e-12)
    # 缺失项既不能被当 0 拉低，也不能被当满分抬高：位于已配最高与最低之间
    assert w["R2"] < w["R5"] < w["R1"]
    # None 与未出现的键等价
    w_none = normalize_weights(["R1", "R2", "R5"], {"R1": 0.5, "R2": 0.3, "R5": None}, known_rules=KNOWN)
    assert w_none == w


def test_目录外规则名被拒而不静默忽略():
    with pytest.raises(UnknownRuleError) as exc_info:
        normalize_weights(["R1", "R9"], {"R1": 0.5, "R9": 0.5}, known_rules=KNOWN)
    assert "R9" in str(exc_info.value) and "目录外" in str(exc_info.value)
    with pytest.raises(UnknownRuleError):
        normalize_weights(["R1", "X99"], {"R1": 0.5}, known_rules=KNOWN)
    with pytest.raises(UnknownRuleError):
        normalize_weights(["R404"], {"R404": 1.0}, known_rules=KNOWN)


def test_权重全缺或全零走退化路径():
    with pytest.raises(WeightsMissingError):
        normalize_weights(["R1", "R2"], {}, known_rules=KNOWN)
    with pytest.raises(WeightsMissingError):
        normalize_weights(["R1", "R2"], {"R1": None, "R2": None}, known_rules=KNOWN)
    with pytest.raises(WeightsMissingError):
        normalize_weights(["R1", "R2"], {"R1": 0, "R2": 0.0}, known_rules=KNOWN)


@pytest.mark.parametrize("bad", [-0.1, "0.5", True, False, float("nan"), float("inf"), float("-inf")])
def test_非法权重值抛SeverityError(bad):
    with pytest.raises(SeverityError):
        normalize_weights(["R1", "R2"], {"R1": bad, "R2": 0.5}, known_rules=KNOWN)


def test_从目录取权重重归一且缺失不破坏总和():
    catalog = load_catalog()
    w = weights_from_catalog(catalog)
    assert set(w) == set(KNOWN)
    assert math.isclose(sum(w.values()), 1.0, abs_tol=1e-12)
    assert w["R1"] > w["R2"] > w["R3"] > w["R5"]
    assert w == pytest.approx({"R1": 0.45, "R2": 0.25, "R3": 0.2, "R5": 0.1})
    assert math.isclose(sum(w.values()), 1.0, abs_tol=1e-12)


def test_加权求和落在0到1之间():
    catalog = load_catalog()
    w = weights_from_catalog(catalog)
    assert score_hit_rules(_v("R1"), w) == pytest.approx(0.45)
    assert score_hit_rules(_v("R2"), w) == pytest.approx(0.25)
    both = score_hit_rules(_v("R1", flags=("同时命中 R2",)), w)
    assert both == pytest.approx(0.70) and 0.0 <= both <= 1.0
    everything = score_hit_rules(_v("R5", flags=("同时命中 R1", "同时命中 R2", "同时命中 R3")), w)
    assert everything == pytest.approx(1.0) and 0.0 <= everything <= 1.0
    # 合规 / 不可判定不计分
    assert score_hit_rules(_v("R1", verdict="合规"), w) == 0.0
    assert score_hit_rules(
        Verdict(stay_no="S20", item_code="ZL0010", item_name="床位费", dept_code="0103",
                verdict="不可判定", rule_id="R1", reject_reason="口径未配置：day_boundary", row_ref=("view:v_fee#1",)),
        w,
    ) == 0.0
    # dict 形态同样支持
    assert score_hit_rules(_v("R1").to_dict(), w) == pytest.approx(0.45)
    # 命中目录外规则 → 报错，不静默按 0 处理
    with pytest.raises(UnknownRuleError):
        score_hit_rules(_v("R1", flags=("同时命中 R99",)), w)
