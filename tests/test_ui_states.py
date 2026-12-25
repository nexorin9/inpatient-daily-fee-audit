"""任务 44：UI 状态与打磨（三态 + 确认反馈 + 焦点/降级 + 表格打磨 + 预览页）。

守的契约：

* 加载 / 空 / 错误三类（来源不完整 / 口径未配置 / 写回失败）都有可执行下一步；
* 确认反馈：点确认后卡片原地更新为已写回 + 回执号，重复点不二次写回；退回有明确反馈；
* 每个可交互元素有 :focus-visible；卡片样式与预览页都有 prefers-reduced-motion 降级；
* 明细表：粘性表头、数值列右对齐 + 等宽数字、超过 200 行分页（230 行 → 2 页）；
* 预览页 1440 / 1024 / 768 三档宽度规则齐全、源码无裸色值、含逐态截图页。

跑法::

    python3 -m pytest tests/test_ui_states.py -q
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CARD_DIR = PROJECT_ROOT / "fee_audit" / "card"
CARD_CSS = CARD_DIR / "card.css"

sys.path.insert(0, str(PROJECT_ROOT))

from fee_audit import preview  # noqa: E402
from fee_audit.card.assembly import DETAIL_COLUMNS  # noqa: E402
from fee_audit.card.states import ERROR_KINDS, TONES  # noqa: E402
from fee_audit.card.templates import (  # noqa: E402
    DETAIL_PAGE_SIZE,
    SKELETONS,
    DetailTable,
    DiffRow,
    detail_table,
    paginate_rows,
    render_card_html,
)
from fee_audit.im.feishu import FeishuCallbackHandler  # noqa: E402
from fee_audit.state.store import get_verdict, open_store, save_batch, save_verdicts  # noqa: E402
from fee_audit.writeback.his_client import WritebackError  # noqa: E402

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
BATCH = "batch_20260315"
REQUIRED_STATES = (
    "full",
    "undetermined",
    "loading",
    "empty",
    "error",
    "error_caliber",
    "error_writeback",
    "confirmed",
    "rejected",
)


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


def _verdict(stay_no: str, item_code: str, *, item_name: str = "压疮护理", **overrides):
    record = {
        "stay_no": stay_no,
        "item_code": item_code,
        "item_name": item_name,
        "dept_code": "0103",
        "verdict": "违规",
        "rule_id": "R1",
        "basis_ref": "医保违规负面清单 §3.3",
        "billed_days": 12,
        "billable_days": 9,
        "diff_days": 3,
        "row_ref": ["csv:daily_fee_detail!F2"],
        "catalog_version": "2026-12-01",
        "reject_reason": None,
        "state": "judged",
    }
    record.update(overrides)
    return record


def _seed(conn, records):
    save_batch(conn, BATCH, catalog_version="2026-12-01", stay_count=len(records), verdict_count=len(records))
    result = save_verdicts(conn, BATCH, records)
    assert result.accepted == len(records), result.rejected_records


def _envelope(event_id: str, *, action: str = "confirm", stay_no: str = "S2026-0001", item_code: str = "ZL0010"):
    return {
        "schema": "2.0",
        "header": {"event_id": event_id, "event_type": "card.action.trigger", "token": "verification-token"},
        "event": {
            "operator": {"open_id": "ou_operator_1"},
            "token": f"card-token-{event_id}",
            "action": {
                "tag": "button",
                "value": {"action": action, "stay_no": stay_no, "item_code": item_code, "audit_batch": BATCH},
                "form_value": {},
            },
            "context": {"open_chat_id": "oc_test_chat", "open_message_id": "om_test_message"},
        },
    }


def _counting_outbound():
    calls: list[dict] = []

    def outbound(payload):
        calls.append(dict(payload))
        return {"ticket_no": f"T-{len(calls):04d}", "http_status": 201}

    return outbound, calls


class _Updater:
    def __init__(self):
        self.calls: list[dict] = []

    def __call__(self, token, card, open_ids):
        self.calls.append({"token": token, "card": card, "open_ids": open_ids})
        return {"ok": True}


def _card_text(card) -> str:
    return "\n".join(element.get("content", "") for element in card["body"]["elements"])


def _long_rows(total: int) -> tuple[DiffRow, ...]:
    return tuple(
        DiffRow(
            stay_no="S2***01",
            item_code="ZL0010",
            item_name="压疮护理",
            billed_days=12,
            billable_days=9,
            diff_days=3,
            row_ref=f"csv:daily_fee_detail!F{index + 2}",
        )
        for index in range(total)
    )


# ---------------------------------------------------------------------------
# 三态：加载 / 空 / 错误三类
# ---------------------------------------------------------------------------


def test_全部状态样例齐全且每个都渲染得出():
    for key in REQUIRED_STATES:
        assert key in SKELETONS, f"缺状态样例 {key}"
        html = render_card_html(SKELETONS[key])
        assert html.startswith('<article class="fee-card')
        assert not HEX_RE.search(html)


def test_加载态不显示任何按钮并给出进度():
    card = SKELETONS["loading"]
    assert card.loading is not None and card.actions is None
    html = render_card_html(card)
    assert "fee-loading" in html
    assert "正在核查" in html
    assert "fee-btn" not in html, "判定进行中不得给确认入口"


def test_空态说明没有可核查明细并给出下一步动作():
    card = SKELETONS["empty"]
    assert card.empty is not None
    assert "没有按日计费" in card.empty.title
    assert card.empty.action.strip(), "空态必须给下一步动作"
    html = render_card_html(card)
    assert "fee-empty" in html
    assert card.empty.action in html
    assert "fee-btn" not in html


def test_错误态三类各有可执行提示():
    assert set(ERROR_KINDS) == {"source_incomplete", "caliber_missing", "writeback_failed"}
    mapping = {
        "source_incomplete": "error",
        "caliber_missing": "error_caliber",
        "writeback_failed": "error_writeback",
    }
    for kind, skeleton_key in mapping.items():
        copy = ERROR_KINDS[kind]
        assert copy.label and copy.title and copy.detail and copy.action
        assert copy.action.startswith("下一步"), f"{kind} 的提示必须可执行"
        card = SKELETONS[skeleton_key]
        assert card.error is not None
        assert card.error.title == copy.title and card.error.action == copy.action
        html = render_card_html(card)
        assert "fee-error" in html
        assert "下一步" in html
        assert copy.title in html
        assert "fee-btn" not in html
    assert "来源不完整" == ERROR_KINDS["source_incomplete"].label
    assert "口径未配置" == ERROR_KINDS["caliber_missing"].label
    assert "写回失败" == ERROR_KINDS["writeback_failed"].label
    # 三类文案互不相同（不是同一句话套三遍）
    assert len({ERROR_KINDS[k].action for k in ERROR_KINDS}) == 3


def test_确认与退回反馈态的卡片文案():
    confirmed = SKELETONS["confirmed"]
    assert confirmed.conclusion.badge == "已写回"
    assert "已确认并写回" in confirmed.conclusion.summary
    assert "回执号 T-20260315-0001" in confirmed.actions.note
    assert confirmed.actions.primary_disabled is True, "已写回后不再提供确认按钮"
    html = render_card_html(confirmed)
    assert "已确认并写回" in html and "回执号 T-20260315-0001" in html
    assert "fee-btn--disabled" in html and " disabled" in html

    rejected = SKELETONS["rejected"]
    assert rejected.conclusion.badge == "已退回"
    assert rejected.conclusion.headline == "已退回"
    assert rejected.actions.primary_label == "已退回" and rejected.actions.primary_disabled is True
    assert "不写回" in rejected.actions.note
    html = render_card_html(rejected)
    assert "已退回" in html and "不写回 HIS" in html
    assert TONES["compliant"].headline not in html


# ---------------------------------------------------------------------------
# 确认反馈：真实回调处理器（原地更新 / 重复点不二次写回 / 退回反馈）
# ---------------------------------------------------------------------------


def test_确认后卡片原地更新为已写回并带回执号_重复点不二次写回():
    conn = open_store(":memory:")
    _seed(
        conn,
        [
            _verdict("S2026-0001", "ZL0010"),
            _verdict("S2026-0002", "ZL0010", item_name="特级护理"),
        ],
    )
    outbound, outbound_calls = _counting_outbound()
    updater = _Updater()
    handler = FeishuCallbackHandler(
        conn, outbound=outbound, card_updater=updater, now=lambda: "2026-03-15T10:00:00Z"
    )

    first = handler.handle(_envelope("evt-feedback-1", action="confirm"))
    assert first["ok"] is True and first["outcome"] == "written_back"
    assert first["ticket_no"] == "T-0001"
    assert first["state_before"] == "judged" and first["state_after"] == "written_back"
    assert len(outbound_calls) == 1, "首次确认只出站写回一次"
    assert len(updater.calls) == 1, "卡片应被原地更新一次"
    first_text = _card_text(updater.calls[0]["card"])
    assert "已确认并写回" in first_text
    assert "回执号：T-0001" in first_text
    assert "状态：judged → written_back" in first_text
    assert "确认写回" not in first_text, "已写回的卡片不再显示确认按钮"
    assert not [el for el in updater.calls[0]["card"]["body"]["elements"] if el.get("tag") == "action"]
    assert first["response"]["toast"]["type"] == "success"

    # 重复点确认（不同 event_id）：走幂等回执，不产生第二次写回
    second = handler.handle(_envelope("evt-feedback-2", action="confirm"))
    assert second["ok"] is True and second["outcome"] == "duplicate"
    assert second["duplicate"] is True and second["outbound_calls"] == 0
    assert second["ticket_no"] == "T-0001"
    assert len(outbound_calls) == 1, "重复点确认不得触发第二次写回"
    second_text = _card_text(updater.calls[-1]["card"])
    assert "此前已确认并写回" in second_text
    assert "回执号：T-0001" in second_text

    # 退回：卡片原地更新为已退回，不写回，也没有回执号
    rejected = handler.handle(_envelope("evt-feedback-3", action="reject", item_code="ZL0010", stay_no="S2026-0002"))
    assert rejected["ok"] is True and rejected["outcome"] == "rejected"
    assert len(outbound_calls) == 1, "退回不得触发写回"
    reject_text = _card_text(updater.calls[-1]["card"])
    assert "已退回" in reject_text and "不写回 HIS" in reject_text
    assert "状态：judged → rejected" in reject_text
    assert "回执号：" not in reject_text
    assert get_verdict(conn, BATCH, "S2026-0002", "ZL0010")["state"] == "rejected"

    # 已退回之后再确认：给阻塞反馈，不推进状态、不出站
    blocked = handler.handle(_envelope("evt-feedback-4", action="confirm", stay_no="S2026-0002"))
    assert blocked["ok"] is False and blocked["outcome"] == "blocked"
    assert len(outbound_calls) == 1
    blocked_text = _card_text(updater.calls[-1]["card"])
    assert "操作被拒" in blocked_text and "状态：rejected → rejected" in blocked_text
    assert get_verdict(conn, BATCH, "S2026-0002", "ZL0010")["state"] == "rejected"
    conn.close()


def test_写回失败时状态保持已确认且卡片给出下一步():
    conn = open_store(":memory:")
    _seed(conn, [_verdict("S2026-0001", "ZL0010")])

    def failing_outbound(payload):
        raise WritebackError(
            "WRITEBACK_TIMEOUT", "HIS 写回超时", retryable=True, attempts=3
        )

    updater = _Updater()
    handler = FeishuCallbackHandler(
        conn, outbound=failing_outbound, card_updater=updater, now=lambda: "2026-03-15T10:00:00Z"
    )
    result = handler.handle(_envelope("evt-fail-1", action="confirm"))
    assert result["outcome"] == "writeback_failed"
    assert result["ok"] is False
    text = _card_text(updater.calls[-1]["card"])
    assert "下一步" in text, "写回失败必须告诉人下一步做什么"
    assert get_verdict(conn, BATCH, "S2026-0001", "ZL0010")["state"] == "judged"
    conn.close()


# ---------------------------------------------------------------------------
# 明细表打磨：分页 / 粘性表头 / 数值右对齐等宽
# ---------------------------------------------------------------------------


def test_分页元信息计算与越界夹取():
    assert paginate_rows(230, 1, 200) == {
        "total": 230, "page": 1, "pages": 2, "page_size": 200, "start": 0, "end": 200,
    }
    assert paginate_rows(230, 2, 200)["start"] == 200
    assert paginate_rows(230, 2, 200)["end"] == 230
    assert paginate_rows(230, 99, 200)["page"] == 2
    assert paginate_rows(230, 0, 200)["page"] == 1
    assert paginate_rows(0, 1, 200) == {
        "total": 0, "page": 1, "pages": 1, "page_size": 200, "start": 0, "end": 0,
    }


def test_超过两百行自动分页_每页最多两百行():
    rows = _long_rows(230)
    assert DETAIL_PAGE_SIZE == 200
    table = DetailTable(columns=DETAIL_COLUMNS, rows=rows, page=1)
    page1 = detail_table(table)
    assert "fee-table--long" in page1
    assert page1.count('<tr class="fee-tr">') == 200
    assert "第 1/2 页 · 共 230 行（每页 200 行）" in page1
    assert 'data-pager="prev" data-page="1" disabled' in page1
    assert 'data-pager="next" data-page="2">下一页' in page1

    page2 = detail_table(DetailTable(columns=table.columns, rows=rows, page=2))
    assert page2.count('<tr class="fee-tr">') == 30
    assert "第 2/2 页 · 共 230 行（每页 200 行）" in page2
    assert 'data-pager="next" data-page="2" disabled' in page2

    clamped = detail_table(DetailTable(columns=table.columns, rows=rows, page=9))
    assert "第 2/2 页" in clamped
    assert clamped.count('<tr class="fee-tr">') == 30

    exactly = detail_table(DetailTable(columns=table.columns, rows=_long_rows(200), max_rows=8))
    assert "fee-table--long" not in exactly, "恰好 200 行不分页"
    assert exactly.count('<tr class="fee-tr">') == 8
    assert "已显示前 8 笔" in exactly and "另有 192 笔" in exactly


def test_数值列表头右对齐且样式等宽数字():
    html = detail_table(DetailTable(columns=DETAIL_COLUMNS, rows=_long_rows(1)))
    assert html.count('<th class="fee-th fee-num">') == 3, "收费天数 / 可计天数 / 差额三列数值表头右对齐"
    assert '<th class="fee-th">住院号</th>' in html
    assert '<th class="fee-th">项目</th>' in html
    assert html.count('<td class="fee-td fee-num">') == 2
    assert 'class="fee-td fee-num fee-num--diff"' in html
    css = CARD_CSS.read_text(encoding="utf-8")
    assert re.search(r"\.fee-num\s*\{[^}]*text-align:\s*right", css, re.S)
    assert re.search(r"\.fee-num\s*\{[^}]*font-variant-numeric:\s*tabular-nums", css, re.S)
    assert re.search(r"\.fee-th\s*\{[^}]*position:\s*sticky", css, re.S)
    assert re.search(r"\.fee-th\s*\{[^}]*top:\s*0", css, re.S)
    assert re.search(r"\.fee-table--long\s+\.fee-table__scroll\s*\{[^}]*overflow-y:\s*auto", css, re.S)
    assert ".fee-pager" in css


def test_可交互元素都有焦点可见样式():
    css = CARD_CSS.read_text(encoding="utf-8")
    for selector in (".fee-btn:focus-visible", "a:focus-visible", "button:focus-visible"):
        assert selector in css, f"缺少焦点样式 {selector}"
    assert ":focus-visible" in css
    assert not re.search(r"outline\s*:\s*(none|0)", re.sub(r"/\*.*?\*/", "", css, flags=re.S), re.I)

    page = preview.render_preview_page()
    buttons = re.findall(r"<button\b[^>]*>", page)
    assert buttons, "预览页应有可交互按钮"
    for tag in buttons:
        assert "fee-btn" in tag, f"按钮缺少令牌化按钮类：{tag[:80]}"
    assert "@media (prefers-reduced-motion: reduce)" in page


def test_卡片与预览页都有动效降级():
    css = CARD_CSS.read_text(encoding="utf-8")
    assert "@media (prefers-reduced-motion: reduce)" in css
    block = css.split("@media (prefers-reduced-motion: reduce)", 1)[1]
    assert "animation-duration" in block and "transition-duration" in block
    assert "animation: none" in block
    page = preview.render_preview_page()
    assert "transition-duration: 0.01ms !important" in page
    assert "animation-duration: 0.01ms !important" in page


# ---------------------------------------------------------------------------
# 预览页：三态 / 确认演示 / 长表分页 / 三档宽度
# ---------------------------------------------------------------------------


def test_预览页包含所有状态与交互演示且无裸色值():
    page = preview.render_preview_page()
    assert not HEX_RE.search(page)
    for key in REQUIRED_STATES:
        assert f'data-state-card="{key}"' in page, f"预览页缺少状态卡片 {key}"
    for marker in (
        "data-demo-card",
        'data-demo-view="judged"',
        'data-demo-view="written_back"',
        'data-demo-view="rejected"',
        "data-demo-feedback",
        "回执号 T-20260315-0001",
        "不会生成第二张核查单",
        "该笔此前已确认并写回",
        "已退回，不写回 HIS",
        "data-fee-long-table",
        "data-fee-long-rows",
        "第 1/2 页 · 共 230 行",
        "data-pager",
        "renderLongPage",
    ):
        assert marker in page, f"预览页缺少 {marker}"
    # 截图页：每态一张
    for key in preview.STATE_SHOT_LABELS:
        single = preview.render_state_page(key)
        assert not HEX_RE.search(single)
        assert 'class="fee-card' in single
        assert "tokens.css" in single and "card.css" in single
    with pytest.raises(KeyError):
        preview.render_state_page("not-a-state")


def test_预览页三档宽度规则齐全():
    page = preview.render_preview_page()
    assert "@media (max-width: 1024px)" in page
    assert "@media (max-width: 768px)" in page
    assert "minmax(min(440px, 100%), 1fr)" in page, "网格列宽必须允许收窄到容器宽度，防止窄屏溢出"
    assert ".table-scroll" in page and "overflow-x: auto" in page, "窄屏下宽表格横向滚动不撑破页面"
    assert preview.take_width_screenshots.__kwdefaults__["widths"] == (1440, 1024, 768)
    assert "第 2/2 页" in detail_table(DetailTable(columns=DETAIL_COLUMNS, rows=_long_rows(230), page=2))


def test_预览页占位按钮与数据均来自令牌和本地演示():
    page = preview.render_preview_page()
    # 页面脚本不写死色值、不使用井号选择器（井号 + 十六进制会被色值扫描误判）
    assert not re.search(r"getElementById\(['\"]", page)
    assert "#" not in preview._PREVIEW_JS
    # 交互脚本覆盖确认 / 重复确认 / 退回三段反馈
    for snippet in ("showDemoView", "data-demo-view", "data-pager", "renderLongPage", "本次出站写回调用 0 次"):
        assert snippet in preview._PREVIEW_JS, f"预览脚本缺少 {snippet}"
