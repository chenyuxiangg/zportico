# 上下文卫生：哪些东西不该进模型上下文

模型每轮只该看到「它需要用来干活的东西」。这个文档记录两类越界内容、修好之后的
保证，以及线上出事后怎么收尾。

## 一、两类越界（都真实发生过）

### 1. 工具调用文本标记（DSML）

线上 `sess_2029c86c820842b0`（2026-12-28）：22:38 模型只吐了闭标签
`</｜｜DSML｜｜ parameter>`，旧判据只认开标签 → 这一轮被当成正常回答收下，残片进了
上下文；22:49 模型照着写整段标记，整轮被 `ToolCallMarkup` 判死。

处理（`kernel/tool_markup.py` + `kernel/pipeline.py`）：

1. 完整块先解析回真正的 `tool_call` 直接执行（`agent.markup_parse_recover`）；
2. 解析不了就清洗正文（换成占位）并重试一次（`agent.markup_retry_limit`）；
3. 重试用尽**不再判死整轮**：标记已洗掉，这一轮按「没发出工具调用」收口
   （`finish_reason=dangling`、`turn.suspicious.reason=markup`），交给续行/下一轮
   goal round——线上 `sess_af504f650fd04a21`（2026-12-30 17:51）就是在这里把
   27 回合、200 秒的工作全作废的，而且失败轮不续行，会话静默停了两小时。
   只有「没有工具运行时可调」或显式 `markup_retry_limit=0` 才仍然判失败；
4. **裸闭合标签残片**（`</parameter>` / `</invoke>` / `</tool_calls>`，不带 DSML
   字样）也在入库前剥掉：厂商把模型原生的 DSML 块解析成结构化调用后会把闭合
   标签留在正文里，同一轮 14 条残片里 12 条是这种，`find_tool_markup` 认不出来。
   只剥「正文末尾、且不在代码围栏里」的；正文中间的可能是在讲标记，不动；
5. 标记原文只进 `turn.markup` / `turn.suspicious` 事件与日志，**不进模型历史**。

另外，因格式或上游瞬时故障失败的一轮会自动补一条 `[续行]` 指令（同一段空闲最多
2 次，`api_v1._RECOVERABLE_TURN_FAILURES`），正常收尾时计数清零——失败轮不该让
会话停在原地等人发现。

### 2. 明文凭据

线上 5 个会话的历史里各留了一份 `PORTICO_GIT_TOKEN=github_pat_…`（93 字符完整值）
与 `PORTICO_AUTH_PASSWORD=…`，来源是 `cat deploy/.env`、`docker inspect`、`env`
这类把**内容**打出来的命令——原有的防护只是**路径级**的
（`kernel/sandbox.secret_mask_paths` 把 data / 源码父目录 / `~/.ssh` 从沙箱里遮掉），
拦不住命令输出。

处理（`kernel/redaction.py`）：

| 位置 | 做什么 |
|---|---|
| `tooling.tool_result_item` | 工具结果变成条目的那一刻脱敏（界面 / 模型 / 摘要看到同一份） |
| `pipeline` 的 `tool_result` 事件 | 用条目里那份（已脱敏）正文，事件流不留明文 |
| `api_v1_store.history_items` | 读侧兜底：代码修复**之前**落库的值也不再发给厂商 |
| `context_compaction` | 摘要输入、摘要输出、checkpoint 正文三处都脱敏 |
| `scripts/scrub_session_context.py` | 一次性清存量（dry-run / 备份 / meta 打标） |

脱敏规则：键名分段命中 `TOKEN / SECRET / PASSWORD / PASSWD / APIKEY / CREDENTIAL / PAT`
才遮值（`MAX_TOKENS`、`AUTH_MODE`、`TOKEN_URL` 不遮）；`${VAR}` 引用、URL、路径、
纯数字、布尔词、已遮过的都跳过；已知令牌前缀（`github_pat_`、`ghp_`、`sk-`、
`xoxb-`、`AKIA`、`AIza`）无键也遮；`Bearer`、URL 里的 `user:pass@`、私钥块同样遮。
幂等。

## 二、其他不该进上下文的内容（已收口）

| 内容 | 处理 |
|---|---|
| `portico.kind` 等网关记账字段 | `item_to_message` 不再透传 `portico.*`（曾随 checkpoint 发给厂商） |
| 单轮预算账单（token / 费用 / 文件清单） | 打 `portico.kind=budget_report`，落库给人看，回放历史时过滤 |
| `[文件变化] 修改 X / 新增 Y / 删除 Z` | 只留 `meta.changed_files` 等给界面，正文不再出现 |
| 失败轮次的空助手消息 | `history_items` 已有的过滤（严格厂商会 400） |
| `meta_json` 里的同名键 | `_item_dict` 改成白名单展开，不能再覆盖 `type/role/content` |

## 三、线上操作顺序（换凭据 + 清历史）

1. 部署含本修复的版本（先让写入与读取都开始脱敏）；
2. 轮换 `PORTICO_GIT_TOKEN`（GitHub PAT）与 `PORTICO_AUTH_PASSWORD`
   —— 改 `/opt/zportico/.env` 后 `systemctl restart zportico`；
3. 清存量：

   ```bash
   python3 scripts/scrub_session_context.py --db /opt/zportico/data/api_v1.db   # dry-run
   python3 scripts/scrub_session_context.py --db /opt/zportico/data/api_v1.db --apply
   ```

   脚本先做 sqlite 在线备份，命中行打 `meta.markup_redacted` / `secrets_redacted`。

## 四、仍存在的边界

- **已经发出去的请求收不回**：轮换之前泄漏的值只能靠轮换作废。
- **`assistant.stream` 事件**保存的是模型原始流式正文；工具输出脱敏后模型很难再
  复述凭据，但这一层没有逐字清洗（排障需要原文）。
- **MCP / 子 Agent 的工具输出**同样走 `tool_result_item`，因此也被脱敏；但
  MCP 服务自己写进上下文的系统消息不受这层保护。
