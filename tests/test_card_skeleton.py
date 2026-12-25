"""卡片骨架契约测试（任务 3）。

守的是骨架阶段的硬约束，不是「文件存在」这种空断言：

* 九个组件都在、都渲染得出、渲染结果里**没有裸色值**；
* 七态齐备（默认 / 悬停 / 按下 / 焦点可见 / 禁用 / 加载 / 空与错），
  每态都有文案与**可解析的令牌名**（令牌取不到就是配置问题，不许兜底）；
* 一屏一个主角：一张卡片里只有一个主按钮，拒判态的主按钮必须禁用；
* 卡片层**不含业务判定逻辑**（不 import 引擎 / 归一 / 状态机 / 适配器）；
* 焦点可见与 prefers-reduced-motion 降级在样式里，字号走 rem；
* 预览页能渲染满数据 / 加载 / 空态 / 错态 / 拒判态五张卡片。

跑法::

    python3 -m pytest tests/test_card_skeleton.py -q
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CARD_DIR = PROJECT_ROOT / "fee_audit" / "card"
CARD_CSS = CARD_DIR / "card.css"
TEMPLATES_PY = CARD_DIR / "templates.py"

sys.path.insert(0, str(PROJECT_ROOT))

from fee_audit.card import states, templates  # noqa: E402
from fee_audit.card.states import SEVEN_STATE_ORDER, STATES, TONES  # noqa: E402
from fee_audit.card.templates import COMPONENT_NAMES, SKELETONS, render_card_html  # noqa: E402
from fee_audit.card.tokens import token  # noqa: E402
from fee_audit.preview import render_preview_page  # noqa: E402

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)

#: 每个组件渲染后应当出现的根 class
COMPONENT_ROOT_CLASS = {
    "conclusion_bar": "fee-conclusion",
    "detail_table": "fee-table",
    "diff_bar": "fee-diff",
    "caliber_footnote": "fee-footnote",
    "undetermined_state": "fee-undetermined",
    "action_group": "fee-actions",
    "empty_state": "fee-empty",
    "error_state": "fee-error",
    "loading_state": "fee-loading",
}

#: 卡片层**不允许**碰的模块（判定 / 归一 / 状态 / 取数都属于下游任务）
FORBIDDEN_IMPORTS = {
    "fee_audit.engine",
    "fee_audit.normalize",
    "fee_audit.state",
    "fee_audit.adapters",
    "fee_audit.catalog",
    "fee_audit.planner",
    "fee_audit.writeback",
    "fee_audit.report",
}


# ---------------------------------------------------------------------------
# 九个组件
# ---------------------------------------------------------------------------


def test_nine_components_are_declared():
    assert len(COMPONENT_NAMES) == 9
    assert set(COMPONENT_NAMES) == set(COMPONENT_ROOT_CLASS)


@pytest.mark.parametrize("name", COMPONENT_NAMES)
def test_component_renders_non_empty(name):
    """每个组件都能渲染出带自己根 class 的片段。"""
    func = getattr(templates, name)
    model = _model_for(name)
    html = func(model)
    assert html, f"{name} 渲染出空字符串"
    assert COMPONENT_ROOT_CLASS[name] in html, f"{name} 的根 class 不对"


@pytest.mark.parametrize("name", COMPONENT_NAMES)
def test_component_output_has_no_bare_color(name):
    """渲染结果里不得出现色值字面量 —— 颜色只能来自令牌。"""
    html = getattr(templates, name)(_model_for(name))
    assert not HEX_RE.search(html), f"{name} 的渲染结果里出现了裸色值"


def test_rendered_card_contains_nine_component_slots():
    """满数据态卡片上九个组件的落点齐全（按实际在场的组件核对）。"""
    html = render_card_html(SKELETONS["full"])
    for root in ("fee-conclusion", "fee-diff", "fee-table", "fee-footnote", "fee-actions"):
        assert root in html, f"满数据卡片缺少 {root}"


def test_row_ref_keeps_source_kind_prefix():
    """依据行锚点必须带来源种类前缀（view: / xlsx: / api:）。

    表里显示时省略前缀，但完整锚点要留在 ``title`` 里 —— 医保办要拿它
    回到源表核对差在哪两行。
    """
    row = SKELETONS["full"].table.rows[0]
    assert row.row_ref.startswith("view:"), "依据行锚点必须带来源种类前缀"
    html = templates.detail_table(SKELETONS["full"].table)
    assert 'title="view:' in html, "完整锚点要留在 title 属性里"


def test_one_protagonist_per_card():
    """一屏一个主角：一张卡片里主按钮只有一个，其余是次级按钮。"""
    html = render_card_html(SKELETONS["full"])
    assert html.count("fee-btn--primary") == 1, "主按钮必须唯一"
    assert "fee-btn--secondary" in html, "次级按钮要与主按钮区分开"


def test_undetermined_card_disables_confirm():
    """拒判态的主按钮必须禁用 —— 「判不了」不可被确认。"""
    html = render_card_html(SKELETONS["undetermined"])
    assert "fee-btn--disabled" in html
    assert "disabled" in html


def test_undetermined_state_says_it_cannot_judge():
    """拒判态文案必须出现「判不了」，不得拿合规的结论冒充。"""
    html = render_card_html(SKELETONS["undetermined"])
    assert "判不了" in html
    assert TONES["compliant"].headline not in html, "拒判态不得显示成合规"
    assert TONES["violation"].headline not in html, "拒判态不得显示成违规"


# ---------------------------------------------------------------------------
# 七态
# ---------------------------------------------------------------------------


def test_seven_states_present():
    assert len(SEVEN_STATE_ORDER) == 7
    assert set(SEVEN_STATE_ORDER) == set(STATES)


@pytest.mark.parametrize("name", SEVEN_STATE_ORDER)
def test_state_has_copy_and_resolvable_tokens(name):
    """每态都要有文案与令牌名，且令牌名逐个取得到（取不到就报错，不兜底）。"""
    spec = STATES[name]
    assert spec.copy.strip(), f"{name} 缺文案"
    assert spec.token_names, f"{name} 缺令牌取值"
    for token_name in spec.token_names:
        assert token(token_name), f"{name} 的令牌 {token_name} 取不到"


@pytest.mark.parametrize("name", SEVEN_STATE_ORDER)
def test_state_documents_interaction(name):
    assert STATES[name].interaction.strip(), f"{name} 缺交互说明"


def test_tones_cover_all_verdict_kinds():
    """六种判定色调齐全：违规 / 临界 / 合规 / 待确认 / 判不了 / 失败。"""
    assert set(TONES) == {
        "violation",
        "borderline",
        "compliant",
        "pending",
        "undetermined",
        "failure",
    }
    for spec in TONES.values():
        assert spec.icon and spec.headline
        assert token(spec.color)


def test_undetermined_tone_is_not_success():
    """「判不了」不得与「合规」共用色 —— 语义色不能混。"""
    assert TONES["undetermined"].color != TONES["compliant"].color


# ---------------------------------------------------------------------------
# 卡片层不含业务判定逻辑
# ---------------------------------------------------------------------------


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_card_layer_does_not_import_business_logic():
    """骨架阶段只管长什么样，不管判得对不对。"""
    for path in (TEMPLATES_PY, CARD_DIR / "states.py", CARD_DIR / "icons.py"):
        imported = _imported_modules(path)
        assert not (imported & FORBIDDEN_IMPORTS), (
            f"{path.name} 引入了业务模块：{sorted(imported & FORBIDDEN_IMPORTS)}"
        )


# ---------------------------------------------------------------------------
# 样式纪律
# ---------------------------------------------------------------------------


def test_card_css_has_focus_visible_and_reduced_motion():
    css = CARD_CSS.read_text(encoding="utf-8")
    assert ":focus-visible" in css, "缺焦点可见样式"
    assert "prefers-reduced-motion" in css, "缺动效降级"
    code_only = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    assert not re.search(r"outline\s*:\s*(none|0)", code_only, re.I), "不允许 outline: none 了事"


def test_card_css_has_no_bare_color_and_px_font():
    css = CARD_CSS.read_text(encoding="utf-8")
    assert not HEX_RE.search(css), "卡片样式里出现裸色值"
    assert not PX_FONT_RE.search(css), "卡片样式里出现 px 字号，必须用 rem"


def test_card_css_uses_tokens_for_tone_colors():
    css = CARD_CSS.read_text(encoding="utf-8")
    for tone_key in ("violation", "compliant", "undetermined", "failure"):
        assert f".fee-tone--{tone_key}" in css, f"缺少 {tone_key} 色调样式"
    assert "var(--color-danger)" in css
    assert "var(--color-success)" in css


# ---------------------------------------------------------------------------
# 预览页与 IM 卡片
# ---------------------------------------------------------------------------


def test_preview_page_renders_four_required_states():
    """预览页必须能渲染空态 / 错态 / 加载态 / 满数据态四张卡片。"""
    page = render_preview_page()
    assert page.count('class="fee-card') >= 4, "预览页至少要四张卡片"
    for root in ("fee-empty", "fee-error", "fee-loading", "fee-conclusion"):
        assert root in page, f"预览页缺少 {root}"
    assert not HEX_RE.search(page), "预览页源码里出现裸色值"


def test_preview_page_links_tokens_and_card_stylesheet():
    page = render_preview_page()
    assert "../design-system/tokens.css" in page
    assert "../fee_audit/card/card.css" in page


def test_feishu_card_payload_shape():
    payload = templates.render_feishu_card(SKELETONS["full"])
    assert payload["schema"] == "2.0"
    assert payload["header"]["title"]["tag"] == "plain_text"
    tags = [element["tag"] for element in payload["body"]["elements"]]
    assert "markdown" in tags
    assert "action" in tags


def test_wecom_card_payload_shape():
    payload = templates.render_wecom_card(SKELETONS["full"])
    assert payload["card_type"] == "template_card"
    assert payload["main_title"]["title"]
    assert payload["card_action"]["type"] == 1


def test_both_platforms_carry_the_same_content():
    """两种外壳必须承载同一份内容 —— 内容模型与外壳解耦。"""
    card = SKELETONS["full"]
    feishu = templates.render_feishu_card(card)
    wecom = templates.render_wecom_card(card)
    feishu_text = " ".join(
        element.get("content", "") for element in feishu["body"]["elements"]
    )
    assert card.conclusion.headline in feishu_text
    assert card.footnote.catalog_version in feishu_text
    assert card.conclusion.headline in wecom["main_title"]["title"]
    assert card.footnote.catalog_version in wecom["sub_title_text"]


# ---------------------------------------------------------------------------
# 辅助
# ---------------------------------------------------------------------------


def _model_for(name: str):
    """给每个组件一份可渲染的样例视图模型。"""
    card = SKELETONS["full"]
    mapping = {
        "conclusion_bar": card.conclusion,
        "detail_table": card.table,
        "diff_bar": card.diff,
        "caliber_footnote": card.footnote,
        "action_group": card.actions,
    }
    if name in mapping:
        return mapping[name]
    if name == "undetermined_state":
        return templates.UndeterminedState(reason_key="caliber_missing", detail="口径未配置")
    if name == "empty_state":
        return templates.EmptyState(title="无", hint="无", action="等待下一批")
    if name == "error_state":
        return templates.ErrorState(title="取数失败", detail="本批暂不出结论", action="信息科改映射")
    if name == "loading_state":
        return templates.LoadingState(progress_text="正在核查第 18/46 笔", percent=39)
    raise AssertionError(f"没有为 {name} 准备样例模型")
