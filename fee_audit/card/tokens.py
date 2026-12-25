"""设计令牌读取器（Python 侧）。

唯一真源是 ``design-system/tokens.css``；``design-system/tokens.json`` 由
``design-system/sync_tokens.py`` 从真源单向生成，本模块只读 JSON。

**为什么要单独一层**：卡片模板、图标、预览页三处都要按「令牌名」取色取号，
而不是各处写死一个十六进制值。令牌名（如 ``color.danger``）在代码里出现是
允许的，色值本身不是 —— 这样改一次主色或语义色，卡片全部跟着变，
``python3 ../cf_ui_ref.py --audit .`` 也不会报裸色值。

用法::

    from fee_audit.card.tokens import token, rem_to_px

    token("color.danger")        # → 语义色的十六进制值
    token("duration.3")           # → "240ms"
    rem_to_px("0.875rem")         # → 14.0
"""

from __future__ import annotations

import json
import os
from functools import lru_cache
from pathlib import Path
from typing import Any

#: 项目根目录（fee_audit/card/tokens.py → fee_audit → 项目根）
PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 令牌文件默认位置；可用环境变量 CF_TOKENS_FILE 覆盖（测试与打包用）
DEFAULT_TOKENS_FILE = PROJECT_ROOT / "design-system" / "tokens.json"

#: 浏览器根字号基准。CSS 里 1rem = 16px；卡片模板需要 px 数值时按此换算。
ROOT_FONT_PX = 16.0


def tokens_file() -> Path:
    """返回本次读取的令牌文件路径。"""
    override = os.environ.get("CF_TOKENS_FILE")
    return Path(override).expanduser() if override else DEFAULT_TOKENS_FILE


@lru_cache(maxsize=4)
def _load(path: str) -> dict[str, Any]:
    file_path = Path(path)
    if not file_path.is_file():
        raise FileNotFoundError(
            f"找不到设计令牌文件：{file_path}。"
            "请先运行 `python3 design-system/sync_tokens.py` 从 tokens.css 生成。"
        )
    return json.loads(file_path.read_text(encoding="utf-8"))


def all_tokens() -> dict[str, Any]:
    """返回整份令牌（只读副本语义：调用方不应就地修改）。"""
    return dict(_load(str(tokens_file())))


def token(name: str) -> str:
    """按点号路径取令牌值。

    >>> token("duration.3")
    '240ms'
    >>> token("text.base")
    '0.875rem'

    取不到时抛 ``KeyError``，**不返回默认值** —— 令牌缺失是配置问题，
    静默兜底会让卡片渲染出一个没人察觉的错误颜色。
    """
    data = _load(str(tokens_file()))
    node: Any = data
    for part in name.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(f"令牌 {name!r} 不存在（缺少分段 {part!r}）")
        node = node[part]
    if not isinstance(node, str):
        raise KeyError(f"令牌 {name!r} 不是单值令牌，实际是 {type(node).__name__}")
    return node


def rem_to_px(value: str, root_px: float = ROOT_FONT_PX) -> float:
    """把 rem 令牌值换算成 px 数值（卡片 JSON 里要的是 px 数字）。"""
    text = value.strip()
    if text.endswith("rem"):
        return round(float(text[:-3]) * root_px, 4)
    if text.endswith("px"):
        return round(float(text[:-2]), 4)
    raise ValueError(f"不是长度令牌：{value!r}")


def px(value: str) -> float:
    """取令牌并直接换算成 px 数值（图标尺寸、行高等）。"""
    return rem_to_px(token(value))
