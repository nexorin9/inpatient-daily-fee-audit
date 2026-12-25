"""模型层的结构化提示词与响应 schema（两次调用：口径语义归并 + 一句话说明）。"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping

#: 口径参数可接受的枚举值（与 fee_audit.normalize.caliber / catalog.schema 保持一致）
CALIBER_PARAMS: dict[str, tuple[Any, ...]] = {
    "day_boundary": ("00:00", "12:00", "admission"),
    "count_discharge_day": (True, False),
    "count_transfer_day": (0, 1, 2),
    "count_op_day": (True, False),
    "op_day_source": ("settlement_list",),
}

CALIBER_RESPONSE_REQUIRED = ("suggested_param", "confidence", "reason")
CALIBER_RESPONSE_ALLOWED = frozenset({"suggested_param", "confidence", "reason", "evidence_quote"})
EXPLANATION_RESPONSE_ALLOWED = frozenset({"explanation"})
MAX_EXPLANATION_LEN = 200

KIND_CALIBER_MERGE = "caliber_merge"
KIND_EXPLANATION = "explanation"

SYSTEM_PROMPT_CALIBER_MERGE = (
    "你是医院医保办的收费口径整理助手。任务：把一段院内按日计费口径的自由文本说明，"
    "归并到目录枚举值上，只输出建议，不修改目录、不下结论。\n"
    "目录口径参数与允许取值：\n"
    "- day_boundary: \"00:00\"（自然日）/ \"12:00\"（中午起算）/ \"admission\"（入院时刻起算）\n"
    "- count_discharge_day: true / false（出院当日是否计入按日计费天数）\n"
    "- count_transfer_day: 0 / 1 / 2（转科当日计 0 / 1 / 2 天）\n"
    "- count_op_day: true / false（手术日是否计入）\n"
    "- op_day_source: \"settlement_list\"（按 R5 口径字段只取结算清单侧）\n"
    "只能返回 JSON 对象，字段：suggested_param（对象，键只能是上述参数名，无法判断的参数给 null，"
    "不得编造未在允许取值内的值）、confidence（0 到 1 的小数，表示你对该建议的把握）、"
    "reason（中文一句话说明依据；文本没提到或无法判断时明确写无法判断）、"
    "可选 evidence_quote（原文摘录）。不得输出 Markdown 或多余文字。"
)

SYSTEM_PROMPT_EXPLANATION = (
    "你是医院医保办的沟通助手。任务：针对一笔住院按日计费核查结论，给病区护士长写一句中文说明。"
    "要求：只陈述核查事实与需要核对的内容（例如计费天数、按本院口径可计天数、差值、依据条款要点、"
    "需要补哪项材料）；不做诊断、不给治疗建议；不写患者姓名、住院号等可识别信息；"
    "不改变任何判定结论或状态。只能返回 JSON 对象，唯一字段 explanation（不超过 200 字的中文字符串）。"
)


class PromptSchemaError(ValueError):
    """模型输出不符合约定 schema。"""

    def __init__(self, message: str, code: str = "MODEL_OUTPUT_INVALID") -> None:
        super().__init__(message)
        self.code = code


def prompt_hash(messages: list[dict[str, Any]]) -> str:
    """提示词指纹：规范化 JSON 的 sha256（审计元数据用，不含凭据）。"""
    text = json.dumps(messages, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_caliber_messages(
    free_text: str,
    *,
    catalog_caliber: Mapping[str, Any] | None = None,
) -> list[dict[str, str]]:
    """构造口径语义归并的 messages（system + 含允许枚举与当前口径的 user）。"""
    if not isinstance(free_text, str) or not free_text.strip():
        raise ValueError("口径自由文本不能为空")
    user_payload = {
        "free_text": free_text.strip(),
        "allowed_values": {key: list(values) for key, values in CALIBER_PARAMS.items()},
        "current_caliber": dict(catalog_caliber or {}),
        "response_schema": {
            "suggested_param": "object，键为 allowed_values 中的参数名，值为其一或 null",
            "confidence": "number 0..1",
            "reason": "非空中文字符串",
        },
    }
    return [
        {"role": "system", "content": SYSTEM_PROMPT_CALIBER_MERGE},
        {"role": "user", "content": json.dumps(user_payload, ensure_ascii=False, sort_keys=True)},
    ]


def explanation_context(verdict: Mapping[str, Any]) -> dict[str, Any]:
    """一句话说明只带核查所需字段（不含姓名、住院号等可识别明细）。"""
    return {
        "item_code": verdict.get("item_code"),
        "item_name": verdict.get("item_name"),
        "dept_code": verdict.get("dept_code"),
        "verdict": verdict.get("verdict"),
        "billed_days": verdict.get("billed_days"),
        "billable_days": verdict.get("billable_days"),
        "diff_days": verdict.get("diff_days"),
        "rule_id": verdict.get("rule_id"),
        "reject_reason": verdict.get("reject_reason"),
        "flags": list(verdict.get("flags") or []),
    }


def build_explanation_messages(verdict: Mapping[str, Any]) -> list[dict[str, str]]:
    """构造病区一句话说明的 messages。"""
    return [
        {"role": "system", "content": SYSTEM_PROMPT_EXPLANATION},
        {
            "role": "user",
            "content": json.dumps(explanation_context(verdict), ensure_ascii=False, sort_keys=True),
        },
    ]


def _valid_enum_value(param: str, value: Any) -> bool:
    allowed = CALIBER_PARAMS[param]
    if param in ("count_discharge_day", "count_op_day"):
        return isinstance(value, bool) and value in allowed
    if param == "count_transfer_day":
        return isinstance(value, int) and not isinstance(value, bool) and value in allowed
    return isinstance(value, str) and value in allowed


def validate_caliber_response(parsed: Any) -> dict[str, Any]:
    """校验口径语义归并输出，返回规范化结果；不合法抛 PromptSchemaError(MODEL_OUTPUT_INVALID)。"""
    if not isinstance(parsed, Mapping):
        raise PromptSchemaError("口径归并输出必须是 JSON 对象")
    missing = [k for k in CALIBER_RESPONSE_REQUIRED if k not in parsed]
    if missing:
        raise PromptSchemaError(f"口径归并输出缺少字段：{', '.join(missing)}")
    extra = [k for k in parsed if k not in CALIBER_RESPONSE_ALLOWED]
    if extra:
        raise PromptSchemaError(f"口径归并输出含多余字段：{', '.join(map(str, extra))}")
    suggested = parsed["suggested_param"]
    if not isinstance(suggested, Mapping):
        raise PromptSchemaError("suggested_param 必须是对象")
    normalized_param: dict[str, Any] = {}
    for key, value in suggested.items():
        if key not in CALIBER_PARAMS:
            raise PromptSchemaError(f"suggested_param 含未知口径参数：{key}")
        if value is None:
            normalized_param[key] = None
            continue
        if not _valid_enum_value(key, value):
            raise PromptSchemaError(
                f"suggested_param.{key} 取值 {value!r} 不在允许枚举 {CALIBER_PARAMS[key]!r} 内"
            )
        normalized_param[key] = value
    confidence = parsed["confidence"]
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        raise PromptSchemaError("confidence 必须是 0..1 的数字")
    if not (0.0 <= float(confidence) <= 1.0):
        raise PromptSchemaError(f"confidence 超出 0..1：{confidence!r}")
    reason = parsed["reason"]
    if not isinstance(reason, str) or not reason.strip():
        raise PromptSchemaError("reason 必须是非空字符串")
    result: dict[str, Any] = {
        "suggested_param": normalized_param,
        "confidence": float(confidence),
        "reason": reason.strip(),
    }
    if "evidence_quote" in parsed:
        quote = parsed["evidence_quote"]
        if quote is not None and not isinstance(quote, str):
            raise PromptSchemaError("evidence_quote 必须是字符串或 null")
        result["evidence_quote"] = quote.strip() if isinstance(quote, str) else None
    return result


def validate_explanation_response(parsed: Any) -> dict[str, Any]:
    """校验一句话说明输出，返回 {explanation}；不合法抛 PromptSchemaError(MODEL_OUTPUT_INVALID)。"""
    if not isinstance(parsed, Mapping):
        raise PromptSchemaError("一句话说明输出必须是 JSON 对象")
    extra = [k for k in parsed if k not in EXPLANATION_RESPONSE_ALLOWED]
    if extra:
        raise PromptSchemaError(f"一句话说明输出含多余字段：{', '.join(map(str, extra))}")
    if "explanation" not in parsed:
        raise PromptSchemaError("一句话说明输出缺少字段：explanation")
    explanation = parsed["explanation"]
    if not isinstance(explanation, str) or not explanation.strip():
        raise PromptSchemaError("explanation 必须是非空字符串")
    text = explanation.strip()
    if len(text) > MAX_EXPLANATION_LEN:
        raise PromptSchemaError(f"explanation 超过 {MAX_EXPLANATION_LEN} 字")
    return {"explanation": text}
