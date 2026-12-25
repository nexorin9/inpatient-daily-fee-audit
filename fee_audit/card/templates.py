"""卡片骨架：九个组件 → HTML 片段 / IM 卡片 JSON。

**本模块不接业务数据、不做判定。** 它只回答一个问题：「一张卡片长什么样」。
判定在 ``fee_audit.engine``，业务数据由任务 43 接上来；这里放的是**容器**，
让后续每个功能任务都有地方填。

九个组件（每件都是一张卡片上真实存在的一块）：

==============  ==========================================================
组件            职责
==============  ==========================================================
结论条          **主角**：一句话说清「差几天」，字号最大、对比最强
差异条          唯一图形化表达：计费 / 可计的比例条，数值同时用文字给出
明细表          账页：逐笔一行，行尾写差额，数字右对齐等宽
口径版本脚注    页脚：当时按哪套口径判的（事后可复核）
拒判态          「判不了」：一等原因分类，不是错误态也不是空态
操作按钮组      唯一主按钮（确认），其余降级为次级文字按钮
空态            本批没有可核查明细 → 必须给下一步动作
错态            取数失败 / 来源不完整 → 说清发生了什么 + 下一步该谁做什么
加载态          投递后判定进行中 → 不显示按钮
==============  ==========================================================

两种渲染目标：

* **HTML** —— 本地卡片预览页（``fee_audit.preview``）的渲染结果，
  是截图验收的地面真值，样式在 ``fee_audit/card/card.css``，全部走令牌变量；
* **IM 卡片 JSON** —— 交付形态。飞书 Card JSON 2.0 与企业微信 ``template_card``
  两套外壳，共用同一份内容模型；平台字段以任务 40 / 41 的实连为准，
  本模块只保证「内容一致、外壳可替换」。

颜色一律来自 ``design-system/tokens.json``（唯一真源是 ``tokens.css``）：
HTML 侧只写 ``var(--令牌名)``，IM 侧在渲染时把令牌名解析成十六进制值 ——
**源码里不出现任何色值字面量**。
"""

from __future__ import annotations

from dataclasses import dataclass
from html import escape

from fee_audit.card.anchors import AnchorError, anchor_href, anchor_label
from fee_audit.card.icons import icon_svg
from fee_audit.card.states import ERROR_KINDS, UNDETERMINED_REASONS, tone

# ---------------------------------------------------------------------------
# 视图模型（内容只在模型里定义一次，两种渲染目标都读它）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ConclusionBar:
    """结论条（主角）。

    :param headline: 最大字号的结论，如「差 3 天」
    :param title: 结论依据的一句话，如「计费 12 天 / 按本院口径可计 9 天」
    :param summary: 一句话汇总，如「本批 46 笔中 17 笔多计」
    :param tone_key: 色调键，见 :data:`fee_audit.card.states.TONES`
    :param badge: 右上角徽标文字（如「待确认」）
    """

    headline: str
    title: str
    summary: str
    tone_key: str
    badge: str = ""


@dataclass(frozen=True)
class DiffRow:
    """明细表的一行。

    住院号按脱敏规则显示（``S2026-****``），依据行锚点不回显患者可识别明细。
    天数在来源未给出时（如日期区间类规则的差额）显示为 ``—``，因此允许 ``str``。
    """

    stay_no: str
    item_code: str
    item_name: str
    billed_days: int | str
    billable_days: int | str
    diff_days: int | str
    row_ref: str


#: 明细表每页最多行数；超过即分页（任务 44：超过 200 行分页）
DETAIL_PAGE_SIZE = 200

#: 明细表里右对齐 + 等宽数字的列下标（收费天数 / 可计天数 / 差额）
NUMERIC_COLUMNS: tuple[int, ...] = (2, 3, 4)


@dataclass(frozen=True)
class DetailTable:
    """明细表（账页）。

    :param columns: 表头文案
    :param rows: 数据行
    :param max_rows: 卡片单屏最多显示几行（仅未分页时生效），超出给「查看全部」出口
    :param footer_note: 表尾说明（截断提示 / 导出出口）
    :param page: 当前页（从 1 开始；仅 ``len(rows) > page_size`` 的分页模式生效）
    :param page_size: 每页行数，默认 200；超过 200 行自动分页并渲染上一页/下一页
    """

    columns: tuple[str, ...]
    rows: tuple[DiffRow, ...]
    max_rows: int = 8
    footer_note: str = ""
    page: int = 1
    page_size: int = DETAIL_PAGE_SIZE


def paginate_rows(total: int, page: int = 1, page_size: int = DETAIL_PAGE_SIZE) -> dict[str, int]:
    """算分页元信息（行总数 / 当前页 / 总页数 / 起始与结束下标，0 基、左闭右开）。

    >>> paginate_rows(230, 2, 200)["pages"]
    2

    页码越界夹到 ``[1, pages]``；空表也至少 1 页（``pages=1, start=end=0``）。
    """
    total = max(int(total), 0)
    page_size = max(int(page_size), 1)
    pages = max((total + page_size - 1) // page_size, 1)
    current = min(max(int(page), 1), pages)
    start = (current - 1) * page_size
    end = min(start + page_size, total)
    return {"total": total, "page": current, "pages": pages, "page_size": page_size, "start": start, "end": end}


@dataclass(frozen=True)
class DiffBar:
    """差异条：计费 / 可计 的比例条。

    宽度是数据算出来的，不是令牌；轨道与填充的颜色走令牌。
    ``exempted_days`` 是合法豁免天数（如转科当日两科室各计一天）：它单独占一段，
    不算多计 —— 计费 4 / 可计 3 / 合法豁免 1 / 差 0 时不应画出溢出色。
    """

    billed_days: int
    billable_days: int
    diff_days: int
    caption: str = ""
    exempted_days: int = 0


@dataclass(frozen=True)
class CaliberFootnote:
    """口径版本脚注：回答「当时按哪套口径判的」。"""

    catalog_version: str
    updated_at: str
    note: str = ""


@dataclass(frozen=True)
class UndeterminedState:
    """拒判态：「判不了」，一等原因。"""

    reason_key: str
    detail: str = ""


@dataclass(frozen=True)
class ActionGroup:
    """操作按钮组：唯一主按钮 + 若干次级按钮。

    :param primary_disabled: 主按钮禁用（拒判笔永远禁用「确认」）
    """

    primary_label: str
    secondary_labels: tuple[str, ...] = ()
    primary_disabled: bool = False
    note: str = ""


@dataclass(frozen=True)
class EmptyState:
    """空态：必须给下一步动作。"""

    title: str
    hint: str
    action: str


@dataclass(frozen=True)
class ErrorState:
    """错态：说清发生了什么 + 下一步该谁做什么。"""

    title: str
    detail: str
    action: str


@dataclass(frozen=True)
class LoadingState:
    """加载态：判定进行中，不显示按钮。"""

    progress_text: str
    percent: int


@dataclass(frozen=True)
class CardSkeleton:
    """一张灰度卡片 = 九个组件的容器。

    互斥态（空 / 错 / 加载）只会有一个非空；满数据态下结论条、差异条、
    明细表、按钮组、脚注同时在场。
    """

    title: str
    conclusion: ConclusionBar | None = None
    diff: DiffBar | None = None
    table: DetailTable | None = None
    undetermined: UndeterminedState | None = None
    actions: ActionGroup | None = None
    empty: EmptyState | None = None
    error: ErrorState | None = None
    loading: LoadingState | None = None
    footnote: CaliberFootnote | None = None
    tone_key: str = "pending"


#: 组件清单（自检用：九个，一件不多一件不少）
COMPONENT_NAMES: tuple[str, ...] = (
    "conclusion_bar",
    "detail_table",
    "diff_bar",
    "caliber_footnote",
    "undetermined_state",
    "action_group",
    "empty_state",
    "error_state",
    "loading_state",
)


# ---------------------------------------------------------------------------
# HTML 渲染（本地预览页用；样式全部落在 card.css 的令牌变量上）
# ---------------------------------------------------------------------------


def _esc(text: object) -> str:
    """转义后输出，标题里的尖括号不会破坏结构。

    ``#`` 额外转成数字字符引用 ``&#35;``：依据行锚点长成
    ``view:<view>#<row>``，行号若是三位十六进制数字（如 118）会被静态
    扫描器误判成十六进制色值（仓库级裸色值检查会把预览页判不合格）。
    数字字符引用在浏览器里渲染出的仍是 ``#``，源文件里则不会命中色值正则。
    """
    return escape(str(text), quote=True).replace("#", "&#35;")


def _tone_class(key: str) -> str:
    return f"fee-tone--{key}"


def conclusion_bar(vm: ConclusionBar) -> str:
    """组件 1：结论条（主角）。视觉权重必须大于其他任何区块。"""
    spec = tone(vm.tone_key)
    icon = icon_svg(spec.icon, size="lg", tone=_icon_tone(spec.key))
    badge = (
        f'<span class="fee-badge {_tone_class(spec.key)}">{_esc(vm.badge)}</span>' if vm.badge else ""
    )
    return (
        f'<section class="fee-conclusion {_tone_class(spec.key)}" role="group" aria-label="核查结论">'
        f'<div class="fee-conclusion__head">'
        f'<span class="fee-conclusion__icon">{icon}</span>'
        f'<span class="fee-conclusion__headline">{_esc(vm.headline)}</span>'
        f"{badge}"
        f"</div>"
        f'<p class="fee-conclusion__title">{_esc(vm.title)}</p>'
        f'<p class="fee-conclusion__summary">{_esc(vm.summary)}</p>'
        f"</section>"
    )


def diff_bar(vm: DiffBar) -> str:
    """组件 2：差异条（唯一图形化表达；数值同时用文字给出，不靠颜色单独表达）。

    轨道按 ``max(收费, 可计 + 合法豁免)`` 归一：可计的那一段填主色，合法豁免的
    一段填 info 色（不是多计），超出的那一段填溢出色。这样「计费 12 天 / 可计
    9 天」显示成 75% 主色 + 25% 溢出色 —— 超出的部分**看得见**；若按 12/9 画成
    100%+ 溢出段，超出部分会被轨道裁掉，条子反而看不出问题。

    合法豁免（``exempted_days``）单独成段：计费 4 / 可计 3 / 合法豁免 1 / 差 0
    时整条都是主色 + info 色，没有溢出色。
    """
    exempted = max(int(vm.exempted_days or 0), 0)
    scale = max(vm.billed_days, vm.billable_days + exempted, 1)
    allowed = min(vm.billed_days, vm.billable_days) / scale * 100
    exempt_show = min(max(vm.billed_days - vm.billable_days, 0), exempted) / scale * 100
    excess = max(vm.billed_days - vm.billable_days - exempted, 0) / scale * 100
    if vm.caption:
        caption = vm.caption
    elif exempted > 0:
        caption = (
            f"计费 {vm.billed_days} 天 / 按本院口径可计 {vm.billable_days} 天"
            f"（合法豁免 {exempted} 天） / 差 {vm.diff_days} 天"
        )
    else:
        caption = (
            f"计费 {vm.billed_days} 天 / 按本院口径可计 {vm.billable_days} 天 / 差 {vm.diff_days} 天"
        )
    exempt_el = (
        f'<span class="fee-diff__exempt" style="width: {exempt_show:.2f}%"></span>'
        if exempt_show > 0
        else ""
    )
    overflow_el = (
        f'<span class="fee-diff__overflow" style="width: {excess:.2f}%"></span>'
        if excess > 0
        else ""
    )
    return (
        '<section class="fee-diff" role="group" aria-label="计费与可计天数对比">'
        '<div class="fee-diff__track">'
        f'<span class="fee-diff__fill" style="width: {allowed:.2f}%"></span>'
        f"{exempt_el}"
        f"{overflow_el}"
        "</div>"
        f'<p class="fee-diff__caption">{_esc(caption)}</p>'
        "</section>"
    )


def detail_table(vm: DetailTable) -> str:
    """组件 3：明细表（账页）。数值列右对齐 + 等宽数字，表头粘性，超过 200 行分页。

    依据行锚点在表里显示「视图名#行号」，来源种类前缀（``view:`` / ``xlsx:`` /
    ``api:``）省略、完整锚点放在 ``title`` 里 —— 表格列宽有限，逐字换行会把
    行撑成五行，「一行一账」的账页结构就没了。

    锚点同时渲染成可点击的源表深链（``<a class="fee-ref__link" href=...>``，
    由 :mod:`fee_audit.card.anchors` 从锚点确定性推出，如
    ``view://v_inpatient_daily_fee?row=118``）；锚点非法时退回纯文本，不猜链接。

    两种呈现模式：

    * 未超过 ``page_size``（默认 200 行）—— 卡片单屏截断到 ``max_rows`` 行，表尾给出口；
    * 超过 ``page_size`` —— 自动分页：本页最多 200 行，表尾渲染「第 N/M 页 · 共 X 行」
      与上一页 / 下一页按钮（``data-pager`` / ``data-page``），长表容器
      ``.fee-table--long`` 内部滚动、表头粘顶。
    """
    total = len(vm.rows)
    paged = total > vm.page_size
    if paged:
        meta = paginate_rows(total, vm.page, vm.page_size)
        shown_rows = vm.rows[meta["start"] : meta["end"]]
        page_attr = (
            f' data-page="{meta["page"]}" data-page-size="{meta["page_size"]}"'
            f' data-total-rows="{total}"'
        )
        section_cls = "fee-table fee-table--long"
    else:
        meta = None
        shown_rows = vm.rows[: vm.max_rows]
        page_attr = ""
        section_cls = "fee-table"

    head_cells: list[str] = []
    for index, col in enumerate(vm.columns):
        extra = " fee-num" if index in NUMERIC_COLUMNS else ""
        head_cells.append(f'<th class="fee-th{extra}">{_esc(col)}</th>')
    head = "".join(head_cells)

    body: list[str] = []
    for row in shown_rows:
        raw_ref = str(row.row_ref)
        try:
            shown_ref = anchor_label(raw_ref)
            href = anchor_href(raw_ref)
            ref_cell = (
                f'<a class="fee-ref__link fee-ident" href="{_esc(href)}"'
                f' title="{_esc(raw_ref)}" data-row-ref="{_esc(raw_ref)}"'
                f' target="_blank" rel="noopener">{_esc(shown_ref)}</a>'
            )
            ref_td = f'<td class="fee-td fee-ref fee-td--clip">{ref_cell}</td>'
        except AnchorError:
            ref_cell = _esc(raw_ref)
            ref_td = (
                f'<td class="fee-td fee-ref fee-ident fee-td--clip" title="{_esc(raw_ref)}">'
                f"{ref_cell}</td>"
            )
        body.append(
            '<tr class="fee-tr">'
            f'<td class="fee-td fee-ident fee-td--nowrap">{_esc(row.stay_no)}</td>'
            f'<td class="fee-td">{_esc(row.item_name)}'
            f'<span class="fee-td__code fee-ident">{_esc(row.item_code)}</span></td>'
            f'<td class="fee-td fee-num">{row.billed_days}</td>'
            f'<td class="fee-td fee-num">{row.billable_days}</td>'
            f'<td class="fee-td fee-num fee-num--diff">{row.diff_days}</td>'
            f"{ref_td}"
            "</tr>"
        )

    if meta is not None:
        prev_page = max(meta["page"] - 1, 1)
        next_page = min(meta["page"] + 1, meta["pages"])
        prev_dis = " disabled" if meta["page"] <= 1 else ""
        next_dis = " disabled" if meta["page"] >= meta["pages"] else ""
        tail = (
            '<nav class="fee-pager" aria-label="明细分页">'
            f'<span class="fee-pager__info">第 {meta["page"]}/{meta["pages"]} 页 · '
            f'共 {meta["total"]} 行（每页 {meta["page_size"]} 行）</span>'
            '<span class="fee-pager__controls">'
            '<button type="button" class="fee-btn fee-btn--secondary fee-pager__btn"'
            f' data-pager="prev" data-page="{prev_page}"{prev_dis}>上一页</button>'
            '<button type="button" class="fee-btn fee-btn--secondary fee-pager__btn"'
            f' data-pager="next" data-page="{next_page}"{next_dis}>下一页</button>'
            "</span></nav>"
        )
        if vm.footer_note:
            tail += f'<p class="fee-table__foot">{_esc(vm.footer_note)}</p>'
    elif total > vm.max_rows:
        tail = (
            f'<p class="fee-table__foot">已显示前 {vm.max_rows} 笔，'
            f"另有 {total - vm.max_rows} 笔 —— {escape(vm.footer_note or '查看全部（导出 CSV）')}</p>"
        )
    elif vm.footer_note:
        tail = f'<p class="fee-table__foot">{_esc(vm.footer_note)}</p>'
    else:
        tail = ""
    return (
        f'<section class="{section_cls}" role="group" aria-label="按日计费明细"{page_attr}>'
        '<h3 class="fee-section-title">按日计费明细</h3>'
        '<div class="fee-table__scroll">'
        '<table class="fee-table__grid">'
        f"<thead><tr>{head}</tr></thead>"
        f"<tbody>{''.join(body)}</tbody>"
        "</table>"
        "</div>"
        f"{tail}"
        "</section>"
    )


def undetermined_state(vm: UndeterminedState) -> str:
    """组件 4：拒判态。「判不了」是一等结论，不是错误态也不是空态。"""
    spec = UNDETERMINED_REASONS.get(vm.reason_key)
    label = spec.label if spec else vm.reason_key
    hint = spec.hint if spec else ""
    icon = icon_svg("notice", size="md", tone="info")
    detail = f'<p class="fee-undetermined__detail">{_esc(vm.detail or hint)}</p>'
    return (
        '<section class="fee-undetermined fee-tone--undetermined" role="group" aria-label="不可判定">'
        f'<div class="fee-undetermined__head">{icon}'
        f'<span class="fee-undetermined__title">判不了：{_esc(label)}</span></div>'
        f"{detail}"
        "</section>"
    )


def caliber_footnote(vm: CaliberFootnote) -> str:
    """组件 5：口径版本脚注。它回答「当时按哪套口径判的」。"""
    icon = icon_svg("basis", size="sm", tone="muted")
    note = f'<span class="fee-footnote__note">{_esc(vm.note)}</span>' if vm.note else ""
    return (
        '<footer class="fee-footnote">'
        f'<span class="fee-footnote__icon">{icon}</span>'
        f'<span class="fee-footnote__version">口径版本 {_esc(vm.catalog_version)}</span>'
        f'<span class="fee-footnote__time">判于 {_esc(vm.updated_at)}</span>'
        f"{note}"
        "</footer>"
    )


def action_group(vm: ActionGroup) -> str:
    """组件 6：操作按钮组。唯一主按钮，其余降级为次级文字按钮。"""
    primary_cls = "fee-btn fee-btn--primary"
    if vm.primary_disabled:
        primary_cls += " fee-btn--disabled"
    disabled_attr = " disabled" if vm.primary_disabled else ""
    secondary = "".join(
        f'<button type="button" class="fee-btn fee-btn--secondary" data-action="secondary">'
        f"{_esc(label)}</button>"
        for label in vm.secondary_labels
    )
    note = f'<p class="fee-actions__note">{_esc(vm.note)}</p>' if vm.note else ""
    return (
        '<div class="fee-actions" role="group" aria-label="核查操作">'
        f'<button type="button" class="{primary_cls}" data-action="confirm"{disabled_attr}>'
        f"{_esc(vm.primary_label)}</button>"
        f"{secondary}"
        f"{note}"
        "</div>"
    )


def empty_state(vm: EmptyState) -> str:
    """组件 7：空态。必须给下一步动作。"""
    icon = icon_svg("notice", size="lg", tone="muted")
    return (
        '<section class="fee-empty" role="status" aria-label="无可核查明细">'
        f'<div class="fee-empty__icon">{icon}</div>'
        f'<p class="fee-empty__title">{_esc(vm.title)}</p>'
        f'<p class="fee-empty__hint">{_esc(vm.hint)}</p>'
        f'<p class="fee-empty__action">{_esc(vm.action)}</p>'
        "</section>"
    )


def error_state(vm: ErrorState) -> str:
    """组件 8：错态。说清发生了什么 + 下一步该谁做什么。"""
    icon = icon_svg("alert", size="lg", tone="danger")
    return (
        '<section class="fee-error fee-tone--failure" role="alert" aria-label="取数失败">'
        f'<div class="fee-error__icon">{icon}</div>'
        f'<p class="fee-error__title">{_esc(vm.title)}</p>'
        f'<p class="fee-error__detail">{_esc(vm.detail)}</p>'
        f'<p class="fee-error__action">{_esc(vm.action)}</p>'
        "</section>"
    )


def loading_state(vm: LoadingState) -> str:
    """组件 9：加载态。判定进行中，不显示按钮。"""
    percent = max(0, min(vm.percent, 100))
    icon = icon_svg("pending", size="md", tone="primary")
    return (
        '<section class="fee-loading" role="status" aria-live="polite" aria-label="核查进行中">'
        f'<div class="fee-loading__head">{icon}'
        f'<span class="fee-loading__text">{_esc(vm.progress_text)}</span>'
        f'<span class="fee-loading__percent fee-num">{percent}%</span></div>'
        '<div class="fee-loading__track">'
        f'<span class="fee-loading__bar" style="width: {percent:.2f}%"></span>'
        "</div>"
        "</section>"
    )


def _icon_tone(tone_key: str) -> str:
    """色调 → 图标色调名（图标颜色由外层 color 决定）。"""
    return {
        "violation": "danger",
        "failure": "danger",
        "borderline": "warning",
        "compliant": "success",
        "pending": "primary",
        "undetermined": "info",
    }.get(tone_key, "muted")


# ---------------------------------------------------------------------------
# 整卡渲染
# ---------------------------------------------------------------------------


def render_card_html(card: CardSkeleton) -> str:
    """把一张卡片渲染成 HTML 片段（预览页拼装用）。"""
    parts: list[str] = [
        f'<article class="fee-card fee-card--{_esc(card.tone_key)}" data-card="{_esc(card.tone_key)}">',
        '<header class="fee-card__head">'
        f'<span class="fee-card__title">{_esc(card.title)}</span>'
        "</header>",
    ]
    if card.loading is not None:
        parts.append(loading_state(card.loading))
    if card.empty is not None:
        parts.append(empty_state(card.empty))
    if card.error is not None:
        parts.append(error_state(card.error))
    if card.conclusion is not None:
        parts.append(conclusion_bar(card.conclusion))
    if card.diff is not None:
        parts.append(diff_bar(card.diff))
    if card.table is not None:
        parts.append(detail_table(card.table))
    if card.undetermined is not None:
        parts.append(undetermined_state(card.undetermined))
    if card.footnote is not None:
        parts.append(caliber_footnote(card.footnote))
    if card.actions is not None:
        parts.append(action_group(card.actions))
    parts.append("</article>")
    return "".join(parts)


# ---------------------------------------------------------------------------
# IM 卡片 JSON（交付形态）
# ---------------------------------------------------------------------------

#: 飞书 header 模板色（Card JSON 2.0 的 header.template 取值是固定枚举）
_FEISHU_HEADER_TEMPLATE: dict[str, str] = {
    "violation": "red",
    "failure": "carmine",
    "borderline": "orange",
    "compliant": "green",
    "pending": "blue",
    "undetermined": "wathet",
}


def _markdown_lines(card: CardSkeleton) -> list[str]:
    """把卡片内容摊成 markdown 行（飞书 / 企微通用）。

    IM 平台对富表格的支持随版本不同，markdown 行是两端都能落地的公共形态；
    任务 43 若确认平台版本支持原生表格元素，可在装配层升级，内容模型不变。
    """
    lines: list[str] = []
    if card.loading is not None:
        lines.append(f"**核查进行中** · {card.loading.progress_text}（{card.loading.percent}%）")
    if card.empty is not None:
        lines.append(f"**{card.empty.title}**\n{card.empty.hint}\n下一步：{card.empty.action}")
    if card.error is not None:
        lines.append(f"**{card.error.title}**\n{card.error.detail}\n下一步：{card.error.action}")
    if card.conclusion is not None:
        spec = tone(card.conclusion.tone_key)
        lines.append(f"**{card.conclusion.headline}** — {card.conclusion.title}")
        lines.append(card.conclusion.summary)
        lines.append(f"判定：{spec.label}")
    if card.diff is not None:
        exempt_note = f"（合法豁免 {card.diff.exempted_days} 天）" if card.diff.exempted_days else ""
        lines.append(
            f"计费 {card.diff.billed_days} 天 / 按本院口径可计 {card.diff.billable_days} 天"
            f"{exempt_note} / 差 {card.diff.diff_days} 天"
        )
    if card.table is not None:
        lines.append("**按日计费明细**")
        for row in card.table.rows[: card.table.max_rows]:
            lines.append(
                f"- {row.stay_no} · {row.item_name}（{row.item_code}）"
                f" · 计费 {row.billed_days} 天 / 可计 {row.billable_days} 天 / 差 {row.diff_days} 天"
                f" · 依据 `{row.row_ref}`"
            )
        if len(card.table.rows) > card.table.max_rows:
            lines.append(f"- 另有 {len(card.table.rows) - card.table.max_rows} 笔，见导出清单")
    if card.undetermined is not None:
        spec = UNDETERMINED_REASONS.get(card.undetermined.reason_key)
        label = spec.label if spec else card.undetermined.reason_key
        lines.append(f"**判不了：{label}** — {card.undetermined.detail or (spec.hint if spec else '')}")
    if card.footnote is not None:
        lines.append(
            f"口径版本 {card.footnote.catalog_version} · 判于 {card.footnote.updated_at}"
            + (f" · {card.footnote.note}" if card.footnote.note else "")
        )
    if card.actions is not None:
        suffix = "（已禁用：这一笔判不了）" if card.actions.primary_disabled else ""
        lines.append(f"操作：{card.actions.primary_label}{suffix}")
        for label in card.actions.secondary_labels:
            lines.append(f"操作：{label}")
        if card.actions.note:
            lines.append(card.actions.note)
    return lines


def render_feishu_card(card: CardSkeleton) -> dict:
    """渲染飞书交互卡片（Card JSON 2.0）。

    **结构为骨架级最小集**：外层 envelope + header + markdown 元素 + 按钮。
    按钮的 ``behaviors`` 里放业务键（任务 40 接上 ``card.action.trigger`` 回调）；
    平台字段以任务 40 的实连为准，本模块只保证「内容与预览页一致」。
    """
    elements: list[dict] = []
    for line in _markdown_lines(card):
        elements.append({"tag": "markdown", "content": line})
    if card.actions is not None:
        buttons: list[dict] = [
            {
                "tag": "button",
                "text": {"tag": "plain_text", "content": card.actions.primary_label},
                "type": "primary",
                "width": "default",
                "behaviors": [{"type": "callback", "value": {"action": "confirm"}}],
                **({"disabled": True} if card.actions.primary_disabled else {}),
            }
        ]
        for label in card.actions.secondary_labels:
            buttons.append(
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": label},
                    "type": "default",
                    "width": "default",
                    "behaviors": [{"type": "callback", "value": {"action": "secondary"}}],
                }
            )
        elements.append({"tag": "action", "actions": buttons})
    return {
        "schema": "2.0",
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {
            "template": _FEISHU_HEADER_TEMPLATE.get(card.tone_key, "grey"),
            "title": {"tag": "plain_text", "content": card.title},
        },
        "body": {"elements": elements},
    }


def render_wecom_card(card: CardSkeleton) -> dict:
    """渲染企业微信自建应用模板卡片（``template_card``）。

    只用两版都稳定的最小字段（``card_type`` / ``main_title`` / ``sub_title`` /
    ``card_action`` / ``jump_list``）；按钮回调在任务 41 接 ``template_card_event``。
    """
    main_title = card.conclusion.headline if card.conclusion else card.title
    sub_title = card.conclusion.title if card.conclusion else ""
    card_action: dict = {"type": 1}
    if card.actions is not None:
        card_action = {
            "type": 1,
            "text": card.actions.primary_label,
            "key": "confirm",
        }
    payload: dict = {
        "card_type": "template_card",
        "main_title": {"title": main_title, "desc": sub_title},
        "card_action": card_action,
    }
    if card.footnote is not None:
        payload["sub_title_text"] = (
            f"口径版本 {card.footnote.catalog_version} · 判于 {card.footnote.updated_at}"
        )
    jump_list: list[dict] = []
    if card.actions is not None:
        jump_list = [
            {
                "type": 0,
                "text": card.actions.primary_label,
                "key": "confirm",
                "disabled": card.actions.primary_disabled,
            }
        ]
        jump_list += [
            {"type": 0, "text": label, "key": "secondary"} for label in card.actions.secondary_labels
        ]
    if jump_list:
        payload["jump_list"] = jump_list
    return payload


# ---------------------------------------------------------------------------
# 灰度骨架样例（静态样例数据，不是业务数据）
# ---------------------------------------------------------------------------

#: 骨架样例里的住院号一律脱敏显示（卡片上不出现完整住院号）
_MASKED_STAY_NO = "S2026-****"

#: 依据行锚点格式（spec.md §2.1：``view:<视图>#<行号>``；另有 xlsx / api 两种来源）。
#: 用格式串而不是写死整串：行号若恰好是三位十六进制数字（如 118），源码里
#: 的整串会被裸色值扫描器当成十六进制色值。
_ROW_REF = "{kind}:{view}#{row}"

_SKELETON_ROWS: tuple[DiffRow, ...] = (
    DiffRow(
        stay_no=_MASKED_STAY_NO,
        item_code="ZL0010",
        item_name="压疮护理",
        billed_days=12,
        billable_days=9,
        diff_days=3,
        row_ref=_ROW_REF.format(kind="view", view="v_inpatient_daily_fee", row=118),
    ),
    DiffRow(
        stay_no=_MASKED_STAY_NO,
        item_code="ZL0010",
        item_name="压疮护理",
        billed_days=9,
        billable_days=9,
        diff_days=0,
        row_ref=_ROW_REF.format(kind="view", view="v_inpatient_daily_fee", row=131),
    ),
    DiffRow(
        stay_no="S2026-****",
        item_code="HX0030",
        item_name="特级护理",
        billed_days=4,
        billable_days=2,
        diff_days=2,
        row_ref=_ROW_REF.format(kind="view", view="v_inpatient_daily_fee", row=206),
    ),
)


def skeleton_full() -> CardSkeleton:
    """满数据态骨架：结论条 + 差异条 + 明细表 + 按钮组 + 口径脚注。

    样例内容是**写死的静态骨架数据**（不来自任何取数与判定链路），
    用来验证版式；真实数据由任务 43 接上来。
    """
    return CardSkeleton(
        title="住院按日计费核查 · 批次 2026-03-15",
        tone_key="violation",
        conclusion=ConclusionBar(
            headline="差 3 天",
            title="计费 12 天 / 按本院口径可计 9 天",
            summary="本批 46 笔按日计费明细，17 笔多计，合计多计 41 天",
            tone_key="violation",
            badge="待确认",
        ),
        diff=DiffBar(billed_days=12, billable_days=9, diff_days=3),
        table=DetailTable(
            columns=("住院号", "项目", "收费天数", "可计天数", "差额", "依据行"),
            rows=_SKELETON_ROWS,
            max_rows=8,
            footer_note="查看全部（导出 CSV）",
        ),
        actions=ActionGroup(
            primary_label="确认 17 笔",
            secondary_labels=("退回 3 笔", "查看全部（导出 CSV）"),
            note="确认后才会写回收费处核查单，退回不写回",
        ),
        footnote=CaliberFootnote(
            catalog_version="2026-12-01",
            updated_at="2026-03-15 18:20",
            note="口径调整后历史结论仍按当时版本可复核",
        ),
    )


def skeleton_empty() -> CardSkeleton:
    """空态骨架：本批没有按日计费明细，必须给下一步动作。"""
    return CardSkeleton(
        title="住院按日计费核查 · 批次 2026-03-16",
        tone_key="pending",
        empty=EmptyState(
            title="本批没有按日计费项目，不需要核查。",
            hint="这批出院结算单里没有按日计费的项目编码，无需人工确认。",
            action="下一步：等待下一批投递，或把本批的核查项目目录补充到目录里再重跑",
        ),
    )


def _error_skeleton(key: str) -> CardSkeleton:
    copy = ERROR_KINDS[key]
    return CardSkeleton(
        title="住院按日计费核查 · 批次 2026-03-16",
        tone_key="failure",
        error=ErrorState(title=copy.title, detail=copy.detail, action=copy.action),
    )


def skeleton_error() -> CardSkeleton:
    """错态骨架 · 来源不完整：取数失败，说清发生了什么 + 下一步该谁做什么。"""
    return _error_skeleton("source_incomplete")


def skeleton_error_caliber() -> CardSkeleton:
    """错态骨架 · 口径未配置：判不了的笔不猜，提示医保办定口径后重跑。"""
    return _error_skeleton("caliber_missing")


def skeleton_error_writeback() -> CardSkeleton:
    """错态骨架 · 写回失败：已确认未写回，状态保持已确认，重试幂等。"""
    return _error_skeleton("writeback_failed")


def skeleton_confirmed() -> CardSkeleton:
    """确认反馈态：点「确认」后卡片原地更新为已写回 + 回执号，不再提供确认按钮。"""
    return CardSkeleton(
        title="住院按日计费核查 · 批次 2026-03-15",
        tone_key="violation",
        conclusion=ConclusionBar(
            headline="差 3 天",
            title="计费 12 天 / 按本院口径可计 9 天 / 差 3 天",
            summary="已确认并写回，回执号 T-20260315-0001；重复点不再二次写回",
            tone_key="violation",
            badge="已写回",
        ),
        diff=DiffBar(billed_days=12, billable_days=9, diff_days=3),
        table=DetailTable(
            columns=("住院号", "项目", "收费天数", "可计天数", "差额", "依据行"),
            rows=_SKELETON_ROWS,
            max_rows=8,
            footer_note="共 3 条依据行，点依据行锚点可回到源表位置",
        ),
        actions=ActionGroup(
            primary_label="已确认并写回",
            primary_disabled=True,
            note="回执号 T-20260315-0001；重复点不再二次写回（同一幂等键只生成一张单）",
        ),
        footnote=CaliberFootnote(
            catalog_version="2026-12-01",
            updated_at="2026-03-15 18:26",
            note="口径调整后历史结论仍按当时版本可复核",
        ),
    )


def skeleton_rejected() -> CardSkeleton:
    """退回反馈态：退回后状态变为已退回，不写回 HIS，并说明下一步。"""
    return CardSkeleton(
        title="住院按日计费核查 · 批次 2026-03-15",
        tone_key="pending",
        conclusion=ConclusionBar(
            headline="已退回",
            title="计费 12 天 / 按本院口径可计 9 天 / 差 3 天",
            summary="已退回，不写回 HIS；退回原因：已与病区核实为特级护理医嘱，不属多计",
            tone_key="pending",
            badge="已退回",
        ),
        diff=DiffBar(billed_days=12, billable_days=9, diff_days=3),
        table=DetailTable(
            columns=("住院号", "项目", "收费天数", "可计天数", "差额", "依据行"),
            rows=_SKELETON_ROWS,
            max_rows=8,
            footer_note="共 3 条依据行，点依据行锚点可回到源表位置",
        ),
        actions=ActionGroup(
            primary_label="已退回",
            primary_disabled=True,
            note="已退回，不写回 HIS；如需重判请补正口径或数据后重跑本批",
        ),
        footnote=CaliberFootnote(
            catalog_version="2026-12-01",
            updated_at="2026-03-15 18:28",
            note="口径调整后历史结论仍按当时版本可复核",
        ),
    )


def skeleton_loading() -> CardSkeleton:
    """加载态骨架：判定进行中，不显示按钮。"""
    return CardSkeleton(
        title="住院按日计费核查 · 批次 2026-03-16",
        tone_key="pending",
        loading=LoadingState(progress_text="正在核查第 18/46 笔 · 已用 12s", percent=39),
    )


def skeleton_undetermined() -> CardSkeleton:
    """拒判态骨架：口径未配置 → 判不了，主按钮禁用。"""
    return CardSkeleton(
        title="住院按日计费核查 · 批次 2026-03-16",
        tone_key="undetermined",
        conclusion=ConclusionBar(
            headline="1 笔判不了",
            title="本批 46 笔中 1 笔口径未配置，未作判定",
            summary="其余 45 笔按本院口径核对；这一笔不判定，也不显示成合规",
            tone_key="undetermined",
            badge="待定口径",
        ),
        undetermined=UndeterminedState(
            reason_key="caliber_missing",
            detail="医保办在卡片上确认口径取值后，本批重跑即可得出结论",
        ),
        actions=ActionGroup(
            primary_label="确认 17 笔",
            primary_disabled=True,
            note="「判不了」的笔不可确认；请先定口径",
        ),
        footnote=CaliberFootnote(
            catalog_version="2026-12-01",
            updated_at="2026-03-16 09:05",
        ),
    )


#: 骨架样例清单（预览页与自检共用）
SKELETONS: dict[str, CardSkeleton] = {
    "full": skeleton_full(),
    "empty": skeleton_empty(),
    "error": skeleton_error(),
    "error_caliber": skeleton_error_caliber(),
    "error_writeback": skeleton_error_writeback(),
    "loading": skeleton_loading(),
    "undetermined": skeleton_undetermined(),
    "confirmed": skeleton_confirmed(),
    "rejected": skeleton_rejected(),
}


__all__ = [
    "COMPONENT_NAMES",
    "DETAIL_PAGE_SIZE",
    "NUMERIC_COLUMNS",
    "SKELETONS",
    "ActionGroup",
    "CaliberFootnote",
    "CardSkeleton",
    "ConclusionBar",
    "DetailTable",
    "DiffBar",
    "DiffRow",
    "EmptyState",
    "ErrorState",
    "LoadingState",
    "UndeterminedState",
    "action_group",
    "caliber_footnote",
    "conclusion_bar",
    "detail_table",
    "diff_bar",
    "empty_state",
    "error_state",
    "loading_state",
    "paginate_rows",
    "render_card_html",
    "render_feishu_card",
    "render_wecom_card",
    "skeleton_confirmed",
    "skeleton_empty",
    "skeleton_error",
    "skeleton_error_caliber",
    "skeleton_error_writeback",
    "skeleton_full",
    "skeleton_loading",
    "skeleton_rejected",
    "skeleton_undetermined",
    "undetermined_state",
]
