"""依据行锚点（row_ref）解析、可信度与拒收。

依据行锚点是「判得对」的唯一可核对凭据：每条结论必带 row_ref，指向源表的原始行：

  · ``view:<view>#<row>``        数据库只读视图行
  · ``xlsx:<sheet>!<cell>``      投递 xlsx 单元格（列字母 + 行号）
  · ``csv:<sheet>!<cell>``       投递 csv 单元格（脱敏样例与文件投递）
  · ``api:<stay_no>#<idx>``      HIS 查询接口返回的序号

缺依据行（空 / 无法解析）的结论在写出前被拒收，计入不合格计数，不进入结论文件。
可信度：``direct`` = 直接命中源行；``derived`` = 由派生字段推出，**必须写明派生式**。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Iterable

_VIEW_RE = re.compile(r"^view:(?P<source>[^#\s]+)#(?P<locator>\d+)$")
_SHEET_RE = re.compile(r"^(?P<kind>xlsx|csv):(?P<source>[^!\s]+)!(?P<locator>[A-Z]+[1-9]\d*)$")
_API_RE = re.compile(r"^api:(?P<source>[^#\s]+)#(?P<locator>\d+)$")

CREDIBILITY_DIRECT = "direct"
CREDIBILITY_DERIVED = "derived"


class RowRefError(ValueError):
    """依据行锚点格式非法或缺失。"""


@dataclass(frozen=True)
class RowRef:
    """解析后的依据行锚点。"""

    raw: str
    kind: str  # view / xlsx / csv / api
    source: str
    locator: str

    def to_dict(self) -> dict[str, str]:
        return {"raw": self.raw, "kind": self.kind, "source": self.source, "locator": self.locator}


def parse_row_ref(ref: str) -> RowRef:
    """解析锚点；格式不对抛 RowRefError（不猜、不降级）。"""
    if not isinstance(ref, str) or not ref.strip():
        raise RowRefError("依据行锚点为空")
    text = ref.strip()
    match = _VIEW_RE.match(text)
    if match:
        return RowRef(raw=text, kind="view", source=match.group("source"), locator=match.group("locator"))
    match = _API_RE.match(text)
    if match:
        return RowRef(raw=text, kind="api", source=match.group("source"), locator=match.group("locator"))
    match = _SHEET_RE.match(text)
    if match:
        return RowRef(raw=text, kind=match.group("kind"), source=match.group("source"), locator=match.group("locator"))
    raise RowRefError(
        f"依据行锚点格式非法：{text!r}（应为 view:<view>#<row> / xlsx:<sheet>!<cell> / csv:<sheet>!<cell> / api:<stay_no>#<idx>）"
    )


def is_valid_row_ref(ref: str) -> bool:
    try:
        parse_row_ref(ref)
        return True
    except RowRefError:
        return False


@dataclass(frozen=True)
class Evidence:
    """一条带可信度的依据。"""

    ref: str
    credibility: str = CREDIBILITY_DIRECT
    derivation: str | None = None

    def __post_init__(self) -> None:
        parse_row_ref(self.ref)  # 锚点必须可解析
        if self.credibility not in (CREDIBILITY_DIRECT, CREDIBILITY_DERIVED):
            raise RowRefError(f"依据可信度非法：{self.credibility}")
        if self.credibility == CREDIBILITY_DERIVED and not (self.derivation or "").strip():
            raise RowRefError("派生依据必须写明派生式")

    @property
    def rank(self) -> int:
        # 直接命中源行 > 由派生字段推出
        return 2 if self.credibility == CREDIBILITY_DIRECT else 1


def evidence_for(row_refs: Iterable[str]) -> list[Evidence]:
    return [Evidence(ref=ref) for ref in row_refs]


def split_valid_verdicts(
    verdicts: Iterable[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """把结论分成（合格, 拒收）：缺 row_ref 或锚点非法的一律拒收。"""
    accepted: list[dict[str, Any]] = []
    rejected: list[dict[str, Any]] = []
    for verdict in verdicts:
        refs = list(verdict.get("row_ref") or [])
        reason = None
        if not refs:
            reason = "缺少依据行（row_ref 为空）"
        else:
            for ref in refs:
                if not is_valid_row_ref(ref):
                    reason = f"依据行锚点非法：{ref!r}"
                    break
        key = f"{verdict.get('stay_no', '')}+{verdict.get('item_code', '')}"
        if reason:
            rejected.append({"key": key, "reason": reason, "verdict": verdict})
        else:
            accepted.append(verdict)
    return accepted, rejected
