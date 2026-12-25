"""判定结果的三态语义。

判定只有三态：**违规 / 合规 / 不可判定（undetermined）**。
「不可判定」是一等结论（口径未配置、缺科室归属、实体绑定歧义、来源部分缺失），
**不是**「合规」的同义词 —— 判不了的笔在卡片上必须显示「判不了」，不得显示成合规。

约束（任务 18 深化）：
  · 三态互斥，构造非法组合直接报错
  · undetermined 不可被人工确认（状态层拒绝）
  · 每条结论必须带依据行 row_ref，缺依据行的结论计不合格
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

VIOLATION = "违规"
COMPLIANT = "合规"
UNDETERMINED = "不可判定"
VERDICTS = (VIOLATION, COMPLIANT, UNDETERMINED)

#: 拒判原因分类（卡片与日志据此给出可执行提示）
REJECT_REASONS = (
    "口径未配置",
    "缺少科室归属字段",
    "实体绑定歧义",
    "来源部分缺失",
)


class VerdictError(ValueError):
    """构造了非法的判定组合。"""


@dataclass(frozen=True)
class Verdict:
    """一笔核查结论。"""

    stay_no: str
    item_code: str
    item_name: str
    dept_code: str
    verdict: str
    rule_id: str | None = None
    basis_ref: str | None = None
    billed_days: int | None = None
    billable_days: int | None = None
    diff_days: int | None = None
    #: 因合法转科（转科当日两科室各计一天）而豁免的天数
    exempted_days: int = 0
    row_ref: tuple[str, ...] = ()
    catalog_version: str = ""
    reject_reason: str | None = None
    flags: tuple[str, ...] = ()
    note: str | None = None
    #: 依据可信度：direct = 直接命中源行；derived = 由派生字段推出（须写明派生式）
    credibility: str = "direct"
    derivation: str | None = None
    #: 可疑度分级（任务 21 批量判定时回填）
    suspicion_level: str | None = None
    severity_score: float | None = None
    severity_degraded: bool = False
    threshold_version: str = ""

    def __post_init__(self) -> None:
        if self.verdict not in VERDICTS:
            raise VerdictError(f"非法判定状态：{self.verdict}")
        if self.verdict == UNDETERMINED:
            # 不可判定是一等结论：必须说清为什么判不了，且不得带违规结论标签
            if not self.reject_reason:
                raise VerdictError("不可判定必须给出拒判原因")
            if not self.reject_reason.startswith(REJECT_REASONS):
                raise VerdictError(f"拒判原因不在约定分类内：{self.reject_reason}")
        elif self.reject_reason:
            raise VerdictError("合规 / 违规结论不得携带拒判原因")
        if self.credibility not in ("direct", "derived"):
            raise VerdictError(f"依据可信度非法：{self.credibility}")
        if self.credibility == "derived" and not (self.derivation or "").strip():
            raise VerdictError("派生结论必须写明派生式（derivation）")
        if self.suspicion_level is not None and self.suspicion_level not in ("高", "中", "低"):
            raise VerdictError(f"可疑度分级非法：{self.suspicion_level}")

    @property
    def key(self) -> str:
        """业务键：住院号 + 项目编码。"""
        return f"{self.stay_no}+{self.item_code}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "stay_no": self.stay_no,
            "item_code": self.item_code,
            "item_name": self.item_name,
            "dept_code": self.dept_code,
            "verdict": self.verdict,
            "rule_id": self.rule_id,
            "basis_ref": self.basis_ref,
            "billed_days": self.billed_days,
            "billable_days": self.billable_days,
            "diff_days": self.diff_days,
            "exempted_days": self.exempted_days,
            "row_ref": list(self.row_ref),
            "catalog_version": self.catalog_version,
            "reject_reason": self.reject_reason,
            "flags": list(self.flags),
            "note": self.note,
            "credibility": self.credibility,
            "derivation": self.derivation,
            "suspicion_level": self.suspicion_level,
            "severity_score": self.severity_score,
            "severity_degraded": self.severity_degraded,
            "threshold_version": self.threshold_version,
        }


class NotConfirmableError(VerdictError):
    """不可判定结论不得被人工确认。"""


def ensure_confirmable(verdict: "Verdict | dict") -> None:
    """确认前守卫：只有违规 / 合规可被确认；undetermined 不可确认。"""
    value = verdict["verdict"] if isinstance(verdict, dict) else verdict.verdict
    reason = verdict.get("reject_reason") if isinstance(verdict, dict) else verdict.reject_reason
    if value == UNDETERMINED:
        raise NotConfirmableError(
            f"不可判定（undetermined）不可被确认为核查单：{reason or '原因未注明'}；"
            "请补齐口径/科室归属/来源后重跑，或改判为退回"
        )
    if value not in (VIOLATION, COMPLIANT):
        raise NotConfirmableError(f"未知判定状态：{value}")
