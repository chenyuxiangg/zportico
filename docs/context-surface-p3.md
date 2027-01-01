# 持久上下文视图 P3（退化联动）实施说明

对应方案：`docs/context-management-refactor.html`（v0.4）§6.1 T4、§8 的 P3。
P1/P2 见 `docs/context-surface-p1.md`、`docs/context-surface-p2.md`。

## T4：filler ≥2 → 强制压到 degrade

- 同一 turn 内 `filler_loop` 命中 ≥2 次后，下一步的压缩请求带 `degrade=True`；
  即使 calibrated 还没到 `trigger` 也继续压，target 取 `degrade = clamp(0.20D,
  fixed+4k, target)`。
- 压缩结果 `layers.forced_degrade=true`，`context.degraded` 事件记录本轮
  filler 次数与健康快照。
- 只影响当前 turn 的下一步，不会自动 reset、不会删原文。

## poisoned：只标记，人工处置

- `session_context_state` 新增 `filler_degraded_streak / filler_degraded_total /
  poisoned / poisoned_at`（迁移 022）。
- 每次 `filler ≥2` 记一轮退化；连续两轮，或距上一次退化 ≤10 轮再次命中
  （`filler_last_degraded_turn`，按日志 `turn/start` 计数）→ `poisoned=1`
  （不自动清上下文）。
- poisoned 时管线调用 `agent_state.pause_for_human()` 暂停 goal 自动续行，
  并发出 `context.degraded`；前端 pulse 的 `context_health` 显示横幅：
  「重置上下文」按钮 + 换模型建议。服务端不会自动 reset。
- 人工 `/reset` 会清零 streak/poisoned（reset 是硬边界），重置后 goal 也保持
  暂停，由人决定是否 resume。

## 占位符与变体

- `text_quality` 增加占位变体正则（「（模型在复述动作，故折叠）」等），
  `filler_loop` 与 `store._is_filler_collapsed_item` 共用
  `is_filler_placeholder_line`；单条变体/照抄 ≥3 行都不回灌模型。
- 折叠正文落库为空，只保留 `vendor.portico.kind=filler_collapsed`；前端
  `MessageBubble` 按标记渲染「（模型在复述动作，这段正文已折叠）」。
  旧库里已有的占位文本仍由读侧过滤。

## reset 的人工边界

- 工作令牌绑定的会话（`work_token_bindings.scope_type='session'`）调用
  `POST /sessions/{id}/context/reset` 返回 403；reset 只能由人在界面/用户会话里点。
- 界面 `SessionStatusStrip` 上方的 poisoned 横幅与 `/reset` 命令共用同一个
  二次确认入口。

## 测试

- `tests/kernel/test_pipeline_filler.py`：折叠正文为空 + 标记保留。
- `tests/kernel/test_text_quality.py`：占位变体判复读。
- `tests/plugins/context_compaction/test_context_compaction_p2.py`：T4 低于 trigger
  也强制压到 degrade。
- `tests/plugins/api_v1/test_api_v1_context_surface.py`：连续两轮才 poisoned、
  reset 清零、pulse 暴露 context_health、工作令牌 reset 403。

## 检索兜底

- `recall` 新增 `seq_range`（如 `"1234-1260"`，闭区间，一次最多 500 条）：
  facts 被降级成索引后只剩 seq，模型可以按序号取回原文。`call_id` 与
  `seq_range` 恰好传一个，返回带 `[seq N · role]` 头的原文并受 `max_chars` 限制。
