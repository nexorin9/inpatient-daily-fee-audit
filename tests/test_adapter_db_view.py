"""任务 28：HIS 只读视图适配器 + 五类失败路径（连不上/字段改名/非UTF-8/无权限/部分来源）。"""

from __future__ import annotations

import os
import sqlite3
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from adapter_fixtures import build_views_database, canonical_stays  # noqa: E402
from fee_audit.adapters import db_view  # noqa: E402
from fee_audit.adapters.base import (  # noqa: E402
    AdapterError,
    FieldMappingMismatchError,
    STATUS_PARTIAL,
    build_conclusion_guard,
)
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.rowref import parse_row_ref  # noqa: E402


def test_凭据只从环境变量读_缺失与连接失败与非法DSN(tmp_path, monkeypatch):
    monkeypatch.delenv("CF_HIS_DSN", raising=False)
    with pytest.raises(AdapterError) as exc_info:
        db_view.fetch_views()
    assert exc_info.value.code == "MISSING_CREDENTIAL" and "CF_HIS_DSN" in str(exc_info.value)
    with pytest.raises(AdapterError) as exc_info:
        db_view.fetch_views(f"sqlite:///{tmp_path / 'no_such.db'}")
    assert exc_info.value.code == "CONNECT_FAILED"
    with pytest.raises(AdapterError) as exc_info:
        db_view.fetch_views("mysql://user:pw@host/db")
    assert exc_info.value.code == "DSN_INVALID"
    source = open(db_view.__file__, encoding="utf-8").read()
    assert "CF_HIS_DSN" in source
    # 没有硬编码连接串/口令
    assert "os.environ" in source
    for token in ("oracle://scott", "jdbc:", "password='", 'password="'):
        assert token not in source


def test_字段改名报FIELD_MAPPING_MISMATCH且列出缺失列不猜列名(tmp_path):
    stays = canonical_stays()
    db_path = str(tmp_path / "views.db")
    dsn = build_views_database(stays, db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("ALTER TABLE v_stay_days RENAME COLUMN 出院时间 TO discharge_time")
    conn.commit()
    conn.close()
    with pytest.raises(FieldMappingMismatchError) as exc_info:
        db_view.fetch_views(dsn)
    err = exc_info.value
    assert err.code == "FIELD_MAPPING_MISMATCH"
    assert err.view == "v_stay_days"
    assert err.missing == ["出院时间"]  # 原样列出缺失列，不含猜出的列名
    assert "出院时间" in err.expected and "入院时间" in err.expected
    payload = err.to_dict()
    assert payload["missing_columns"] == ["出院时间"]
    assert payload["expected_columns"] == db_view.REQUIRED_COLUMNS["stay"]
    assert payload["suggested_mapping_source"] == db_view.MAPPING_HINT
    assert "discharge_time" not in str(payload["missing_columns"])

    # 费用视图缺列同样报（列出全部缺失列）
    dsn2 = build_views_database(stays, str(tmp_path / "views2.db"))
    conn = sqlite3.connect(str(tmp_path / "views2.db"))
    conn.execute("ALTER TABLE v_inpatient_daily_fee RENAME COLUMN 收费数量 TO qty")
    conn.commit()
    conn.close()
    with pytest.raises(FieldMappingMismatchError) as exc_info:
        db_view.fetch_views(dsn2)
    assert exc_info.value.missing == ["收费数量"] and exc_info.value.view == "v_inpatient_daily_fee"


def test_非UTF8文本报ENCODING_ERROR(tmp_path):
    stays = canonical_stays()
    db_path = str(tmp_path / "views_enc.db")
    dsn = build_views_database(stays, db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE v_stay_days SET 入院科别代码 = ? WHERE rowid = 1", (b"\xff\xfe\xba\xba",))
    conn.commit()
    conn.close()
    with pytest.raises(AdapterError) as exc_info:
        db_view.fetch_views(dsn)
    assert exc_info.value.code == "ENCODING_ERROR"


def test_只读账号无权限报PERMISSION_DENIED(monkeypatch):
    class DeniedConn:
        def execute(self, *args, **kwargs):
            raise sqlite3.OperationalError("access permission denied")

        def close(self):
            return None

    monkeypatch.setattr(db_view, "connect", lambda dsn=None: (DeniedConn(), "sqlite"))
    with pytest.raises(AdapterError) as exc_info:
        db_view.fetch_views("sqlite:///ignored.db")
    assert exc_info.value.code == "PERMISSION_DENIED"


def test_三视图只取到两个判partial_source且批次不出结论(tmp_path):
    stays = canonical_stays()
    dsn = build_views_database(stays, str(tmp_path / "views_partial.db"),
                               skip_views=("v_ip_admit_transfer",))
    result = db_view.fetch_views(dsn)
    assert result.status == STATUS_PARTIAL and not result.ok
    assert result.records == []  # 不按两视图凑结论
    assert result.error_code == "PARTIAL_SOURCE"
    assert result.missing == ["v_ip_admit_transfer"]
    assert "只取到 2/3 个视图" in (result.error_message or "")
    assert set(result.details["views_present"]) == {"v_stay_days", "v_inpatient_daily_fee"}
    guard = build_conclusion_guard(result)
    assert guard["allow"] is False and guard["conclusion"] is None
    assert guard["missing"] == ["v_ip_admit_transfer"] and guard["status"] == STATUS_PARTIAL
    # 注册表签名入口同样拒绝出结论
    with pytest.raises(AdapterError) as exc_info:
        db_view.load_views([dsn], "", "")
    assert exc_info.value.code == "PARTIAL_SOURCE"
    # 只有两个视图时根本不会调用判定引擎（记录为空 → 无结论）
    assert audit_batch([], load_catalog()) == []


def test_三视图齐全时正常装载并可判定(tmp_path):
    stays = canonical_stays()
    dsn = build_views_database(stays, str(tmp_path / "views_ok.db"))
    result = db_view.fetch_views(dsn)
    assert result.ok and result.status == "ok"
    assert [s.stay_no for s in result.records] == ["S2026-9001", "S2026-9002"]
    assert result.loaded == ["S2026-9001", "S2026-9002"] and result.missing == []
    first = result.records[0]
    parse_row_ref(first.stay_row_ref)
    assert first.stay_row_ref.startswith("view:v_stay_days#")
    assert all(i.row_ref.startswith("view:v_inpatient_daily_fee#") for i in first.fee_items)
    # 转科样例：两段科室路径 + 一条转科记录
    second = result.records[1]
    assert second.dept_path == ["0103", "0105"] and len(second.transfers) == 1
    verdicts = audit_batch([s.to_dict() for s in result.records], load_catalog())
    assert {v["verdict"] for v in verdicts} <= {"违规", "合规", "不可判定"}
    assert len(verdicts) >= 3
