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
cost = (未命中输入 × P_in + cached × P_cache_read
        + cache_write × P_cache_write + output_all × P_out) / 1_000_000
```

`cached` 被夹到 `input` 以内，防止厂商数据不一致时算出负成本——这条保留。

**四类厂商的 usage 语义差异（决定公式是否成立）：**

| 厂商 | `prompt_tokens` 含义 | 缓存写入 | 现状 |
|---|---|---|---|
| DeepSeek / MiniMax / 智谱 | 含命中部分 | 不单独计费 | 公式直接成立 |
| OpenAI 系 | 含命中部分 | 不单独计费（订阅制） | 成立 |
| Anthropic 系 | **不含**缓存写入部分 | 单独按 1.25×/2× 计 | `usage_from_dict` 已映射 `cache_creation_input_tokens`，成立 |
| Kimi | 含命中部分 | 单独计费，且**按 TTL 分 5min / 1h 两档** | 只有一档 `cache_write`，见 §8-Q4 |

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
  version: "2026-12-23"          # 写进 price_version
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
      source: platform.kimi.com/pricing（2026-12-23）
```

`source` 是给人看的，不进计算；`version` 是给账单看的，进 `price_version`。

## 4. 阶梯价与分时价：能不能算清

现在有一批型号的价格**不是一个数**：

- **按输入长度分档**：GLM-5 / 5.1 / 5-Turbo（`[0,32K)` 一档、`≥32K` 一档）、GLM-4.7 / 4.5-Air（还有输出长度档）、MiniMax 历史 M3（`≤/>512K`）；
- **按时段分档**：DeepSeek 高峰（北京时间周一至周五 9:00–12:00、14:00–18:00，法定节假日除外）是闲时的 2 倍；MiniMax `DeepSeek-Flash` 同样分高峰/闲时。

**这两档我们其实都有判断依据**，所以不必永远取一个「平均值」：

- 输入长度分档：`usage.input_tokens` 就在记录里，可以直接选档；
- 时段分档：`usage_events.ts` 是 ISO8601 UTC，转 `Asia/Shanghai` 就能判高峰。

**分两期做：**

- **P0（先能用）**：每个型号只写一档，取**标准档/闲时档**，文档与界面上标注「按标准价估算，DeepSeek 高峰时段实际约为 2 倍」。这是**低估**，方向安全（不会因为高估而误触预算），但要在 `max_turn_cost` 的说明里写清。
- **P1（算准）**：`pricing_book` 支持 `tiers:` 结构，`price_for` 从 `(provider, model)` 扩成 `price_for(provider, model, usage, ts)`，按上表选档。改动集中在 `meter_sqlite` 一个文件，`compute_cost` 签名不变（它拿到的已经是选好档的 `Price`）。

P0 先不做 tier 的另一理由：一旦带 tier，`price_version` 必须把「档位规则版本」也编码进去，否则历史账无法复现。这件事值得单独一次改动。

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
- **要重算历史时用对账命令，不 UPDATE**：`portico usage reprice --since ... --to ...` 按新表算出结果，写进 `cost_snapshots(request_id, price_version, cost, currency, created_at)`，两份账并排看。这条是 P1，不进 P0。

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

### P1（算准，另一个 PR）

1. `tiers:` 结构 + `price_for(..., usage, ts)` 选档（输入长度档、DeepSeek 高峰档）。
2. `portico usage reprice` 对账命令 + `cost_snapshots` 表。
3. 缓存写入 TTL 分档（Kimi / Anthropic）：`usage` 加 `cache_write_5m` / `cache_write_1h`，或在价目表里配「加权平均 TTL 比例」。

## 8. 需要你拍板的 6 个点

1. **币种**：全局 `CNY`（我的建议），还是保持 `USD` 并在价目表里折算？
   → **采纳：全局 CNY**（`currency` 默认跟价目表，CNY）。
2. **价目表放哪**：内置 `pricing_book.yaml`（我的建议，开箱即用、可被配置覆盖），还是只写进 `deploy/portico.container.yaml` 的 `plugins.meter.sqlite.config.pricing`（改价不用发版，但线上已部署的实例不会自动更新）？
   → **采纳：内置 `pricing_book.yaml`**，三层按字段合并。
3. **阶梯价 P0 取哪档**：标准档/闲时档（我的建议，低估、安全），还是最高档（高估、预算更早触发）？
   → **采纳：标准档/闲时档**（低估方向，预算更安全）。
4. **Kimi 缓存写入两档 TTL**：P0 先按 `kimi-k3` 的 5min 价（¥20/MTok）统一计，还是留空（显示 `—`，等 P1 做完 TTL 拆分）？
   → **采纳：先按 5min 价统一计**，P1 再拆 `cache_write_5m` / `cache_write_1h`。
5. **第一批价目表覆盖到哪**：`deploy/models.yaml` 的 40 个部署里，§9.1 已核对 **26 个**可直接落表（其中 `glm-4.5-flash` 一条存疑），§9.2 有 **9 个**待你逐条确认（滚动别名 / 已下架换代 / 官方页查不到），剩 **5 个** `zhipuai/*` 订阅钥匙归问题 6 —— 26 + 9 + 5 = 40，已全部有着落。
   → **采纳：按 §9.2 的处置原则落表**。40 个部署里 **36 个有价**，4 个故意留空显示 `—`：
   `zhipu/glm-4`、`zhipu/glm-4.5`、`zhipu/glm-4.5-airx`、`zhipu/glm-4v`（官方页查不到同档，编数字比留空更糟）。
6. **Coding Plan 订阅额度的 `zhipuai/*`**（§9.4）：按标价折算等价成本（A，我的建议），还是一律留空（B）？
   → **采纳：A**（按标价折算等价成本）。价目表与 `source` 里都注明「订阅额度，按标价折算」。

## 9. 第一版价目表（元 / 1M tokens）

来源：智谱开放平台 API 定价页、platform.kimi.com/pricing、MiniMax 开放平台定价、DeepSeek 定价页，均于 **2026-12-23** 核对。`—` 表示官方页面上没查到，需人工确认后才准许填。

### 9.1 已核对（可直接落表）

| `provider/model` | 输入 | 输出 | 缓存读 | 缓存写 | 备注 |
|---|---|---|---|---|---|
| `minimax/MiniMax-M4` | 5 | 20 | 0.30 | 0 | |
| `minimax/MiniMax-M3.1-Flash` | 1 | 4 | 0.10 | 0 | |
| `minimax/MiniMax-M3` | 2.10 | 8.40 | 0.42 | 0 | ≤512K 五折价；>512K 翻倍 |
| `deepseek/deepseek-v4-pro` | 4.5 | 13.5 | 0.15 | 0 | 闲时；高峰 ×2 |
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

## 10. 实施记录（P0 已完成）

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

已知遗留（进 P1，不阻塞）：

- 分档价仍按最低档算（低估）；`tiers:` + `price_for(provider, model, usage, ts)` 未做；
- 缓存写入 TTL 未拆分；历史账重算命令 `portico usage reprice` 未做；
- 字段名仍叫 `cost_usd`（实为「按 currency 计的成本」），改名留到 P2。
