"""任务 22：批次聚合与结论文件（键数 == 判定条数，重复聚合稳定）。"""

from __future__ import annotations

import json
import os
import random
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.adapters.base import StayRecord  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.aggregator import (  # noqa: E402
    AggregationError,
    aggregate,
    aggregate_sorted,
    business_key,
    check_key_count,
    compare_conclusions,
)
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.evaluate import load_gold_cases  # noqa: E402
from fee_audit.report.conclusion import write_conclusion  # noqa: E402


def _batch_verdicts(n: int = 20) -> list[dict]:
    catalog = load_catalog()
    seen = set()
    stays = []
    for case in load_gold_cases():
        if case["expected_key"] in seen:
            continue
        seen.add(case["expected_key"])
        stays.append(StayRecord.from_dict(case["input"]).to_dict())
        if len(stays) >= n:
            break
    return audit_batch(stays, catalog)


def test_业务键构造与聚合键数等于判定条数(tmp_path):
    catalog = load_catalog()
    verdicts = _batch_verdicts(20)
    conclusion = aggregate(verdicts)
    assert len(conclusion) == len(verdicts) == 20
    for key, verdict in conclusion.items():
        assert key == f"{verdict['stay_no']}+{verdict['item_code']}"
        # 每条带 rule_id / basis_ref / row_ref / catalog_version / 拒判原因（可空，键必须存在）
        for field in ("rule_id", "basis_ref", "row_ref", "catalog_version", "reject_reason"):
            assert field in verdict, field
        assert verdict["catalog_version"] == catalog.catalog_version
        assert verdict["row_ref"]
        if verdict["verdict"] == "不可判定":
            assert verdict["reject_reason"]
        else:
            assert verdict["reject_reason"] is None

    conclusion_path, manifest_path = write_conclusion(str(tmp_path), "batch_t22", verdicts,
                                                      catalog_version=catalog.catalog_version)
    on_disk = json.loads(open(conclusion_path, encoding="utf-8").read())
    assert list(on_disk) == sorted(on_disk)  # 键序固定
    assert len(on_disk) == len(verdicts)
    manifest = json.loads(open(manifest_path, encoding="utf-8").read())
    assert manifest["verdict_count"] == len(verdicts)
    assert manifest["catalog_version"] == catalog.catalog_version
    assert sum(manifest["verdict_distribution"].values()) == len(verdicts)


def test_同一批次重复聚合与输入顺序无关(tmp_path):
    verdicts = _batch_verdicts(20)
    first = aggregate(verdicts)
    shuffled = list(verdicts)
    random.Random(22).shuffle(shuffled)
    second = aggregate(shuffled)
    assert compare_conclusions(first, second)
    assert list(first) == list(second)  # 键序也一致
    # 两次写盘字节级一致
    p1, _ = write_conclusion(str(tmp_path), "b1", verdicts, catalog_version="2026-12-01")
    p2, _ = write_conclusion(str(tmp_path), "b2", shuffled, catalog_version="2026-12-01")
    assert open(p1, "rb").read() == open(p2, "rb").read()
    assert aggregate_sorted(shuffled) == aggregate_sorted(verdicts)


def test_同键相同内容去重_同键不同内容报错():
    v = {"stay_no": "S1", "item_code": "ZL0010", "verdict": "违规", "rule_id": "R1",
         "basis_ref": "b", "row_ref": ["view:v_fee#1"], "catalog_version": "2026-12-01",
         "reject_reason": None, "diff_days": 3}
    assert len(aggregate([v, dict(v)])) == 1
    conflict = dict(v, diff_days=9)
    with pytest.raises(AggregationError):
        aggregate([v, conflict])
    with pytest.raises(AggregationError):
        check_key_count({"S1+ZL0010": v}, 2)
    with pytest.raises(AggregationError):
        business_key({"stay_no": "", "item_code": "ZL0010"})
    with pytest.raises(AggregationError):
        aggregate([dict(v, row_ref=[])])  # 缺依据行
    with pytest.raises(AggregationError):
        aggregate([dict(v, catalog_version="")])
    bad = dict(v)
    bad.pop("basis_ref")
    with pytest.raises(AggregationError):
        aggregate([bad])
