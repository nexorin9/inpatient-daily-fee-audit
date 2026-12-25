"""依据行锚点（row_ref）→ 可点击的源表位置（卡片渲染用）。

锚点格式与 ``fee_audit/engine/rowref.py`` 一致（spec.md §2.1）：

  · ``view:<view>#<row>``        数据库只读视图行
  · ``xlsx:<sheet>!<cell>``      投递 xlsx 单元格（列字母 + 行号）
  · ``csv:<sheet>!<cell>``       投递 csv 单元格（列字母 + 行号）
  · ``api:<stay_no>#<idx>``      HIS 查询接口返回的序号

卡片上的依据行要「点得回去」：HTML 预览把锚点渲染成 ``<a href>``，深链由锚点
**确定性**推出（不猜、不联网）：

======================  ========================================  ==========================
锚点                     深链                                       定位参数
======================  ========================================  ==========================
``view:v#<row>``         ``view://v?row=<row>``                    ``row``
``csv:sheet!F2``         ``csv://sheet?cell=F2``                   ``cell``
``xlsx:sheet!D5``        ``xlsx://sheet?cell=D5``                  ``cell``
``api:S2026-0001#0``     ``api://S2026-0001?idx=0``                ``idx``
======================  ========================================  ==========================

院内若有实际的源表查看地址，用环境变量 ``CF_SOURCE_LINK_BASE`` 设基址，
深链变成 ``{base}/{kind}/{source}?{定位参数}={locator}``（如
``https://his.example/view/v_inpatient_daily_fee?row=118``）。

**为什么 href 里不出现 ``#``**：行号恰好是三位十六进制数字时（如 118），
``井号 + 118`` 会被仓库级裸色值扫描当成十六进制色值；查询串定位等价且避开误报。

本模块不 import 任何判定 / 状态 / 取数模块，是纯展示层的格式换算。
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from urllib.parse import quote

#: 源表查看基址的环境变量名（可选；未设置时用 ``<kind>://`` 深链）
SOURCE_LINK_BASE_ENV = "CF_SOURCE_LINK_BASE"

_VIEW_RE = re.compile(r"^view:(?P<source>[^#\s]+)#(?P<locator>\d+)$")
_SHEET_RE = re.compile(r"^(?P<kind>xlsx|csv):(?P<source>[^!\s]+)!(?P<locator>[A-Z]+[1-9]\d*)$")
_API_RE = re.compile(r"^api:(?P<source>[^#\s]+)#(?P<locator>\d+)$")

#: 各锚点形态在深链查询串里用的定位参数名
LOCATOR_PARAM: dict[str, str] = {
    "view": "row",
    "csv": "cell",
    "xlsx": "cell",
    "api": "idx",
}


class AnchorError(ValueError):
    """依据行锚点格式非法（卡片无法把它变成可点击的源表位置）。"""


@dataclass(frozen=True)
class Anchor:
    """解析后的源表位置。"""

    raw: str
    kind: str
    source: str
    locator: str

    @property
    def label(self) -> str:
        """表里显示的短文案：省略来源种类前缀，保留定位符（完整锚点放 title）。"""
        sep = "#" if self.kind in ("view", "api") else "!"
        return f"{self.source}{sep}{self.locator}"

    @property
    def locator_param(self) -> str:
        return LOCATOR_PARAM[self.kind]

    def href(self, *, base_url: str | None = None) -> str:
        """可点击的源表深链（不联网、不含 ``#``）。"""
        base = (base_url if base_url is not None else os.environ.get(SOURCE_LINK_BASE_ENV, "")).strip()
        query = f"{self.locator_param}={quote(self.locator, safe='')}"
        if base:
            return f"{base.rstrip('/')}/{self.kind}/{quote(self.source, safe='')}?{query}"
        return f"{self.kind}://{quote(self.source, safe='')}?{query}"


def parse_anchor(ref: object) -> Anchor:
    """解析依据行锚点；格式不对抛 :class:`AnchorError`（不猜、不降级）。"""
    if not isinstance(ref, str) or not ref.strip():
        raise AnchorError("依据行锚点为空")
    text = ref.strip()
    match = _VIEW_RE.match(text)
    if match:
        return Anchor(raw=text, kind="view", source=match.group("source"), locator=match.group("locator"))
    match = _API_RE.match(text)
    if match:
        return Anchor(raw=text, kind="api", source=match.group("source"), locator=match.group("locator"))
    match = _SHEET_RE.match(text)
    if match:
        return Anchor(
            raw=text,
            kind=match.group("kind"),
            source=match.group("source"),
            locator=match.group("locator"),
        )
    raise AnchorError(
        f"依据行锚点格式非法：{text!r}"
        "（应为 view:<view>#<row> / xlsx:<sheet>!<cell> / csv:<sheet>!<cell> / api:<stay_no>#<idx>）"
    )


def is_anchor(ref: object) -> bool:
    try:
        parse_anchor(ref)
    except AnchorError:
        return False
    return True


def anchor_label(ref: object) -> str:
    """依据行在表格里显示的短文案（如 ``v_inpatient_daily_fee`` 加井号与行号）。"""
    return parse_anchor(ref).label


def anchor_href(ref: object, *, base_url: str | None = None) -> str:
    """依据行的可点击源表深链（如 ``view://v_inpatient_daily_fee?row=118``）。"""
    return parse_anchor(ref).href(base_url=base_url)


__all__ = [
    "LOCATOR_PARAM",
    "SOURCE_LINK_BASE_ENV",
    "Anchor",
    "AnchorError",
    "anchor_href",
    "anchor_label",
    "is_anchor",
    "parse_anchor",
]
