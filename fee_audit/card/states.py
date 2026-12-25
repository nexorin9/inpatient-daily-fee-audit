"""卡片七态文案与令牌取值（卡片骨架层）。

一张 IM 卡片上，用户可能看到的不是「有数据」那一种样子：判定进行中、这一批
没有可核查的明细、取数失败、拒判笔的按钮要禁用 —— 这些都是**一等状态**，
骨架阶段先把它们的文案与令牌取值写死在这里，业务代码只按状态名取文案，
不自己临时编一句话（编出来的文案在卡片上会前后不一致）。

七态（口径见 ``docs/DESIGN.md`` 第八节）：

===============  ========================================================
状态名           卡片上看到什么
===============  ========================================================
default          结论条 + 明细表 + 按钮组；待确认态用 pending 徽标
hover            按钮底色变浅一档（--duration-2，180ms）
active           按钮下移 1px、阴影收紧（--duration-1，120ms）
focus_visible    2px 实心焦点环 + 2px 偏移（禁止 outline: none 了事）
disabled         次级按钮灰化；**拒判笔的「确认」永远禁用**
loading          「正在核查第 18/46 笔 · 已用 12s」+ 细进度条，不显示按钮
empty_error      空态给下一步动作；错态说清发生了什么 + 下一步该谁做什么
===============  ========================================================

另有两组枚举：

* **判定色调**（违规 / 临界 / 合规 / 待确认 / 判不了 / 失败）→ 语义色 + 图标；
* **拒判原因分类**（口径未配置 / 缺科室归属 / 实体绑定歧义 / 来源部分缺失）。

「判不了」（undetermined）是**一等结论**，不是「合规」的同义词，也不是错误态：
它的色调是 info，文案里必须出现「判不了」三字 —— 禁止显示成合规。

本模块**不依赖任何判定逻辑**，只描述「长什么样」。
"""

from __future__ import annotations

from dataclasses import dataclass, field

#: 七态的固定顺序（渲染与自检都按这个顺序，避免各处另排一套）
SEVEN_STATE_ORDER: tuple[str, ...] = (
    "default",
    "hover",
    "active",
    "focus_visible",
    "disabled",
    "loading",
    "empty_error",
)


@dataclass(frozen=True)
class StateSpec:
    """一个交互/呈现状态的完整描述。

    :param name: 状态名（``SEVEN_STATE_ORDER`` 之一）
    :param label: 中文名（预览页与文档用）
    :param copy: 卡片上实际出现的文案方向
    :param tone: 色调名，见 :data:`TONES`
    :param icon: 图标语义，见 ``fee_audit.card.icons.ICON_ROLE``
    :param token_names: 该状态用到的**令牌名**（不是色值）
    :param interaction: 交互说明（预览页样张表的第三列）
    """

    name: str
    label: str
    copy: str
    tone: str
    icon: str
    token_names: tuple[str, ...]
    interaction: str


#: 七态定义。令牌名逐个可解析（``fee_audit.card.tokens.token`` 取得到）。
STATES: dict[str, StateSpec] = {
    "default": StateSpec(
        name="default",
        label="默认",
        copy="结论条 + 明细表 + 按钮组；待确认态用时钟徽标",
        tone="pending",
        icon="pending",
        token_names=(
            "color.surface",
            "color.text",
            "color.text-secondary",
            "color.primary",
            "radius.md",
            "duration.1",
        ),
        interaction="卡片常态；主按钮唯一（确认），其余降级为次级文字按钮",
    ),
    "hover": StateSpec(
        name="hover",
        label="悬停",
        copy="按钮底色变浅一档（180ms），卡片本身不悬停",
        tone="primary",
        icon="pending",
        token_names=("color.primary-hover", "duration.2", "ease.in-out"),
        interaction="指针进入按钮即触发；用 --duration-2 过渡",
    ),
    "active": StateSpec(
        name="active",
        label="按下",
        copy="按钮下移 1px、阴影收紧（120ms）",
        tone="primary",
        icon="pending",
        token_names=("color.primary-active", "motion.press-offset", "duration.1", "shadow.1"),
        interaction="按下瞬间；位移不超过 --motion-press-offset",
    ),
    "focus_visible": StateSpec(
        name="focus_visible",
        label="焦点可见",
        copy="2px 实心焦点环 + 2px 偏移",
        tone="primary",
        icon="pending",
        token_names=("color.ring", "radius.sm"),
        interaction="键盘 Tab 可见；禁止用 outline: none 了事",
    ),
    "disabled": StateSpec(
        name="disabled",
        label="禁用",
        copy="次级按钮灰化；拒判笔的「确认」按钮永远禁用",
        tone="muted",
        icon="notice",
        token_names=(
            "color.text-placeholder",
            "color.surface-subtle",
            "color.border",
        ),
        interaction="不可点击；用于「判不了」的笔与未完成的批次",
    ),
    "loading": StateSpec(
        name="loading",
        label="加载",
        copy="正在核查第 18/46 笔 · 已用 12s + 细进度条；不显示按钮",
        tone="primary",
        icon="pending",
        token_names=(
            "color.bar-track",
            "color.bar-fill",
            "color.text-secondary",
            "duration.3",
        ),
        interaction="投递后判定进行中；结果出来前不给确认入口",
    ),
    "empty_error": StateSpec(
        name="empty_error",
        label="空与错",
        copy="空态：本批没有按日计费项目；错态：取数失败，本批暂不出结论",
        tone="info",
        icon="notice",
        token_names=(
            "color.info",
            "color.info-subtle",
            "color.info-border",
            "color.info-text",
            "color.surface",
            "color.border",
        ),
        interaction="空态与错态各给下一步动作；错态说清该谁做什么",
    ),
}


@dataclass(frozen=True)
class ToneSpec:
    """一种判定色调的完整描述。

    :param key: 色调键
    :param label: 中文名
    :param color: 主色令牌名
    :param bg: 淡底令牌名
    :param border: 描边令牌名
    :param text: 落在淡底上的前景色令牌名
    :param icon: 图标语义
    :param headline: 卡片结论条的主文案方向
    """

    key: str
    label: str
    color: str
    bg: str
    border: str
    text: str
    icon: str
    headline: str


#: 判定色调 → 语义色 / 图标 / 文案方向（口径见 docs/DESIGN.md 第五节）
TONES: dict[str, ToneSpec] = {
    "violation": ToneSpec(
        key="violation",
        label="违规（多计）",
        color="color.danger",
        bg="color.danger-subtle",
        border="color.danger-border",
        text="color.danger-text",
        icon="alert",
        headline="计费 12 天 / 按本院口径可计 9 天 / 差 3 天",
    ),
    "borderline": ToneSpec(
        key="borderline",
        label="临界（差 1 天）",
        color="color.warning",
        bg="color.warning-subtle",
        border="color.warning-border",
        text="color.warning-text",
        icon="warning",
        headline="差 1 天 · 临界，请复核",
    ),
    "compliant": ToneSpec(
        key="compliant",
        label="合规",
        color="color.success",
        bg="color.success-subtle",
        border="color.success-border",
        text="color.success-text",
        icon="confirm",
        headline="本院口径内，未发现多计",
    ),
    "pending": ToneSpec(
        key="pending",
        label="待确认",
        color="color.primary",
        bg="color.primary-subtle",
        border="color.primary-border",
        text="color.primary",
        icon="pending",
        headline="等待医保办确认",
    ),
    "undetermined": ToneSpec(
        key="undetermined",
        label="判不了（不可判定）",
        color="color.info",
        bg="color.info-subtle",
        border="color.info-border",
        text="color.info-text",
        icon="notice",
        headline="判不了：口径未配置 —— 需要医保办先定口径",
    ),
    "failure": ToneSpec(
        key="failure",
        label="失败 / 来源不完整",
        color="color.danger",
        bg="color.danger-subtle",
        border="color.danger-border",
        text="color.danger-text",
        icon="alert",
        headline="取数失败：本批暂不出结论",
    ),
}


@dataclass(frozen=True)
class ReasonSpec:
    """拒判原因分类。

    「判不了」必须说清是哪一类判不了 —— 卡片上要能据此提示补什么数据。
    """

    key: str
    label: str
    hint: str


#: 拒判原因分类（口径见 spec.md §3.1）
UNDETERMINED_REASONS: dict[str, ReasonSpec] = {
    "caliber_missing": ReasonSpec(
        key="caliber_missing",
        label="口径未配置",
        hint="本院「转科当日 / 出院当日 / 手术日是否计入按日计费天数」取值未配置，请医保办在卡片上定口径后写回新版本",
    ),
    "dept_missing": ReasonSpec(
        key="dept_missing",
        label="缺少科室归属字段",
        hint="费用明细没有科室列，或该笔在两个科室间归属歧义，请信息科补科室归属字段",
    ),
    "entity_ambiguous": ReasonSpec(
        key="entity_ambiguous",
        label="实体绑定歧义",
        hint="住院号存在复用，同号不同住院起止时间无法自动归一，请信息科人工裁定",
    ),
    "source_partial": ReasonSpec(
        key="source_partial",
        label="来源部分缺失",
        hint="本批取数只取到部分来源，本批暂不出结论，请信息科核对视图与投递目录",
    ),
}


@dataclass(frozen=True)
class StateTable:
    """七态汇总表（预览页与文档共用一份，不各写一套）。"""

    rows: tuple[StateSpec, ...] = field(default=tuple(STATES[name] for name in SEVEN_STATE_ORDER))


@dataclass(frozen=True)
class ErrorCopy:
    """错误态文案：说清发生了什么（title / detail）+ 下一步谁做什么（action）。

    三类错误各有可执行提示，不只是一句「出错了」：
    来源不完整、口径未配置、写回失败。
    """

    key: str
    label: str
    title: str
    detail: str
    action: str


#: 错误态三类（任务 44）：每类都有可执行下一步
ERROR_KINDS: dict[str, ErrorCopy] = {
    "source_incomplete": ErrorCopy(
        key="source_incomplete",
        label="来源不完整",
        title="取数失败：视图 v_inpatient_daily_fee 字段不匹配（缺 fee_date）。",
        detail="本批暂不出结论，避免按缺列的表凑出一批错误核查单；判不了的笔不会显示成合规。",
        action="下一步：信息科按目录改视图字段映射后重跑；缺失列清单已在本批日志里",
    ),
    "caliber_missing": ErrorCopy(
        key="caliber_missing",
        label="口径未配置",
        title="口径未配置：转科当日 / 出院当日 / 手术日 是否计入按日计费天数未设定。",
        detail="依赖口径的笔一律判不了（不猜、不显示成合规）；其余已出结论的笔不受影响，可先确认。",
        action="下一步：医保办在目录里设定口径并写回新版本后重跑本批；已写回的结论按当时口径可复核",
    ),
    "writeback_failed": ErrorCopy(
        key="writeback_failed",
        label="写回失败",
        title="写回失败：收费处核查单接口超时（已重试 3 次）。",
        detail="这笔已确认，但写回未成功，状态保持「已确认」；同一幂等键重试不会生成第二张核查单。",
        action="下一步：稍后重新确认（或让信息科检查 HIS 写回接口与 CF_HIS_TOKEN 是否有效）",
    ),
}


def state(name: str) -> StateSpec:
    """按状态名取状态描述。

    >>> state("focus_visible").label
    '焦点可见'

    取不到时抛 ``KeyError``，不返回默认值 —— 状态缺失是骨架问题，
    静默兜底会让卡片渲染出一个没人察觉的空态。
    """
    if name not in STATES:
        raise KeyError(f"没有这个状态：{name!r}（可选：{', '.join(SEVEN_STATE_ORDER)}）")
    return STATES[name]


def tone(key: str) -> ToneSpec:
    """按色调键取色调描述。

    >>> tone("violation").color
    'color.danger'
    """
    if key not in TONES:
        raise KeyError(f"没有这个色调：{key!r}（可选：{', '.join(sorted(TONES))}）")
    return TONES[key]


def reason(key: str) -> ReasonSpec:
    """按拒判原因键取原因描述。"""
    if key not in UNDETERMINED_REASONS:
        raise KeyError(f"没有这个拒判原因：{key!r}（可选：{', '.join(sorted(UNDETERMINED_REASONS))}）")
    return UNDETERMINED_REASONS[key]


def token_names_of(name: str) -> tuple[str, ...]:
    """取一个状态用到的全部令牌名（自检与预览页用）。"""
    return state(name).token_names


__all__ = [
    "ERROR_KINDS",
    "SEVEN_STATE_ORDER",
    "STATES",
    "TONES",
    "UNDETERMINED_REASONS",
    "ErrorCopy",
    "ReasonSpec",
    "StateSpec",
    "StateTable",
    "ToneSpec",
    "reason",
    "state",
    "token_names_of",
    "tone",
]
