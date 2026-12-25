"""任务 21：阈值分级（高/中/低，阈值来自目录）+ 全零权重/阈值缺失退化均匀。"""

from __future__ import annotations

import os
import sys
from dataclasses import replace

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.severity import (  # noqa: E402
    UNIFORM_HIGH,
    UNIFORM_MEDIUM,
    apply_severity,
    grade_score,
    grade_verdicts,
)
from fee_audit.engine.verdicts import Verdict  # noqa: E402
from helpers import make_stay  # noqa: E402


def _v(i: int, rule_id: str = "R1", verdict: str = "违规", flags=()) -> Verdict:
    return Verdict(
        stay_no=f"S{i:02d}", item_code="ZL0010", item_name="床位费", dept_code="0103",
        verdict=verdict, rule_id=rule_id, flags=tuple(flags), row_ref=("view:v_fee#1",),
    )


def test_阈值分级边界值归属明确():
    t = (0.4, 0.2)
    assert grade_score(0.4, t, threshold_version="v1").level == "高"      # 恰在阈值上 → 高档
    assert grade_score(0.3999, t, threshold_version="v1").level == "中"
    assert grade_score(0.2, t, threshold_version="v1").level == "中"      # 恰在阈值上 → 中档
    assert grade_score(0.1999, t, threshold_version="v1").level == "低"
    assert grade_score(0.0, t, threshold_version="v1").level == "低"
    assert grade_score(1.0, t, threshold_version="v1").level == "高"
    result = grade_score(0.45, t, threshold_version="2026-12-01")
    assert result.degraded is False and result.threshold_version == "2026-12-01"
    assert result.thresholds == (0.4, 0.2) and result.note is None
    # 可复现：同输入多次结果一致
    assert result == grade_score(0.45, t, threshold_version="2026-12-01")


def test_阈值缺失退化为均匀阈值并标记degraded():
    for thresholds in (None, {"high": 0.1}, {"high": 0.2, "medium": 0.4}, {"high": "x", "medium": "y"}):
        r_high = grade_score(UNIFORM_HIGH, thresholds, threshold_version="v")
        r_med = grade_score(UNIFORM_MEDIUM, thresholds, threshold_version="v")
        r_low = grade_score(0.0, thresholds, threshold_version="v")
        assert (r_high.level, r_med.level, r_low.level) == ("高", "中", "低")
        assert r_high.degraded and r_med.degraded and r_low.degraded
        assert r_high.thresholds == (pytest.approx(2 / 3), pytest.approx(1 / 3))
        assert "退化" in (r_high.note or "")


def test_目录阈值分级并回填阈值版本():
    catalog = load_catalog()
    assert catalog.severity_thresholds == {"high": 0.4, "medium": 0.2}
    verdicts = [
        _v(1, "R1"),                              # 0.45 → 高
        _v(2, "R2"),                              # 0.25 → 中
        _v(3, "R1", flags=("同时命中 R2",)),       # 0.70 → 高
        _v(4, "R5"),                              # 0.10 → 低
    ]
    grades = grade_verdicts(verdicts, catalog)
    assert [g.level for g in grades] == ["高", "中", "高", "低"]
    assert [g.score for g in grades] == [0.45, 0.25, 0.7, 0.1]
    assert all(not g.degraded for g in grades)
    assert all(g.threshold_version == catalog.catalog_version for g in grades)
    decorated = apply_severity(verdicts, catalog)
    assert [v.suspicion_level for v in decorated] == ["高", "中", "高", "低"]
    assert all(v.threshold_version == catalog.catalog_version for v in decorated)
    assert all(v.severity_degraded is False for v in decorated)
    assert [v.severity_score for v in decorated] == [0.45, 0.25, 0.7, 0.1]


def test_目录阈值缺失整批标记degraded():
    catalog = replace(load_catalog(), severity_thresholds=None)
    grades = grade_verdicts([_v(1, "R1"), _v(2, "R2"), _v(3, "R5")], catalog)
    assert all(g.degraded for g in grades)
    assert all(g.thresholds == (pytest.approx(2 / 3), pytest.approx(1 / 3)) for g in grades)
    assert [g.level for g in grades] == ["中", "低", "低"]  # 0.45 ≥ 1/3 且 < 2/3；0.25、0.1 < 1/3


def test_全零权重退化为均匀三档各占三分之一():
    base = load_catalog()
    zero_entries = tuple(replace(e, severity_weight=0.0) for e in base.entries)
    catalog = replace(base, entries=zero_entries)
    verdicts = [_v(i, "R1") for i in range(1, 10)]  # 9 条违规，分值全为 0
    grades = grade_verdicts(verdicts, catalog)
    assert all(g.degraded for g in grades)
    assert all(g.score == 0.0 for g in grades)
    counts = {lv: sum(1 for g in grades if g.level == lv) for lv in ("高", "中", "低")}
    assert counts == {"高": 3, "中": 3, "低": 3}
    # 同分按 key 升序确定性排序：前 3 高、中 3 中、后 3 低
    assert [g.level for g in grades] == ["高"] * 3 + ["中"] * 3 + ["低"] * 3


def test_引擎批次输出带分级结果与阈值版本():
    catalog = load_catalog()
    stay = make_stay(
        "S-TH", "2026-03-02 08:00", "2026-03-11 09:00", 9,
        dept_path=["0103"],
        items=[("ZL0010", "0103", "2026-03-05", 12)],
    )
    verdict = audit_batch([stay.to_dict()], catalog)[0]
    assert verdict["verdict"] == "违规" and verdict["rule_id"] == "R1"
    assert verdict["severity_score"] == 0.45
    assert verdict["suspicion_level"] == "高"
    assert verdict["severity_degraded"] is False
    assert verdict["threshold_version"] == catalog.catalog_version
    # 分级只影响展示，不改判定与差异天数
    assert verdict["diff_days"] == 3 and verdict["reject_reason"] is None
