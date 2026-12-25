"""任务 24：口径目录版本化与留痕（旧结论按当时版本 replay 可复核）。"""

from __future__ import annotations

import json
import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from fee_audit.adapters.base import StayRecord  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.catalog.versioning import (  # noqa: E402
    VersionError,
    list_versions,
    load_version,
    replay_batch,
    validate_version,
    write_snapshot,
)
from fee_audit.engine.aggregator import aggregate  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.evaluate import load_gold_cases  # noqa: E402
from fee_audit.report.conclusion import write_conclusion  # noqa: E402


def _stays(n: int = 12) -> list[dict]:
    seen, stays = set(), []
    for case in load_gold_cases():
        if case["expected_key"] in seen:
            continue
        seen.add(case["expected_key"])
        stays.append(StayRecord.from_dict(case["input"]).to_dict())
        if len(stays) >= n:
            break
    return stays


def _write_batch(tmp_path, catalog, stays, batch_id="batch_v"):
    verdicts = audit_batch(stays, catalog)
    write_conclusion(str(tmp_path), batch_id, verdicts, catalog_version=catalog.catalog_version)
    steps = tmp_path / batch_id / "steps"
    steps.mkdir(parents=True, exist_ok=True)
    (steps / "step_1.json").write_text(json.dumps({"step_1": stays}, ensure_ascii=False), encoding="utf-8")
    return tmp_path / batch_id, verdicts


def test_版本号校验与缺失格式非法报错():
    assert list_versions() == ["2026-06-01", "2026-12-01"]
    for bad in ("", None, "latest", "2026/12/01", "20261201", "2026-12-1"):
        with pytest.raises(VersionError):
            validate_version(bad)
    assert validate_version(" 2026-12-01 ") == "2026-12-01"
    with pytest.raises(VersionError):
        load_version("latest")


def test_版本不存在时报错并给出可用版本且不回退最新():
    with pytest.raises(VersionError) as exc_info:
        load_version("2025-01-01")
    msg = str(exc_info.value)
    assert "2025-01-01 不存在" in msg
    assert "2026-06-01" in msg and "2026-12-01" in msg
    assert "可用版本" in msg


def test_当前目录与当前版本快照一致且快照幂等():
    live = load_catalog()
    snap = load_version(live.catalog_version)
    assert live == snap
    assert live.catalog_version == "2026-12-01" and snap.caliber.day_boundary == "00:00"
    old = load_version("2026-06-01")
    assert old.caliber.count_discharge_day is True and old.caliber.count_transfer_day == 2
    assert old.catalog_version != live.catalog_version


def test_同版本快照不可覆盖不同内容(tmp_path):
    live = load_catalog()
    p1 = write_snapshot(live, tmp_path)
    p2 = write_snapshot(live, tmp_path)
    assert p1 == p2 and p1.exists()
    from dataclasses import replace
    altered = replace(live, title=live.title + "（改）")
    with pytest.raises(VersionError):
        write_snapshot(altered, tmp_path)


def test_结论逐条带版本且结论文件顶层写批次版本(tmp_path):
    catalog = load_version("2026-12-01")
    batch_dir, verdicts = _write_batch(tmp_path, catalog, _stays())
    conclusion = json.loads((batch_dir / "conclusion.json").read_text(encoding="utf-8"))
    assert len(conclusion) == len(verdicts)
    assert all(v["catalog_version"] == "2026-12-01" for v in conclusion.values())
    manifest = json.loads((batch_dir / "run_manifest.json").read_text(encoding="utf-8"))
    assert manifest["catalog_version"] == "2026-12-01"
    assert manifest["verdict_count"] == len(conclusion)


def test_按当时版本replay逐字段相等(tmp_path):
    # 1) 当前版本批次：按 2026-12-01 replay → 逐字段相等
    current = load_version("2026-12-01")
    batch_dir, verdicts = _write_batch(tmp_path, current, _stays())
    r = replay_batch(batch_dir)
    assert r["version"] == r["stored_version"] == "2026-12-01"
    assert r["equal"] is True and r["diffs"] == []
    assert r["stored_count"] == r["recomputed_count"] == len(verdicts)
    assert replay_batch(batch_dir, version="2026-12-01")["equal"] is True

    # 2) 历史版本批次：当时按 2026-06-01 判的结论，用 2026-06-01 replay 仍逐字段相等
    old = load_version("2026-06-01")
    old_dir, old_verdicts = _write_batch(tmp_path, old, _stays(), batch_id="batch_old")
    assert all(v["catalog_version"] == "2026-06-01" for v in old_verdicts)
    r_old = replay_batch(old_dir, version="2026-06-01")
    assert r_old["equal"] is True and r_old["diffs"] == []
    assert json.loads((old_dir / "run_manifest.json").read_text(encoding="utf-8"))["catalog_version"] == "2026-06-01"

    # 3) 用新口径去重算旧批次会得到不同结论（说明为何必须锁定当时版本），且 replay 如实报出差异
    r_wrong = replay_batch(old_dir, version="2026-12-01")
    assert r_wrong["equal"] is False and r_wrong["diffs"]
    fields = set().union(*(set(d["fields"]) for d in r_wrong["diffs"]))
    assert "catalog_version" in fields and "verdict" in fields or "billable_days" in fields


def test_replay指定不存在的版本报错并列出可用版本(tmp_path):
    catalog = load_version("2026-12-01")
    batch_dir, _ = _write_batch(tmp_path, catalog, _stays())
    with pytest.raises(VersionError) as exc_info:
        replay_batch(batch_dir, version="1999-01-01")
    assert "1999-01-01" in str(exc_info.value) and "2026-12-01" in str(exc_info.value)


def test_快照内容与文件名版本不一致时报错(tmp_path):
    live = load_catalog()
    snap_dir = tmp_path / "versions"
    snap_dir.mkdir()
    data = json.loads(open("fee_audit/catalog/daily_fee_catalog.json", encoding="utf-8").read())
    data["catalog_version"] = "2027-01-01"
    (snap_dir / "2027-02-02.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(VersionError) as exc_info:
        load_version("2027-02-02", versions_dir=snap_dir)
    assert "不一致" in str(exc_info.value)
    assert live.catalog_version == "2026-12-01"
