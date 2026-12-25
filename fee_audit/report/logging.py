"""结构化日志：固定字段（批次号 / 住院号（脱敏）/ 项目编码 / 规则 ID / 阶段 / 耗时 / 错误码）。

纪律：
  · 一行一条 JSON（UTF-8，不转义中文），便于信息科按 batch_id / error_code 过滤；
  · 住院号按脱敏规则输出（``mask_stay_no``），日志中不得出现患者可识别明细；
  · 构建与运行日志写 round 根 ``logs/``（默认 ``logs/task38-structured.log``），
    不写进项目子目录（``resolve_log_path`` 拒绝指向项目目录内部的路径）。
"""

from __future__ import annotations

import json
import os
import time
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[2]
ROUND_ROOT = PROJECT_ROOT.parent
DEFAULT_LOG_DIR = ROUND_ROOT / "logs"

#: 禁止写入日志的患者可识别字段（传入即报错，避免悄悄落盘）
SENSITIVE_FIELDS = frozenset({
    "patient_name", "name", "id_card", "id_number", "phone", "mobile", "address",
    "raw_stay_no", "medical_record_no", "outpatient_no",
})

STANDARD_FIELDS = (
    "ts", "level", "event", "batch_id", "stay_no", "item_code", "rule_id",
    "stage", "elapsed_ms", "error_code",
)


class SensitiveLogError(ValueError):
    """试图向结构化日志写入患者可识别明细。"""


def mask_stay_no(stay_no: Any) -> str:
    """住院号脱敏：保留前 2 后 2，中间固定 ***；过短全遮。"""
    text = "" if stay_no is None else str(stay_no)
    if not text:
        return ""
    if len(text) <= 2:
        return "*" * len(text)
    if len(text) <= 4:
        return text[0] + "***"
    return f"{text[:2]}***{text[-2:]}"


def resolve_log_path(name: str, *, log_dir: str | os.PathLike[str] | None = None) -> Path:
    """解析日志文件路径：默认 round 根 ``logs/``，并拒绝落到项目子目录内。"""
    filename = str(name).strip()
    if not filename:
        raise ValueError("日志文件名不能为空")
    base = Path(log_dir) if log_dir is not None else DEFAULT_LOG_DIR
    target = (base / filename).resolve()
    project_resolved = PROJECT_ROOT.resolve()
    try:
        target.relative_to(project_resolved)
    except ValueError:
        pass
    else:
        raise ValueError(f"日志不得写进项目子目录：{target}（应写 round 根 logs/）")
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


class StructuredLogger:
    """结构化日志器：内存保留全部记录 + 可选追加写文件（每行一条 JSON）。"""

    def __init__(self, path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self.records: list[dict[str, Any]] = []
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._fp = open(self.path, "a", encoding="utf-8")
        else:
            self._fp = None

    def log(
        self,
        event: str,
        *,
        level: str = "info",
        batch_id: str | None = None,
        stay_no: Any = None,
        item_code: str | None = None,
        rule_id: str | None = None,
        stage: str | None = None,
        elapsed_ms: int | float | None = None,
        error_code: str | None = None,
        **fields: Any,
    ) -> dict[str, Any]:
        if not isinstance(event, str) or not event.strip():
            raise ValueError("日志事件名不能为空")
        banned = SENSITIVE_FIELDS.intersection(fields)
        if banned:
            raise SensitiveLogError(f"结构化日志禁止写入患者可识别字段：{sorted(banned)}")
        record: dict[str, Any] = {
            "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "level": level,
            "event": event,
        }
        if batch_id is not None:
            record["batch_id"] = batch_id
        if stay_no is not None:
            record["stay_no"] = mask_stay_no(stay_no)
        if item_code is not None:
            record["item_code"] = item_code
        if rule_id is not None:
            record["rule_id"] = rule_id
        if stage is not None:
            record["stage"] = stage
        if elapsed_ms is not None:
            record["elapsed_ms"] = round(float(elapsed_ms), 3)
        if error_code is not None:
            record["error_code"] = error_code
        for key, value in fields.items():
            if key in SENSITIVE_FIELDS:
                raise SensitiveLogError(f"结构化日志禁止写入患者可识别字段：{key}")
            record[key] = value
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        self.records.append(record)
        if self._fp is not None:
            self._fp.write(line + "\n")
            self._fp.flush()
        return record

    def stage(self, name: str, **kwargs: Any) -> "StageTimer":
        """阶段计时上下文：退出时自动写一条带 elapsed_ms 的 ``stage`` 日志。"""
        return StageTimer(self, name, **kwargs)

    def events(self, event: str | None = None) -> list[dict[str, Any]]:
        if event is None:
            return list(self.records)
        return [r for r in self.records if r.get("event") == event]

    def close(self) -> None:
        if self._fp is not None:
            self._fp.close()
            self._fp = None

    def __enter__(self) -> "StructuredLogger":
        return self

    def __exit__(self, *exc_info: Any) -> None:
        self.close()


class StageTimer(AbstractContextManager):
    """用 ``with logger.stage("judge", batch_id=..., stay_no=...)`` 计阶段耗时。"""

    def __init__(self, logger: StructuredLogger, name: str, **kwargs: Any) -> None:
        self.logger = logger
        self.name = name
        self.kwargs = dict(kwargs)
        self.started = 0.0
        self.record: dict[str, Any] | None = None

    def __enter__(self) -> "StageTimer":
        self.started = time.perf_counter()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        elapsed_ms = (time.perf_counter() - self.started) * 1000.0
        fields = dict(self.kwargs)
        fields.setdefault("stage", self.name)
        if exc is not None:
            fields.setdefault("level", "error")
            fields.setdefault("error_code", type(exc).__name__)
            fields.setdefault("error", str(exc))
        self.record = self.logger.log("stage", elapsed_ms=elapsed_ms, **fields)
