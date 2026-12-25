"""任务 27：适配器契约 + StayRecord 内部结构 + field_map 装载（三形态骨架跑通同一份样例）。"""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime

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
from fee_audit.adapters import registered_adapters  # noqa: E402
from fee_audit.adapters.base import (  # noqa: E402
    ADAPTER_SIGNATURE,
    AdapterError,
    FeeItem,
    StayRecord,
    expected_columns,
    finalize_stay,
    get_adapter,
    load_field_maps,
    validate_stay,
)
from fee_audit.catalog.schema import load_catalog  # noqa: E402


def test_统一签名与适配器注册表():
    assert ADAPTER_SIGNATURE.startswith("fn(inputs: list[str], save_dir: str, save_name: str)")
    assert registered_adapters() == ["file_drop", "his_api", "his_views"]
    for name in registered_adapters():
        spec = get_adapter(name)
        assert callable(spec.load_fn) and spec.source
    with pytest.raises(AdapterError) as exc_info:
        get_adapter("no_such_adapter")
    assert exc_info.value.code == "ADAPTER_NOT_FOUND"


def test_StayRecord与FeeItem必填校验不静默补默认值():
    good = canonical_stays()[0]
    validate_stay(good)  # 样例本身合法
    bad_no = StayRecord(stay_no="", in_at=datetime(2026, 3, 1), out_at=datetime(2026, 3, 2), actual_stay_days=1,
                        dept_path=["0103"], stay_row_ref="csv:s!A2")
    with pytest.raises(AdapterError) as exc_info:
        validate_stay(bad_no)
    assert exc_info.value.code == "STAY_VALIDATION" and "stay_no 为空" in str(exc_info.value)
    bad_order = StayRecord(stay_no="S1", in_at=datetime(2026, 3, 5), out_at=datetime(2026, 3, 1),
                           actual_stay_days=1, dept_path=["0103"], stay_row_ref="csv:s!A2")
    with pytest.raises(AdapterError) as exc_info:
        validate_stay(bad_order)
    assert "早于 in_at" in str(exc_info.value)
    bad_item = StayRecord(
        stay_no="S1", in_at=datetime(2026, 3, 1), out_at=datetime(2026, 3, 5), actual_stay_days=4,
        dept_path=["0103"], stay_row_ref="csv:s!A2",
        fee_items=[FeeItem("ZL0010", "床位费", "0103", datetime(2026, 3, 2).date(), -1, "天", "")],
    )
    with pytest.raises(AdapterError) as exc_info:
        validate_stay(bad_item)
    message = str(exc_info.value)
    assert "row_ref 为空" in message and "billed_qty 非法" in message
    # 缺 row_ref 且未标缺列 → 拒
    no_ref = StayRecord(stay_no="S1", in_at=datetime(2026, 3, 1), out_at=datetime(2026, 3, 5),
                        actual_stay_days=4, dept_path=["0103"], stay_row_ref="")
    with pytest.raises(AdapterError):
        validate_stay(no_ref)


def test_收尾统一回填daily_flag与口径来源标记():
    catalog = load_catalog()
    stay = canonical_stays()[0]
    stay.field_sources = {}
    for item in stay.fee_items:
        object.__setattr__(item, "daily_flag", False)
    finalize_stay(stay, catalog)
    flags = {i.item_code: i.daily_flag for i in stay.fee_items}
    assert flags["ZL0010"] is True and flags["HL0040"] is True and flags["JC0020"] is False
    assert stay.field_sources == {k: "settlement_list" for k in ("in_at", "out_at", "actual_stay_days", "dept_path", "transfers")}
    raw = stay.to_dict()
    assert all("daily_flag" in item for item in raw["fee_items"])
    assert StayRecord.from_dict(raw) == stay


def test_field_map装载成取数指令():
    catalog = load_catalog()
    directives = load_field_maps(catalog)
    assert set(directives) == {"R1", "R2", "R3", "R5"}
    r1 = directives["R1"]
    assert r1.sources == ("settlement_list", "daily_fee_detail")
    assert r1.column("item_code") == "项目编码" and r1.column("billed_qty") == "收费数量"
    assert r1.column("stay_no") == "住院号" and r1.column("fee_date") == "费用日期"
    assert r1.columns_for_source("daily_fee_detail")["fee_date"] == "费用日期"
    assert r1.columns_for_source("medical_record_homepage") == {}
    r3 = directives["R3"]
    assert r3.sources == ("settlement_list", "daily_fee_detail") and r3.column("transfers") == "转科科别"
    expected_settle = expected_columns(catalog, "settlement_list")
    assert "入院时间" in expected_settle and "出院时间" in expected_settle and "实际住院天数" in expected_settle
    fee_cols = set(expected_columns(catalog, "daily_fee_detail"))
    assert {"项目编码", "费用日期", "收费数量", "科室编码"} <= fee_cols
    # 目录里来源含 daily_fee_detail 的条目（R1/R2/R3）其 field_map 列全部进入期望列
    assert fee_cols == set({"住院号", "入院时间", "出院时间", "实际住院天数", "科室编码",
                            "项目编码", "费用日期", "收费数量", "转科科别"})
    assert expected_columns(catalog, "no_such_source") == []


def test_三种形态最简骨架同一份样例均可跑通(tmp_path):
    catalog = load_catalog()
    stays = canonical_stays()
    batch_dir = write_sample_csv_batch(stays, str(tmp_path / "drop"))
    dsn = build_views_database(stays, str(tmp_path / "views.db"))
    state, server, url = start_his_stub(stays)
    stay_list = tmp_path / "stays.json"
    stay_list.write_text(json.dumps([s.stay_no for s in stays]), encoding="utf-8")
    old_env = {k: os.environ.get(k) for k in ("CF_HIS_BASE_URL", "CF_HIS_TOKEN", "CF_HIS_DSN", "CF_BILLING_DROP_DIR")}
    os.environ["CF_HIS_BASE_URL"] = url
    os.environ["CF_HIS_TOKEN"] = STUB_TOKEN
    os.environ["CF_HIS_DSN"] = dsn
    os.environ["CF_BILLING_DROP_DIR"] = batch_dir
    try:
        save_dir = str(tmp_path / "steps")
        forms = {
            "file_drop": get_adapter("file_drop").load_fn([batch_dir], save_dir, "step_1.json"),
            "his_views": get_adapter("his_views").load_fn([dsn], save_dir, "step_1.json"),
            "his_api": get_adapter("his_api").load_fn([str(stay_list)], save_dir, "step_1.json"),
        }
    finally:
        for k, v in old_env.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        server.shutdown()
    prefixes = {"file_drop": "csv:", "his_views": "view:", "his_api": "api:"}
    for form, payload in forms.items():
        assert [r["stay_no"] for r in payload] == ["S2026-9001", "S2026-9002"], form
        for record in payload:
            assert record["stay_row_ref"].startswith(prefixes[form]), form
            assert record["fee_items"] and all(i["row_ref"].startswith(prefixes[form]) for i in record["fee_items"])
            assert all(i["daily_flag"] in (True, False) for i in record["fee_items"])
            assert record["field_sources"]["in_at"] == "settlement_list"
    # 三形态同一份样例的判定结果一致（业务字段一致，仅依据行锚点形态不同）
    from fee_audit.engine.audit import audit_batch

    results = {form: audit_batch(payload, catalog) for form, payload in forms.items()}
    base = [{k: v for k, v in r.items() if k != "row_ref" and k != "credibility"} for r in results["file_drop"]]
    for form in ("his_views", "his_api"):
        other = [{k: v for k, v in r.items() if k != "row_ref" and k != "credibility"} for r in results[form]]
        assert other == base, form
