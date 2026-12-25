# 设计规范 · 住院按日计费核查系统

> 交付形态是 **IM 卡片**（飞书 Card JSON 2.0 / 企业微信 `template_card`），
> 本文件规定的是「一张卡片长什么样、每层信息占多少位置、什么颜色、什么动效」。
> 硬约束：`uis/UI_BASELINE.md`（令牌先行 / 一屏一个主角 / 七态齐备）。
> 冲突时以 `uis/UI_BASELINE.md` 为准。

---

## 0. 令牌从哪来

| 文件 | 角色 | 谁维护 |
|------|------|--------|
| `design-system/tokens.css` | **唯一真源**。91 个自定义属性，人工维护 | 设计 / 前端 |
| `design-system/tokens.json` | 机器可读副本，Python 侧读取 | **自动生成**，不得手改 |
| `design-system/sync_tokens.py` | 单向同步器（css → json），带 `--check` 漂移校验 | — |
| `fee_audit/card/tokens.py` | Python 侧取令牌（按令牌名取，不写死色值） | — |
| `fee_audit/card/icons.py` | Phosphor inline SVG 几何，颜色走 `currentColor` | — |

```bash
python3 design-system/sync_tokens.py           # 改了 tokens.css 后重新生成 json
python3 design-system/sync_tokens.py --check   # 校验是否漂移（测试会跑）
python3 ../cf_ui_ref.py --audit .              # UI 体检，error 必须为 0
```

**规则**：业务代码里只允许出现**令牌名**（如 `color.danger`），不允许出现
十六进制色值、裸字号、裸间距。全仓裸色值数量上限由审计脚本把守。

---

## 1. 视觉北极星

> **像医院收费处的纸质交班本那样「一行一账、差额写在行尾」；
> 落到 IM 上就是一屏一个主角 —— 卡片的主角永远是那笔差值（差几天），不是目录、不是流程说明。**

参照：`like 医院纸质交班本的结构`（行式账目 + 行尾差额）+
`cf_ui_ref.py --brief` 给出的 Healthcare App 配色调性 + Medical Clean 字体调性。

**推论（写进每次评审）**：

1. 结论条在卡片顶部，字号最大、对比最强；
2. 明细表是**账页**，不是数据看板 —— 行式、右对齐数字、行尾写差额；
3. 口径版本是**页脚脚注**，不是徽章 —— 它回答「当时按哪套口径判的」；
4. 任何时候只有**一个**主按钮（确认），其余降级为次级文字按钮。

---

## 2. 信息层级（一张卡片从上到下）

| 层 | 组件 | 字号令牌 | 字重 | 语义色 | 留白（上下） |
|----|------|----------|------|--------|--------------|
| L1 | **结论条（主角）** | `--text-2xl` 24px | 600 | danger / success | 0 |
| L2 | 结论条副标（笔数、合计差天数） | `--text-xl` 20px | 500 | text | --space-1 |
| L3 | 区块标题（明细 / 依据） | `--text-lg` 16px | 600 | text | --space-4 |
| L4 | 表格正文 / 明细单元格 | `--text-sm` 13px | 400 | text | 0 |
| L5 | 表头 / 徽标 | `--text-xs` 12px | 500 | text-secondary | 0 |
| L6 | 口径版本脚注 / 依据行号 | `--text-2xs` 11px | 400 | text-secondary | --space-1 |

**一屏一个主角**：L1 是唯一的视觉重心。同一张卡里出现第二个同权重区块
（第二个大字、第二个主按钮）即视为未设计。

**数值列规则**：计费天数 / 可计天数 / 差额 三列一律
`font-variant-numeric: tabular-nums` + 右对齐（`.fee-num`）；
住院号等标识符列用等宽字体且**不**用 tabular（避免等宽掩盖位数差异）。

---

## 3. 字号阶梯（8 档，来自 `uis/UI_BASELINE.md`）

| 令牌 | 值 | 用途 | 本卡片用在哪 |
|------|-----|------|--------------|
| `--text-2xs` | 0.6875rem / 11px | 辅助标记、单位、轴标签 | 口径版本脚注、依据行号 |
| `--text-xs` | 0.75rem / 12px | 表头、标签 | 明细表表头、状态徽标 |
| `--text-sm` | 0.8125rem / 13px | 表格正文 | 明细表单元格 |
| `--text-base` | 0.875rem / 14px | 正文、表单、按钮 | 按钮文案、空错态正文 |
| `--text-lg` | 1rem / 16px | 区块标题 | 「按日计费明细」标题 |
| `--text-xl` | 1.25rem / 20px | 强调正文 | 结论条副标 |
| `--text-2xl` | 1.5rem / 24px | 结论条主角 | 「差 3 天」 |
| `--text-3xl` | 1.625rem / 26px | 页面主标题 | 预览页标题 |
| `--text-4xl` | 2rem / 32px | 概览数字 | 预览页概览（不用于卡片内） |

行高：标题 1.25 / 正文 1.5 / 表格 1.35 / 数字卡 1.1。
字重只用 400 / 500 / 600（700 以上中文会糊）。

> Web 端字号一律 **rem**（`PX_FONT_SIZE` 审计项）；本文件里的 px 只是给人读的对照值。

---

## 4. 间距与栅格

4px 基数、8px 主格。卡片左右内边距 `--space-4`（16px），区块之间 `--space-4`，
主结论条与明细表之间 `--space-4`，明细表行内 `--space-2`（8px）。

| 令牌 | 值 | 卡片里的位置 |
|------|-----|--------------|
| `--space-1` | 0.25rem / 4px | 图标与文字之间 |
| `--space-2` | 0.5rem / 8px | 单元格内左右、按钮之间 |
| `--space-3` | 0.75rem / 12px | 徽标内边距 |
| `--space-4` | 1rem / 16px | 卡片内边距、区块间距 |
| `--space-5` | 1.25rem / 20px | 宽松区块（空态 / 错态） |
| `--space-6` | 1.5rem / 24px | 大区块之间 |
| `--space-8` | 2rem / 32px | 预览页区块之间 |
| `--space-10` | 2.5rem / 40px | 预览页顶部留白 |

表格行高三档 + 表头：`--row-height-compact` 32px / `--row-height` 36px /
`--row-height-relaxed` 44px（可点击行）/ `--header-height` 40px。

卡片宽度三档（预览页并排对照，验证不塌）：
`--card-width-wecom-mobile` 340px / `--card-width-feishu-mobile` 400px /
`--card-width-desktop` 600px。满 `--card-max-rows`（8）行即截断，
末尾给「查看全部（导出 CSV）」。

---

## 5. 语义色对照表（状态 → 颜色 → 图标 → 文案）

颜色**不得单独承载含义**：每个状态同时给图标与文字（WCAG 1.4.1，色盲用户看不出红绿差别）。

| 状态 | 语义色 | 令牌 | 图标（`ICON_ROLE`） | 卡片文案方向 |
|------|--------|------|---------------------|--------------|
| 违规（多计） | danger | `--color-danger` `#B42318` | `alert`（三角） | 「计费 12 天 / 可计 9 天 / 差 3 天」 |
| 临界（差 1 天） | warning | `--color-warning` `#B54708` | `warning` | 「差 1 天 · 临界，请复核」 |
| 合规 | success | `--color-success` `#067647` | `confirm` | 「本院口径内，未发现多计」 |
| 待确认 | primary | `--color-primary` `#0E7490` | `pending`（时钟） | 「等待医保办确认」 |
| **不可判定（判不了）** | info | `--color-info` `#175CD3` | `notice` | **「判不了：口径未配置…」——禁止显示成合规** |
| 失败 / 来源不完整 | danger | `--color-danger` | `alert` | 「取数失败：…本批暂不出结论」 |

每个语义色配三档：底色 `--color-*-subtle` / 描边 `--color-*-border` /
前景 `--color-*-text`（文字落在淡底上时用深一档的前景色，保证 4.5:1）。

### 中性层

| 角色 | 令牌 | 值 |
|------|------|-----|
| 卡片底 | `--color-surface` | `#FFFFFF` |
| 页面 / 聊天流底 | `--color-bg` | `#F7F8F8` |
| 次级区块底（表头） | `--color-surface-subtle` | `#F2F5F6` |
| 分隔线（1px） | `--color-border` | `#E3E7EA` |
| 主文字 | `--color-text` | `#1A1F24` |
| 次要文字 | `--color-text-secondary` | `#5B6670` |
| 占位 / 禁用 | `--color-text-placeholder` | `#98A2AC` |

**对比度抽检**：正文 `#1A1F24` on `#FFFFFF` ≈ 15.8:1 ✓；次要文字
`#5B6670` on `#FFFFFF` ≈ 6.4:1 ✓；主按钮 `#FFFFFF` on `#0E7490` ≈ 5.4:1 ✓；
焦点环 `#0E7490` on `#F7F8F8` ≈ 5.0:1 ✓（要求 ≥3:1）。

### 主色

`--color-primary` `#0E7490`（深青，饱和度约 54% < 60% 基线要求），
仅用于：主按钮底、选中态、关键数字、待确认徽标。**不给主色配大面积背景。**
悬停 `--color-primary-hover`、按下 `--color-primary-active`、淡底 `--color-primary-subtle`。

---

## 6. 差异条（卡片里唯一的图形化表达）

纯横向条，条高 6px、圆角 3px。轨道按 `max(收费天数, 可计天数)` 归一：

* 可计的那一段填 `--color-bar-fill`；
* 多计的那一段填 `--color-bar-overflow` —— **超出的部分要看得见**。

> **为什么不用 `billed_days / billable_days` 当条宽**（任务 3 实现时改的）：
> 收费 12 天 / 可计 9 天时条宽是 133%，超出轨道的 33% 正好被裁掉，
> 条子反而看不出问题。按 max 归一后是 75% 主色 + 25% 溢出色，问题一眼可见。

轨道 `--color-bar-track`；数值同时以文字给出（「差 3 天」），**不靠颜色单独表达**。

---

## 7. 动效：只三处

| 处 | 时长 | 缓动 | 说明 |
|----|------|------|------|
| 按钮按下 | `--duration-1` 120ms | `--ease-in-out` | 位移 `--motion-press-offset`（1px）+ 阴影收紧 |
| 面板 / 抽屉进出 | `--duration-3` 240ms | `--ease-enter` / `--ease-exit` | 位移 ≤ `--motion-enter-offset`（12px）+ 透明度 |
| 路由 / 视图切换 | `--duration-4` 320ms | `--ease-enter` | 预览页专用 |

悬停与展开用 `--duration-2` 180ms（不算独立的一处）。

> **IM 卡片本体不做自定义动效**：平台不提供、也不应伪造。
> 卡片状态变化（待确认 → 已确认 → 已退回）一律用**原地更新**表达，
> 徽标色与文案同步变。上面三处只发生在本地卡片预览页。

### 降级：`prefers-reduced-motion`

```css
@media (prefers-reduced-motion: reduce) {
  *, *::before, *::after {
    transition-duration: 0.01ms !important;
    animation-duration: 0.01ms !important;
    animation-iteration-count: 1 !important;
    scroll-behavior: auto !important;
  }
}
```

位移与过渡全部取消，**只保留状态色变化** —— 状态仍然可辨，因为状态同时有图标与文字。

---

## 8. 七态与文案方向

| 态 | 卡片上看到什么 | 备注 |
|----|----------------|------|
| 默认 | 结论条 + 明细表 + 按钮组 | 待确认态用 `pending` 时钟徽标 |
| 悬停 | 按钮底色变浅一档（180ms） | 卡片本身不悬停 |
| 按下 | 按钮下移 1px、阴影收紧（120ms） | 预览页可观察 |
| 焦点可见 | 2px 实心焦点环 + 2px 偏移 | 禁止 `outline: none` 了事 |
| 禁用 | 次要文字按钮灰化 | 拒判笔的「确认」按钮**永远禁用** |
| 加载 | 「正在核查第 18/46 笔 · 已用 12s」+ 细进度条 | 不显示按钮 |
| 空 | 「本批没有按日计费项目，不需要核查。」+ 下一步动作 | 空态必须给下一步动作 |
| 错 | 「取数失败：视图 `v_inpatient_daily_fee` 字段不匹配（缺 `fee_date`），本批暂不出结论。已通知信息科。」 | 说清发生了什么 + 下一步该谁做什么 |

> 拒判（不可判定）**不是**错误态，也不是空态 —— 它是**一等结论**，
> 用 info 色调 + `notice` 图标，文案必须出现「判不了」三字与原因分类。

---

## 9. 图标方案（定稿）

- 库：**Phosphor Icons**（MIT），取 regular / fill 两态；
- 落地：`fee_audit/card/icons.py`，只放 `<path d>` 几何与令牌引用；
- 颜色：`fill="currentColor"`，由外层元素的 `color` 给色 → 同一枚图标可复用于四种语义色；
- 尺寸：`--icon-size-sm` 14 / `md` 16 / `lg` 20，跟字号走；
- **emoji 不得作图标**（❶❷⚠️ 一律不用），审计脚本按正则扫描；
- 语义映射：`confirm→check-circle`、`reject→x-circle`、`pending→clock`、
  `basis→file-text`、`notice→info`、`alert→warning`、`expand→caret-right`、
  `retry→arrows-clockwise`。

---

## 10. 对生成器初稿的改写（逐条有理由）

初稿来自 `python3 ../cf_ui_ref.py --design-system -p "住院按日计费核查系统" --query "audit card" --stack web --out .`
（落 `design-system/default/`），**不是最终值**。改写如下：

| 项 | 生成器初稿 | 本项目取值 | 理由 |
|----|------------|------------|------|
| 背景 | `#0F172A` 深底 + `#192134` 卡底 | `#F7F8F8` / `#FFFFFF` | IM 卡片浮在浅色聊天流上，深底卡片是「设计稿感」的主要来源 |
| 主色 | `#15803D` 绿 | `#0E7490` 深青 | 绿与 success 撞色，状态语义会被主色吃掉；深青也更贴医院机构色 |
| 前景 | `#FFFFFF` | `#1A1F24` | 浅底上不用纯白做正文（基线明令） |
| 字体 | Outfit / Work Sans（英文字体，需联网加载） | 中文系统栈 `-apple-system → PingFang SC → … → Microsoft YaHei` | 院内网出不去，不能联网加载字体；且英文 UI 字体给中文科员看不专业 |
| 语义色 | 仅 destructive | 补齐 danger / warning / success / info 四色 + 各自淡底/描边/前景 | 本产品四态（违规 / 临界 / 合规 / 判不了）直接映射语义色，缺一不可 |
| 字号 | 未给 | 8 档阶梯（11/12/13/14/16/20/24/26/32），rem 写法 | 基线要求；界面基数 14 而不是 16 |
| 间距 | 4/8/16/24/32/48/64 | 4/8/12/16/20/24/32/40（8 组） | 基线 4px 基数、8px 主格，补 12 与 20 |
| 圆角 / 阴影 / 动效 / 焦点环 | 生成器未给 | 4/6/10 三档圆角 + 三级阴影 + 四档时长 + 焦点环 | 基线点名必须补齐 |
| 卡片宽度 | 未给 | 340 / 400 / 600 三档 + 满 8 行截断 | 对齐三端 IM 客户端实际宽度 |

> `design-system/default/` 保留生成器原稿以便对照；**运行时只认
> `design-system/tokens.css` 与 `design-system/tokens.json`**。

---

## 11. 卡片骨架（任务 3 交付）

九个组件落在 `fee_audit/card/templates.py`，七态文案与令牌取值落在
`fee_audit/card/states.py`，样式落在 `fee_audit/card/card.css`
（全部 `var(--令牌名)`，不写死色值 / 字号 / 间距）。

| 组件 | class | 主角 / 次级 |
|------|-------|-----------|
| 结论条 | `.fee-conclusion` | **主角**：字号最大、对比最强、有淡底与左侧色条 |
| 差异条 | `.fee-diff` | 次级：唯一图形化表达，数值同时用文字给出 |
| 明细表 | `.fee-table` | 次级：账页，行尾写差额，数值右对齐 + `tabular-nums` |
| 拒判态 | `.fee-undetermined` | 次级：info 色调，文案含「判不了」+ 原因分类 |
| 口径版本脚注 | `.fee-footnote` | 页脚级：回答「当时按哪套口径判的」 |
| 操作按钮组 | `.fee-actions` | **次级**：唯一主按钮（确认），其余降级为次级按钮 |
| 空态 | `.fee-empty` | 独立态：必须给下一步动作 |
| 错态 | `.fee-error` | 独立态：说清发生了什么 + 下一步该谁做什么 |
| 加载态 | `.fee-loading` | 独立态：不显示按钮 |

**骨架阶段不接业务数据**：组件只渲染「视图模型」，判定在 `fee_audit.engine`，
真实数据由任务 43 装配。预览页（`fee_audit/preview.py` → `docs/preview-cards.html`）
是开发与截图验收工具，**不是交付形态**；交付形态是 IM 卡片 JSON
（飞书 Card JSON 2.0 / 企业微信 `template_card`，两套外壳共用同一份内容模型）。

### 依据行锚点在卡片上的显示

完整锚点格式是 `view:<视图>#<行号>`（spec.md §2.1）。表里显示「视图名#行号」，
省略来源种类前缀，完整锚点放在 `title` 里 —— 逐字换行会把「一行一账」的行
撑成五行。窄卡片下表格在 `.fee-table__scroll` 内横向滚动，不撑破卡片。

---

## 12. 验收

```bash
python3 design-system/sync_tokens.py --check       # 令牌无漂移
python3 -m pytest tests/test_design_tokens.py -q    # 令牌 / 图标契约
python3 -m pytest tests/test_card_skeleton.py -q    # 九组件 / 七态 / 一屏一个主角 / 无业务逻辑
python3 -m fee_audit.preview --screenshot           # 生成预览页并截图
python3 ../cf_ui_ref.py --audit .                   # 裸色值 / emoji / 焦点态 / 降级 / 截图证据
```

机检口径见 `uis/UI_BASELINE.md` 第九节。**error 必须清零**才算 UI 完成；
`NO_VISUAL_EVIDENCE` 要求 `docs/screenshots/` 至少 2 张真实渲染图
（本项目现有 3 张：令牌样张、图标样张、卡片骨架）。
