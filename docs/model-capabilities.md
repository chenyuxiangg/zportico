# 型号能力表：上下文窗口、输出上限、思考强度档位

这份文档记的是「每个型号能做什么」的能力数据，以及它从哪来、怎么核对、
怎么覆盖。代码在 `src/portico/kernel/model_caps.py`，界面上的档位选择器在
`web/src/features/chat/EffortMenu.tsx`。

## 为什么要有这张表

网关原来只有两种窗口来源：部署自己写的 `caps.context_window`，或兜底值
128000。线上那次事故（`sess_f6c347397d884918`）里的方舟型号
`volcengine/deepseek-v4-1-flash-261017` 两者都没有，于是 38.7 万 token 的
请求被当成超窗三倍，20 字的任务指令被压缩砍到只剩 3 个字
（见 `docs/postmortem-2026-12-15-attachment-instruction-truncated.md`）。

同一个型号还有第二个问题：思考强度没法调。网关有 `params.reasoning_effort`
这个字段，但没有地方告诉用户「这个型号支持哪几档」，也没有地方拦着
「给不支持档位的型号发一个厂商不认的值」。

## 表里有什么

每个型号一条记录：

| 字段 | 含义 |
| --- | --- |
| `context_window` | 上下文窗口（token） |
| `compaction_window` | 压缩压力窗口（token）：真实窗口很大、但长上下文质量会下降时的保守压缩阈值；`None` = 跟 `context_window` 一致 |
| `degradation_token` | 退化点 D（token）：实测开始退化的输入大小；flash 默认 85,000，`None` = 未标定，按 `min(0.6×window, 120,000)` 兜底 |
| `max_output_tokens` | 最大输出（token） |
| `reasoning_efforts` | 支持的思考强度档位，从低到高 |
| `default_reasoning_effort` | 厂商默认档位（只展示，不主动发） |
| `thinking` | 思考模式：`always` 强制思考 / `optional` 可开可关 / `off` 不支持 |
| `source` | 数据出处 |

查表顺序：精确的 `provider/model` → 去掉快照后缀再查 → 跨厂商同名条目。
厂商名会归一（`zhipu`/`zhipuai` → `zai`，`kimi` → `moonshot`）。

## 档位与思考开关（各厂商口径）

| 厂商 | 档位 | 关思考 | 出处 |
| --- | --- | --- | --- |
| MiniMax M4 / M4-Highspeed / M3.1-Flash | low、medium、high、xhigh、max（默认 max） | **不支持**（强制思考） | platform.minimax.io/docs/guides/text-models-matrix |
| MiniMax M3 | 无档位（官方写「no depth tuning」） | 支持 | 同上 |
| MiniMax DeepSeek-Flash（第三方） | low～max（默认 high） | 支持 | 同上 |
| DeepSeek 官方（chat / flash / v4-pro） | low、high、max（默认 high） | 支持 | api-docs.deepseek.com/guides/thinking_mode |
| Kimi k3 / k3.1-pro / kimi-latest | low、medium、high、xhigh、max | 支持 | 线上实测 |
| Kimi k2.6 | 同上 | 支持 | 线上实测 |
| Kimi k2.7-code(+highspeed) | 同上 | **不支持**（只允许 `type=enabled`） | 线上实测（400） |
| 智谱 GLM-5.4 / 5.3 / 5.3-Flash / 5.3-FlashX / 5.3-FlashX-Legal | max、high、low（默认 max） | **不支持**（GLM-5.3-FlashX 系列是实测结论，文档没写） | docs.bigmodel.cn/cn/guide/capabilities/thinking + 线上实测 |
| 智谱 GLM-5.2 | max、high（默认 max） | 支持 | 同上 |
| 智谱 GLM-5.1 / 5 / 5-Turbo / 5v-Turbo / 4.6 / 4.6V / 4.5 | 无档位（`reasoning_effort` 仅 5.2 及以上支持） | 支持（自动判断） | 同上 |
| 智谱 GLM-4.7 / 4.7-Flash / 4.7-FlashX / 4.5V | 无档位 | **不支持**（强制思考） | 同上 |
| 智谱 GLM-4 / 4-Air / 4-Plus / 4-Flash / 4V 全家 | 无档位 | 不支持思考 | 同上 |
| 方舟 deepseek-v4-1-flash(+1214/economy) | low、high、max | 支持 | volcengine.com/docs/ark/deepseek-v4-1-flash + 线上实测 |

两处容易踩的坑：

1. **DeepSeek 的 `thinking` 必须放 `extra_body`**（官方文档原话），顶层传会被
   OpenAI SDK 拒掉。
2. **智谱 GLM-5.2 的档位是「映射后」的档位**：官方写 `low`/`medium` 会映射成
   `high`、`xhigh` 映射成 `max`、`none`/`minimal` 是放弃思考。所以表里只列
   `max`、`high` 两个真档位——列 `medium` 会让人以为它和 `high` 不是一回事。

## 出网参数：为什么一律走 extra_body

LiteLLM 按厂商白名单过滤顶层参数。线上回显探针（起一个本地回显服务器接住
LiteLLM 的出网请求，直接看 body）实测：

| 厂商/型号 | 顶层 `reasoning_effort` | 顶层 `thinking` | `extra_body` |
| --- | --- | --- | --- |
| minimax/MiniMax-M4、M3.1-Flash、M3 | 透传 | 透传 | 透传 |
| minimax/DeepSeek-Flash | **LiteLLM 直接拒** | **LiteLLM 直接拒** | 透传 |
| deepseek/* | 透传（并自动补 `thinking:{type:enabled}`） | 透传 | 透传 |
| moonshot/kimi-* | 透传 | **LiteLLM 直接拒** | 透传 |
| zai/glm-5.2、glm-4.7 | 透传 | 透传 | 透传 |
| zai/glm-5.4、glm-4.5 | **LiteLLM 直接拒** | **LiteLLM 直接拒** | 透传 |
| volcengine/* | **LiteLLM 直接拒** | 透传 | 透传 |

顶层发参数的后果不是报错，而是**有的厂商收不到**——用户以为在高强度档位上
跑，厂商那边按默认档处理。所以网关把档位一律放进 `extra_body`：

- 档位 → `{"reasoning_effort": "<档位>"}`
- 关思考 → `{"thinking": {"type": "disabled"}}`

（MiniMax 的报错原文把两者当成一回事：`thinking.type="disabled" (including
reasoning.effort=none) is not allowed`。）

## 档位发出去之后

网关在三个地方用同一套规则（`portico.kernel.model_caps`）：

1. **路由**：`ChatPipeline._route` 把档位当路由条件——别名里排在前面的型号
   不支持这一档时，自动退到支持它的那个；一个都不支持就报 400。
2. **接口预检**：`api_v1._check_reasoning_effort` 在进流之前就报 400（流内
   报错的话 HTTP 已经是 200，用户只能从「生成失败」里猜原因）。
3. **出网**：`llm_litellm` 把档位翻译成 `extra_body`。

**未知型号一律拒绝**：没有登记能力的型号，带档位的请求直接 400，而不是把参数
发过去让厂商自己忽略。登记方式是在 `models.yaml` 顶层写 `model_caps`：

```yaml
model_caps:
  zhipu/glm-5.4:
    context_window: 1000000
    max_output_tokens: 131072
    reasoning_efforts: [max, high, low]
    default_reasoning_effort: max
    thinking: always
```

优先级：**部署自己写的 `caps` > `model_caps` 段 > `context_windows` 段（只管
窗口）> 内置表**。显式配置永远压过内置表。

## 界面

模型按钮旁边有一枚档位按钮，只列当前型号支持的档位：

- 「默认」= 不发参数，让厂商用它自己的默认档；
- 各档位按厂商口径从低到高；
- 「关闭思考」只在可关思考的型号上出现（M4、GLM-5.4/5.3/5.3-Flash、
  GLM-4.7、Kimi k2.7-code 没有这一项）。

型号换了以后原来那个档位可能已经不支持，这时自动退回「默认」，不会带着非法
档位发请求（后端也会 400）。

## 怎么核对

能力表里的每个数字都该能指着一次实测跑出来。核对脚本：

```bash
# 容器内：读线上配置与密钥，逐个部署试它声明的档位
python3 scripts/probe-model-caps.py --config /app/config --secrets /data/secrets.yaml
```

脚本只读配置、只发 `max_tokens=64` 的请求，不改任何东西。它按表里的档位逐个
问厂商：接受就打印「厂商接受」，拒绝就把厂商的报错原文打出来。

档位是不是真生效，另有两条独立观测：

1. **reasoning 长度**：同一型号用最低档与最高档各跑一次，比较返回里的
   `reasoning_content` 长度（Kimi k3 实测 28 → 44 → 65 → 310 字符随档位增长）；
2. **档位被拒时的报错**：MiniMax M4 的 `thinking.type=disabled` 报
   `requires adaptive thinking`、Kimi k2.7-code 报 `only type=enabled is
   allowed`——这两条直接证明了「强制思考」与「可关思考」的区分。

厂商文档里没有的型号（智谱按量档当下余额不足、智谱部分老型号的窗口），
表里留空或标注来源，不猜。

## 窗口与输出的口径

- MiniMax 全家：上下文 1,000,000；输出 M4/M4-Highspeed 256K、M3.1-Flash
  512K、M3 512K、DeepSeek-Flash 384K。
- DeepSeek 官方：flash / v4-pro 上下文 1,000,000、输出 393,216；chat 上下文
  131,072、输出 8,192。
- Kimi：k3 / k3.1-pro / kimi-latest 上下文 1,048,576；k2.6 / k2.7-code
  262,144。
- 方舟 deepseek-v4-1-flash：上下文 1,048,576（官方写 1024K）、输出 384K。
- 智谱：5.4 / 5.3 / 5.3-Flash / 5.3-FlashX / 5.2 为 1M/128K；5.1 / 4.7 /
  4.7-Flash / 5 / 5-Turbo / 5v-Turbo 为 200K/128K；4.5 全家 128K（4.5-Flash
  96K）；4.6V-Flash 128K/32K；4-Flash 128K/16K；4-Long 1M/4K。

### 压缩压力窗口（`compaction_window`）

`context_window` 是「模型最多能装多少」，`compaction_window` 是「我们希望在
多大时开始压缩」。两者分开是因为**能装下不等于长上下文质量不下降**：
线上会话 `sess_6919fb7f6a884494`（方舟 `deepseek-v4-1-flash-261017`）在
156,701 token、633 条历史时仍没有触发压缩，随后连续 13 轮以「现在……：」
这种计划句收尾、一次工具调用都没有。回看同一模型的旧会话
`sess_509af3f49a2845b8`：128K 兜底窗口，116,857 token 时压缩了一次
（116,857 → 85,819，丢 132 条），之后正常收尾。

所以 flash 类长窗口模型在表里显式登记 `compaction_window = 131072`：
真实窗口仍是 1M，但压缩按 128K 算（压力阈值 0.75 × 128K = 96K）。
pro / 非 flash 型号不登记，保持「窗口多大就按多大压」的旧行为。

优先级（`plugins/context_compaction` 的 `_resolve_window`）：

1. 插件配置里的 `context_windows`（人工覆盖，最高）
2. 能力表里的 `compaction_window`（来源记为 `caps.compaction`）
3. 能力表里的 `context_window`（来源记为 `caps`）
4. 模型目录 / 兜底值（来源 `catalog` / `fallback`）

`compaction_window` 写大于 `context_window` 时按 `context_window` 收敛；
`models.yaml` 的 `model_caps` 段可以按型号覆盖，写法与 `context_window` 相同。

### 2026-12-30 线上覆盖：flash 的压缩窗口调到 786,432（已被 12-31 的 D 归一取代）

> **2026-12-31 起撤回。** 后续证据（12-30/12-31 的 filler 复读样本）显示 flash 在
> 9–10 万 token 就开始退化，786,432 的窗口等于让模型在退化区里运行 6 倍时间。
> 现在按 `degradation_token`（flash 初始 85,000）触发，`compaction_window` 只做
> overflow 兜底并回到 131,072；线上 `models.yaml` 的 786,432 覆盖应删除或改成
> 131,072，同时可显式登记 `degradation_token: 85000`。详见
> `docs/context-surface-p2.md`。

128K 那条依据（`sess_6919fb7f6a884494` 156k 未压缩后连续 13 轮只回计划）被后续证据
削弱了：12-24 的复盘里同一个模型在 40–110k 就已经开始抖动；12-30 的「特性开发1」里
退化发生在一次压缩之后 3 分钟、当时上下文只有 59k。也就是说 128K 既没挡住退化，又让
压缩变得极频繁（12 分钟 6 次，每次 18–23 秒、丢 990–1484 条）。

对照 DSH（同一个 `deepseek-v4-1-flash-261017`，`contextWindow=1048576`）：它的触发点是
`floor(min(W×0.8, W−O−headroom))` = `min(838,860, 1,048,576−393,216−65,536)` = **589,824**；
DSH 的会话跑几小时不压缩、也没出现可见退化。

所以线上在 `models.yaml` 里按型号覆盖（不改代码、不动全局默认，避免把 128K 窗口的
型号一起放大）：

```yaml
model_caps:
  volcengine/deepseek-v4-1-flash-261017:
    compaction_window: 786432     # 0.75 × 786,432 = 589,824，与 DSH 的触发点一致
```

- 触发：589,824（原 98,304）；
- 压到：`(target_ratio 0.6 − output_reserve 0.15) × 786,432` ≈ **353,894**（DSH 保留约
  104,858；Portico 的 `target_ratio` 是全局设置，所以保留得更多，一整轮上下文更长）；
- 立即效果：历史已到 31.7 万的会话下次开轮**不再触发压缩**（省掉每轮 20 秒与一次
  1000+ 条丢弃）；
- 成本：稳态下每轮多出来的前缀按缓存价（`cached_read` ¥0.02/M）算，约 ¥0.01/轮；
  真正省钱的反而是「压缩次数变少 → 前缀缓存失效次数变少」；
- 观测口径：`压缩历史：…（窗口 786432，来源 caps.compaction）` 这条日志、每轮 `ttft`、
  `turn.filler` / `turn.suspicious` 次数、每轮成本与 `cached_tokens / input_tokens`。
