"""从 tokens.css 生成 tokens.json（Python 侧读取用）。

方向（单向，不可反转）::

    design-system/tokens.css   ← 唯一真源，人工维护
              |
              |  python3 design-system/sync_tokens.py
              v
    design-system/tokens.json  ← 机器可读，Python 侧（fee_audit/card/…）读取

**tokens.json 不得手改** —— 手改即漂移。`tests/test_design_tokens.py` 每次都会
重跑一次生成并逐字段比对，漂移会直接让测试失败。

用法::

    python3 design-system/sync_tokens.py            # 重新生成 tokens.json
    python3 design-system/sync_tokens.py --check    # 只校验是否同步（漂移时退出码 1）

解析范围：只读 `:root { … }` 块里的自定义属性（`--name: value;`）。
注释、嵌套选择器、base layer 里的规则都不参与解析。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
CSS_PATH = HERE / "tokens.css"
JSON_PATH = HERE / "tokens.json"

# 前缀 -> JSON 分组。长前缀必须排在短前缀前面，否则 `--font-weight-regular`
# 会被 `--font-` 抢先匹配。
PREFIX_MAP: list[tuple[str, str]] = [
    ("--font-weight-", "font_weight"),
    ("--font-variant-numeric", "font"),
    ("--letter-spacing-", "letter_spacing"),
    ("--line-height-", "line_height"),
    ("--row-height-", "row_height"),
    ("--header-height", "row_height"),
    ("--radius-", "radius"),
    ("--shadow-", "shadow"),
    ("--duration-", "duration"),
    ("--ease-", "ease"),
    ("--motion-", "motion"),
    ("--card-", "card"),
    ("--icon-size-", "icon_size"),
    ("--color-", "color"),
    ("--text-", "text"),
    ("--space-", "space"),
    ("--font-", "font"),
]

# 无后缀的单数命名，单独映射
SINGULAR_MAP: dict[str, tuple[str, str]] = {
    "--header-height": ("row_height", "header"),
    "--row-height": ("row_height", "base"),
    "--font-variant-numeric": ("font", "variant_numeric"),
}

ROOT_RE = re.compile(r":root\s*\{(?P<body>[^}]*)\}", re.S)
DECL_RE = re.compile(r"(--[a-z0-9-]+)\s*:\s*(?P<value>[^;]+);")


def _split_key(name: str) -> tuple[str, str]:
    """把自定义属性名映射到 (分组, 键)。"""
    if name in SINGULAR_MAP:
        return SINGULAR_MAP[name]
    for prefix, group in PREFIX_MAP:
        if name.startswith(prefix):
            key = name[len(prefix):]
            return group, key
    raise ValueError(f"令牌 {name} 未纳入分组映射，请补 PREFIX_MAP 或 SINGULAR_MAP")


def parse_tokens_css(css_text: str) -> dict[str, Any]:
    """从 CSS 文本里抽出令牌，按分组嵌套。"""
    root = ROOT_RE.search(css_text)
    if root is None:
        raise ValueError("tokens.css 里没有找到 :root 块")

    grouped: dict[str, Any] = {}
    for match in DECL_RE.finditer(root.group("body")):
        name = match.group(1)
        # CSS 里字体栈是折行写的，取值后把内部空白折成单空格，
        # 让 tokens.json 每个令牌都是单行值（便于逐字段比对与渲染）
        value = " ".join(match.group("value").split())
        group, key = _split_key(name)
        grouped.setdefault(group, {})[key] = value
    return grouped


def render_tokens_json(grouped: dict[str, Any]) -> str:
    """输出确定性的 JSON 文本（键排序固定，便于 diff 与逐字段比对）。"""
    payload = {
        "_meta": {
            "source_of_truth": "design-system/tokens.css",
            "generator": "design-system/sync_tokens.py",
            "note": "由 tokens.css 单向生成，不得手改；漂移由 tests/test_design_tokens.py 拦截。",
        },
        **grouped,
    }
    return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tokens.css → tokens.json 单向同步")
    parser.add_argument("--check", action="store_true", help="只校验是否同步，不写文件")
    args = parser.parse_args(argv)

    css_text = CSS_PATH.read_text(encoding="utf-8")
    grouped = parse_tokens_css(css_text)
    rendered = render_tokens_json(grouped)

    if args.check:
        if not JSON_PATH.exists():
            print(f"[drift] {JSON_PATH.name} 不存在，请运行 python3 design-system/sync_tokens.py", file=sys.stderr)
            return 1
        current = JSON_PATH.read_text(encoding="utf-8")
        if current != rendered:
            print(
                "[drift] tokens.json 与 tokens.css 不一致，请运行 python3 design-system/sync_tokens.py",
                file=sys.stderr,
            )
            return 1
        total = sum(len(v) for v in grouped.values() if isinstance(v, dict))
        print(f"[ok] tokens.json 与 tokens.css 一致（{total} 个令牌，{len(grouped)} 组）")
        return 0

    JSON_PATH.write_text(rendered, encoding="utf-8")
    total = sum(len(v) for v in grouped.values() if isinstance(v, dict))
    print(f"已生成 {JSON_PATH}（{total} 个令牌，{len(grouped)} 组）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
