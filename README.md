# 住院按日计费核查系统

> 住院收费处把一批出院结算单放进投递目录 → 系统按本院口径逐笔核按日计费天数 → 一分钟内出一张卡片：哪笔多计了几天、差在源表哪两行，医保办点「确认写回」后才写回收费处核查单。

住院按日计费核查系统把「翻四张表人工核按日计费天数」这件事变成「投递一批、逐笔给差值与依据行、人工确认后写回核查单」。判定只做数值与区间比较，口径来自院内目录且版本化，**口径没定就不判**（显示「判不了」，而不是显示成合规）。系统对 HIS 只读，唯一出站写回由人工确认触发，同一笔重复确认只生成一张核查单。

---

## 适用场景 / 目标岗位

| 岗位 | 什么时候用 | 得到什么 |
|------|------------|----------|
| 住院收费处日结岗 | 出院批次日结前，把一批脱敏出院结算单投进投递目录 | 一张卡片：哪笔按日计费多计了几天、差在源表哪两行，可直接点回源表核对 |
| 医保办结算审核岗 | 收到卡片后，在同一批次内逐笔处理 | 每笔的「确认写回 / 退回」按钮 + 口径版本脚注（当时按哪套口径判的可复核） |
| 医保办管理员 | 开单前想知道某患者某按日项目最多可计几天 | 只读的合规按日计费基准清单 `baseline.json`，不写回、不触发核查单 |
| 病区护士长 | 被告知「这笔需要说明」 | 一句话说明：差几天、多出来的是哪几天、依据哪条口径 |
| 信息科接口岗 | 视图字段改名或取数失败 | 结构化错误码 + 缺失列清单（**不猜列名**），按清单改映射即可 |
| 信息科运维岗 | 上线前、改配置后、长连接断线时 | `doctor` 启动自检报告；以及群内回复指令与 CLI 确认两条兜底通道 |

---

## 能力要点

- **逐笔给出差值与依据行**：每条结论都写清「计费 12 天 / 按本院口径可计 9 天 / 差 3 天」，并附源表的行锚点（CSV 单元格、只读视图行或接口序号），医保办能一键回到源表看差在哪几行。
- **口径归一后再比天数**：先按本院口径把一次住院切成若干段（转科、跨零点入出院、手术日都算进去），再逐段比 —— 不会把「转科当日两个科室各计一天」误判成多收费，合法豁免单独记 `exempted_days`。
- **判不了就说判不了**：口径未配置、源表缺列、科室归属不清、住院实体绑定歧义时，给出「不可判定 + 原因分类」，绝不猜一个默认值填进去蒙混过关；不可判定的笔在卡片上「确认写回」按钮禁用。
- **人工确认是唯一写回触发点**：未经人工确认，出站写回调用数为 0；同批重投或重复点确认只生成一张核查单，并返回首次回执号。
- **口径目录版本化**：每条结论都带 `catalog_version`；口径改了，历史结论仍能按当时的版本复核，事后能解释「当时为什么这么判」。
- **脏数据不静默吞掉**：GB18030 生僻字、缺列、重复行、脏行、超长字段都能扛住，并在运行摘要里逐条报出跳过了什么、为什么跳。
- **三通道 IM + 两条兜底**：飞书长连接交互卡片为主通道，企业微信自建应用模板卡片与企微群机器人 webhook 并存；长连接断线时可用群内回复指令（工号白名单核验）或 CLI `confirm` 完成等价确认，三条入口共用同一状态机与同一写回出口。
- **第二出口只读自查**：`export` 产出合规按日计费基准清单，按「住院号 + 项目编码」给出最多可计天数，供收费处开单前自查；不可判定与口径缺失的笔不反推天数（置 `null` 并给原因）。

---

## 快速开始

### 依赖

- Python ≥ 3.11（开发与全量测试在 3.13 上跑通）
- 第三方依赖见 `requirements.txt`：`httpx`（HIS 接口读写与模型网关）、`openpyxl`（xlsx 投递解析）、`websockets`（飞书长连接）、`pytest`（测试）
- 截图验收工具 `fee_audit.preview` 优先用 Playwright（可选安装），未安装时自动回退本机 Chrome / Edge 的 headless 模式

### 安装

```bash
cd inpatient-daily-fee-audit
python -m venv .venv && source .venv/bin/activate
python -m pip install -r requirements.txt
```

Windows（Git Bash / PowerShell）激活虚拟环境的命令为 `.venv\Scripts\activate` 或 `.venv\Scripts\Activate.ps1`。

### 配置

凭据一律从环境变量读，代码与配置里不出现任何密钥、地址字面量；默认启动路径不指向任何 mock 端点 —— 缺凭据就明确报 `MISSING_CREDENTIAL` 以非 0 退出。跑本地样例批次、`replay`、`export`、`bench` **不需要**配置任何凭据；接入院内系统、`doctor` 的视图自检、`confirm` 写回时才需要对应变量。

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `CF_BILLING_DROP_DIR` | 无 | 文件投递目录（取数形态 B）；住院收费处把结算清单导出文件放这里 |
| `CF_HIS_DSN` | 无 | HIS 只读视图连接串（取数形态 A），只读账号 |
| `CF_HIS_BASE_URL` | 无 | HIS 接口基址，读接口与写回都用它 |
| `CF_HIS_TOKEN` | 无 | HIS 接口 / 写回令牌（`Authorization: Bearer`） |
| `CF_STATE_DB` | `state/fee_audit_state.sqlite3` | 状态库（SQLite）路径：判定状态、确认记录、回执与审计 |
| `CF_MODEL_BASE_URL` / `CF_MODEL_API_KEY` / `CF_MODEL_NAME` | 无 | 模型网关基址 / 令牌 / 模型名（OpenAI-compatible 协议，仅语义归并与一句话说明，不推进状态） |
| `CF_MODEL_TIMEOUT_S` | `20` | 模型调用超时（秒） |
| `CF_FEISHU_APP_ID` / `CF_FEISHU_APP_SECRET` / `CF_FEISHU_BOT_TOKEN` | 无 | 飞书长连接与卡片发送凭据 |
| `CF_FEISHU_EVENT_SUBSCRIPTIONS` | 无 | 长连接已订阅事件，逗号分隔；须含 `card.action.trigger`，且不得与 `card.action.trigger_v1` 同订 |
| `CF_FEISHU_BASE_URL` | `https://open.feishu.cn` | 飞书开放平台基址（测试替身或代理时才覆盖） |
| `CF_WECOM_CORP_ID` / `CF_WECOM_SECRET` / `CF_WECOM_AGENT_ID` | 无 | 企业微信自建应用凭据 |
| `CF_WECOM_CARD_TOKEN` | 无 | 企业微信模板卡片回调校验令牌 |
| `CF_WECOM_WEBHOOK_URL` | 无 | 企业微信群机器人 webhook（**只推送、不承载确认**） |
| `CF_REPLY_WHITELIST` | 空 | 群内回复指令可确认/退回的工号白名单（逗号、分号、空白分隔；未配置则 fail-closed 拒绝全部确认） |
| `CF_SOURCE_LINK_BASE` | 无 | 卡片依据行锚点跳转源系统的基址；设置后锚点渲染为可点链接 |

### 构建与验证

```bash
# 一键验收：建 venv + 装依赖 → 跑样例批次 → 金标准回归 → bench，四步日志落 logs/verify/
bash scripts/verify.sh

# 只跑快速回归（判定引擎、口径、卡片、通道等全部测试）
python -m pytest tests/ -q

# 一条命令跑通真实形态样例批次 → 逐笔判定 → 批次结论文件
python -m fee_audit.cli run --batch tests/samples/batch_20260315 --out reports/
```

### 主命令速查

```bash
python -m fee_audit.cli run     --batch tests/samples/batch_20260315 --out reports/     # 跑一批并落结论
python -m fee_audit.cli replay  --batch tests/samples/batch_20260315 --out reports/     # 同参复跑比对（可复现性）
python -m fee_audit.cli export  --batch batch_20260315 --reports reports/               # 基准清单 baseline.json
python -m fee_audit.cli doctor                                                          # 启动自检（只读）
python -m fee_audit.cli bench   --out reports/                                          # 基线 vs 引擎误报率对比
python -m fee_audit.cli confirm --batch batch_20260315 --stay S2026-0001 --item ZL0010 --operator E1001
python -m fee_audit.preview --all-shots --evidence                                      # 重生成卡片预览与证据截图
```

---

## 命令 / 接口 / 配置说明

### 关键配置项

| 配置项 | 默认值 | 说明 |
|--------|--------|------|
| `CF_HIS_DSN` | 无 | 视图取数与 `doctor` 视图自检连接串，支持 `sqlite:///path.db` 这类只读库或院内数据库 DSN |
| `CF_HIS_BASE_URL` | 无 | HIS 接口基址；只读查询与写回共用，必须含协议头 |
| `CF_HIS_TOKEN` | 无 | 写回与接口查询的 Bearer 令牌；缺失即 `MISSING_CREDENTIAL`，零出站 |
| `CF_BILLING_DROP_DIR` | 无 | 文件投递目录（扫描其下结算清单与按日明细） |
| `CF_STATE_DB` | `state/fee_audit_state.sqlite3` | 状态库；`confirm --state-db` 可覆盖 |
| `CF_MODEL_TIMEOUT_S` | `20` | 模型调用超时，解析失败回退为默认值 |

### CLI 子命令

| 命令 | 用途 | 关键参数 | 失败表现 |
|------|------|----------|----------|
| `run` | 跑一批投递文件（或单个文件），逐笔判定并落 `reports/<batch>/conclusion.json` 与 `run_manifest.json` | `--batch` 必填；`--out` 默认 `reports/`；顶层 `--catalog` 指定核查目录 | 投递目录不存在 → `[error] ...` 退出码 1；同指纹重复投递标记 `duplicate_delivery` 不重算 |
| `replay` | 同参复跑同一批，与既有结论逐字段比对，验证结论可复现 | `--batch`、`--out`、`--batch-id`、`--json` | 无既有结论 → `REPLAY_REFERENCE_NOT_FOUND`；字段不一致 → 非 0 并列出差异字段 |
| `export` | 产出合规按日计费基准清单 `reports/<batch>/baseline.json`（最多可计天数） | `--batch` 批次号、`--reports`、`--out`、`--json` | 缺 `conclusion.json` → `CONCLUSION_NOT_FOUND`；清单为空/非法 → `INVALID_CONCLUSION` |
| `doctor` | 启动自检：凭据位 / 视图连通性 / 长连接订阅状态 / 目录口径完整性，只读不改状态 | `--json` 输出结构化报告 | 任一项失败退出码 1，stderr 打印 `[error] DOCTOR_FAILED: 环节=错误码`；回调事件未订阅报 `EVENT_SUBSCRIPTION_MISSING` |
| `bench` | 朴素标量基线 vs 区间包含引擎的误报率对比，落 `reports/bench-baseline-vs-engine.{json,md}` | `--out` 报告目录、`--json` | 引擎 precision < 0.95 或未高于基线 → `[error] BENCH_GATE_FAILED` 退出码 1 |
| `confirm` | 长连接断线时的等价确认入口：确认写回或退回一笔，与卡片按钮共用同一状态机与写回出口 | `--batch`、`--stay`、`--item`、`--operator` 必填；`--reject`、`--reason`、`--explanation`、`--state-db`、`--reports`、`--json` | 不可判定/终态 → 阻塞并说明原因；缺 HIS 凭据 → `MISSING_CREDENTIAL` 退出码 1，不产生回执 |

> 日常核对工作流在 IM 卡片里完成，CLI 是运维排障、长连接断线兜底与批处理自动化通道。凭据只从环境变量读；`confirm` 的写回凭据只读 `CF_HIS_BASE_URL` / `CF_HIS_TOKEN`，两者缺失时明确失败、零出站。

### 错误与降级

| 场景 | 表现 | 处理方式 |
|------|------|----------|
| 投递目录不存在 / 文件不可解析 | 退出码 1 + 可读错误 | 不出结论，提示检查投递目录；不静默产出空批次 |
| 源表缺列（如缺「转科科别代码」「转科时间」） | 该住院判为**不可判定**，拒判原因「来源部分缺失」 | 不静默补值；信息科补齐导出或改映射后重跑 |
| 视图列名与目录 `field_map` 不一致 | 结构化错误码 `FIELD_MAPPING_MISMATCH` + 缺失列清单 | 按清单改目录映射，不猜列名；改完重跑 |
| 口径参数未配置（日界/出院日/转科日/手术日） | 该笔判为**不可判定**，拒判原因「口径未配置」 | 不按默认值兜底；由医保办在目录里定口径后重跑 |
| 费用明细无科室列 / 一费用对多段有歧义 | 该笔判为**不可判定**，拒判原因「缺少科室归属字段」或「实体绑定歧义」 | 不用患者当前科室兜底（兜底会造出看似确定的错误结论） |
| 费用日期超出住院区间 | 判违规（R2），同项目多行集中在出院日后追加「一次性补传」标记 | 标记**不作违规定性**，定性由医保办人工判断 |
| 文件编码非 UTF-8 | 自动嗅探 GB18030 并在运行摘要里记下实际编码 | 生僻字姓名不再乱码；两者都不成立则报错而非乱读 |
| 写回超时 / 5xx / 连接失败 | 失败回执（`status=failed`，无回执号），状态保持 `judged`，卡片更新为「写回失败」态 | 退避重试封顶 3 次；仍失败时操作员可再点确认或重跑 `confirm`，不生成第二张核查单 |
| 写回 4xx / 响应缺回执号 | `WRITEBACK_REJECTED` / `WRITEBACK_BAD_RESPONSE`，不重试 | 核对 HIS 接口报文与配置，不编造回执号 |
| 长连接缺 `websockets` 或缺飞书凭据 | 长连接不可用（`DRIVER_MISSING` / `MISSING_CREDENTIAL`），`doctor` 明确报错 | 用群内回复指令或 CLI `confirm` 兜底，行为与卡片按钮完全一致 |
| 同一个卡片回调重复投递 | 按 `event_id` 持久化去重，回放首次结果 | 不重复推进状态、不重复写回 |
| 卡片更新 token 超次 | 本地限次（默认 2 次）先行拦截，报 `CARD_TOKEN_EXHAUSTED` | 业务结果不受影响，结论与回执以状态库为准 |

### 对接现有系统

| 形态 | 对端 / 协议 | 方向 | 凭据位 |
|---|---|---|---|
| 数据库只读视图 | HIS `v_inpatient_daily_fee` / `v_ip_admit_transfer` / `v_stay_days` | 读 | `CF_HIS_DSN` |
| 文件投递 | 医保局格式结算清单 + 病区按日明细（CSV / GB18030 / xlsx） | 读 | `CF_BILLING_DROP_DIR`（或 CLI `--batch`） |
| 正式接口 | `GET {CF_HIS_BASE_URL}/api/v1/inpatient/stays/{stay_no}` | 读 | `CF_HIS_TOKEN` |
| 出站写回 | `POST {CF_HIS_BASE_URL}/api/v1/inpatient/fee-audit/tickets`（**唯一业务状态变更出口**），头 `Authorization: Bearer`、`Idempotency-Key: {stay_no}+{item_code}+{audit_batch}` | **写** | `CF_HIS_TOKEN` |
| 飞书主通道 | 长连接订阅 `card.action.trigger` + `POST /open-apis/im/v1/messages` + 卡片更新 | 读写 | `CF_FEISHU_*` |
| 企微自建应用 | 模板卡片回调 + 消息发送 | 读写 | `CF_WECOM_CORP_ID` / `CF_WECOM_SECRET` / `CF_WECOM_AGENT_ID` / `CF_WECOM_CARD_TOKEN` |
| 企微群机器人 | webhook 单向推送（**不承载确认**） | 写 | `CF_WECOM_WEBHOOK_URL` |

系统不监听任何入站 HTTP 端口：飞书走长连接 WebSocket，企微走模板卡片回调与群机器人 webhook。脱敏替身只出现在测试数据层（`tests/samples/`）；院内真实数据通过上表的正式接口与投递目录接入，替身不代表最终对接方式。

---

## 典型场景

### 场景 1：住院收费处日结岗 · 日结前投递一批出院结算单

收费处把医保局格式的结算清单与按日计费明细放进投递目录，系统按目录口径逐笔判定并把卡片推到结算审核群；收费处按卡片看哪笔多计了几天、差在源表哪两行，点表内依据行即可回源核对。

```bash
python -m fee_audit.cli run --batch "$CF_BILLING_DROP_DIR" --out reports/
```

### 场景 2：医保办结算审核岗 · 在卡片上确认或退回一笔

医保办在卡片上看到「计费 12 天 / 按本院口径可计 9 天 / 差 3 天」与依据行，核对无误后点「确认写回」——系统此时才幂等写回 HIS 核查单，卡片原地更新并带回执号；点「退回」则只留退回记录、不写回 HIS。重复点确认只会返回首次回执号，不会生成第二张核查单。

```bash
python -m fee_audit.cli confirm --batch batch_20260315 --stay S2026-0001 --item ZL0010 --operator E1001
```

### 场景 3：医保办结算审核岗 · 长连接断线时在群里回复指令确认

飞书长连接断线或卡片回调不可用时，审核岗在群里直接发「确认 1」「退回 2」「查 3」即可；机器人只接受 `CF_REPLY_WHITELIST` 白名单里的工号，先回显笔号与脱敏住院号，再执行与卡片按钮相同的状态机。一条消息里命中多个不同指令不会被猜测执行，而是提示只发一条。

```bash
python -m fee_audit.cli confirm --batch batch_20260315 --stay S2026-0003 --item ZL0010 --operator E1001 --reject --reason "病程记录与计费天数不符"
```

### 场景 4：信息科接口岗 · 视图字段改名导致取数失败

信息科收到 `FIELD_MAPPING_MISMATCH` 与缺失列清单，按《医疗保障基金结算清单填写规范》核对源表列名后只改目录里的 `field_map`，不猜列名、不改代码；改完重跑本批即可恢复产出，`replay` 可同时证明历史结论未受影响。

```bash
grep -rn "field_map" fee_audit/catalog/daily_fee_catalog.json
python -m fee_audit.cli replay --batch tests/samples/batch_20260315 --out reports/
```

### 场景 5：住院收费处开单岗 · 开单前查某患者某按日项目最多可计几天

收费处开单前需要知道某患者某按日项目按本院口径最多能计几天，用只读的基准清单自查：清单按「住院号 + 项目编码」给 `max_billable_days`，同时给合法豁免天数与不可判定原因；它不写回 HIS、不触发核查单，口径缺失的笔不会反推天数。

```bash
python -m fee_audit.cli export --batch batch_20260315 --reports reports/
```

### 场景 6：医保办质控岗 · 按口径版本复核某笔历史结论

医保办对某笔结论有疑问时，先看卡片底部的口径版本脚注（例如 `口径版本 2026-12-01`），再用同一批投递目录与同一目录版本复跑比对；若字段、判定、天数、依据行完全一致，说明历史结论按当时口径可复现，差异会逐字段列出。

```bash
python -m fee_audit.cli replay --batch tests/samples/batch_20260315 --out reports/ --json
```

### 场景 7：信息科运维岗 · 上线前与改配置后跑启动自检

上线前或改过环境变量后跑一次 `doctor`：逐项检查目录口径完整性、HIS 写回凭据、飞书/企微凭据位、取数入口、视图连通性、长连接依赖与事件订阅；回调事件没订阅会直接报 `EVENT_SUBSCRIPTION_MISSING`，不会被静默当成可用。任何一项失败都以非 0 退出并指到具体环节。

```bash
python -m fee_audit.cli doctor
```

### 场景 8：医保办质控岗 · 抽检误报率是否退化

每一次口径调整或规则变更后，用固定基准集对比朴素标量基线与区间包含引擎的误报率；引擎 precision 须 ≥ 0.95 且高于基线，否则命令以 `BENCH_GATE_FAILED` 非 0 退出，报告落 `reports/bench-baseline-vs-engine.{json,md}`。

```bash
python -m fee_audit.cli bench --out reports/
```

---

## 输出样例

### 批次结论文件（`reports/<批次>/conclusion.json`）

每笔一个键（业务键 = 住院号 + 项目编码），键数恒等于判定条数，等于 0 或多出一条都视为聚合错误。

```json
{
  "S2026-0001+ZL0010": {
    "stay_no": "S2026-0001",
    "item_code": "ZL0010",
    "item_name": "床位费",
    "dept_code": "0103",
    "verdict": "违规",
    "rule_id": "R1",
    "basis_ref": "医保违规负面清单 §3.3（超标准收费：按日计费项目收费数量大于实际住院天数；源自《医疗保障基金使用监督管理条例》国务院令第 735 号 第 38 条第 3 项）",
    "billed_days": 12,
    "billable_days": 9,
    "diff_days": 3,
    "exempted_days": 0,
    "row_ref": ["csv:daily_fee_detail!F2", "csv:daily_fee_detail!F3", "csv:settlement_list!N2"],
    "catalog_version": "2026-12-01",
    "reject_reason": null,
    "flags": [],
    "note": "按日计费收费数量大于按本院口径可计天数"
  }
}
```

### 终端输出（每笔四行：结论 / 天数 / 依据行 / 口径版本）

```text
[S2026-0001] ZL0010 床位费  违规  (R1)
    计费 12 天 / 按本院口径可计 9 天 / 差 3 天
    依据行：csv:daily_fee_detail!F2、csv:daily_fee_detail!F3、csv:settlement_list!N2
    口径版本：2026-12-01
```

### 合规按日计费基准清单（`reports/<批次>/baseline.json`）

每条给出最多可计天数与来源条目；不可判定的条目不反推天数而是给原因：

```json
{
  "kind": "daily_fee_baseline",
  "batch": "batch_20260315",
  "catalog_version": "2026-12-01",
  "purpose": "合规按日计费基准清单（第二出口）：收费处开单前按 住院号+项目编码 自查该患者该项目最多可计天数；只读产物，不写回 HIS、不触发核查单",
  "entries": {
    "S2026-0002+ZL0010": {
      "stay_no": "S2026-0002",
      "item_code": "ZL0010",
      "item_name": "床位费",
      "max_billable_days": 4,
      "status": "ok",
      "unavailable_reason": null,
      "verdict": "合规",
      "billed_days": 4,
      "billable_days": 3,
      "exempted_days": 1,
      "diff_days": 0
    },
    "S2026-0005+ZL0010": {
      "stay_no": "S2026-0005",
      "item_code": "ZL0010",
      "item_name": "床位费",
      "max_billable_days": null,
      "status": "undetermined",
      "unavailable_reason": "来源部分缺失：转科科别代码、转科时间列",
      "verdict": "不可判定"
    }
  },
  "summary": {
    "entries": 6,
    "with_max_days": 5,
    "undetermined": 1,
    "unavailable": 0,
    "skipped_non_daily": 1
  }
}
```

### 卡片确认反馈（IM 结果卡片文案）

```text
操作被拒，状态未变 / 或 操作结果
  状态：judged → written_back
  回执号：T-20260315-0001
  操作人：E1001
  说明：已确认并写回；重复点击不再二次写回
```

### 依据行锚点（`row_ref`）三种形态

| 形态 | 含义 | 示例 |
|---|---|---|
| `view:<视图>?row=<行号>` | 数据库只读视图行（`CF_SOURCE_LINK_BASE` 设置后为 `{base}/view/<视图>?row=<行号>`） | `view:v_inpatient_daily_fee?row=118` |
| `csv:<表名>!<列字母><行号>` / `xlsx:<表名>!<单元格>` | 投递文件中的单元格 | `csv:daily_fee_detail!F2` |
| `api:<住院号>?idx=<序号>` | 接口返回的序号 | `api:S2026-0001?idx=3` |

---

## 概念 / 实测对照

### 视觉目标

交付形态是 IM 卡片（飞书 / 企业微信），因此界面即卡片：主屏只有一条主结论（结论条），下方是逐笔/明细表与差异条，末行固定口径版本脚注。本机只保留卡片预览页用于截图验收，不是交付形态，也不建独立前端。

结构化视觉目标卡见 [`docs/concepts/visual-target.md`](docs/concepts/visual-target.md)，含三个状态（起始态 / 首个可用瞬间 / 成形态）的画面元素清单、配色与字号阶梯、必须可达的约束；组件与令牌取舍另见 [`docs/ui-stack.md`](docs/ui-stack.md) 与 [`docs/architecture.md`](docs/architecture.md)。

### 实测证据

真实运行产物截图落在 [`docs/screenshots/`](docs/screenshots/)：

| 截图 | 内容 |
|------|------|
| [`state-full.png`](docs/screenshots/state-full.png) | 满数据卡片：结论条「差 3 天」+ 明细表（数值右对齐）+ 差异条 + 确认/退回/查看全部按钮 |
| [`state-undetermined.png`](docs/screenshots/state-undetermined.png) | 拒判态卡片：结论条「判不了 —— 口径未配置」、主按钮禁用、脚注说明「判不了的笔不可确认」 |
| [`state-empty.png`](docs/screenshots/state-empty.png) | 空态：本批没有按日计费项目，下一步给「等待下一批投递」 |
| [`state-loading.png`](docs/screenshots/state-loading.png) | 加载态：核查中进度与已用时间 |
| [`state-error.png`](docs/screenshots/state-error.png) / `state-error_caliber.png` / `state-error_writeback.png` | 错态三类：来源不完整、口径未配置、写回失败，各自带错误码与下一步 |
| [`state-confirmed.png`](docs/screenshots/state-confirmed.png) / [`state-rejected.png`](docs/screenshots/state-rejected.png) | 已确认并写回（带回执号）/ 已退回 |
| [`reply-command.png`](docs/screenshots/reply-command.png) | 群内回复指令确认的真实落库结果（住院号脱敏） |
| [`baseline-export.png`](docs/screenshots/baseline-export.png) | 基准清单导出片段：真实命令输出 + 清单条目 + `baseline.json` 原文 |
| [`preview-1440.png`](docs/screenshots/preview-1440.png) / [`preview-1024.png`](docs/screenshots/preview-1024.png) / [`preview-768.png`](docs/screenshots/preview-768.png) | 1440 / 1024 / 768 三档宽度，验证不塌版 |

> **诚实标注**：视觉目标是「设计意图」，实测截图是「真实运行产物」。这些截图由本机卡片模板经 `fee_audit.preview` 真实渲染并按本机 headless 浏览器截取，**不是**在飞书或企业微信客户端里截的图；两者在字体栅格、气泡外框、按钮交互反馈与局部间距上必然有差距。视觉目标里的部分动效（例如按钮按压反馈）只在预览页的本地演示脚本中近似呈现，IM 客户端内的真实观感需在院内客户端验收时复核。实现没有声称与目标完全一致。

---

## 架构与数据流

```text
  取数形态 A/B/C（只读）
  ┌───────────────────────────────────────────────────────────────┐
  │ A. HIS 三只读视图（CF_HIS_DSN）                                │
  │ B. 文件投递目录（CF_BILLING_DROP_DIR：CSV / GB18030 / xlsx）    │
  │ C. HIS 查询接口（CF_HIS_BASE_URL，只读 GET）                   │
  └───────────────────────────┬───────────────────────────────────┘
                              ▼  ① 取数：编码嗅探 / 脏行剔除 / 重复去重 / 缺列标记
                  StayRecord（统一内部结构：住院 + 转科 + 费用行）
                              ▼  ② 口径归一：按转科切段、按科室归属聚合按日计费窗口
                  ItemWindow（逐项目计费窗口与可计天数）
                              ▼  ③ 三态判定：违规 / 合规 / 不可判定（带拒判原因）
        report/conclusion.py ─┼─► reports/<batch>/conclusion.json + run_manifest.json
        report/baseline.py   ─┴─► reports/<batch>/baseline.json（只读第二出口）
                              ▼  ④ 卡片装配（card/assembly.py → card/templates.py）
                 IM 卡片：飞书交互卡片 / 企微模板卡片 / 摘要
                              ▼  ⑤ 人工确认（卡片按钮 / 群回复指令 / CLI confirm）
                 state/transitions.py 状态机 + writeback/idempotency.py
                              ▼  ⑥ 幂等写回 POST /api/v1/inpatient/fee-audit/tickets
                 回执号 → 状态库 receipts → 卡片原地刷新
```

- **幂等键**：写回以 `stay_no + item_code + audit_batch` 为键，同批重投、重复确认只产生一张核查单并返回同一回执号。
- **状态不被误推进**：未经人工确认，出站写回调用数恒为 0；模型输出不推进任何状态。
- **失败不静默改数据**：缺列、缺口径、科室归属不清、实体绑定歧义一律走「不可判定」，不猜值补齐；脏行与重复行逐条留痕。
- **依据行必备**：缺 `row_ref` 的结论不计合格，不得进入结论文件。
- **口径唯一入口**：所有天数换算走同一个口径函数；口径版本写进每条结论，可按历史版本复现。

---

## 安全与合规边界

- 本系统只做**账务一致性核查**，不输出诊断与治疗建议，不介入临床路径。
- 结论只落在核查单上，**不自动退费、不自动改价**；退费与改价由收费处按院内流程决定。
- 卡片与日志中的住院号按脱敏规则输出（如 `S2***01`），不落患者可识别明细；凭据不回显、不落日志。
- 「一次性补传」只作加权标记，**不作违规定性**，定性由医保办人工判断。
- 凭据只从环境变量读，代码、配置与样本里不出现任何密钥或真实院内地址；默认启动路径不指向任何 mock 端点。

---

## 验收与自检

| 验收项 | 命令 | 期望结果 |
|--------|------|----------|
| 一键验收全流程 | `bash scripts/verify.sh` | 安装 → 运行 → 金标准回归 → bench 四步通过，退出码 0 |
| 全量回归全绿 | `python -m pytest tests/ -q` | 全部通过（419 项） |
| 一条命令跑出带依据行的判定 | `python -m fee_audit.cli run --batch tests/samples/batch_20260315 --out reports/` | 终端打印「计费 12 天 / 按本院口径可计 9 天 / 差 3 天」，共 7 笔：违规 3 / 合规 3 / 不可判定 1 |
| 批次结论文件落地 | 同上 | `reports/batch_20260315/conclusion.json` 生成，键数 = 判定条数 = 7 |
| 转科当日双科室各计一天不误报 | 同上 | `S2026-0002+ZL0010` 判定为合规且 `exempted_days = 1`，基准清单给「最多可计 4 天（含合法豁免 1 天）」 |
| 缺列住院判不了而非判合规 | 同上 | `S2026-0005+ZL0010` 判定为「不可判定」，拒判原因「来源部分缺失」 |
| 脏数据被识别并留痕 | 同上 | 运行摘要中 `dirty_rows = 2`、`duplicate_rows = 1` |
| 基准清单可自查 | `python -m fee_audit.cli export --batch batch_20260315 --reports reports/` | `reports/batch_20260315/baseline.json` 生成：6 条按日项目、可计 5、不可判定 1、跳过非按日 1 |
| 结论可复现 | `python -m fee_audit.cli replay --batch tests/samples/batch_20260315 --out reports/` | 退出码 0，逐字段一致 |
| 金标准回归 | `bash scripts/verify.sh` 第三步 | 88 例阈值通过，落 `reports/gold-matrix.*` |
| 引擎不劣于基线 | `python -m fee_audit.cli bench --out reports/` | 门槛通过，落 `reports/bench-baseline-vs-engine.{json,md}` |
| 启动自检可判失败 | `python -m fee_audit.cli doctor` | 缺凭据/未订阅回调事件时退出码 1 并打印 `[error] DOCTOR_FAILED: 环节=错误码` |
| 凭据无字面量 | `python -m pytest tests/ -q -k 凭据` | 通过 |

---

## 项目结构

```text
inpatient-daily-fee-audit/
├── README.md                         本文档（产品说明，面向医院用户）
├── qrcode.jpg                        公众号二维码
├── requirements.txt                  依赖清单（httpx / openpyxl / websockets / pytest）
├── .gitignore                        排除运行时数据与缓存，保留 qrcode.jpg
├── scripts/
│   └── verify.sh                     一键验收：建 venv 装依赖 → run → 金标准回归 → bench
├── docs/
│   ├── architecture.md               架构说明：数据源、实体绑定、状态迁移、写回与幂等
│   ├── ui-stack.md                   卡片 UI 栈取舍与交互约定
│   ├── DESIGN.md                     设计令牌与视觉口径
│   ├── concepts/visual-target.md     结构化视觉目标卡（三状态）
│   ├── screenshots/                  真实运行截图（七态 + 三档宽度 + 证据图）
│   ├── specimen.html / specimen-icons.html / preview-cards.html   预览与样张页
├── fee_audit/
│   ├── __init__.py                   包说明与版本
│   ├── cli.py                        命令行入口：run / replay / export / doctor / bench / confirm
│   ├── config.py                     环境变量配置面（凭据一律从环境变量读）
│   ├── doctor.py                     启动自检：目录 / 凭据 / 视图 / 长连接订阅四项
│   ├── preview.py                    卡片预览页与真实截图管线（Playwright 优先、Chrome 回退）
│   ├── catalog/
│   │   ├── schema.py                 目录 / 口径 / 条目模型与加载校验
│   │   ├── versioning.py             口径目录版本化与按版本复核
│   │   └── daily_fee_catalog.json    核查项目目录（版本化 + 口径参数）
│   ├── planner/
│   │   ├── planner.py                目录 + 批次 → 确定性有序步骤
│   │   ├── validate.py               三条硬校验（工具在目录内 / 依赖不前向引用 / 判定步引用上游）
│   │   └── runner.py                 步骤执行器（上游产物按 step_<dep_id> 取）
│   ├── adapters/
│   │   ├── base.py                   统一内部结构 StayRecord / FeeItem / Transfer
│   │   ├── file_drop.py              文件投递适配器（编码嗅探 / 脏行 / 重复行 / 缺列）
│   │   ├── db_view.py                只读视图适配器（DSN 连接与列校验）
│   │   ├── his_api.py                HIS 查询接口适配器（只读 GET）
│   │   └── conformance.py            三形态一致性检查
│   ├── normalize/
│   │   ├── caliber.py                口径归一：天数换算唯一入口
│   │   ├── stay_segments.py          住院事件分段（段区间互不重叠）
│   │   ├── item_windows.py           按日计费窗口聚合与科室归属
│   │   ├── binding.py                住院实体绑定（双因子消歧）
│   │   ├── provenance.py             来源完整性与指标口径来源校验
│   │   └── transfer_check.py         转科事件校验
│   ├── engine/
│   │   ├── verdicts.py               三态判定与拒判语义
│   │   ├── rules.py                  R1 / R2 / R3 判定算子
│   │   ├── audit.py                  逐笔判定编排与同项目多窗口合并
│   │   ├── rowref.py                 依据行锚点生成与可信度
│   │   ├── severity.py               严重度与阈值
│   │   ├── evaluate.py               金标准 88 例回归矩阵
│   │   └── benchmark.py              基线 vs 引擎误报率对比
│   ├── report/
│   │   ├── conclusion.py             批次结论文件与运行摘要
│   │   ├── batch_runner.py           批次运行、断点续跑与同指纹幂等
│   │   ├── baseline.py               合规按日计费基准清单（第二出口）
│   │   ├── summary.py                运行摘要汇总
│   │   ├── logging.py                结构化日志与住院号脱敏
│   │   └── error_codes.py            错误码表（含义 / 触发 / 动作 / 环节）
│   ├── card/
│   │   ├── states.py                 七态与拒判原因、错态文案目录
│   │   ├── templates.py              卡片九组件骨架与九种骨架（HTML / 飞书 / 企微）
│   │   ├── assembly.py               判定记录 → 卡片模型装配与排序
│   │   ├── anchors.py                依据行锚点解析与链接
│   │   ├── icons.py                  线性图标（无 emoji）
│   │   ├── tokens.py                 设计令牌读取
│   │   └── card.css                  卡片样式（全部走令牌）
│   ├── im/
│   │   ├── feishu.py                 飞书长连接、回调幂等、卡片更新限次
│   │   ├── wecom_app.py              企微自建应用模板卡片回调
│   │   ├── wecom_webhook.py          企微群机器人单向推送
│   │   ├── reply_command.py          群内回复指令解析与白名单核验
│   │   ├── actions.py                卡片动作执行器（四条入口共用的状态机桥）
│   │   └── dedup.py                  回调事件持久化去重
│   ├── state/
│   │   ├── store.py                  状态库（SQLite：verdicts / transitions / receipts / audit）
│   │   └── transitions.py            状态机合法跃迁表与守卫
│   ├── writeback/
│   │   ├── idempotency.py            幂等写回与并发单飞
│   │   ├── his_client.py             HIS 写回客户端与凭据解析
│   │   └── batch.py                  批次部分写回处理
│   └── model/
│       ├── gateway.py                模型网关（OpenAI-compatible）
│       └── prompts.py                语义归并与一句话说明提示词
└── tests/
    ├── samples/
    │   ├── _build_samples.py         脱敏样例生成脚本（GB18030 + 脏行形态）
    │   └── batch_20260315/           样例批次（结算清单 + 旧版清单 + 按日明细）
    ├── gold/                         金标准 88 例用例
    ├── bench/                        基线对照与基准用例
    └── test_*.py                     全量回归测试（419 项）
```

---

## 常见问题

**问：为什么不直接按「收费天数 > 住院天数」判违规？**
答：那样会把「转科当日两个科室各计一天」「出院日是否计入」「跨零点入出院」都误判成多收费。系统先按本院口径把住院切成科室归属段并逐段折算可计天数，再做区间包含比较；合法豁免单独记录，不参与违规判定。

**问：口径缺失时为什么宁可显示「判不了」也不给个默认天数？**
答：默认值会造出看似确定、其实无依据的结论，审核岗无法分辨哪笔是按口径判的、哪笔是猜的。系统所有拒判原因分类稳定输出（口径未配置 / 缺少科室归属字段 / 实体绑定歧义 / 来源部分缺失），补口径或补列后重跑即可。

**问：医保办点确认前，系统会不会已经写回 HIS？**
答：不会。写回出口只有一个，且只有人工确认（卡片按钮、群回复指令、CLI `confirm` 三条入口共用同一状态机）才会触发出站；批次运行摘要的 `writeback_count` 在运行期恒为 0，重复确认只返回首次回执号。

**问：群里有人发「确认 1」会不会被误执行？**
答：回复指令先过工号白名单（`CF_REPLY_WHITELIST`），未配置白名单时一律 fail-closed 拒绝；一条消息命中多个不同指令判为歧义、不执行；缺笔号或越界会回复可选笔号列表。

**问：卡片上的住院号为什么是 `S2***01`？**
答：卡片与日志对住院号做脱敏输出，避免在 IM 会话与日志中扩散患者可识别信息；状态库与结论文件里保留原始业务键用于对账与写回。

**问：改了口径以后，旧批次的结论还能复核吗？**
答：能。每条结论都带 `catalog_version`，目录历史版本可追溯；用 `replay` 以同一批投递目录与同一目录版本复跑，即可逐字段比对证明结论可复现。

---

## License

MIT

---

## 关注我们

欢迎扫码关注公众号，获取项目更新与交流加群：

![关注我们](qrcode.jpg)