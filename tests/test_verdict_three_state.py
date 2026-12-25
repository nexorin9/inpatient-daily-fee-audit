"""任务 18：三态判定与拒判语义（非法组合构造拒绝；undetermined 不可被确认）。"""

from __future__ import annotations

import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.evaluate import evaluate_case, load_gold_cases  # noqa: E402
from fee_audit.engine.verdicts import (  # noqa: E402
    COMPLIANT,
    REJECT_REASONS,
    UNDETERMINED,
    VERDICTS,
    VIOLATION,
    NotConfirmableError,
    Verdict,
    VerdictError,
    ensure_confirmable,
)


def _verdict(verdict: str, *, reject_reason: str | None = None, **kwargs) -> Verdict:
    return Verdict(
        stay_no="S18", item_code="ZL0010", item_name="床位费", dept_code="0103",
        verdict=verdict, reject_reason=reject_reason, **kwargs,
    )


def test_三态互斥且非法判定状态构造被拒():
    assert VERDICTS == ("违规", "合规", "不可判定")
    assert len(set(VERDICTS)) == 3
    with pytest.raises(VerdictError):
        _verdict("待定")
    with pytest.raises(VerdictError):
        _verdict("违规", reject_reason="口径未配置")
    with pytest.raises(VerdictError):
        _verdict("合规", reject_reason="来源部分缺失")
    with pytest.raises(VerdictError):
        _verdict("不可判定")  # 不可判定必须给原因
    with pytest.raises(VerdictError):
        _verdict("不可判定", reject_reason="随便写的理由")
    # 合法三态
    assert _verdict("违规").verdict == "违规"
    assert _verdict("合规").verdict == "合规"
    assert _verdict("不可判定", reject_reason="口径未配置：day_boundary").verdict == "不可判定"


def test_拒判原因分类齐全():
    assert REJECT_REASONS == ("口径未配置", "缺少科室归属字段", "实体绑定歧义", "来源部分缺失")
    for reason in REJECT_REASONS:
        v = _verdict("不可判定", reject_reason=f"{reason}：细节")
        assert v.verdict == UNDETERMINED
        assert v.reject_reason.startswith(reason)


def test_引擎产出的不可判定结论原因全部落在约定分类内():
    catalog = load_catalog()
    cases = [c for c in load_gold_cases() if c["expected_verdict"] == "不可判定"]
    seen: dict[str, int] = {}
    for case in cases:
        result = evaluate_case(catalog, case)
        assert result["passed"], (case["case_id"], result)
        reason = result["actual"]["reject_reason"]
        assert reason, case["case_id"]
        prefix = next((r for r in REJECT_REASONS if reason.startswith(r)), None)
        assert prefix, (case["case_id"], reason)
        assert result["actual"]["verdict"] == UNDETERMINED
        seen[prefix] = seen.get(prefix, 0) + 1
    # 四类拒判原因均有金标准用例覆盖
    assert set(seen) == set(REJECT_REASONS), seen
    # 合规/违规结论一律不带拒判原因
    for case in load_gold_cases():
        result = evaluate_case(catalog, case)
        if result["actual_verdict"] != UNDETERMINED:
            assert result["actual"]["reject_reason"] is None, case["case_id"]


def test_undetermined不可被确认():
    undetermined = _verdict("不可判定", reject_reason="实体绑定歧义：住院号复用")
    with pytest.raises(NotConfirmableError) as exc_info:
        ensure_confirmable(undetermined)
    message = str(exc_info.value)
    assert "不可判定" in message and "不可被确认" in message and "实体绑定歧义" in message
    # dict 形态同样拦截
    with pytest.raises(NotConfirmableError):
        ensure_confirmable(undetermined.to_dict())
    # 合法可确认形态不抛
    assert ensure_confirmable(_verdict("违规")) is None
    assert ensure_confirmable(_verdict("合规")) is None
    assert ensure_confirmable(_verdict("合规").to_dict()) is None
    # 未知状态也拒绝
    with pytest.raises(NotConfirmableError):
        ensure_confirmable({"verdict": "待定"})
