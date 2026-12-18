# 会话消息实时多端同步方案（iOS ↔ 桌面端）

> 目标：同一会话在手机（iOS）与电脑（浏览器）之间实时同步——一端在生成，另一端能看到同样的增量与工具进度；切换设备、断线、后台挂起之后都能接着看，不漏不乱不重复。
> 版本：v1（2026-12-14）。状态：**P0（服务端）与 P1（Web 客户端）已实现**，见文末「实现进度」。文中「现状」一节保留当时的核对结果，「已实现」的条目在 §0 标注。

## 1. 结论先行

现在的链路是**「单请求、单订阅者、内存缓冲」**：`POST /api/v1/chat/stream` 的一次 SSE 响应把一轮生成推给**发起它的那一个客户端**，回放靠 `stream.sse` 的进程内环形缓冲（512 帧 / 5 分钟 TTL）。这个模型无法支撑多端：第二个客户端**根本没有通道**，断线超过 5 分钟或进程重启就彻底丢失增量。

正确做法不是"再加一个 WebSocket"，而是**把已经落库的 `session_events` 当成唯一的会话日志（append-only log），让所有客户端都按序游标去追这个日志**：

- **写入侧保持单写者**：只有发起生成的那个请求往日志里追加（现有 `_record_events` 已经在逐事件落库，`plugins/api_v1/portico_api_v1.py:2897`）。
- **读取侧改成多订阅者**：新增 `GET /api/v1/sessions/{id}/stream?after=<cursor>`，每个设备带自己的游标，服务端按游标从 SQLite 读新行推出去。
- **通知靠回调、数据靠库**（notify + pull）：追加时 `SessionStore` 触发一次进程内唤醒，订阅者再从库里读；因此**不依赖内存缓冲、进程重启不丢、慢客户端不阻塞快客户端**。
- **控制面要显式**：停止生成、审批、并发写必须定"谁说了算"，否则两端会各自为政。`POST /chat/stop` 现在是 501（`portico_api_v1.py:2250`），必须先实现。

## 2. 现状盘点（已核对代码）

| 事实 | 位置 | 对同步的影响 |
|---|---|---|
| 唯一同步通道是一轮生成一条 SSE 响应 | `portico_api_v1.py:2242`（路由）、`:2651`（`_chat_stream`）、`:2891`（`StreamingResponse`） | 通道与"这一轮生成"绑定，第二个客户端没有入口 |
| 客户端用 `fetch` + `ReadableStream` 手写 SSE 解析（不用 `EventSource`） | `web/src/api/stream.ts:39`、`web/src/api/sse.ts:40` | 能带 `last-event-id` 头与自定义头，是好事；但只服务"发起者" |
| 断线续传：`Last-Event-ID` + `resume=true` 重连**一次** | `web/src/api/stream.ts:105`；服务端 `_resume`（`portico_api_v1.py:3061`） | 只续一次；缓冲过期直接返回 `stream_expired` |
| 回放是进程内环形缓冲：`buffer_size=512`、`heartbeat_s=15`、`replay_ttl_s=300` | `plugins/stream_sse/portico_stream_sse.py:28`、`:144`、`:208`、`:221` | 生成结束 5 分钟后无法回放；重启即失效；且**只能回放同一个 generation** |
| 每个语义事件在推送前就先落库 | `_record_events`（`portico_api_v1.py:2897`，`append_event` 在 `:2932/:2946/:2978`） | 这是本方案成立的关键前提：**库里比推送更全** |
| 事件表 `session_events(id, session_id, turn_id, seq, type, payload_json, created_at)`，`(turn_id, seq)` 唯一 | `plugins/api_v1/migrations/002_session_events.sql` | `seq` 是**轮内**序号，还混用负数与大偏移基数（`LATE_EVENT_SEQ_BASE=1_000_000`、`TRAJECTORY_SEQ_BASE=1_001_000`，`portico_api_v1.py:98-100`），**不能当会话级游标** |
| 事件分页游标是 `(created_at, id)` 的不透明串，排序 `created_at, seq, id` | `portico_api_v1_store.py:743`（`list_events`）、`:31`（`encode_cursor`） | 可用但不单调、不可比较大小，做 `Last-Event-ID` 很难受 |
| 消息表有会话内单调 `seq`、`turn_id`、`item_type`、`meta_json` | `migrations/002_tool_items.sql`、`004_messages_turn.sql`；`add_item`（`portico_api_v1_store.py:339`） | 天然的消息游标；工具调用/结果靠 `meta.call_id` 配对 |
| 同一会话同时只允许一个生成，第二次请求直接 409 | `src/portico/kernel/pipeline.py:108`（`ConcurrencyGate`）、`:116` | 单写者已被强制；同步层只需把它讲给用户听 |
| 停止生成未实现 | `portico_api_v1.py:2250`（`not_implemented` / 501） | 多端必须定"谁能停、怎么广播" |
| 客户端断开 → 服务端取消上游并落库 `cancelled` | `_sse_body`（`portico_api_v1.py:3102`）+ `pipeline.py:1201`；有测试 `tests/plugins/api_v1/test_api_v1.py:556` | 移动端后台被系统杀掉 ≈ 用户主动取消，**这条语义必须改**（见 §7.3） |
| 审批持久化在 `tool_approvals`，同决定幂等、不同决定 409 | `plugins/tool_runtime/portico_tool_runtime.py:520` | 冲突语义已具备，缺"通知另一端" |
| 鉴权是单密码 + HMAC Cookie，中间件只读 Cookie | `src/portico/kernel/auth.py:19/68/111` | 原生 iOS 不方便用 Cookie；需要设备令牌（见 §8） |
| 只跑单进程单 worker | `src/portico/cli.py:52`（`workers=1`）、`kernel/config.py:49` | 允许"进程内通知 + 库内日志"，无需引入 Redis/MQ |
| 前端靠轮询兜底：审批 5s、goal 5s、生成中的轮次索引 5s（消息列表无轮询，靠流结束 `onSettled` 失效重取） | `web/src/features/chat/ChatPage.tsx:140`、`:195`、`:202`、`:300` | 现有"伪实时"：另一端的消息要等下一次轮询/手动刷新；新通道到位后可退化为兜底 |
| 消息只取一页 200 条 | `ChatPage.tsx:66`（`MESSAGE_PAGE_SIZE`） | 新端加入时若只靠消息接口，早期轮次看不到——事件回放能补上 |
| SPA 同源托管，无 CORS | `plugins/web_static/portico_web_static.py` | 浏览器端零配置；iOS 直连需自己处理 TLS/反代 |

**一句话结论**：持久化那一半已经做好了（事件逐条落库、消息有 `seq`、生成有单写者约束），缺的是**会话级单调游标**和**读侧的扇出通道**，以及**控制面（停止/审批/接管）的仲裁规则**。

## 3. 设计目标与非目标

**目标**

1. 同一会话任意多个客户端，实时看到相同的增量（正文、推理、工具进度、审批请求、用量、结束状态）。
2. 断线/切后台/杀进程后，按游标**补齐**，不重复、不乱序、不丢终止状态。
3. 写操作（提问、审批、停止、改名、压缩）全局只有一处生效，其他端得到明确反馈而不是静默失败。
4. 不改变现有 `/chat/stream` 的对外行为（桌面端可灰度）。
5. 单进程 SQLite 部署即可工作，不引入新中间件。

**非目标**

- 不做多人协作（单用户网关，`docs/auth.md`）。
- 不做消息编辑/删除的协同合并（会话是 append-only）。
- 不做跨会话的全局推送（本期只同步"当前打开的会话"；会话列表靠已有的 `refetchInterval`）。
- 不做 APNs 离线推送（作为 P4 备选，见 §10）。

## 4. 总体架构

```
                     写入侧（单写者，已有约束）
  desktop ──POST /chat/stream──► _chat_stream ──► pipeline.stream
                                      │
                                      └─ _record_events ──append_event──┐
  approval / rename / goal / compact ─────────────────────────────────┤
                                                                       ▼
                                                     SQLite session_events (+ stream_seq)
                                                                       │
                               notify：store.on_append → 会话级 asyncio.Event（进程内）
                                                                       │
                     读取侧（多订阅者，新增）                           ▼
  desktop ──GET /sessions/{id}/stream?after=N──► SessionStream ──按游标拉新行──► SSE 帧
  iPhone  ──GET /sessions/{id}/stream?after=N──►      ▲
                                                      └─ 无新行则 15s 心跳
```

三条原则：

1. **日志是唯一真相**：客户端渲染状态 = `session_events` 从 0 到游标的折叠结果（正文 = `text.delta` 拼接，工具 = `tool_call.*`/`tool_result`）。
2. **notify + pull**：通知只是"可能有新行了，去读"，不携带数据；通知丢了最多多等一个心跳周期，不会丢数据。通知走 `SessionStore` 的回调（§6.2），不走 `EventBus`——后者是插件总线，语义是"某个插件发生了什么事"，不该承载每行日志的扇出。
3. **at-least-once + 幂等**：客户端按 `stream_seq` 去重，重复投递无副作用。

### 4.1 为什么仍然是 SSE，不换 WebSocket

| 方案 | 优点 | 为什么不选 / 为什么选 |
|---|---|---|
| 继续 SSE（本方案） | 复用现有 `_sse_frame`/`_sse_headers`/`SSEParser`；经得起 nginx 与手机网络；一行文本协议好调试；断了重连语义天然 | **选它**。本方案的数据流本来就是单向的（服务端 → 客户端），双向需求只有"停止/审批"两个低频动作，走普通 POST 更简单可审计 |
| WebSocket | 双向、低延迟 | 要新增依赖（`websockets`）、新增鉴权路径（`AuthMiddleware` 对非 `http` scope 直接放行，`auth.py:118`；Bearer 也只从 `cookie` 头里取，`_cookie_value` 在 `:90`）、要处理 ping/pong 与半开连接、nginx 要 `Upgrade` 配置；收益只是省掉两个 POST |
| 长轮询 | 最兼容 | 每次拉取都有请求开销，延迟受轮询间隔限制，且会把"实时"退化成"准实时"；SSE 已经够用 |
| 推送服务（APNs/FCM） | 手机锁屏也能收到 | 只能做通知，不能传正文流；且需要 Apple 开发者账号与证书，作为 P4 的补充（§10） |

> 如果将来真需要双向（例如语音、协同编辑），再评估升级到 WebSocket；届时日志层（`stream_seq` + `session_events`）不用动，只换传输层。

## 5. 数据模型与游标

### 5.1 迁移 009：会话级单调序号

```sql
-- plugins/api_v1/migrations/009_session_stream_seq.sql
ALTER TABLE session_events ADD COLUMN stream_seq INTEGER;

-- 回填：按"落库时间 → 轮内 seq → id"排序，保证历史会话也有确定的顺序
WITH ordered AS (
  SELECT id, ROW_NUMBER() OVER (
           PARTITION BY session_id ORDER BY created_at ASC, seq ASC, id ASC
         ) AS rn
  FROM session_events
)
UPDATE session_events
   SET stream_seq = (SELECT rn FROM ordered WHERE ordered.id = session_events.id)
 WHERE stream_seq IS NULL;

CREATE UNIQUE INDEX IF NOT EXISTS idx_session_events_stream
    ON session_events(session_id, stream_seq);
```

写入时在同一事务里取下一号：

```python
# portico_api_v1_store.py:706 的 append_event 里加两处，其余不动
def append_event(self, *, session_id, turn_id, seq, type, payload) -> dict[str, Any]:
    ident, now = new_id("evt"), utcnow_iso()
    with self._conn:                      # 已有的写法，取号与插入同一事务
        stream_seq = self._conn.execute(
            "SELECT COALESCE(MAX(stream_seq), 0) + 1 FROM session_events WHERE session_id = ?",
            (session_id,),
        ).fetchone()[0]
        self._conn.execute(
            "INSERT INTO session_events"
            " (id, session_id, turn_id, seq, stream_seq, type, payload_json, created_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ident, session_id, turn_id, seq, stream_seq, type,
             json.dumps(payload, ensure_ascii=False, default=str), now),
        )
    entry = {"id": ident, "session_id": session_id, "turn_id": turn_id, "seq": seq,
             "stream_seq": stream_seq, "type": type, "payload": payload, "created_at": now}
    self._notify(session_id)              # 见 §6.2；内部自己 try/except
    return entry
```

**为什么不用现有 `seq`**：它是轮内序号，工具循环留痕用了负数与 `1_000_000` / `1_001_000` 两套偏移（`portico_api_v1.py:98-100`），跨轮不可比较；`created_at` 同毫秒会撞。新增一列不动历史语义，风险最小。

**为什么不用 AUTOINCREMENT 主键**：`session_events.id` 是 `evt_xxx` 字符串主键（`portico_api_v1_store.py:706`），改动太大；会话内 `MAX+1` 在单写者下足够，且索引唯一约束能兜住并发写。

### 5.2 游标格式

```json
{ "session_id": "sess_x", "stream_seq": 812, "message_seq": 40 }
```

- `stream_seq`：事件日志游标（主游标）。
- `message_seq`：消息表游标，用于 `GET /sessions/{id}/messages?after_seq=` 增量补消息（新增参数，见 §6.4）。
- 客户端**持久化本地**（Web：`localStorage` key `portico:sync:<session_id>`；iOS：`UserDefaults`/文件），按会话分开。

### 5.3 事件类型约定（新增部分）

现有类型不变（`turn.context`、`text.delta`、`tool_call.*`、`tool.*`、`usage`、`done`、`turn.start/step.*/turn.end`…）。同步通道额外需要几类**状态型事件**（它们现在只存在于其他表或进程内存里）：

| 事件 | 产生点 | 载荷 | 客户端动作 |
|---|---|---|---|
| `message.appended` | `add_item` 之后 | `{message_seq, message_id, item_type, role, turn_id}` | 拉增量消息或占位 |
| `turn.cancelled` | 停止生成 / 上游取消 | `{turn_id, requested_by, reason}` | 终止本地流状态 |
| `approval.requested` | 已有 `tool.approval_required` 复用它 | `{call_id, name, arguments}` | 弹审批卡 |
| `approval.decided` | `decide_approval` 成功之后 | `{call_id, decision, decided_by}` | 关闭审批卡 |
| `resume.claimed` | `POST /chat/resume-claim` 成功之后 | `{call_id, turn_id, claimed_by}` | 其余设备关卡片、只观察 |
| `session.updated` | `update_session` / `set_worktree` | `{title?, model?, workspace?, branch?}` | 刷新会话头 |
| `session.deleted` | 订阅端判活时**合成**（不落库，见下方注意） | `{session_id}` | 关闭/移出列表 |
| `goal.updated` | goal 变化 | `{phase, rounds_started, max_rounds}` | 替代 5s 轮询 |
| `compaction.applied` | `/compact` 成功 | `{through_seq, summary_chars}` | 提示上下文已压缩 |

> 取舍：`approval.requested` 直接用现成的 `tool.approval_required`（已在 `pipeline.py:818` 发出并落库），不新增类型，避免两套语义。

**⚠️ 轨迹事件是轮末批量写的，不在实时流里逐条出现。** 现有 `_on_turn_event` 只把 `turn.start/step.*/tool.*` 排进 `_pending[request_id]["turn_events"]`，到 `_record_events` 的 `finally` 才一次性落库，`seq` 从 `TRAJECTORY_SEQ_BASE` 起排（`_on_turn_event` `:2992`、轨迹落库循环 `:2978`）。因此：

- 实时订阅者看到的顺序是「`turn.context` → 各 SSE 行 → （轮末）一批轨迹事件」，**`turn.end` 往往排在 `done` 之后**。客户端**不能**等 `turn.end` 才收起"正在输入"，要以 `done` 为准。
- 轨迹那批的 `created_at` 几乎相同，这正是不用 `created_at` 当游标的理由（§5.1）。
- 若希望实时看到步骤进度，只能在 `_on_turn_event` 里也落一条轻量事件（`step.tick`）；本期不做，保持"轮末补齐"。

**⚠️ 删除会话会连日志一起删掉。** `delete_session` 在同一个事务里 `DELETE FROM session_events WHERE session_id = ?`（`portico_api_v1_store.py:282-288`），所以：

- 不能靠"往 `session_events` 里补一条 `session.deleted`"来通知——它会被同一次删除抹掉。
- 正确做法是**订阅端自己判活**：每 N 次心跳（或每个心跳）调一次 `store.get_session(session_id)`，返回 `None` 就结束循环并推一条 `session.deleted`（这一步是服务器合成的事件，不落库，`stream_seq` 沿用当前游标）。
- 或者更省事：删除时先往一个**独立的**进程内广播通道（不是 `session_events`）发通知，订阅者收到后自行退出。两种都行，但别写"删完再 append"，那是自欺欺人。

## 6. 服务端改造

### 6.1 新端点：会话实时流

```
GET /api/v1/sessions/{session_id}/stream?after=<stream_seq>&types=<csv>
Header: Last-Event-ID: <stream_seq>   （等价于 after，二者都带时以更大的为准）
Accept: text/event-stream
```

- **GET 而非 POST**：iOS 的 `URLSession`/`EventSource` 都能直接流式读；浏览器里 `EventSource` 也能用（同源 Cookie 自动带），需要 Bearer 时仍可用 `fetch` 流读取（复用 `SSEParser`）。
- 帧格式与现有完全一致（`id: <stream_seq>` / `event:` / `data:`），复用一个 `_sse_frame`（`portico_api_v1.py:126`）与 `_sse_headers`（`:132`）。
- 首帧发一条 `stream.ready {session_id, stream_seq, latest_stream_seq}`，让客户端知道起点与"还差多少"。
- 空闲 `: ping` 心跳 15s（与 `stream.sse` 的 `heartbeat_s` 对齐）。
- **一个 `stream_seq` 都没有时**（新会话）从 0 开始，历史靠同端点回放，不需要额外快照接口。
- 保护：`after` 落后太多（比如 > 20000 行）返回 `409 stream_lagging`，让客户端改走 `GET /events` 分页 + `GET /messages` 补齐后再接流（避免一次拉几十万行）。错误体沿用现有 `{error: {code, message, request_id}}`（`src/portico/kernel/errors.py:10`），直接 `raise GatewayError("落后太多", code="stream_lagging", status=409)`，不需要新增异常类。

实现骨架（放在 `plugins/api_v1/portico_api_v1.py` 内，与 `_chat_stream` 平级）：

```python
HEARTBEAT_S = 15.0          # 与 stream.sse 的 heartbeat_s 对齐
CATCHUP_LIMIT = 500         # 每次从库里读的行数
LAG_THRESHOLD = 20_000      # 落后超过这么多行就让客户端改走分页

async def _session_stream(self, request, session_id, after, types) -> StreamingResponse:
    if self.store.get_session(session_id) is None:
        raise NotFound(f"未知会话：{session_id}")
    latest = self.store.latest_stream_seq(session_id)
    if latest - after > LAG_THRESHOLD:
        raise GatewayError("落后太多，请先分页补齐", code="stream_lagging", status=409)

    waiter = self._register_waiter(session_id)   # asyncio.Event
    request_id = new_request_id()

    async def body() -> AsyncIterator[bytes]:
        cursor = after
        try:
            yield _sse_frame(
                "stream.ready",
                {"session_id": session_id, "stream_seq": cursor, "latest_stream_seq": latest},
                event_id=cursor,
            )
            while True:
                rows = self.store.events_after(session_id, after=cursor, limit=CATCHUP_LIMIT, types=types)
                for row in rows:
                    cursor = row["stream_seq"]
                    yield _sse_frame(row["type"], _client_payload(row), event_id=cursor)
                if rows:
                    continue                      # 还有积压就接着读，不睡
                if await request.is_disconnected():
                    return
                # 先注册再查一次：避免「查空 → 通知已发 → 再等待」丢唤醒
                waiter.clear()
                if self.store.latest_stream_seq(session_id) > cursor:
                    continue
                try:
                    await asyncio.wait_for(waiter.wait(), timeout=HEARTBEAT_S)
                except TimeoutError:
                    # 心跳顺便判活：会话被删时日志也一起没了，只能这样发现
                    if self.store.get_session(session_id) is None:
                        yield _sse_frame("session.deleted", {"session_id": session_id}, event_id=cursor)
                        return
                    yield b": ping\n\n"
        finally:
            self._unregister_waiter(session_id, waiter)

    return StreamingResponse(body(), headers=_sse_headers(request_id))
```

要点与坑：

- **等待器按会话注册**（`dict[str, set[asyncio.Event]]`），`append_event` 之后 set 全部；超时发心跳。
- **wait 顺序必须是「clear → 查库 → wait」**：先查空再 clear 会漏掉这中间的写入。上面骨架已经按这个顺序写，实现时别为了"优雅"改回去。
- **绝不把增量事件塞进 per-client 队列**：订阅者永远从库里读，慢客户端只会变慢，不会丢；队列方案在慢客户端上必然积压或丢帧。
- 断开即退出（`request.is_disconnected()` + `finally` 注销等待器），否则 `set` 一堆死 Event 会拖慢每次写入。
- `Content-Type` 由 `_sse_headers` 统一给（`portico_api_v1.py:132` 的字典里已经有 `Content-Type: text/event-stream`），新端点直接复用它即可；不要在 `StreamingResponse` 上再传 `media_type`（Starlette 会补成 `text/event-stream; charset=utf-8`，与现有响应不一致）。
- 反向代理要关缓冲（§8），否则 nginx 会攒满一个 buffer 才吐，心跳也救不了。

线上长这样（`id` 就是 `stream_seq`，客户端直接回填到 `after`）：

```
GET /api/v1/sessions/sess_abc/stream?after=812

id: 812
event: stream.ready
data: {"session_id":"sess_abc","seq":812,"latest":814}

id: 813
event: text.delta
data: {"request_id":"req_1","index":0,"text":"同步"}

id: 814
event: done
data: {"request_id":"req_1","finish_reason":"stop"}

: ping
```

`_client_payload(row)` 怎么做：库里的 `payload_json` 是 `StreamEvent.model_dump(exclude_none=True)`（`portico_api_v1.py:2951`），字段名与客户端无关（比如 `tool_call.delta` 里叫 `text`，而客户端帧叫 `arguments`）。**别手写第二套映射**——把 payload 还原成 `StreamEvent` 再走一遍现成的 `client_frame(ev, context)`（`plugins/stream_sse/portico_stream_sse.py:52`），保证两条通道的字段名永远一致。`context` 里的 `session_id/message_id/generation_id/alias` 从 `turn.context` 那一行取（同一 `turn_id` 的第 0 行）。

### 6.2 通知源

在 `api.v1` 插件里设一个回调，写入后广播：

```python
# api.v1 setup() 里
self.store.on_append = lambda session_id: self._notify_session(session_id)
```

`SessionStore` 增加可选属性（默认 `None`），在 `append_event`（`portico_api_v1_store.py:706`）与 `add_item`（`:339`）末尾各调一次。这样**所有**写入路径（`_record_events`、`_on_llm_completed` 落消息、审批、改名、goal、压缩）自动有通知，不需要逐个改调用点。

并发注意：`_notify_session` 是同步函数，只 `set()` 若干个 `asyncio.Event`（`loop.call_soon_threadsafe` 不需要，因为写入都发生在事件循环线程里）；**不要在回调里 `await`**，`append_event` 是同步 API（`portico_api_v1_store.py:147` 的注释明确要求调用点不得在事务中 await）。

### 6.3 停止生成：补齐 `/chat/stop`

```python
POST /api/v1/chat/stop  {"session_id": "sess_x", "request_id": "req_y"?}
→ 200 {"stopped": true, "turn_id": "...", "requested_by": "device-abc"}
→ 404 没有进行中的生成
```

请求体已经有壳子（`StopRequest{ session_id }`，`portico_api_v1.py:595`），只需加可选的 `request_id` 与 `requested_by`（或从设备令牌/UA 推断）。

机制：

1. `_pending[request_id]` 里加一个 `stop_event: asyncio.Event`（现在放的是 `session_id/message_id/parent_id/turn_id`，`portico_api_v1.py:2865`）。
2. `_chat_stream` 用 `asyncio.wait([anext_task, stop_task], return_when=FIRST_COMPLETED)` 交替推进：`anext` 完成就照旧落库 + yield；`stop_event` 先就绪就 `await events.aclose()`（`_sse_body` 的 `finally` 已有这套关闭逻辑，`:3102`），补一条 `turn.cancelled` 事件，再让管线自己走完 `finally`（`pipeline.py:1200` 起的收尾会写 `status=cancelled`、发 `turn.end`、触发 `_finalize` 记账）。
   - 注意 `anext_task` 被取消时要把异常吞掉并 `aclose()`，否则上游 HTTP 连接会泄漏；这正是现有 `_sse_body` 在做的事，改成显式 stop 时别丢掉。
3. `/chat/stop` 只做两件事：在 `_pending` 里按 `session_id` 找到进行中的 `request_id` → `set()` 那个 Event → 返回 200。**不要跨请求 `task.cancel()`**：那会绕过 `finally` 里的 `_finalize`（`pipeline.py:1200` 之后用 `kernel.track(asyncio.create_task(...))` 收尾）导致 token 没记账、消息状态不对。
4. 所有订阅者通过 `turn.cancelled` + `done(finish_reason=cancelled)` 得知结束；发起端 UI 显示"已停止（来自 iPhone）"，靠事件里的 `requested_by` 区分是谁点的。

同时把 `pipeline.py:1201` 的"取消即 `pause_on_cancel`"语义保留：真正的中断（HTTP 断开）仍按取消处理，主动 `/chat/stop` 走 event 路径，二者都以 `finish_reason="cancelled"` 落库。

### 6.4 增量读接口

| 接口 | 改动 | 用途 |
|---|---|---|
| `GET /sessions/{id}/events` | 新增 `after`（stream_seq 数值）与 `after_seq` 兼容分支 | 追赶积压、轨迹页 |
| `GET /sessions/{id}/messages` | 新增 `after_seq=<int>`（升序取新消息），与现有 `cursor`/`before` 并存 | 同步新消息，不改存量语义 |
| `GET /sessions/{id}/turns` | 不变 | 轮次索引 |
| `GET /tool-approvals?status=pending` | 不变 | 兜底（流断了也能看到待审批） |

`list_events` 现在按 `created_at, seq, id` 排序（`portico_api_v1_store.py:763`）；加了 `stream_seq` 之后**同步通道一律按 `stream_seq` 排序**，旧接口保持原样以免影响轨迹页（`TrajectoryView.tsx` 依赖当前顺序）。

⚠️ 还有一个容易踩的坑：`list_events` 返回前会把 `payload` 过一遍 `_brief_value(...)` 截断（`portico_api_v1_store.py:769`，轨迹页只需要摘要）。**同步通道不能复用它**，必须走新的 `events_after()` 拿原样 `payload`，否则 `text.delta` 的正文会被截断成半句话。

新增的三个 store 方法（都很薄，纯 SELECT）：

```python
def latest_stream_seq(self, session_id: str) -> int:
    row = self._conn.execute(
        "SELECT COALESCE(MAX(stream_seq), 0) FROM session_events WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return int(row[0])

def events_after(self, session_id: str, *, after: int, limit: int = 500,
                 types: list[str] | None = None) -> list[dict[str, Any]]:
    """按 stream_seq 升序取游标之后的事件；payload 原样返回（不要 _brief_value）。"""
    sql = "SELECT * FROM session_events WHERE session_id = ? AND stream_seq > ?"
    params: list[Any] = [session_id, after]
    if types:
        sql += f" AND type IN ({','.join('?' for _ in types)})"
        params.extend(types)
    sql += " ORDER BY stream_seq ASC LIMIT ?"
    params.append(limit)
    return [_event_dict(row) for row in self._conn.execute(sql, params).fetchall()]

def turn_context(self, session_id: str, turn_id: str) -> dict[str, Any]:
    """取该轮的 turn.context（seq=0），供 client_frame 还原 alias/message_id。"""
```

`_event_dict`（`portico_api_v1_store.py:114`）现在没有 `stream_seq`，**要顺手补一行**（`"stream_seq": int(row["stream_seq"])`），否则 `events_after` 返回的行里没有游标可推进。查询走新建的 `idx_session_events_stream(session_id, stream_seq)`，天然覆盖 `WHERE session_id=? AND stream_seq>? ORDER BY stream_seq`。

### 6.5 单写者与控制权

- 已有 `ConcurrencyGate`（`pipeline.py:108`）对同会话第二次生成返回 409「同一会话同时只允许一个生成」→ 同步层把它翻译成 UI 文案：「桌面端正在生成，先停止或等它结束」。
- **接管（takeover）**：`POST /chat/stop` 成功后客户端可立即发新请求；不做"抢占即自动停"，避免误杀。
- 审批：`decide_approval` 已经是「同决定幂等、不同决定 409」（`portico_tool_runtime.py:520`）。同步层只需在成功后落一条 `approval.decided` 事件，其他端收到即关闭卡片；409 直接展示「已被另一台设备处理」。
- 改名/模型切换：后写者胜（LWW），靠 `session.updated` 广播；不做冲突合并。

### 6.6 审批与"挂起轮"的归属（最容易翻车的地方）

现状链路（必须原样理解，别自己发明）：

1. 工具需要确认时，管线发出 `tool.approval_required` 并把这一轮停在 `phase.suspended`（`pipeline.py:818` 发事件、`:842` 置 `phase.suspended`），本轮以 `finish_reason="tool_calls"` 结束（`pipeline.py:1212`）——**SSE 流到这里就断了，连接正常关闭**。
2. 用户批准后，客户端**重新 POST `/api/v1/chat/stream`**，body 里带 `tool_decisions: {call_id: "approve"}` 且**不能再带 `items`**（否则 `InvalidRequest`，`portico_api_v1.py:2677`）。服务端先 `decide_approval(...)`（`:2683`），再跳过首轮模型调用直接执行工具（`metadata["tool_resume"]=True`，`:2743`）。
3. 因此"批准"这个动作**不是一个幂等的状态更新，而是一次新的生成请求**，它有自己的 `request_id` 与 `generation_id`。

多端下必须遵守的规则：

- **只有一台设备执行 resume POST**。这是本方案最需要写清楚的一条，因为现有接口**没有**天然的仲裁点：
  - 审批端点 `POST /sessions/{id}/tool-approvals/{call_id}`（`portico_api_v1.py:2543`）对**相同决定是幂等的**（`tool_runtime.py:534-535`：`approval.decision == decision` 直接返回原记录），所以两端同时点「批准」都会拿到 200——它**不能**用来抢锁。
  - 真正的仲裁靠 resume POST 撞上 `ConcurrencyGate`（`pipeline.py:108`）：第一个请求占住会话锁跑工具，第二个立刻 409「同一会话同时只允许一个生成」。**但这个窗口很窄**，两端几乎同时发仍可能都进到管线（先到者可能已经跑完并释放锁，然后第二个又跑一遍工具——同一个 `bash` 执行两次是真事故）。
  - 因此**新增一个显式的抢占语义**（推荐做法，成本很低）：resume 前先 `POST /chat/resume-claim {session_id, call_id}`，服务端在 `_pending`/一张小表里做「同一 `call_id` 只允许一次 resume」的原子占位，成功者拿到 `claim_token` 并随 resume 请求带回；失败者返回 `409 already_claimed`，客户端直接关卡片。没有这一步就依赖 ConcurrencyGate，属于"大概率对"而不是"保证对"。
- **未声明决定就发 resume 是禁止的**：resume 请求里虽然也带 `tool_decisions`，但它同样只调用幂等的 `decide_approval`，不是仲裁点。
- 另一端只**观察** `approval.decided` 事件（§5.3）关闭卡片，并**等待**后续 `message.appended` / 新一轮 `session.started` 出现，不要自己发 resume。
- `decide_approval` 对"不同决定"才 409（`tool_runtime.py:536`）；两端一个点批一个点拒时，先到者赢，后到者展示「已被另一台设备处理」。
- 现有 Web 端已经是「先审批、再 resume」两步（`web/src/features/chat/useChatStream.ts:158` 的 `decideTool`），并用「本端在跑的请求集合」（`useChatStream` 的 `runsRef`，现按会话分桶）做了**单标签页**的 single-flight；这个守卫跨设备无效，正是上面要补 `claim` 的原因。多端场景下 `claim` 抢不到时只关卡片、不重置流状态（另一端还会继续推事件过来）。
- `tool.approval_required` 必须广播（现在它已经落库了，`session_events` 里能读到），否则另一台设备不知道有卡在等确认。
- `approval.decided` 只在**状态真的从 `pending` 变过去**时落一条：`decide_approval` 的幂等分支（同决定重复提交）直接返回、不改状态（`tool_runtime.py:534-535`），那里不该再发事件，否则同一张卡片会被"关闭"两次。
- 超时/放弃：`close_approval`（`tool_runtime.py:542`）已有，用于会话结束或用户取消时清理悬挂记录；同步层在 `turn.cancelled` 之后调用它，避免另一端永远看到一张点不动的卡片。

## 7. 客户端

### 7.1 Web（`web/src`）

新增文件：

| 文件 | 内容 |
|---|---|
| `web/src/api/sessionStream.ts` | `subscribeSession({sessionId, cursor, signal, onEvent})`：`fetch` + `SSEParser`（复用 `web/src/api/sse.ts:40`），自动带 `after`/`Last-Event-ID`，指数退避 + 抖动（1s→30s 上限），`document.visibilityState === 'hidden'` 时主动断开 |
| `web/src/features/chat/useSessionSync.ts` | React hook：管理游标持久化（`localStorage`）、把事件折叠进 `streamReducer`、把 `message.appended` 转成 `queryClient.invalidateQueries(['messages', sid])` 或直接 `setQueryData` 追加 |
| `web/src/features/chat/syncFold.ts` | 纯函数：`foldSyncEvent(state, event)`，与现有 `streamReducer.ts` 同风格，便于单测 |

接入点（`ChatPage.tsx`）：

- 打开会话即订阅（`enabled: Boolean(activeSessionId)`）。
- 生成中的客户端：**渲染仍然只吃自己 `/chat/stream` 的帧**，同步通道对它**只用来补消息与状态**（避免同一段正文被折叠两次）。判据用 `payload.request_id`：等于本地这一轮的 `request_id` 就跳过正文/工具增量，只处理 `message.appended`、审批、会话级事件。注意 `generation_id` 是 `${session_id}:${request_id}` 拼的（`portico_api_v1.py:2671`），不是纯 `request_id`，别拿错字段比较。
- P3 之后可翻转：所有端（含发起端）只吃同步通道，`/chat/stream` 退化为"提交 + 回执"，这样只有一条渲染路径（这一步依赖生成与连接解耦，见 §7.3 阶段二）。
- **流式状态按会话分桶**（`web/src/features/chat/streamStore.ts`）：`{ [sessionId]: StreamState }`，界面只用 `streamForSession(store, activeSessionId)` 取自己那一桶。发请求时就把会话归属钉在桶键上（新会话落库前用 `PENDING_KEY`，收到 `session.started` 后整桶迁移），所以 A 正在生成时切到 B，B 看到的是空状态；同步通道的 `dispatchEvent(event, sessionId)` 也带上订阅建立时的会话 id，切换瞬间在途的帧不会写进新会话。
- 现有 3–5s 轮询保留为兜底（`ChatPage.tsx:195/300`），但间隔放宽到 30s，等新通道稳定后逐个删。

移动 Web（iPhone Safari）注意：

- 后台约 5s 即被系统挂起、TCP 被丢；**不能假设连接存活**，靠 `visibilitychange` 回前台 + 游标补齐。
- 不要在 `Service Worker` 里消费流（Safari 跨 `postMessage` 传递 `ReadableStream` 有坑）。
- 若用 `EventSource`，无法带自定义头 → 依赖同源 Cookie；需要 Bearer 时改用 `fetch` 流。

### 7.2 iOS 原生

| 主题 | 做法 |
|---|---|
| 传输 | `URLSession.bytes(for:)` 读 SSE（可带 `Authorization`），**不要**把 token 放查询串（会进访问日志） |
| 解析 | 自己实现增量行解析：`\n\n` 分帧、忽略 `:` 注释、多行 `data:` 拼接（与 `web/src/api/sse.ts` 同规范） |
| 游标 | `UserDefaults` 存 `{session_id: stream_seq}`；进入会话先 `GET /stream?after=N` |
| 后台 | `applicationDidEnterBackground` → 断开并记录游标；回前台重连补齐。`BGAppRefreshTask` 仅用于"生成结束时刷新角标"，不保活长连接 |
| 终止语义 | 客户端断开 ≠ 用户取消（见 §7.3） |
| 审批 | 收到 `tool.approval_required` 发本地通知；点通知进会话卡片 |
| 折叠 | 迁移 `text.delta` 拼接时要按 `stream_seq` 去重、按序应用；`done`/`turn.end` 之后丢弃迟到增量 |

**iOS 上必须承认的平台事实（外部资料，非本项目结论）**

- 后台标签页/锁屏时 WebKit 会挂起页面并掐掉 TCP，长连接几乎必然失效；因此"后台实时"不存在，只有"回前台补齐"。参考：[server-sent-events.com 的移动端后台处理](https://www.server-sent-events.com/frontend-consumption-client-patterns/mobile-background-tab-handling)。
- Safari 的 `ReadableStream` 不支持 `for await` 异步迭代，且流可能"干净地结束"而不报错——把断流当成正常结束而不是异常，是 iOS 上必须的写法。参考：[开发者笔记](https://www.linkedin.com/posts/zhang-zeyu_fyi-safari-doesnt-support-async-iteration-activity-7471333769854181376-5hXP)、[opencode #10721](https://github.com/anomalyco/opencode/issues/10721)、[Stack Overflow](http://stackoverflow.com/questions/79929979/javascript-fetch-stream-not-working-on-ios)。
- 结论：**重连 + 游标补齐必须是主路径**，不是异常处理分支。现有 Web 端 `streamChatWithResume` 只重连一次（`web/src/api/stream.ts:105`），在 iOS 上不够。

### 7.3 必须改的一个语义：断线不取消

现在客户端断开 → 服务端取消上游并落库 `cancelled`（`_sse_body` `:3102` + 测试 `test_client_disconnect_cancels_upstream`）。在单端时代这是对的（省 token），**多端时代是致命的**：手机切后台 5 秒，桌面端的生成就被整轮掐死。

改法（分阶段，避免一次性翻车）：

1. **阶段一**：只有当会话存在活跃同步订阅者（或显式 `X-Portico-Keepalive: 1`）时，断开**不**取消，改为"继续生成，事件照常落库，等订阅者回来看"。判定：`self._session_subscribers.get(session_id)` 非空。
2. **阶段二**：生成的生命周期与 HTTP 连接解耦——`_chat_stream` 把管线跑在后台任务里写日志，HTTP 响应只是"订阅同一个日志"的一个读者。这一步较大，放到 P3。
3. 显式取消统一走 `/chat/stop`（§6.3），语义清晰可审计（带 `requested_by`）。

## 8. 鉴权与接入

- 现状：`AuthMiddleware` 只认 Cookie（`src/portico/kernel/auth.py:111`，取 Cookie 的 `_cookie_value` 在 `:90`），`/api/` 全部拦截，白名单是 `/health`、`/auth/*`（`:23`）。
- 原生客户端用 Cookie 也可以（`HTTPCookieStorage` 存登录返回的 Cookie），但更干净的是**设备令牌**：
  - `POST /api/v1/auth/device-token`（要求已登录或本机回环）→ `{token, expires_at}`，签名复用 `issue_session` 的 HMAC 方案（`:60`），载荷加 `device_id`；
  - `AuthMiddleware` 增加分支：读取 `Authorization: Bearer <token>`，与 Cookie 等价校验（不新增密码学，只是多一个入口）；
  - 令牌可单独吊销：把 `device_id + expiry` 写进 `data/` 下的小表（或复用 settings 文件），改密码时整体失效（现有行为）。
- `_require_local_origin`（`portico_api_v1.py:187`）只管"写设置/带凭证的请求"；**同步流与 `/chat/stop` 不调用它**，但要求已登录。已登录时该函数本来也放行（`auth_enabled() and is_authenticated`），iOS 无影响。
- 反向代理（公网部署）必须：

```nginx
location /api/v1/sessions/ {
    proxy_http_version 1.1;
    proxy_set_header Connection "";
    proxy_buffering off;          # 关键：否则 SSE 被攒着不发
    proxy_cache off;
    proxy_read_timeout 3600s;
    chunked_transfer_encoding on;
}
```

- HTTPS 必须（`PORTICO_AUTH_COOKIE_SECURE=1`；Bearer 走明文等于泄露）。

## 9. 一致性与容错清单

| 场景 | 期望行为 |
|---|---|
| 两端同时发消息 | 后到者 409「另一台设备正在生成」，UI 提供「停止并发送」 |
| 一端断网 10 分钟后回来 | 带旧游标重连，从库补齐；若落后过多 → `409 stream_lagging` → 分页补齐后接流 |
| 服务重启 | 内存缓冲丢失但库在，游标照常工作；`stream.ready` 里 `latest_stream_seq` 让客户端自检 |
| 同一事件重复投递 | 客户端按 `stream_seq <= cursor` 丢弃 |
| 事件乱序 | 服务端按 `stream_seq` 升序发送，客户端仍做单调校验（防御） |
| 两端同时点审批 | 一方成功、另一方 409；`approval.decided` 广播让卡片同步关闭 |
| 一端停止生成 | `turn.cancelled` + `done(finish_reason=cancelled)`；会话库里那条助手消息 `status=cancelled` |
| 会话被删 | 订阅者靠判活（`get_session` 返回 `None`）合成 `session.deleted` 退出；客户端回列表（后续请求 `404` 兜底） |
| 慢客户端 | 只影响自己（读库有 limit），不影响生成 |
| 心跳丢失被中间设备掐断 | 客户端 `stream.ready` 缺失/超时 → 重连（3 次内不提示，之后显示「连接不稳定」） |
| `tool_call` 与 `tool_result` 配对 | 同步只追加、不重排；客户端合并时按 `call_id` 归位，绝不拆对 |

## 10. 里程碑与工作量

| 阶段 | 内容 | 交付物 | 估时 |
|---|---|---|---|
| **P0** 日志游标 | 迁移 009 + `append_event` 取号 + `events_after` + 单测 | `portico_api_v1_store.py`、`migrations/009_*.sql` | 1 天 |
| **P0** 扇出通道 | `GET /sessions/{id}/stream`、notify/pull、心跳、`stream.ready`、`stream_lagging` | `portico_api_v1.py` 新方法 + `tests/plugins/api_v1/test_api_v1_sync.py` | 2 天 |
| **P0** 停止生成 | `/chat/stop` + `stop_event` + `turn.cancelled` | 同上 | 1.5 天 |
| **P0** resume 仲裁 | `POST /chat/resume-claim`（同 `call_id` 只允许一次 resume）+ `resume.claimed` 事件 | 同上 | 1 天 |
| **P0** 状态事件 | `message.appended` / `session.updated` / `approval.decided` / `session.deleted` / `goal.updated` | 各写入点 + 单测 | 1.5 天 |
| **P1** Web 跟读 | `sessionStream.ts`、`useSessionSync.ts`、`syncFold.ts`、ChatPage 接入、后台/断线策略 | `web/src/api`、`web/src/features/chat` | 2.5 天 |
| **P1** 断线不取消 | 阶段一（有订阅者则保活） | `_sse_body` + `_record_events` | 1 天 |
| **P2** iOS 客户端 | 设备令牌 + SSE 客户端 + 游标持久化 + 前后台 | 独立 app 工程（仓库外） | 4–6 天 |
| **P3** 解耦生成与连接 | 生成跑后台任务、HTTP 只是读者；`format=snapshot`（服务端折叠当前轮） | `_chat_stream` 重构 | 3 天 |
| **P4** 可选 | 在线状态（presence）、APNs 离线提醒、会话列表全局流 | — | 按需 |

**合计**：后端 P0 ≈ 7 天，Web P1 ≈ 3.5 天。

## 11. 测试计划

**pytest（`tests/plugins/api_v1/test_api_v1_sync.py` 新增）**

1. `stream_seq` 单调且连续：同一会话两次生成 + 审批事件后，`stream_seq` 严格递增无空洞。
2. 两个订阅者同时连 `GET /stream`：都能收到同一批帧，`id` 完全一致。
3. 订阅者中途断开再按 `after` 重连：只收到缺失的那一段（无重复、无遗漏）。
4. 订阅慢（人为 sleep）不影响生成：另一会话生成照常完成，`session_events` 行数正确。
5. `/chat/stop` 停止后：收到 `turn.cancelled` + `done(cancelled)`，库里助手消息 `status=cancelled`，上游生成器被关闭（假 LLM 客户端 `closed` 为真）。
6. 停止后另一端仍能按游标补齐到 `turn.cancelled`。
7. `stream_lagging`：`after` 落后超过阈值时返回 409 且带 `latest_stream_seq`。
8. 审批幂等：同一 `call_id` 连续两次 `approve` → 都返回 200，但 `approval.decided` 只落一条（客户端不会重复关卡片）。
9. 有订阅者时客户端断开，生成**不**被取消（阶段一语义），落库 `status=completed`。
10. 会话删除后订阅者**在一个心跳周期内**收到合成的 `session.deleted` 并退出（`get_session` 判活），不留死连接。
11. resume 仲裁：同一 `call_id` 两次 `POST /chat/resume-claim` → 一次 200、一次 `409 already_claimed`；假 LLM 的工具执行计数只 +1（防"同一个 bash 跑两次"）。
12. 两端同时点审批（一个 approve 一个 deny）：先到者 200、后到者 409，`approval.decided` 只出现一次。

**vitest**

- `syncFold.test.ts`：乱序/重复 `stream_seq` 幂等；`text.delta` 拼接；`done` 后丢弃迟到增量。
- `sessionStream.test.ts`：SSE 分帧（复用 `sse.test.ts` 用例）、退避节奏、`visibilitychange` 断开。

**Playwright（`web/e2e/session-sync.spec.ts`）**

- 两个 context 打开同一会话：A 发问 → B 无需刷新看到流式正文与工具卡。
- B 点审批 → A 的卡片同步关闭并继续流。
- A 停止 → B 显示「已停止」。
- B 断网（`context.setOffline(true)`）30s 后恢复 → 消息补齐、无重复气泡。

**真机**：iPhone 15 Safari 与 iOS app：切后台 30s / 锁屏 / 网络从 Wi-Fi 切 4G，回来后正文完整、无重影。

## 12. 风险与取舍

| 风险 | 影响 | 缓解 |
|---|---|---|
| `stream_seq` 取号在事务内 `MAX+1` | 多进程部署会撞唯一索引 | 当前 `workers=1`（`cli.py:52`）；若将来多 worker，改为 `BEGIN IMMEDIATE` + 冲突重试，或换 `session_log` 表用 SQLite 自增列 |
| 每次追加都做一次 `MAX()` 查询 | 写入放大 | `(session_id, stream_seq)` 唯一索引可直接走索引；本地实测 2 万行会话上单次取号均值 0.011ms（Python `sqlite3`，2000 次采样），相对一次 SSE 帧的网络开销可忽略 |
| 回放大轮次成本高（数千 `text.delta`） | 新端首屏慢 | P3 加 `format=snapshot`（服务端折叠当前轮正文）；本期先用 limit 500 分页 |
| 两条通道并存（`/chat/stream` + `/stream`） | 客户端可能双写 | 发起端按 `request_id` 丢弃同步通道里属于自己那一轮的事件；P3 后统一到单通道 |
| 改"断线不取消" | 忘记关的标签页会一直烧 token | 保活仅在有同步订阅者时生效，且会话级并发锁仍为 1；加"最长生成时长"上限 |
| Bearer 令牌被窃 | 全权访问 | 短期令牌 + 改密码整体失效 + 仅 HTTPS；不做 refresh 链 |
| iOS 后台无长连接 | 不能"实时"收到审批 | 用本地通知 + 前台补齐；真正离线推送留 P4 |

## 13. 与现有文档的关系

- 设计基线：`docs/design/portico-design-v2.0.html`（传输层与事件模型）
- 会话数据与轮次：`docs/turn-navigation-plan.md`（`turn_id` 同源投影）
- 登录：`docs/auth.md`（本方案 §8 在其上扩展设备令牌）
- 部署与反代：`docs/docker.md`（本方案 §8 补 SSE 相关 `proxy_*` 项）
- 成本治理：`docs/token-cost.md`（保活策略会影响单轮预算的观察口径）

## 14. 未做事项与待确认问题

**本期不做（明确划界）**

- 消息编辑/删除/重生成的多端一致性（会话 append-only，没有"撤回"语义）。
- 跨会话的全局事件流（会话列表仍靠 30s 轮询，`ChatPage.tsx:171` 的 health、`:140` 的 goal 同）。
- 服务端折叠快照（`format=snapshot`）：P3 才做，本期新端首屏靠分页 + 折叠本地完成。
- 离线推送（APNs）：需要开发者账号，且只能做"有结果了"的提醒，不传正文。
- iOS 原生 App 本体：本仓库只有 Web（`plugins/web_static`），App 是独立工程，本方案只定协议。

**需要产品决策**

1. **保活默认开还是关？** 阶段一"有订阅者则不取消"会让忘记关的标签页继续烧 token。建议默认开，但加"单轮最长时长"上限（例如 30 分钟），到点按 `budget` 语义收尾而不是当失败。
2. **`/chat/stop` 的权限**：任意已登录设备都能停，还是只有发起端能停？建议任意能停（多端场景下"手机发现发错了想撤"是真实需求），但事件里带 `requested_by` 便于追责。
3. **iOS 是否接受"后台不实时"？** 锁屏后只能靠通知 + 回前台补齐，如果有"必须实时看进度"的需求才需要 P4。
4. **`stream_seq` 落后阈值**取多少（草案 20000 行）：按最坏情况（一轮 3000 个 delta × 6 轮）估算，20000 大约覆盖 1–2 个长会话的积压。

**已知的技术债（与本方案相关）**

- `_sse_headers` 给的 `Content-Type` 是 `text/event-stream`（无 `charset`），而 Starlette 的 `media_type=` 会补成 `text/event-stream; charset=utf-8`；两处混用会让代理/客户端缓存规则不一致，实现时统一走 `_sse_headers`。
- 轮询兜底逻辑分散在 `ChatPage.tsx` 的 5 处 `refetchInterval`（`:140/:171/:195/:202/:300`，其中 4 处是 5s 级），新通道落地后需要逐个收敛，否则会出现"流 + 轮询"双重刷新。
- 事件总线的 `publish` 是异常隔离的（`src/portico/kernel/events.py:45`），但本方案的通知走 store 回调，**没有**隔离层——`_notify_session` 里必须自己 try/except，否则一次唤醒失败会让整轮生成抛错落库失败。

## 0. 实现进度（2026-12-14）

| 项 | 状态 | 位置 |
|---|---|---|
| 迁移 010：`session_events.stream_seq` + 回填 + 唯一索引 | ✅ | `plugins/api_v1/migrations/010_session_stream_seq.sql` |
| `append_event` 事务内取号 + 写入后通知（`store.on_append`） | ✅ | `portico_api_v1_store.py` `append_event` / `_notify` |
| 状态事件（`turn.cancelled` / `resume.claimed` …）落在合成轮次 `state` | ✅ | `store.append_state_event` |
| `GET /sessions/{id}/stream?after=&types=&once=` | ✅ | 多端订阅；`Last-Event-ID` 与 `after` 等价取大；落后超 2 万行返回 `stream_lagging`；15s 心跳并顺带判活（`session.deleted`） |
| `GET /sessions/{id}/messages?after_seq=` | ✅ | 增量补消息 |
| `GET /sessions/{id}/status` 带 `latest_stream_seq` / `message_count` / `last_turn_id` | ✅ | 客户端订阅起点与「后台轮次已结束」的判据 |
| `POST /chat/stop`（真取消 + `turn.cancelled` 状态事件 + `requested_by`） | ✅ | 取消承载那一轮的 task；订阅端据此收尾 |
| `POST /chat/resume-claim`（同一 `call_id` 只允许一台设备 resume） | ✅ | 抢不到返回 409 `already_claimed` 语义 |
| Web：`sessionStream.ts` / `useSessionSync.ts` / `syncFold.ts`，ChatPage 订阅 + 30s 兜底轮询 | ✅ | 另一台设备的正文实时折叠进同一个 reducer |
| 收件箱（DSH inbox）：忙时排队 + 网关自己派发 | ✅ | 见 v0.1.75 / v0.1.76 |

**仍未做（后续）**：

1. iOS 原生客户端（§7.2）：传输/解析/游标规则已经由服务端与 Web 端验证，剩下是 `URLSession.bytes(for:)` 的实现与后台挂起处理。
2. 实时推送轨迹事件（`step.tick`）：现在轨迹仍是轮末批量落库，订阅端看不到步骤级进度。
3. `resume` 请求强制携带 `claim_token`：目前抢占是「先到先得登记」，resume 本身还没校验 token（下一版收紧）。
4. APNs 离线推送（§10）。

## 0.1 实现进度（2026-12-15）：生成与连接解耦

对应本方案 §阶段二「生成的生命周期与 HTTP 连接解耦」，由用户拍板：不设 orphan TTL、掉线后禁用帧缓冲只落盘、掉线预算自己配（0=不限制）。

| 项 | 状态 | 位置 |
|---|---|---|
| 后台 pump 承载生成；响应体只是读者，断连只 detach 不取消 | ✅ | `portico_api_v1.py` `_TurnStream` / `_pump` / `body` |
| 无读者时不缓冲（只落盘）；慢读者 >1024 帧踢掉，改走同步流 | ✅ | `_TurnStream.fanout`；编码器 `set_buffering(False)` |
| `/status` 增加 `detached` / `running_generation_id` / `running_turn_start_seq` | ✅ | 会话状态端点 |
| 生成中 `resume` 接回活流（回放 + 后续帧），不再是快照 | ✅ | `_resume` |
| 掉线预算（`detached_max_turn_input_tokens` / `detached_max_turn_cost`，0=不额外限制） | ✅ | `pipeline._budget_gate` + `turn_budget` 能力 + 设置页 |
| 启动对账：有 `turn.context` 无 `turn.end` → assistant(interrupted) + turn.end(interrupted) | ✅ | `_reconcile_interrupted` |
| Web：hidden 主动 detach 不报错；visible 查 status，running 按轮重放、结束则刷新收尾 | ✅ | `useChatStream` / `useSessionSync` / `ChatPage` |

复盘与后续（P1 停滞看门狗、步骤级事件、提示词规则、事件保留）见
`docs/postmortem-2026-12-15-stalled-turn.md`。
