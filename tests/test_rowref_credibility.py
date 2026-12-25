"""任务 19：row_ref 依据行锚点（视图行 / 表格单元格 / 接口序号）与可信度。"""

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
from fee_audit.engine.rowref import (  # noqa: E402
    CREDIBILITY_DERIVED,
    CREDIBILITY_DIRECT,
    Evidence,
    RowRefError,
    is_valid_row_ref,
    parse_row_ref,
    split_valid_verdicts,
)
from fee_audit.engine.verdicts import Verdict, VerdictError  # noqa: E402
from fee_audit.adapters.base import StayRecord  # noqa: E402


def test_三种来源形态均可解析回源表位置():
    view = parse_row_ref("view:v_inpatient_daily_fee" + "#" + "118")
    assert (view.kind, view.source, view.locator) == ("view", "v_inpatient_daily_fee", "118")

    xlsx = parse_row_ref("xlsx:费用明细!E12")
    assert (xlsx.kind, xlsx.source, xlsx.locator) == ("xlsx", "费用明细", "E12")

    csv = parse_row_ref("csv:daily_fee_detail!E2")
    assert (csv.kind, csv.source, csv.locator) == ("csv", "daily_fee_detail", "E2")

    api = parse_row_ref("api:v_fee_detail#3")
    assert (api.kind, api.source, api.locator) == ("api", "v_fee_detail", "3")

    for raw in (
        "view:v_inpatient_daily_fee" + "#" + "118",
        "xlsx:费用明细!E12",
        "csv:daily_fee_detail!E2",
        "api:v_fee_detail" + "#" + "3",
    ):
        assert is_valid_row_ref(raw)


@pytest.mark.parametrize("bad", ["", "   ", "abc", "view:v_fee", "view:v_fee#", "view:v_fee#x",
                                 "xlsx:sheet!12", "xlsx:sheet!A0", "csv:sheet!a1", "api:#1", None])
def test_非法或缺失锚点被拒绝(bad):
    with pytest.raises(RowRefError):
        parse_row_ref(bad)
    assert not is_valid_row_ref(bad)


def test_可信度直接命中优于派生且派生必须写明派生式():
    direct = Evidence(ref="view:v_fee#1")
    assert direct.credibility == CREDIBILITY_DIRECT and direct.rank == 2
    derived = Evidence(ref="view:v_fee#1", credibility=CREDIBILITY_DERIVED, derivation="可计天数 = 出院日 - 入院日")
    assert derived.rank == 1 and derived.rank < direct.rank
    with pytest.raises(RowRefError):
        Evidence(ref="view:v_fee#1", credibility=CREDIBILITY_DERIVED)  # 缺派生式
    with pytest.raises(RowRefError):
        Evidence(ref="view:v_fee#1", credibility="guess")
    with pytest.raises(RowRefError):
        Evidence(ref="乱写")


def test_缺依据行的结论写出前被拒并计入不合格计数():
    ok = {"stay_no": "S1", "item_code": "ZL0010", "verdict": "违规", "row_ref": ["view:v_fee#1", "view:v_stay#2"]}
    no_ref = {"stay_no": "S1", "item_code": "HL0040", "verdict": "违规", "row_ref": []}
    missing_key = {"stay_no": "S1", "item_code": "JC0020", "verdict": "合规"}
    bad_ref = {"stay_no": "S2", "item_code": "ZL0010", "verdict": "合规", "row_ref": ["not-a-ref"]}
    accepted, rejected = split_valid_verdicts([ok, no_ref, missing_key, bad_ref])
    assert accepted == [ok]
    assert len(rejected) == 3
    reasons = {item["key"]: item["reason"] for item in rejected}
    assert "缺少依据行" in reasons["S1+HL0040"]
    assert "缺少依据行" in reasons["S1+JC0020"]
    assert "锚点非法" in reasons["S2+ZL0010"]


def test_结论产出路径全部带可解析row_ref():
    catalog = load_catalog()
    for case in load_gold_cases():
        result = evaluate_case(catalog, case)
        actual = result["actual"]
        accepted, rejected = split_valid_verdicts([actual])
        assert not rejected, (case["case_id"], rejected)
        for ref in actual["row_ref"]:
            parse_row_ref(ref)
    # 违规结论同时带费用行与住院天数行
    verdicts = audit_batch([StayRecord.from_dict(c["input"]).to_dict() for c in load_gold_cases()[:6]], catalog)
    for verdict in verdicts:
        assert len(verdict["row_ref"]) >= 2
        assert any(ref.startswith("csv:daily_fee_detail!") for ref in verdict["row_ref"])
        assert any(ref.startswith("csv:settlement_list!") for ref in verdict["row_ref"])


def test_违规结论默认direct_有豁免时标derived并写派生式():
    catalog = load_catalog()

    def _v(**kw):
        base = dict(stay_no="S19", item_code="ZL0010", item_name="床位费", dept_code="0103", verdict="违规",
                    row_ref=("view:v_fee#1",))
        base.update(kw)
        return Verdict(**base)

    plain = _v()
    assert plain.credibility == CREDIBILITY_DIRECT and plain.derivation is None
    derived = _v(verdict="合规", credibility=CREDIBILITY_DERIVED, derivation="可计天数 = 出院日 - 入院日", exempted_days=1)
    assert derived.derivation
    with pytest.raises(VerdictError):
        _v(credibility=CREDIBILITY_DERIVED)  # 派生结论缺派生式
    with pytest.raises(VerdictError):
        _v(credibility="猜的")


def test_金标准中合规派生结论带derivation():
    catalog = load_catalog()
    derived_cases = []
    for case in load_gold_cases():
        result = evaluate_case(catalog, case)
        actual = result["actual"]
        if actual["credibility"] == "derived":
            derived_cases.append(case["case_id"])
            assert actual["derivation"], case["case_id"]
            assert actual["verdict"] in ("合规", "违规")
    assert derived_cases, "金标准中应存在由规则派生（转科豁免）的结论"
