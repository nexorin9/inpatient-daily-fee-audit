"""任务 29：文件投递适配器（xlsx 多表头/合并单元格/GB18030/超长/脏行/缺列/重复投递幂等）。"""

from __future__ import annotations

import os
import shutil
import sys

from openpyxl import Workbook

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT_ROOT)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from adapter_fixtures import canonical_stays, write_sample_csv_batch  # noqa: E402
from fee_audit.adapters.file_drop import load_batch_from_dir  # noqa: E402

SETTLEMENT_HEADER = ["清单流水号", "住院号", "姓名", "性别", "出生日期", "入院时间", "转科时间", "出院时间",
                     "入院科别代码", "入院科别名称", "转科科别代码", "转科科别名称", "出院科别代码",
                     "实际住院天数", "主要诊断编码", "离院方式"]
FEE_HEADER = ["住院号", "项目编码", "项目名称", "科室编码", "费用日期", "收费数量", "计价单位", "备注"]
from fee_audit.catalog.schema import load_catalog  # noqa: E402
from fee_audit.engine.audit import audit_batch  # noqa: E402
from fee_audit.engine.rowref import parse_row_ref  # noqa: E402

XLSX_SETTLEMENT_HEADER = ["清单流水号", "住院号", "姓名", "入院时间", "转科时间", "出院时间",
                           "入院科别代码", "转科科别代码", "实际住院天数", "主要诊断编码"]


def _write_xlsx(path: str, header: list[str], rows: list[list], *, title: str = "生成数据，不参与通过判定") -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "结算清单" if "入院时间" in header else "费用明细"
    ws["A1"] = title
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=len(header))
    ws["A2"] = "院区导出（多表头 + 合并单元格）"
    ws.merge_cells(start_row=2, start_column=1, end_row=2, end_column=len(header))
    half = len(header) // 2
    ws.cell(row=3, column=1, value="基本信息")
    ws.merge_cells(start_row=3, start_column=1, end_row=3, end_column=half)
    ws.cell(row=3, column=half + 1, value="收费信息")
    ws.merge_cells(start_row=3, start_column=half + 1, end_row=3, end_column=len(header))
    for c, name in enumerate(header, start=1):
        ws.cell(row=4, column=c, value=name)
    for r, row in enumerate(rows, start=5):
        for c, value in enumerate(row, start=1):
            ws.cell(row=r, column=c, value=value)
    wb.save(path)


def _xlsx_drop_dir(tmp_path):
    drop = tmp_path / "drop_xlsx"
    drop.mkdir()
    _write_xlsx(str(drop / "settlement_list.xlsx"), XLSX_SETTLEMENT_HEADER, [
        ["LS0001", "XS001", "王𠮷英", "2026-03-01 08:00:00", "", "2026-03-06 09:00:00", "0103", "", 5, "I21.0"],
        ["LS0002", "XS002", "李𪚥", "2026-03-02 08:00:00", "2026-03-05 09:00:00", "2026-03-11 10:00:00", "0103", "0105", 9, "J18.9"],
    ])
    _write_xlsx(str(drop / "daily_fee_detail.xlsx"), FEE_HEADER, [
        ["XS001", "ZL0010", "床位费（超长字段）" + "床" * 300, "0103", "2026-03-02", 8, "天", ""],
        ["XS002", "ZL0010", "床位费", "0103", "2026-03-05", 4, "天", ""],
        ["XS002", "ZL0010", "床位费", "0105", "2026-03-09", 7, "天", ""],
    ])
    return str(drop)


def test_xlsx多表头与合并单元格可读且锚点为xlsx单元格(tmp_path):
    stays, report = load_batch_from_dir(_xlsx_drop_dir(tmp_path))
    assert [s.stay_no for s in stays] == ["XS001", "XS002"]
    assert report.encodings["settlement_list.xlsx"] == "xlsx"
    assert {s.stay_no: s.stay_row_ref for s in stays} == {
        "XS001": "xlsx:结算清单!I5", "XS002": "xlsx:结算清单!I6"}
    for stay in stays:
        parse_row_ref(stay.stay_row_ref)
    assert stays[1].dept_path == ["0103", "0105"] and stays[1].transfers[0].dept_to == "0105"
    xs001 = stays[0]
    assert [i.billed_qty for i in xs001.fee_items] == [8]
    assert xs001.fee_items[0].row_ref == "xlsx:费用明细!F5"
    assert len(xs001.fee_items[0].item_name) >= 300  # 超长字段完整保留
    assert xs002_fee_qty(stays) == 11


def xs002_fee_qty(stays):
    return sum(i.billed_qty for i in stays[1].fee_items)


def test_GB18030生僻字与UTF8_SIG均可嗅探读取(tmp_path):
    stays = canonical_stays()
    batch = write_sample_csv_batch(stays, str(tmp_path / "csv_drop"))
    # 把姓名换成生僻字后按 GB18030 写回
    raw = open(os.path.join(batch, "settlement_list.csv"), "rb").read().decode("gb18030")
    raw = raw.replace("测试1", "王𠮷英").replace("测试2", "李𪚥")
    open(os.path.join(batch, "settlement_list.csv"), "wb").write(raw.encode("gb18030"))
    loaded, report = load_batch_from_dir(batch)
    assert [s.stay_no for s in loaded] == ["S2026-9001", "S2026-9002"]
    assert report.encodings["settlement_list.csv"] == "gb18030"
    assert report.encodings["daily_fee_detail.csv"] == "utf-8-sig"
    assert report.stay_count == 2 and report.fee_item_count == 7


def test_空值与脏行被跳过并计数(tmp_path):
    drop = tmp_path / "dirty"
    drop.mkdir()
    header = ",".join(FEE_HEADER)
    lines = [
        header,
        "D001,ZL0010,床位费,0103,2026-03-02,8,天,",
        ",,,,",  # 空行不算脏行
        "D001,ZL0010,床位费,0103",  # 列数不一致
        "D001,ZL0010,床位费,0103,2026-13-45,1,天,坏日期",
        ",ZL0010,床位费,0103,2026-03-02,1,天,空住院号",
    ]
    open(drop / "daily_fee_detail.csv", "w", encoding="utf-8-sig").write("\n".join(lines) + "\n")
    # 结算清单：缺列（无转科两列）→ 该住院标为不可判定且写明缺列
    s_header = [c for c in SETTLEMENT_HEADER if c not in ("转科科别代码", "转科科别名称", "转科时间")]
    s_row = {
        "清单流水号": "LS1", "住院号": "D001", "姓名": "张三", "性别": "男", "出生日期": "1970-01-01",
        "入院时间": "2026-03-01 08:00", "出院时间": "2026-03-08 09:00", "入院科别代码": "0103",
        "入院科别名称": "心血管内科", "出院科别代码": "0103", "实际住院天数": "7",
        "主要诊断编码": "I21.0", "离院方式": "1",
    }
    import csv as _csv
    with open(drop / "settlement_list.csv", "w", encoding="utf-8-sig", newline="") as f:
        w = _csv.writer(f)
        w.writerow(s_header)
        w.writerow([s_row[c] for c in s_header])
    stays, report = load_batch_from_dir(str(drop))
    assert len(stays) == 1
    assert report.dirty_rows == 3  # 列数不一致 + 坏日期 + 空住院号；空行不计
    reasons = "；".join(r["reason"] for r in report.skipped_rows)
    assert "列数" in reasons and "费用字段解析失败" in reasons and "住院号或项目编码为空" in reasons
    stay = stays[0]
    assert "转科科别代码" in stay.missing_columns and "转科时间" in stay.missing_columns


def test_缺转科科别列判不可判定并写明缺列不静默补值():
    import tempfile

    tmp = tempfile.mkdtemp()
    try:
        drop = os.path.join(tmp, "drop")
        os.makedirs(drop)
        import csv as _csv
        s_header = [c for c in SETTLEMENT_HEADER if c not in ("转科科别代码", "转科科别名称", "转科时间")]
        row = {"清单流水号": "LS9", "住院号": "M001", "姓名": "赵某", "性别": "女", "出生日期": "1970-01-01",
               "入院时间": "2026-03-01 08:00", "出院时间": "2026-03-08 09:00", "入院科别代码": "0103",
               "入院科别名称": "心血管内科", "出院科别代码": "0103", "实际住院天数": "7",
               "主要诊断编码": "I21.0", "离院方式": "1"}
        with open(os.path.join(drop, "settlement_list.csv"), "w", encoding="utf-8-sig", newline="") as f:
            w = _csv.writer(f); w.writerow(s_header); w.writerow([row[c] for c in s_header])
        with open(os.path.join(drop, "daily_fee_detail.csv"), "w", encoding="utf-8-sig", newline="") as f:
            w = _csv.writer(f); w.writerow(FEE_HEADER)
            w.writerow(["M001", "ZL0010", "床位费", "0103", "2026-03-02", "6", "天", ""])
        stays, _report = load_batch_from_dir(drop)
        assert stays[0].missing_columns == ["转科科别代码", "转科时间"]
        assert stays[0].transfers == []  # 不静默补值
        verdict = audit_batch([stays[0].to_dict()], load_catalog())[0]
        assert verdict["verdict"] == "不可判定"
        assert verdict["reject_reason"].startswith("来源部分缺失")
        assert "转科科别代码" in verdict["reject_reason"]
        assert verdict["billable_days"] is None and verdict["diff_days"] is None
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def test_重复投递同一文件幂等不产生第二批结论(tmp_path):
    drop = _xlsx_drop_dir(tmp_path)
    stays1, report1 = load_batch_from_dir(drop)
    # 同一文件换个文件名重复投递（医院导出常见的「(1)」副本）
    shutil.copy(os.path.join(drop, "daily_fee_detail.xlsx"), os.path.join(drop, "daily_fee_detail_copy.xlsx"))
    shutil.copy(os.path.join(drop, "settlement_list.xlsx"), os.path.join(drop, "settlement_list_copy.xlsx"))
    stays2, report2 = load_batch_from_dir(drop)
    assert [s.stay_no for s in stays2] == [s.stay_no for s in stays1]
    assert [i.row_ref for s in stays2 for i in s.fee_items] == [i.row_ref for s in stays1 for i in s.fee_items]
    assert report2.duplicate_rows >= len([i for s in stays1 for i in s.fee_items]) + len(stays1)
    assert report2.stay_count == report1.stay_count == 2
    # 结论键数不翻倍
    catalog = load_catalog()
    c1 = audit_batch([s.to_dict() for s in stays1], catalog)
    c2 = audit_batch([s.to_dict() for s in stays2], catalog)
    assert len(c2) == len(c1) == len({v["stay_no"] + "+" + v["item_code"] for v in c2})
