"""卡片装配：把真实业务结论接进卡片骨架（任务 43）。

输入是业务层产出的**逐笔结论**——``reports/<batch>/conclusion.json`` 的记录，
或状态库 ``list_verdicts(conn, batch_id)`` 的行（两者字段兼容，直接传入即可）；
输出是 :class:`fee_audit.card.templates.CardSkeleton`，再交给
``render_card_html``（本地预览页）或 ``render_feishu_card`` / ``render_wecom_card``
（IM 交付形态）渲染。

装配纪律：

* **一屏一个主角**：一张卡片只围绕一笔结论。结论条说差值（「差 3 天」+「计费 12 天 /
  按本院口径可计 9 天 / 差 3 天」），差异条画比例（差值同时用文字给出），明细表只列
  这一笔的**依据行**（每条 ``row_ref`` 一行，表里可点回源表位置），末行固定口径版本
  脚注 ``catalog_version``（事后可复核「当时按哪套口径判的」）；
* **拒判不冒充合规**：``不可判定`` 的笔结论条写「判不了 —— <原因分类>」，原因分类从
  ``reject_reason`` 前缀映射到 ``UNDETERMINED_REASONS`` 的四类之一（口径未配置 /
  缺科室归属 / 实体绑定歧义 / 来源部分缺失）；映射不上直接报错，不静默兜底成合规；
* **只读令牌渲染**：本模块不写任何色值 / 字号 / 间距，颜色由模板与 ``card.css`` 走
  ``design-system/tokens.json``；装配出的卡片 HTML 里不出现裸十六进制色值；
* **不碰状态机**：装配是只读展示，不确认、不写回；按钮组文案按状态机状态给出
  （``judged`` 可确认、``undetermined`` 主按钮禁用、``written_back`` 显示回执号）。
"""

from __future__ import annotations

import json
import unicodedata
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable, Mapping

from fee_audit.card.anchors import AnchorError, parse_anchor
from fee_audit.card.states import UNDETERMINED_REASONS
from fee_audit.card.templates import (
    ActionGroup,
    CaliberFootnote,
    CardSkeleton,
    ConclusionBar,
    DetailTable,
    DiffBar,
    DiffRow,
    UndeterminedState,
)

# ---------------------------------------------------------------------------
# 常量
# ---------------------------------------------------------------------------

VERDICT_VIOLATION = "违规"
VERDICT_COMPLIANT = "合规"
VERDICT_UNDETERMINED = "不可判定"

#: 判定三态 → 卡片色调键（见 fee_audit.card.states.TONES）
_TONE_BY_VERDICT: dict[str, str] = {
    VERDICT_VIOLATION: "violation",
    VERDICT_COMPLIANT: "compliant",
    VERDICT_UNDETERMINED: "undetermined",
}

#: 主结论优先级：违规最先（先看多计的），其次判不了（不许被合规淹没），最后合规
_VERDICT_RANK: dict[str, int] = {
    VERDICT_VIOLATION: 0,
    VERDICT_UNDETERMINED: 1,
    VERDICT_COMPLIANT: 2,
}

#: 明细表列：表头文案与骨架一致（账页：计费 / 可计 / 差额 / 依据行）
DETAIL_COLUMNS: tuple[str, ...] = ("住院号", "项目", "收费天数", "可计天数", "差额", "依据行")

#: 明细表最多显示的依据行数（超出给导出出口，不在卡片上堆长表）
MAX_EVIDENCE_ROWS = 8

#: 口径版本脚注的固定说明
FOOTNOTE_NOTE = "口径调整后历史结论仍按当时版本可复核"

#: 拒判原因前缀 → UNDETERMINED_REASONS 键（与 fee_audit.engine.verdicts.REJECT_REASONS 对齐）
_REASON_PREFIXES: tuple[tuple[str, str], ...] = (
    ("口径未配置", "caliber_missing"),
    ("缺少科室归属", "dept_missing"),
    ("缺科室归属", "dept_missing"),
    ("实体绑定歧义", "entity_ambiguous"),
    ("来源部分缺失", "source_partial"),
)

#: 状态机状态 → 卡片徽标文案
STATE_BADGES: dict[str, str] = {
    "pending": "待判定",
    "judged": "待确认",
    "confirmed": "已确认",
    "written_back": "已写回",
    "rejected": "已退回",
    "undetermined": "判不了",
}

#: 卡片天数未知时的占位（如日期区间类规则没有可计天数 / 差额）
DAY_UNKNOWN = "—"


class CardAssemblyError(ValueError):
    """装配失败：输入结论不满足卡片契约（缺依据行、未知判定、拒判原因不可分类等）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"[{code}] {message}")
        self.code = code
        self.message = message


# ---------------------------------------------------------------------------
# 字段归一
# ---------------------------------------------------------------------------


def mask_stay_no(stay_no: Any) -> str:
    """住院号脱敏：保留前 2 后 2，中间固定 ``***``；两位及以下只留首位。"""
    text = str(stay_no or "").strip()
    if not text:
        return ""
    if len(text) <= 2:
        return text[0] + "***"
    return f"{text[:2]}***{text[-2:]}"


def _field(record: Mapping[str, Any], name: str, default: Any = None) -> Any:
    """取字段：先看记录顶层，再看状态库行里的 ``payload``（结论原始记录）。"""
    if name in record and record[name] is not None:
        return record[name]
    payload = record.get("payload")
    if isinstance(payload, Mapping) and payload.get(name) is not None:
        return payload.get(name)
    if name in record:
        return record[name]
    return default


def _to_int(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value) if value.is_integer() else None
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def reason_key_for(reject_reason: Any) -> str:
    """把 ``reject_reason`` 文案映射到 ``UNDETERMINED_REASONS`` 的四类原因键。

    认不出分类（或原因为空）直接抛 :class:`CardAssemblyError`：
    「判不了」必须说清是哪一类，映射不上不能静默当成合规。
    """
    text = str(reject_reason or "").strip()
    if not text:
        raise CardAssemblyError("MISSING_REJECT_REASON", "不可判定结论必须带拒判原因，不能显示成合规")
    normalized = unicodedata.normalize("NFKC", text)
    for prefix, key in _REASON_PREFIXES:
        if normalized.startswith(prefix):
            return key
    raise CardAssemblyError("UNKNOWN_REJECT_REASON", f"拒判原因不在约定分类内：{text!r}")


@dataclass(frozen=True)
class _Item:
    """装配用的一笔结论（已归一并校验过）。"""

    stay_no: str
    item_code: str
    item_name: str
    verdict: str
    billed_days: int | None
    billable_days: int | None
    diff_days: int | None
    row_refs: tuple[str, ...]
    catalog_version: str
    state: str
    rule_id: str = ""
    basis_ref: str = ""
    reject_reason: str | None = None
    note: str = ""
    recorded_at: str = ""
    severity_score: float | None = None
    ticket_no: str = ""
    exempted_days: int = 0

    @property
    def key(self) -> str:
        return f"{self.stay_no}+{self.item_code}"


def _row_refs_of(record: Mapping[str, Any], key: str) -> tuple[str, ...]:
    raw = _field(record, "row_ref")
    if raw is None:
        raw = _field(record, "row_refs")
    if isinstance(raw, str):
        items = [raw]
    elif isinstance(raw, Iterable) and not isinstance(raw, (bytes, bytearray, Mapping)):
        items = [str(entry) for entry in raw]
    else:
        items = []
    refs = tuple(entry.strip() for entry in items if str(entry).strip())
    if not refs:
        raise CardAssemblyError("MISSING_ROW_REF", f"{key} 缺依据行 row_ref，结论无法回到源表位置")
    for ref in refs:
        try:
            parse_anchor(ref)
        except AnchorError as exc:
            raise CardAssemblyError("INVALID_ROW_REF", f"{key} 的依据行锚点非法：{ref!r}（{exc}）") from exc
    return refs


def _normalize(record: Any) -> _Item:
    if not isinstance(record, Mapping):
        raise CardAssemblyError("INVALID_RECORD", f"结论记录必须是映射，实际是 {type(record).__name__}")
    stay_no = str(_field(record, "stay_no") or "").strip()
    item_code = str(_field(record, "item_code") or "").strip()
    if not stay_no or not item_code:
        raise CardAssemblyError("MISSING_BUSINESS_KEY", "结论缺少 stay_no 或 item_code，无法定位这一笔")
    key = f"{stay_no}+{item_code}"

    verdict = str(_field(record, "verdict") or "").strip()
    if verdict not in _TONE_BY_VERDICT:
        raise CardAssemblyError("UNKNOWN_VERDICT", f"{key} 的判定状态非法：{verdict!r}")

    catalog_version = str(_field(record, "catalog_version") or "").strip()
    if not catalog_version:
        raise CardAssemblyError("MISSING_CATALOG_VERSION", f"{key} 缺口径版本 catalog_version，脚注无法复核")

    state = str(_field(record, "state") or "").strip()
    if not state:
        state = "undetermined" if verdict == VERDICT_UNDETERMINED else "judged"
    if state not in STATE_BADGES:
        raise CardAssemblyError("UNKNOWN_STATE", f"{key} 的状态非法：{state!r}")

    reject_reason = _field(record, "reject_reason")
    reject_reason = str(reject_reason).strip() if reject_reason is not None and str(reject_reason).strip() else None
    if verdict == VERDICT_UNDETERMINED:
        if reject_reason is None:
            raise CardAssemblyError("MISSING_REJECT_REASON", f"{key} 是不可判定结论但缺拒判原因，不能显示成合规")
        reason_key_for(reject_reason)  # 提前校验四类分类
    elif reject_reason:
        raise CardAssemblyError("UNEXPECTED_REJECT_REASON", f"{key} 的判定是 {verdict}，却带了拒判原因 {reject_reason!r}")

    ticket_raw = _field(record, "ticket_no")
    ticket_no = str(ticket_raw).strip() if ticket_raw else ""

    return _Item(
        stay_no=stay_no,
        item_code=item_code,
        item_name=str(_field(record, "item_name") or "").strip(),
        verdict=verdict,
        billed_days=_to_int(_field(record, "billed_days")),
        billable_days=_to_int(_field(record, "billable_days")),
        diff_days=_to_int(_field(record, "diff_days")),
        row_refs=_row_refs_of(record, key),
        exempted_days=_to_int(_field(record, "exempted_days")) or 0,
        catalog_version=catalog_version,
        state=state,
        rule_id=str(_field(record, "rule_id") or "").strip(),
        basis_ref=str(_field(record, "basis_ref") or "").strip(),
        reject_reason=reject_reason,
        note=str(_field(record, "note") or "").strip(),
        recorded_at=str(_field(record, "recorded_at") or "").strip(),
        severity_score=_to_float(_field(record, "severity_score")),
        ticket_no=ticket_no,
    )


def _time_text(value: Any = None) -> str:
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if value is not None:
        text = str(value).strip()
        if text:
            return text
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _day_text(value: int | None) -> str:
    return DAY_UNKNOWN if value is None else f"{value} 天"


# ---------------------------------------------------------------------------
# 结论条 / 拒判态 / 差异条 / 明细表 / 按钮组 / 脚注
# ---------------------------------------------------------------------------


def _summary_for(item: _Item) -> str:
    parts: list[str] = []
    if item.note:
        parts.append(item.note)
    if item.rule_id:
        parts.append(f"规则 {item.rule_id}")
    return " · ".join(parts) if parts else "按本院口径逐日核对，依据见明细表"


def _three_part_title(item: _Item) -> str:
    """逐笔差值句：计费 12 天 / 按本院口径可计 9 天 / 差 3 天（未知给 —）。

    有合法豁免（如转科当日两科室各计一天）时写出豁免天数：
    「计费 4 天 / 按本院口径可计 3 天（合法豁免 1 天） / 差 0 天」，不让人对着 4-3=0 发问。
    """
    billed = _day_text(item.billed_days)
    billable = _day_text(item.billable_days)
    diff = _day_text(item.diff_days)
    if item.exempted_days > 0:
        return (
            f"计费 {billed} / 按本院口径可计 {billable}"
            f"（合法豁免 {item.exempted_days} 天） / 差 {diff}"
        )
    return f"计费 {billed} / 按本院口径可计 {billable} / 差 {diff}"


def _conclusion_for(item: _Item) -> tuple[ConclusionBar, UndeterminedState | None]:
    """生成结论条（主角）与拒判态（仅不可判定笔）。"""
    if item.verdict == VERDICT_UNDETERMINED:
        reason_key = reason_key_for(item.reject_reason)
        spec = UNDETERMINED_REASONS[reason_key]
        conclusion = ConclusionBar(
            headline=f"判不了 —— {spec.label}",
            title=f"计费 {_day_text(item.billed_days)}；因「{spec.label}」未作判定",
            summary="这一笔不判定，也不显示成合规；补齐后重跑本批即可得出结论",
            tone_key="undetermined",
            badge="判不了",
        )
        undetermined = UndeterminedState(
            reason_key=reason_key,
            detail=f"{str(item.reject_reason).strip()}；{spec.hint}",
        )
        return conclusion, undetermined

    tone_key = _TONE_BY_VERDICT[item.verdict]
    if item.verdict == VERDICT_VIOLATION:
        headline = f"差 {item.diff_days} 天" if item.diff_days is not None and item.diff_days > 0 else "违规"
    else:
        headline = "未发现多计" if item.diff_days == 0 else "合规"
    conclusion = ConclusionBar(
        headline=headline,
        title=_three_part_title(item),
        summary=_summary_for(item),
        tone_key=tone_key,
        badge=STATE_BADGES[item.state],
    )
    return conclusion, None


def _diff_for(item: _Item) -> DiffBar | None:
    """差异条：计费 / 可计都有数值时才画（来源未给出天数时不画，不编 0）。"""
    if item.billed_days is None or item.billable_days is None or item.diff_days is None:
        return None
    return DiffBar(
        billed_days=item.billed_days,
        billable_days=item.billable_days,
        diff_days=item.diff_days,
        exempted_days=item.exempted_days,
    )


def _detail_table_for(item: _Item) -> DetailTable:
    """明细表：这一笔的每条依据行一行，锚点可点回源表位置。"""
    billed: int | str = item.billed_days if item.billed_days is not None else DAY_UNKNOWN
    billable: int | str = item.billable_days if item.billable_days is not None else DAY_UNKNOWN
    diff: int | str = item.diff_days if item.diff_days is not None else DAY_UNKNOWN
    rows = tuple(
        DiffRow(
            stay_no=mask_stay_no(item.stay_no),
            item_code=item.item_code,
            item_name=item.item_name or item.item_code,
            billed_days=billed,
            billable_days=billable,
            diff_days=diff,
            row_ref=ref,
        )
        for ref in item.row_refs
    )
    return DetailTable(
        columns=DETAIL_COLUMNS,
        rows=rows,
        max_rows=MAX_EVIDENCE_ROWS,
        footer_note=f"共 {len(rows)} 条依据行，点依据行锚点可回到源表位置",
    )


def _actions_for(item: _Item, ticket_no: str) -> ActionGroup:
    """按钮组：文案与禁用态跟状态机状态一致（装配只读，不在卡片层改状态）。"""
    if item.state == "rejected":
        return ActionGroup(
            primary_label="已退回",
            secondary_labels=(),
            primary_disabled=True,
            note="已退回，不写回 HIS；如需重判请重跑本批",
        )
    if item.state == "written_back":
        note = (
            f"回执号 {ticket_no}；重复点不再二次写回"
            if ticket_no
            else "已写回收费处核查单；重复点不再二次写回"
        )
        return ActionGroup(
            primary_label="已确认并写回",
            secondary_labels=(),
            primary_disabled=True,
            note=note,
        )
    if item.state == "confirmed":
        return ActionGroup(
            primary_label="已确认（待写回）",
            secondary_labels=(),
            primary_disabled=True,
            note="已确认，写回回执尚未返回；写回失败时状态保持已确认，可重试",
        )
    if item.state == "pending":
        return ActionGroup(
            primary_label="确认写回",
            secondary_labels=(),
            primary_disabled=True,
            note="判定尚未完成，暂不可确认",
        )
    if item.verdict == VERDICT_UNDETERMINED or item.state == "undetermined":
        return ActionGroup(
            primary_label="确认写回",
            secondary_labels=("退回",),
            primary_disabled=True,
            note="「判不了」的笔不可确认；请先补齐口径 / 科室归属 / 来源后重跑本批",
        )
    return ActionGroup(
        primary_label="确认写回",
        secondary_labels=("退回",),
        primary_disabled=False,
        note="确认后才会写回收费处核查单，退回不写回",
    )


def _batch_title(batch_id: str) -> str:
    return f"住院按日计费核查 · 批次 {batch_id}"


def _build_card(item: _Item, *, batch_id: str, judged_at: str, ticket_no: str) -> CardSkeleton:
    conclusion, undetermined = _conclusion_for(item)
    return CardSkeleton(
        title=_batch_title(batch_id),
        tone_key=conclusion.tone_key,
        conclusion=conclusion,
        diff=_diff_for(item),
        table=_detail_table_for(item),
        undetermined=undetermined,
        actions=_actions_for(item, ticket_no),
        footnote=CaliberFootnote(
            catalog_version=item.catalog_version,
            updated_at=judged_at,
            note=FOOTNOTE_NOTE,
        ),
    )


# ---------------------------------------------------------------------------
# 单笔装配
# ---------------------------------------------------------------------------


def assemble_verdict_card(
    record: Mapping[str, Any],
    *,
    batch_id: str,
    judged_at: str | datetime | None = None,
    ticket_no: str | None = None,
    tickets: Mapping[str, str] | None = None,
) -> CardSkeleton:
    """把一笔真实结论装配成一张卡片（一屏一个主角）。

    :param record: 结论记录（``conclusion.json`` 的一条，或状态库 ``list_verdicts`` 的一行）
    :param batch_id: 批次号（卡片标题与写回幂等键的批次段）
    :param judged_at: 判定时间（脚注「判于 …」）；缺省用记录的 ``recorded_at`` 或当前时间
    :param ticket_no: 已写回时的回执号（``written_back`` 状态的按钮说明用）
    :param tickets: 可选的 ``{stay_no+item_code: 回执号}`` 映射
    """
    batch = str(batch_id or "").strip()
    if not batch:
        raise CardAssemblyError("MISSING_BATCH_ID", "装配卡片必须给出 batch_id")
    item = _normalize(record)
    ticket = str(ticket_no).strip() if ticket_no else ""
    if not ticket and isinstance(tickets, Mapping):
        raw = tickets.get(item.key)
        ticket = str(raw).strip() if raw else ""
    if not ticket:
        ticket = item.ticket_no
    stamp = _time_text(judged_at if judged_at is not None else (item.recorded_at or None))
    return _build_card(item, batch_id=batch, judged_at=stamp, ticket_no=ticket)


# ---------------------------------------------------------------------------
# 批次装配
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BatchCardSet:
    """一个批次的卡片集：``primary`` 是第一张（最该先看的那笔），其余按优先级排列。"""

    batch_id: str
    cards: tuple[CardSkeleton, ...]
    keys: tuple[str, ...]
    catalog_version: str
    judged_at: str
    distribution: dict[str, int]

    @property
    def primary(self) -> CardSkeleton | None:
        return self.cards[0] if self.cards else None

    def card_for(self, stay_no: str, item_code: str) -> CardSkeleton | None:
        key = f"{stay_no}+{item_code}"
        for candidate, card in zip(self.keys, self.cards):
            if candidate == key:
                return card
        return None

    def __len__(self) -> int:
        return len(self.cards)


def _priority(item: _Item) -> tuple[Any, ...]:
    """排序：违规在前（差额大的先看），其次判不了，最后合规；同级按住院号 + 项目码。"""
    return (
        _VERDICT_RANK[item.verdict],
        -(item.diff_days or 0),
        -(item.severity_score or 0.0),
        item.stay_no,
        item.item_code,
    )


def assemble_batch_cards(
    batch_id: str,
    records: Iterable[Mapping[str, Any]],
    *,
    manifest: Mapping[str, Any] | None = None,
    judged_at: str | datetime | None = None,
    tickets: Mapping[str, str] | None = None,
) -> BatchCardSet:
    """把一个批次的全部结论装配成卡片集（每笔一张卡片，``primary`` 为第一张）。"""
    batch = str(batch_id or "").strip()
    if not batch:
        raise CardAssemblyError("MISSING_BATCH_ID", "装配批次卡片必须给出 batch_id")
    if manifest is not None:
        if not isinstance(manifest, Mapping):
            raise CardAssemblyError("INVALID_MANIFEST", "run_manifest 必须是映射")
        manifest_batch = str(manifest.get("batch") or "").strip()
        if manifest_batch and manifest_batch != batch:
            raise CardAssemblyError(
                "BATCH_MISMATCH",
                f"manifest 的批次 {manifest_batch!r} 与装配批次 {batch!r} 不一致",
            )

    items = [_normalize(record) for record in records]
    keys = [item.key for item in items]
    duplicates = sorted({key for key in keys if keys.count(key) > 1})
    if duplicates:
        raise CardAssemblyError("DUPLICATE_KEY", f"同一批次出现重复结论键：{'、'.join(duplicates)}")

    versions = {item.catalog_version for item in items}
    if len(versions) > 1:
        raise CardAssemblyError(
            "MIXED_CATALOG_VERSION",
            f"同一批卡片的口径版本不一致：{'、'.join(sorted(versions))}",
        )
    catalog_version = next(iter(versions), "")
    if isinstance(manifest, Mapping):
        manifest_version = str(manifest.get("catalog_version") or "").strip()
        if manifest_version and catalog_version and manifest_version != catalog_version:
            raise CardAssemblyError(
                "MANIFEST_CATALOG_MISMATCH",
                f"manifest 口径版本 {manifest_version!r} 与结论口径版本 {catalog_version!r} 不一致",
            )

    raw_stamp = judged_at
    if raw_stamp is None:
        raw_stamp = next((item.recorded_at for item in items if item.recorded_at), None)
    stamp = _time_text(raw_stamp)

    ticket_map: dict[str, str] = {}
    if isinstance(tickets, Mapping):
        ticket_map.update({str(k): str(v) for k, v in tickets.items() if v})
    for item in items:
        if item.ticket_no and item.key not in ticket_map:
            ticket_map[item.key] = item.ticket_no

    ordered = sorted(items, key=_priority)
    cards = tuple(
        _build_card(item, batch_id=batch, judged_at=stamp, ticket_no=ticket_map.get(item.key, ""))
        for item in ordered
    )
    ordered_keys = tuple(item.key for item in ordered)
    distribution: dict[str, int] = {}
    for verdict in (VERDICT_VIOLATION, VERDICT_UNDETERMINED, VERDICT_COMPLIANT):
        count = sum(1 for item in items if item.verdict == verdict)
        if count:
            distribution[verdict] = count
    return BatchCardSet(
        batch_id=batch,
        cards=cards,
        keys=ordered_keys,
        catalog_version=catalog_version,
        judged_at=stamp,
        distribution=distribution,
    )


# ---------------------------------------------------------------------------
# 文件入口（reports/<batch>/conclusion.json + run_manifest.json）
# ---------------------------------------------------------------------------


def load_conclusion(path: str | Path) -> list[dict[str, Any]]:
    """读取 ``reports/<batch>/conclusion.json``（键 → 逐笔结论映射），按住院号 + 项目码排序。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise CardAssemblyError("CONCLUSION_NOT_FOUND", f"找不到结论文件：{file_path}")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CardAssemblyError("INVALID_CONCLUSION", f"结论文件不是合法 JSON：{file_path}（{exc}）") from exc
    if isinstance(data, Mapping):
        raw_records = list(data.values())
    elif isinstance(data, list):
        raw_records = data
    else:
        raise CardAssemblyError("INVALID_CONCLUSION", f"结论文件结构不认识：{file_path}")
    records: list[dict[str, Any]] = []
    for index, entry in enumerate(raw_records):
        if not isinstance(entry, Mapping):
            raise CardAssemblyError("INVALID_CONCLUSION", f"结论文件第 {index + 1} 条不是映射")
        if not str(entry.get("stay_no") or "").strip() or not str(entry.get("item_code") or "").strip():
            raise CardAssemblyError("INVALID_CONCLUSION", f"结论文件第 {index + 1} 条缺 stay_no / item_code")
        records.append(dict(entry))
    records.sort(key=lambda entry: (str(entry.get("stay_no") or ""), str(entry.get("item_code") or "")))
    return records


def load_manifest(path: str | Path) -> dict[str, Any]:
    """读取 ``reports/<batch>/run_manifest.json``。"""
    file_path = Path(path)
    if not file_path.is_file():
        raise CardAssemblyError("MANIFEST_NOT_FOUND", f"找不到批次清单：{file_path}")
    try:
        data = json.loads(file_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise CardAssemblyError("INVALID_MANIFEST", f"批次清单不是合法 JSON：{file_path}（{exc}）") from exc
    if not isinstance(data, dict):
        raise CardAssemblyError("INVALID_MANIFEST", f"批次清单必须是对象：{file_path}")
    return data


def assemble_batch_dir(
    batch_dir: str | Path,
    *,
    judged_at: str | datetime | None = None,
    tickets: Mapping[str, str] | None = None,
) -> BatchCardSet:
    """从报告目录（``conclusion.json`` + 可选 ``run_manifest.json``）装配整批卡片。"""
    directory = Path(batch_dir)
    manifest_path = directory / "run_manifest.json"
    manifest = load_manifest(manifest_path) if manifest_path.is_file() else None
    records = load_conclusion(directory / "conclusion.json")
    batch_id = str((manifest or {}).get("batch") or directory.name)
    return assemble_batch_cards(batch_id, records, manifest=manifest, judged_at=judged_at, tickets=tickets)


__all__ = [
    "DAY_UNKNOWN",
    "DETAIL_COLUMNS",
    "FOOTNOTE_NOTE",
    "MAX_EVIDENCE_ROWS",
    "STATE_BADGES",
    "VERDICT_COMPLIANT",
    "VERDICT_UNDETERMINED",
    "VERDICT_VIOLATION",
    "BatchCardSet",
    "CardAssemblyError",
    "assemble_batch_cards",
    "assemble_batch_dir",
    "assemble_verdict_card",
    "load_conclusion",
    "load_manifest",
    "mask_stay_no",
    "reason_key_for",
]
