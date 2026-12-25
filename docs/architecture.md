# 架构说明（Architecture）

本文档写清住院按日计费核查系统 `inpatient-daily-fee-audit` 的骨架与硬约束：
**权威数据源与实体绑定 → 判定三态 → 卡片装配 → 确认回写与失败恢复 → 幂等与并发防护**。
接口细节看源码与测试，离线的产品口径看 `README.md` / `docs/ui-stack.md` / `docs/concepts/`。

---

## 1. 定位与边界

| 项 | 约定 |
| --- | --- |
| 交付形态 | 常驻进程经 IM 推卡片（飞书长连接主通道 / 企微自建应用模板卡片 / 企微群机器人单向），**不建独立前端** |
| 交互入口 | 卡片按钮（`confirm` / `reject`）、群内回复指令、CLI `confirm` 兜底 —— 三者共用同一状态机 |
| 写回出口 | 唯一出站：`fee_audit/writeback/idempotency.py::confirm_and_write` → `POST {CF_HIS_BASE_URL}/api/v1/inpatient/fee-audit/tickets` |
| 入站端口 | 不监听任何入站 HTTP 端口（飞书走长连接 WebSocket；企微走模板卡片回调 / 群机器人） |
| 凭据 | 一律从环境变量读取（`fee_audit/config.py`），代码与配置无凭据字面量，默认路径不指向任何 mock 端点 |
| 只读原则 | 系统对 HIS 只读视图 / 投递文件 / 查询接口只读；只有经人工确认的逐笔核查单才出站写回 |

---

## 2. 端到端数据流

```text
                    ┌──────────────── 取数形态 A/B/C（只读）────────────────┐
                    │  A. HIS 只读三视图（CF_HIS_DSN）                       │
                    │  B. 文件投递目录（CF_BILLING_DROP_DIR：CSV/GB18030/xlsx）│
                    │  C. HIS 查询接口（CF_HIS_BASE_URL，只读 GET）           │
                    └──────────────────────────┬─────────────────────────────┘
                                               ▼
                 adapters/*  ──► normalize/*（分段、口径归一、实体绑定、来源完整性）
                                               │  StayRecord（转科分段 + 费用行 + 依据行）
                                               ▼
                 engine/rules + engine/verdicts + engine/severity
                                               │  逐笔三态判定：违规 / 合规 / 不可判定
                                               ▼
                 report/conclusion.py ──► reports/<batch>/conclusion.json
                                           reports/<batch>/run_manifest.json
                 report/baseline.py  ──► reports/<batch>/baseline.json（合规按日计费基准清单）
                                               │
                                               ▼
                 card/assembly.py ──► card/templates.py（IM 卡片：飞书 / 企微）
                                               │
                                               ▼
                 人工点「确认写回」/「退回」 ──► im/actions.py::CardActionExecutor
                 （或群回复指令 / CLI confirm）        │
                                                       ▼
                 state/transitions.py 状态机（SQLite：verdicts / transitions / confirmations）
                                                       │ 仅合法跃迁；守卫拒绝不可判定与终态
                                                       ▼
                 writeback/idempotency.py::confirm_and_write（幂等键 stay_no+item_code+audit_batch）
                                                       │  BEGIN IMMEDIATE 单飞
                                                       ▼
                 writeback/his_client.py::post_ticket ──► HIS 写回接口（Bearer + Idempotency-Key）
                                                       │  成功：回执号 → receipts 表 → 状态 written_back
                                                       │  失败：failed 回执、原状态不变、可重试
```

---

## 3. 权威数据源与实体绑定

### 3.1 权威来源与单调取数

- 三种取数形态产出的 `StayRecord` 结构一致（`adapters/base.py`，一致性由 `tests/test_adapters_conformance.py` 约束）。
- 三视图取数缺任一视图时返回 `PARTIAL_SOURCE`，**不按部分视图出结论**（宁可不出，不凑结论）。
- 源表列名与目录 `field_map` 不一致时抛 `FIELD_MAPPING_MISMATCH` 并列出缺失列与期望列；**绝不猜列名**，由信息科改目录映射后重跑。
- 指标口径字段（如转科、手术日）只取结算清单侧，不从病案首页补算（R5：`caliber_source_settlement_only`）。

### 3.2 实体绑定（`stay_no` 双因子）

- 住院号 `stay_no` 不是全局唯一键：同一住院号可能被复用。实体绑定用**双因子**（住院号 + 入出院时间等时间/科室特征）落到唯一一次住院。
- 并列命中两个候选无法消歧时，不猜、不合并，直接拒判：`实体绑定歧义`（`fee_audit/normalize/binding.py`）。
- 业务键固定为 `stay_no + item_code`（`conclusion.json` 的键即此）；键数恒等于判定条数，聚合层用 `check_key_count` 强制校验。

### 3.3 分段与口径归一

- 一次住院按转科切成若干**科室归属段**；每段再按本院口径（`Caliber`：`day_boundary` 日界、`count_discharge_day` 出院日、`count_transfer_day` 转科日、`count_op_day` 手术日）折算每段可计天数。
- 口径参数可空；**缺口径即拒判**（`口径未配置`），不采用默认值兜底。
- 按日项目以目录 `daily_items` 为准；目录之外的收费项目不参与按日天数核减（避免误判，也不是拒判）。
- 费用行缺科室归属字段时拒判 `缺少科室归属字段`；来源列缺失时拒判 `来源部分缺失`。

### 3.4 判定三态与拒判语义

| 判定 | 含义 | 能否确认写回 |
| --- | --- | --- |
| 违规 | 命中规则（R1 按日超天数 / R2 费用日期越界 / R3 合法转科交叉核对等），附 `rule_id`、`basis_ref`、`row_ref` | 可确认 / 可退回 |
| 合规 | 按本院口径不超过可计天数（含合法豁免，如转科当日两科室各计一天） | 可确认 / 可退回 |
| 不可判定 | 判不了：`口径未配置` / `缺少科室归属字段` / `实体绑定歧义` / `来源部分缺失` | **不可确认**，只可退回；卡片「确认」按钮禁用，状态机守卫 `UNDETERMINED_NOT_CONFIRMABLE` |

每条结论都带 `catalog_version` 与依据（`basis_ref` + `row_ref`），可事后按当时口径版本复核。
`card/anchors.py` 把 `row_ref` 锚点（如 `csv:daily_fee_detail!F2`、`view:v_inpatient_daily_fee!<row>`）渲染成可点链接（设置 `CF_SOURCE_LINK_BASE` 时指向源系统）。

---

## 4. 产物

| 文件 | 写入方 | 用途 |
| --- | --- | --- |
| `reports/<batch>/conclusion.json` | `report/conclusion.py` | 键 → 逐笔结论（判定 / 天数 / 依据 / 拒判原因 / 口径版本） |
| `reports/<batch>/run_manifest.json` | `report/conclusion.py` + `report/batch_runner.py` | 笔数、判定分布、拒判分布、`input_fingerprint`、耗时、峰值内存、写回统计 |
| `reports/<batch>/baseline.json` | `report/baseline.py`（CLI `export`） | 合规按日计费基准清单（第二出口）：按 `stay_no + item_code` 给最多可计天数，供收费处开单前自查；不可判定不反推 |
| `reports/gold-matrix.{json,md,misses.json}` | `engine/evaluate.py` | 金标准 88 例回归矩阵 |
| `reports/bench-baseline-vs-engine.{json,md}` | `engine/benchmark.py` | 朴素标量基线 vs 区间包含引擎的误报率对比 |

`run_manifest.writeback_count` 在运行期恒为 0（未经确认不出站）；`baseline.json` 是只读产物，不写回 HIS。

---

## 5. 状态迁移

状态机在 `fee_audit/state/transitions.py`，合法跃迁表显式写死（`LEGAL_TRANSITIONS`），表外一律拒绝：

```text
                       ┌──────────► rejected（终态，不写回 HIS）
                       │              ▲
  pending ──► judged ──┼──► confirmed ─┴─► written_back（终态，带 HIS 回执号）
     │                 │
     └──► undetermined ┴──► rejected（只可退回；确认一律被拒）
```

| 迁移 | 触发 | 落库 |
| --- | --- | --- |
| `pending → judged` | 判定完成写入状态库（`save_verdicts` 默认 `judged`；不可判定默认 `undetermined`） | `verdicts.state` |
| `pending/judged → confirmed` | 卡片「确认写回」/ 群回复指令 / CLI `confirm` 经 `CardActionExecutor.confirm` 且写回成功 | `transitions`、`confirmations`、`audit_log` |
| `judged/undetermined → rejected` | 卡片「退回」/ 群回复 / CLI `confirm --reject` | `transitions`、`confirmations`（decision=rejected） |
| `confirmed → written_back` | 写回拿到 HIS 回执号 `ticket_no` | `transitions`、`writeback_receipts(ticket_no)` |

守卫与留痕：

- **同一守卫两端生效**：`confirm_block_reason()` 同时给卡片按钮可用性（`card_action_states`）与状态机用。`undetermined`、`rejected`、`written_back`、`pending` 均不可确认。
- 非法跃迁不悄悄改状态：写一条 `transition_rejected` 审计行（操作者、时间、企图从哪到哪），抛 `IllegalTransitionError`（`UNDETERMINED_NOT_CONFIRMABLE` / `ILLEGAL_TRANSITION`），原状态不变。
- 每次合法跃迁写 `transitions` 行并落 `audit_log`；确认/退回写 `confirmations`（同键幂等，不产生第二条）。
- 单笔确认/退回成功后刷新批次汇总状态：全批为 `written_back`/`rejected` 时批次置 `written_back`，否则已出回执的批次置 `partial_writeback`。

四个入口共用同一状态机与唯一写回出口（`fee_audit/im/actions.py::CardActionExecutor`）：
飞书长连接卡片回调（`im/feishu.py::FeishuCallbackHandler`）、企微自建应用模板卡片回调（`im/wecom_app.py::WeComCardCallbackHandler`）、群内回复指令（`im/reply_command.py`）、CLI `confirm`（`cli.py::run_confirm`）。

---

## 6. 确认回写与失败恢复

### 6.1 唯一写回出口与报文

- 写回报文由 `writeback/his_client.py::build_ticket_payload` 组装并校验：`stay_no`、`item_code`、`audit_batch`、`billed_days`、`billable_days`、`diff_days`、`rule_id`、`basis_ref`、`row_ref`、`catalog_version`、`confirmed_by`、`confirmed_at`、`explanation`。
- 请求：`POST {CF_HIS_BASE_URL}/api/v1/inpatient/fee-audit/tickets`，头 `Authorization: Bearer {CF_HIS_TOKEN}`、`Idempotency-Key: stay_no+item_code+audit_batch`。
- 幂等键：`writeback/idempotency.py::idempotency_key(stay_no, item_code, audit_batch)`，三段显式可解析。
- 成功响应必须带 `ticket_no`（或 `receipt_no` / `ticket_id`），否则按 `WRITEBACK_BAD_RESPONSE` 失败处理，不编造回执号。

### 6.2 失败分类与恢复

| 失败 | 错误码 | 是否重试 | 状态 |
| --- | --- | --- | --- |
| 超时 | `WRITEBACK_TIMEOUT` | 退避重试，封顶 3 次 | 保持 `judged` |
| 连接失败 | `CONNECT_FAILED` | 退避重试，封顶 3 次 | 保持 `judged` |
| 5xx | `WRITEBACK_SERVER_ERROR` | 退避重试，封顶 3 次 | 保持 `judged` |
| 4xx | `WRITEBACK_REJECTED` | 不重试（拒绝即拒绝） | 保持 `judged` |
| 2xx 但缺回执号 / 非预期状态码 | `WRITEBACK_BAD_RESPONSE` | 不重试 | 保持 `judged` |
| 缺凭据 / 报文非法 | `MISSING_CREDENTIAL` / `INVALID_PAYLOAD` | 不重试 | 保持 `judged`，零出站 |

恢复语义：

- 出站失败落 `writeback_receipts(status=failed, ticket_no=NULL)`，**不占成功回执**；原状态保持 `judged`，不写确认记录。
- 失败后卡片更新为写回失败态（`ERROR_KINDS["writeback_failed"]`，给出「下一步：核对 HIS 接口后重新确认」）；操作员可再次点确认 / 再跑 CLI `confirm` 重试，直到拿到回执号。
- 部分成功：批次内已成功的笔落成功回执并推进到 `written_back`，失败笔留在 `judged`，批次状态 `partial_writeback`（`writeback/batch.py`），不把整批标成已写回。
- 已写回 / 已退回的笔再操作：分别被守卫拦为 `ILLEGAL_TRANSITION`，或返回 `duplicate` 并带首次回执号且 `outbound_calls = 0`。

### 6.3 长连接断线降级

- 首选通道：飞书长连接（`im/feishu.py::FeishuLongConnection`）收卡片按钮回调；断线按退避重连，缺 `websockets` 或缺凭据时置 `state="unavailable"`、`degraded_reason=<code>` 并明确回调 `on_degraded`，不无限重试、不静默假活。
- 降级入口：群内回复指令（工号白名单核验）与 CLI `confirm`，二者与卡片按钮共用状态机与写回出口，终态与留痕一致。
- 启动自检 `doctor` 检查长连接可用性与回调事件订阅：未配置 `CF_FEISHU_EVENT_SUBSCRIPTIONS=card.action.trigger` 时直接 `EVENT_SUBSCRIPTION_MISSING` 报错退出，不静默启动。

---

## 7. 幂等与并发防护

| 层级 | 机制 | 实现 |
| --- | --- | --- |
| 批次投递 | 同批次输入指纹相同（`input_fingerprint`）→ `duplicate_delivery=True`，不重算、不重写结论、不出第二张单 | `report/batch_runner.py::run_batch` |
| 断点续跑 | 每完成一笔写检查点（`flush` + `fsync`），中断后从检查点继续；完成后清理检查点 | `report/batch_runner.py` |
| 逐笔写回 | 幂等键查已有成功回执直接返回（不调用出站）；并发同键用 SQLite `BEGIN IMMEDIATE` 单飞：一个线程出站，另一个拿首次回执号，`outbound_calls` 合计 1 | `writeback/idempotency.py::attempt_write / confirm_and_write` |
| 卡片回调 | `event_id` 持久化去重（`im_event_dedup`）；企微按 `EventKey+TaskId` 组合键去重 | `im/dedup.py`、`im/feishu.py`、`im/wecom_app.py` |
| 卡片更新 | 卡片 token 限次（`CardTokenLimiter` 默认 2 次），超限报 `CARD_TOKEN_EXHAUSTED` 但业务结果不变；企微 `response_code` 一次有效 | `im/feishu.py`、`im/wecom_app.py` |
| 状态机 | 非法跃迁写 `transition_rejected` 审计行，不改状态；确认记录同键幂等（`ON CONFLICT DO NOTHING`） | `state/transitions.py`、`state/store.py` |
| 目录版本 | 结论逐笔带 `catalog_version`；旧版本可用同参数 `replay` 复核同结论 | `catalog/versioning.py`、CLI `replay` |

并发写回验收口径（`tests/test_writeback_idempotency.py`）：两线程同键确认 → 结果都 `ok` 且回执号相同，`outbound_calls` 排序为 `[0, 1]`，出站实际 1 次，`confirmations` 1 条，`transitions` 2 条，终态 `written_back`。

---

## 8. 配置与凭据位

所有配置从环境变量读取（`fee_audit/config.py::load_settings`）；缺必需项明确报码，不内置默认凭据、不指向 mock 地址。

| 环境变量 | 必填 | 用途 |
| --- | --- | --- |
| `CF_HIS_BASE_URL` | 写回 / 接口取数时必填 | HIS 接口基址（只读接口 + 写回 `/api/v1/inpatient/fee-audit/tickets`） |
| `CF_HIS_TOKEN` | 写回时必填 | 写回 Bearer 令牌 |
| `CF_HIS_DSN` | 视图取数 / `doctor` 视图自检时必填 | 只读视图连接串（`sqlite:///path.db` 或 `oracle://user:pass@host:1521/service`） |
| `CF_BILLING_DROP_DIR` | 文件投递时必填 | 结算单投递目录 |
| `CF_STATE_DB` | 否 | 状态库路径（默认 `state/fee_audit_state.sqlite3`） |
| `CF_FEISHU_APP_ID` / `CF_FEISHU_APP_SECRET` / `CF_FEISHU_BOT_TOKEN` | 飞书主通道必填 | 飞书应用凭据 |
| `CF_FEISHU_EVENT_SUBSCRIPTIONS` | 飞书主通道必填 | 长连接已订阅事件（`card.action.trigger`）；未声明 → `doctor` 报 `EVENT_SUBSCRIPTION_MISSING` |
| `CF_WECOM_CORP_ID` / `CF_WECOM_SECRET` / `CF_WECOM_AGENT_ID` | 企微自建应用时必填 | 企微自建应用凭据（回调需 `CF_WECOM_CARD_TOKEN`） |
| `CF_WECOM_WEBHOOK_URL` | 否 | 企微群机器人单向推送 webhook |
| `CF_SOURCE_LINK_BASE` | 否 | 卡片依据行锚点跳转源系统的基址 |
| `CF_MODEL_BASE_URL` / `CF_MODEL_API_KEY` / `CF_MODEL_NAME` / `CF_MODEL_TIMEOUT_S` | 否 | 模型网关（仅语义归并 / 一句话说明，不推进状态） |

---

## 9. 启动自检（doctor）

`python -m fee_audit.cli doctor [--json]`：只读检查，不写回、不改状态库；共 8 项，任一失败退出码 1 并打印 `[error] DOCTOR_FAILED: 环节=错误码`。

| 检查项 | 通过条件 | 典型失败码 |
| --- | --- | --- |
| `catalog` | 目录可载入且口径参数齐全（`Caliber.missing_keys()` 为空） | `CATALOG_INVALID`、`CALIBER_INCOMPLETE` |
| `credentials.his_writeback` | `CF_HIS_BASE_URL` + `CF_HIS_TOKEN` 齐全 | `MISSING_CREDENTIAL`（列出缺失变量） |
| `credentials.feishu` | 飞书三件套齐全 | `MISSING_CREDENTIAL` |
| `credentials.intake` | 至少配置 `CF_BILLING_DROP_DIR` / `CF_HIS_DSN` / `CF_HIS_BASE_URL` 之一 | `MISSING_CREDENTIAL` |
| `credentials.wecom`（可选） | 未配置视为通过；配了自建应用则三项必须齐 | `MISSING_CREDENTIAL` |
| `views` | `CF_HIS_DSN` 可连且三视图齐全（`db_view.fetch_views` 返回 ok） | `MISSING_CREDENTIAL`、`CONNECT_FAILED`、`PARTIAL_SOURCE`、`FIELD_MAPPING_MISMATCH` |
| `long_connection` | 飞书长连接凭据与依赖（`websockets`）就绪 | `DRIVER_MISSING`、`MISSING_CREDENTIAL` |
| `event_subscription` | 已声明并校验回调事件订阅（含 `card.action.trigger`，且不与 `_v1` 同订） | `EVENT_SUBSCRIPTION_MISSING`、`EVENT_SUBSCRIPTION_CONFLICT`、`UNKNOWN_EVENT_SUBSCRIPTION` |

---

## 10. 可观测性与错误码

- 结构化日志（JSONL，`report/logging.py`）：批次开始/逐笔判定/重复投递/运行摘要/完成，住院号脱敏，凭据不落日志。
- 错误码表 `report/error_codes.py`：每个码给出含义、触发条件、可执行动作与所属环节；码表外错误也有兜底条目，不静默、不丢原文。
- 运行摘要 `report/summary.py`：从已落盘的 `conclusion.json` + `run_manifest.json` 汇总笔数、分布、耗时。
- 状态库审计：`transitions`、`confirmations`、`writeback_receipts`、`audit_log`（含 `transition_rejected`），可用 `store.replay_audit()` 回放。

---

## 11. 验收与预览管线

### 11.1 一键验收 `scripts/verify.sh`

`bash scripts/verify.sh` 一条命令跑「安装 → 运行 → 验证」四步，每步输出落 `logs/verify/NN-*.log` 并在终端回显；任一步失败立即以该步非 0 退出码退出并打印失败环节名、退出码与日志尾部：

1. **环境准备**：在 `VERIFY_VENV`（默认 `.venv`）建虚拟环境并 `pip install -r requirements.txt`（`httpx / openpyxl / websockets / pytest`），再做依赖导入自检。
2. **运行**：`python -m fee_audit.cli run --batch tests/samples/batch_20260315 --out reports/`，断言结论 7 笔且 `S2026-0001+ZL0010` 为「计费 12 天 / 可计 9 天 / 差 3 天」。
3. **金标准回归**：`python -m fee_audit.engine.evaluate`（88 例，门槛 precision ≥ 0.95 / recall ≥ 0.85 / 拒判率 ≤ 0.15），落 `reports/gold-matrix.*`。
4. **基准对比**：`python -m fee_audit.cli bench --out reports`（引擎 precision ≥ 0.95 且高于朴素基线），落 `reports/bench-baseline-vs-engine.*`。

离线复验可设 `VERIFY_SKIP_INSTALL=1`（要求该 venv 已装好依赖）。

### 11.2 本地卡片预览与截图管线（`fee_audit/preview.py`）

- 预览页渲染七态卡片（满数据 / 拒判 / 加载 / 空 / 错误三类 / 已写回 / 已退回）与状态总览、确认反馈本地演示、230 行分页样张；**只是截图验收工具，不是交付形态**。
- 截图驱动：**Playwright 优先**（`sync_playwright` + Chromium 固定 viewport），未装 Playwright 时回退本机 Chrome / Edge 的 `--headless=new --screenshot`，两路都不可用则报错并给出安装命令。
- 三档宽度固定 `1440 / 1024 / 768`：`python -m fee_audit.preview --widths` → `docs/screenshots/preview-{1440,1024,768}.png`；`--states` → 9 张 `state-*.png`；`--all-shots` 全量重生成。CSS 在 1024 / 768 有媒体查询，宽表在 `.table-scroll` 内横向滚动，不塌版。

---

## 12. 模块索引

```text
fee_audit/
├── cli.py                 run / replay / export / doctor / bench / confirm
├── doctor.py              启动自检 8 项（只读）
├── config.py              环境变量配置面（含 CF_FEISHU_EVENT_SUBSCRIPTIONS 解析）
├── preview.py             本地卡片预览页 + 统一截图入口（Playwright 优先）
├── adapters/              取数：db_view（三视图）/ file_drop（投递）/ his_api（接口）+ 适配器契约
├── normalize/             分段、口径归一、实体绑定、来源完整性、转科校验
├── engine/                规则算子、三态判定、分级、聚合、金标准 evaluate、benchmark
├── catalog/               目录与口径参数（daily_fee_catalog.json）、版本留痕
├── card/                  令牌 tokens / 图标 icons / 状态 states / 卡片模板 templates / 锚点 anchors / 装配 assembly
├── im/                    飞书长连接与卡片、企微模板卡片与 webhook、回复指令、共用动作执行器、回调去重
├── state/                 SQLite 存储 store + 状态机 transitions
├── writeback/             HIS 写回客户端 his_client、幂等 writeback idempotency、批量编排 batch
├── report/                conclusion / batch_runner / baseline / error_codes / logging / summary
└── planner/               步骤计划校验与执行
```
