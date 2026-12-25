# 用量费用（cost）计算方案

> 目标：把「用量」从「只有 token」推进到「有可对账的钱」——定一套确定的定价来源、公式、币种、缺价兜底和改价规则，并给出第一版价目表。
> 状态：**§8 已全部按推荐拍板，P0 已实现**（见 §10 实施记录）；§9 价目表已落到 `src/portico/kernel/pricing_book.yaml`。
> 相关：`docs/token-cost.md` §4（配置说明）、设计文档 §07（meter 账本）。
> 阅读版：`docs/usage-cost-plan.html`（由 `scripts/md-to-html.py` 从本文件生成，单文件自包含）。

## 1. 现状：钱现在是算不出来的

> 本节保留立项时（P0 之前）核对到的代码事实，作为「为什么先做这件事」的底稿；
> 每一行现在是否还成立，看 §10 的实施记录。

已核对的代码事实：

| 事实 | 位置 | 后果 |
|---|---|---|
| `usage_events` 有 `cost_usd` / `price_version` 列，写入时现算 | `plugins/meter_sqlite/portico_meter_sqlite.py:377`（`_write`） | 公式通了，但**价格表是空的** |
| 价格表只有两个来源：插件配置 `pricing:` 与 `budgets.yaml` 的 `pricing:` 段 | 同文件 `load_pricing`（:155） | 仓库里**没有任何 `pricing:` 段**（`grep -rn "pricing:" deploy/ plugins/` 为空），线上也没建 `budgets.yaml` |
| `deploy/portico.container.yaml` 无 `plugins:` 段 | `deploy/portico.container.yaml` | 容器首启种下的 `/app/config/portico.yaml` 里没有价目表 |
| 缺价时 `cost=None`，前端 `formatCost(null)` 返回 `—` | `web/src/lib/format.ts:20` | **线上用量页的费用列全是「—」** |
| 默认币种是 `USD` | `Config.currency`（:89） | 就算填了价，国内厂商的元价也会被当成美元显示成 `$` |

结论：**现在不是「算得不准」，是「一条都没算」**。方案的第一要务是让开箱就有价，第二才是精度。

另外四处会**把「没算」污染成「算了 0」**，必须一起改：

- `summary()` 的聚合 SQL 用 `COALESCE(SUM(cost_usd), 0)`（`plugins/meter_sqlite/portico_meter_sqlite.py:563`、`:574`）——**整组都没价时返回 0**，这是 `/api/v1/usage` 数字的来源；
- `usage_daily.cost_usd` 累加用 `COALESCE(usage_daily.cost_usd, 0) + COALESCE(excluded.cost_usd, 0)`（:511）——未计价的请求把日汇总写成 0 而不是 NULL；
- `_aggregate_rows` 里 `cost = float(cost or 0.0)`（`plugins/api_v1/portico_api_v1.py:954`）——给 meter 实现了 `query()` 而非 `summary()` 时走的兜底路径，同样把「不知道」混进「0」；
- 另外 `usage_events` **没有币种列**，列名却叫 `cost_usd`。一旦从 USD 切到 CNY，历史行无法区分，报表会静默混币。

## 2. 口径与公式

### 2.1 计费口径

- **按单次上游调用记账**，一条 `usage_events` = 一次请求。工具循环里的每一圈都是一次独立计费（同一份历史被重复发送），这是账单口径，不是「一轮对话的钱」。
- **估算值单独标记**：厂商没回 usage 时用 LiteLLM `token_counter` / `rough_token_count` 估算，`usage_source='estimated'`。这类费用是**估算的估算**，展示时必须带 `≈`，不能和厂商回的真值混在一起看。

### 2.2 公式（沿用现实现，不新增口径）

```text
未命中输入 = max(0, input − min(cached, input))
output_all = output + reasoning                    # 推理 token 按输出价计
cache_write 部分 = 5m 档 × P_write_5m + 1h 档 × P_write_1h + 余量 × P_write
cost = (未命中输入 × P_in + cached × P_cache_read
        + cache_write 部分 + output_all × P_out) / 1_000_000
```

`cached` 被夹到 `input` 以内，防止厂商数据不一致时算出负成本——这条保留。缓存写入
没有 TTL 分档价的厂商（`cached_write_5m`/`cached_write_1h` 都为 0）整笔按
`P_write` 计，口径与 P0 完全一致。分档时两档之和也被夹到 `cache_write` 以内（多出来
的按 `P_write`），避免厂商口径不一致导致重复计费。

**四类厂商的 usage 语义差异（决定公式是否成立）：**

| 厂商 | `prompt_tokens` 含义 | 缓存写入 | 现状 |
|---|---|---|---|
| DeepSeek / MiniMax / 智谱 | 含命中部分 | 不单独计费 | 公式直接成立 |
| OpenAI 系 | 含命中部分 | 不单独计费（订阅制） | 成立 |
| Anthropic 系 | **不含**缓存写入部分 | 单独按 1.25×/2× 计 | `usage_from_dict` 已映射 `cache_creation_input_tokens`，并拆出 5m/1h 两档 |
| Kimi | 含命中部分 | 单独计费，且**按 TTL 分 5min / 1h 两档** | P1 已拆：`cache_write_5m_tokens` / `cache_write_1h_tokens` + 价目表 `cached_write_5m` / `cached_write_1h` |

### 2.3 币种

建议**全局 `currency: CNY`**，理由：`deploy/models.yaml` 里 40 个部署（deepseek / kimi / minimax / zhipu / zhipuai）**全部是国内站点、全部用元标价**（`api.deepseek.com`、`api.minimax.cn`、`open.bigmodel.cn`、`api.moonshot.cn`）。用 USD 就得先编一个汇率，凭空多一层误差。

对真按美元标价的厂商（openai / anthropic / gemini），在价目表行内写 `currency: USD`，加载时按 `exchange_rates` 折算成全局币种，`Price.source` 记下折算痕迹。

**必须补的库改动**：`usage_events` 与 `usage_daily` 各加一列 `cost_currency`（迁移 `002_cost_currency.sql`），新记录写入当时的币种；老记录留空，报表按「未知币种」单列，不参与混币求和。

## 3. 定价来源与优先级

新增一层**内置价目表**，让开箱即用：

```
优先级（后者按字段覆盖前者）
内置价目表 src/portico/kernel/pricing_book.yaml   ← 随代码发版，来源可追溯
  ↓
budgets.yaml 的 pricing: 段                        ← 运维改价，不动代码
  ↓
plugins.meter.sqlite.config.pricing                ← 单点覆盖/临时试验
```

- 覆盖是**按字段**的（`load_pricing` 已是这个行为）：只写 `output` 就只改输出价，其余沿用下层。
- 内置表跟着代码版本走，「改了哪一行、依据哪份厂商文档」在 git 里可查；这与 `src/portico/kernel/model_caps.py`（能力表内置 + `models.yaml` 覆盖）是同一套做法，不引入新机制。
- `load_pricing` 签名加 `book_path`，`Plugin.setup` 传入默认表路径；插件配置加可选的 `pricing_book: <path>` 便于内网换表。

### 3.1 单行格式

```yaml
pricing_book:
  version: "2026-12-24"          # 写进 price_version
  tier_version: "1"              # 分档规则版本，拼成 `2026-12-24+tier.1`
  currency: CNY
  exchange_rates: { USD: 7.15 }  # 仅用于把 USD 标价折算成全局币种
  models:
    zhipu/glm-5.4:
      input: 8.0                 # 元 / 1M tokens
      output: 28.0
      cached_read: 2.0
      cached_write: 0.0          # 官方「缓存存储限时免费」
      source: 智谱开放平台 API 定价页（2026-12-23）
    kimi/kimi-k3:
      input: 20.0
      output: 100.0
      cached_read: 2.0
      cached_write: 20.0
      cached_write_5m: 20.0      # 缓存写 TTL 5min 档（不分档的厂商不写这两行）
      cached_write_1h: 40.0      # 缓存写 TTL 1h 档
      source: platform.kimi.com/pricing（2026-12-23）
    deepseek/deepseek-v4-pro:    # 档位示例（P1）
      input: 4.5                 # 闲时/基础档
      output: 13.5
      cached_read: 0.15
      cached_write: 0.0
      tiers:                     # 按书写顺序取第一条命中；都不命中用基础字段
        - when: {input_gte: 32768}
          input: 6.0
          output: 22.0
      peak:                      # 落在高峰时段时整行单价 × factor
        factor: 2.0
        timezone: Asia/Shanghai
        windows: ["09:00-12:00", "14:00-18:00"]   # 半开区间，本地时间
        weekdays: [1, 2, 3, 4, 5]                 # ISO 周几
        holidays: ["2026-10-01"]                  # 全天按闲时
      source: DeepSeek 定价页（2026-12-23）
```

`source` 是给人看的，不进计算；`version` 是给账单看的，进 `price_version`。带 `tiers` 或 `peak` 的行必须让价目表有 `tier_version`：档位规则一改，历史账就得靠它复现。`tiers` 里只写要变的字段（`when:` 之外的键按字段覆盖基础档）。

## 4. 阶梯价与分时价：能不能算清

现在有一批型号的价格**不是一个数**：

- **按输入长度分档**：GLM-5 / 5.1 / 5-Turbo（`[0,32K)` 一档、`≥32K` 一档）、GLM-4.7 / 4.5-Air（还有输出长度档）、MiniMax 历史 M3（`≤/>512K`）；
- **按时段分档**：DeepSeek 高峰（北京时间周一至周五 9:00–12:00、14:00–18:00，法定节假日除外）是闲时的 2 倍；MiniMax `DeepSeek-Flash` 同样分高峰/闲时。

**这两档我们其实都有判断依据**，所以不必永远取一个「平均值」：

- 输入长度分档：`usage.input_tokens` 就在记录里，可以直接选档；
- 时段分档：`usage_events.ts` 是 ISO8601 UTC，转 `Asia/Shanghai` 就能判高峰。

**分两期做：**

- **P0（先能用）**：每个型号只写一档，取**标准档/闲时档**，文档与界面上标注「按标准价估算，DeepSeek 高峰时段实际约为 2 倍」。这是**低估**，方向安全（不会因为高估而误触预算），但要在 `max_turn_cost` 的说明里写清。
- **P1（算准）——已落地（§10.2）**：`pricing_book` 支持 `tiers:` / `peak:` 结构，`price_for` 从 `(provider, model)` 扩成 `price_for(provider, model, usage, ts)`，按上表选档。改动集中在 `meter_sqlite` 一个文件，`compute_cost` 签名不变（它拿到的已经是选好档的 `Price`）。

P0 先不做 tier 的另一理由：一旦带 tier，`price_version` 必须把「档位规则版本」也编码进去，否则历史账无法复现。这件事值得单独一次改动 —— P1 的做法是价目表顶层写 `tier_version`，`price_version` 变成 `2026-12-24+tier.1`。

## 5. 缺价兜底与展示

**原则：不知道就留空，永不写 0。** 0 是「免费型号」的事实，`None` 是「没配价」，两者不能混。

| 场景 | 存储 | 界面 | API |
|---|---|---|---|
| 有价 | `cost=12.34`，`cost_currency=CNY` | `¥12.34` | `cost_usd: 12.34`, `currency: CNY` |
| 免费型号（官方标「免费」） | `cost=0` | `¥0.00` | `0` |
| 型号没配价 | `cost=NULL` | `—` | `null` |
| 估算用量 | 照算 + `usage_source=estimated` | `≈¥0.03` | `estimated: true` |

聚合层要**区分「已计价」和「未计价」**，不能让 NULL 静默变 0：

- `usage_daily.cost_usd` 改成 NULL 传播（全组都没价 → NULL；部分有价 → 有价之和，另存 `unpriced_requests` 计数）；
- `/api/v1/usage` 的 `totals` 增加 `unpriced_requests`，`cost_usd` 在「全是 NULL」时返回 `null` 而不是 `0.0`；
- 用量页在 `unpriced_requests > 0` 时显示一行提示：「N 条请求未配置价目，金额仅供参考」。

**预算联动**：`max_turn_cost` 与价目表同币种；型号无价时 `_turn_cost` 返回 None，预算按 token 停（`pipeline.py:525` 已有这个分支），并在暂停报告里说明原因——这条已经实现，方案里只是确认口径。

**命名遗留（不改，只记录）**：对外字段现在还叫 `cost_usd`（`UsageOut`、`_aggregate_rows`、`web/src/api/types.ts`、`formatCost` 的第二参数才是币种），实际上它是「按 `currency` 计的成本」。P0 只把币种补齐到每一行，**不改字段名**——改名要动前端类型、e2e 与既有数据快照，收益只是名字更准，留到 P2 一起做。

## 6. 改价与历史账

- **`price_version` 格式统一成 `YYYY-MM-DD`（价目表 `version`）**，与现在的 `"2026-12-13"` 兼容；价目表内每行可单独覆盖（`glm-4.7` 若只改它自己，就给它 `version: 2026-12-23.1`）。
- **历史账不重写**：`usage_events` 只追加。改价后新记录用新版本，旧记录保留旧版本，报表可以按 `price_version` 分组核对。
- **要重算历史时用对账命令，不 UPDATE**：`portico usage reprice --since ... --until ...` 按新表算出结果，写进 `cost_snapshots(request_id, price_version, cost, currency, created_at)`，两份账并排看。**已在 P1 落地**（§10.2）；同版本重复跑幂等，`--force` 才覆盖同版本快照。

## 7. 实现计划

### P0（让钱算出来，约 1 个 PR）——已全部落地，见 §10

1. 新增 `src/portico/kernel/pricing_book.yaml`（第一版价目表，见 §9），并在打包配置里带上（`pyproject` 的 package data）。
2. `meter_sqlite.load_pricing` 加 `book_path` 参数，优先级 内置表 < budgets.yaml < 插件配置；`Price` 加 `source` 字段（不参与计算，仅日志/排查用）。
3. `Config` 默认 `currency` 改为 `CNY`（`deploy/portico.container.yaml` 显式写 `currency: CNY` 更好，避免影响老配置）。
4. 迁移 `002_cost_currency.sql`：`usage_events` / `usage_daily` 加 `cost_currency`；写入时填 `meter.currency`。
5. 修掉 §1 列的「NULL 变 0」：`summary()` 聚合 SQL（`SUM` 外层去掉 `COALESCE(...,0)`，全组无价时返回 NULL）、`_upsert_daily`（同上）、`_aggregate_rows`（`cost or 0.0` → 保留 None）。
6. `/api/v1/usage` totals 加 `unpriced_requests`；用量页加未计价提示；`formatUsage` 对 `estimated` 加 `≈`。
7. 测试：
   - `tests/plugins/meter_sqlite/`：内置表命中、三层覆盖按字段合并、无价 → NULL、免费型号 → 0、日汇总不把 NULL 记 0；
   - `tests/plugins/api_v1/test_api_v1.py`：totals 在混有未计价请求时的 `unpriced_requests` 与 `cost_usd` 形状；
   - `web` vitest：`formatCost(null)` → `—`、估算 → `≈`。

### P1（算准，另一个 PR）——已全部落地，见 §10.2

1. `tiers:` 结构 + `price_for(..., usage, ts)` 选档（输入长度档、DeepSeek 高峰档）。
2. `portico usage reprice` 对账命令 + `cost_snapshots` 表。
3. 缓存写入 TTL 分档（Kimi / Anthropic）：`usage` 加 `cache_write_5m` / `cache_write_1h`，或在价目表里配「加权平均 TTL 比例」。
   → 采纳前者：按厂商回报拆两档，价目表用 `cached_write_5m` / `cached_write_1h`；不分档的厂商整笔按 `cached_write`。

## 8. 需要你拍板的 6 个点

1. **币种**：全局 `CNY`（我的建议），还是保持 `USD` 并在价目表里折算？
   → **采纳：全局 CNY**（`currency` 默认跟价目表，CNY）。
2. **价目表放哪**：内置 `pricing_book.yaml`（我的建议，开箱即用、可被配置覆盖），还是只写进 `deploy/portico.container.yaml` 的 `plugins.meter.sqlite.config.pricing`（改价不用发版，但线上已部署的实例不会自动更新）？
   → **采纳：内置 `pricing_book.yaml`**，三层按字段合并。
3. **阶梯价 P0 取哪档**：标准档/闲时档（我的建议，低估、安全），还是最高档（高估、预算更早触发）？
   → **采纳：标准档/闲时档**（低估方向，预算更安全）。
4. **Kimi 缓存写入两档 TTL**：P0 先按 `kimi-k3` 的 5min 价（¥20/MTok）统一计，还是留空（显示 `—`，等 P1 做完 TTL 拆分）？
   → **采纳：先按 5min 价统一计**，P1 再拆 `cache_write_5m` / `cache_write_1h`。
   → **P1 已完成拆分**：价目表按 5min / 1h 两档写，`usage` 里按厂商回报拆开；见 §10.2。
5. **第一批价目表覆盖到哪**：`deploy/models.yaml` 的 40 个部署里，§9.1 已核对 **26 个**可直接落表（其中 `glm-4.5-flash` 一条存疑），§9.2 有 **9 个**待你逐条确认（滚动别名 / 已下架换代 / 官方页查不到），剩 **5 个** `zhipuai/*` 订阅钥匙归问题 6 —— 26 + 9 + 5 = 40，已全部有着落。
   → **采纳：按 §9.2 的处置原则落表**。40 个部署里 **36 个有价**，4 个故意留空显示 `—`：
   `zhipu/glm-4`、`zhipu/glm-4.5`、`zhipu/glm-4.5-airx`、`zhipu/glm-4v`（官方页查不到同档，编数字比留空更糟）。
6. **Coding Plan 订阅额度的 `zhipuai/*`**（§9.4）：按标价折算等价成本（A，我的建议），还是一律留空（B）？
   → **采纳：A**（按标价折算等价成本）。价目表与 `source` 里都注明「订阅额度，按标价折算」。

## 9. 第一版价目表（元 / 1M tokens）

来源：智谱开放平台 API 定价页、platform.kimi.com/pricing、MiniMax 开放平台定价、DeepSeek 定价页，均于 **2026-12-23** 核对；火山方舟（`ark.volcengine.com` 模型价格页）于 **2026-12-25** 补充核对。`—` 表示官方页面上没查到，需人工确认后才准许填。

### 9.1 已核对（可直接落表）

| `provider/model` | 输入 | 输出 | 缓存读 | 缓存写 | 备注 |
|---|---|---|---|---|---|
| `minimax/MiniMax-M4` | 5 | 20 | 0.30 | 0 | |
| `minimax/MiniMax-M3.1-Flash` | 1 | 4 | 0.10 | 0 | |
| `minimax/MiniMax-M3` | 2.10 | 8.40 | 0.42 | 0 | ≤512K 五折价；>512K 翻倍 |
| `deepseek/deepseek-v4-pro` | 4.5 | 13.5 | 0.15 | 0 | 闲时；高峰 ×2 |
| `volcengine/deepseek-v4-1-flash-261017` | 1 | 4 | 0.02 | 0 | 方舟「DeepSeek-V4.1-Flash」空闲价；高峰 ×2（2 / 8 / 0.04），同 `deepseek-flash` |
| `kimi/kimi-k3` | 20 | 100 | 2.00 | 20.00 | 缓存写按 TTL 分档 |
| `zhipu/glm-5.4` | 8 | 28 | 2.0 | 0 | |
| `zhipu/glm-5.3` | 8 | 28 | 2.0 | 0 | |
| `zhipu/glm-5.3-flash` | 0.8 | 2.8 | 0.23 | 0 | |
| `zhipu/glm-5.3-flashx` | 2 | 7 | 0.57 | 0 | |
| `zhipu/glm-5.3-flashx-legal` | 2 | 7 | 0.57 | 0 | 同 FlashX |
| `zhipu/glm-5.2` | 8 | 28 | 2.0 | 0 | |
| `zhipu/glm-5.1` | 6 | 24 | 1.3 | 0 | `[0,32K)`；`≥32K` 为 8/28/2 |
| `zhipu/glm-5-turbo` | 5 | 22 | 1.2 | 0 | `[0,32K)`；`≥32K` 为 7/26/1.8 |
| `zhipu/glm-5` | 4 | 18 | 1.0 | 0 | `[0,32K)`；`≥32K` 为 6/22/1.5 |
| `zhipu/glm-4.7` | 2 | 8 | 0.4 | 0 | 输入<32K 且输出<0.2K；其余档 3/14/0.6、4/16/0.8 |
| `zhipu/glm-4.7-flashx` | 0.5 | 3 | 0.10 | 0 | |
| `zhipu/glm-4.7-flash` | 0 | 0 | 0 | 0 | 官方标「免费」 |
| `zhipu/glm-4.5-air` | 0.8 | 2 | 0.16 | 0 | 输入<32K 且输出<0.2K；其余档 0.8/6、1.2/8 |
| `zhipu/glm-4.5-flash` | 0 | 0 | 0 | 0 | **官方定价页已不再列出该型号**，此 0/0 来自 LiteLLM 表，待你确认是否仍免费 |
| `zhipu/glm-4-plus` | 5 | 5 | 2.5 | 0 | |
| `zhipu/glm-5v-turbo` | 5 | 22 | 1.2 | 0 | `[0,32K)`；`≥32K` 为 7/26/1.8 |
| `zhipu/glm-4.6v` | 1 | 3 | 0.2 | 0 | `[0,32K)`；`[32K,128K)` 为 2/6/0.4 |
| `zhipu/glm-4.6v-flash` | 0 | 0 | 0 | 0 | 免费 |
| `zhipu/glm-4.5v` | 2 | 6 | 0.4 | 0 | `[0,32K)`；`[32K,64K)` 为 4/12/0.8 |
| `zhipu/glm-4v-plus` | 4 | 4 | 2.0 | 0 | |
| `zhipu/glm-4v-flash` | 0 | 0 | 0 | 0 | 免费 |

**火山方舟那张表的坑（2026-12-25 补）**：方舟「在线推理（常规）」表里有两行都能叫
「DeepSeek-V4-Flash」，数字差三倍，抄错一行账单就偏 3×：

| 方舟表里的行名 | 输入 | 缓存命中 | 输出 | 时段 |
|---|---|---|---|---|
| `DeepSeek-V4.1-Flash` | 1.00 | 0.02 | 4.00 | 空闲；高峰 ×2（2.00 / 0.04 / 8.00） |
| `DeepSeek-V4-Flash正式版` | 3.00 | 0.10 | 9.00 | 无时段差 |
| `DeepSeek-V4.1-Flash经济版` | 0.80 | 0.016 | 3.20 | 空闲；高峰 ×2 |

线上用的是 `volcengine/deepseek-v4-1-flash-261017`（方舟 V4.1-Flash 的 261017 版本），
所以落表的是第一行，且它与 DeepSeek 官方 `deepseek-flash` 的空闲价完全一致——两边
对账时数字应当能对上。高峰窗口与 `deepseek/deepseek-v4-pro` 完全同一条规则（北京时间
工作日 9:00–12:00、14:00–18:00，法定节假日除外），因此两条 peak 各写一份、不含糊。
经济版本账号未开通，不落表（真开通了再补 0.80 / 0.016 / 3.20 那一行，它是另一档价，
不能拿 261017 的行顶）。

### 9.2 官方页面没查到 / 型号别名，待确认

| `provider/model` | 官方有没有 | 建议 |
|---|---|---|
| `deepseek/deepseek-chat` | 官方现在只列 `deepseek-flash` / `deepseek-v4-pro`，`deepseek-chat` 是滚动别名 | 按 `deepseek-flash` 计（1 / 4 / 0.02），并在文档标注「别名按 Flash 计」 |
| `kimi/kimi-latest` | 定价页只列 K3 / K3.1 Pro 系列，`kimi-latest` 是滚动别名 | 按 `kimi-k3` 计（20 / 100 / 2 / 20）——**会高估**，建议干脆把这个部署从 `models.yaml` 的 smart 别名里换掉 |
| `kimi/kimi-k3.1-pro` | 有（13 / 68 / 1.3 / 13） | `models.yaml` 里还没这个部署，建议加上并配价 |
| `zhipu/glm-4.6` | 定价页已下架（被 4.7 取代） | 按 `glm-4.7` 同价计，标注「新代同价假设」 |
| `zhipu/glm-4.5` | 定价页只列 4.5-Air | 按 `glm-4.5-air` 计？——**建议留空**，两者不是同一档能力 |
| `zhipu/glm-4.5-airx` | 定价页只列 `GLM-4-AirX`（10 / 10，8K） | 留空 |
| `zhipu/glm-4` / `glm-4-air` / `glm-4-flash` | 只列带日期的 `GLM-4-Air-250414`（0.5/0.5/0.25）、`GLM-4-Flash-250414`（免费）、`GLM-4-FlashX-250414`（0.1/0.1/0.05） | `glm-4-air`→250414 版、`glm-4-flash`→免费；`glm-4` 裸名留空 |
| `zhipu/glm-4v` | 视觉表只列 `GLM-4V-Plus-0111` / `GLM-4V-Flash` | 留空 |

对上表 8 行（覆盖 9 个已配置型号，`glm-4` / `glm-4-air` / `glm-4-flash` 挤在一行；另加 1 个尚未配置的 `kimi-k3.1-pro`）的处理原则：**要么按同代型号计并标注假设，要么留空显示 `—`**。我倾向第一列（别名/换代）按假设计、第二列（真的没档）留空——宁可显示 `—`，也不要编一个数字进账单。

### 9.3 与 LiteLLM 内置表对不上的地方（说明为什么不用它）

LiteLLM 的 `model_prices_and_context_window.json` 可以当兜底，但对国内厂商**不可靠**：

- `zai/glm-5.1` 标 1.4 / 4.4 USD，按 7.15 折算是 10 / 31.5 元，而官方是 6 / 24 元；缓存命中 0.26 USD（≈1.86 元）对官方 1.3 元——同一个型号里外折算比例不一致（5.7× vs 7.7×），说明它是**不同时间、不同汇率**分别拍进去的。
- `deepseek/deepseek-chat` 标 0.28 / 0.42 USD，与当前 `deepseek-flash` 的 1 / 4 元差距过大，明显是旧价格。
- 有一半型号（`MiniMax-M4`、`glm-4-plus`、`glm-5-turbo`、`glm-4v` 系列等）表里根本没有。

**结论：国内厂商以官方人民币价为准，LiteLLM 表只作为外国模型的兜底**（且兜底时在 `source` 里标 `litellm@<日期>`，并换算成全局币种）。

### 9.4 `zhipuai/` 前缀怎么办（Coding Plan 订阅钥匙）

`deploy/models.yaml` 的 `glm-coding` 别名用 `provider: zhipuai`（走 `/api/coding/paas/v4` 订阅额度），涉及 5 个部署：`zhipuai/glm-4.7`、`zhipuai/glm-5.2`、`zhipuai/glm-5.4`、`zhipuai/glm-4.6`、`zhipuai/glm-4.5-air`。

**这是订阅套餐额度，不按 token 扣钱**——按 token 计价算出来的数字**不是真花的钱**。两种处理：

- **A（推荐）**：价目表里 `zhipuai/*` 全部指向与 `zhipu/*` 相同的价，但界面上给这些请求打「订阅额度」标记，明确「这是按标价折算的等价成本，不是实际扣费」；
- **B**：`zhipuai/*` 一律不配价，显示 `—`，只用 token 看用量。

这直接决定了用量页会不会出现「看着花了 200 元，实际套餐已付」的误读——所以列入待拍板项。
（已拍板：按 A 执行，见 §8 第 6 条与 §10。）

## 10. 实施记录

### 10.1 P0（让钱算出来）——已完成

代码改动（与 §7 P0 一一对应）：

| 项 | 落地位置 |
|---|---|
| 内置价目表（版本 `2026-12-23`） | `src/portico/kernel/pricing_book.yaml`；随 wheel 发布（已验证 `portico/kernel/pricing_book.yaml` 在包里） |
| 三层合并 + `Price.source` | `plugins/meter_sqlite/portico_meter_sqlite.py` 的 `load_pricing()` / `PricingBook` / `default_pricing_book()` |
| 币种默认 CNY、版本默认跟价目表 | 同文件 `Config`（`currency` 缺省 `None` → 价目表 → CNY；`price_version` 缺省空 → 价目表 `version`） |
| 每行带币种 | 迁移 `plugins/meter_sqlite/migrations/002_cost_currency.sql`：`usage_events.cost_currency`、`usage_daily.cost_currency` + `unpriced_requests` |
| NULL ≠ 0 | `_upsert_daily()`（CASE WHEN 传播 NULL）、`summary()`（去掉 `COALESCE(SUM(cost_usd),0)`，加 `unpriced_requests`）、`plugins/api_v1/portico_api_v1.py::_aggregate_rows()`（保留 `None`）、`portico_api_v1_store.py::usage_by_turn()` |
| `/api/v1/usage` totals | 增加 `unpriced_requests`；一条都没价时 `cost_usd` 为 `null` |
| 前端 | `web/src/lib/format.ts`：`formatCost(..., {estimated})` 加 `≈`；`UsageView` 在 `unpriced_requests > 0` 时提示金额不完整 |
| 预算币种 | `src/portico/kernel/pipeline.py` 的 `_turn_cost` / `_money` 兜底从 `USD` 改 `CNY` |

验证：

- `pytest tests`（全量）：**1377 passed, 5 skipped**（497s）；
- `tests/plugins/meter_sqlite`：26 passed（新增内置表命中、免费=0、无价=NULL + `unpriced_requests`、日汇总 NULL 传播、三层按字段合并、老库升级不丢数据）；
- `tests/plugins/api_v1`：448 passed（新增两条 `_aggregate_rows` 兜底聚合用例）；
- `web`：`vitest run` 43 文件 / 383 passed（新增 `formatCost(null)` → `—`、无币种默认 `¥`、估算 → `≈`）；`tsc --noEmit` 与 `vite build` 均通过；
- `ruff check src plugins tests`：All checks passed；
- 打包验证：`uv build --wheel` 的 whl 内含 `portico/kernel/pricing_book.yaml`；
- 覆盖度核对：`deploy/models.yaml` 的 40 个部署里 36 个有价，4 个故意留空（见 §8 第 5 条）。

已知遗留（P1 已全部接手，见 §10.2）：分档价、缓存写 TTL、`portico usage reprice`；字段名仍叫 `cost_usd`（实为「按 currency 计的成本」），改名留到 P2。

### 10.2 P1（算准）——已完成

价目表版本 `2026-12-24`，档位规则版本 `tier.1`，`price_version` 落成 `2026-12-24+tier.1`。

| 项 | 落地位置 |
|---|---|
| `tiers:` 长度档、`peak:` 时段档 | `portico_meter_sqlite.py`：`Tier`（`when:` 里的 `input_lt/input_gte/output_lt/output_gte`，按书写顺序取第一条命中）、`PeakRule`（`factor/timezone/windows/weekdays/holidays`，半开区间、节假日覆盖） |
| 选档入口 | `price_for(provider, model, usage=None, ts=None)` → `Price.resolve()`：先选长度档，再乘时段倍率，返回的 `Price` 已清空 `tiers/peak`（不会重复选档）。`compute_cost(usage, price)` 签名不变 |
| 两处调用点 | `SqliteMeter._write()`（写入前按记录自己的 `ts` 选档）、`on_llm_post()`（适配器没给 `cost_usd` 时补算，用同一个 `moment`）；`pipeline._turn_cost()` 同样传 `datetime.now(UTC)`，第三方 meter 的 2 参 `price_for` 用 `TypeError` 兜底 |
| 档位规则版本 | 价目表顶层 `tier_version`；`PricingBook.combined_version()` 拼成 `版本+tier.N`，`setup()` 用它做 `price_version`。改档位边界必须改 `tier_version`（否则历史账复现不出来） |
| 缓存写 TTL 分档 | `Usage.cache_write_5m_tokens` / `cache_write_1h_tokens`（`src/portico/kernel/types.py`）、价目表 `cached_write_5m` / `cached_write_1h`；`compute_cost` 里 5m 部分、1h 部分、余量（`cache_write_tokens` 减前两者，双档之和超总数时按总数截断）分别计价；两列都为 0 表示厂商不分档，整笔按 `cached_write` |
| TTL 数据来源 | `plugins/llm_litellm` 的 `_cache_write_ttl_split()`：读 Anthropic 的 `usage.cache_creation.ephemeral_5m/1h_input_tokens`，或 LiteLLM 归一化的 `prompt_tokens_details.cache_creation_token_details`；都没有则 (0, 0) |
| 对账 | `SqliteMeter.reprice(since, until, dry_run, force, limit)`：只读 `usage_events`、只写 `cost_snapshots`；按当前表重算，返回扫描数/写入数/未计价数/金额差额/按原 `price_version` 分组的对照；默认跳过同版本已算过的明细，`force` 覆盖同版本快照。当前表里没配价的明细只计数、不落快照（否则同版本占位会挡住以后补价后的重算） |
| 对账表 | 迁移 `plugins/meter_sqlite/migrations/003_tiers_and_ttl.sql`：`cost_snapshots(request_id, price_version, cost_usd, cost_currency, created_at)`，`UNIQUE(request_id, price_version)`；同迁移给 `usage_events` 加两列 TTL（历史行留 NULL） |
| 命令行 | `portico usage reprice [--since --until --dry-run --force --limit --json]`（`src/portico/cli.py`），摘要里写清「usage_events 未改动」 |

价目表的档位按 §9 的数字落（`zhipu/glm-5*`、`glm-4.6v`、`glm-4.5v`、`glm-4.7`、`glm-4.5-air`、`minimax/MiniMax-M3`、`deepseek/deepseek-v4-pro`），每行 `source` 注明档位：

- `glm-4.7` / `glm-4.5-air` 官方是「输入长度 × 输出长度」二维矩阵，我们塌成阶梯（`input_gte 32768` 一档、`output_gte 200` 一档，两维都超取输入档）。这是**简化假设**：矩阵里「输入<32K 且输出≥0.2K」的档与「输入≥32K 且输出<0.2K」的档被合并，落在中间档时偏高。
- `zhipuai/*` 订阅额度不展开长度档（订阅不按档扣），一律按基础档折算 —— 低估方向。
- `deepseek/deepseek-v4-pro` 的 `holidays` 目前为空：法定节假日表每年变，官方公布后补进价目表。没补的节假日按高峰算（高估但不漏）。
- `minimax/MiniMax-M3` 的 >512K 档按标准价（五折价翻倍）。

验证：

- `pytest tests/plugins/meter_sqlite`：**54 passed**（新增 `test_tiers_and_reprice.py` 28 条：长度档按书写顺序/fallback、高峰时段与半开区间、周末与节假日、规则时区 vs UTC、档位×倍率叠加、TTL 三路拆分与截断、`combined_version` 形状、`reprice` 的 dry-run/写入/force/幂等/未计价/时间窗与 limit）；
- `pytest tests/kernel/test_cli.py`：**9 passed**（新增 `portico usage reprice` 的 JSON / 人类可读输出 / 无 meter 报错三条，断言原账 `cost_usd` 未被改写）；
- `pytest tests/kernel/test_turn_cost.py`：**6 passed**（选档传用量与时间、TTL 分档与 meter 同口径、2 参 `price_for` 兜底、无价 → None）；
- `pytest tests/plugins/llm_litellm/test_usage.py`：**5 passed**（`cache_creation` 顶层 / `prompt_tokens_details` 归一化两处来源、两处都有时取原始字段、脏数据 → (0, 0)）；
- `pytest`（全量）：**1471 passed, 6 skipped**（tests/kernel 414 + 其余 1057，约 8 分钟）；
- `web`：`tsc --noEmit` 通过、`vitest run` 45 文件 / 401 passed、`npm run build` 成功（本次未改前端，作为回归跑）；
- `ruff check src plugins tests`：All checks passed。

已知遗留（P2，已在 §10.3 接手）：

- 节假日表需人工维护；`glm-4.7` 一类二维矩阵仍是近似（本次未动，属于价目表内容而非工具）；
- 字段名 `cost_usd` 实为「按 currency 计的成本」——**本次仍不改**：改名要动前端类型、历史表与
  所有第三方 meter 实现，价值低于风险；界面上统一按币种符号显示，口径写在 §10.3 的表格标题里。

### 10.3 P2（可维护）——已完成

价目表从「改代码 / 手写 YAML」变成设置页里的一张表：能看合并后的生效价、能改、改完能对账。
一条贯穿本次的主线是 **`budgets.yaml` 是覆盖层，不是价目表本身**（见 §10.3.4）。

#### 10.3.1 四层职责

| 层 | 位置 | 谁改 | 变了会怎样 |
|---|---|---|---|
| 内置价目表 | `src/portico/kernel/pricing_book.yaml` | 随版本发布 | 升级即生效；部署不复制它 |
| 部署覆盖 | `budgets.yaml` 的 `pricing:` + `pricing_version` / `pricing_tier_version` | 设置页「价目表」tab | 写盘 → `apply_settings()` 重载 meter.sqlite |
| 插件配置 | `portico.yaml` 的 `plugins.meter.sqlite.config.pricing` | 手写（逃生口） | 优先级最高，界面标「插件配置」 |
| 内层覆盖 | 单价字段 / `tiers` / `peak` | — | 三层**按字段**合并，只写 `output` 就只改输出价 |

写入只走 `SettingsWriter`（唯一写入器）：`validate_pricing()` → 写 `.staged` → 复核 →
`.bak` → `os.replace`。校验不通过时原文件字节不变。

#### 10.3.2 后端接口

| 接口 | 行为 |
|---|---|
| `GET /api/v1/pricing` | `pricing_snapshot()` 的合并表（`rows` + 摊平的 `effective`）、`version` / `price_version` / `currency` / `has_tier_rules`、每个字段的 `origins`（`builtin` / `budgets` / `plugin`）、`unpriced`（注册表里有部署但没配价，调用会记 NULL）、`budgets`（本部署实际写了什么 + 脱敏原文） |
| `PUT /api/v1/pricing` | 写 `budgets.yaml`；保留无关顶层键（`limits:` 等）、备份上一份、原子替换；改单价必须换 `pricing_version`、改 `tiers`/`peak` 必须换 `pricing_tier_version`（否则 400）；内容没变返回 `changed: false` 不落盘；写成功后 `apply_settings()` 重载并**如实报告** `applied.reloaded` / `applied.skipped` |
| `POST /api/v1/usage/reprice` | 转给 `SqliteMeter.reprice()`；`dry_run` 缺省 **true**（先看差额再落库），`force` 覆盖同版本快照，`limit` 分批 |
| `GET /api/v1/usage/snapshots` | `reconciliation()`：快照 `LEFT JOIN` 原账按 `request_id` 对齐，一行给出 `cost_before` / `cost_usd` / `delta` / 两个 `price_version` |

写与对账都过 `_require_local_origin`（跨站请求 403）；没有 meter 能力时四个接口一律
`501 not_implemented`（写价写进去也没人读，静默成功比报错更糟）。

热重载：`kernel.apply_settings()` 的 reload 列表加入 `meter.sqlite`，并顺带刷新
`config.budgets_file` / `source_path`、清掉缓存的 `SettingsWriter`——否则改了 `budgets_file`
之后，界面还会把价写回旧路径。

#### 10.3.3 前端「价目表」tab
`web/src/features/settings/PricingSettings.tsx` + `pricingDraft.ts`（纯函数层，20 条 vitest）：

- **可编辑表格**：6 个单价列 + 每行「档位」折叠区；有线覆盖的行可编辑，其余行只读显示生效价
  （点「改价」才把生效值抄进草稿），可「收回覆盖」；
- **tiers / peak 结构化编辑**：长度档逐个加删（四个半开区间条件 + 6 个单价），分时档给
  倍数 / 时区 / 时段（每行一个 `HH:MM-HH:MM`）/ 星期 1–7 / 节假日；
- **版本确认**：改价或改档位后输入框旁出现红字提示，并提供「用 2026-12-25」「用 3」建议值；
  本地 `checkDraft()` 与后端同一套规则（键形状、负数、非数字、空档、倍数 ≤1、时段倒置、
  星期越界、日期格式），错误一次列全，不让人等一次往返；
- **未计价提示**：`unpriced` 非空时顶部横幅列出型号，提示「调用会记空金额」；
- **对账**：先「试算差额」（dry-run，只报不写）再「落库快照」，结果显示
  `¥before → ¥after`、带符号差额、没配价的条数、按原版本分组；快照表与原账并排
  （`+¥` 加价 / `−¥` 降价 / `—` 明细已被清理）；
- 脏检测接入「离开设置页前确认」：改到一半直接返回对话会被拦下。

#### 10.3.4 三条不能踩的线（都有测试钉住）

1. **不把合并表写回 `budgets.yaml`**。写回等于把当天内置价钉成覆盖层，以后升级内置价
   这份部署不再跟着变，也看不见「哪些是厂商改价」。所以界面只提交有覆盖的行，且只提交
   填了的字段（空单元格 = 沿用下层；`0` 才是「官方免费」）。`pricingFromRows()` 与
   `rowsFromPricing()` 成对，`pricingDraft.test.ts` 里有「0 保留成 0」「只读行不参与提交」
   「点了改价又一格没填的行整行丢掉」（`{key: {}}` 会被写侧判成「至少要写一个单价」，
   而空覆盖的语义本来就是没有覆盖）。
2. **改了就必须换版本**。同 `price_version` 两套价会让 `cost_snapshots` 撞唯一键、也让
   历史账复现不出来。写侧 `SettingsWriter.write_pricing()` 里 `_without_rules()` /
   `_only_rules()` 分别判断「改价」与「改档位」，任一命中而版本未换就 400；
   `budgets.yaml` 里只写**差量**，版本键与价格同进同出（清空覆盖时三个键一起摘掉）。
3. **没配价的明细永远不落快照**。落一份 0 或占位会让「同版本已算过」挡住以后补价后的
   重算；`reprice()` 只计数（`unpriced_requests`）并每次重新尝试。

#### 10.3.5 验证

- `pytest tests`（全量）：**1544 passed, 6 skipped**（约 9 分 19 秒）；
- `tests/kernel/test_pricing.py`（新增 36 条）：键形状 / 重复 / 负数 / 非有限 / 未知字段 /
  空档 / `when:` 白名单 / 时段倒置 / 星期越界 / 节假日格式 / `requires_tier_version` / `check_version`；
- `tests/kernel/test_settings.py`（+13 条，共 74）：创建文件、保留无关键、备份、同版本拒绝
  且字节不变、幂等 `changed=False`、换 `tier_version` 才允许改 `tiers`、清空覆盖、`budgets`
  原文仍带手写注释、`budgets_path` 默认位置；
- `tests/plugins/meter_sqlite`（+4 条，共 58）：`pricing_snapshot` 的分层来源与 `unpriced`、
  内置行标 `builtin`、`reconciliation` 并排与过滤；
- `tests/plugins/api_v1/test_api_v1_pricing.py`（新增 12 条）：合并读、未计价、`budgets` 覆盖层、
  写盘后**真的按新价算钱**（`apply_settings` 生效）、同版本 400 且文件不变、坏形状 400、
  跨站 403、清空覆盖、dry-run 不落快照、落库并排、四个接口无 meter 时 501；
- `web`：`vitest run` 47 文件 / 430 passed（新增 `pricingDraft.test.ts` 20 条、
  `PricingSettings.test.tsx` 4 条、`client.test.ts` +5 条契约）；`tsc --noEmit` 与
  `vite build` 通过；
- `ruff check src plugins tests`：All checks passed。

### 10.4 P2 增补：火山方舟价目（2026-12-25）——已完成

**问题**：线上走的是方舟 `volcengine/deepseek-v4-1-flash-261017`，内置价目表里没有这一行，
于是这批会话的费用**永远是 `NULL`**（`price_version=unknown`，界面显示 `—`），
`docs/postmortem-2026-12-24-fee-session-readonly-loop.md` §「顺手记一笔」记的就是它。

**改动**（`src/portico/kernel/pricing_book.yaml`）：

- 新增一行 `volcengine/deepseek-v4-1-flash-261017`：`1 / 4 / 0.02 / 0`（输入 / 输出 / 缓存读 /
  缓存写），带 `peak`（倍率 2.0、`Asia/Shanghai`、工作日 9:00–12:00 与 14:00–18:00），
  也就是方舟「DeepSeek-V4.1-Flash」的空闲/高峰两段价（2 / 8 / 0.04 为高峰）；
- `version` → `2026-12-25`，`tier_version` → `2`（带 peak 的型号集合变了，规则版本也换）；
- 抄错的坑写进注释与 §9.1 那张小表：方舟表里另有「DeepSeek-V4-Flash正式版」3 / 0.10 / 9.00，
  与我们这行差 3×，不是同一个型号。

**两处必须一致的口径**：这行的数字与 `deepseek/deepseek-chat`（`deepseek-flash` 价）
完全相同——同一份模型在官方与方舟两处挂牌价相同，把两边对齐后对账时不用再记「哪边是
谁的价格」；`tests/plugins/meter_sqlite/test_meter_sqlite.py::
test_builtin_book_prices_volcengine_ark_flash` 直接断言两组数字相等，改一侧不改另一侧会失败。

**验证**：

- `tests/plugins/meter_sqlite`（+2 条）：那行价与 `deepseek-flash` 逐字段相等、北京 10:00
  翻倍为 2 / 8 / 0.04、22:00 落回 1 / 4 / 0.02；记账侧同一份用量在高峰正好是闲时的两倍
  （`test_peak_hours_double_the_recorded_cost`）；
- 既有断言 `book.version == "2026-12-24"` 改成跟内置表比（不再硬编码日期），否则每次改价
  都要顺手改测试；
- **线上已生效**（2026-12-25）：`PUT /api/v1/pricing` 把这一行写进 `budgets.yaml`
  （`pricing_version=2026-12-25`、`pricing_tier_version=2`）→ `apply_settings()` 重载
  `meter.sqlite`（`reloaded` 里有它；`tools.code` 因被硬依赖而 `skipped`，与改价无关）→
  `GET /api/v1/pricing` 变成 38 行、`price_version=2026-12-25+tier.2`，该型号 `origins`
  全为 `budgets`，`unpriced` 只剩刻意留空的 4 个智谱型号；
- **历史账已补**：`POST /api/v1/usage/reprice` 先 `dry_run` 看到 380 条里 374 条可算、差额
  ¥350.00（unknown 357 条 ¥299.37 / `2026-12-23` 20 条 ¥44.36 / `2026-12-24+tier.1` 3 条
  ¥6.28），再落库写入 375 份快照、6 条仍无价；`usage_events` 原账未改
  （落库前后 `cost_before` 只随新记账增加，旧行的 `cost_usd` 仍为 NULL，对账表按
  `request_id` 并排显示「原账 — / 重算 ¥6.20」）。

