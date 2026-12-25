"""任务 25：合成批次生成器（脚本化 / 可重跑 / 断网降级 / 脏数据形态）。"""

from __future__ import annotations

import builtins
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRESS_DIR = os.path.join(PROJECT_ROOT, "tests", "stress")
GOLD_DIR = os.path.join(PROJECT_ROOT, "tests", "gold")
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, STRESS_DIR)

import generate_batch as gen  # noqa: E402
from fee_audit.adapters.file_drop import load_batch_from_dir  # noqa: E402

SCRIPT = os.path.join(STRESS_DIR, "generate_batch.py")


def _dir_digest(path: str) -> dict[str, str]:
    out = {}
    for name in sorted(os.listdir(path)):
        full = os.path.join(path, name)
        if os.path.isfile(full):
            out[name] = hashlib.sha256(open(full, "rb").read()).hexdigest()
    return out


@pytest.fixture()
def tmp_stress():
    dirs: list[str] = []

    def make(tag: str) -> str:
        path = os.path.join(STRESS_DIR, f"_t25_{tag}_{uuid.uuid4().hex[:8]}")
        dirs.append(path)
        return path

    yield make
    for path in dirs:
        shutil.rmtree(path, ignore_errors=True)


def test_默认参数生成2000笔且一条命令可跑(tmp_stress):
    assert gen.DEFAULT_COUNT == 2000 and gen.DEFAULT_SEED == 20261215
    out = tmp_stress("default")
    proc = subprocess.run([sys.executable, SCRIPT, "--out", out], capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    assert "已生成 2000 笔" in proc.stdout
    manifest = json.loads(open(os.path.join(out, "batch_manifest.json"), encoding="utf-8").read())
    assert manifest["count"] == 2000 and manifest["note"] == "生成数据，不参与通过判定"
    assert open(os.path.join(out, "NOTE.txt"), encoding="utf-8").readline().strip() == "生成数据，不参与通过判定"
    stays, report = load_batch_from_dir(out)
    assert len(stays) == 2000
    assert report.fee_item_count > 2000
    assert report.dirty_rows > 0 and report.duplicate_rows > 0
    # 生成物只落 tests/stress/
    assert os.path.realpath(out).startswith(os.path.realpath(STRESS_DIR) + os.sep)


def test_同seed两次字节级一致_换seed不同(tmp_stress):
    a, b, c = tmp_stress("a"), tmp_stress("b"), tmp_stress("c")
    gen.generate_batch(300, 42, 0.1, out_dir=a)
    gen.generate_batch(300, 42, 0.1, out_dir=b)
    gen.generate_batch(300, 43, 0.1, out_dir=c)
    da, db, dc = _dir_digest(a), _dir_digest(b), _dir_digest(c)
    assert da == db
    assert set(da) == set(db)
    assert "daily_fee_detail.xlsx" in da  # openpyxl 可用时含 xlsx，且时间戳已规范化
    assert da != dc
    assert da["daily_fee_detail.csv"] != dc["daily_fee_detail.csv"]
    assert da["settlement_list.csv"] != dc["settlement_list.csv"]


def test_脏数据形态覆盖至少三类并写进清单(tmp_stress):
    out = tmp_stress("dirty")
    manifest = gen.generate_batch(200, 7, 0.1, out_dir=out)
    forms = manifest["dirty_forms"]
    covered = [k for k, v in forms.items() if v not in (0, "", None)]
    assert len(covered) >= 3
    assert forms["missing_transfer_columns"] > 0
    assert forms["overlong_field"] > 0
    assert forms["dirty_rows_fee"] > 0
    assert forms["duplicate_rows_fee"] > 0
    assert forms["duplicate_rows_settlement"] > 0
    assert forms["gb18030_rare_name"] == 200
    assert "multiheader" in str(forms["multiheader_merged_cells"])
    # GB18030 生僻字：结算清单按 GB18030 读回含生僻字姓名
    raw = open(os.path.join(out, "settlement_list.csv"), "rb").read()
    text = raw.decode("gb18030")
    assert any(name in text for name in ("王𠮷英", "李𪚥", "张㐂", "赵䶮"))
    # 多表头文件首行是「生成数据，不参与通过判定」
    multi = open(os.path.join(out, "daily_fee_detail_multiheader.csv"), encoding="utf-8-sig").read().splitlines()
    assert multi[0].startswith("生成数据，不参与通过判定")
    assert multi[2].startswith("住院号,项目编码")
    # 缺列文件表头不含转科两列
    no_transfer = open(os.path.join(out, "settlement_list_no_transfer.csv"), "rb").read().decode("gb18030").splitlines()[0]
    assert "转科科别代码" not in no_transfer and "转科时间" not in no_transfer
    # 超长字段确实存在（>300 字符）
    fee_lines = open(os.path.join(out, "daily_fee_detail.csv"), encoding="utf-8-sig").read()
    assert "床" * 300 in fee_lines
    # xlsx 有合并单元格
    from openpyxl import load_workbook
    wb = load_workbook(os.path.join(out, "daily_fee_detail.xlsx"))
    ws = wb.active
    assert len(ws.merged_cells.ranges) >= 4
    assert ws["A1"].value.startswith("生成数据，不参与通过判定")


def test_生成物不得写入gold或stress之外(tmp_stress):
    with pytest.raises(gen.GenerationError):
        gen.generate_batch(10, 1, 0.1, out_dir=GOLD_DIR)
    with pytest.raises(gen.GenerationError):
        gen.generate_batch(10, 1, 0.1, out_dir=os.path.join(GOLD_DIR, "sub"))
    before = _dir_digest(GOLD_DIR)
    outside = os.path.join(os.path.dirname(STRESS_DIR), "_outside_t25")
    with pytest.raises(gen.GenerationError):
        gen.generate_batch(10, 1, 0.1, out_dir=outside)
    assert not os.path.exists(outside)
    # 正常生成后 tests/gold/ 未被写入
    gen.generate_batch(20, 1, 0.1, out_dir=tmp_stress("iso"))
    assert _dir_digest(GOLD_DIR) == before


def test_离线无网络依赖且可选依赖缺失时降级不抛栈(tmp_stress):
    source = open(SCRIPT, encoding="utf-8").read()
    for token in ("import requests", "import urllib", "import socket", "http.client", "urlopen"):
        assert token not in source
    # 1) --no-optional 子进程：退出码 0，打印降级提示，不输出 xlsx
    out = tmp_stress("noopt")
    proc = subprocess.run([sys.executable, SCRIPT, "--count", "50", "--seed", "9", "--out", out, "--no-optional"],
                          capture_output=True, text=True, encoding="utf-8")
    assert proc.returncode == 0, proc.stderr
    assert "降级为内置最小生成器" in proc.stdout and "Traceback" not in proc.stderr
    assert not os.path.exists(os.path.join(out, "daily_fee_detail.xlsx"))
    assert os.path.exists(os.path.join(out, "daily_fee_detail.csv"))
    manifest = json.loads(open(os.path.join(out, "batch_manifest.json"), encoding="utf-8").read())
    assert manifest["optional_xlsx"] is False and "降级" in manifest["notice"]
    # 2) 模拟 openpyxl 导入失败（ImportError）→ 同降级路径
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "openpyxl":
            raise ImportError("模拟缺失 openpyxl")
        return real_import(name, *args, **kwargs)

    builtins.__import__ = fake_import
    try:
        blob, notice = gen._optional_xlsx([["SY1", "ZL0010", "床位费", "0103", "2026-03-01", "1", "天", ""]])
    finally:
        builtins.__import__ = real_import
    assert blob is None and "openpyxl 不可用" in notice and "降级" in notice


def test_生成批次可被文件投递适配器装载(tmp_stress):
    out = tmp_stress("load")
    gen.generate_batch(120, 11, 0.1, out_dir=out)
    stays, report = load_batch_from_dir(out)
    assert len(stays) == 120
    assert all(s.stay_no.startswith("SY") for s in stays)
    # 缺列住院：missing_columns 含转科两列 → 判定层将拒判
    missing = [s for s in stays if s.missing_columns]
    assert missing and all("转科科别代码" in s.missing_columns for s in missing)
    # 有效转科住院的 dept_path 两段
    assert any(len(s.dept_path) == 2 and len(s.transfers) == 1 for s in stays)
    assert report.duplicate_rows > 0 and report.dirty_rows > 0
