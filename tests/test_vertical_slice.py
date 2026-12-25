"""任务 1 竖切回归测试。

覆盖：真实形态样例 → 带依据行的判定 → 批次结论文件；
      口径归一的关键边界（跨零点、转科双科室各计一天、缺列拒判）；
      步骤计划的三条硬校验；凭据字面量不得出现在代码里。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SAMPLE_BATCH = os.path.join(PROJECT_ROOT, "tests", "samples", "batch_20260315")
sys.path.insert(0, PROJECT_ROOT)

from fee_audit.adapters.file_drop import load_batch_from_dir  # noqa: E402
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.planner.planner import Step, build_plan  # noqa: E402
from fee_audit.planner.validate import PlanValidationError, validate_plan  # noqa: E402


@pytest.fixture(scope="module")
def catalog():
    return load_catalog()


@pytest.fixture(scope="module")
def batch_result(catalog):
    stays, report = load_batch_from_dir(SAMPLE_BATCH)
    verdicts = audit_batch([s.to_dict() for s in stays], catalog)
    return {f"{v['stay_no']}+{v['item_code']}": v for v in verdicts}, report


def test_真实形态样例可读且编码被正确识别(batch_result):
    _verdicts, report = batch_result
    assert report.encodings["settlement_list.csv"] == "gb18030"
    assert report.encodings["settlement_list_legacy.csv"] == "gb18030"
    assert report.encodings["daily_fee_detail.csv"].startswith("utf-8")
    assert report.stay_count == 5
    assert report.fee_item_count == 14


def test_脏行与重复行被识别而不是静默吞掉(batch_result):
    _verdicts, report = batch_result
    assert report.dirty_rows == 2  # 列数不足 + 住院号为空
    assert report.duplicate_rows == 1  # 同一笔床位费重复导出
    reasons = " ".join(row["reason"] for row in report.skipped_rows)
    assert "重复导出" in reasons
    assert "列数" in reasons


def test_第一条判定带依据行且差值可核对(batch_result):
    verdicts, _ = batch_result
    first = verdicts["S2026-0001+ZL0010"]
    assert first["verdict"] == "违规"
    assert first["rule_id"] == "R1"
    assert first["billed_days"] == 12
    assert first["billable_days"] == 9
    assert first["diff_days"] == 3
    assert first["row_ref"], "结论必须带依据行"
    assert any(ref.startswith("csv:daily_fee_detail!") for ref in first["row_ref"])
    assert any(ref.startswith("csv:settlement_list!") for ref in first["row_ref"])
    assert first["basis_ref"] and "§3.3" in first["basis_ref"]
    assert first["catalog_version"] == "2026-12-01"


def test_转科当日两科室各计一天不被判违规(batch_result):
    """合法负样本原型：朴素标量比较会误报，区间包含引擎必须放行。"""
    verdicts, _ = batch_result
    verdict = verdicts["S2026-0002+ZL0010"]
    assert verdict["verdict"] == "合规"
    assert verdict["diff_days"] == 0
    assert verdict["exempted_days"] == 1
    assert "转科当日" in (verdict["note"] or "")


def test_缺列的住院判不了而不是显示成合规(batch_result):
    verdicts, _ = batch_result
    verdict = verdicts["S2026-0005+ZL0010"]
    assert verdict["verdict"] == "不可判定"
    assert verdict["reject_reason"].startswith("来源部分缺失")
    assert verdict["diff_days"] is None


def test_费用日期越界判违规并标记一次性补传(batch_result):
    verdicts, _ = batch_result
    verdict = verdicts["S2026-0004+HX0030"]
    assert verdict["verdict"] == "违规"
    assert verdict["rule_id"] == "R2"
    assert "一次性补传" in verdict["flags"]


def test_一条命令可复现并落批次结论文件(tmp_path):
    out_dir = tmp_path / "reports"
    result = subprocess.run(
        [
            sys.executable, "-m", "fee_audit.cli", "run",
            "--batch", SAMPLE_BATCH, "--out", str(out_dir),
        ],
        cwd=PROJECT_ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "计费 12 天 / 按本院口径可计 9 天 / 差 3 天" in result.stdout

    conclusion_path = out_dir / "batch_20260315" / "conclusion.json"
    assert conclusion_path.exists()
    conclusion = json.loads(conclusion_path.read_text(encoding="utf-8"))
    assert len(conclusion) == 7, "结论键数必须等于判定条数"
    assert conclusion["S2026-0001+ZL0010"]["diff_days"] == 3
    assert (out_dir / "batch_20260315" / "run_manifest.json").exists()


def test_步骤计划三条硬校验():
    with pytest.raises(PlanValidationError):
        validate_plan(
            [Step(id=1, kind="quantitative", tool="不存在的执行器", input_type=[0], output_type="x")],
            ("load_batch", "audit_items"),
        )
    with pytest.raises(PlanValidationError):
        validate_plan(
            [Step(id=2, kind="qualitative", tool="audit_items", input_type=[3], output_type="final indicator")],
            ("load_batch", "audit_items"),
        )
    with pytest.raises(PlanValidationError):
        validate_plan(
            [Step(id=1, kind="qualitative", tool="audit_items", input_type=[], output_type="final indicator")],
            ("load_batch", "audit_items"),
        )


def test_默认计划可展开且判定步依赖上游(catalog):
    plan = build_plan(catalog)
    assert [step.id for step in plan] == [1, 2]
    assert plan[1].input_type == [1]
    assert plan[0].output_key == "step_1"
    assert plan[1].output_key == "step_2"


def test_代码中不含凭据字面量():
    """凭据一律从环境变量读：检索代码与配置里是否出现硬编码的凭据字面量。"""
    literal = re.compile(
        r"""(?i)\b(token|secret|password|passwd|api_key)\b\s*=\s*["'][^"']{4,}["']"""
    )
    banned = ("Bearer eyJ", "sk-")
    for dirpath, dirnames, filenames in os.walk(os.path.join(PROJECT_ROOT, "fee_audit")):
        dirnames[:] = [d for d in dirnames if d != "__pycache__"]
        for filename in filenames:
            if not filename.endswith(".py"):
                continue
            text = open(os.path.join(dirpath, filename), encoding="utf-8").read()
            hit = literal.search(text)
            assert hit is None, f"{filename} 疑似硬编码凭据：{hit.group(0) if hit else ''}"
            for needle in banned:
                assert needle not in text, f"{filename} 疑似出现凭据字面量：{needle}"
