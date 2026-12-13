# 对话轮次快速跳转方案（参考 DSH）

> 目标：给对话界面加「按轮跳转」——长会话不必一路滚。
> 参考：DSH 的会话头 turn outline + Chat/Trajectory 同源投影（见 `docs/gap-analysis-deepseek-harness-v2.md` §4.4 表 #4、§4.5）。
> 版本：v1（2026-12-13）。状态：P0 + P1 已实现（顶栏计数器/上下轮/列表、桌面右缘轨道、手机底部抽屉、键盘、跳转暂停跟随、回到最新、阅读位置持久化）。P2（turn 索引端点、按轮取消息、与轨迹双向联动）未做，见 §6。

## 1. 现状盘点（已核对代码）

| 事实 | 位置 | 对方案的影响 |
|---|---|---|
| 对话是单个滚动容器 `[data-chat-scroll]`，`max-w-3xl`，无锚点、无虚拟化 | `web/src/features/chat/MessageList.tsx:160` | 跳转只能用 DOM 锚点 + `scrollIntoView` |
| 已按 `turn_id` 变化插「第 N 轮 · 时间」分隔线 | `MessageList.tsx:179-190` | 分组逻辑已有，只需要把它变成可寻址的索引 |
| 轮次编号靠 `turnNumber()` 每次 O(n) 扫全表 | `MessageList.tsx:56` | 应改成一次 `useMemo` 建索引（`Map<turnId, index>`） |
| 底部跟随：`stickRef`，流式增量时无条件 `scrollToBottom()` | `MessageList.tsx:108-128` | **跳转后必须暂停跟随**，否则一有增量就被拽回底部 |
| 进会话/刷新一律落到最新 | `MessageList.tsx:113-116` | 需要「恢复上次阅读位置」，否则跳转结果不持久 |
| 消息只取一页：`limit: 200`，无翻页 | `web/src/features/chat/ChatPage.tsx:109` | **硬阻塞**：超过 200 条消息的会话，早期轮次根本不在 DOM 里 |
| `messages.turn_id` 与 `session_events.turn_id` 是同一个 `generation_id` | `plugins/api_v1/portico_api_v1.py:2230,2261,2339` | 「同源」这一层已经存在（迁移 004），差的只是投影 |
| 事件流有 `turn.start/step.*/tool.*/turn.end`，可全量翻页 | `web/src/features/chat/trajectoryEvents.ts`、`TrajectoryView.tsx` | 轮次的耗时/轮数/token 只能从事件流拿 |
| store 里已有 `turn_ids()`，但没有任何路由用它 | `portico_api_v1_store.py:606` | 后端只需补聚合读模型 + 一个端点 |
| 有 `usage_by_turn()`（按 `messages.turn_id` 聚合，带 steps） | `portico_api_v1_store.py:481` | 索引里的 token/费用/步数可直接复用 |
| 顶栏只有 对话/轨迹/用量 三个 tab，无轮次入口 | `web/src/features/chat/TopBar.tsx:21` | 入口要新加，且手机上不能挤进第二行 |
| 全仓无 `IntersectionObserver`、无虚拟化 | `web/src` | 不引虚拟化库，只用 `content-visibility` 可选优化 |

**结论**：DSH 的 turn 导航依赖「Chat 与 Trajectory 从同一事件窗口投影」。Portico 的 `turn_id` 已经同源，但**轮的元数据（耗时/token/step/状态）散在两张表**：`messages` 有内容和用量，`session_events` 有耗时与步数。所以要做的不是「重造事件源」，而是**加一个 turn 索引读模型**。这一点必须在方案里说清楚，别承诺做不到的「完全同源」。

## 2. 交互方案

### 2.1 桌面临右缘轮次轨（turn rail）

```
                                   ┌ 第 7 轮 ┐
  …对话…                        ▍  │ 12:41    │   ← hover/focus 展开浮层
                                ▍  │ 重构 turn 事件的分页 | 12:41 │
                                ▌  │ 3 步 · 8.2s · $0.004         │
                                ▍  └──────────┘
```

- 位置：对话视图右侧内缘，宽 12px 的视觉轨道（点击热区 44px 高 × 20px 宽），`sticky` 贴视口中线。
- 每个 turn 一个刻度：常规 1px 线，当前视口内的轮为强调色实心块（`--ade-accent`），失败轮用 `--ade-warn` 点缀，**同屏只有一个 accent**。
- hover / 键盘 focus：右侧浮出 220px 卡片（`--ade-surface`、`radius-card`、`shadow-pop`），显示 `第 N 轮`、用户首句（截断 24 字）、时间、`N 步 · 时长 · 费用`。
- 点击 / Enter：滚到该轮首条消息。
- 超过 ~40 轮时轨道内自动均分（不做滚动轨），浮层显示真实序号。

### 2.2 顶栏轮次计数器（桌面 + 手机共用）

- `TopBar` 右侧、tab 左边：`第 7 / 24 轮 ⌄`（`text-13`、`tnum`）。
- 点击展开 popover 列表（复用 `ModelMenu` 的定位/键盘范式：↑↓ 选择、Enter 跳、Esc 关）：
  - 行高 44px；左 `第 N 轮`，中用户首句，右时间；
  - 默认把当前轮滚进可视区；超过 8 轮出现搜索框（`text-16` 在手机上防缩放）；
  - 顶部固定一行「跳到最新」。
- 左右两个 44×44 按钮：上一轮 / 下一轮（仅在非首/末轮可用，`disabled` 而不是隐藏，避免布局跳动）。实测口径：< 1024px 时两个按钮**隐藏**（宽度不够，轮次列表/抽屉承担同一能力），≥ 1024px 显示并按首/末轮置 `disabled`；E2E 按这个口径断言。

### 2.3 键盘

| 键 | 行为 | 作用域 |
|---|---|---|
| `Alt+↑` / `Alt+↓` | 上一轮 / 下一轮 | 输入框未聚焦时；聚焦时交给输入框 |
| `g` `g` | 滚到顶（第 1 轮） | 同上 |
| `G`（Shift+g） | 滚到最新 | 同上 |
| `Esc` | 收起轮次浮层 / 抽屉 | 全局 |

键盘绑定写在 `useTurnNav()` 里，节点上标 `aria-keyshortcuts="Alt+ArrowUp Alt+ArrowDown"`；触发跳转后 `aria-live="polite"` 播报「已跳到第 7 轮」。

### 2.4 手机（<768px）

- 不显示右缘轨道（横向空间不够，且触屏容易误触）。
- 顶栏第二行右侧加一个 `第 7/24 轮 ⌄` 胶囊（与分支 chip、三 tab 同一行，`shrink-0`，不换行）。
- 点击出**底部抽屉**：`role="dialog" aria-modal="true"`、行高 44px、`padding-bottom: env(safe-area-inset-bottom)`、点遮罩关、焦点陷阱 + 关闭后焦点回到胶囊。
- 抽屉打开时禁用列表的滚动惯性传递（`overscroll-behavior: contain`）。

### 2.5 与轨迹视图双向联动（DSH 的关键价值）

- `uiStore` 加 `focusTurnId: string | null`。
- 对话里跳到第 7 轮 → 切到「轨迹」时自动滚到 Turn 7 并高亮；
- 轨迹里点某轮标题 → 「回对话看这一轮」→ 切回 chat 并滚到该轮锚点。
- 这是 DSH「同一轮在 Chat / Trajectory 里是同一份东西」的最小可用版本。

## 3. 数据与接口

### 3.1 阶段一：纯前端（P0，不动后端）

`web/src/features/chat/turnIndex.ts`：

```ts
export interface TurnEntry {
  turnId: string
  index: number            // 1 起
  anchorMessageId: string  // 该轮第一条可见消息
  firstUserText: string    // 摘要，截断 40 字
  createdAt: string
  status: string           // completed / failed / streaming
}

export function buildTurnIndex(messages: Message[], stream?: StreamState): TurnEntry[]
```

- 一次遍历 `messages`（已按 seq 升序），`turn_id` 首次出现即建条目；`stream.generationId` 且不在索引里时补一条「进行中」条目。
- 顺手修掉 `MessageList` 里 O(n²) 的 `turnNumber()`：分隔线改用 `indexMap.get(turnId)`。
- 纯函数，vitest 直接覆盖（含 `turn_id` 为 null 的旧数据 → 归到「第 0 轮」不显示）。

**阶段一的上限**：只有已加载的 200 条消息（约 25–40 轮），且没有耗时/token/step。

### 3.2 阶段二：后端 turn 索引端点（P2）

```
GET /api/v1/sessions/{session_id}/turns?limit=50&cursor=...
→ { items: [TurnOut...], next_cursor: "..." }

TurnOut = {
  turn_id, index, created_at, status,
  duration_ms, rounds, steps,
  input_tokens, output_tokens, cost_usd,
  anchor_message_id, first_user_text
}
```

实现路径（全部现有能力拼装，无新表、无迁移）：

1. `SessionStore.turn_outline(session_id)`：一条 SQL 从 `session_events` 按 `turn_id` 取 `MIN(created_at)`、`turn.end` 的 `payload.status/duration_ms/rounds`、`type='step.end'` 的 count；
2. 与 `messages` left join 取 `anchor_message_id = MIN(seq)` 与该轮用户消息首句；
3. 与 `usage_by_turn()` 的聚合结果合并 token/费用；
4. 按出现顺序 `index` 编号（和前端 `buildTurnIndex` 同一套规则，测试里对齐）。

必要性：这正是**修掉「只取 200 条消息」这个真 bug** 的路径。索引端点本身很轻（一屏只需 40 行摘要），可以一次拉全量轮次；内容仍按需取。

配套：`GET /sessions/{id}/turns/{turn_id}/messages`（复用现有游标分页语义），供「跳到早期轮次」时只拉那一轮。

### 3.3 什么不做

不做 DSH 那种「把 `messages` 降级成事件流的物化视图」的重构。理由写在 `docs/gap-analysis-deepseek-harness-v2.md` §4.5：那需要连客户端运行时一起复刻，收益与成本不匹配。本方案只加一个**只读聚合投影**，`messages` / `session_events` 的写入路径一条不改。

## 4. 滚动与锚点（最容易翻车的地方）

1. **锚点**：`MessageList` 里每轮首条消息外层加 `id={'turn-' + turnId}`、`data-turn-id`、`scroll-mt-3`；容器上加 `scroll-padding-top`。
2. **跳转**：`el.scrollIntoView({ block: 'start', behavior: reduced ? 'auto' : 'smooth' })`。
3. **暂停跟随**：`MessageList` 暴露 `jumpToTurn(turnId)`；跳转瞬间设 `stickRef.current = false` 并置 `suppressFollow` 标记，直到用户手动滚回底部 80px 内才恢复 `stickRef`。**不改这一条，流式进行中跳转必然被拉回底部。**
4. **回到最新**：`suppressFollow` 为真时，容器右下角浮出「回到最新」按钮（44×44、`aria-label="回到最新"`、`--ade-surface` + `shadow-pop` + `radius-pill`），点击恢复跟随并滚到底。
5. **位置持久化**：单独一个 `scrollAnchorStore`（`ade.reading`，persist 里只存 turnId + offset，不存像素）。刷新/切会话：有锚点回到锚点，无锚点回最新（保持现行为）。**没有塞进 `uiStore`**：那样会和上游对 `uiStore.ts` 的改动天天冲突，独立 store 让这个文件可以逐字保持上游版本。
6. **首屏抖动**：Markdown 里的图片/表格加载会改变高度，`scrollIntoView` 后可能偏。用一个 `ResizeObserver` 观察目标轮容器，首次尺寸变化时再校正一次位置（`requestAnimationFrame` 内，仅校正一次）。
7. **虚拟化**：不做。`MessageList` 目前全量渲染，200 条消息的 DOM 规模可控；虚拟化会破坏 `scrollIntoView` 与高度估算，收益小于风险。可选优化：非当前轮的 `<div>` 加 `content-visibility: auto; contain-intrinsic-size: 400px`（Firefox 不支持则自然降级）。

## 5. 遵守 ade-ui 规范（硬约束）

- 色：只用 `--ade-accent`（dark 下 `#7aaaFF`）与 `--ade-line` / `--ade-ink-*` / `--ade-surface*`；失败轮才用 `--ade-warn`，且只出现在文字/小点上。
- 字号只取 13 / 14 / 15 / 17；序号与时间加 `tnum`。
- 圆角：浮层 `--radius-card`(12)、按钮与胶囊 999。
- hover 效果只在 `@media (hover: hover)` 内；触屏不做 hover 依赖。
- 触摸目标 ≥44×44（轨道刻度视觉细，但点击区按 44 高做）。
- `focus-visible` 统一 2px `--ade-accent` 轮廓（样式层已有全局规则，别覆盖）。
- 动效 ≤200ms、只动 transform/opacity，且 `prefers-reduced-motion` 下 `behavior: 'auto'`。
- **320px 宽 / 200% 缩放不得出现横向溢出或裁切**（顶栏胶囊必须 `shrink-0` 且文字可省略）。
- 图标用 lucide（`web/src/components/icons.tsx`），1.5px 描边。
- 手机输入相关控件 ≥16px 字号（popover 搜索框）。

## 6. 分阶段落地

| 阶段 | 内容 | 估时 | 产出文件 |
|---|---|---|---|
| **P0** ✅ | `turnIndex.ts` + 顶栏「第 N / M 轮 ⌄」popover + 上/下一轮 + `data-turn-id` 锚点 + 跳转暂停跟随 + 「回到最新」+ 修 O(n²) 编号 | 0.5–1 天 | `web/src/features/chat/turnIndex.ts`、`TurnNav.tsx`、`MessageList.tsx`、`TopBar.tsx` |
| **P1** ✅ | 桌面右缘轨道 + 手机底部抽屉 + 键盘快捷键 + 焦点管理 + a11y | 1 天 | `TurnRail.tsx`、`TurnNav.tsx`（抽屉内联）、`turnScroll.ts`、`scrollAnchorStore.ts` |
| **P2** | `GET /sessions/{id}/turns` 索引端点 + 按轮取消息 + 与轨迹双向联动（`focusTurnId`） | 1.5–2 天 | `portico_api_v1_store.py`、`portico_api_v1.py`、`api/types.ts`、`api/client.ts`、`TrajectoryView.tsx` |
| **P3**（可选） | 轮内 step 折叠、跳转位置写入 URL（`?turn=`，可分享） | 0.5 天 | — |

P0 单独上线就有价值（不再手动滚 20 屏），且完全不动后端；P2 才解决「200 条截断」这个真实缺陷。

## 7. 验收

**后端（P2）**

```bash
.venv/bin/python -m pytest tests/plugins/api_v1/test_api_v1_turns.py -q
.venv/bin/python -m ruff check src plugins tests
.venv/bin/portico plugin check
```

新测试 `test_api_v1_turns.py` 覆盖：索引顺序与 `index` 编号、字段完整性（duration/rounds/steps/token）、`anchor_message_id` 指向该轮最小 seq、游标分页、未知会话 404、无事件的空会话返回空列表。

**前端**

```bash
cd web && npx tsc --noEmit && npx vitest run && npm run build
```

- `turnIndex.test.ts`：多轮分组、`turn_id` 为 null 的旧数据、流式中补「进行中」条目、编号连续。
- `useTurnNav.test.ts`：上一轮/下一轮边界（首轮 disabled、末轮 disabled）。
- `turnScroll.test.ts`：跟随状态机、阅读线容差、锚点换算、`neighbourTurnId` 边界。

**E2E（`web/e2e/turn-nav.spec.ts`）**

1. 14 轮会话（复用 `helpers.ts` 的 `login/newChat/send`），点 popover 里「第 3 轮」→ 断言第 3 轮用户文本在视口内且距容器顶部 < 120px。
2. 流式进行中执行跳转 → 等 1.5s → 断言仍停在第 3 轮（没被 `scrollToBottom` 拽回）。
3. 「回到最新」→ 断言回到底部（距底 ≤80px，与现有 `scroll-trajectory.spec.ts` 口径一致）。
4. 视口 320×640：`document.documentElement.scrollWidth <= clientWidth`，顶栏不裁切。
5. 手机 393×852：点轮次胶囊 → 抽屉可见 → 点第 2 轮 → 抽屉关闭且跳转生效。

## 8. 风险与取舍

| 风险 | 处理 |
|---|---|
| 迁移 004 之前的老会话 `turn_id` 为 null | 前端归为「第 0 轮」不显示刻度、不参与编号；如需修史另写回填脚本（不在本方案） |
| 跳转与流式跟随冲突 | 3.4 的 `suppressFollow` 是硬要求，E2E 第 2 条专门守它 |
| 消息 >200 条时早期轮次不可达（P0/P1 期间） | popover 里该轮标灰 + 提示「更早的轮次需要按轮加载（P2）」；P2 后消失 |
| `scrollIntoView` 与动态高度抖动 | `ResizeObserver` 校正一次，见 §4.6 |
| 双源导致 Chat 与 Trajectory 轮号不一致 | 索引编号规则只写在一处（前端 `buildTurnIndex` / 后端 `turn_outline` 用同一规则），并加对齐测试 |
| 顶栏在 320px 挤爆 | 胶囊 `shrink-0` + 只在 chat 视图显示 + 文字优先省略 |

## 9. 与 DSH 的差异（如实说明）

| 维度 | DSH | 本方案 |
|---|---|---|
| 数据来源 | 单一事件日志，Chat/Trajectory 各自投影 | 双表（`messages` / `session_events`）+ 只读聚合索引；`turn_id` 已同源 |
| outline 位置 | 会话头操作带 | 顶栏计数器 + 右缘轨道（桌面）/ 底部抽屉（手机） |
| 轮内 | Step 分组、4 种展示模式、过程折叠 | 不做（P3 可选） |
| 跳转后状态 | 折叠态、滚动位置、右侧栏布局全恢复 | 只恢复轮次锚点 + offset，折叠态不做（Portico 无折叠模型） |

## 10. 实现落点（P0/P1 实际做了什么）

| 文件 | 内容 |
|---|---|
| `web/src/features/chat/turnIndex.ts` + 测试 | `buildTurnIndex`：按 `turn_id` 首次出现编号、用户首句摘要（40 字）、状态取最后一条助手消息、流式中补 live 条目；17 个用例 |
| `web/src/features/chat/turnScroll.ts` + 测试 | 跟随状态机 `reduceFollow`（stick/suppress）、`activeTurnIdFromOffsets`、`anchorFromOffsets` / `scrollTopFromAnchor`、`neighbourTurnId`、`isTypingTarget`；25 个用例 |
| `web/src/features/chat/TurnNav.tsx` | 顶栏 `第 N / M 轮 ▾` + 上/下一轮 + 列表浮层（桌面）/ 底部抽屉（手机）；>8 轮出搜索；`role="menu"` + ↑↓/Enter/Esc；`Alt+↑/↓`、`gg`、`G`；`aria-live` 播报当前轮 |
| `web/src/features/chat/TurnRail.tsx` | 桌面右缘刻度轨（>40 轮抽样，保留首/末/当前），hover/focus 出 220px 摘要卡；容器宽度 ≥820px 才出现，避免压正文 |
| `web/src/features/chat/MessageList.tsx` | 每轮首条消息挂 `data-turn-id`；跳转滚到阅读线（96px）、`ResizeObserver` 校正一次；新内容只在 stick 时贴底；离开底部浮「回到最新」；滚动节流写阅读锚点 |
| `web/src/features/chat/useTurnNav.ts` | 跟随/跳转/阅读位置全部收在这一个 hook 里（`scrollRef`、`handleScroll`、`jumpToTurn`、`backToLatest`、`turnById`）。抽出来的唯一目的是让 `MessageList.tsx` 的 JSX 保持上游原样，只留窄改动块，避免和上游改动反复冲突 |
| `web/src/features/chat/scrollAnchorStore.ts` | 阅读位置按会话持久化到 `ade.reading`（turnId + offset），刷新回到上次位置 |
| `web/e2e/turn-nav.spec.ts` | 8 条 E2E：列表跳转/搜索、跳转后不被流式拽回、上/下一轮、回到最新、手机 320px 无溢出且抽屉可用、键盘、右缘轨几何、刷新恢复锚点 |

### 实施中修掉的三个真问题（连点/连跑才暴露）

| 问题 | 现象 | 修法 |
|---|---|---|
| 阅读线判定没有容差 | 跳转把目标轮顶对齐到阅读线后，取整/半像素误差让 `activeTurnIdFromOffsets` 判成**上一轮**，于是「下一轮」点了不动 | `READING_TOLERANCE_PX = 2`，并把 3px 边界写进单测 |
| 两次平滑滚动互相覆盖 | 连点「上一轮」→「下一轮」时，浏览器把第二次 `scrollTo({behavior:'smooth'})` 接续到上一次动画的剩余行程，最终停在两轮之间 | 跳转前 `scrollTo({top: el.scrollTop, behavior:'auto'})` 把当前位移瞬时钉住，再发起新的平滑滚动 |
| 过期的高度校正把人拉回去 | `ResizeObserver` 的一次性校正如果在用户已跳到别处后才触发，会把视图拉回旧目标 | 校正回调里比对 `settleRef.current` 引用，过期就直接丢弃 |
| E2E 假 LLM 复用 call_id（测试设施） | `call_e2e_approval` 固定不变，审批记录按 `call_id` 落库，重复跑时命中上一轮的「已批准」，审批卡再也不出现 | `tests/browser/server.py` 每次生成 uuid 后缀的 `call_id` |

另：`web/e2e/chat.spec.ts`、`approval.spec.ts` 的 `E2E_OK` 断言改成 `.last()`（流式块与落库消息会短暂各存在一份，严格模式会撞车）；`project-sync.spec.ts` 用时间戳项目名（重复跑会产生同名项目，侧栏两个「同步」按钮撞车）。

### P2 未实施（明确遗留）

`GET /sessions/{id}/turns` 索引端点、按轮取消息、轨迹 `focusTurnId` 联动都没做。因此导航范围就是**已加载的窗口**（约 200 条消息、25–40 轮）；更早的轮次要先「加载更早」才有刻度。这也是 P2 唯一真正要解决的问题，不装成已完成。

### 验收记录（本轮实测）

| 门 | 结果 |
|---|---|
| `tsc --noEmit` | 0 error |
| `vitest run` | 155 passed / 17 files |
| `vite build` | `index-l8LiwNtL.js` 602022 B、`index-CiBKao6b.css` 36479 B |
| Playwright 全量 | 20 passed（含 turn-nav 8 条） |
| Playwright `turn-nav` ×3 | 24 passed |
| `pytest tests -q` | 783 passed, 5 skipped（180.6s） |
| 与 `origin/main` 合并 | `git merge-tree` 零冲突，合并后的树与工作树一致 |

另：`uiStore.ts`、`MessageList.tsx` 的渲染块都保持上游原样，轮次能力通过 `useTurnNav` hook + 窄改动（`data-turn-id`、`onScroll`、分隔线编号）接入；`scrollAnchorStore.ts` 是新增文件。这样 `git merge --no-ff origin/main` 不需要手工解冲突。
