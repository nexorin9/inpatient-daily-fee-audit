"""任务 45：CLI 六子命令（run / replay / export / doctor / bench / confirm）。

覆盖：
  · 每个子命令 --help 退出 0、失败给非 0 退出码与稳定错误码
  · replay 同参复跑与既有结论逐字段比对（一致 / 有差异 / 缺基线）
  · export 合规按日计费基准清单 baseline.json（最多可计天数、豁免、拒判不反推、非按日项目不进清单）
  · doctor 启动自检：凭据位、视图连通性、长连接、回调事件订阅（未订阅 / 冲突 / 未知事件必须明确报错）、口径完整性
  · bench 门槛通过 / 未过返回非 0
  · confirm 与卡片按钮共用状态机：写回成功、重复确认不二次出站、退回、不可判定阻断、
    默认出站只读环境变量（缺凭据明确报 MISSING_CREDENTIAL，不指向任何 mock 端点）
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from fee_audit import cli, config, doctor as doctor_mod  # noqa: E402
from fee_audit.adapters.base import STATUS_PARTIAL, AdapterError, AdapterResult  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.im import feishu  # noqa: E402
from fee_audit.report import baseline as baseline_mod  # noqa: E402
from fee_audit.report.batch_runner import run_batch  # noqa: E402
from fee_audit.state import store  # noqa: E402

SAMPLE_BATCH = os.path.join(PROJECT_ROOT, "tests", "samples", "batch_20260315")
BATCH_ID = "batch_20260315"
SUBCOMMANDS = ("run", "replay", "export", "doctor", "bench", "confirm")


# ---------------------------------------------------------------------------
# 夹具与工具
# ---------------------------------------------------------------------------


def _sub_env(**extra: Any) -> dict[str, str]:
    """子进程环境：清掉宿主 CF_* 环境变量，避免受本机配置影响。"""
    env = {k: v for k, v in os.environ.items() if not k.startswith("CF_")}
    env["PYTHONIOENCODING"] = "utf-8"
    env.update({k: str(v) for k, v in extra.items()})
    return env


def _cli(*args: str, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fee_audit.cli", *args],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env if env is not None else _sub_env(),
        check=False,
    )


@pytest.fixture
def reports_root(tmp_path: Path) -> Path:
    out = tmp_path / "reports"
    result = run_batch(SAMPLE_BATCH, out, load_catalog())
    assert result.verdict_count == 7
    return out


class _FakeReport:
    fee_item_count = 14


class _FakeViewsResult:
    ok = True
    records = [1, 2, 3, 4, 5]
    report = _FakeReport()
    error_code = None
    error_message = None
    missing: list[str] = []


def _views_ok(**_kwargs: Any) -> _FakeViewsResult:
    return _FakeViewsResult()


def _avail_ok(**_kwargs: Any) -> dict[str, Any]:
    return {"available": True, "code": None, "message": "ok", "fallback": []}


def _avail_driver_missing(**_kwargs: Any) -> dict[str, Any]:
    return {
        "available": False,
        "code": "DRIVER_MISSING",
        "message": "缺少 websockets 依赖：python -m pip install websockets；可先降级到回复指令 / CLI 确认",
        "fallback": ["reply_command", "cli_confirm"],
    }


def _full_env(**overrides: Any) -> dict[str, str]:
    env = {
        "CF_HIS_BASE_URL": "https://his.example.invalid",
        "CF_HIS_TOKEN": "token-xyz",
        "CF_BILLING_DROP_DIR": "/drop",
        "CF_HIS_DSN": "sqlite:///views.db",
        "CF_FEISHU_APP_ID": "cli_app",
        "CF_FEISHU_APP_SECRET": "secret",
        "CF_FEISHU_BOT_TOKEN": "bot",
        "CF_FEISHU_EVENT_SUBSCRIPTIONS": "card.action.trigger",
    }
    env.update(overrides)
    return env


def _by_name(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {check["name"]: check for check in report["checks"]}


# ---------------------------------------------------------------------------
# 1. 帮助与退出码
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("command", SUBCOMMANDS)
def test_每个子命令都有_help_且退出码为0(command: str):
    proc = _cli(command, "--help")
    assert proc.returncode == 0, proc.stderr
    assert "usage:" in proc.stdout
    assert command in proc.stdout


def test_顶层帮助列出六个子命令():
    proc = _cli("--help")
    assert proc.returncode == 0
    for command in SUBCOMMANDS:
        assert command in proc.stdout


# ---------------------------------------------------------------------------
# 2. replay
# ---------------------------------------------------------------------------


def test_replay_同参复跑逐字段一致(reports_root: Path, capsys: pytest.CaptureFixture[str]):
    rc = cli.main(["replay", "--batch", SAMPLE_BATCH, "--out", str(reports_root)])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "复跑一致" in out.out and "共 7 笔" in out.out


def test_replay_既有结论被改动能指出差异字段(reports_root: Path, capsys: pytest.CaptureFixture[str]):
    path = reports_root / BATCH_ID / "conclusion.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["S2026-0001+ZL0010"]["diff_days"] = 2
    data["S2026-0003+HL0040"]["note"] = "被改过的备注"
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    rc = cli.main(["replay", "--batch", SAMPLE_BATCH, "--out", str(reports_root)])
    out = capsys.readouterr()
    assert rc == 1
    assert "REPLAY_MISMATCH" in out.err
    assert "复跑不一致" in out.out
    assert "S2026-0001+ZL0010" in out.out and "diff_days" in out.out
    assert "S2026-0003+HL0040" in out.out and "note" in out.out


def test_replay_缺既有基线明确报错(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    rc = cli.main(["replay", "--batch", SAMPLE_BATCH, "--out", str(tmp_path)])
    out = capsys.readouterr()
    assert rc == 1
    assert "REPLAY_REFERENCE_NOT_FOUND" in out.err


def test_replay_json输出可机读(reports_root: Path, capsys: pytest.CaptureFixture[str]):
    rc = cli.main(["replay", "--batch", SAMPLE_BATCH, "--out", str(reports_root), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["identical"] is True
    assert payload["keys_reference"] == 7 and payload["keys_replay"] == 7
    assert payload["differences"] == []
    assert payload["catalog_version"] == "2026-12-01"


# ---------------------------------------------------------------------------
# 3. export：合规按日计费基准清单
# ---------------------------------------------------------------------------


def test_export_产出合规按日计费基准清单(reports_root: Path, capsys: pytest.CaptureFixture[str]):
    rc = cli.main(["export", "--batch", BATCH_ID, "--reports", str(reports_root)])
    out = capsys.readouterr()
    assert rc == 0, out.err
    path = reports_root / BATCH_ID / "baseline.json"
    assert path.exists()
    data = json.loads(path.read_text(encoding="utf-8"))

    assert data["kind"] == "daily_fee_baseline"
    assert data["batch"] == BATCH_ID
    assert data["catalog_version"] == "2026-12-01"
    assert "收费处开单前" in data["purpose"] and "不写回 HIS" in data["purpose"]
    assert "billable_days + exempted_days" in data["max_billable_days_rule"]

    entries = data["entries"]
    assert set(entries) == {
        "S2026-0001+ZL0010",
        "S2026-0002+ZL0010",
        "S2026-0003+HL0040",
        "S2026-0003+ZL0010",
        "S2026-0004+ZL0010",
        "S2026-0005+ZL0010",
    }
    # 非按日计费项目不进清单（HX0030 化验费是 R2 越界违规，不是按日天数口径）
    assert "S2026-0004+HX0030" not in entries

    # 违规：最多可计 = 按口径可计天数（12 计费 / 可计 9 / 差 3）
    e1 = entries["S2026-0001+ZL0010"]
    assert e1["max_billable_days"] == 9 and e1["status"] == "ok"
    assert e1["verdict"] == "违规" and e1["billed_days"] == 12 and e1["diff_days"] == 3
    assert e1["basis_ref"] and e1["row_ref"]
    # 合规含转科豁免：4 天 = 可计 3 + 合法豁免 1
    e2 = entries["S2026-0002+ZL0010"]
    assert e2["max_billable_days"] == 4 and e2["exempted_days"] == 1 and e2["status"] == "ok"
    assert entries["S2026-0003+HL0040"]["max_billable_days"] == 8
    assert entries["S2026-0003+ZL0010"]["max_billable_days"] == 8
    assert entries["S2026-0004+ZL0010"]["max_billable_days"] == 14
    # 不可判定：不反推，明确置 null 并带拒判原因
    und = entries["S2026-0005+ZL0010"]
    assert und["max_billable_days"] is None and und["status"] == "undetermined"
    assert "来源部分缺失" in und["unavailable_reason"]

    summary = data["summary"]
    assert summary["entries"] == 6 and summary["with_max_days"] == 5
    assert summary["undetermined"] == 1 and summary["unavailable"] == 0
    assert summary["skipped_non_daily"] == 1
    assert summary["skipped_non_daily_keys"] == ["S2026-0004+HX0030"]
    assert summary["verdict_distribution"]["违规"] == 2
    assert summary["verdict_distribution"]["合规"] == 3
    assert summary["verdict_distribution"]["不可判定"] == 1

    assert "最多可计 9 天" in out.out
    assert "最多可计 4 天（含合法豁免 1 天）" in out.out
    assert "基准清单：" in out.out


def test_export_json模式与自定义输出路径(reports_root: Path, tmp_path: Path, capsys):
    custom = tmp_path / "custom-baseline.json"
    rc = cli.main(["export", "--batch", BATCH_ID, "--reports", str(reports_root), "--out", str(custom), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0 and custom.exists()
    assert Path(payload["path"]).resolve() == custom.resolve()
    assert payload["entries"]["S2026-0001+ZL0010"]["max_billable_days"] == 9
    # 默认路径不应被写
    assert not (reports_root / BATCH_ID / "baseline.json").exists()


def test_export_缺结论文件或批次号报错(reports_root: Path, capsys):
    rc = cli.main(["export", "--batch", "batch_not_exist", "--reports", str(reports_root)])
    out = capsys.readouterr()
    assert rc == 1 and "CONCLUSION_NOT_FOUND" in out.err
    rc2 = cli.main(["export", "--batch", "  ", "--reports", str(reports_root)])
    out2 = capsys.readouterr()
    assert rc2 == 1 and "MISSING_BATCH_ID" in out2.err


def test_基准清单_非天数口径违规不反推且非法结论报错():
    catalog = load_catalog()
    conclusion = {
        "S9+ZL0010": {
            "stay_no": "S9", "item_code": "ZL0010", "item_name": "床位费",
            "verdict": "违规", "rule_id": "R2", "basis_ref": "条款", "row_ref": ["csv:sheet!A1"],
            "catalog_version": "2026-12-01", "billed_days": 2, "billable_days": None,
            "diff_days": None, "exempted_days": 0, "reject_reason": None,
            "note": "费用发生日期超出住院区间",
        }
    }
    baseline = baseline_mod.build_baseline(conclusion, batch_id="b", catalog=catalog, generated_at="2026-12-15T00:00:00Z")
    entry = baseline["entries"]["S9+ZL0010"]
    assert entry["max_billable_days"] is None and entry["status"] == "unavailable"
    assert entry["unavailable_reason"] == "费用发生日期超出住院区间"
    assert baseline["summary"]["unavailable"] == 1

    bad = {"S9+ZL0010": {"stay_no": "S9", "item_code": "ZL0010", "verdict": "违规"}}
    del bad["S9+ZL0010"]["item_code"]
    with pytest.raises(baseline_mod.BaselineError) as info:
        baseline_mod.build_baseline(bad, batch_id="b", catalog=catalog)
    assert info.value.code == "INVALID_CONCLUSION"

    unknown = {"S9+ZL0010": {"stay_no": "S9", "item_code": "ZL0010", "verdict": "差不多"}}
    with pytest.raises(baseline_mod.BaselineError) as info2:
        baseline_mod.build_baseline(unknown, batch_id="b", catalog=catalog)
    assert info2.value.code == "UNKNOWN_VERDICT"


# ---------------------------------------------------------------------------
# 4. doctor：启动自检
# ---------------------------------------------------------------------------


def test_doctor_全部就绪时八项全过():
    report = doctor_mod.run_doctor(env=_full_env(), fetch_views=_views_ok, availability=_avail_ok)
    assert report["ok"] is True, report["failed"]
    assert [c["name"] for c in report["checks"]] == list(doctor_mod.CHECK_ORDER)
    assert len(report["checks"]) == 8
    assert report["failed"] == []
    assert report["summary"] == {"total": 8, "passed": 8, "failed": 0, "exit_code": 0}
    checks = _by_name(report)
    assert checks["catalog"]["ok"] is True and checks["catalog"]["detail"]["catalog_version"] == "2026-12-01"
    assert checks["views"]["ok"] is True and checks["views"]["detail"]["stay_count"] == 5
    assert checks["long_connection"]["ok"] is True
    assert checks["event_subscription"]["detail"]["subscribed"] == ["card.action.trigger"]


def test_doctor_回调未订阅必须明确报错而不是静默():
    env = _full_env()
    env.pop("CF_FEISHU_EVENT_SUBSCRIPTIONS")
    report = doctor_mod.run_doctor(env=env, fetch_views=_views_ok, availability=_avail_ok)
    checks = _by_name(report)
    sub = checks["event_subscription"]
    assert report["ok"] is False
    assert sub["ok"] is False and sub["code"] == "EVENT_SUBSCRIPTION_MISSING"
    assert "回调事件未订阅" in sub["message"] and "card.action.trigger" in sub["message"]
    assert report["failed"] == [
        {"name": "event_subscription", "code": "EVENT_SUBSCRIPTION_MISSING", "message": sub["message"]}
    ]


def test_doctor_订阅冲突与未知事件明确报错():
    conflict_env = _full_env(CF_FEISHU_EVENT_SUBSCRIPTIONS="card.action.trigger,card.action.trigger_v1")
    report = doctor_mod.run_doctor(env=conflict_env, fetch_views=_views_ok, availability=_avail_ok)
    assert _by_name(report)["event_subscription"]["code"] == "EVENT_SUBSCRIPTION_CONFLICT"

    v1_only_env = _full_env(CF_FEISHU_EVENT_SUBSCRIPTIONS="card.action.trigger_v1")
    report2 = doctor_mod.run_doctor(env=v1_only_env, fetch_views=_views_ok, availability=_avail_ok)
    assert _by_name(report2)["event_subscription"]["code"] == "EVENT_SUBSCRIPTION_CONFLICT"

    unknown_env = _full_env(CF_FEISHU_EVENT_SUBSCRIPTIONS="card.action.trigger,im.message.receive_v1")
    report3 = doctor_mod.run_doctor(env=unknown_env, fetch_views=_views_ok, availability=_avail_ok)
    assert _by_name(report3)["event_subscription"]["code"] == "UNKNOWN_EVENT_SUBSCRIPTION"


def test_doctor_凭据位缺失逐项报错():
    report = doctor_mod.run_doctor(env={}, fetch_views=_views_ok, availability=_avail_ok)
    checks = _by_name(report)
    assert report["ok"] is False
    his = checks["credentials.his_writeback"]
    assert his["ok"] is False and his["code"] == "MISSING_CREDENTIAL"
    assert his["detail"]["missing"] == ["CF_HIS_BASE_URL", "CF_HIS_TOKEN"]
    feishu = checks["credentials.feishu"]
    assert feishu["ok"] is False and feishu["code"] == "MISSING_CREDENTIAL"
    assert feishu["detail"]["missing"] == ["CF_FEISHU_APP_ID", "CF_FEISHU_APP_SECRET", "CF_FEISHU_BOT_TOKEN"]
    intake = checks["credentials.intake"]
    assert intake["ok"] is False and intake["code"] == "MISSING_CREDENTIAL"
    assert "CF_BILLING_DROP_DIR" in intake["message"] and "CF_HIS_DSN" in intake["message"]
    views = checks["views"]
    assert views["ok"] is False and views["code"] == "MISSING_CREDENTIAL"
    assert views["detail"]["missing"] == ["CF_HIS_DSN"]
    # 企业微信为可选通道：未配置不算失败
    assert checks["credentials.wecom"]["ok"] is True
    assert checks["event_subscription"]["code"] == "EVENT_SUBSCRIPTION_MISSING"


def test_doctor_长连接缺依赖或缺凭据明确报错():
    report = doctor_mod.run_doctor(env=_full_env(), fetch_views=_views_ok, availability=_avail_driver_missing)
    check = _by_name(report)["long_connection"]
    assert report["ok"] is False
    assert check["ok"] is False and check["code"] == "DRIVER_MISSING"
    assert "websockets" in check["message"]
    assert check["detail"]["fallback"] == ["reply_command", "cli_confirm"]

    env_no_feishu = _full_env()
    for name in ("CF_FEISHU_APP_ID", "CF_FEISHU_APP_SECRET", "CF_FEISHU_BOT_TOKEN"):
        env_no_feishu.pop(name)
    # 飞书凭据位缺失：凭据检查明确报缺项；长连接可用性本身也判 MISSING_CREDENTIAL（不静默）
    raw_status = feishu.long_connection_availability(env={}, dependency_check=lambda: True)
    assert raw_status["available"] is False and raw_status["code"] == "MISSING_CREDENTIAL"
    assert "CF_FEISHU_APP_ID" in raw_status["message"]

    def avail_missing_cred(**_kwargs: Any) -> dict[str, Any]:
        return dict(raw_status)

    report2 = doctor_mod.run_doctor(
        env=env_no_feishu, fetch_views=_views_ok, availability=avail_missing_cred
    )
    checks2 = _by_name(report2)
    assert checks2["credentials.feishu"]["ok"] is False
    assert checks2["credentials.feishu"]["code"] == "MISSING_CREDENTIAL"
    check2 = checks2["long_connection"]
    assert check2["ok"] is False and check2["code"] == "MISSING_CREDENTIAL"
    assert report2["ok"] is False


def test_doctor_企业微信凭据半配置报错():
    env = _full_env(CF_WECOM_CORP_ID="corp-1", CF_WECOM_SECRET="sec-1")  # 缺 AGENT_ID
    report = doctor_mod.run_doctor(env=env, fetch_views=_views_ok, availability=_avail_ok)
    check = _by_name(report)["credentials.wecom"]
    assert check["ok"] is False and check["code"] == "MISSING_CREDENTIAL"
    assert check["detail"]["missing"] == ["CF_WECOM_AGENT_ID"]
    assert report["ok"] is False


def test_doctor_视图连接失败与部分来源明确报错(tmp_path: Path):
    def failing(**_kwargs: Any):
        raise AdapterError("CONNECT_FAILED", "Oracle 只读视图连接失败：ConnectionError")

    report = doctor_mod.run_doctor(env=_full_env(), fetch_views=failing, availability=_avail_ok)
    check = _by_name(report)["views"]
    assert check["ok"] is False and check["code"] == "CONNECT_FAILED"
    assert "连接失败" in check["message"]

    def partial(**_kwargs: Any):
        return AdapterResult(
            status=STATUS_PARTIAL,
            error_code="PARTIAL_SOURCE",
            error_message="只取到 2/3 个视图，缺 v_inpatient_daily_fee；不按部分视图出结论",
            missing=["v_inpatient_daily_fee"],
        )

    report2 = doctor_mod.run_doctor(env=_full_env(), fetch_views=partial, availability=_avail_ok)
    check2 = _by_name(report2)["views"]
    assert check2["ok"] is False and check2["code"] == "PARTIAL_SOURCE"
    assert check2["detail"]["missing"] == ["v_inpatient_daily_fee"]

    # 真实 db_view 路径：DSN 指向不存在的库文件 → CONNECT_FAILED（不联网、不注入）
    missing_db = tmp_path / "no-such-views.db"
    report3 = doctor_mod.run_doctor(
        env=_full_env(CF_HIS_DSN=f"sqlite:///{missing_db.as_posix()}"),
        availability=_avail_ok,
    )
    check3 = _by_name(report3)["views"]
    assert check3["ok"] is False and check3["code"] == "CONNECT_FAILED"
    assert "视图库文件不存在" in check3["message"]


def test_doctor_目录口径不完整明确报错(tmp_path: Path):
    raw = json.loads(Path(PROJECT_ROOT, "fee_audit", "catalog", "daily_fee_catalog.json").read_text(encoding="utf-8"))
    for key in ("day_boundary", "count_discharge_day", "count_transfer_day", "count_op_day"):
        raw.setdefault("caliber", {})[key] = None
    bad_catalog = tmp_path / "catalog_missing_caliber.json"
    bad_catalog.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

    report = doctor_mod.run_doctor(
        env=_full_env(), catalog_path=str(bad_catalog), fetch_views=_views_ok, availability=_avail_ok
    )
    check = _by_name(report)["catalog"]
    assert report["ok"] is False
    assert check["ok"] is False and check["code"] == "CALIBER_INCOMPLETE"
    assert set(check["detail"]["missing_caliber"]) == {
        "day_boundary", "count_discharge_day", "count_transfer_day", "count_op_day"
    }
    assert "口径参数未配置" in check["message"]


def test_doctor_目录文件损坏明确报错(tmp_path: Path):
    bad = tmp_path / "not_json.json"
    bad.write_text("{不是 JSON", encoding="utf-8")
    report = doctor_mod.run_doctor(env=_full_env(), catalog_path=str(bad), fetch_views=_views_ok, availability=_avail_ok)
    check = _by_name(report)["catalog"]
    assert check["ok"] is False and check["code"] == "CATALOG_INVALID"
    assert report["ok"] is False


def test_doctor命令_缺凭据非0退出并指明环节():
    proc = _cli("doctor")
    assert proc.returncode == 1
    assert "启动自检（doctor）" in proc.stdout
    assert "[FAIL]" in proc.stdout and "event_subscription" in proc.stdout
    assert "DOCTOR_FAILED" in proc.stderr
    assert "EVENT_SUBSCRIPTION_MISSING" in proc.stderr


def test_doctor命令_json模式输出可机读():
    proc = _cli("doctor", "--json")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    names = [c["name"] for c in payload["checks"]]
    assert names == list(doctor_mod.CHECK_ORDER)
    sub = next(c for c in payload["checks"] if c["name"] == "event_subscription")
    assert sub["code"] == "EVENT_SUBSCRIPTION_MISSING"


def test_配置与订阅解析只从环境变量读():
    assert config.parse_event_subscriptions(None) == ()
    assert config.parse_event_subscriptions(" card.action.trigger , , card.action.trigger ") == (
        "card.action.trigger",
    )
    empty = config.load_settings({})
    assert empty.missing_required() == ["CF_HIS_BASE_URL", "CF_HIS_TOKEN", "CF_BILLING_DROP_DIR"]
    assert empty.feishu_event_subscriptions == ()
    assert empty.his_base_url is None and empty.his_token is None
    full = config.load_settings(_full_env(CF_FEISHU_EVENT_SUBSCRIPTIONS="card.action.trigger, card.action.trigger"))
    assert full.missing_required() == []
    assert full.feishu_event_subscriptions == ("card.action.trigger",)


# ---------------------------------------------------------------------------
# 5. bench
# ---------------------------------------------------------------------------


def test_bench_对比报告与门槛(tmp_path: Path):
    out = tmp_path / "bench"
    proc = _cli("bench", "--out", str(out))
    assert proc.returncode == 0, proc.stderr
    assert "门槛通过" in proc.stdout
    assert "引擎 precision=1.0000" in proc.stdout
    data = json.loads((out / "bench-baseline-vs-engine.json").read_text(encoding="utf-8"))
    assert data["gate_passed"] is True
    assert data["engine"]["precision"] >= 0.95
    assert data["baseline"]["precision"] < data["engine"]["precision"]
    assert data["engine"]["total"] == data["baseline"]["total"] == 89
    assert (out / "bench-baseline-vs-engine.md").exists()


def test_bench_json模式(tmp_path: Path, capsys):
    rc = cli.main(["bench", "--out", str(tmp_path), "--json"])
    payload = json.loads(capsys.readouterr().out)
    assert rc == 0
    assert payload["gate_passed"] is True and payload["cases"] == 89
    assert Path(payload["paths"]["json"]).exists() and Path(payload["paths"]["md"]).exists()


def test_bench_门槛未过返回非0(tmp_path: Path, monkeypatch, capsys):
    real = cli.run_benchmark

    def fake(catalog, cases, baseline):
        result = real(catalog, cases, baseline)
        result["gate_passed"] = False
        return result

    monkeypatch.setattr(cli, "run_benchmark", fake)
    rc = cli.main(["bench", "--out", str(tmp_path)])
    out = capsys.readouterr()
    assert rc == 1
    assert "BENCH_GATE_FAILED" in out.err
    assert "门槛未过" in out.out


def test_bench_基线模块缺失明确报错(monkeypatch, tmp_path: Path):
    monkeypatch.setattr(cli, "_load_bench_baseline", lambda: (_ for _ in ()).throw(cli.CliError("BENCH_BASELINE_MISSING", "找不到反例基线模块")))
    rc = cli.main(["bench", "--out", str(tmp_path)])
    assert rc == 1


# ---------------------------------------------------------------------------
# 6. confirm：与卡片按钮共用状态机
# ---------------------------------------------------------------------------


def test_confirm_写回成功与重复确认不二次出站(reports_root: Path, tmp_path: Path):
    calls: list[dict[str, Any]] = []

    def outbound(payload):
        calls.append(dict(payload))
        return {"ticket_no": "T-CLI-0001", "http_status": 201}

    db = tmp_path / "state.sqlite3"
    first = cli.run_confirm(
        batch_id=BATCH_ID,
        stay_no="S2026-0001",
        item_code="ZL0010",
        operator="E1001",
        state_db=str(db),
        reports_root=str(reports_root),
        outbound=outbound,
        now="2026-12-15T08:00:00Z",
    )
    assert first["ok"] is True and first["outcome"] == "written_back"
    assert first["state_before"] == "judged" and first["state_after"] == "written_back"
    assert first["ticket_no"] == "T-CLI-0001"
    assert first["outbound_calls"] == 1 and first["duplicate"] is False
    assert first["imported"]["accepted"] == 7 and first["imported"]["rejected"] == 0
    assert len(calls) == 1
    assert calls[0]["stay_no"] == "S2026-0001" and calls[0]["item_code"] == "ZL0010"
    assert calls[0]["confirmed_by"] == "E1001" and calls[0]["audit_batch"] == BATCH_ID

    second = cli.run_confirm(
        batch_id=BATCH_ID,
        stay_no="S2026-0001",
        item_code="ZL0010",
        operator="E1001",
        state_db=str(db),
        reports_root=str(reports_root),
        outbound=outbound,
        now="2026-12-15T08:05:00Z",
    )
    assert second["ok"] is True and second["outcome"] == "duplicate" and second["duplicate"] is True
    assert second["ticket_no"] == "T-CLI-0001" and second["outbound_calls"] == 0
    assert "imported" not in second
    assert len(calls) == 1, "重复确认不得二次出站"

    conn = store.open_store(db)
    try:
        row = store.get_verdict(conn, BATCH_ID, "S2026-0001", "ZL0010")
        assert row["state"] == "written_back"
        receipts = store.list_receipts(conn, BATCH_ID)
        assert len(receipts) == 1 and receipts[0]["ticket_no"] == "T-CLI-0001"
        steps = [
            (t["from_state"], t["to_state"])
            for t in store.list_transitions(conn, BATCH_ID, stay_no="S2026-0001", item_code="ZL0010")
        ]
        assert steps == [("judged", "confirmed"), ("confirmed", "written_back")]
    finally:
        conn.close()


def test_confirm_退回与阻断走同一状态机(reports_root: Path, tmp_path: Path, capsys):
    db = tmp_path / "state.sqlite3"
    base = ["--batch", BATCH_ID, "--operator", "E1001", "--state-db", str(db), "--reports", str(reports_root)]

    rc = cli.main([
        "confirm", *base, "--stay", "S2026-0003", "--item", "ZL0010",
        "--reject", "--reason", "病程记录与收费不符",
    ])
    out = capsys.readouterr()
    assert rc == 0, out.err
    assert "judged → rejected" in out.out
    assert "已退回，不写回 HIS" in out.out
    assert "出站调用：0 次" in out.out

    # 已退回再确认 → 共用状态机阻断，状态不变
    rc2 = cli.main(["confirm", *base, "--stay", "S2026-0003", "--item", "ZL0010"])
    out2 = capsys.readouterr()
    assert rc2 == 1
    assert "ILLEGAL_TRANSITION" in out2.err
    assert "rejected → rejected" in out2.out

    # 不可判定不可被确认（与卡片按钮同一守卫）
    rc3 = cli.main(["confirm", *base, "--stay", "S2026-0005", "--item", "ZL0010"])
    out3 = capsys.readouterr()
    assert rc3 == 1
    assert "UNDETERMINED_NOT_CONFIRMABLE" in out3.err
    assert "undetermined → undetermined" in out3.out

    # 未知操作动作被拒绝
    with pytest.raises(cli.CliError) as info:
        cli.run_confirm(
            batch_id=BATCH_ID, stay_no="S2026-0001", item_code="ZL0010",
            operator="E1001", action="delete", state_db=str(db), reports_root=str(reports_root),
        )
    assert info.value.code == "UNKNOWN_ACTION"

    conn = store.open_store(db)
    try:
        assert store.get_verdict(conn, BATCH_ID, "S2026-0003", "ZL0010")["state"] == "rejected"
        assert store.get_verdict(conn, BATCH_ID, "S2026-0005", "ZL0010")["state"] == "undetermined"
        assert store.get_verdict(conn, BATCH_ID, "S2026-0001", "ZL0010")["state"] == "judged"
        confs = store.list_confirmations(conn, BATCH_ID)
        assert len(confs) == 1
        assert confs[0]["decision"] == "rejected" and confs[0]["confirmed_by"] == "E1001"
        reject_steps = [
            (t["from_state"], t["to_state"], t["operator"])
            for t in store.list_transitions(conn, BATCH_ID, stay_no="S2026-0003", item_code="ZL0010")
        ]
        assert reject_steps == [("judged", "rejected", "E1001")]
        assert store.list_receipts(conn, BATCH_ID) == []
    finally:
        conn.close()


def test_confirm_缺操作人或在结论里找不到笔明确报错(tmp_path: Path, capsys):
    rc = cli.main([
        "confirm", "--batch", BATCH_ID, "--stay", "S2026-0001", "--item", "ZL0010",
        "--operator", "  ", "--state-db", str(tmp_path / "s.db"), "--reports", str(tmp_path / "reports"),
    ])
    out = capsys.readouterr()
    assert rc == 1 and "MISSING_OPERATOR" in out.err

    rc2 = cli.main([
        "confirm", "--batch", BATCH_ID, "--stay", "S2026-9999", "--item", "ZL0010",
        "--operator", "E1001", "--state-db", str(tmp_path / "s2.db"), "--reports", str(tmp_path / "reports"),
    ])
    out2 = capsys.readouterr()
    assert rc2 == 1 and "UNKNOWN_VERDICT" in out2.err


def test_confirm_默认出站缺凭据明确失败且不产生回执(
    reports_root: Path, tmp_path: Path, capsys, monkeypatch
):
    for name in ("CF_HIS_BASE_URL", "CF_HIS_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    rc = cli.main([
        "confirm", "--batch", BATCH_ID, "--stay", "S2026-0001", "--item", "ZL0010",
        "--operator", "E1001", "--state-db", str(tmp_path / "s.db"), "--reports", str(reports_root),
    ])
    out = capsys.readouterr()
    assert rc == 1
    assert "MISSING_CREDENTIAL" in out.err
    assert "状态库导入" in out.out
    assert "judged → judged" in out.out
    assert "回执号：—" in out.out
    conn = store.open_store(tmp_path / "s.db")
    try:
        assert store.get_verdict(conn, BATCH_ID, "S2026-0001", "ZL0010")["state"] == "judged"
        receipts = store.list_receipts(conn, BATCH_ID)
        assert all(r["status"] == "failed" and not r["ticket_no"] for r in receipts)
        assert store.list_confirmations(conn, BATCH_ID) == []
    finally:
        conn.close()


def test_confirm命令_缺凭据默认路径非0退出且状态不变(reports_root: Path, tmp_path: Path):
    db = tmp_path / "state.sqlite3"
    proc = _cli(
        "confirm", "--batch", BATCH_ID, "--stay", "S2026-0001", "--item", "ZL0010",
        "--operator", "E1001", "--state-db", str(db), "--reports", str(reports_root),
    )
    assert proc.returncode == 1
    assert "MISSING_CREDENTIAL" in proc.stderr
    assert "状态库导入" in proc.stdout and "回执号：—" in proc.stdout
    conn = store.open_store(db)
    try:
        assert store.get_verdict(conn, BATCH_ID, "S2026-0001", "ZL0010")["state"] == "judged"
        receipts = store.list_receipts(conn, BATCH_ID)
        assert all(r["status"] == "failed" and not r["ticket_no"] for r in receipts)
    finally:
        conn.close()


def test_confirm命令_仅环境变量凭据经默认出站写回并幂等(reports_root: Path, tmp_path: Path):
    """真实默认出站路径：只配 CF_HIS_BASE_URL / CF_HIS_TOKEN，本机桩服务充当 HIS 接口。"""

    class Handler(BaseHTTPRequestHandler):
        calls: list[dict[str, Any]] = []

        def do_POST(self):  # noqa: N802
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            type(self).calls.append({
                "path": self.path,
                "headers": {k.lower(): v for k, v in self.headers.items()},
                "body": body,
            })
            response = json.dumps({"ticket_no": f"T-HTTP-{len(type(self).calls)}"}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(response)))
            self.end_headers()
            self.wfile.write(response)

        def log_message(self, *_args):  # 静默访问日志
            return

    Handler.calls = []
    server = HTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        env = _sub_env(
            CF_HIS_BASE_URL=f"http://127.0.0.1:{port}",
            CF_HIS_TOKEN="token-cli-test",
        )
        db = tmp_path / "state.sqlite3"
        args = [
            "confirm", "--batch", BATCH_ID, "--stay", "S2026-0001", "--item", "ZL0010",
            "--operator", "E1001", "--state-db", str(db), "--reports", str(reports_root),
            "--explanation", "收费处核减后确认",
        ]
        first = _cli(*args, env=env)
        assert first.returncode == 0, first.stderr
        assert "状态库导入" in first.stdout
        assert "judged → written_back" in first.stdout
        assert "回执号：T-HTTP-1" in first.stdout
        assert "出站调用：1 次" in first.stdout
        assert "已确认并写回" in first.stdout
        assert len(Handler.calls) == 1
        call = Handler.calls[0]
        assert call["path"] == "/api/v1/inpatient/fee-audit/tickets"
        assert call["headers"].get("authorization") == "Bearer token-cli-test"
        assert call["headers"].get("idempotency-key") == "S2026-0001+ZL0010+batch_20260315"
        assert call["body"]["stay_no"] == "S2026-0001" and call["body"]["item_code"] == "ZL0010"
        assert call["body"]["confirmed_by"] == "E1001" and call["body"]["audit_batch"] == BATCH_ID
        assert call["body"]["explanation"] == "收费处核减后确认"

        second = _cli(*args, env=env)
        assert second.returncode == 0, second.stderr
        assert "该笔此前已确认并写回" in second.stdout
        assert "回执号：T-HTTP-1" in second.stdout
        assert "出站调用：0 次" in second.stdout
        assert len(Handler.calls) == 1, "同一笔重复确认不得二次出站"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


# ---------------------------------------------------------------------------
# 7. 默认启动路径不指向 mock、不硬编码凭据
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "rel_path",
    ["fee_audit/cli.py", "fee_audit/doctor.py", "fee_audit/report/baseline.py", "fee_audit/config.py"],
)
def test_默认启动路径源码不含mock端点或硬编码地址(rel_path: str):
    text = Path(PROJECT_ROOT, rel_path).read_text(encoding="utf-8")
    for banned in ("localhost", "127.0.0.1", "0.0.0.0", "example.com", "http://", "https://"):
        assert banned not in text, f"{rel_path} 不应含硬编码地址片段 {banned!r}"


def test_默认配置不带任何凭据字面量():
    settings = config.load_settings({})
    for field_name in (
        "his_base_url", "his_token", "feishu_app_id", "feishu_app_secret", "feishu_bot_token",
        "wecom_corp_id", "wecom_secret", "wecom_agent_id", "wecom_webhook_url",
        "billing_drop_dir", "his_dsn",
    ):
        assert getattr(settings, field_name) is None, f"{field_name} 不应有默认值"
