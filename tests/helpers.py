"""测试共用的小型场景构造器（只构造输入数据，不做判定）。"""

from __future__ import annotations

from datetime import date, datetime, timedelta

from fee_audit.adapters.base import FeeItem, StayRecord, Transfer

DAILY_ITEMS = {"ZL0010": ("床位费", "天"), "HL0040": ("护理费", "天")}


def _dt(text: str) -> datetime:
    return datetime.fromisoformat(text)


def make_stay(
    stay_no: str,
    in_at: str,
    out_at: str,
    actual_stay_days: int,
    *,
    dept_path: list[str] | None = None,
    transfers: list[tuple[str, str, str]] | None = None,
    items: list[tuple] | None = None,
    missing_columns: list[str] | None = None,
    op_dates: list[str] | None = None,
    field_sources: dict[str, str] | None = None,
    stay_row_ref: str | None = None,
) -> StayRecord:
    """构造一条 StayRecord。

    items 每项为 (item_code, dept_code, fee_date, qty) 或
    (item_code, dept_code, fee_date, qty, row_ref)。
    transfers 每项为 (transfer_at, dept_from, dept_to)。
    """
    dept_path = dept_path or ["0103"]
    fee_items = []
    for idx, raw in enumerate(items or [], start=1):
        code, dept, fee_date, qty = raw[:4]
        name, unit = DAILY_ITEMS.get(code, ("诊察费", "次"))
        ref = raw[4] if len(raw) > 4 else f"csv:daily_fee_detail!E{idx + 1}"
        fee_items.append(
            FeeItem(
                item_code=code,
                item_name=name,
                dept_code=dept,
                fee_date=date.fromisoformat(str(fee_date)),
                billed_qty=int(qty),
                unit=unit,
                row_ref=ref,
            )
        )
    transfer_objs = [
        Transfer(out_at=_dt(at), dept_from=src, in_at=_dt(at), dept_to=dst)
        for at, src, dst in (transfers or [])
    ]
    return StayRecord(
        stay_no=stay_no,
        in_at=_dt(in_at),
        out_at=_dt(out_at),
        actual_stay_days=actual_stay_days,
        dept_path=list(dept_path),
        transfers=transfer_objs,
        fee_items=fee_items,
        missing_columns=list(missing_columns or []),
        stay_row_ref=stay_row_ref or "csv:settlement_list!N2",
        op_dates=[date.fromisoformat(d) for d in (op_dates or [])],
        field_sources=dict(field_sources or {"in_at": "settlement_list", "out_at": "settlement_list"}),
    )


def add_days(in_at: str, days: int, hour: int = 9) -> str:
    base = datetime.fromisoformat(in_at) + timedelta(days=days)
    return base.replace(hour=hour, minute=0).strftime("%Y-%m-%d %H:%M")
