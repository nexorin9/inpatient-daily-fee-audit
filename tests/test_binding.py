"""任务 13：stay_no + 住院起止时间双因子实体绑定（唯一匹配 / 号复用 / 起止缺失）。"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.verdicts import UNDETERMINED  # noqa: E402
from fee_audit.normalize.binding import (  # noqa: E402
    STATUS_AMBIGUOUS,
    STATUS_MISSING_TIME,
    STATUS_UNIQUE,
    STATUS_UNMATCHED,
    bind_stay,
    binding_reject_verdicts,
)
from helpers import make_stay  # noqa: E402


def _stay(stay_no: str, in_at: str, out_at: str) -> object:
    return make_stay(stay_no, in_at, out_at, 5)


def test_唯一匹配双因子吻合绑定成功():
    a = _stay("S100", "2026-03-01 08:00", "2026-03-06 09:00")
    b = _stay("S200", "2026-03-01 08:00", "2026-03-06 09:00")
    result = bind_stay([a, b], "S100", "2026-03-01 08:00", "2026-03-06 09:00")
    assert result.status == STATUS_UNIQUE
    assert result.ok and result.record is a
    assert result.candidates == (a,)
    assert binding_reject_verdicts(result, load_catalog()) == []


def test_住院号复用判歧义并列出两条候选起止():
    old = make_stay("S100", "2026-01-05 08:00", "2026-01-10 09:00", 5, stay_row_ref="csv:settlement_list!N2")
    new = make_stay("S100", "2026-03-01 08:00", "2026-03-06 09:00", 5, stay_row_ref="csv:settlement_list!N9")
    # 即使来件起止与其中一条一致，也绝不自动挑第一条
    result = bind_stay([old, new], "S100", "2026-03-01 08:00", "2026-03-06 09:00")
    assert result.status == STATUS_AMBIGUOUS
    assert not result.ok and result.record is None
    assert len(result.candidates) == 2
    spans = result.candidate_spans()
    assert [(s["in_at"], s["out_at"]) for s in spans] == [
        ("2026-01-05 08:00", "2026-01-10 09:00"),
        ("2026-03-01 08:00", "2026-03-06 09:00"),
    ]
    assert "住院号 S100 复用" in (result.reason or "")
    # 结论里列出两条候选的住院起止
    verdicts = binding_reject_verdicts(result, load_catalog())
    assert len(verdicts) == 1
    assert verdicts[0].verdict == UNDETERMINED
    assert verdicts[0].reject_reason.startswith("实体绑定歧义")
    assert "2026-01-05 08:00~2026-01-10 09:00" in verdicts[0].reject_reason
    assert "2026-03-01 08:00~2026-03-06 09:00" in verdicts[0].reject_reason
    assert len(verdicts[0].row_ref) == 2


def test_起止时间缺失不可只凭住院号绑定():
    only = _stay("S100", "2026-03-01 08:00", "2026-03-06 09:00")
    for in_at, out_at in [(None, "2026-03-06 09:00"), ("2026-03-01 08:00", None), ("", None)]:
        result = bind_stay([only], "S100", in_at, out_at)
        assert result.status == STATUS_MISSING_TIME
        assert not result.ok
        assert "实体绑定歧义" in (result.reason or "")
        assert "不能只凭住院号绑定" in (result.reason or "")
        verdicts = binding_reject_verdicts(result, load_catalog())
        assert verdicts[0].verdict == UNDETERMINED
        assert verdicts[0].reject_reason.startswith("实体绑定歧义")


def test_起止时间与唯一候选不一致也不回退取第一条():
    only = _stay("S100", "2026-03-01 08:00", "2026-03-06 09:00")
    result = bind_stay([only], "S100", "2026-03-01 08:00", "2026-03-07 09:00")
    assert result.status == STATUS_AMBIGUOUS
    assert result.record is None
    assert "不一致" in (result.reason or "")


def test_无匹配住院号判歧义():
    a = _stay("S100", "2026-03-01 08:00", "2026-03-06 09:00")
    result = bind_stay([a], "S999", "2026-03-01 08:00", "2026-03-06 09:00")
    assert result.status == STATUS_UNMATCHED
    assert not result.ok
    assert "不存在" in (result.reason or "")


def test_绑定失败结论绝不为违规或合规():
    old = _stay("S100", "2026-01-05 08:00", "2026-01-10 09:00")
    new = _stay("S100", "2026-03-01 08:00", "2026-03-06 09:00")
    result = bind_stay([old, new], "S100", "2026-03-01 08:00", "2026-03-06 09:00")
    for verdict in binding_reject_verdicts(result, load_catalog()):
        assert verdict.verdict == UNDETERMINED
        assert verdict.billable_days is None and verdict.diff_days is None
        assert verdict.catalog_version == load_catalog().catalog_version
        assert verdict.row_ref  # 依据行锚点齐备
    assert "不回退取第一条" in "".join(v.note or "" for v in binding_reject_verdicts(result, load_catalog()))
