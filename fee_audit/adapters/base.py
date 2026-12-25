"""适配器契约与统一内部结构。

三种取数形态（HIS 只读视图 / 医保局格式文件投递 / HIS 查询接口）必须产出**同一个**
内部结构 `StayRecord`，否则同一批次换个渠道取数，判定结果会不一样，医保办无法复核。

依据行锚点 `row_ref` 三种来源形态：
  · `view:<view>#<row>`   数据库只读视图行
  · `csv:<sheet>!<cell>` / `xlsx:<sheet>!<cell>`  投递文件中的单元格（列字母 + 行号）
  · `api:<stay_no>#<idx>` 接口返回的序号
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Callable

#: 适配器统一签名（沿用源产品 fn(inputs, save_dir, save_name) 形态，不做运行时代码生成）
ADAPTER_SIGNATURE = "fn(inputs: list[str], save_dir: str, save_name: str) -> list[dict]"

#: 口径字段（R5：只能取结算清单住院诊疗分区）
CALIBER_FIELDS = ("in_at", "out_at", "actual_stay_days", "dept_path", "transfers")


class AdapterError(ValueError):
    """取数适配失败（带稳定错误码，供日志 / 卡片 / doctor 使用）。"""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FieldMappingMismatchError(AdapterError):
    """源表列名与目录 field_map 对不上（列出缺失列与期望列，绝不猜列名）。"""

    def __init__(self, view: str, missing: list[str], expected: list[str], hint: str):
        message = (
            f"视图/表 {view} 缺少列 {missing}；期望列（按目录 field_map）{expected}；"
            f"建议映射来源：{hint}（由信息科按目录改映射，不猜列名）"
        )
        super().__init__("FIELD_MAPPING_MISMATCH", message)
        self.view = view
        self.missing = list(missing)
        self.expected = list(expected)
        self.hint = hint

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "view": self.view,
            "missing_columns": list(self.missing),
            "expected_columns": list(self.expected),
            "suggested_mapping_source": self.hint,
            "message": self.message,
        }


def settlement_field_sources() -> dict[str, str]:
    """三种取数形态的权威源都是结算清单侧（HIS 视图即结算清单住院诊疗分区）→ R5 合规。"""
    return {name: "settlement_list" for name in CALIBER_FIELDS}


@dataclass(frozen=True)
class FeeItem:
    """一条费用明细（按日项目的收费数量即计费天数）。"""

    item_code: str
    item_name: str
    dept_code: str
    fee_date: date
    billed_qty: int
    unit: str
    row_ref: str
    #: 是否按日计费项目（来自院内《按日计费项目目录》；目录外为 False）
    daily_flag: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_code": self.item_code,
            "item_name": self.item_name,
            "dept_code": self.dept_code,
            "fee_date": self.fee_date.isoformat(),
            "billed_qty": self.billed_qty,
            "unit": self.unit,
            "row_ref": self.row_ref,
            "daily_flag": self.daily_flag,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "FeeItem":
        return cls(
            item_code=str(raw.get("item_code") or ""),
            item_name=str(raw.get("item_name") or ""),
            dept_code=str(raw.get("dept_code") or ""),
            fee_date=date.fromisoformat(str(raw.get("fee_date"))),
            billed_qty=int(raw.get("billed_qty") or 0),
            unit=str(raw.get("unit") or ""),
            row_ref=str(raw.get("row_ref") or ""),
            daily_flag=bool(raw.get("daily_flag") or False),
        )


@dataclass(frozen=True)
class Transfer:
    """一次转科：转出时刻、转出科室、转入时刻、转入科室。"""

    out_at: datetime
    dept_from: str
    in_at: datetime
    dept_to: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "out_at": self.out_at.isoformat(sep=" "),
            "dept_from": self.dept_from,
            "in_at": self.in_at.isoformat(sep=" "),
            "dept_to": self.dept_to,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Transfer":
        return cls(
            out_at=datetime.fromisoformat(str(raw.get("out_at"))),
            dept_from=str(raw.get("dept_from") or ""),
            in_at=datetime.fromisoformat(str(raw.get("in_at"))),
            dept_to=str(raw.get("dept_to") or ""),
        )


@dataclass
class StayRecord:
    """一次住院的统一内部结构。"""

    stay_no: str
    in_at: datetime
    out_at: datetime
    actual_stay_days: int
    dept_path: list[str] = field(default_factory=list)
    transfers: list[Transfer] = field(default_factory=list)
    fee_items: list[FeeItem] = field(default_factory=list)
    #: 源表缺列（如缺「转科科别」）——该住院的口径字段不完整，判定须拒判
    missing_columns: list[str] = field(default_factory=list)
    #: 口径字段（实际住院天数等）的依据行
    stay_row_ref: str = ""
    #: 手术日（口径 count_op_day 用来判断手术日是否计入按日计费天数）
    op_dates: list[date] = field(default_factory=list)
    #: 口径字段来源标记（R5：口径字段只能取结算清单侧，不得取病案首页）
    field_sources: dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "stay_no": self.stay_no,
            "in_at": self.in_at.isoformat(sep=" "),
            "out_at": self.out_at.isoformat(sep=" "),
            "actual_stay_days": self.actual_stay_days,
            "dept_path": list(self.dept_path),
            "transfers": [t.to_dict() for t in self.transfers],
            "fee_items": [f.to_dict() for f in self.fee_items],
            "missing_columns": list(self.missing_columns),
            "stay_row_ref": self.stay_row_ref,
            "op_dates": [d.isoformat() for d in self.op_dates],
            "field_sources": dict(self.field_sources),
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "StayRecord":
        return cls(
            stay_no=str(raw.get("stay_no") or ""),
            in_at=datetime.fromisoformat(str(raw.get("in_at"))),
            out_at=datetime.fromisoformat(str(raw.get("out_at"))),
            actual_stay_days=int(raw.get("actual_stay_days") or 0),
            dept_path=list(raw.get("dept_path") or []),
            transfers=[Transfer.from_dict(t) for t in (raw.get("transfers") or [])],
            fee_items=[FeeItem.from_dict(f) for f in (raw.get("fee_items") or [])],
            missing_columns=list(raw.get("missing_columns") or []),
            stay_row_ref=str(raw.get("stay_row_ref") or ""),
            op_dates=[date.fromisoformat(str(d)[:10]) for d in (raw.get("op_dates") or [])],
            field_sources=dict(raw.get("field_sources") or {}),
        )


@dataclass
class LoadReport:
    """取数过程的可观测摘要：脏行、重复行、编码与缺列情况。"""

    batch_dir: str = ""
    files: list[str] = field(default_factory=list)
    encodings: dict[str, str] = field(default_factory=dict)
    dirty_rows: int = 0
    duplicate_rows: int = 0
    skipped_rows: list[dict[str, Any]] = field(default_factory=list)
    stay_count: int = 0
    fee_item_count: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "batch_dir": self.batch_dir,
            "files": list(self.files),
            "encodings": dict(self.encodings),
            "dirty_rows": self.dirty_rows,
            "duplicate_rows": self.duplicate_rows,
            "skipped_rows": list(self.skipped_rows),
            "stay_count": self.stay_count,
            "fee_item_count": self.fee_item_count,
        }


# ---------------------------------------------------------------------------
# 数据模型字段校验：必填缺失 / 非法时报明确错误（不静默补默认值）
# ---------------------------------------------------------------------------


def validate_fee_item(item: FeeItem) -> None:
    problems: list[str] = []
    if not str(item.item_code or "").strip():
        problems.append("item_code 为空")
    if not isinstance(item.fee_date, date):
        problems.append("fee_date 不是日期")
    if item.billed_qty is None or item.billed_qty < 0:
        problems.append(f"billed_qty 非法：{item.billed_qty!r}")
    if not str(item.row_ref or "").strip():
        problems.append("row_ref 为空（结论无法回溯到依据行）")
    if problems:
        raise AdapterError("FIELD_VALIDATION", f"费用明细字段校验失败：{'；'.join(problems)}")


def validate_stay(stay: "StayRecord") -> None:
    problems: list[str] = []
    if not str(stay.stay_no or "").strip():
        problems.append("stay_no 为空")
    if not isinstance(stay.in_at, datetime) or not isinstance(stay.out_at, datetime):
        problems.append("in_at / out_at 缺失或不是时间")
    elif stay.out_at < stay.in_at:
        problems.append(f"out_at({stay.out_at}) 早于 in_at({stay.in_at})")
    if stay.actual_stay_days is None or int(stay.actual_stay_days) < 0:
        problems.append(f"actual_stay_days 非法：{stay.actual_stay_days!r}")
    if not str(stay.stay_row_ref or "").strip() and not stay.missing_columns:
        problems.append("stay_row_ref 为空（缺依据行且未标缺列）")
    for index, item in enumerate(stay.fee_items):
        try:
            validate_fee_item(item)
        except AdapterError as exc:
            problems.append(f"fee_items[{index}] {exc.message}")
    if problems:
        raise AdapterError("STAY_VALIDATION", f"住院 {stay.stay_no or '?'} 字段校验失败：{'；'.join(problems)}")


def finalize_stay(stay: "StayRecord", catalog: Any = None) -> "StayRecord":
    """适配器统一收尾：校验字段 + 回填 daily_flag + 口径字段来源标记（R5 结算清单侧）。"""
    stay.field_sources = settlement_field_sources()
    if catalog is not None:
        for item in stay.fee_items:
            object.__setattr__(item, "daily_flag", bool(catalog.is_daily_item(item.item_code)))
    validate_stay(stay)
    return stay


# ---------------------------------------------------------------------------
# field_map 装载：把目录里每个核查项的来源 → 列名映射解析成取数指令
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FieldMapDirective:
    """一个核查项的取数指令：从哪些来源取哪些业务字段（列名按目录 field_map）。"""

    entry_id: str
    sources: tuple[str, ...]
    columns: dict[str, str]

    def column(self, field_name: str) -> str | None:
        return self.columns.get(field_name)

    def columns_for_source(self, source: str) -> dict[str, str]:
        """该来源负责的字段映射（来源列的并集口径：条目 source 含此来源即整份 field_map 适用）。"""
        if source not in self.sources:
            return {}
        return dict(self.columns)


def load_field_maps(catalog: Any) -> dict[str, FieldMapDirective]:
    """把目录条目里的 source + field_map 解析成取数指令（source 以 + 分隔多来源）。"""
    directives: dict[str, FieldMapDirective] = {}
    for entry in catalog.entries:
        sources = tuple(s.strip() for s in str(entry.source).split("+") if s.strip())
        directives[entry.id] = FieldMapDirective(
            entry_id=entry.id, sources=sources, columns=dict(entry.field_map or {})
        )
    return directives


def expected_columns(catalog: Any, source: str) -> list[str]:
    """某来源按目录 field_map 期望的列名（去重排序）。"""
    columns: set[str] = set()
    for directive in load_field_maps(catalog).values():
        columns.update(directive.columns_for_source(source).values())
    return sorted(columns)


# ---------------------------------------------------------------------------
# 适配器结果与注册表
# ---------------------------------------------------------------------------

STATUS_OK = "ok"
STATUS_PARTIAL = "partial_source"
STATUS_FAILED = "failed"


@dataclass
class AdapterResult:
    """一次取数的结果：状态 + 记录 + 摘要 + 可读错误（部分成功时记录不完整，不得出全批结论）。"""

    status: str
    records: list[StayRecord] = field(default_factory=list)
    report: LoadReport = field(default_factory=LoadReport)
    error_code: str | None = None
    error_message: str | None = None
    loaded: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    details: dict[str, Any] = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "loaded": list(self.loaded),
            "missing": list(self.missing),
            "report": self.report.to_dict(),
            "details": dict(self.details),
            "stay_count": len(self.records),
        }


@dataclass(frozen=True)
class AdapterSpec:
    """适配器注册项：形态 id + 来源 id + 统一签名函数。"""

    name: str
    source: str
    load_fn: Callable[[list[str], str, str], list[dict[str, Any]]]


_REGISTRY: dict[str, AdapterSpec] = {}


def register_adapter(spec: AdapterSpec) -> AdapterSpec:
    _REGISTRY[spec.name] = spec
    return spec


def get_adapter(name: str) -> AdapterSpec:
    if name not in _REGISTRY:
        raise AdapterError("ADAPTER_NOT_FOUND", f"适配器未注册：{name}；已注册：{sorted(_REGISTRY)}")
    return _REGISTRY[name]


def registered_adapters() -> list[str]:
    return sorted(_REGISTRY)


def declared_source_ids(catalog: Any) -> list[str]:
    """目录条目声明的来源 id（settlement_list / daily_fee_detail / ...）。"""
    out: set[str] = set()
    for directive in load_field_maps(catalog).values():
        out.update(directive.sources)
    return sorted(out)


def build_conclusion_guard(result: AdapterResult) -> dict[str, Any]:
    """取数结果 → 批次是否允许出结论的门禁。

    status=ok → {"allow": True, "conclusion": None}；
    partial_source / failed → {"allow": False, "conclusion": None, "reason": ..., "loaded": ..., "missing": ...}
    （部分成功只报取到与未取到的清单，**不**拿残缺数据凑结论）。
    """
    if result.status == STATUS_OK:
        return {"allow": True, "status": result.status, "conclusion": None}
    return {
        "allow": False,
        "status": result.status,
        "conclusion": None,
        "error_code": result.error_code,
        "reason": result.error_message,
        "loaded": list(result.loaded),
        "missing": list(result.missing),
        "details": dict(result.details),
    }


# ---------------------------------------------------------------------------
# 来源 id → 适配器映射校验（目录声明了但适配器不存在 → 明确报错，不静默跳过核查项）
# ---------------------------------------------------------------------------


def adapter_source_tokens(spec: AdapterSpec) -> set[str]:
    """适配器声明的来源 id（AdapterSpec.source 以 + 分隔多来源）。"""
    return {t.strip() for t in str(spec.source).replace("+", " ").split() if t.strip()}


def adapters_for_source(source_id: str) -> list[AdapterSpec]:
    return [spec for spec in _REGISTRY.values() if source_id in adapter_source_tokens(spec)]


def check_catalog_sources(catalog: Any) -> dict[str, list[str]]:
    """校验目录里声明的每个来源 id 都有适配器；缺失则抛 SOURCE_ADAPTER_MISSING（点名来源与核查项）。"""
    by_source: dict[str, list[str]] = {}
    for entry in catalog.entries:
        for token in str(entry.source).split("+"):
            token = token.strip()
            if token:
                by_source.setdefault(token, []).append(entry.id)
    missing: list[str] = []
    resolved: dict[str, list[str]] = {}
    for source_id in sorted(by_source):
        specs = adapters_for_source(source_id)
        if not specs:
            missing.append(f"{source_id}（被核查项 {by_source[source_id]} 引用）")
        else:
            resolved[source_id] = [spec.name for spec in specs]
    if missing:
        raise AdapterError(
            "SOURCE_ADAPTER_MISSING",
            "目录声明了但适配器不存在的来源 id：" + "、".join(missing) + "；不静默跳过该核查项",
        )
    return resolved
