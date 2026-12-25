# UI 技术选型（六项决策 · IM 卡片即界面）

> 研究期结论落盘（`research.md` §2.11），实现期按此执行。基线：`uis/UI_BASELINE.md`
> 的「令牌先行 / 一屏一个主角 / 七态齐备」。
>
> **视觉北极星**：像医院收费处的纸质交班本那样「一行一账、差额一眼可见」；
> 落到 IM 上就是**一屏一个主角** —— 卡片的主角永远是那笔差值（差几天），
> 不是目录，也不是流程说明。

## 六项决策

| # | 决策 | 结论 |
|---|---|---|
| 1 | **渲染栈** | **IM 卡片模板**：飞书 Card JSON 2.0（主通道）+ 企业微信自建应用 `template_card`（兼容）+ 群机器人 webhook（单向推送）。**不建独立前端**（不选 FastAPI + 前端 / PySide6 / Electron / Tauri / Compose / 纯 CLI）。唯一的本地页面是 `fee_audit/preview.py` 生成的**卡片预览页**（`docs/preview-cards.html`），它只是开发与截图验收工具，不是交付形态。 |
| 2 | **组件与样式方案** | **原生元素 + 自建令牌层**：唯一真源 `design-system/tokens.css`，`design-system/sync_tokens.py` 单向生成 `design-system/tokens.json`；卡片模板（`fee_audit/card/templates.py`）从模型渲染，色值只写令牌名（HTML 侧 `var(--令牌名)`，JSON 侧用 header 模板枚举）；**不引** Bootstrap / Element Plus / Ant Design 等重型 UI 框架。令牌读取入口是 `fee_audit/card/tokens.py`。 |
| 3 | **图标与字体** | 图标用 **Phosphor** 内联 SVG（`fee_audit/card/icons.py`，`currentColor` + `<path>`，尺寸取自令牌），**emoji 不得作图标**。中文字体栈走系统字体（`PingFang SC` / `HarmonyOS Sans` / `Source Han Sans` / `Microsoft YaHei`，不联网加载）。数字列一律右对齐 + `tabular-nums` 等宽数字（`.fee-num`），编号走 `.fee-ident`。 |
| 4 | **动效** | IM 卡片本体**无自定义动效**（平台不提供、也不伪造）。仅在本地预览页用令牌里的四档时长：按钮按下 **120ms**（位移 1px）、面板进出 **240ms**、路由切换 **320ms**、hover 反馈 **180ms**；`@media (prefers-reduced-motion: reduce)` 下时长归零、旋转与位移取消、状态仍靠图标与文字可辨。 |
| 5 | **数据可视化** | 卡片内**不引图表库**。差异用纯 CSS 横向条（`.fee-diff`，宽度按 计费 / 可计 + 合法豁免 归一，**差值同时用文字写出**，不靠颜色单独表达）；明细用 `Markdown` 行（IM）/ `<table>`（预览），列 = 住院号 / 项目 / 收费天数 / 可计天数 / 差额 / 依据行；依据行锚点可点回源表位置（`fee_audit/card/anchors.py`）；表头粘性；超过 200 行自动分页（`DETAIL_PAGE_SIZE = 200`），卡片单屏仍最多 8 行 + 「查看全部」出口。空态文案「本批没有按日计费项目，不需要核查」并给下一步动作；错态三类（来源不完整 / 口径未配置 / 写回失败）各给可执行提示；加载态「正在核查第 N/M 笔」不显示按钮。 |
| 6 | **视觉验收方式** | 截图工具 = 本机 **headless Chrome / Edge**（`fee_audit.preview --all-shots`，优先 chrome-headless-shell / Chrome / Edge）。三档预览宽度 **1440 / 1024 / 768** 检查布局不塌；卡片宽度令牌保留 **340（企微移动）/ 400（飞书移动）/ 600（桌面）** 三档与 max-rows=8。必备状态至少：空 / 错（三类）/ 加载 / 满数据 / 拒判 / 已确认（已写回 + 回执号）/ 已退回；每态各一张真实渲染图落 `docs/screenshots/state-<name>.png`，整页三档落 `preview-1440.png` / `preview-1024.png` / `preview-768.png`。真实 IM 侧由人工在真机截图，与本地预览不混用。 |

## 状态与文案的唯一来源

* 七态文案与令牌名：`fee_audit/card/states.py` 的 `STATES` / `SEVEN_STATE_ORDER`
* 判定色调（违规 / 临界 / 合规 / 待确认 / 判不了 / 失败）：`TONES`
* 拒判原因四类（口径未配置 / 缺科室归属 / 实体绑定歧义 / 来源部分缺失）：`UNDETERMINED_REASONS`
* 错误态三类（来源不完整 / 口径未配置 / 写回失败）：`ERROR_KINDS`
* 组件九个：`fee_audit/card/templates.py` 的 `COMPONENT_NAMES`，样式在 `fee_audit/card/card.css`

## 关键交互约定

* **一屏一个主角**：一张卡片只围绕一笔结论——结论条（最大字号）说差值，差异条画比例，明细表列这一笔的依据行，末行固定口径版本脚注；主按钮只有一个（确认写回），退回是次级按钮。
* **拒判不冒充合规**：「判不了」是独立色调（info）与独立文案，主按钮禁用；`判不了 —— <原因分类>` 映射不上分类直接报错，不静默兜底。
* **确认反馈**：确认后卡片原地更新为「已确认并写回 + 回执号」，不保留确认按钮；重复点不再二次写回（同一幂等键只生成一张单）；退回后卡片原地更新为「已退回，不写回 HIS」并说明下一步。
* **预览页本地演示**：`docs/preview-cards.html` 的「确认反馈（本地演示）」用静态视图切换演示上述反馈（`data-demo-view` / `data-demo-feedback`），不触网、不落库。

## 文件索引

| 文件 | 作用 |
|---|---|
| `design-system/tokens.css` / `tokens.json` | 设计令牌唯一真源与生成物 |
| `fee_audit/card/tokens.py` | Python 侧令牌读取（`token()` / `px()`） |
| `fee_audit/card/states.py` | 七态 / 色调 / 拒判原因 / 错误态文案 |
| `fee_audit/card/icons.py` | Phosphor 内联 SVG 图标 |
| `fee_audit/card/anchors.py` | 依据行锚点 → 可点击源表深链 |
| `fee_audit/card/templates.py` | 九组件 + 骨架样例 + 整卡 HTML / 飞书 / 企微渲染 |
| `fee_audit/card/assembly.py` | 真实结论（conclusion.json / 状态库行）→ 卡片装配 |
| `fee_audit/card/card.css` | 卡片与预览页样式（全部走令牌变量） |
| `fee_audit/preview.py` | 本地预览页生成、三档宽度与逐态截图 |
| `docs/screenshots/` | 真实渲染截图（每态 + 三档宽度） |
