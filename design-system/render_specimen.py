"""令牌样张页生成器（design-system 交付物）。

生成两张**真实可渲染**的样张页，用来人工核对令牌、并作为
``docs/screenshots/`` 里的实测视觉证据：

* ``docs/specimen.html``       —— 色板 / 字号阶梯 / 间距栅格 / 圆角阴影 / 焦点环
* ``docs/specimen-icons.html`` —— Phosphor 图标集 + 语义映射 + 语义四色对照

设计纪律（由 ``python3 ../cf_ui_ref.py --audit .`` 把守）：

* 样张页里**不出现任何十六进制色值**：色块底色一律 ``var(--令牌名)``；
* 色值文字由页面内 JS 从**已解析的 computed style** 读出来再显示 ——
  读出来的是浏览器算出的真值，不是页面里写死的字面量；
* 图标由 ``fee_audit.card.icons`` 渲染（Phosphor inline SVG），不是手绘占位。

用法::

    python3 design-system/render_specimen.py            # 只生成 HTML
    python3 design-system/render_specimen.py --screenshot  # 生成 HTML 并截图
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
DOCS_DIR = PROJECT_ROOT / "docs"
SHOTS_DIR = DOCS_DIR / "screenshots"

sys.path.insert(0, str(PROJECT_ROOT))

from fee_audit.card.icons import ICON_ROLE, icon_svg  # noqa: E402

# ---------------------------------------------------------------------------
# 样张页内容清单（全部只写令牌名）
# ---------------------------------------------------------------------------

NEUTRAL_SWATCHES: list[tuple[str, str]] = [
    ("卡片底", "color.surface"),
    ("页面底", "color.bg"),
    ("次级区块底", "color.surface_subtle"),
    ("分隔线", "color.border"),
    ("强分隔", "color.border_strong"),
    ("主文字", "color.text"),
    ("次要文字", "color.text_secondary"),
    ("占位 / 禁用", "color.text_placeholder"),
]

PRIMARY_SWATCHES: list[tuple[str, str]] = [
    ("主色", "color.primary"),
    ("主色 悬停", "color.primary_hover"),
    ("主色 按下", "color.primary_active"),
    ("主色 淡底", "color.primary_subtle"),
    ("主色 描边", "color.primary_border"),
]

SEMANTIC_SWATCHES: list[tuple[str, str, str]] = [
    ("违规（多计）", "color.danger", "danger"),
    ("临界（差 1 天）", "color.warning", "warning"),
    ("合规", "color.success", "success"),
    ("待确认", "color.primary", "primary"),
    ("判不了 / 口径提示", "color.info", "info"),
]

TYPE_SCALE: list[tuple[str, str]] = [
    ("--text-2xs", "辅助标记 · 口径版本脚注"),
    ("--text-xs", "表头 · 状态徽标"),
    ("--text-sm", "表格正文 · 明细单元格"),
    ("--text-base", "正文 · 按钮文案"),
    ("--text-lg", "区块标题 · 按日计费明细"),
    ("--text-xl", "结论条副标 · 17 笔多计"),
    ("--text-2xl", "结论条主角 · 差 41 天"),
    ("--text-3xl", "页面主标题 · 住院按日计费核查"),
]

SPACING_SCALE: list[tuple[str, str]] = [
    ("--space-1", "图标与文字之间"),
    ("--space-2", "单元格内左右 · 按钮之间"),
    ("--space-3", "徽标内边距"),
    ("--space-4", "卡片内边距 · 区块间距"),
    ("--space-5", "宽松区块（空态 / 错态）"),
    ("--space-6", "大区块之间"),
    ("--space-8", "预览页区块之间"),
    ("--space-10", "页面顶部留白"),
]

RADIUS_SHADOW: list[tuple[str, str, str]] = [
    ("--radius-sm", "徽标 · 小图标底", "shadow-1"),
    ("--radius-md", "按钮 · 输入框", "shadow-2"),
    ("--radius-lg", "卡片 · 浮层", "shadow-3"),
]

#: 语义 → 图标（与 fee_audit.card.icons.ICON_ROLE 一致，这里只列展示用的）
SEMANTIC_ICONS: list[tuple[str, str]] = [
    ("confirm · 已确认 / 合规", "confirm"),
    ("reject · 已退回", "reject"),
    ("pending · 待确认", "pending"),
    ("basis · 依据行", "basis"),
    ("notice · 判不了 / 口径提示", "notice"),
    ("alert · 违规 / 失败", "alert"),
    ("expand · 展开明细", "expand"),
    ("retry · 重试", "retry"),
]

# ---------------------------------------------------------------------------
# 页面片段
# ---------------------------------------------------------------------------

_SPECIMEN_CSS = """
/* 样张页只引用令牌，不写死任何色值 / 字号 / 间距 */
* { box-sizing: border-box; }
body {
  margin: 0;
  background: var(--color-bg);
  color: var(--color-text);
  font-family: var(--font-sans);
  font-size: var(--text-base);
  line-height: var(--line-height-normal);
}
.page { max-width: 1200px; margin: 0 auto; padding: var(--space-10) var(--space-8); }
.page-title { font-size: var(--text-3xl); font-weight: var(--font-weight-semibold); line-height: var(--line-height-tight); margin: 0; }
.page-sub { color: var(--color-text-secondary); margin: var(--space-2) 0 0; font-size: var(--text-sm); }
.section { margin-top: var(--space-8); }
.section-title { font-size: var(--text-lg); font-weight: var(--font-weight-semibold); margin: 0 0 var(--space-3); padding-bottom: var(--space-2); border-bottom: 1px solid var(--color-border); }
.grid { display: grid; gap: var(--space-3); }
.grid-color { grid-template-columns: repeat(auto-fill, minmax(180px, 1fr)); }
.grid-icon { grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); }
.swatch { border: 1px solid var(--color-border); border-radius: var(--radius-md); overflow: hidden; background: var(--color-surface); }
.swatch-chip { height: 56px; border-bottom: 1px solid var(--color-border); }
.swatch-body { padding: var(--space-2) var(--space-3); }
.swatch-label { font-size: var(--text-sm); font-weight: var(--font-weight-medium); }
.swatch-token { font-size: var(--text-2xs); color: var(--color-text-secondary); font-family: var(--font-mono); margin-top: 2px; }
.swatch-value { font-size: var(--text-2xs); color: var(--color-text-secondary); font-family: var(--font-mono); }
.type-row { display: flex; align-items: baseline; gap: var(--space-4); padding: var(--space-2) 0; border-bottom: 1px dashed var(--color-border); }
.type-token { font-family: var(--font-mono); font-size: var(--text-2xs); color: var(--color-text-secondary); width: 96px; flex: none; }
.type-sample { color: var(--color-text); }
.space-row { display: flex; align-items: center; gap: var(--space-3); padding: var(--space-1) 0; }
.space-bar { height: 12px; background: var(--color-primary); border-radius: var(--radius-sm); flex: none; }
.space-token { font-family: var(--font-mono); font-size: var(--text-2xs); color: var(--color-text-secondary); width: 96px; flex: none; }
.space-note { font-size: var(--text-xs); color: var(--color-text-secondary); }
.chip-row { display: flex; align-items: center; gap: var(--space-4); padding: var(--space-2) 0; }
.chip { width: 120px; height: 56px; background: var(--color-surface); border: 1px solid var(--color-border); }
.icon-cell { display: flex; align-items: center; gap: var(--space-2); padding: var(--space-3); border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); }
.icon-cell .role { font-size: var(--text-xs); color: var(--color-text-secondary); }
.icon-cell .icon-name { font-size: var(--text-2xs); color: var(--color-text-placeholder); font-family: var(--font-mono); }
.demo-btn { font-family: var(--font-sans); font-size: var(--text-base); font-weight: var(--font-weight-medium); height: 32px; padding: 0 var(--space-4); border-radius: var(--radius-md); border: 1px solid transparent; background: var(--color-primary); color: var(--color-on-primary, var(--color-text-inverse)); cursor: pointer; transition: background-color var(--duration-1) var(--ease-in-out), transform var(--duration-1) var(--ease-in-out); }
.demo-btn:hover { background: var(--color-primary-hover); }
.demo-btn:active { background: var(--color-primary-active); transform: translateY(var(--motion-press-offset)); }
.demo-btn:focus-visible { outline: 2px solid var(--color-ring); outline-offset: 2px; }
.demo-btn.is-disabled { background: var(--color-surface-subtle); color: var(--color-text-placeholder); border-color: var(--color-border); cursor: not-allowed; }
.demo-btn.is-focus { outline: 2px solid var(--color-ring); outline-offset: 2px; }
.demo-btn.is-secondary { background: transparent; color: var(--color-primary); border-color: var(--color-primary-border); }
.note { font-size: var(--text-xs); color: var(--color-text-secondary); margin-top: var(--space-2); }
.tone-danger { color: var(--color-danger); }
.tone-warning { color: var(--color-warning); }
.tone-success { color: var(--color-success); }
.tone-primary { color: var(--color-primary); }
.tone-info { color: var(--color-info); }
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    transition-duration: 0.01ms !important;
    animation-duration: 0.01ms !important;
  }
}
"""

#: 从浏览器里把已解析的令牌真值读出来贴到页面上（页面源码里不写死色值）
_SPECIMEN_JS = """
document.querySelectorAll('[data-token]').forEach(function (el) {
  var name = el.getAttribute('data-token');
  var value = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  var out = el.parentElement.querySelector('.swatch-value');
  if (out && value) { out.textContent = value; }
});
"""


def _var_name(token_path: str) -> str:
    """令牌路径（color.danger）→ CSS 自定义属性名（--color-danger）。"""
    return "--" + token_path.replace("_", "-").replace(".", "-")


def _swatch(label: str, token_path: str) -> str:
    var = _var_name(token_path)
    return (
        f'<div class="swatch">'
        f'<div class="swatch-chip" style="background: var({var})"></div>'
        f'<div class="swatch-body">'
        f'<div class="swatch-label">{label}</div>'
        f'<div class="swatch-token">--{var[2:].replace("-", ".")}</div>'
        f'<div class="swatch-value" data-token="{var}"></div>'
        f"</div></div>"
    )


def _page(title: str, subtitle: str, body: str) -> str:
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{title}</title>\n"
        '<link rel="stylesheet" href="../design-system/tokens.css">\n'
        f"<style>{_SPECIMEN_CSS}</style>\n"
        "</head>\n<body>\n"
        '<div class="page">\n'
        f'<h1 class="page-title">{title}</h1>\n'
        f'<p class="page-sub">{subtitle}</p>\n'
        f"{body}\n"
        "</div>\n"
        f"<script>{_SPECIMEN_JS}</script>\n"
        "</body>\n</html>\n"
    )


def render_tokens_page() -> str:
    parts: list[str] = []

    parts.append('<section class="section"><h2 class="section-title">中性层</h2>')
    parts.append('<div class="grid grid-color">')
    parts += [_swatch(label, path) for label, path in NEUTRAL_SWATCHES]
    parts.append("</div></section>")

    parts.append('<section class="section"><h2 class="section-title">主色（机构识别色取向的深青，饱和度 &lt; 60%）</h2>')
    parts.append('<div class="grid grid-color">')
    parts += [_swatch(label, path) for label, path in PRIMARY_SWATCHES]
    parts.append("</div></section>")

    parts.append('<section class="section"><h2 class="section-title">语义四色（状态专用，不得挪作装饰）</h2>')
    parts.append('<div class="grid grid-color">')
    for label, path, tone in SEMANTIC_SWATCHES:
        icon = icon_svg("alert" if tone == "danger" else "notice" if tone == "info" else "confirm", tone=tone)
        var = _var_name(path)
        parts.append(
            f'<div class="swatch"><div class="swatch-chip" style="background: var({var})"></div>'
            f'<div class="swatch-body"><div class="swatch-label tone-{tone}">{icon} {label}</div>'
            f'<div class="swatch-token">{var}</div>'
            f'<div class="swatch-value" data-token="{var}"></div></div></div>'
        )
    parts.append("</div>")
    parts.append(
        '<p class="note">颜色不单独承载含义：每个状态同时给图标与文字（WCAG 1.4.1）。'
        "「判不了」用 info 色调，<strong>禁止</strong>显示成合规。</p>"
    )
    parts.append("</section>")

    parts.append('<section class="section"><h2 class="section-title">字号阶梯（界面基数 14，rem 写法）</h2>')
    for token_name, sample in TYPE_SCALE:
        parts.append(
            f'<div class="type-row"><span class="type-token">{token_name}</span>'
            f'<span class="type-sample" style="font-size: var({token_name})">{sample}</span></div>'
        )
    parts.append("</section>")

    parts.append('<section class="section"><h2 class="section-title">间距栅格（4px 基数，8px 主格）</h2>')
    for token_name, note in SPACING_SCALE:
        parts.append(
            f'<div class="space-row"><span class="space-token">{token_name}</span>'
            f'<span class="space-bar" style="width: var({token_name})"></span>'
            f'<span class="space-note">{note}</span></div>'
        )
    parts.append("</section>")

    parts.append('<section class="section"><h2 class="section-title">圆角与阴影（三级，不多给）</h2>')
    for radius, note, shadow in RADIUS_SHADOW:
        parts.append(
            f'<div class="chip-row"><span class="space-token">{radius}</span>'
            f'<span class="chip" style="border-radius: var({radius}); box-shadow: var(--{shadow.replace("_", "-")})"></span>'
            f'<span class="space-note">{note} · 配 {shadow}</span></div>'
        )
    parts.append("</section>")

    parts.append('<section class="section"><h2 class="section-title">焦点可见与按钮四态</h2>')
    parts.append(
        '<div class="chip-row">'
        '<button class="demo-btn">确认 17 笔</button>'
        '<button class="demo-btn is-secondary">退回 3 笔</button>'
        '<button class="demo-btn is-disabled" disabled>确认（拒判笔不可确认）</button>'
        '<button class="demo-btn is-focus">焦点可见态</button>'
        "</div>"
    )
    parts.append(
        '<p class="note">焦点环 2px 实心 + 2px 偏移；按下位移 1px（120ms）；'
        "悬停换底色（180ms）；面板进出 240ms、路由切换 320ms —— 动效只有这三处。"
        "<code>prefers-reduced-motion</code> 降级后位移与过渡取消，只保留状态色变化。</p>"
    )
    parts.append("</section>")

    return _page(
        "住院按日计费核查系统 · 令牌样张",
        "唯一真源 design-system/tokens.css · 色值由浏览器解析后回填，页面源码不写死任何色值",
        "\n".join(parts),
    )


def render_icons_page() -> str:
    parts: list[str] = []

    parts.append('<section class="section"><h2 class="section-title">Phosphor 图标集（内联 SVG，颜色走 currentColor）</h2>')
    parts.append('<div class="grid grid-icon">')
    for label, role in SEMANTIC_ICONS:
        icon = icon_svg(role, size="lg", tone="primary")
        parts.append(
            f'<div class="icon-cell">{icon}<div><div class="role">{label}</div>'
            f'<div class="icon-name">{ICON_ROLE[role]}</div></div></div>'
        )
    parts.append("</div>")
    parts.append(
        '<p class="note">图标几何来自 Phosphor Icons（MIT），落在 fee_audit/card/icons.py；'
        "颜色由外层元素的 <code>color</code> 给（currentColor），同一枚图标可复用于四种语义色；"
        "emoji 不得作图标。</p>"
    )
    parts.append("</section>")

    parts.append('<section class="section"><h2 class="section-title">同一枚图标换语义色</h2>')
    parts.append('<div class="chip-row">')
    for tone in ("danger", "warning", "success", "primary", "info", "muted"):
        parts.append(f'<span class="tone-{tone}">{icon_svg("alert", size="lg", tone=tone)} {tone}</span>')
    parts.append("</div></section>")

    parts.append('<section class="section"><h2 class="section-title">图标尺寸档（跟字号走）</h2>')
    parts.append('<div class="chip-row">')
    for size in ("sm", "md", "lg"):
        parts.append(f'{icon_svg("basis", size=size)} <span class="space-note">--icon-size-{size}</span>')
    parts.append("</div></section>")

    return _page(
        "住院按日计费核查系统 · 图标样张",
        "fee_audit/card/icons.py · Phosphor inline SVG · 尺寸与颜色均取自设计令牌",
        "\n".join(parts),
    )


# ---------------------------------------------------------------------------
# 截图
# ---------------------------------------------------------------------------

#: 本机可用的 headless 浏览器（playwright 缓存里的 chrome-headless-shell）
_BROWSER_CANDIDATES = [
    Path.home() / "Library/Caches/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-mac-arm64/chrome-headless-shell",
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
]


def _find_browser() -> Path | None:
    for candidate in _BROWSER_CANDIDATES:
        if candidate.is_file():
            return candidate
    found = shutil.which("chrome-headless-shell") or shutil.which("google-chrome")
    return Path(found) if found else None


def _screenshot(browser: Path, page: Path, out: Path, width: int, height: int) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(browser),
        "--headless",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-sandbox",
        "--force-device-scale-factor=2",
        f"--window-size={width},{height}",
        f"--screenshot={out}",
        page.resolve().as_uri(),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(
            f"截图失败：{out.name}\n{proc.stdout[-800:]}\n{proc.stderr[-800:]}"
        )


def take_screenshots() -> list[Path]:
    browser = _find_browser()
    if browser is None:
        raise RuntimeError("找不到 headless 浏览器（chrome-headless-shell / Chrome）")

    shots: list[Path] = []
    for page_name, out_name, size in (
        ("specimen.html", "design-system-tokens.png", (1280, 2080)),
        ("specimen-icons.html", "design-system-icons.png", (1280, 780)),
    ):
        page = DOCS_DIR / page_name
        out = SHOTS_DIR / out_name
        _screenshot(browser, page, out, *size)
        shots.append(out)
    return shots


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成令牌样张页（可选截图）")
    parser.add_argument("--screenshot", action="store_true", help="生成 HTML 后一并截图")
    args = parser.parse_args(argv)

    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    (DOCS_DIR / "specimen.html").write_text(render_tokens_page(), encoding="utf-8")
    (DOCS_DIR / "specimen-icons.html").write_text(render_icons_page(), encoding="utf-8")
    print("已生成 docs/specimen.html 与 docs/specimen-icons.html")

    if args.screenshot:
        for shot in take_screenshots():
            print(f"已截图 {shot.relative_to(PROJECT_ROOT)}（{shot.stat().st_size} 字节）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
