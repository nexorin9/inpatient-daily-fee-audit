"""任务 9：归一引擎边界四 —— day_boundary 口径归一（跨零点切归属日）。"""

from __future__ import annotations

import os
import sys
from dataclasses import replace

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.catalog.schema import Caliber, load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_stay  # noqa: E402
from fee_audit.normalize.caliber import (  # noqa: E402
    CaliberError,
    day_index,
    segment_billable_days,
    validate_caliber,
)
from fee_audit.normalize.stay_segments import split_stay  # noqa: E402
from helpers import make_stay  # noqa: E402


def _stay_with_bill(billed: int):
    return make_stay("D1", "2026-03-01 14:00", "2026-03-03 10:00", 2,
                     items=[("ZL0010", "0103", "2026-03-02", billed)])


def test_同一个住院换day_boundary结论随之变化():
    catalog = load_catalog()
    # 14:00 入院 03-01 / 10:00 出院 03-03；同一份费用（计 2 天）在两套日界下结论翻转
    stay2 = _stay_with_bill(2)
    v_mid = audit_stay(stay2, catalog)[0]
    v_noon = audit_stay(stay2, replace(catalog, caliber=replace(catalog.caliber, day_boundary="12:00")))[0]
    assert v_mid.verdict == "合规" and v_mid.billable_days == 2
    assert v_noon.verdict == "违规" and v_noon.billable_days == 1 and v_noon.diff_days == 1
    assert v_mid.catalog_version == v_noon.catalog_version == "2026-12-01"
    # 计 3 天时两套口径都违规，但可计天数与差值不同
    stay3 = _stay_with_bill(3)
    v_mid3 = audit_stay(stay3, catalog)[0]
    v_noon3 = audit_stay(stay3, replace(catalog, caliber=replace(catalog.caliber, day_boundary="12:00")))[0]
    assert v_mid3.billable_days == 2 and v_mid3.diff_days == 1
    assert v_noon3.billable_days == 1 and v_noon3.diff_days == 2


def test_每条结论带口径版本():
    catalog = load_catalog()
    for case_stay in (_stay_with_bill(1), _stay_with_bill(3)):
        verdict = audit_stay(case_stay, catalog)[0]
        assert verdict.catalog_version == catalog.catalog_version == "2026-12-01"


def test_day_boundary三个取值换算():
    from datetime import datetime

    assert day_index(datetime(2026, 3, 1, 23, 59), "00:00").isoformat() == "2026-03-01"
    assert day_index(datetime(2026, 3, 2, 0, 1), "00:00").isoformat() == "2026-03-02"
    assert day_index(datetime(2026, 3, 1, 11, 59), "12:00").isoformat() == "2026-02-28"
    assert day_index(datetime(2026, 3, 1, 12, 1), "12:00").isoformat() == "2026-03-01"
    admission = datetime(2026, 3, 1, 14, 0)
    assert day_index(datetime(2026, 3, 1, 14, 0), "admission", admission).isoformat() == "2026-03-01"
    assert day_index(datetime(2026, 3, 2, 13, 59), "admission", admission).isoformat() == "2026-03-01"
    assert day_index(datetime(2026, 3, 2, 14, 0), "admission", admission).isoformat() == "2026-03-02"


def test_口径缺失不兜底走undetermined():
    catalog = load_catalog()
    caliber = replace(catalog.caliber, day_boundary=None)
    verdict = audit_stay(_stay_with_bill(2), replace(catalog, caliber=caliber))[0]
    assert verdict.verdict == "不可判定"
    assert verdict.reject_reason and verdict.reject_reason.startswith("口径未配置")
    assert "day_boundary" in verdict.reject_reason
    # 不得被当作合规或违规
    assert verdict.verdict not in ("合规", "违规")


def test_口径值非法时报错且提示可读():
    bad_values = [
        (replace(load_catalog().caliber, day_boundary="25:00"), "day_boundary"),
        (replace(load_catalog().caliber, day_boundary="99:99"), "day_boundary"),
        (replace(load_catalog().caliber, count_transfer_day=-1), "count_transfer_day"),
        (replace(load_catalog().caliber, count_transfer_day=3), "count_transfer_day"),
        (replace(load_catalog().caliber, count_discharge_day="yes"), "count_discharge_day"),
        (replace(load_catalog().caliber, count_op_day=7), "count_op_day"),
    ]
    stay = _stay_with_bill(1)
    seg = split_stay(stay)[0]
    for caliber, needle in bad_values:
        try:
            validate_caliber(caliber)
            raise AssertionError(f"应拒绝非法口径：{caliber}")
        except CaliberError as exc:
            assert needle in str(exc)
        try:
            segment_billable_days(seg, caliber)
            raise AssertionError("换算入口应拒绝非法口径")
        except CaliberError as exc:
            assert needle in str(exc)
