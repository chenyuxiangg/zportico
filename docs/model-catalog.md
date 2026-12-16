# 模型目录：只展示能用的型号

模型选择器里的候选来自两处并集：厂商的 `GET /models` 列表，以及 LiteLLM 内置的型号表。
这两处都不保证「你这把钥匙现在真的调得动」：

- 没配密钥的厂商，以前也会把 LiteLLM 表里的型号列出来；
- LiteLLM 表里有历史型号、别的套餐型号、已经下线的型号；
- Portico 只会发 `chat/completions`，向量 / 图像 / 视频 / 语音 / 重排型号选中也用不了。

所以目录现在过三层筛子，**默认只把「能对话、有密钥、没被实测判定为不可用」的型号摆出来**。

## 三层筛子

| 层 | 规则 | 配置 |
| --- | --- | --- |
| 密钥 | 厂商有 `key` 引用但解析不到密钥时，`models` 直接为空 | 无可调，改 `secrets.yaml` |
| 类别 | 只保留 `text` / `multimodal` | `catalog.chat_only`（默认 `true`） |
| 实测 | 有可用清单时，只保留清单里的型号 | `catalog.keep_list`（默认 `models.yaml` 同目录的 `models.usable.yaml`） |

第三层是可选的：清单不存在时只走前两层；清单存在时按厂商裁剪，**清单里没出现过的厂商不裁剪**，
避免一份旧清单把新加的厂商整组藏起来。

## 生成可用清单：`portico models probe`

```bash
# 干跑：只列出会测哪些型号，不发请求
uv run portico models probe --dry-run

# 实测：并发 4，单型号超时 30s；结果写到 models.yaml 同目录的 models.usable.yaml
uv run portico models probe

# 只测指定型号（可重复；provider/model 或裸型号名都行）
# --only 是增量更新：没测到的厂商/型号在清单里保持原样，不会被抹掉
uv run portico models probe --only zhipu/glm-4.7 --only glm-5.3

# 报告走 JSON，方便脚本消费
uv run portico models probe --json
```

每个型号只发一次最小请求（`max_tokens: 1`），按状态码判定。判定分两档：

**确定不可用**（进 `failed`，从选择器剔除）：

- `401` → 密钥无效或无权限；
- `403` → 无权限（型号没开通、或这把 key 没被授权）；
- `404` → 型号不存在或未开通。

**暂时不可用**（进 `skipped`，**保留**在选择器里）：

- `402` → 余额 / 套餐额度不足；
- `429` → 限流，或套餐额度不足（智谱就用 429 表示「余额不足或无可用资源包，请充值」）；
- `5xx` / 超时 / 网络错误 → 厂商侧临时故障。

这一档的型号是**在售**的，充值或恢复后照常能用。把它们当「不可用」剔除，
等于把临时状态固化成永久消失——用户充了钱也看不见型号回来，必须记得重跑 probe。
线上实测（2026-12-16）：智谱按量档余额不足返回 429，MiniMax / DeepSeek / Kimi 正常，
方舟 `deepseek-v4-1-flash-1214-261214` 未开通返回 403、`-261017` 返回 200。

输出示例：

```text
实测完成：可用 31 / 暂时不可用 9 / 确定不可用 16（共 56）
可用清单：/Users/me/.portico/models.usable.yaml（2026-12-15T20:40:00+08:00）
网关下次重载目录（POST /api/v1/catalog/reload）后按清单展示型号。
暂时不可用的型号（保留在选择器里，充值或恢复后照常可用）：
  zhipu/glm-5.4  HTTP 429（限流，或额度/资源包不足）：余额不足或无可用资源包,请充值。
确定不可用的型号（已从选择器剔除）：
  zhipu/glm-5-code  HTTP 404（型号不存在或未开通）：model not found
```

清单文件长这样：

```yaml
version: 1
probed_at: 2026-12-15T20:40:00+08:00
providers:
  minimax:
    - MiniMax-M3.1-Flash
    - MiniMax-M4
  zhipu:
    - glm-4.7
    - glm-5.3
    - glm-5.4
failed:
  zhipu/glm-5-code: HTTP 404（型号不存在或未开通）：model not found
skipped:
  minimax/speech-02-hd: 非对话型号（语音）
  zhipu/glm-5.4: HTTP 429（限流，或额度/资源包不足）：余额不足或无可用资源包,请充值。
```

- `providers` 记的是「**没有被判定为不可用**」的型号：实测 200 的，加上本次暂时不可用的
  （余额不足、限流、厂商故障）——后者在售且充值即用，不该被清单永久剔除；
- 一个厂商一个型号都不通时，`providers` 里会留一个空列表（`zhipu: []`），表示这一组整体隐藏；
- 非对话型号不会发请求，只记进 `skipped` 方便核对，不进 `providers`；
- 清单里同时保留 `failed` / `skipped`，下次重跑前能直接看出为什么被裁掉、为什么被保留。

## 生效与回滚

- 清单写完不会自动热更：在界面上点顶栏「重载」，或调 `POST /api/v1/catalog/reload`。
- `GET /api/v1/catalog` 的响应里多一个 `keep_list` 段（路径、探测时间、各厂商可用数），方便核对当前用的是哪份清单。
- 想恢复「展示全部能对话的型号」：删掉 `models.usable.yaml` 再重载即可。
- 想连非对话型号也放出来（一般不需要）：`catalog.chat_only: false`。

## 配置

```yaml
# ~/.portico/portico.yaml
catalog:
  # 只保留 text / multimodal；向量、图像、视频、语音、重排选中也发不出 chat 请求。
  chat_only: true
  # 实测可用清单；留空 = models.yaml 同目录的 models.usable.yaml。
  # 相对路径按 models.yaml 所在目录解析。
  keep_list: ""
```

## 什么时候重跑 probe

- 新增或更换厂商密钥之后（新厂商不在旧清单里，不会被裁剪，但也不会被实测）；
- 厂商上新、下架型号，或套餐 / 额度变化之后；
- 报告里大量 `402`（余额不足）或 `429`（限流）时，换个时间重跑——这些型号本来就保留着，
  重跑只是为了刷新报告里的原因；
- 想让被剔除的型号回来（开通了、换密钥了）时重跑；
- 模型选择器里的型号明显变少，怀疑清单过期时。

探测会真的发请求（`max_tokens: 1`），按 50 个型号、并发 4 估算，通常 1–2 分钟，
费用可以忽略；如果厂商对空请求限流，调低 `--concurrency` 或加大 `--timeout` 再跑。

## 实现位置

- `src/portico/kernel/catalog.py`：厂商发现、三层筛子、`probe` 与清单读写；
- `src/portico/cli.py`：`portico models probe`；
- `src/portico/kernel/config.py`：`CatalogConfig`；
- `web/src/features/chat/ModelMenu.tsx`：选择器只列 `available` 且有型号的厂商。
