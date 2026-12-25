"""任务 38：结构化日志 + 错误码表 + 每批运行摘要。"""

from __future__ import annotations

import json
import os
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROUND_ROOT = os.path.dirname(PROJECT_ROOT)
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.report.batch_runner import run_batch  # noqa: E402
from fee_audit.report.error_codes import (  # noqa: E402
    ERROR_CODES,
    REQUIRED_ERROR_CODES,
    canonical_code,
    describe_error,
    error_code_table,
    error_code_table_markdown,
    lookup_error_code,
)
from fee_audit.report.logging import (  # noqa: E402
    PROJECT_ROOT as LOG_PROJECT_ROOT,
    ROUND_ROOT as LOG_ROUND_ROOT,
    SensitiveLogError,
    StructuredLogger,
    mask_stay_no,
    resolve_log_path,
)
from fee_audit.report.summary import (  # noqa: E402
    log_run_summary,
    summarize_batch_dir,
    summarize_conclusion,
)

SAMPLE_BATCH = os.path.join(PROJECT_ROOT, "tests", "samples", "batch_20260315")
SAMPLE_REPORTS = os.path.join(PROJECT_ROOT, "reports", "batch_20260315")


def test_结构化日志固定字段齐全且住院号按规则脱敏():
    assert str(LOG_PROJECT_ROOT) == str(PROJECT_ROOT)
    assert str(LOG_ROUND_ROOT) == str(ROUND_ROOT)
    path = resolve_log_path("task38-structured.log")
    assert path.parent == (LOG_ROUND_ROOT / "logs").resolve()
    assert not str(path).startswith(str(PROJECT_ROOT) + os.sep)
    if path.exists():
        path.unlink()

    assert mask_stay_no("S2026-0001") == "S2***01"
    assert mask_stay_no("AB") == "**"
    assert mask_stay_no("ABC") == "A***"
    assert mask_stay_no("") == ""

    with StructuredLogger(path) as logger:
        record = logger.log(
            "verdict_judged", batch_id="batch_20260315", stay_no="S2026-0001",
            item_code="ZL0010", rule_id="R1", stage="judge", elapsed_ms=12.5,
            verdict="违规",
        )
        with logger.stage("writeback", batch_id="batch_20260315", stay_no="S2026-0002",
                          item_code="HL0040") as timer:
            assert timer is not None
        summary_record = logger.log(
            "error", batch_id="batch_20260315", stage="adapter",
            error_code="FIELD_MAPPING_MISMATCH", elapsed_ms=3,
        )

    assert record["stay_no"] == "S2***01"
    assert set(("ts", "level", "event", "batch_id", "stay_no", "item_code",
                "rule_id", "stage", "elapsed_ms")) <= set(record)
    assert record["batch_id"] == "batch_20260315" and record["item_code"] == "ZL0010"
    assert record["rule_id"] == "R1" and record["stage"] == "judge" and record["elapsed_ms"] == 12.5
    assert record["verdict"] == "违规"
    stage_rec = [r for r in logger.records if r["event"] == "stage"][0]
    assert stage_rec["stage"] == "writeback" and stage_rec["stay_no"] == "S2***02"
    assert isinstance(stage_rec["elapsed_ms"], (int, float)) and stage_rec["elapsed_ms"] >= 0
    assert summary_record["error_code"] == "FIELD_MAPPING_MISMATCH"

    lines = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(lines) == 3 and lines[0] == record
    text = path.read_text(encoding="utf-8")
    assert "S2026-0001" not in text and "S2026-0002" not in text
    assert "S2***01" in text and "S2***02" in text

    # 患者可识别字段禁止写入日志（不悄悄落盘）
    logger2 = StructuredLogger()
    with pytest.raises(SensitiveLogError):
        logger2.log("verdict_judged", batch_id="b", patient_name="张三")
    with pytest.raises(SensitiveLogError):
        logger2.log("verdict_judged", batch_id="b", stay_no="S1", raw_stay_no="S2026-0001")
    assert logger2.records == []

    # 日志不得写进项目子目录
    with pytest.raises(ValueError):
        resolve_log_path("bad.log", log_dir=os.path.join(PROJECT_ROOT, "logs"))


def test_错误码表齐全且每码含含义触发条件与可采取动作():
    for code in REQUIRED_ERROR_CODES:
        assert code in ERROR_CODES
    assert set(ERROR_CODES) >= {
        "FIELD_MAPPING_MISMATCH", "PARTIAL_SOURCE", "MODEL_OUTPUT_INVALID",
        "CALIBER_MISSING", "ENTITY_AMBIGUOUS", "WRITEBACK_REJECTED",
        "WRITEBACK_SERVER_ERROR", "WRITEBACK_TIMEOUT", "INVALID_PAYLOAD",
        "ILLEGAL_TRANSITION", "UNDETERMINED_NOT_CONFIRMABLE",
    }
    for spec in ERROR_CODES.values():
        assert spec.code in ERROR_CODES
        assert spec.meaning.strip() and spec.trigger.strip() and spec.action.strip() and spec.stage.strip()

    assert canonical_code("partial_source") == "PARTIAL_SOURCE"
    spec = lookup_error_code("partial_source")
    assert spec is not None and spec.code == "PARTIAL_SOURCE"
    described = describe_error("partial_source")
    assert described["known"] is True and described["code"] == "PARTIAL_SOURCE"
    assert "部分来源缺失" in described["meaning"]
    assert "补齐" in described["action"]
    wb = describe_error("WRITEBACK_REJECTED")
    assert wb["known"] and wb["stage"] == "writeback" and "4xx" in wb["trigger"]
    unknown = describe_error("CHECKSUM_MISMATCH_X")
    assert unknown["known"] is False and unknown["code"] == "CHECKSUM_MISMATCH_X"
    assert "反馈" in unknown["action"]
    assert lookup_error_code("NOT_REGISTERED") is None

    table = error_code_table()
    assert len(table) == len(ERROR_CODES)
    assert [row["code"] for row in table] == sorted(ERROR_CODES)
    markdown = error_code_table_markdown()
    assert "| 错误码 | 含义 | 触发条件 | 可采取的动作 | 环节 |" in markdown
    assert "FIELD_MAPPING_MISMATCH" in markdown and "WRITEBACK_REJECTED" in markdown


def test_运行摘要给出笔数判定分布拒判分布写回数与耗时(tmp_path):
    conclusion = json.loads(open(os.path.join(SAMPLE_REPORTS, "conclusion.json"), encoding="utf-8").read())
    summary = summarize_conclusion(
        conclusion, batch_id="batch_20260315", elapsed_sec=1.2345,
        writeback_count=2, tickets_created=2,
    )
    expected_stays = len({v["stay_no"] for v in conclusion.values()})
    assert summary["batch_id"] == "batch_20260315"
    assert summary["stay_count"] == expected_stays
    assert summary["verdict_count"] == len(conclusion) == 7
    assert summary["verdict_distribution"] == {"违规": 3, "合规": 3, "不可判定": 1}
    assert sum(summary["verdict_distribution"].values()) == summary["verdict_count"]
    assert summary["reject_reason_distribution"] == {"来源部分缺失": 1}
    assert summary["writeback_count"] == 2 and summary["tickets_created"] == 2
    assert summary["elapsed_sec"] == 1.2345 and summary["elapsed_ms"] == pytest.approx(1234.5)

    from_dir = summarize_batch_dir(SAMPLE_REPORTS)
    assert from_dir["batch_id"] == "batch_20260315" and from_dir["verdict_count"] == 7
    assert from_dir["verdict_distribution"] == {"违规": 3, "合规": 3, "不可判定": 1}
    assert set(from_dir) >= {"stay_count", "verdict_count", "verdict_distribution",
                             "reject_reason_distribution", "writeback_count", "elapsed_sec"}

    logger = StructuredLogger()
    logged = log_run_summary(summary, logger)
    assert logged is not None and logged["event"] == "run_summary"
    assert logged["summary"]["writeback_count"] == 2
    assert log_run_summary(summary, None) is None


def test_run_batch运行日志字段齐全脱敏且含运行摘要(tmp_path):
    path = resolve_log_path("task38-run-batch.log")
    if path.exists():
        path.unlink()
    logger = StructuredLogger(path)
    result = run_batch(SAMPLE_BATCH, tmp_path / "reports", load_catalog(), logger=logger)
    assert result.verdict_count == 7 and result.writeback_count == 0
    # 同批重投记 duplicate_delivery，不产生第二份摘要
    result2 = run_batch(SAMPLE_BATCH, tmp_path / "reports", load_catalog(), logger=logger)
    assert result2.duplicate_delivery is True
    logger.close()

    records = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    events = [r["event"] for r in records]
    assert "batch_started" in events and "run_summary" in events
    assert "batch_completed" in events and "duplicate_delivery" in events
    judged = [r for r in records if r["event"] == "verdict_judged"]
    assert len(judged) == 7
    for rec in judged:
        assert rec["batch_id"] == "batch_20260315"
        assert rec["stay_no"].count("***") == 1  # 脱敏形态
        assert rec["item_code"] and rec["stage"] == "judge"
        assert "elapsed_ms" in rec and rec["elapsed_ms"] >= 0
        assert "patient_name" not in rec and "name" not in rec
    summarized = [r for r in records if r["event"] == "run_summary"][0]
    assert summarized["batch_id"] == "batch_20260315" and summarized["stage"] == "report"
    inner = summarized["summary"]
    assert inner["verdict_count"] == 7
    assert inner["verdict_distribution"] == {"违规": 3, "合规": 3, "不可判定": 1}
    assert inner["reject_reason_distribution"] == {"来源部分缺失": 1}
    assert inner["writeback_count"] == 0 and inner["tickets_created"] == 0
    assert inner["elapsed_sec"] >= 0 and inner["stay_count"] == 5

    text = path.read_text(encoding="utf-8")
    for raw in ("S2026-0001", "S2026-0002", "S2026-0003", "S2026-0004", "S2026-0005"):
        assert raw not in text
    assert "S2***01" in text
