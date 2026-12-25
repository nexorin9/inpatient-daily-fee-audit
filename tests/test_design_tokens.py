"""设计令牌契约测试。

守的是 ``uis/UI_BASELINE.md`` 的硬约束，不是「文件存在」这种空断言：

* 令牌唯一真源是 ``design-system/tokens.css``，``tokens.json`` 必须与它一致
  （改了 CSS 不重新生成 JSON = 漂移 = 直接失败）；
* 语义四色 / 八档字号阶梯 / 四档动效时长 / 圆角 / 阴影 / 焦点环必须齐全；
* 字号必须是 rem（不是 px），焦点可见与 reduced-motion 降级必须在；
* 令牌文件之外不得出现裸色值，代码里不得出现 emoji 当图标；
* 图标必须是 Phosphor 内联 SVG（currentColor + path），尺寸取自令牌。

跑法::

    python3 -m pytest tests/test_design_tokens.py -q
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DESIGN_DIR = PROJECT_ROOT / "design-system"
TOKENS_CSS = DESIGN_DIR / "tokens.css"
TOKENS_JSON = DESIGN_DIR / "tokens.json"
SYNC_SCRIPT = DESIGN_DIR / "sync_tokens.py"

sys.path.insert(0, str(PROJECT_ROOT))

from fee_audit.card.icons import ICON_ROLE, ICON_TONE, SIZE_TOKENS, icon_names, icon_svg  # noqa: E402
from fee_audit.card.tokens import token  # noqa: E402

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\u2600-\u27BF"
    "\U0001F1E6-\U0001F1FF"
    "\U00002B00-\U00002BFF"
    "]"
)
PX_FONT_RE = re.compile(r"font-size\s*:\s*\d+px", re.I)

#: 令牌文件之外允许出现裸色值的目录（生成器原稿、样张页）
TOKEN_DIR_NAMES = ("design-system",)


def _code_files() -> list[Path]:
    """参与裸色值 / emoji 扫描的代码文件。"""
    suffix_allow = {".py", ".html", ".css", ".js", ".jsx", ".ts", ".tsx", ".vue", ".svelte"}
    skip_dirs = {".git", "__pycache__", ".pytest_cache", "node_modules", "reports"}
    out: list[Path] = []
    for path in PROJECT_ROOT.rglob("*"):
        if not path.is_file() or path.suffix.lower() not in suffix_allow:
            continue
        if any(part in skip_dirs for part in path.parts):
            continue
        out.append(path)
    return out


def _is_token_file(path: Path) -> bool:
    return path.name in {"tokens.css", "tokens.json"} or any(
        part in TOKEN_DIR_NAMES for part in path.parts
    )


# ---------------------------------------------------------------------------
# 唯一真源与漂移
# ---------------------------------------------------------------------------


def test_tokens_css_is_the_source_of_truth():
    assert TOKENS_CSS.is_file(), "design-system/tokens.css 是唯一真源，必须存在"
    assert TOKENS_JSON.is_file(), "design-system/tokens.json 必须由同步器生成"
    text = TOKENS_CSS.read_text(encoding="utf-8")
    assert ":root" in text, "tokens.css 必须用 :root 声明自定义属性"
    assert "--color-primary" in text


def test_tokens_json_has_no_drift():
    """tokens.json 必须与 tokens.css 逐字节一致（否则 Python 侧读到旧色值）。"""
    proc = subprocess.run(
        [sys.executable, str(SYNC_SCRIPT), "--check"],
        capture_output=True,
        text=True,
        cwd=str(PROJECT_ROOT),
    )
    assert proc.returncode == 0, f"令牌漂移：{proc.stdout}{proc.stderr}"
    assert "一致" in proc.stdout


def test_sync_script_is_deterministic():
    """同样的 CSS 跑两次，生成的 JSON 必须逐字节相同。"""
    before = TOKENS_JSON.read_text(encoding="utf-8")
    subprocess.run(
        [sys.executable, str(SYNC_SCRIPT)], capture_output=True, text=True, cwd=str(PROJECT_ROOT)
    )
    after = TOKENS_JSON.read_text(encoding="utf-8")
    assert before == after, "令牌生成不是确定性的（键序或格式不稳定）"


# ---------------------------------------------------------------------------
# 令牌内容完整性
# ---------------------------------------------------------------------------


def test_semantic_four_colors_present():
    """语义四色 + 各自的淡底 / 描边 / 前景，一个都不能少。"""
    flat = token_map()
    for name in ("danger", "warning", "success", "info"):
        for suffix in ("", "-subtle", "-border", "-text"):
            key = f"color_{name}{suffix}"
            assert key in flat, f"缺少语义令牌 {key}"
            assert HEX_RE.fullmatch(flat[key]), f"{key} 不是合法色值"


def token_map() -> dict[str, str]:
    """把 tokens.json 摊平成 ``{分组_键: 值}``。"""
    data = json.loads(TOKENS_JSON.read_text(encoding="utf-8"))
    flat: dict[str, str] = {}
    for group, members in data.items():
        if not isinstance(members, dict):
            continue
        for key, value in members.items():
            if isinstance(value, str):
                flat[f"{group}_{key}"] = value
    return flat


def test_type_scale_has_eight_steps_and_uses_rem():
    """字号阶梯 8 档，且必须是 rem（px 会被 UI_BASELINE 判不合格）。"""
    text = TOKENS_CSS.read_text(encoding="utf-8")
    assert not PX_FONT_RE.search(text), "tokens.css 里出现了 px 字号，必须用 rem"
    steps = ["2xs", "xs", "sm", "base", "lg", "xl", "2xl", "3xl", "4xl"]
    for step in steps:
        value = token(f"text.{step}")
        assert value.endswith("rem"), f"--text-{step} 不是 rem：{value}"


def test_four_motion_durations():
    """动效只有四档时长：120 / 180 / 240 / 320ms。"""
    expected = {"1": "120ms", "2": "180ms", "3": "240ms", "4": "320ms"}
    for key, value in expected.items():
        assert token(f"duration.{key}") == value


def test_radius_shadow_ring_present():
    assert token("radius.sm") and token("radius.md") and token("radius.lg")
    for level in ("1", "2", "3"):
        assert token(f"shadow.{level}")
    assert token("color.ring")


def test_focus_visible_and_reduced_motion_present():
    """焦点可见与动效降级是基线红线，缺一不可。"""
    text = TOKENS_CSS.read_text(encoding="utf-8")
    assert ":focus-visible" in text
    assert "prefers-reduced-motion" in text
    # 注释里写着「禁止 outline: none」也算命中，判定前先剥掉注释
    code_only = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    assert not re.search(r"outline\s*:\s*(none|0)", code_only, re.I), "不允许 outline: none 了事"


def test_font_stack_is_chinese_system_stack():
    """中文字体栈必须落到系统字体，不联网加载。"""
    font = token("font.sans")
    for expected in ("PingFang SC", "Microsoft YaHei"):
        assert expected in font
    assert "http" not in font.lower(), "字体栈里不允许出现联网地址"


# ---------------------------------------------------------------------------
# 纪律：裸色值与 emoji
# ---------------------------------------------------------------------------


def test_no_bare_hex_outside_token_files():
    offenders: list[str] = []
    for path in _code_files():
        if _is_token_file(path):
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        count = len(HEX_RE.findall(text))
        if count:
            offenders.append(f"{path.relative_to(PROJECT_ROOT)}: {count} 处")
    assert not offenders, "令牌文件之外出现裸色值：" + "；".join(offenders)


def test_no_emoji_as_icon():
    offenders: list[str] = []
    for path in _code_files():
        if path.suffix.lower() not in {".py", ".html", ".css", ".js", ".jsx", ".tsx", ".vue"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        count = len(EMOJI_RE.findall(text))
        if count:
            offenders.append(f"{path.relative_to(PROJECT_ROOT)}: {count} 处")
    assert not offenders, "emoji 不得作图标：" + "；".join(offenders)


# ---------------------------------------------------------------------------
# 图标契约
# ---------------------------------------------------------------------------


def test_every_semantic_role_resolves_to_an_icon():
    for role in ICON_ROLE:
        svg = icon_svg(role)
        assert svg.startswith("<svg")
        assert "<path" in svg


def test_icon_svg_uses_currentcolor_and_no_color_literal():
    svg = icon_svg("confirm", tone="success")
    assert 'fill="currentColor"' in svg
    assert not HEX_RE.search(svg), "SVG 里不允许内联色值"


def test_icon_size_comes_from_token():
    for size, token_path in SIZE_TOKENS.items():
        svg = icon_svg("basis", size=size)
        expected = round(float(token(token_path).removesuffix("rem")) * 16, 4)
        assert f'width="{expected:g}"' in svg


def test_icon_tone_is_token_name_not_value():
    """色调只允许写令牌名（color.danger），不写色值。"""
    for tone, token_path in ICON_TONE.items():
        assert token_path.startswith("color.")
        assert HEX_RE.search(token_path) is None


def test_unknown_icon_raises():
    with pytest.raises(KeyError):
        icon_svg("not-an-icon")
    with pytest.raises(KeyError):
        icon_svg("confirm", tone="rainbow")
    with pytest.raises(KeyError):
        icon_svg("confirm", size="huge")


def test_icon_module_exposes_geometry():
    names = icon_names()
    assert len(names) >= 8
    assert "check-circle" in names and "x-circle" in names
