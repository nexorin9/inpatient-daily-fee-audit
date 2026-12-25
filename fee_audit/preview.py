"""本地卡片预览页（开发与截图验收工具，**不是交付形态**）。

交付形态是 IM 卡片（飞书 / 企业微信），平台不提供 CSS，本地页面也进不了群。
这个页面的唯一用途是：**把卡片各状态渲染出来，让人能一眼看出版式对不对**，
并给任务 44 / 47 提供截图来源（加载 / 空 / 错三类 / 已确认 / 已退回 / 拒判 / 满数据）。

页面内容分七块：

1. 卡片状态总览（真实态渲染：满数据 / 拒判 / 加载 / 空 / 错三类 / 已写回 / 已退回）；
2. 确认反馈本地演示（点「确认写回」卡片原地更新为已写回 + 回执号；重复点不二次写回；
   点「退回」给出退回反馈 —— 与 IM 回调共用同一状态机语义）；
3. 明细表分页样张（230 行，超过 200 行自动分页；粘性表头、数值右对齐 + 等宽数字）；
4. 七态样张（默认 / 悬停 / 按下 / 焦点可见 / 禁用 + 上方加载 / 空错）；
5. 七态文案与令牌取值表；
6. 判定色调对照表；
7. 九个组件清单。

页面纪律（与 ``design-system/render_specimen.py`` 一致）：

* 页面源码里**不出现任何十六进制色值**，色块一律 ``var(--令牌名)``；
* 样式全部来自 ``design-system/tokens.css`` 与 ``fee_audit/card/card.css``；
* 图标由 ``fee_audit.card.icons`` 渲染（Phosphor 内联 SVG），不用 emoji；
* ``prefers-reduced-motion: reduce`` 下关掉全部过渡与动效；
* 1440 / 1024 / 768 三档宽度不横向溢出、不塌版。

截图驱动：**Playwright 优先**（装了 ``playwright`` 且已 ``playwright install chromium`` 时，
按固定 viewport 1440 / 1024 / 768 截整页）；未装 Playwright 时回退本机 Chrome / Edge 的
``--headless=new --screenshot``；两路都不可用则明确报错并给出安装命令，不静默产出空图。

用法::

    python3 -m fee_audit.preview                 # 生成 docs/preview-cards.html
    python3 -m fee_audit.preview --screenshot    # 生成并截整页到 docs/screenshots/card-skeleton.png
    python3 -m fee_audit.preview --states        # 每个状态各截一张 state-<name>.png
    python3 -m fee_audit.preview --widths        # 1440 / 1024 / 768 三档宽度截图 preview-<width>.png
    python3 -m fee_audit.preview --all-shots     # 以上全部
    python3 -m fee_audit.preview --evidence      # 证据图：群内回复指令确认 reply-command.png + 基准清单导出片段 baseline-export.png
    python3 -m fee_audit.preview --open          # 生成后用系统默认浏览器打开
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import tempfile
from dataclasses import replace
from html import escape
from pathlib import Path
from typing import Any

from fee_audit.card.anchors import anchor_href, anchor_label
from fee_audit.card.assembly import DETAIL_COLUMNS, load_conclusion, mask_stay_no
from fee_audit.card.icons import icon_svg
from fee_audit.card.states import ERROR_KINDS, SEVEN_STATE_ORDER, STATES, TONES
from fee_audit.card.templates import (
    COMPONENT_NAMES,
    DETAIL_PAGE_SIZE,
    SKELETONS,
    ActionGroup,
    DetailTable,
    DiffRow,
    detail_table,
    paginate_rows,
    render_card_html,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DOCS_DIR = PROJECT_ROOT / "docs"
SHOTS_DIR = DOCS_DIR / "screenshots"
PREVIEW_PAGE = DOCS_DIR / "preview-cards.html"
#: 证据页：群内回复指令确认 / 基准清单导出片段（真实运行产物排版，截图来源见 docs/screenshots/）
EVIDENCE_REPLY_PAGE = DOCS_DIR / "evidence-reply-command.html"
EVIDENCE_BASELINE_PAGE = DOCS_DIR / "evidence-baseline-export.html"
REPLY_SHOT_NAME = "reply-command.png"
BASELINE_SHOT_NAME = "baseline-export.png"

#: 预览页自己的版式（同样只引用令牌变量，不写死色值 / 字号 / 间距）
_PREVIEW_CSS = """
*, *::before, *::after { box-sizing: border-box; }
body { margin: 0; background: var(--color-bg); color: var(--color-text); font-family: var(--font-sans); }
.page { max-width: 1180px; width: 100%; margin: 0 auto; padding: var(--space-10) var(--space-8); }
.page-title { margin: 0; font-size: var(--text-3xl); font-weight: var(--font-weight-semibold); line-height: var(--line-height-tight); }
.page-sub { margin: var(--space-2) 0 0; font-size: var(--text-sm); color: var(--color-text-secondary); }
.section { margin-top: var(--space-8); }
.section-title { margin: 0 0 var(--space-1); padding-bottom: var(--space-2); border-bottom: 1px solid var(--color-border); font-size: var(--text-lg); font-weight: var(--font-weight-semibold); }
.section-note { margin: 0 0 var(--space-3); font-size: var(--text-xs); color: var(--color-text-secondary); }
.card-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(min(440px, 100%), 1fr)); gap: var(--space-4); align-items: start; }
.card-cell { min-width: 0; }
.table-scroll { width: 100%; max-width: 100%; overflow-x: auto; }
.state-table { width: 100%; min-width: 640px; border-collapse: collapse; font-size: var(--text-sm); }
.state-table th, .state-table td { padding: var(--space-2); border-bottom: 1px solid var(--color-border); text-align: left; vertical-align: top; }
.state-table th { background: var(--color-surface-subtle); font-size: var(--text-xs); font-weight: var(--font-weight-medium); color: var(--color-text-secondary); }
.state-table code { font-family: var(--font-mono); font-size: var(--text-2xs); color: var(--color-text-secondary); }
.state-row { display: flex; flex-wrap: wrap; align-items: center; gap: var(--space-3); padding: var(--space-3); border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); }
.state-cell { display: flex; flex-direction: column; gap: var(--space-1); min-width: 140px; }
.state-cell__label { font-size: var(--text-xs); font-weight: var(--font-weight-medium); color: var(--color-text-secondary); }
.component-list { display: grid; grid-template-columns: repeat(auto-fill, minmax(240px, 1fr)); gap: var(--space-2); margin: 0; padding: 0; list-style: none; }
.component-item { display: flex; align-items: center; gap: var(--space-2); padding: var(--space-2) var(--space-3); border: 1px solid var(--color-border); border-radius: var(--radius-md); background: var(--color-surface); font-size: var(--text-sm); }
.component-item code { font-family: var(--font-mono); font-size: var(--text-2xs); color: var(--color-text-secondary); }
.demo-card { padding: var(--space-4); border: 1px solid var(--color-border); border-radius: var(--radius-lg); background: var(--color-surface); }
.demo-views [hidden] { display: none; }
.demo-feedback { min-height: 1.5em; margin: var(--space-3) 0 0; font-size: var(--text-sm); color: var(--color-primary); transition: opacity var(--duration-2) var(--ease-in-out); }
.shot-page { max-width: 640px; margin: 0 auto; padding: var(--space-6) var(--space-4); }
.shot-page .section-note { margin-bottom: var(--space-2); }
@media (max-width: 1024px) {
  .page { padding: var(--space-8) var(--space-6); }
  .card-grid { grid-template-columns: repeat(auto-fit, minmax(min(380px, 100%), 1fr)); }
}
@media (max-width: 768px) {
  .page { padding: var(--space-6) var(--space-4); }
  .card-grid { grid-template-columns: 1fr; }
  .state-row { padding: var(--space-2); }
  .state-cell { min-width: 120px; }
  .state-table { min-width: 560px; }
}
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    transition-duration: 0.01ms !important;
    scroll-behavior: auto !important;
  }
}
"""

#: 预览页交互脚本：确认反馈本地演示 + 长表分页（只用 DOM API 与类名，不写色值）
_PREVIEW_JS = """
(function () {
  var LONG_ROWS = [];
  var payloadEl = document.querySelector('[data-fee-long-rows]');
  if (payloadEl) {
    try { LONG_ROWS = JSON.parse(payloadEl.textContent || '[]'); } catch (err) { LONG_ROWS = []; }
  }
  var PAGE_SIZE = 200;

  function setDemoFeedback(root, text) {
    var el = root.querySelector('[data-demo-feedback]');
    if (el) { el.textContent = text; }
  }

  function showDemoView(root, name) {
    var views = root.querySelectorAll('[data-demo-view]');
    for (var i = 0; i < views.length; i += 1) {
      var view = views[i];
      if (view.getAttribute('data-demo-view') === name) {
        view.removeAttribute('hidden');
      } else {
        view.setAttribute('hidden', '');
      }
    }
  }

  function makeCell(text, cls) {
    var td = document.createElement('td');
    td.className = cls;
    td.textContent = text;
    return td;
  }

  function renderLongPage(page) {
    var section = document.querySelector('[data-fee-long-table]');
    if (!section || !LONG_ROWS.length) { return; }
    var body = section.querySelector('tbody');
    if (!body) { return; }
    var pages = Math.max(Math.ceil(LONG_ROWS.length / PAGE_SIZE), 1);
    var current = Math.min(Math.max(page, 1), pages);
    var start = (current - 1) * PAGE_SIZE;
    var slice = LONG_ROWS.slice(start, start + PAGE_SIZE);
    body.textContent = '';
    slice.forEach(function (row) {
      var tr = document.createElement('tr');
      tr.className = 'fee-tr';
      tr.appendChild(makeCell(row.stay_no, 'fee-td fee-ident fee-td--nowrap'));
      var itemTd = makeCell(row.item_name, 'fee-td');
      var code = document.createElement('span');
      code.className = 'fee-td__code fee-ident';
      code.textContent = row.item_code;
      itemTd.appendChild(code);
      tr.appendChild(itemTd);
      tr.appendChild(makeCell(String(row.billed_days), 'fee-td fee-num'));
      tr.appendChild(makeCell(String(row.billable_days), 'fee-td fee-num'));
      tr.appendChild(makeCell(String(row.diff_days), 'fee-td fee-num fee-num--diff'));
      var refTd = document.createElement('td');
      refTd.className = 'fee-td fee-ref fee-td--clip';
      var link = document.createElement('a');
      link.className = 'fee-ref__link fee-ident';
      link.href = row.ref_href;
      link.title = row.row_ref;
      link.setAttribute('data-row-ref', row.row_ref);
      link.target = '_blank';
      link.rel = 'noopener';
      link.textContent = row.ref_label;
      refTd.appendChild(link);
      tr.appendChild(refTd);
      body.appendChild(tr);
    });
    section.setAttribute('data-page', String(current));
    var info = section.querySelector('.fee-pager__info');
    if (info) {
      info.textContent = '第 ' + current + '/' + pages + ' 页 · 共 ' + LONG_ROWS.length +
        ' 行（每页 ' + PAGE_SIZE + ' 行）';
    }
    var prev = section.querySelector('[data-pager="prev"]');
    var next = section.querySelector('[data-pager="next"]');
    if (prev) {
      prev.setAttribute('data-page', String(Math.max(current - 1, 1)));
      if (current <= 1) { prev.setAttribute('disabled', ''); } else { prev.removeAttribute('disabled'); }
    }
    if (next) {
      next.setAttribute('data-page', String(Math.min(current + 1, pages)));
      if (current >= pages) { next.setAttribute('disabled', ''); } else { next.removeAttribute('disabled'); }
    }
  }

  document.addEventListener('click', function (event) {
    var target = event.target;
    if (!target || !target.closest) { return; }
    var btn = target.closest('button[data-action]');
    if (btn) {
      var demo = btn.closest('[data-demo-card]');
      if (!demo) { return; }
      var view = btn.closest('[data-demo-view]');
      var name = view ? view.getAttribute('data-demo-view') : '';
      var action = btn.getAttribute('data-action');
      if (name === 'judged' && action === 'confirm') {
        showDemoView(demo, 'written_back');
        setDemoFeedback(demo, '已确认并写回，回执号 T-20260315-0001；卡片已原地更新，状态 judged → written_back');
      } else if (name === 'judged' && action === 'secondary') {
        showDemoView(demo, 'rejected');
        setDemoFeedback(demo, '已退回，不写回 HIS；状态 judged → rejected');
      } else if (name === 'written_back') {
        setDemoFeedback(demo, '该笔此前已确认并写回，回执号 T-20260315-0001；本次出站写回调用 0 次，不会生成第二张核查单');
      } else if (name === 'rejected') {
        setDemoFeedback(demo, '该笔已退回，不写回 HIS；不可再确认，如需重判请重跑本批');
      }
      return;
    }
    var pager = target.closest('[data-pager]');
    if (pager) {
      renderLongPage(Number(pager.getAttribute('data-page')));
    }
  });
}());
"""

#: 本机可用的 headless 浏览器（Windows / macOS 常见安装位置）
#: 证据页专用样式（配色一律走令牌；群聊片段 + 终端块 + 事实卡）
_EVIDENCE_CSS = """
body { background: var(--color-bg); color: var(--color-text); font-family: var(--font-sans); margin: 0; }
.evidence { max-width: 980px; margin: 0 auto; padding: var(--space-6); display: grid; gap: var(--space-4); }
.evidence__title { margin: 0; font-size: var(--text-2xl); font-weight: var(--font-weight-semibold); line-height: var(--line-height-tight); }
.evidence__note { margin: var(--space-2) 0 0; color: var(--color-text-secondary); font-size: var(--text-sm); line-height: var(--line-height-normal); }
.evidence__label { margin: 0 0 var(--space-2); font-size: var(--text-xs); font-weight: var(--font-weight-semibold); letter-spacing: var(--letter-spacing-wide); color: var(--color-text-secondary); }
.chat { background: var(--color-surface-subtle); border: 1px solid var(--color-border); border-radius: var(--radius-lg); padding: var(--space-4); display: grid; gap: var(--space-3); }
.chat__meta { font-size: var(--text-xs); color: var(--color-text-secondary); text-align: center; }
.chat__row { display: grid; grid-template-columns: 44px minmax(0, 1fr); gap: var(--space-2); align-items: start; }
.chat__avatar { width: 40px; height: 40px; border-radius: var(--radius-pill); background: var(--color-primary-subtle); color: var(--color-primary); border: 1px solid var(--color-primary-border); display: grid; place-items: center; font-size: var(--text-2xs); font-weight: var(--font-weight-semibold); }
.chat__bubble { background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: var(--space-3); display: grid; gap: var(--space-1); }
.chat__bubble--bot { background: var(--color-info-subtle); border-color: var(--color-info-border); }
.chat__who { font-size: var(--text-xs); color: var(--color-text-secondary); }
.chat__text { font-size: var(--text-base); line-height: var(--line-height-normal); word-break: break-word; }
.facts { display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr)); gap: var(--space-3); }
.fact { background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: var(--space-3); display: grid; gap: var(--space-1); }
.fact__k { font-size: var(--text-xs); color: var(--color-text-secondary); }
.fact__v { font-size: var(--text-sm); font-weight: var(--font-weight-semibold); word-break: break-word; }
.term { margin: 0; background: var(--color-surface); border: 1px solid var(--color-border); border-radius: var(--radius-md); padding: var(--space-3) var(--space-4); font-family: var(--font-mono); font-size: var(--text-sm); line-height: var(--line-height-normal); white-space: pre-wrap; word-break: break-word; }
.evidence-table { width: 100%; border-collapse: collapse; font-size: var(--text-sm); }
.evidence-table th, .evidence-table td { border-bottom: 1px solid var(--color-border); padding: var(--space-2) var(--space-3); text-align: left; vertical-align: top; }
.evidence-table th { color: var(--color-text-secondary); font-weight: var(--font-weight-semibold); font-size: var(--text-xs); }
.evidence-table td.num, .evidence-table th.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
.evidence-table tr:last-child td { border-bottom: none; }
"""


_BROWSER_CANDIDATES = [
    Path.home() / "Library/Caches/ms-playwright/chromium_headless_shell-1228/chrome-headless-shell-mac-arm64/chrome-headless-shell",
    Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
    Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
]

#: 每个状态截图的标题
STATE_SHOT_LABELS: dict[str, str] = {
    "full": "满数据态（结论条为主角）",
    "undetermined": "拒判态（判不了，一等结论）",
    "loading": "加载态（判定进行中，不显示按钮）",
    "empty": "空态（本批无可核查明细，给下一步动作）",
    "error": "错态 · 来源不完整（取数失败）",
    "error_caliber": "错态 · 口径未配置",
    "error_writeback": "错态 · 写回失败",
    "confirmed": "确认反馈态（已确认并写回 + 回执号）",
    "rejected": "退回反馈态（已退回，不写回）",
}

#: 长表演示总行数（> 200 触发分页）
LONG_TABLE_TOTAL = 230
_LONG_ITEMS = (
    ("ZL0010", "压疮护理"),
    ("HX0030", "特级护理"),
    ("CW0010", "床位费"),
    ("HL0020", "一级护理"),
)


def _find_browser() -> Path | None:
    """找本机可用的 headless 浏览器。"""
    for candidate in _BROWSER_CANDIDATES:
        if candidate.is_file():
            return candidate
    for name in ("chrome-headless-shell", "google-chrome", "chrome", "msedge", "chromium"):
        found = shutil.which(name)
        if found:
            return Path(found)
    return None


#: 截图驱动名（对外可见：main 与测试据此判断走的是 Playwright 还是本机浏览器）
PREVIEW_DRIVER_PLAYWRIGHT = "playwright"
PREVIEW_DRIVER_BROWSER = "chrome-headless"


def _load_sync_playwright() -> Any | None:
    """Playwright 是可选截图驱动：装了返回 ``sync_playwright``，没装返回 None（回退本机 Chrome/Edge）。"""
    try:
        from playwright.sync_api import sync_playwright  # type: ignore[import-not-found]
    except Exception:
        return None
    return sync_playwright


def _screenshot_via_playwright(
    sync_playwright: Any, page: Path, out: Path, width: int, height: int, *, scale: int = 1
) -> bool:
    """用 Playwright（Chromium）按固定 viewport 截整页；不可用/失败返回 False 交给回退驱动。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()
    try:
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                context = browser.new_context(
                    viewport={"width": int(width), "height": int(height)},
                    device_scale_factor=scale,
                )
                tab = context.new_page()
                tab.goto(page.resolve().as_uri())
                tab.wait_for_timeout(150)
                tab.screenshot(path=str(out), full_page=True)
            finally:
                browser.close()
    except Exception:
        return False
    return out.is_file()


def _screenshot(browser: Path, page: Path, out: Path, width: int, height: int, *, scale: int = 1) -> None:
    """用本机 headless 浏览器（Chrome / Edge）把页面截成 PNG。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        str(browser),
        "--headless=new",
        "--disable-gpu",
        "--hide-scrollbars",
        "--no-sandbox",
        "--virtual-time-budget=1500",
        f"--force-device-scale-factor={scale}",
        f"--window-size={width},{height}",
        f"--screenshot={out}",
        page.resolve().as_uri(),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=180)
    if proc.returncode != 0 or not out.is_file():
        raise RuntimeError(f"截图失败：{out.name}\n{proc.stdout[-600:]}\n{proc.stderr[-600:]}")


def _take_png(page: Path, out: Path, width: int, height: int, *, scale: int = 1) -> str:
    """统一截图入口：Playwright 优先，回退本机 Chrome/Edge headless；返回实际驱动名。"""
    out.parent.mkdir(parents=True, exist_ok=True)
    sync_playwright = _load_sync_playwright()
    if sync_playwright is not None and _screenshot_via_playwright(
        sync_playwright, page, out, width, height, scale=scale
    ):
        return PREVIEW_DRIVER_PLAYWRIGHT
    browser = _find_browser()
    if browser is None:
        raise RuntimeError(
            "找不到截图驱动：Playwright 不可用且本机未找到 Chrome / Edge headless；"
            "请安装 Playwright（python -m pip install playwright && python -m playwright install chromium）后重试"
        )
    _screenshot(browser, page, out, width, height, scale=scale)
    return PREVIEW_DRIVER_BROWSER


# ---------------------------------------------------------------------------
# 页面拼装
# ---------------------------------------------------------------------------


def _page_head(title: str, extra_css: str = "") -> str:
    extra = f"<style>{extra_css}</style>\n" if extra_css else ""
    return (
        "<!DOCTYPE html>\n"
        '<html lang="zh-CN">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{escape(title)}</title>\n"
        '<link rel="stylesheet" href="../design-system/tokens.css">\n'
        '<link rel="stylesheet" href="../fee_audit/card/card.css">\n'
        f"<style>{_PREVIEW_CSS}</style>\n"
        f"{extra}"
        "</head>\n"
    )


def _state_sample() -> str:
    """七态样张：按钮四态 + 禁用（加载 / 空 / 错在上方状态总览里）。"""
    cells = [
        ('默认', '<button type="button" class="fee-btn fee-btn--primary">确认写回</button>'),
        (
            "悬停",
            '<button type="button" class="fee-btn fee-btn--primary is-hover">确认写回</button>',
        ),
        (
            "按下",
            '<button type="button" class="fee-btn fee-btn--primary is-active">确认写回</button>',
        ),
        (
            "焦点可见",
            '<button type="button" class="fee-btn fee-btn--primary is-focus">确认写回</button>',
        ),
        (
            "禁用",
            '<button type="button" class="fee-btn fee-btn--primary fee-btn--disabled" disabled>确认（判不了）</button>',
        ),
    ]
    parts = ['<div class="state-row">']
    for label, button in cells:
        parts.append(f'<div class="state-cell"><span class="state-cell__label">{label}</span>{button}</div>')
    parts.append("</div>")
    return "".join(parts)


def _state_table() -> str:
    """七态文案与令牌取值表（states.py 是唯一真源，这里只排版）。"""
    head = (
        "<thead><tr><th>状态</th><th>卡片上看到什么</th><th>交互</th><th>令牌</th></tr></thead>"
    )
    rows: list[str] = []
    for name in SEVEN_STATE_ORDER:
        spec = STATES[name]
        tokens = "<br>".join(f"<code>{t}</code>" for t in spec.token_names)
        rows.append(
            f'<tr><td>{escape(spec.label)}<br><code>{escape(spec.name)}</code></td>'
            f"<td>{escape(spec.copy)}</td><td>{escape(spec.interaction)}</td><td>{tokens}</td></tr>"
        )
    return f'<div class="table-scroll"><table class="state-table">{head}<tbody>{"".join(rows)}</tbody></table></div>'


def _tone_table() -> str:
    """判定色调对照表：语义色 + 图标 + 文案方向（颜色不单独承载含义）。"""
    head = "<thead><tr><th>判定</th><th>图标</th><th>卡片文案方向</th><th>语义色令牌</th></tr></thead>"
    rows: list[str] = []
    for key, spec in TONES.items():
        icon = icon_svg(spec.icon, size="md", tone={
            "violation": "danger",
            "failure": "danger",
            "borderline": "warning",
            "compliant": "success",
            "pending": "primary",
            "undetermined": "info",
        }[key])
        rows.append(
            f'<tr><td>{escape(spec.label)}</td><td>{icon}</td>'
            f"<td>{escape(spec.headline)}</td>"
            f"<td><code>{escape(spec.color)}</code> / <code>{escape(spec.bg)}</code></td></tr>"
        )
    return f'<div class="table-scroll"><table class="state-table">{head}<tbody>{"".join(rows)}</tbody></table></div>'


def _component_list() -> str:
    """九个组件清单。"""
    items = "".join(
        f'<li class="component-item">{icon_svg("basis", size="sm", tone="muted")}'
        f"<span>{escape(name)}</span><code>.fee-{escape(name.replace('_', '-'))}</code></li>"
        for name in COMPONENT_NAMES
    )
    return f'<ul class="component-list">{items}</ul>'


def _states_section() -> str:
    """卡片状态总览：满数据 / 拒判 / 加载 / 空 / 错三类 / 已写回 / 已退回。"""
    cards: list[str] = []
    for key, label in STATE_SHOT_LABELS.items():
        card_html = render_card_html(SKELETONS[key])
        cards.append(
            f'<div class="card-cell" data-state-card="{escape(key)}">'
            f'<p class="section-note">{escape(label)}</p>{card_html}</div>'
        )
    return (
        '<section class="section" data-section="states">'
        '<h2 class="section-title">卡片状态总览</h2>'
        '<p class="section-note">来源：fee_audit/card/templates.py 的静态骨架样例（不读批次、不跑判定）。'
        '加载 / 空 / 错三类 / 已写回 / 已退回都是独立状态，卡片上各有可执行提示。</p>'
        f'<div class="card-grid">{"".join(cards)}</div>'
        "</section>"
    )


def _demo_section() -> str:
    """确认反馈本地演示：原地更新为已写回 + 回执号；重复点不二次写回；退回有反馈。"""
    judged_card = replace(
        SKELETONS["full"],
        actions=ActionGroup(
            primary_label="确认写回",
            secondary_labels=("退回",),
            note="确认后才会写回收费处核查单，退回不写回",
        ),
    )
    confirmed_card = replace(
        SKELETONS["confirmed"],
        actions=ActionGroup(
            primary_label="已确认并写回",
            primary_disabled=True,
            secondary_labels=("重复确认（演示幂等）",),
            note="回执号 T-20260315-0001；重复点不再二次写回（同一幂等键只生成一张单）",
        ),
    )
    rejected_card = SKELETONS["rejected"]
    return (
        '<section class="section" data-section="confirm-feedback">'
        '<h2 class="section-title">确认反馈（本地演示）</h2>'
        '<p class="section-note">点「确认写回」：卡片原地更新为「已写回 + 回执号」；'
        "再点「重复确认（演示幂等）」不会二次写回；点「退回」给出退回反馈。"
        "真实交互由 IM 回调处理器完成，走同一状态机。</p>"
        '<div class="demo-card card-cell" data-demo-card>'
        '<div class="demo-views">'
        f'<div data-demo-view="judged">{render_card_html(judged_card)}</div>'
        f'<div data-demo-view="written_back" hidden>{render_card_html(confirmed_card)}</div>'
        f'<div data-demo-view="rejected" hidden>{render_card_html(rejected_card)}</div>'
        "</div>"
        '<p class="demo-feedback" data-demo-feedback role="status" aria-live="polite">'
        "当前状态：待确认（judged）</p>"
        "</div>"
        "</section>"
    )


def _long_rows(total: int = LONG_TABLE_TOTAL) -> tuple[DiffRow, ...]:
    """构造长表演示行（230 行触发分页；数据是演示用，不是业务数据）。"""
    rows: list[DiffRow] = []
    for index in range(total):
        item_code, item_name = _LONG_ITEMS[index % len(_LONG_ITEMS)]
        billed = 9 + (index % 5)
        billable = 9 + (index % 3)
        diff = max(billed - billable, 0)
        stay_no = mask_stay_no(f"S2026-{1000 + (index % 46):04d}")
        row_ref = f"csv:daily_fee_detail!F{index + 2}"
        rows.append(
            DiffRow(
                stay_no=stay_no,
                item_code=item_code,
                item_name=item_name,
                billed_days=billed,
                billable_days=billable,
                diff_days=diff,
                row_ref=row_ref,
            )
        )
    return tuple(rows)


def _long_rows_payload(rows: tuple[DiffRow, ...]) -> list[dict[str, object]]:
    return [
        {
            "stay_no": row.stay_no,
            "item_code": row.item_code,
            "item_name": row.item_name,
            "billed_days": row.billed_days,
            "billable_days": row.billable_days,
            "diff_days": row.diff_days,
            "row_ref": row.row_ref,
            "ref_label": anchor_label(row.row_ref),
            "ref_href": anchor_href(row.row_ref),
        }
        for row in rows
    ]


def _long_table_section() -> str:
    """明细表分页样张：230 行 → 第 1 页 200 行 + 上一页/下一页；脚本可在本地翻页。"""
    rows = _long_rows()
    table_html = detail_table(
        DetailTable(
            columns=DETAIL_COLUMNS,
            rows=rows,
            max_rows=DETAIL_PAGE_SIZE,
            footer_note=f"分页演示：共 {len(rows)} 行，每页 {DETAIL_PAGE_SIZE} 行；超过 200 行自动分页，表头粘顶。",
            page=1,
            page_size=DETAIL_PAGE_SIZE,
        )
    )
    payload = json.dumps(_long_rows_payload(rows), ensure_ascii=False).replace("</", "<\\/")
    meta = paginate_rows(len(rows), 1, DETAIL_PAGE_SIZE)
    return (
        '<section class="section" data-section="long-table">'
        f'<h2 class="section-title">明细表分页样张（{len(rows)} 行）</h2>'
        '<p class="section-note">超过 200 行自动分页：粘性表头、数值列右对齐 + 等宽数字；'
        f"共 {meta['pages']} 页，点「下一页」在本地切换（演示数据，不读批次）。</p>"
        f'<div data-fee-long-table>{table_html}</div>'
        f'<script type="application/json" data-fee-long-rows>{payload}</script>'
        "</section>"
    )


def render_preview_page() -> str:
    """生成整页 HTML（源码里不写死任何色值）。"""
    body = f"""
{_states_section()}

{_demo_section()}

{_long_table_section()}

<section class="section">
  <h2 class="section-title">七态样张</h2>
  <p class="section-note">默认 / 悬停 / 按下 / 焦点可见 / 禁用；加载与空错见上方状态总览。文案与令牌取值见 fee_audit/card/states.py。</p>
  {_state_sample()}
</section>

<section class="section">
  <h2 class="section-title">七态文案与令牌取值</h2>
  {_state_table()}
</section>

<section class="section">
  <h2 class="section-title">判定色调对照</h2>
  <p class="section-note">颜色不单独承载含义：每个状态同时给图标与文字。</p>
  {_tone_table()}
</section>

<section class="section">
  <h2 class="section-title">九个组件</h2>
  {_component_list()}
</section>
"""
    return (
        _page_head("住院按日计费核查系统 · 卡片预览")
        + "<body>\n"
        '<div class="page">\n'
        '<h1 class="page-title">住院按日计费核查系统 · 卡片预览</h1>\n'
        '<p class="page-sub">IM 卡片各状态的本地渲染（开发与截图验收工具）。'
        "样式全部来自 design-system/tokens.css 与 fee_audit/card/card.css，页面源码不写死任何色值。</p>\n"
        f"{body}\n"
        "</div>\n"
        f"<script>{_PREVIEW_JS}</script>\n"
        "</body>\n</html>\n"
    )


def render_state_page(name: str) -> str:
    """生成单态截图页（只放一张卡片，给 ``--states`` 逐态截图用）。"""
    if name not in SKELETONS:
        raise KeyError(f"没有这个状态样例：{name!r}（可选：{', '.join(SKELETONS)}）")
    label = STATE_SHOT_LABELS.get(name, name)
    return (
        _page_head(f"住院按日计费核查 · {label}")
        + "<body>\n"
        '<div class="shot-page">\n'
        f'<p class="section-note">{escape(label)} · <code>{escape(name)}</code></p>\n'
        f"{render_card_html(SKELETONS[name])}\n"
        "</div>\n"
        "</body>\n</html>\n"
    )


def build_page() -> Path:
    """生成预览页文件，返回路径。"""
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_PAGE.write_text(render_preview_page(), encoding="utf-8")
    return PREVIEW_PAGE


def take_screenshot(out_name: str = "card-skeleton.png", width: int = 1280, height: int = 2400, *, scale: int = 1) -> Path:
    """把预览页截图落 ``docs/screenshots/``。"""
    page = build_page()
    out = SHOTS_DIR / out_name
    _take_png(page, out, width, height, scale=scale)
    return out


def take_state_screenshots(names: list[str] | None = None, *, width: int = 760, height: int = 1000) -> list[Path]:
    """每个状态各截一张真实渲染图：``docs/screenshots/state-<name>.png``。"""
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    targets = names or list(STATE_SHOT_LABELS)
    outs: list[Path] = []
    for name in targets:
        tmp = DOCS_DIR / f".state-shot-{name}.html"
        try:
            tmp.write_text(render_state_page(name), encoding="utf-8")
            out = SHOTS_DIR / f"state-{name}.png"
            _take_png(tmp, out, width, height)
            outs.append(out)
        finally:
            if tmp.exists():
                tmp.unlink()
    return outs


def take_width_screenshots(*, widths: tuple[int, ...] = (1440, 1024, 768)) -> list[Path]:
    """预览页在 1440 / 1024 / 768 三档宽度各截一张：``docs/screenshots/preview-<width>.png``。"""
    page = build_page()
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    outs: list[Path] = []
    for width in widths:
        height = 1700 if width >= 1024 else 1900
        out = SHOTS_DIR / f"preview-{width}.png"
        _take_png(page, out, width, height)
        outs.append(out)
    return outs


# ---------------------------------------------------------------------------
# 证据页：群内回复指令确认 / 基准清单导出片段（真实运行产物，不是设计稿）
# ---------------------------------------------------------------------------


def _evidence_conclusion_records(batch_id: str) -> list[dict[str, Any]]:
    """取批次结论：优先 reports/<batch>/conclusion.json；不在（未跑过 / 已清理）则用同批样例实跑到临时目录。"""
    reports_path = PROJECT_ROOT / "reports" / batch_id / "conclusion.json"
    if reports_path.is_file():
        return load_conclusion(reports_path)
    sample_dir = PROJECT_ROOT / "tests" / "samples" / batch_id
    if sample_dir.is_dir():
        from fee_audit.catalog.schema import load_catalog
        from fee_audit.report.batch_runner import run_batch

        with tempfile.TemporaryDirectory(prefix="fee-audit-evidence-") as tmp:
            run_batch(str(sample_dir), tmp, load_catalog())
            return load_conclusion(Path(tmp) / batch_id / "conclusion.json")
    raise RuntimeError(
        f"找不到批次 {batch_id} 的结论；先跑 python -m fee_audit.cli run --batch tests/samples/{batch_id} --out reports/"
    )


def build_reply_evidence(
    *,
    batch_id: str = "batch_20260315",
    operator: str = "E1001",
    message_text: str = "王老师，请确认第 1 笔，谢谢",
    ticket_no: str = "T-20260315-0001",
    timestamp: str = "2026-12-15T09:30:00Z",
) -> dict[str, Any]:
    """真实跑一遍群回复确认（内存状态库 + 注入回执号出站，无网络请求），返回回落库结果与回报文案。"""
    from fee_audit.im.reply_command import ReplyCommandHandler, ReplyMessage
    from fee_audit.state import store as state_store

    records = _evidence_conclusion_records(batch_id)
    conn = state_store.open_store(":memory:")
    outbound_payloads: list[dict[str, Any]] = []

    def outbound(payload: Any) -> dict[str, Any]:
        outbound_payloads.append(dict(payload))
        return {"ticket_no": ticket_no, "http_status": 201}

    try:
        state_store.save_batch(
            conn,
            batch_id,
            catalog_version=str(records[0].get("catalog_version") or ""),
            stay_count=len({str(r["stay_no"]) for r in records}),
            verdict_count=len(records),
            status="judged",
            meta={"source": "preview-evidence"},
        )
        state_store.save_verdicts(conn, batch_id, records)
        handler = ReplyCommandHandler(conn, whitelist=[operator], outbound=outbound, now=lambda: timestamp)
        result = handler.handle(
            ReplyMessage(
                text=message_text,
                sender_id=operator,
                message_id="evidence-msg-1",
                chat_id="evidence-chat",
            ),
            batch_id=batch_id,
        )
        stay_no = str(result.get("stay_no") or "")
        item_code = str(result.get("item_code") or "")
        row = state_store.get_verdict(conn, batch_id, stay_no, item_code) if stay_no and item_code else None
        receipts = state_store.list_receipts(conn, batch_id)
        transitions = (
            [(t["from_state"], t["to_state"]) for t in state_store.list_transitions(conn, batch_id, stay_no=stay_no, item_code=item_code)]
            if stay_no and item_code
            else []
        )
    finally:
        conn.close()

    return {
        "batch_id": batch_id,
        "operator": operator,
        "message_text": message_text,
        "ticket_no": ticket_no,
        "timestamp": timestamp,
        "result": result,
        "reply": str(result.get("reply") or ""),
        "outcome": result.get("outcome"),
        "item_no": result.get("item_no"),
        "state_before": result.get("state_before"),
        "state_after": result.get("state_after"),
        "stay_no_masked": mask_stay_no(stay_no) if stay_no else "",
        "item_code": item_code,
        "item_name": row.get("item_name") if row is not None else None,
        "outbound_calls": len(outbound_payloads),
        "receipts": len(receipts),
        "transitions": transitions,
    }


def render_reply_command_page(**kwargs: Any) -> str:
    """群内回复指令确认证据页：真实 handler 返回值排成群聊片段 + 落库事实卡。"""
    evidence = build_reply_evidence(**kwargs)
    result = evidence["result"]
    if not result.get("ok") or not evidence["reply"]:
        raise RuntimeError(
            f"群回复确认未成功，无法生成证据页：{result.get('message')}（outcome={result.get('outcome')}）"
        )
    transitions = " → ".join(f"{a}→{b}" for a, b in evidence["transitions"]) or "—"
    facts = [
        ("批次", evidence["batch_id"]),
        (
            "命中的笔",
            f"第 {evidence['item_no']} 笔 · {evidence['stay_no_masked']} · {evidence['item_name'] or ''}（{evidence['item_code']}）",
        ),
        ("状态", f"{evidence['state_before']} → {evidence['state_after']}"),
        ("回执号 / 出站", f"{evidence['ticket_no']} · 出站 {evidence['outbound_calls']} 次 · 回执 {evidence['receipts']} 条"),
        ("状态迁移轨迹", transitions),
        ("操作人 / 白名单", f"{evidence['operator']}（在 CF_REPLY_WHITELIST 白名单内）"),
    ]
    fact_html = "".join(
        f'<div class="fact"><span class="fact__k">{escape(name)}</span><span class="fact__v">{escape(str(value))}</span></div>'
        for name, value in facts
    )
    operator_initial = (evidence["operator"] or "?")[:1]
    body = (
        '<main class="evidence">'
        "<header>"
        '<h1 class="evidence__title">群内回复指令确认（真实运行产物）</h1>'
        '<p class="evidence__note">长连接 / 卡片回调不可用时的兜底入口：群消息经 ReplyCommandHandler 解析 → '
        "工号白名单核验 → 与卡片按钮共用的状态机与幂等写回出口。下方群消息与机器人回报文案来自本次实跑返回值"
        "（住院号已脱敏），不是手写示意。</p>"
        "</header>"
        '<section class="chat" aria-label="群聊片段">'
        f'<div class="chat__meta">住院计费核查群 · 样例片段 · {escape(str(evidence["timestamp"]))}</div>'
        '<div class="chat__row">'
        f'<div class="chat__avatar">{escape(operator_initial)}</div>'
        '<div class="chat__bubble">'
        f'<div class="chat__who">{escape(evidence["operator"])}（医保办结算审核岗）</div>'
        f'<div class="chat__text">{escape(evidence["message_text"])}</div>'
        "</div></div>"
        '<div class="chat__row">'
        '<div class="chat__avatar">核</div>'
        '<div class="chat__bubble chat__bubble--bot">'
        '<div class="chat__who">住院计费核查助手</div>'
        f'<div class="chat__text">{escape(evidence["reply"])}</div>'
        "</div></div>"
        "</section>"
        "<section>"
        '<p class="evidence__label">本次实跑的落库结果</p>'
        f'<div class="facts">{fact_html}</div>'
        "</section>"
        '<p class="evidence__note">生成方式：python -m fee_audit.preview --evidence'
        "（真实执行 ReplyCommandHandler；出站以注入回执号替身验证幂等，无网络请求）</p>"
        "</main>"
    )
    return _page_head("群内回复指令确认 · 真实运行产物", _EVIDENCE_CSS) + "<body>\n" + body + "\n</body>\n</html>\n"


def build_baseline_evidence(*, batch_id: str = "batch_20260315") -> dict[str, Any]:
    """真实跑一遍基准清单导出（export_baseline + format_baseline_summary），返回命令、终端行与清单数据。"""
    from fee_audit.catalog.schema import load_catalog
    from fee_audit.report.baseline import export_baseline, format_baseline_summary

    catalog = load_catalog()
    command = f"python -m fee_audit.cli export --batch {batch_id} --reports reports/"
    reports_path = PROJECT_ROOT / "reports" / batch_id / "conclusion.json"
    if reports_path.is_file():
        exported = export_baseline(str(PROJECT_ROOT / "reports"), batch_id, catalog)
        source = str(reports_path.relative_to(PROJECT_ROOT)).replace("\\", "/")
    else:
        sample_dir = PROJECT_ROOT / "tests" / "samples" / batch_id
        if not sample_dir.is_dir():
            raise RuntimeError(
                f"找不到批次 {batch_id} 的结论或样例；先跑 python -m fee_audit.cli run --batch tests/samples/{batch_id} --out reports/"
            )
        from fee_audit.report.batch_runner import run_batch

        with tempfile.TemporaryDirectory(prefix="fee-audit-baseline-") as tmp:
            run_batch(str(sample_dir), tmp, catalog)
            exported = export_baseline(tmp, batch_id, catalog, now="2026-12-15T09:40:00Z")
        source = f"tests/samples/{batch_id}（实跑到临时目录后导出）"
    baseline = exported["baseline"]
    return {
        "batch_id": batch_id,
        "command": command,
        "stdout_lines": format_baseline_summary(baseline),
        "baseline": baseline,
        "source": source,
        "path": exported["path"],
    }


def render_baseline_export_page(*, batch_id: str = "batch_20260315", json_lines: int = 26) -> str:
    """基准清单导出片段证据页：真实命令输出 + 清单条目表 + baseline.json 片段。"""
    evidence = build_baseline_evidence(batch_id=batch_id)
    baseline = evidence["baseline"]
    term_text = f"$ {evidence['command']}\n" + "\n".join(evidence["stdout_lines"])
    rows: list[str] = []
    for entry in (baseline.get("entries") or {}).values():
        days = entry.get("max_billable_days")
        days_text = "—" if days is None else f"{days} 天"
        exempted = int(entry.get("exempted_days") or 0)
        note = entry.get("unavailable_reason") or (f"合法豁免 {exempted} 天" if exempted else "—")
        rows.append(
            "<tr>"
            f"<td>{escape(str(entry['stay_no']))}</td>"
            f"<td>{escape(str(entry['item_code']))} {escape(str(entry.get('item_name') or ''))}</td>"
            f"<td>{escape(str(entry['verdict']))}</td>"
            f'<td class="num">{escape(days_text)}</td>'
            f'<td class="num">{exempted}</td>'
            f"<td>{escape(str(entry.get('status')))}</td>"
            f"<td>{escape(str(note))}</td>"
            "</tr>"
        )
    summary = baseline.get("summary") or {}
    # 按 baseline.json 落盘顺序截取（不排序键）：首屏即可看到 daily_items 与首条条目的 max_billable_days
    snippet = "\n".join(
        json.dumps(baseline, ensure_ascii=False, indent=2).splitlines()[:json_lines]
    )
    label_entries = (
        f"清单条目（{summary.get('entries', 0)} 条按日项目 · 可计 {summary.get('with_max_days', 0)} · "
        f"不可判定 {summary.get('undetermined', 0)} · 跳过非按日 {summary.get('skipped_non_daily', 0)}）"
    )
    body = (
        '<main class="evidence">'
        "<header>"
        '<h1 class="evidence__title">合规按日计费基准清单 · 导出片段（真实运行产物）</h1>'
        '<p class="evidence__note">第二出口：收费处开单前按 住院号 + 项目编码 自查「该患者该按日项目最多可计天数」。'
        "只读产物，不写回 HIS、不触发核查单；不可判定不反推。下方终端输出、表格与 JSON 片段均来自本次实跑。</p>"
        "</header>"
        "<section>"
        '<p class="evidence__label">真实命令输出</p>'
        f'<pre class="term">{escape(term_text)}</pre>'
        "</section>"
        "<section>"
        f'<p class="evidence__label">{escape(label_entries)}</p>'
        '<table class="evidence-table"><thead><tr><th>住院号</th><th>项目</th><th>判定</th>'
        '<th class="num">最多可计</th><th class="num">合法豁免</th><th>状态</th><th>说明</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table>'
        "</section>"
        "<section>"
        f'<p class="evidence__label">baseline.json 片段（前 {int(json_lines)} 行 · 口径版本 '
        f'{escape(str(baseline.get("catalog_version")))}）</p>'
        # 文本节点内的引号无需转义：保留 JSON 原样（& < > 仍转义），README 与测试可直接比对字面量
        f'<pre class="term">{escape(snippet, quote=False)}</pre>'
        "</section>"
        '<p class="evidence__note">生成方式：python -m fee_audit.preview --evidence（调 report/baseline.export_baseline 实跑导出）</p>'
        "</main>"
    )
    return _page_head("合规按日计费基准清单 · 导出片段", _EVIDENCE_CSS) + "<body>\n" + body + "\n</body>\n</html>\n"


def take_evidence_screenshots(
    *,
    width_reply: int = 920,
    height_reply: int = 980,
    width_baseline: int = 1200,
    height_baseline: int = 1680,
) -> list[Path]:
    """截两张证据图：``reply-command.png``（群回复确认）与 ``baseline-export.png``（基准清单导出片段）。"""
    DOCS_DIR.mkdir(parents=True, exist_ok=True)
    SHOTS_DIR.mkdir(parents=True, exist_ok=True)
    EVIDENCE_REPLY_PAGE.write_text(render_reply_command_page(), encoding="utf-8")
    EVIDENCE_BASELINE_PAGE.write_text(render_baseline_export_page(), encoding="utf-8")
    outs: list[Path] = []
    out_reply = SHOTS_DIR / REPLY_SHOT_NAME
    _take_png(EVIDENCE_REPLY_PAGE, out_reply, width_reply, height_reply)
    outs.append(out_reply)
    out_baseline = SHOTS_DIR / BASELINE_SHOT_NAME
    _take_png(EVIDENCE_BASELINE_PAGE, out_baseline, width_baseline, height_baseline)
    outs.append(out_baseline)
    return outs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="生成卡片预览页与真实运行证据页（可选截图）")
    parser.add_argument("--screenshot", action="store_true", help="生成 HTML 后截整页到 card-skeleton.png")
    parser.add_argument("--states", action="store_true", help="每个状态各截一张 state-<name>.png")
    parser.add_argument("--widths", action="store_true", help="1440 / 1024 / 768 三档宽度截图")
    parser.add_argument("--all-shots", action="store_true", help="截整页 + 每态 + 三档宽度")
    parser.add_argument("--evidence", action="store_true", help="证据图：群内回复指令确认 reply-command.png + 基准清单导出片段 baseline-export.png")
    parser.add_argument("--open", action="store_true", help="生成后用系统默认浏览器打开")
    args = parser.parse_args(argv)

    page = build_page()
    print(f"已生成 {page.relative_to(PROJECT_ROOT)}")

    if args.screenshot or args.all_shots:
        shot = take_screenshot()
        print(f"已截图 {shot.relative_to(PROJECT_ROOT)}（{shot.stat().st_size} 字节）")
    if args.states or args.all_shots:
        for shot in take_state_screenshots():
            print(f"已截图 {shot.relative_to(PROJECT_ROOT)}（{shot.stat().st_size} 字节）")
    if args.widths or args.all_shots:
        for shot in take_width_screenshots():
            print(f"已截图 {shot.relative_to(PROJECT_ROOT)}（{shot.stat().st_size} 字节）")
    if args.evidence:
        for shot in take_evidence_screenshots():
            print(f"已截图 {shot.relative_to(PROJECT_ROOT)}（{shot.stat().st_size} 字节）")

    if args.open:
        subprocess.run(["open" if sys.platform == "darwin" else "start", str(page)], check=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
