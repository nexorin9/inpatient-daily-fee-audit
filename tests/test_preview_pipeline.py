"""任务 46：卡片预览渲染与截图管线（Playwright 优先 / 本机 Chrome·Edge 回退 / 三档宽度）。"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from fee_audit import preview  # noqa: E402

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------------------
# 假 Playwright：记录 launch / context / goto / screenshot 调用顺序
# ---------------------------------------------------------------------------


class _FakeSyncPlaywright:
    def __init__(self, log: list, *, fail_enter: bool = False):
        self.log = log
        self.fail_enter = fail_enter

    def __enter__(self):
        if self.fail_enter:
            raise RuntimeError("Executable doesn't exist at chromium")
        return _FakePlaywright(self.log)

    def __exit__(self, *exc):
        return False


class _FakePlaywright:
    def __init__(self, log: list):
        self.log = log
        self.chromium = _FakeChromium(log)


class _FakeChromium:
    def __init__(self, log: list):
        self.log = log

    def launch(self):
        self.log.append(("launch",))
        return _FakeBrowser(self.log)


class _FakeBrowser:
    def __init__(self, log: list):
        self.log = log

    def new_context(self, *, viewport, device_scale_factor=1):
        self.log.append(("new_context", viewport["width"], viewport["height"], device_scale_factor))
        return _FakeContext(self.log)

    def close(self):
        self.log.append(("browser.close",))


class _FakeContext:
    def __init__(self, log: list):
        self.log = log

    def new_page(self):
        return _FakeTab(self.log)


class _FakeTab:
    def __init__(self, log: list):
        self.log = log

    def goto(self, url):
        self.log.append(("goto", url))

    def wait_for_timeout(self, ms):
        self.log.append(("wait", ms))

    def screenshot(self, *, path, full_page):
        self.log.append(("screenshot", path, full_page))
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(PNG_MAGIC + b"0" * 32)


def _patch_dirs(tmp_path: Path, monkeypatch) -> tuple[Path, Path]:
    docs = tmp_path / "docs"
    shots = docs / "screenshots"
    monkeypatch.setattr(preview, "DOCS_DIR", docs)
    monkeypatch.setattr(preview, "SHOTS_DIR", shots)
    monkeypatch.setattr(preview, "PREVIEW_PAGE", docs / "preview-cards.html")
    return docs, shots


# ---------------------------------------------------------------------------
# Playwright 优先
# ---------------------------------------------------------------------------


def test_截图统一入口_Playwright可用时优先并固定viewport截整页(tmp_path: Path, monkeypatch):
    log: list = []
    monkeypatch.setattr(preview, "_load_sync_playwright", lambda: (lambda: _FakeSyncPlaywright(log)))
    page_html = tmp_path / "page.html"
    page_html.write_text("<html><body>预览</body></html>", encoding="utf-8")
    out = tmp_path / "shots" / "sample.png"

    driver = preview._take_png(page_html, out, 1440, 1000)

    assert driver == preview.PREVIEW_DRIVER_PLAYWRIGHT == "playwright"
    assert out.exists() and out.read_bytes().startswith(PNG_MAGIC)
    assert ("launch",) in log
    assert ("new_context", 1440, 1000, 1) in log
    assert ("goto", page_html.resolve().as_uri()) in log
    assert ("screenshot", str(out), True) in log
    assert ("browser.close",) in log


def test_三档宽度_Playwright路径按1440_1024_768各截一张(tmp_path: Path, monkeypatch):
    log: list = []
    monkeypatch.setattr(preview, "_load_sync_playwright", lambda: (lambda: _FakeSyncPlaywright(log)))
    docs, shots = _patch_dirs(tmp_path, monkeypatch)

    outs = preview.take_width_screenshots()

    assert preview.take_width_screenshots.__kwdefaults__["widths"] == (1440, 1024, 768)
    assert [p.name for p in outs] == ["preview-1440.png", "preview-1024.png", "preview-768.png"]
    assert all(p.parent == shots for p in outs)
    assert all(p.exists() and p.read_bytes().startswith(PNG_MAGIC) for p in outs)
    assert (docs / "preview-cards.html").exists(), "三档宽度截图前应先生成预览页 HTML"
    viewports = [(c[1], c[2]) for c in log if c[0] == "new_context"]
    assert viewports == [(1440, 1700), (1024, 1700), (768, 1900)]
    assert len([c for c in log if c[0] == "screenshot"]) == 3


def test_每态截图_Playwright路径覆盖全部状态且清理临时页(tmp_path: Path, monkeypatch):
    log: list = []
    monkeypatch.setattr(preview, "_load_sync_playwright", lambda: (lambda: _FakeSyncPlaywright(log)))
    docs, shots = _patch_dirs(tmp_path, monkeypatch)

    outs = preview.take_state_screenshots()

    assert [p.name for p in outs] == [f"state-{name}.png" for name in preview.STATE_SHOT_LABELS]
    assert len(outs) == 9
    assert all(p.exists() and p.read_bytes().startswith(PNG_MAGIC) for p in outs)
    assert not list(docs.glob(".state-shot-*.html")), "单态临时 HTML 截完即删"
    assert len(log) >= 9 * 5


# ---------------------------------------------------------------------------
# 本机 Chrome / Edge 回退与失败提示
# ---------------------------------------------------------------------------


def test_未装Playwright时回退本机浏览器headless(tmp_path: Path, monkeypatch):
    log: list = []
    monkeypatch.setattr(preview, "_load_sync_playwright", lambda: None)
    monkeypatch.setattr(preview, "_find_browser", lambda: Path("/opt/chrome"))

    def fake_screenshot(browser, page, out, width, height, *, scale=1):
        log.append((str(browser), str(page), str(out), width, height, scale))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(PNG_MAGIC)

    monkeypatch.setattr(preview, "_screenshot", fake_screenshot)
    page_html = tmp_path / "p.html"
    page_html.write_text("<html></html>", encoding="utf-8")
    out = tmp_path / "x.png"

    driver = preview._take_png(page_html, out, 768, 1900)

    assert driver == preview.PREVIEW_DRIVER_BROWSER == "chrome-headless"
    assert log == [(str(Path("/opt/chrome")), str(page_html), str(out), 768, 1900, 1)]
    assert out.exists()


def test_Playwright启动失败时回退本机浏览器(tmp_path: Path, monkeypatch):
    log: list = []
    monkeypatch.setattr(
        preview, "_load_sync_playwright", lambda: (lambda: _FakeSyncPlaywright(log, fail_enter=True))
    )
    monkeypatch.setattr(preview, "_find_browser", lambda: Path("/opt/edge"))

    def fake_screenshot(browser, page, out, width, height, *, scale=1):
        log.append(("fallback", str(browser), width, height))
        out.write_bytes(PNG_MAGIC)

    monkeypatch.setattr(preview, "_screenshot", fake_screenshot)
    out = tmp_path / "y.png"

    driver = preview._take_png(tmp_path / "p.html", out, 1024, 1700)

    assert driver == "chrome-headless"
    assert ("fallback", str(Path("/opt/edge")), 1024, 1700) in log
    assert out.exists() and out.read_bytes().startswith(PNG_MAGIC)


def test_两路截图驱动都不可用明确报错(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(preview, "_load_sync_playwright", lambda: None)
    monkeypatch.setattr(preview, "_find_browser", lambda: None)

    with pytest.raises(RuntimeError) as info:
        preview._take_png(tmp_path / "p.html", tmp_path / "o.png", 1440, 1000)
    message = str(info.value)
    assert "找不到截图驱动" in message
    assert "playwright" in message and "chromium" in message


def test_真实渲染截图_本机驱动产出有效PNG(tmp_path: Path):
    if preview._load_sync_playwright() is None and preview._find_browser() is None:
        pytest.skip("本机既无 Playwright 也无 Chrome/Edge，跳过真实渲染")
    page_html = preview.build_page()
    out = tmp_path / "real.png"

    driver = preview._take_png(page_html, out, 1440, 1200)

    assert driver in (preview.PREVIEW_DRIVER_PLAYWRIGHT, preview.PREVIEW_DRIVER_BROWSER)
    data = out.read_bytes()
    assert data.startswith(PNG_MAGIC)
    assert len(data) > 10_000, "真实渲染截图不应是空白小图"


# ---------------------------------------------------------------------------
# 真实运行证据页：群内回复指令确认 / 基准清单导出片段（任务 47）
# ---------------------------------------------------------------------------

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")


def test_证据页_群内回复指令确认来自真实handler():
    page = preview.render_reply_command_page()

    assert "群内回复指令确认" in page
    # 真实 handler 回报文案与落库结果（非手写示意）
    assert "已确认并写回：第 1 笔" in page
    assert "回执号 T-20260315-0001" in page
    assert "judged → written_back" in page
    assert "judged→confirmed → confirmed→written_back" in page
    assert "出站 1 次 · 回执 1 条" in page
    # 群聊片段里的住院号必须脱敏
    assert "S2***01" in page
    assert "S2026-0001" not in page
    # 样式只用令牌，无裸色值
    assert not HEX_RE.search(page)


def test_证据页_基准清单导出片段来自真实导出():
    page = preview.render_baseline_export_page()

    assert "合规按日计费基准清单 · 导出片段" in page
    assert "python -m fee_audit.cli export --batch batch_20260315 --reports reports/" in page
    # 真实导出结果：可计 9 天 / 含豁免 4 天 / 不可判定不反推 / 跳过非按日项目
    assert "最多可计 9 天" in page
    assert "最多可计 4 天（含合法豁免 1 天）" in page
    assert "来源部分缺失：转科科别代码、转科时间列" in page
    assert "清单条目（6 条按日项目 · 可计 5 · 不可判定 1 · 跳过非按日 1）" in page
    assert "baseline.json 片段" in page and '"max_billable_days"' in page
    assert not HEX_RE.search(page)


def test_证据截图入口写出两页两图(tmp_path: Path, monkeypatch):
    docs = tmp_path / "docs"
    shots = docs / "screenshots"
    monkeypatch.setattr(preview, "DOCS_DIR", docs)
    monkeypatch.setattr(preview, "SHOTS_DIR", shots)
    monkeypatch.setattr(preview, "EVIDENCE_REPLY_PAGE", docs / "evidence-reply-command.html")
    monkeypatch.setattr(preview, "EVIDENCE_BASELINE_PAGE", docs / "evidence-baseline-export.html")
    calls: list[tuple] = []

    def fake_take(page, out, width, height, *, scale=1):
        calls.append((page.name, out.name, width, height))
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_bytes(PNG_MAGIC)
        return preview.PREVIEW_DRIVER_BROWSER

    monkeypatch.setattr(preview, "_take_png", fake_take)

    outs = preview.take_evidence_screenshots()

    assert [p.name for p in outs] == ["reply-command.png", "baseline-export.png"]
    assert (docs / "evidence-reply-command.html").is_file()
    assert (docs / "evidence-baseline-export.html").is_file()
    assert calls == [
        ("evidence-reply-command.html", "reply-command.png", 920, 980),
        ("evidence-baseline-export.html", "baseline-export.png", 1200, 1680),
    ]
