"""任务 17：R5 口径字段只从结算清单侧取（不从病案首页取）。"""

from __future__ import annotations

import os
import sys

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch, audit_stay  # noqa: E402
from fee_audit.normalize.provenance import (  # noqa: E402
    CALIBER_FIELDS,
    FORBIDDEN_SOURCES,
    R5_BASIS_REF,
    SETTLEMENT_SOURCE,
    ProvenanceError,
    check_caliber_provenance,
    enforce_caliber_provenance,
    merge_source_maps,
)
from helpers import make_stay  # noqa: E402


def _stay(**field_sources):
    return make_stay(
        "S-R5", "2026-03-02 08:00", "2026-03-11 09:00", 9,
        dept_path=["0103"],
        items=[("ZL0010", "0103", "2026-03-05", 12)],
        field_sources=field_sources or {"in_at": "settlement_list", "out_at": "settlement_list"},
    )


def test_口径字段取数路径不触碰病案首页来源():
    # 取数适配层字段映射里不得把口径字段映射到病案首页来源
    for forbidden in FORBIDDEN_SOURCES:
        result = check_caliber_provenance({f: forbidden for f in CALIBER_FIELDS})
        assert result.ok is False
        assert len(result.blocked_fields) == len(CALIBER_FIELDS)
        for field in CALIBER_FIELDS:
            assert any(item.startswith(field + "(") for item in result.blocked_fields)
    # 全部结算清单来源 → 通过
    ok = check_caliber_provenance({f: SETTLEMENT_SOURCE for f in CALIBER_FIELDS})
    assert ok.ok and ok.blocked_fields == () and ok.dual_source_fields == ()
    # 缺省（适配器未标来源）视为结算清单来源
    assert check_caliber_provenance(None).ok
    assert check_caliber_provenance({}).ok


def test_仅病案首页来源拒判来源部分缺失且带R5依据():
    catalog = load_catalog()
    stay = _stay(in_at="medical_record_homepage", out_at="medical_record_homepage")
    verdicts = audit_stay(stay, catalog)
    assert len(verdicts) == 1
    v = verdicts[0]
    assert v.verdict == "不可判定" and v.rule_id == "R5"
    assert v.reject_reason.startswith("来源部分缺失")
    assert "in_at" in v.reject_reason and "out_at" in v.reject_reason
    assert v.basis_ref == R5_BASIS_REF
    assert "医保办发〔2021〕34 号" in v.basis_ref and "§2/§4" in v.basis_ref
    assert v.note and "不得从病案首页取口径字段" in v.note
    assert v.billable_days is None and v.diff_days is None
    assert v.catalog_version == catalog.catalog_version
    # 拒判结论不得落成违规/合规
    assert all(x["verdict"] == "不可判定" for x in audit_batch([stay.to_dict()], catalog))


def test_单字段病案首页来源即整笔拒判():
    catalog = load_catalog()
    # 仅一个字段来自病案首页（其余缺省视为结算清单）即整笔拒判
    stay = make_stay(
        "S-R5B", "2026-03-02 08:00", "2026-03-11 09:00", 9,
        items=[("ZL0010", "0103", "2026-03-05", 12)],
        field_sources={"in_at": "settlement_list", "out_at": "settlement_list", "actual_stay_days": "病案首页"},
    )
    verdicts = audit_stay(stay, catalog)
    assert verdicts[0].verdict == "不可判定" and verdicts[0].rule_id == "R5"
    assert "actual_stay_days(病案首页)" in verdicts[0].reject_reason


def test_双来源并存取结算清单侧并留痕():
    catalog = load_catalog()
    stay = _stay(
        in_at="settlement_list+medical_record_homepage",
        out_at="settlement_list",
        dept_path="settlement_list|medical_record_front",
    )
    result = check_caliber_provenance(stay.field_sources)
    assert result.ok is True
    assert result.dual_source_fields == ("in_at", "dept_path")
    assert any("R5" in n and "in_at" in n and "取结算清单侧" in n for n in result.notes)
    verdict = audit_stay(stay, catalog)[0]
    # 按结算清单侧口径正常判违规（12 > 9），并留痕 R5 取结算清单侧
    assert verdict.verdict == "违规" and verdict.rule_id == "R1" and verdict.diff_days == 3
    assert "R5" in (verdict.note or "") and "取结算清单侧" in (verdict.note or "")
    assert "不取病案首页" in verdict.note


def test_严格校验对病案首页来源直接抛错():
    try:
        enforce_caliber_provenance({"in_at": "medical_record_homepage"})
    except ProvenanceError as exc:
        assert "R5" in str(exc) and "病案首页" in str(exc) and "in_at" in str(exc)
    else:  # pragma: no cover
        raise AssertionError("应抛 ProvenanceError")
    ok = enforce_caliber_provenance({"in_at": "settlement_list+medical_record_homepage"})
    assert ok.ok and ok.dual_source_fields == ("in_at",)


def test_多来源映射合并后按R5裁决():
    merged = merge_source_maps(
        {"in_at": "settlement_list", "actual_stay_days": "medical_record_homepage"},
        {"in_at": "medical_record_homepage", "dept_path": "settlement_list"},
    )
    assert merged["in_at"] == "settlement_list+medical_record_homepage"
    assert merged["actual_stay_days"] == "medical_record_homepage"
    result = check_caliber_provenance(merged)
    assert result.ok is False
    assert result.blocked_fields == ("actual_stay_days(medical_record_homepage)",)
    # 双来源字段 in_at 不在 blocked 里
    assert not any(item.startswith("in_at") for item in result.blocked_fields)


def test_spec规则表含R5依据条款号且与代码常量一致():
    spec = open(os.path.join(PROJECT_ROOT, "..", "spec.md"), encoding="utf-8").read()
    assert R5_BASIS_REF in spec
    assert "医保办发〔2021〕**34 号**" in spec
    assert "R5_BASIS_REF" in spec
