# 持久上下文视图 P1（persistent surface）实施说明

对应方案：`docs/context-management-refactor.html`（v0.4）§4–§6、§8 的 **P1 持久 surface MVP**。
本文只记录「已经落地的行为、开关、回滚与已知边界」，设计理由以方案为准。

## 已落地

- 新表（迁移 `plugins/api_v1/migrations/020_context_surface.sql`）：
  - `session_context_state`：每会话一行，`revision` 做 CAS，`material_through_seq`
    是下一次请求的起点，`anchors_json` / `pins_json` 随 checkpoint 一起存。
  - `context_checkpoints`：只追加，`status=active/superseded`，`UNIQUE(session_id, generation)`，
    两组 range（material / evidence）、`facts_json`、`legacy`、`trigger`、用量与窗口来源。
- 写入：单事务 `insert active + CAS state + supersede parent + 双写 sessions.compacted_*`；
  CAS 冲突整笔回滚、不切 cutoff。保留 active + 3 版 superseded 元数据，原文一条不删。
- 读取：`SessionStore.context_surface()` 新表优先；旧字段有值但新表没有（或回滚期间旧字段
  被推进得更远）时，就地回填一条 `legacy=1` 的 checkpoint 与 anchors，不做 `max`。
- 请求装配（`_prepare_turn`）：`material_through_seq` 之后取原文；固定顺序
  `checkpoint → anchors(objective/last_user) → pins → history`，与 history 重叠的 seq 去重。
  pins 按 `call_id` 成对取回，只钉结果也会补上调用。
- 自动压缩（`context.compaction`）成功后落 checkpoint：cutoff 取被压走的最大 seq，
  避开保留条目并下移到工具配对边界；facts 以 **shadow** 模式确定性播种
  （goal/file/decision/next_step），暂不渲染进请求。
- `context.compacted` 事件带 `surface`：`checkpoint_id / revision / generation / parent_id /
  material{from,through} / evidence{from,through} / facts_count / pins_count`。
- 手动 `/compact` 写 `trigger=manual`；`/reset` 写 `trigger=reset`，清空
  facts/anchors/pins，material/evidence 从 reset cutoff 起算，`parent_id=NULL`。

## 开关

`plugins.context.compaction.config`：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `persist_surface` | `true` | 关掉回退旧行为（每个 turn 从全量 messages 重压） |
| `facts_enabled` | `true` | P1 只落库（shadow），不参与请求 |
| `checkpoint_keep_versions` | `3` | active 之外保留的 superseded 版本数 |

回滚：把 `persist_surface` 设为 `false`，或用旧版本代码。旧代码只读
`sessions.compacted_through_seq/compacted_summary`，双写保证它看到当前 cutoff；
新表保留，再次升级可继续使用。

## 已验证

- `tests/kernel/test_context_surface.py`：8 段校验、facts 渲染/播种、锚点 seq、配对边界。
- `tests/plugins/api_v1/test_api_v1_context_surface.py`：迁移/回填、CAS 回滚、双写、
  anchors/pins 重注入、reset 清空、自动压缩两次的 material range 连续、手动 /compact。
- 全量 `pytest` 除一条与本改动无关的宿主环境失败（`tools_code` 在嵌套沙箱里
  不注册 bash，main 同样失败）外通过；`ruff check src plugins tests` 全绿。

## P1 明确不做（留给 P2/P3）

- 阈值按退化点 D 归一、anchored 校准、每步体检、`recompact_ratio` 移除。
- facts 渲染进请求、每段预算强校验与模型重写、ledger 删除。
- 全量原文分块重摘（超 `summary_input_budget`）、filler ≥2 → degrade、poisoned 标记与横幅。
- `recall(seq_range)` 等检索兜底；facts 的 48 条 / 6,000 字预算与淘汰/降级规则
  （P1 只做确定性播种与 shadow 落库）。
