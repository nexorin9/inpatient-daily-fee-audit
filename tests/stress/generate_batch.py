"""合成批次生成器（脱敏、脚本化、可重跑、离线）。

用途：院内真实数据本轮不可得（spec.md §11），这里按固定 seed 生成规模与鲁棒性输入。
生成物只落 ``tests/stress/`` 下，**不参与通过判定**；``tests/gold/`` 的人工标注夹具与这里物理隔离。

一条命令出料::

    python tests/stress/generate_batch.py --count 2000 --seed 20261215 --dirty-ratio 0.1

生成物（目录默认 ``tests/stress/batch_synth_<count>_<seed>/``）：
  · settlement_list.csv               住院诊疗分区（GB18030，姓名含生僻字如 王𠮷英；含重复导出行、脏行）
  · settlement_list_no_transfer.csv   缺「转科科别代码 / 转科时间」两列（缺列形态 → 判定层拒判）
  · daily_fee_detail.csv              医疗收费分区（UTF-8-SIG；含脏行、重复行、超长项目名）
  · daily_fee_detail_multiheader.csv  多表头形态（标题行 + 说明行 + 表头；CSV 无法合并单元格，合并单元格另见 xlsx）
  · daily_fee_detail.xlsx             可选（openpyxl 可用时）：多表头 + 合并单元格；不可用时降级为内置最小生成器
  · NOTE.txt / batch_manifest.json    「生成数据，不参与通过判定」+ 规模与脏数据形态计数

可重跑：同 seed 连跑两次，落盘所有文件字节级一致；换 seed 产出不同批次。
断网：只用标准库 + 可选 openpyxl（仅写本地 xlsx，无任何网络调用）。
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import os
import random
import sys
import zipfile
from datetime import datetime, timedelta
from pathlib import Path

STRESS_DIR = Path(__file__).resolve().parent
GOLD_DIR = (STRESS_DIR.parent / "gold").resolve()
NOTE_TEXT = "生成数据，不参与通过判定"
DEFAULT_COUNT = 2000
DEFAULT_SEED = 20261215
DEFAULT_DIRTY_RATIO = 0.1

SETTLEMENT_HEADER = [
    "清单流水号", "住院号", "姓名", "性别", "出生日期", "入院时间", "转科时间", "出院时间",
    "入院科别代码", "入院科别名称", "转科科别代码", "转科科别名称", "出院科别代码",
    "实际住院天数", "主要诊断编码", "离院方式",
]
NO_TRANSFER_HEADER = [c for c in SETTLEMENT_HEADER if c not in ("转科科别代码", "转科科别名称", "转科时间")]
FEE_HEADER = ["住院号", "项目编码", "项目名称", "科室编码", "费用日期", "收费数量", "计价单位", "备注"]

#: 含 GB18030 生僻字的姓名（脱敏虚构，仅用于编码鲁棒性）
RARE_NAMES = ["王𠮷英", "李𪚥", "张㐂", "赵䶮", "钱?英", "孙喆", "周龑", "吴燚"]
DEPTS = [("0103", "心血管内科"), ("0105", "呼吸内科"), ("0201", "神经内科"),
         ("0301", "消化内科"), ("0401", "骨科")]
DAILY_ITEMS = [("ZL0010", "床位费", "天"), ("HL0040", "护理费", "天")]
OTHER_ITEMS = [("JC0020", "诊察费", "次"), ("HX0030", "血液透析", "次"), ("CL0010", "常规心电图检查", "次")]
DIAGNOSES = ["I21.0", "J18.9", "I63.9", "K29.0", "S72.0", "I50.9", "J44.0"]


class GenerationError(ValueError):
    """生成参数或输出位置不合法。"""


def _ensure_under_stress(out_dir: Path) -> Path:
    resolved = out_dir.resolve()
    root = STRESS_DIR.resolve()
    if resolved != root and root not in resolved.parents:
        raise GenerationError(f"生成物只允许落在 tests/stress/ 下：{resolved}")
    if resolved == GOLD_DIR or GOLD_DIR in resolved.parents:
        raise GenerationError("生成物不得写入 tests/gold/")
    return resolved


def _gb18030_safe(text: str) -> str:
    try:
        text.encode("gb18030")
        return text
    except UnicodeEncodeError:
        return "张"


def _dt_text(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%d %H:%M")


def _plan_stay(index: int, rng: random.Random, base: datetime) -> dict:
    """生成一条住院的业务计划（纯数据，不落盘）。"""
    roll = rng.random()
    stay_no = f"SY{index:05d}"
    in_at = base + timedelta(days=rng.randint(0, 120), hours=rng.randint(0, 10), minutes=rng.randint(0, 59))
    in_at = in_at.replace(second=0, microsecond=0)
    actual = rng.randint(6, 14)
    out_at = (in_at + timedelta(days=actual)).replace(hour=rng.randint(8, 11), minute=0)
    dept_code, dept_name = rng.choice(DEPTS)
    name = _gb18030_safe(rng.choice(RARE_NAMES))
    plan: dict = {
        "stay_no": stay_no, "name": name, "in_at": in_at, "out_at": out_at,
        "actual": actual, "dept": dept_code, "dept_name": dept_name,
        "transfer": None, "fee_rows": [], "no_transfer_file": False,
    }
    if roll < 0.58:  # 合规：单科室按日项目按口径计满
        plan["fee_rows"].append((stay_no, "ZL0010", "床位费", dept_code, in_at.date() + timedelta(days=1), actual - 1, "天", "按日计费"))
        plan["fee_rows"].append((stay_no, "HL0040", "护理费", dept_code, in_at.date() + timedelta(days=1), actual - 1, "天", "按日计费"))
        plan["fee_rows"].append((stay_no, "JC0020", "诊察费", dept_code, in_at.date(), 1, "次", ""))
    elif roll < 0.70:  # R1 超天数
        over = rng.randint(1, 4)
        plan["fee_rows"].append((stay_no, "ZL0010", "床位费", dept_code, in_at.date() + timedelta(days=1), actual - 1 + over, "天", "按日计费"))
    elif roll < 0.79:  # R2 费用日期越界（部分带一次性补传两行）
        extra = out_at.date() + timedelta(days=rng.randint(1, 5))
        if rng.random() < 0.5:
            plan["fee_rows"].append((stay_no, "HX0030", "血液透析", dept_code, extra, 1, "次", ""))
            plan["fee_rows"].append((stay_no, "HX0030", "血液透析", dept_code, extra + timedelta(days=1), 1, "次", ""))
        else:
            plan["fee_rows"].append((stay_no, "HX0030", "血液透析", dept_code, extra, 1, "次", ""))
    elif roll < 0.89:  # 合法转科：转科当日两科室各计一天（转出段 4 天含转科日，转入段 7 天）
        in_at = in_at.replace(hour=8, minute=0)
        out_at = (in_at + timedelta(days=10)).replace(hour=10, minute=0)
        actual = 10
        t_at = (in_at + timedelta(days=3)).replace(hour=9, minute=0)
        dept_b = rng.choice([d for d in DEPTS if d[0] != dept_code])
        plan.update({"in_at": in_at, "out_at": out_at, "actual": actual,
                     "transfer": (t_at, dept_b[0]), "dept_name": dept_name})
        plan["fee_rows"].append((stay_no, "ZL0010", "床位费", dept_code, t_at.date(), 4, "天", "转出段"))
        plan["fee_rows"].append((stay_no, "ZL0010", "床位费", dept_b[0], t_at.date() + timedelta(days=4), 7, "天", "转入段"))
    else:  # 缺列文件：缺转科科别/转科时间 → 口径字段不完整 → 拒判
        plan["no_transfer_file"] = True
        plan["fee_rows"].append((stay_no, "ZL0010", "床位费", dept_code, in_at.date() + timedelta(days=1), actual - 1, "天", "按日计费"))
    return plan


def _csv_bytes(header: list[str], rows: list[list[str]], encoding: str) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(header)
    for row in rows:
        writer.writerow(row)
    return buf.getvalue().encode(encoding)


def _settlement_row(plan: dict, seq: int, with_transfer: bool) -> list[str]:
    transfer_at, transfer_dept = ("", "")
    if with_transfer and plan["transfer"]:
        at, code = plan["transfer"]
        transfer_at, transfer_dept = _dt_text(at), code
    dept_code = plan["dept"]
    dept_name = plan["dept_name"]
    transfer_name = dict(DEPTS).get(transfer_dept, "")
    full = {
        "清单流水号": f"LS{seq:08d}", "住院号": plan["stay_no"], "姓名": plan["name"],
        "性别": "男" if seq % 2 else "女", "出生日期": f"19{50 + seq % 40}-0{1 + seq % 9}-1{seq % 9}",
        "入院时间": _dt_text(plan["in_at"]), "转科时间": transfer_at, "出院时间": _dt_text(plan["out_at"]),
        "入院科别代码": dept_code, "入院科别名称": dept_name,
        "转科科别代码": transfer_dept, "转科科别名称": transfer_name,
        "出院科别代码": transfer_dept or dept_code,
        "实际住院天数": str(plan["actual"]),
        "主要诊断编码": DIAGNOSES[seq % len(DIAGNOSES)], "离院方式": "1",
    }
    if with_transfer:
        return [full[c] for c in SETTLEMENT_HEADER]
    return [full[c] for c in NO_TRANSFER_HEADER]


def _deterministic_xlsx(rows: list[list[str]]) -> bytes:
    """用 openpyxl 写多表头 + 合并单元格的 xlsx，并规范化 zip 时间戳使字节可复现。"""
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "医疗收费明细"
    ws["A1"] = NOTE_TEXT
    ws.merge_cells("A1:H1")
    ws["A2"] = "××医院住院医疗收费明细导出（多表头 + 合并单元格）"
    ws.merge_cells("A2:H2")
    ws["A3"] = "基本信息"
    ws.merge_cells("A3:D3")
    ws["E3"] = "收费信息"
    ws.merge_cells("E3:H3")
    for c, name in enumerate(FEE_HEADER, start=1):
        ws.cell(row=4, column=c, value=name)
    for r, row in enumerate(rows, start=5):
        for c, value in enumerate(row[:8], start=1):
            ws.cell(row=r, column=c, value=value)

    raw = io.BytesIO()
    wb.save(raw)
    raw.seek(0)
    out = io.BytesIO()
    fixed_ts = (2026, 1, 1, 0, 0, 0)
    with zipfile.ZipFile(raw) as zin, zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for info in sorted(zin.infolist(), key=lambda i: i.filename):
            data = zin.read(info.filename)
            if info.filename == "docProps/core.xml":
                text = data.decode("utf-8")
                import re
                text = re.sub(r"<dcterms:created[^>]*>[^<]*</dcterms:created>",
                              '<dcterms:created xsi:type="dcterms:W3CDTF">2026-01-01T00:00:00Z</dcterms:created>', text)
                text = re.sub(r"<dcterms:modified[^>]*>[^<]*</dcterms:modified>",
                              '<dcterms:modified xsi:type="dcterms:W3CDTF">2026-01-01T00:00:00Z</dcterms:modified>', text)
                data = text.encode("utf-8")
            zi = zipfile.ZipInfo(info.filename, date_time=fixed_ts)
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = info.external_attr
            zout.writestr(zi, data)
    return out.getvalue()


def _optional_xlsx(rows: list[list[str]]) -> tuple[bytes | None, str]:
    """尝试用 openpyxl 生成 xlsx；不可用时返回 (None, 提示) 由内置最小生成器（纯 CSV）接手。"""
    try:
        import openpyxl  # noqa: F401
    except Exception as exc:  # 缺可选依赖 → 降级，不抛栈退出
        return None, f"提示：可选依赖 openpyxl 不可用（{type(exc).__name__}），降级为内置最小生成器（仅 CSV）"
    return _deterministic_xlsx(rows), ""


def _feasible_out_dir(count: int, seed: int) -> Path:
    return STRESS_DIR / f"batch_synth_{count}_{seed}"


def generate_batch(
    count: int = DEFAULT_COUNT,
    seed: int = DEFAULT_SEED,
    dirty_ratio: float = DEFAULT_DIRTY_RATIO,
    out_dir: str | Path | None = None,
    *,
    use_optional: bool = True,
) -> dict:
    """生成合成批次，返回 manifest（同时落盘 batch_manifest.json）。"""
    if count < 1:
        raise GenerationError("count 必须 ≥ 1")
    if not (0.0 <= dirty_ratio <= 0.5):
        raise GenerationError("dirty-ratio 必须在 [0, 0.5] 内")
    target = _ensure_under_stress(Path(out_dir) if out_dir else _feasible_out_dir(count, seed))
    target.mkdir(parents=True, exist_ok=True)

    rng = random.Random(seed)
    base = datetime(2026, 1, 5, 8, 0)
    plans = [_plan_stay(i, rng, base) for i in range(1, count + 1)]

    settlement_rows: list[list[str]] = []
    no_transfer_rows: list[list[str]] = []
    fee_rows: list[list[str]] = []
    overlong_targets: list[int] = []
    for seq, plan in enumerate(plans, start=1):
        if plan["no_transfer_file"]:
            no_transfer_rows.append(_settlement_row(plan, seq, with_transfer=False))
        else:
            settlement_rows.append(_settlement_row(plan, seq, with_transfer=True))
        for fr in plan["fee_rows"]:
            fee_rows.append([
                fr[0], fr[1], fr[2], fr[3], fr[4].isoformat(), str(fr[5]), fr[6], fr[7],
            ])

    # ---- 脏数据形态（按 dirty_ratio 注入，全部确定性可复现） ----
    n_dirty = max(1, round(count * dirty_ratio))
    n_dup = max(1, round(count * dirty_ratio / 2))
    n_overlong = max(1, round(count * dirty_ratio / 4))

    # 1) 超长字段：把前 n_overlong 条费用行的项目名称加长到 300+ 字符
    for idx in range(min(n_overlong, len(fee_rows))):
        fee_rows[idx][2] = fee_rows[idx][2] + "（超长字段）" + "床" * 300
        overlong_targets.append(idx)

    # 2) 脏行：列数不一致 / 日期非法 / 空住院号（费用明细），坏时间（结算清单）
    dirty_in_fee: list[list[str]] = []
    for k in range(n_dirty):
        kind = k % 3
        if kind == 0:
            dirty_in_fee.append(["SY00001", "ZL0010", "床位费", "0103"])  # 列数 4 ≠ 8
        elif kind == 1:
            dirty_in_fee.append(["SY00002", "ZL0010", "床位费", "0103", "2026-13-45", "1", "天", "坏日期"])
        else:
            dirty_in_fee.append(["", "ZL0010", "床位费", "0103", "2026-03-01", "1", "天", "空住院号"])
    dirty_settlement = [["LS99999999", "SY99901", "脏行", "男", "1970-01-01", "坏时间", "", "2026-03-05 09:00",
                         "0103", "心血管内科", "", "", "0103", "x", "I21.0", "1"]]

    # 3) 重复行：费用行重复导出 + 结算清单重复导出
    dup_fee = [list(row) for row in fee_rows[:n_dup]]
    dup_settlement = [list(row) for row in settlement_rows[: max(1, n_dup // 10)]]

    fee_all = fee_rows + dup_fee + dirty_in_fee
    settlement_all = settlement_rows + dup_settlement + dirty_settlement
    rng.shuffle(fee_all)
    rng.shuffle(settlement_all)

    # ---- 落盘（固定顺序、固定编码、固定换行） ----
    (target / "settlement_list.csv").write_bytes(
        _csv_bytes(SETTLEMENT_HEADER, settlement_all, "gb18030"))
    (target / "settlement_list_no_transfer.csv").write_bytes(
        _csv_bytes(NO_TRANSFER_HEADER, no_transfer_rows, "gb18030"))
    (target / "daily_fee_detail.csv").write_bytes(
        _csv_bytes(FEE_HEADER, fee_all, "utf-8-sig"))

    sample_rows = fee_rows[: min(20, len(fee_rows))]
    multi = io.StringIO(newline="")
    writer = csv.writer(multi, lineterminator="\n")
    writer.writerow([NOTE_TEXT, "", "", "", "", "", "", ""])
    writer.writerow(["××医院住院医疗收费明细导出（多表头；合并单元格见 xlsx）", "", "", "", "", "", "", ""])
    writer.writerow(FEE_HEADER)
    for row in sample_rows:
        writer.writerow(row)
    (target / "daily_fee_detail_multiheader.csv").write_bytes(multi.getvalue().encode("utf-8-sig"))

    notice = ""
    xlsx_path = target / "daily_fee_detail.xlsx"
    if use_optional:
        blob, notice = _optional_xlsx([list(r) for r in sample_rows])
    else:
        blob, notice = None, "提示：已禁用可选依赖，降级为内置最小生成器（仅 CSV）"
    if blob is not None:
        xlsx_path.write_bytes(blob)
    elif xlsx_path.exists():
        xlsx_path.unlink()

    (target / "NOTE.txt").write_text(f"{NOTE_TEXT}\nseed={seed} count={count} dirty_ratio={dirty_ratio}\n", encoding="utf-8")

    manifest = {
        "note": NOTE_TEXT,
        "count": count,
        "seed": seed,
        "dirty_ratio": dirty_ratio,
        "stay_rows": {"settlement_list.csv": len(settlement_all),
                      "settlement_list_no_transfer.csv": len(no_transfer_rows)},
        "fee_rows": len(fee_all),
        "dirty_forms": {
            "gb18030_rare_name": sum(1 for p in plans if p["name"] in RARE_NAMES),
            "missing_transfer_columns": len(no_transfer_rows),
            "multiheader_merged_cells": "daily_fee_detail_multiheader.csv" + (" + daily_fee_detail.xlsx" if blob else "（xlsx 降级省略）"),
            "overlong_field": len(overlong_targets),
            "dirty_rows_fee": len(dirty_in_fee),
            "dirty_rows_settlement": len(dirty_settlement),
            "duplicate_rows_fee": len(dup_fee),
            "duplicate_rows_settlement": len(dup_settlement),
        },
        "files": sorted(p.name for p in target.iterdir() if p.is_file()),
        "optional_xlsx": blob is not None,
        "notice": notice,
    }
    (target / "batch_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if notice:
        print(notice)
    return manifest


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="合成批次生成器（脱敏；生成物只落 tests/stress/）")
    parser.add_argument("--count", type=int, default=DEFAULT_COUNT, help="住院笔数（默认 2000）")
    parser.add_argument("--seed", type=int, default=DEFAULT_SEED, help="随机种子（默认 20261215）")
    parser.add_argument("--dirty-ratio", type=float, default=DEFAULT_DIRTY_RATIO, help="脏行/重复行比例")
    parser.add_argument("--out", default=None, help="输出目录（必须在 tests/stress/ 下）")
    parser.add_argument("--no-optional", action="store_true", help="禁用可选依赖（演练降级路径）")
    args = parser.parse_args(argv)
    try:
        manifest = generate_batch(args.count, args.seed, args.dirty_ratio, args.out,
                                  use_optional=not args.no_optional)
    except GenerationError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 2
    print(f"已生成 {manifest['count']} 笔（seed={manifest['seed']}）→ {_feasible_out_dir(args.count, args.seed) if not args.out else args.out}")
    print(f"脏数据形态计数：{json.dumps(manifest['dirty_forms'], ensure_ascii=False)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
