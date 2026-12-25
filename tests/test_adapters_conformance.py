"""任务 31：三形态 conformance（视图 / 文件 / 接口同一份样例逐字段相等 + 可读差异报告）。"""

from __future__ import annotations

import os
import sys
from dataclasses import replace

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from adapter_fixtures import (  # noqa: E402
    STUB_TOKEN,
    build_views_database,
    canonical_stays,
    start_his_stub,
    write_sample_csv_batch,
)
from fee_audit.adapters.conformance import (  # noqa: E402
    ConformanceError,
    assert_conformant,
    compare_forms,
    diff_stay_records,
)
from fee_audit.adapters.db_view import fetch_views  # noqa: E402
from fee_audit.adapters.file_drop import load_batch_from_dir  # noqa: E402
from fee_audit.adapters.his_api import fetch_batch  # noqa: E402


@pytest.fixture()
def three_forms(tmp_path):
    stays = canonical_stays()
    batch_dir = write_sample_csv_batch(stays, str(tmp_path / "drop"))
    dsn = build_views_database(stays, str(tmp_path / "views.db"))
    state, server, url = start_his_stub(stays)
    try:
        file_records, _ = load_batch_from_dir(batch_dir)
        views_result = fetch_views(dsn)
        api_result = fetch_batch([s.stay_no for s in stays], base_url=url, token=STUB_TOKEN)
        assert views_result.ok and api_result.ok
        yield {
            "file_drop": (file_records, {"csv"}),
            "his_views": (views_result.records, {"view"}),
            "his_api": (api_result.records, {"api"}),
        }
    finally:
        server.shutdown()


def test_样例覆盖全部字段(three_forms):
    records = three_forms["file_drop"][0]
    assert len(records) == 2
    first, second = records
    # 跨零点
    assert first.in_at.date() < first.out_at.date() and first.in_at.hour == 23
    # 按日与非按日项目都有
    codes = {i.item_code for r in records for i in r.fee_items}
    assert {"ZL0010", "HL0040", "JC0020"} <= codes
    assert {i.daily_flag for r in records for i in r.fee_items} == {True, False}
    # 转科
    assert second.transfers and second.dept_path == ["0103", "0105"]


def test_三形态逐字段相等(three_forms):
    report = assert_conformant(three_forms)
    assert report["conformant"] is True and report["diffs"] == []
    assert report["baseline"] == "file_drop"
    assert report["checked"] == sum(len(r.fee_items) + 1 for r in three_forms["file_drop"][0]) * 2
    # 只有依据行锚点形态不同，且各形态锚点形态正确
    refs = {name: records[0].fee_items[0].row_ref.split(":", 1)[0] for name, (records, _) in three_forms.items()}
    assert refs == {"file_drop": "csv", "his_views": "view", "his_api": "api"}
    # 两两比对（任意基线）都一致
    for base in ("his_views", "his_api"):
        report2 = assert_conformant(three_forms, baseline=base)
        assert report2["conformant"] is True


def test_差异报告能定位到字段名与形态(three_forms):
    views, kinds = three_forms["his_views"]
    broken = replace(views[0])
    items = list(broken.fee_items)
    items[0] = replace(items[0], billed_qty=items[0].billed_qty + 1)
    broken.fee_items = items
    broken.dept_path = ["0103", "9999"]
    named = dict(three_forms)
    named["his_views"] = ([broken, views[1]], kinds)
    report = compare_forms(named)
    assert report["conformant"] is False
    fields = {d["field"] for d in report["diffs"]}
    assert "fee_items[0].billed_qty" in fields and "dept_path" in fields
    (dept_diff,) = [d["problem"] for d in report["diffs"] if d["field"] == "dept_path"]
    assert "长度" in dept_diff and "dept_path" in dept_diff
    (problem,) = [d["problem"] for d in report["diffs"] if d["field"] == "fee_items[0].billed_qty"]
    assert "file_drop" in problem and "his_views" in problem
    assert "=5" in problem and "=6" in problem
    with pytest.raises(ConformanceError) as exc_info:
        assert_conformant(named)
    message = str(exc_info.value)
    assert "fee_items[0].billed_qty" in message and "file_drop vs his_views" in message
    assert diff_stay_records(three_forms["file_drop"][0][0], broken, "file_drop", "his_views")


def test_锚点形态不合法也被差异报告点名(three_forms):
    file_records, _ = three_forms["file_drop"]
    named = dict(three_forms)
    named["file_drop"] = (file_records, {"view"})  # 错误期望：csv 锚点却要求 view
    report = compare_forms(named, baseline="file_drop")
    assert report["conformant"] is False
    anchor_diffs = [d for d in report["diffs"] if d["form"] == "file_drop"]
    assert anchor_diffs and all("锚点形态 csv 不属于" in d["problem"] for d in anchor_diffs)
