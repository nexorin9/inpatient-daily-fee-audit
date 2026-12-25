"""卡片装配契约测试（任务 43）。

守的是「卡片接上真实业务数据」之后的硬约束，不是「函数存在」这种空断言：

* 真结论文件（``reports/batch_20260315/conclusion.json``）与状态库
  ``list_verdicts`` 行都能装配，且装配结果一致；
* 一屏一个主角：一张卡片只有一条主结论（结论条），明细表只列这一笔的依据行；
* 逐笔给出「计费 12 天 / 按本院口径可计 9 天 / 差 3 天」与差值（差异条）；
* 合法豁免（转科当日两科室各计一天）不画成多计；
* 拒判态写「判不了 —— <原因分类>」四类齐全，不冒充合规、主按钮禁用；
* 每条结论的 ``row_ref`` 都在明细表里成为可点回源表位置的链接；
* 末行脚注固定 ``catalog_version``；
* 装配与渲染路径不写裸色值，样式引用的令牌全部能在 ``tokens.json`` 找到。

跑法::

    python3 -m pytest tests/test_card_assembly.py -q
"""

from __future__ import annotations

import ast
import json
import re
import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CARD_DIR = PROJECT_ROOT / "fee_audit" / "card"
REPORT_DIR = PROJECT_ROOT / "reports" / "batch_20260315"
TOKENS_JSON = PROJECT_ROOT / "design-system" / "tokens.json"
CARD_CSS = CARD_DIR / "card.css"

sys.path.insert(0, str(PROJECT_ROOT))

from fee_audit.card import assembly  # noqa: E402
from fee_audit.card.anchors import AnchorError, anchor_href, anchor_label, parse_anchor  # noqa: E402
from fee_audit.card.states import TONES, UNDETERMINED_REASONS  # noqa: E402
from fee_audit.card.templates import (  # noqa: E402
    render_card_html,
    render_feishu_card,
    render_wecom_card,
)

HEX_RE = re.compile(r"#[0-9a-fA-F]{6}\b|#[0-9a-fA-F]{3}\b")
STAMP = "2026-03-15 18:20"
FORBIDDEN_IMPORTS = {
    "fee_audit.engine",
    "fee_audit.normalize",
    "fee_audit.state",
    "fee_audit.adapters",
    "fee_audit.catalog",
    "fee_audit.planner",
    "fee_audit.writeback",
    "fee_audit.report",
    "fee_audit.im",
}


@pytest.fixture(scope="module")
def batch():
    return assembly.assemble_batch_dir(REPORT_DIR, judged_at=STAMP)


def _record(**overrides):
    base = {
        "stay_no": "S2026-0009",
        "item_code": "ZL0010",
        "item_name": "压疮护理",
        "verdict": "违规",
        "rule_id": "R1",
        "basis_ref": "医保违规负面清单 §3.3",
        "billed_days": 12,
        "billable_days": 9,
        "diff_days": 3,
        "exempted_days": 0,
        "row_ref": ["csv:daily_fee_detail!F2", "csv:settlement_list!N2"],
        "catalog_version": "2026-12-01",
        "reject_reason": None,
        "note": "按日计费收费数量大于按本院口径可计天数",
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# 整批装配与主角
# ---------------------------------------------------------------------------


def test_整批七笔按优先级装配且全部来自真实结论文件(batch):
    assert batch.batch_id == "batch_20260315"
    assert len(batch.cards) == 7
    assert batch.catalog_version == "2026-12-01"
    assert batch.distribution == {"违规": 3, "不可判定": 1, "合规": 3}
    assert batch.primary is batch.cards[0]
    assert batch.keys == (
        "S2026-0001+ZL0010",
        "S2026-0003+ZL0010",
        "S2026-0004+HX0030",
        "S2026-0005+ZL0010",
        "S2026-0002+ZL0010",
        "S2026-0003+HL0040",
        "S2026-0004+ZL0010",
    )
    for card in batch.cards:
        assert card.conclusion is not None, "每张卡片必须有主结论（结论条）"
        assert card.table is not None and card.table.rows, "每张卡片必须列依据行"
        assert card.actions is not None
        assert card.footnote is not None
        assert card.empty is None and card.error is None and card.loading is None


def test_一屏一个主角_结论条逐笔给出完整差值句(batch):
    card = batch.primary
    assert card.tone_key == "violation"
    assert card.conclusion.headline == "差 3 天"
    assert card.conclusion.title == "计费 12 天 / 按本院口径可计 9 天 / 差 3 天"
    assert card.conclusion.badge == "待确认"
    assert card.diff is not None
    assert (card.diff.billed_days, card.diff.billable_days, card.diff.diff_days) == (12, 9, 3)
    html = render_card_html(card)
    assert html.count('<section class="fee-conclusion ') == 1, "一张卡片只能有一个结论条"
    assert html.count("fee-btn--primary") == 1, "一张卡片只能有一个主按钮"
    assert "计费 12 天 / 按本院口径可计 9 天 / 差 3 天" in html
    assert "fee-diff__overflow" in html
    assert "width: 25.00%" in html


def test_每张卡片都只有一个结论条与一个主按钮(batch):
    for card in batch.cards:
        html = render_card_html(card)
        assert html.count('<section class="fee-conclusion ') == 1
        assert html.count("fee-btn--primary") == 1
        assert card.conclusion.title.startswith("计费 ")


def test_合法豁免不画成多计(batch):
    """转科当日两科室各计一天：计费 4 / 可计 3 / 合法豁免 1 / 差 0，条子不出现溢出色。"""
    card = batch.card_for("S2026-0002", "ZL0010")
    assert card.tone_key == "compliant"
    assert "合法豁免 1 天" in card.conclusion.title
    assert "差 0 天" in card.conclusion.title
    assert card.diff is not None and card.diff.exempted_days == 1
    html = render_card_html(card)
    assert "fee-diff__exempt" in html
    assert "fee-diff__overflow" not in html, "合法豁免不得画成多计溢出色"


def test_日期区间类违规没有可计天数时不编造数字():
    record = _record(
        stay_no="S2026-0004",
        item_code="HX0030",
        verdict="违规",
        rule_id="R2",
        billed_days=2,
        billable_days=None,
        diff_days=None,
        row_ref=["csv:daily_fee_detail!F14", "csv:settlement_list!N5"],
        note="费用发生日期 2026-03-18~2026-03-20 超出住院区间 2026-03-01~2026-03-15",
    )
    card = assembly.assemble_verdict_card(record, batch_id="batch_20260315", judged_at=STAMP)
    assert card.conclusion.headline == "违规"
    assert "按本院口径可计 — / 差 —" in card.conclusion.title
    assert card.diff is None, "来源没给可计 / 差额时不画比例条"
    html = render_card_html(card)
    assert "按本院口径可计 — / 差 —" in html
    assert "—" in html


# ---------------------------------------------------------------------------
# 明细表与依据行锚点
# ---------------------------------------------------------------------------


def test_明细表只列本笔依据行且锚点可点回源表(batch):
    conclusion = json.loads((REPORT_DIR / "conclusion.json").read_text(encoding="utf-8"))
    for key, card in zip(batch.keys, batch.cards):
        refs = conclusion[key]["row_ref"]
        assert [row.row_ref for row in card.table.rows] == refs, f"{key} 的明细表必须逐条列出依据行"
        assert card.table.columns == assembly.DETAIL_COLUMNS
        html = render_card_html(card)
        for ref in refs:
            assert f'data-row-ref="{ref}"' in html
            assert f'href="{anchor_href(ref)}"' in html, f"{ref} 必须成为可点击的源表位置"
        # 卡片上住院号脱敏，不回显明文
        assert conclusion[key]["stay_no"] not in html
        assert assembly.mask_stay_no(conclusion[key]["stay_no"]) in html


def test_锚点辅助函数覆盖四种来源形态():
    assert parse_anchor("csv:daily_fee_detail!F2").label == "daily_fee_detail!F2"
    assert anchor_href("csv:daily_fee_detail!F2") == "csv://daily_fee_detail?cell=F2"
    assert anchor_href("xlsx:settlement!D5") == "xlsx://settlement?cell=D5"
    assert anchor_href("api:S2026-0001#0") == "api://S2026-0001?idx=0"
    view_ref = "view:v_inpatient_daily_fee" + "#" + "118"
    assert anchor_label(view_ref) == "v_inpatient_daily_fee" + "#" + "118"
    assert anchor_href(view_ref) == "view://v_inpatient_daily_fee?row=118"
    assert "#" not in anchor_href(view_ref), "深链里不出现井号，避免行号被当成色值"
    assert (
        anchor_href(view_ref, base_url="https://his.example")
        == "https://his.example/view/v_inpatient_daily_fee?row=118"
    )
    with pytest.raises(AnchorError):
        parse_anchor("view:no-locator")
    with pytest.raises(AnchorError):
        parse_anchor("")


def test_口径版本脚注固定且判于时间一致(batch):
    for card in batch.cards:
        assert card.footnote.catalog_version == "2026-12-01"
        assert card.footnote.updated_at == STAMP
        html = render_card_html(card)
        assert "口径版本 2026-12-01" in html
        assert "判于 2026-03-15 18:20" in html


# ---------------------------------------------------------------------------
# 拒判态
# ---------------------------------------------------------------------------


def test_拒判笔写判不了与原因分类且不冒充合规(batch):
    card = batch.card_for("S2026-0005", "ZL0010")
    assert card.tone_key == "undetermined"
    assert card.conclusion.tone_key == "undetermined"
    assert "判不了" in card.conclusion.headline
    assert "来源部分缺失" in card.conclusion.headline
    assert card.undetermined is not None
    assert card.undetermined.reason_key == "source_partial"
    assert "转科科别代码" in card.undetermined.detail
    assert card.actions.primary_disabled is True, "判不了的笔不可确认"
    assert card.diff is None, "可计 / 差额未得出时不画比例条"
    html = render_card_html(card)
    assert "判不了" in html
    assert "来源部分缺失" in html
    assert "fee-tone--undetermined" in html
    assert "fee-btn--disabled" in html
    assert TONES["compliant"].headline not in html
    assert "未发现多计" not in html
    assert "fee-tone--compliant" not in html


@pytest.mark.parametrize(
    "reason, expected_key, expected_label",
    [
        ("口径未配置：转科当日是否计入按日计费天数", "caliber_missing", "口径未配置"),
        ("缺少科室归属字段：费用行无科室编码", "dept_missing", "缺少科室归属字段"),
        ("缺科室归属：费用科室不在住院科室路径内", "dept_missing", "缺少科室归属字段"),
        ("实体绑定歧义：同号不同住院起止时间", "entity_ambiguous", "实体绑定歧义"),
        ("来源部分缺失：转科科别代码、转科时间列", "source_partial", "来源部分缺失"),
    ],
)
def test_四类拒判原因都映射到原因分类(reason, expected_key, expected_label):
    assert assembly.reason_key_for(reason) == expected_key
    record = _record(
        verdict="不可判定",
        billed_days=10,
        billable_days=None,
        diff_days=None,
        reject_reason=reason,
        row_ref=["csv:daily_fee_detail!F16"],
        note=None,
    )
    card = assembly.assemble_verdict_card(record, batch_id="batch_x", judged_at=STAMP)
    assert card.undetermined is not None
    assert card.undetermined.reason_key == expected_key
    assert card.conclusion.headline == f"判不了 —— {expected_label}"
    assert UNDETERMINED_REASONS[expected_key].label == expected_label
    assert card.actions.primary_disabled is True
    html = render_card_html(card)
    assert "判不了" in html and expected_label in html
    assert "未发现多计" not in html


def test_拒判原因为空或不在分类内直接报错():
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(
            _record(verdict="不可判定", billable_days=None, diff_days=None, reject_reason=None),
            batch_id="batch_x",
        )
    assert exc.value.code == "MISSING_REJECT_REASON"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(
            _record(verdict="不可判定", billable_days=None, diff_days=None, reject_reason="说不清"),
            batch_id="batch_x",
        )
    assert exc.value.code == "UNKNOWN_REJECT_REASON"


# ---------------------------------------------------------------------------
# 按钮组状态
# ---------------------------------------------------------------------------


def test_按钮组跟状态机状态一致():
    judged = assembly.assemble_verdict_card(_record(state="judged"), batch_id="b", judged_at=STAMP)
    assert judged.actions.primary_label == "确认写回"
    assert judged.actions.primary_disabled is False
    assert judged.actions.secondary_labels == ("退回",)
    assert "退回不写回" in judged.actions.note
    assert judged.conclusion.badge == "待确认"

    rejected = assembly.assemble_verdict_card(_record(state="rejected"), batch_id="b", judged_at=STAMP)
    assert rejected.actions.primary_label == "已退回"
    assert rejected.actions.primary_disabled is True
    assert rejected.actions.secondary_labels == ()
    assert rejected.conclusion.badge == "已退回"

    written = assembly.assemble_verdict_card(
        _record(state="written_back"), batch_id="b", judged_at=STAMP, ticket_no="T-20260315-0001"
    )
    assert written.actions.primary_label == "已确认并写回"
    assert written.actions.primary_disabled is True
    assert "回执号 T-20260315-0001" in written.actions.note
    assert written.conclusion.badge == "已写回"
    assert "T-20260315-0001" in render_card_html(written)

    confirmed = assembly.assemble_verdict_card(_record(state="confirmed"), batch_id="b")
    assert confirmed.actions.primary_disabled is True
    assert confirmed.conclusion.badge == "已确认"

    via_tickets = assembly.assemble_batch_cards(
        "b", [_record(state="written_back")], tickets={"S2026-0009+ZL0010": "T-VIA-MAP"}, judged_at=STAMP
    )
    assert "回执号 T-VIA-MAP" in via_tickets.primary.actions.note


# ---------------------------------------------------------------------------
# 错误路径
# ---------------------------------------------------------------------------


def test_缺依据行或字段非法时拒绝装配():
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(_record(row_ref=[]), batch_id="b")
    assert exc.value.code == "MISSING_ROW_REF"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(_record(row_ref=["not-an-anchor"]), batch_id="b")
    assert exc.value.code == "INVALID_ROW_REF"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(_record(catalog_version=""), batch_id="b")
    assert exc.value.code == "MISSING_CATALOG_VERSION"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(_record(verdict="待定"), batch_id="b")
    assert exc.value.code == "UNKNOWN_VERDICT"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(_record(reject_reason="口径未配置"), batch_id="b")
    assert exc.value.code == "UNEXPECTED_REJECT_REASON"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_verdict_card(_record(), batch_id="")
    assert exc.value.code == "MISSING_BATCH_ID"


def test_批次级一致性校验():
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_batch_cards(
            "b", [_record(), _record(stay_no="S2026-0008", catalog_version="2025-01-01")]
        )
    assert exc.value.code == "MIXED_CATALOG_VERSION"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_batch_cards(
            "batch_20260315",
            [_record(catalog_version="2025-01-01")],
            manifest={"batch": "batch_20260315", "catalog_version": "2026-12-01"},
        )
    assert exc.value.code == "MANIFEST_CATALOG_MISMATCH"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_batch_cards(
            "other_batch",
            assembly.load_conclusion(REPORT_DIR / "conclusion.json"),
            manifest={"batch": "batch_20260315"},
        )
    assert exc.value.code == "BATCH_MISMATCH"
    with pytest.raises(assembly.CardAssemblyError) as exc:
        assembly.assemble_batch_cards("b", [_record(), _record()])
    assert exc.value.code == "DUPLICATE_KEY"


# ---------------------------------------------------------------------------
# 状态库行直接装配
# ---------------------------------------------------------------------------


def test_状态库行与结论文件装配出同一批卡片(tmp_path):
    from fee_audit.state import store

    conn = store.open_store(tmp_path / "state.sqlite3")
    try:
        conclusion = json.loads((REPORT_DIR / "conclusion.json").read_text(encoding="utf-8"))
        records = list(conclusion.values())
        store.save_batch(
            conn,
            "batch_20260315",
            catalog_version="2026-12-01",
            stay_count=5,
            verdict_count=len(records),
            now="2026-03-15 18:20:00",
        )
        saved = store.save_verdicts(conn, "batch_20260315", records, now="2026-03-15 18:20:00")
        assert saved.accepted == 7 and saved.rejected == 0
        rows = store.list_verdicts(conn, "batch_20260315")
    finally:
        conn.close()

    by_file = assembly.assemble_batch_dir(REPORT_DIR, judged_at=STAMP)
    by_state = assembly.assemble_batch_cards("batch_20260315", rows, judged_at=STAMP)
    assert by_state.keys == by_file.keys
    assert by_state.distribution == by_file.distribution
    for state_card, file_card in zip(by_state.cards, by_file.cards):
        assert state_card.conclusion == file_card.conclusion
        assert state_card.diff == file_card.diff
        assert state_card.table == file_card.table
        assert state_card.actions == file_card.actions
        assert state_card.footnote == file_card.footnote


# ---------------------------------------------------------------------------
# 令牌纪律与 IM 外壳
# ---------------------------------------------------------------------------


def _imported_modules(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.add(node.module)
    return modules


def test_装配层不写裸色值也不引入业务模块():
    for path in (CARD_DIR / "assembly.py", CARD_DIR / "anchors.py"):
        text = path.read_text(encoding="utf-8")
        assert not HEX_RE.search(text), f"{path.name} 里出现裸色值"
        imported = _imported_modules(path)
        offending = {
            module
            for module in imported
            if any(module == root or module.startswith(root + ".") for root in FORBIDDEN_IMPORTS)
        }
        assert not offending, f"{path.name} 引入了业务模块：{sorted(offending)}"


def test_渲染路径只读tokens_json且输出无裸色值(batch):
    data = json.loads(TOKENS_JSON.read_text(encoding="utf-8"))
    flat: set[str] = set()
    for group, members in data.items():
        if isinstance(members, dict):
            css_group = str(group).replace("_", "-")
            flat.update(f"{css_group}-{key}" for key in members)
    css = CARD_CSS.read_text(encoding="utf-8")
    used = set(re.findall(r"var\(--([a-zA-Z0-9-]+)\)", css))
    external = {name for name in used if not name.startswith("fee-")}
    missing = sorted(name for name in external if name not in flat)
    assert not missing, f"card.css 引用了 tokens.json 里没有的令牌：{missing}"
    for tone_key in ("violation", "compliant", "undetermined"):
        spec = TONES[tone_key]
        for token_name in (spec.color, spec.bg, spec.border, spec.text):
            node = data
            for part in token_name.split("."):
                node = node[part]
            assert isinstance(node, str) and HEX_RE.fullmatch(node), f"{token_name} 不是 tokens.json 的色值"
    for card in batch.cards:
        html = render_card_html(card)
        assert not HEX_RE.search(html), "装配出的卡片 HTML 里出现裸色值"


def test_飞书与企微外壳承载同一份装配内容(batch):
    card = batch.primary
    feishu = render_feishu_card(card)
    wecom = render_wecom_card(card)
    feishu_text = " ".join(element.get("content", "") for element in feishu["body"]["elements"])
    assert card.conclusion.headline in feishu_text
    assert "计费 12 天 / 按本院口径可计 9 天 / 差 3 天" in feishu_text
    assert card.footnote.catalog_version in feishu_text
    assert card.conclusion.headline in wecom["main_title"]["title"]
    assert card.footnote.catalog_version in wecom["sub_title_text"]
    for row in card.table.rows:
        assert row.row_ref in feishu_text, "IM 文案里保留完整依据行锚点"
    action_elements = [element for element in feishu["body"]["elements"] if element.get("tag") == "action"]
    assert len(action_elements) == 1
    buttons = action_elements[0]["actions"]
    assert buttons[0]["text"]["content"] == "确认写回"
    assert buttons[0]["behaviors"][0]["value"]["action"] == "confirm"
    assert buttons[1]["text"]["content"] == "退回"
