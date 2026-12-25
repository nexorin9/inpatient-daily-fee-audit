"""R5 口径字段来源纪律：口径字段只能取结算清单住院诊疗分区，不得取病案首页。

依据：`domain/dictionaries/医保结算清单字段规范.md` §2（国家医保局《医疗保障基金结算
清单填写规范》，修订版 = 医保办发〔2021〕**34 号**）与 §4（结算清单主要诊断依据住院
诊疗过程，病案首页主要诊断依据病情最复杂/资源消耗最多，两者可以不同）。

落地口径：
  · 口径字段（in_at / out_at / actual_stay_days / dept_path / transfers）的权威来源
    只能是 ``settlement_list``；
  · 双来源并存（``settlement_list+medical_record_homepage`` 等）时按 R5 **取结算清单侧**，
    并在结论留痕（note 写明 R5 取哪一侧）；
  · 只有病案首页来源（无结算清单侧）时**拒判**（来源部分缺失），不拿病案首页字段顶替。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

SETTLEMENT_SOURCE = "settlement_list"
#: 病案首页来源的各类写法（取数适配层的来源标记）
FORBIDDEN_SOURCES = ("medical_record_homepage", "medical_record_front", "病案首页")
CALIBER_FIELDS = ("in_at", "out_at", "actual_stay_days", "dept_path", "transfers")
R5_BASIS_REF = (
    "医保办发〔2021〕34 号《医疗保障基金结算清单填写规范》§2/§4"
    "（口径字段只取结算清单住院诊疗分区，不取病案首页）"
)


class ProvenanceError(ValueError):
    """口径字段来源不合法。"""


@dataclass(frozen=True)
class ProvenanceResult:
    """口径字段来源核验结果。"""

    ok: bool
    blocked_fields: tuple[str, ...] = ()
    dual_source_fields: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def _split_sources(value: str) -> list[str]:
    text = str(value or "").strip()
    if not text:
        return [SETTLEMENT_SOURCE]
    for sep in ("+", ",", "|", "｜", "／", "/"):
        text = text.replace(sep, " ")
    return [token.strip() for token in text.split() if token.strip()]


def check_caliber_provenance(field_sources: dict[str, str] | None) -> ProvenanceResult:
    """核验口径字段的来源标记（缺省视为 settlement_list）。"""
    sources = field_sources or {}
    blocked: list[str] = []
    dual: list[str] = []
    notes: list[str] = []
    for field in CALIBER_FIELDS:
        tokens = _split_sources(sources.get(field, SETTLEMENT_SOURCE))
        has_settlement = SETTLEMENT_SOURCE in tokens
        has_forbidden = any(token in FORBIDDEN_SOURCES for token in tokens)
        if has_forbidden and not has_settlement:
            blocked.append(f"{field}({'/'.join(tokens)})")
        elif has_forbidden and has_settlement:
            dual.append(field)
            notes.append(f"R5：口径字段 {field} 双来源并存，取结算清单侧（不取病案首页）")
        elif not has_settlement:
            blocked.append(f"{field}({'/'.join(tokens)})")
    return ProvenanceResult(
        ok=not blocked,
        blocked_fields=tuple(blocked),
        dual_source_fields=tuple(dual),
        notes=tuple(notes),
    )


def enforce_caliber_provenance(field_sources: dict[str, str] | None) -> ProvenanceResult:
    """严格版：来源违规直接抛错（供适配层 / doctor 使用）。"""
    result = check_caliber_provenance(field_sources)
    if not result.ok:
        raise ProvenanceError(
            "R5 口径字段只能取结算清单住院诊疗分区，不得取病案首页："
            + "、".join(result.blocked_fields)
        )
    return result


def merge_source_maps(*maps: dict[str, str]) -> dict[str, str]:
    """合并多来源字段表（同名字段取并集标记，交给 check_caliber_provenance 裁决）。"""
    merged: dict[str, list[str]] = {}
    for mapping in maps:
        for key, value in (mapping or {}).items():
            for token in _split_sources(value):
                merged.setdefault(key, [])
                if token not in merged[key]:
                    merged[key].append(token)
    return {key: "+".join(tokens) for key, tokens in merged.items()}
