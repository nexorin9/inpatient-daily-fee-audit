"""错误码表：每个错误码给含义、触发条件、用户可采取的动作，并做错误码到码表的映射。

信息科 / 医保办按卡片或日志上的错误码即可查到「这是什么、为什么会发生、下一步做什么」。
码表之外的未知错误码也有兜底条目（不静默、不丢原文）。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ErrorCodeSpec:
    code: str
    meaning: str
    trigger: str
    action: str
    stage: str = ""

    def to_dict(self) -> dict[str, str]:
        return {
            "code": self.code,
            "meaning": self.meaning,
            "trigger": self.trigger,
            "action": self.action,
            "stage": self.stage,
        }


def _spec(code: str, meaning: str, trigger: str, action: str, stage: str) -> ErrorCodeSpec:
    return ErrorCodeSpec(code=code, meaning=meaning, trigger=trigger, action=action, stage=stage)


#: 规范错误码 → 说明（“等”里覆盖取数 / 适配 / 模型 / 状态写回 / 口径拒判各环节）
ERROR_CODES: dict[str, ErrorCodeSpec] = {
    "FIELD_MAPPING_MISMATCH": _spec(
        "FIELD_MAPPING_MISMATCH",
        "HIS 视图/导出表的列名与目录 field_map 期望列不一致（字段改名或缺列）",
        "适配器读到的列集合缺少期望列，报告 missing_columns 非空",
        "信息科按《医疗保障基金结算清单填写规范》核对源表列名，修改目录对应条目 field_map 后重跑；系统不猜列名",
        "adapter",
    ),
    "PARTIAL_SOURCE": _spec(
        "PARTIAL_SOURCE",
        "部分来源缺失：三视图只取到部分、接口部分住院号未取到、或结算清单缺转科字段",
        "db_view 缺任一视图 / his_api 部分住院号请求失败 / file_drop 关键列缺失",
        "按报告列出的缺失视图、未取到住院号或缺失列补齐来源后重跑本批；本批不出全量结论，不按部分数据凑结论",
        "adapter",
    ),
    "CONNECT_FAILED": _spec(
        "CONNECT_FAILED",
        "连不上 HIS 视图库或接口（网络/库文件/服务不可达）",
        "DSN 库文件不存在、连接异常、HTTP 连接被拒",
        "信息科检查网络、视图库服务与连接串环境变量（CF_HIS_DSN / CF_HIS_BASE_URL），恢复后重跑",
        "adapter",
    ),
    "ENCODING_ERROR": _spec(
        "ENCODING_ERROR",
        "取到非 UTF-8 文本，无法按 UTF-8 解码",
        "视图 BLOB 字节或接口文本解码失败",
        "信息科确认导出编码（GB18030 / UTF-8），按投递文件重新导出或修正接口字符集",
        "adapter",
    ),
    "PERMISSION_DENIED": _spec(
        "PERMISSION_DENIED",
        "只读账号无权限访问视图或表",
        "数据库返回无权限/授权错误",
        "信息科为只读账号授予视图 SELECT 权限后重跑",
        "adapter",
    ),
    "NOT_FOUND": _spec(
        "NOT_FOUND",
        "接口查询的住院号不存在（404）",
        "GET /api/v1/inpatient/stays/{stay_no} 返回 404",
        "收费处核对住院号清单是否包含未出院/已作废记录，修正后重投；该批按 partial_source 处理",
        "adapter",
    ),
    "UNAUTHORIZED": _spec(
        "UNAUTHORIZED",
        "HIS 接口/写回凭据失效或权限不足（401/403）",
        "Bearer 令牌过期、错误或接口无权限；4xx 不重试",
        "信息科更新环境变量 CF_HIS_TOKEN 后重启进程重跑；不要重复投递尝试绕过鉴权",
        "adapter",
    ),
    "TIMEOUT": _spec(
        "TIMEOUT",
        "取数/写回请求超时（重试已达上限）",
        "单次请求超过超时时间且重试次数用尽",
        "信息科检查 HIS 服务负载与网络后重试；本批未确认的笔可重新确认或重跑",
        "adapter",
    ),
    "RATE_LIMITED": _spec(
        "RATE_LIMITED",
        "HIS 接口限流（429），退避重试后仍未成功",
        "短时间内请求过多，429 且达到重试上限",
        "暂停本批，等待 1 分钟后重跑；确认不要多个进程同时拉取同一批",
        "adapter",
    ),
    "DRIVER_MISSING": _spec(
        "DRIVER_MISSING",
        "缺少数据库驱动（Oracle 只读视图需要 oracledb）",
        "连接 DSN 为 oracle:// 且未安装 oracledb",
        "运维安装 requirements 中的 oracledb 依赖后重跑；或改用文件投递/接口形态取数",
        "adapter",
    ),
    "DSN_INVALID": _spec(
        "DSN_INVALID",
        "DSN 连接串格式不受支持",
        "CF_HIS_DSN 不是 sqlite:/// 或 oracle:// 形态",
        "信息科按示例修正 CF_HIS_DSN（生产 oracle://user:pass@host:1521/service），不在代码中写死",
        "adapter",
    ),
    "MISSING_CREDENTIAL": _spec(
        "MISSING_CREDENTIAL",
        "必需的环境变量凭据位缺失",
        "CF_HIS_BASE_URL / CF_HIS_TOKEN / CF_HIS_DSN 等未配置",
        "按 README 配置环境变量（或 .env）后重启；凭据只从环境变量读取，不写进配置文件",
        "config",
    ),
    "SOURCE_ADAPTER_MISSING": _spec(
        "SOURCE_ADAPTER_MISSING",
        "目录声明了某个来源 id，但没有注册对应适配器",
        "catalog 条目的 source 无法解析到适配器",
        "开发/信息科核对该条目 source 是否拼错，或按固定签名补一个只读取数适配器；不静默跳过该核查项",
        "adapter",
    ),
    "ADAPTER_NOT_FOUND": _spec(
        "ADAPTER_NOT_FOUND",
        "请求的适配器名称未注册",
        "按名称取适配器时未找到",
        "核对 source 名称与已注册适配器（file_drop / his_views / his_api）后重试",
        "adapter",
    ),
    "STAY_VALIDATION": _spec(
        "STAY_VALIDATION",
        "住院记录字段校验失败（如住院号/入出院时间缺失或非法）",
        "适配器收尾校验 validate_stay 失败",
        "收费处核对源表该住院行的必填字段与时间格式后重新导出",
        "adapter",
    ),
    "FIELD_VALIDATION": _spec(
        "FIELD_VALIDATION",
        "费用明细行校验失败（项目编码/日期/数量非法）",
        "适配器收尾校验 validate_fee_item 失败",
        "收费处修正该费用行（日期格式、数量、项目编码）后重新导出；脏行不计入判定",
        "adapter",
    ),
    "CALIBER_MISSING": _spec(
        "CALIBER_MISSING",
        "院内口径参数未配置（出院当日/转科当日/手术日是否计入按日计费天数）",
        "目录 caliber 缺参数，依赖它的判定无法计算 → 不可判定（口径未配置）",
        "医保办在卡片确认口径取值并写入目录新版本（由管理员更新 versions/ 快照）后重跑；不猜取值",
        "engine",
    ),
    "DEPT_ATTRIBUTION_MISSING": _spec(
        "DEPT_ATTRIBUTION_MISSING",
        "按日费用缺少科室归属字段（或与医嘱执行科室不一致）",
        "费用明细无科室列或无法归属到住院分段 → 不可判定（缺少科室归属字段）",
        "信息科在视图中补齐费用科室字段，或收费处修正明细后重投；不用患者当前科室兜底",
        "engine",
    ),
    "ENTITY_AMBIGUOUS": _spec(
        "ENTITY_AMBIGUOUS",
        "实体绑定歧义：同一住院号对应多条候选且无法用入出院时间唯一确定",
        "住院号复用或候选起止时间不一致 → 不可判定（实体绑定歧义）",
        "收费处/信息科核对住院号是否复用，按住院流水号补充唯一标识后重投；不取第一条候选",
        "engine",
    ),
    "MODEL_OUTPUT_INVALID": _spec(
        "MODEL_OUTPUT_INVALID",
        "模型输出不符合结构化 schema（口径语义归并或一句话说明）",
        "ModelGateway 解析/校验响应失败",
        "检查模型服务与提示词版本；本笔说明降级为 unavailable，判定结论照常产出，状态不被推进",
        "model",
    ),
    "WRITEBACK_REJECTED": _spec(
        "WRITEBACK_REJECTED",
        "HIS 写回被拒（4xx：报文不合法、无权限、业务冲突等）",
        "POST /api/v1/inpatient/fee-audit/tickets 返回 4xx，不重试",
        "信息科/收费处核对失败回执的 HTTP 状态与报错内容，修正后对该笔重试确认；不要反复点确认",
        "writeback",
    ),
    "WRITEBACK_SERVER_ERROR": _spec(
        "WRITEBACK_SERVER_ERROR",
        "HIS 写回服务端错误（5xx，退避重试后仍失败）",
        "写回接口连续返回 5xx，已达 3 次尝试上限",
        "信息科检查 HIS 服务与网关日志；该笔保留 judged，可稍后在卡片或 CLI 重试",
        "writeback",
    ),
    "WRITEBACK_TIMEOUT": _spec(
        "WRITEBACK_TIMEOUT",
        "HIS 写回超时（退避重试后仍超时）",
        "写回请求超过超时时间，已达 3 次尝试上限",
        "信息科确认 HIS 写回接口响应时间；该笔保留 judged，恢复后重试（同幂等键不会产生第二张单）",
        "writeback",
    ),
    "WRITEBACK_BAD_RESPONSE": _spec(
        "WRITEBACK_BAD_RESPONSE",
        "HIS 写回响应非预期（缺回执号或状态码异常）",
        "2xx 响应缺少 ticket_no / 非 2xx/4xx/5xx 状态",
        "信息科核对写回接口响应契约与网关返回；不伪造回执号，该笔保留原状态待重试",
        "writeback",
    ),
    "INVALID_PAYLOAD": _spec(
        "INVALID_PAYLOAD",
        "写回报文不符合 spec §2.3 字段规范",
        "字段缺失、多余或类型不符",
        "开发/信息科按 spec §2.3 核对生成报文的代码与版本；报文校验不过不发出站",
        "writeback",
    ),
    "ILLEGAL_TRANSITION": _spec(
        "ILLEGAL_TRANSITION",
        "非法状态跃迁被状态机拒绝",
        "例如 pending 直达 written_back、confirmed 后改判；原状态不变并记审计",
        "按当前状态执行允许的动作（待判定笔需先判定；已确认笔不可改判）；确有错误走退回/重投流程",
        "state",
    ),
    "UNDETERMINED_NOT_CONFIRMABLE": _spec(
        "UNDETERMINED_NOT_CONFIRMABLE",
        "不可判定（undetermined）结论不可被确认",
        "拒判笔点击确认或 CLI confirm",
        "补齐口径/科室归属/来源后重跑，或选择退回；卡片确认按钮永远禁用",
        "state",
    ),
    "REJECTED_NOT_WRITEBACK": _spec(
        "REJECTED_NOT_WRITEBACK",
        "已退回的笔不写回",
        "对 rejected 笔发起写回或批量确认",
        "如确需写回，请收费处核对后重新投递并确认；退回态不产生核查单",
        "writeback",
    ),
}

#: 别名 → 规范码（适配器历史上有的小写状态名与错误码同义）
ERROR_CODE_ALIASES: dict[str, str] = {
    "partial_source": "PARTIAL_SOURCE",
    "views_missing": "PARTIAL_SOURCE",
    "views_missing_error": "PARTIAL_SOURCE",
    "field_mapping_mismatch": "FIELD_MAPPING_MISMATCH",
    "writeback_rejected": "WRITEBACK_REJECTED",
    "model_output_invalid": "MODEL_OUTPUT_INVALID",
    "caliber_missing": "CALIBER_MISSING",
    "entity_ambiguous": "ENTITY_AMBIGUOUS",
}

REQUIRED_ERROR_CODES = (
    "FIELD_MAPPING_MISMATCH",
    "PARTIAL_SOURCE",
    "MODEL_OUTPUT_INVALID",
    "CALIBER_MISSING",
    "ENTITY_AMBIGUOUS",
    "WRITEBACK_REJECTED",
)


def canonical_code(code: str) -> str:
    text = str(code or "").strip()
    if text in ERROR_CODES:
        return text
    lowered = text.lower()
    if lowered in ERROR_CODE_ALIASES:
        return ERROR_CODE_ALIASES[lowered]
    upper = text.upper()
    if upper in ERROR_CODES:
        return upper
    return text


def lookup_error_code(code: str) -> ErrorCodeSpec | None:
    """按错误码查表（支持别名与大小写）；未登记返回 None。"""
    return ERROR_CODES.get(canonical_code(code))


def describe_error(code: str) -> dict[str, Any]:
    """错误码 → 可直接展示/写日志的结构化条目；未知码给兜底条目不丢原文。"""
    canonical = canonical_code(code)
    spec = ERROR_CODES.get(canonical)
    if spec is None:
        return {
            "code": canonical or "UNKNOWN_ERROR",
            "meaning": "未登记错误码",
            "trigger": "码表中没有该错误码的记录",
            "action": "保留完整错误码与日志批次号，反馈信息科/维护人员补充码表后重试",
            "stage": "unknown",
            "known": False,
        }
    data = spec.to_dict()
    data["known"] = True
    return data


def error_code_table() -> list[dict[str, str]]:
    """整张码表（按码字典序），供文档/doctor 展示。"""
    return [ERROR_CODES[code].to_dict() for code in sorted(ERROR_CODES)]


def error_code_table_markdown() -> str:
    """码表 Markdown（README / docs 用）。"""
    lines = [
        "| 错误码 | 含义 | 触发条件 | 可采取的动作 | 环节 |",
        "|---|---|---|---|---|",
    ]
    for spec in (ERROR_CODES[c] for c in sorted(ERROR_CODES)):
        lines.append(
            f"| `{spec.code}` | {spec.meaning} | {spec.trigger} | {spec.action} | {spec.stage} |"
        )
    return "\n".join(lines)
