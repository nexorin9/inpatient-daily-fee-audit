# 金标准夹具（人工标注，参与通过判定）

本目录存放「住院按日计费核查」的人工标注金标准，用于判定内核的混淆矩阵对拍。
**它不参与生成压力集，也不由规则引擎产出**——期望结论全部由人工依条款录入。

## 1. 规模与构成

| 项 | 数量 | 说明 |
|---|---|---|
| 总例数 | **88** | 每条一个 `case_id`（`gold-001` … `gold-088`） |
| 正样本（应判违规） | **44**（50.0%） | R1 超天数 32 例 + R2 日期越界 11 例 + 复合命中 1 例（计入 R1） |
| 负样本（非违规） | **44**（50.0%） | 其中**应判不出**（undetermined）**13** 例、**应判合规**（应判错/合法样本）**31** 例 |
| 应判不出占比 | 13 / 88 = 14.8% | 满足拒判率 ≤ 0.15 的门槛 |
| 应判错（合法） | 31 ≥ 18 | 转科当日两科室各计一天、出院当日不计、手术日计费、跨零点入出院、院外/转科分段 |

字段：`case_id` / `title` / `input` / `expected_key` / `expected_verdict` / `expected_basis` /
`expected_rule_id` / `is_negative` / `source` / `annotator` /（可选）`expected_diff_days` /
`expected_reject_prefix` / `expected_flags`。

`input` 即 `StayRecord` 结构（`stay_no / in_at / out_at / actual_stay_days / dept_path /
transfers[] / fee_items[] / missing_columns[] / stay_row_ref`，可选 `op_dates` 与
`caliber_override`）；`expected_key = 住院号+项目编码`。

## 2. 来源

- **官方种子**（`domain/cases/`，`confidence: official`）：
  - `fraud_review_cases.json#fraud-004` → 正样本（按日计费 12 天 vs 实际 9 天，R1）；
  - `fraud_review_cases.json#fraud-002` → **合法负样本**（正常转科，转科当日两科室各计一天，不构成违规）；
  - `settlement_qc_cases.json#qc-004` → 正样本（费用日期超出住院日期范围，R2）。
- **人工标注的脱敏批次**：收费处日结岗 + 医保办结算审核岗依据 `domain/rules/医保违规负面清单.md`
  （§3.1 第 1 项 / §3.3 / §4 第 6 条）与 `domain/dictionaries/医保结算清单字段规范.md`
  （医保办发〔2021〕34 号）逐条录入；口径变体（`day_boundary / count_discharge_day /
  count_transfer_day / count_op_day`）按各院自定口径分支分别标注。

## 3. 标注流程（双人标注 + 仲裁）

1. **收费处日结岗（A）**按门诊/住院收费日常口径逐条给出初判；
2. **医保办结算审核岗（B）**独立复核，重点核对 R1 区间包含、R2 越界与转科豁免；
3. 两人结论不一致时由**信息科**按条款原文仲裁并写入 `expected_basis`；
4. 条目元数据 `annotator` 记录「收费处日结岗A+医保办结算审核岗B（分歧信息科仲裁）」。

## 4. 防泄漏说明（反自证循环）

- `tests/gold/cases.json` 是**人工标注快照**；`_author_fixture.py` 只是把人工录入的场景表序列化，
  **不 import `fee_audit` 任何判定/归一代码**，也不调用规则函数。判定内核在任务 5 之后才能读取它。
- 生成器造的数据只进 `tests/stress/`，**不在此目录**；`tests/test_gold_fixture.py` 断言
  本目录内不存在 `stress` 来源或 `stress` 前缀文件。
- 任何调整期望结论的改动必须注明依据条款（`expected_basis`），不能为了「让引擎全对」而改标签。
