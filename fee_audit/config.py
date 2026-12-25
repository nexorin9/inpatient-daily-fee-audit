"""环境变量配置面。

凭据一律从环境变量（或 `.env`）读，代码与配置里不得出现凭据字面量；
默认启动路径不得指向任何 mock 端点。
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass

#: 飞书长连接在开放平台「事件与回调」里声明订阅的事件（逗号分隔）。
#: 未声明即视为回调未订阅 —— doctor 启动自检必须明确报错，不静默启动。
FEISHU_EVENTS_ENV = "CF_FEISHU_EVENT_SUBSCRIPTIONS"


def _env(name: str, default: str | None = None, source: Mapping[str, str] | None = None) -> str | None:
    env = os.environ if source is None else source
    value = env.get(name)
    if value is None or value.strip() == "":
        return default
    return value.strip()


def parse_event_subscriptions(raw: str | None) -> tuple[str, ...]:
    """解析 ``CF_FEISHU_EVENT_SUBSCRIPTIONS``：逗号分隔、去空白、保序去重。"""
    if not raw:
        return ()
    names: list[str] = []
    for part in str(raw).split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return tuple(names)


@dataclass(frozen=True)
class Settings:
    """一处读取、全局复用的配置面。"""

    #: 文件投递目录（取数形态 B）
    billing_drop_dir: str | None = None
    #: HIS 只读视图 DSN（取数形态 A）
    his_dsn: str | None = None
    #: HIS 接口基址（取数形态 C 与出站写回形态 D）
    his_base_url: str | None = None
    #: HIS 接口 / 写回令牌
    his_token: str | None = None
    #: 模型网关（OpenAI-compatible）
    model_base_url: str | None = None
    model_api_key: str | None = None
    model_name: str | None = None
    model_timeout_s: float = 20.0
    #: IM 通道凭据
    feishu_app_id: str | None = None
    feishu_app_secret: str | None = None
    feishu_bot_token: str | None = None
    wecom_corp_id: str | None = None
    wecom_secret: str | None = None
    wecom_agent_id: str | None = None
    wecom_card_token: str | None = None
    wecom_webhook_url: str | None = None
    #: 飞书长连接已订阅的事件（与开放平台后台配置一致；doctor 校验它必须含 card.action.trigger）
    feishu_event_subscriptions: tuple[str, ...] = ()

    def missing_required(self) -> list[str]:
        """列出当前缺失的凭据位（doctor 子命令用）。"""
        required = {
            "CF_HIS_BASE_URL": self.his_base_url,
            "CF_HIS_TOKEN": self.his_token,
            "CF_BILLING_DROP_DIR": self.billing_drop_dir,
        }
        return [name for name, value in required.items() if not value]


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """从环境变量读取配置（``env`` 仅测试/自检注入，默认读进程环境）。"""
    timeout_raw = _env("CF_MODEL_TIMEOUT_S", "20", env)
    try:
        timeout = float(timeout_raw) if timeout_raw else 20.0
    except ValueError:
        timeout = 20.0
    return Settings(
        billing_drop_dir=_env("CF_BILLING_DROP_DIR", source=env),
        his_dsn=_env("CF_HIS_DSN", source=env),
        his_base_url=_env("CF_HIS_BASE_URL", source=env),
        his_token=_env("CF_HIS_TOKEN", source=env),
        model_base_url=_env("CF_MODEL_BASE_URL", source=env),
        model_api_key=_env("CF_MODEL_API_KEY", source=env),
        model_name=_env("CF_MODEL_NAME", source=env),
        model_timeout_s=timeout,
        feishu_app_id=_env("CF_FEISHU_APP_ID", source=env),
        feishu_app_secret=_env("CF_FEISHU_APP_SECRET", source=env),
        feishu_bot_token=_env("CF_FEISHU_BOT_TOKEN", source=env),
        wecom_corp_id=_env("CF_WECOM_CORP_ID", source=env),
        wecom_secret=_env("CF_WECOM_SECRET", source=env),
        wecom_agent_id=_env("CF_WECOM_AGENT_ID", source=env),
        wecom_card_token=_env("CF_WECOM_CARD_TOKEN", source=env),
        wecom_webhook_url=_env("CF_WECOM_WEBHOOK_URL", source=env),
        feishu_event_subscriptions=parse_event_subscriptions(_env(FEISHU_EVENTS_ENV, source=env)),
    )
