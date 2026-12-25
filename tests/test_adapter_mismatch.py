"""任务 32：FIELD_MAPPING_MISMATCH 报告（不猜列名）+ 无运行时代码生成 + 目录来源缺适配器报错。"""

from __future__ import annotations

import json
import os
import re
import sys
from dataclasses import replace

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.adapters import db_view  # noqa: E402
from fee_audit.adapters.base import (  # noqa: E402
    AdapterError,
    FieldMappingMismatchError,
    adapters_for_source,
    check_catalog_sources,
)
from fee_audit.catalog.schema import CatalogEntry, load_catalog  # noqa: E402


def test_FIELD_MAPPING_MISMATCH报告含缺失列期望列与建议来源():
    expected = list(db_view.REQUIRED_COLUMNS["stay"])
    db_view.check_view_schema("v_stay_days", expected + ["备注"], expected)
    observed = [c if c != "出院时间" else "discharge_time" for c in expected]
    with pytest.raises(FieldMappingMismatchError) as renamed:
        db_view.check_view_schema("v_stay_days", observed, expected)
    assert renamed.value.to_dict()["missing_columns"] == ["出院时间"]
    try:
        db_view.check_view_schema("v_stay_days", ["住院号", "入院时间"], expected)
    except FieldMappingMismatchError as exc:
        report = exc.to_dict()
    else:
        raise AssertionError("应抛 FieldMappingMismatchError")
    assert set(report) == {"code", "view", "missing_columns", "expected_columns",
                           "suggested_mapping_source", "message"}
    assert report["code"] == "FIELD_MAPPING_MISMATCH" and report["view"] == "v_stay_days"
    assert report["missing_columns"] == ["出院时间", "实际住院天数", "入院科别代码"]
    assert report["expected_columns"] == ["住院号", "入院时间", "出院时间", "实际住院天数", "入院科别代码"]
    assert report["suggested_mapping_source"] == db_view.MAPPING_HINT
    assert "field_map" in report["suggested_mapping_source"]
    text = json.dumps(report, ensure_ascii=False)
    # 缺失项原样列出：不含任何猜测出的列名
    for guessed in ("discharge_time", "out_time", "leave_time", "出院日期"):
        assert guessed not in text
    # 已存在的列不会被列为缺失，也不会被报告篡改成别的名字
    assert "住院号" not in report["missing_columns"] and "入院时间" not in report["missing_columns"]


def test_适配层与引擎层无exec_eval_importlib动态执行():
    roots = [os.path.join(PROJECT_ROOT, "fee_audit", name) for name in ("adapters", "engine", "normalize", "catalog", "report")]
    pattern = re.compile(
        r"\bexec\s*\(|\beval\s*\(|\bimportlib\b|\b__import__\s*\(|(?<!re\.)\bcompile\s*\(|\bregister_generated_function\b"
    )
    offenders = []
    scanned = 0
    for root in roots:
        for dirpath, _dirs, files in os.walk(root):
            if "__pycache__" in dirpath:
                continue
            for name in files:
                if not name.endswith(".py"):
                    continue
                path = os.path.join(dirpath, name)
                scanned += 1
                text = open(path, encoding="utf-8").read()
                if pattern.search(text):
                    offenders.append(os.path.relpath(path, PROJECT_ROOT))
    assert scanned >= 15
    assert offenders == [], f"发现动态执行业务代码路径：{offenders}"


def test_目录声明了但适配器不存在的来源id报明确错误():
    catalog = load_catalog()
    # 现有目录的来源都能解析到适配器
    resolved = check_catalog_sources(catalog)
    assert resolved["settlement_list"] == ["file_drop", "his_views"]
    assert resolved["daily_fee_detail"] == ["file_drop"]
    assert adapters_for_source("api")[0].name == "his_api"
    assert adapters_for_source("no_such_source") == []
    # 目录新增一个没有适配器的来源 id → 报 SOURCE_ADAPTER_MISSING，点名来源与核查项，不静默跳过
    bad_entry = CatalogEntry(
        id="R9", kind="rule", source="drg_group", operator="x",
        basis="测试", severity_weight=0.0, output_type="constraint",
    )
    bad_catalog = replace(catalog, entries=catalog.entries + (bad_entry,))
    with pytest.raises(AdapterError) as exc_info:
        check_catalog_sources(bad_catalog)
    err = exc_info.value
    assert err.code == "SOURCE_ADAPTER_MISSING"
    assert "drg_group" in str(err) and "R9" in str(err)
    assert "不静默跳过" in str(err)
    # 混合合法条目也不会被放过：只报缺失来源
    assert "settlement_list" not in str(err)
