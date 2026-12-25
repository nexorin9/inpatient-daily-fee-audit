"""IM 通道包：飞书长连接卡片（主通道）/ 企微自建应用 / 企微群机器人单向推送 / 群回复指令。

各通道只做「触发与呈现」：卡片按钮、群内回复指令与 CLI 最终都调用同一个状态机
（``fee_audit.state.transitions``），业务状态变更的唯一出口是人工确认后的写回
（``fee_audit.writeback``）。回调事件去重（``dedup.EventDeduper``）按通道命名空间
持久化在状态库的独立表 ``im_event_dedup`` 中，不改动六类业务表与迁移版本。
"""

from __future__ import annotations

from .dedup import EVENT_DEDUP_TABLE, EventDeduper

__all__ = ["EVENT_DEDUP_TABLE", "EventDeduper"]
