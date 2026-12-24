"""meter.sqlite：Token 统计、成本计算与日汇总。

明细表 `usage_events` 只追加不更新；日汇总 `usage_daily` 在每次写入后增量维护，
报表与用量页直接读它。成本按合并后的价目表（内置 `kernel/pricing_book.yaml` <
`budgets.yaml` 的 `pricing:` < 插件配置 `pricing:`，每 1M tokens）计算，币种见
`currency`（缺省跟价目表，当前是 CNY），每条记录都带 `cost_currency`。
价格缺失时成本留空（NULL，界面显示「—」，不是 0），但价格版本照记，避免改价后
历史账单失真。

厂商没回 usage 时按 §07 兜底：优先用 LiteLLM 的分词器，不可用则按
"CJK 逐字 1 token、ASCII 每 4 字符 1 token" 粗估，并把来源标记为 `estimated`。
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import sqlite3
import threading
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.storage import migrate
from portico.sdk import (
    CanonicalRequest,
    CanonicalResponse,
    PluginBase,
    Usage,
    UsageRecord,
    hook,
)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"

#: p95 近似用的样本窗口：每个分组只保留最近的 N 个时延样本
LATENCY_WINDOW = 512
#: 估算时最多等 LiteLLM 分词器的秒数（导入要十几秒，不能占住请求路径）
ESTIMATE_WAIT_S = 1.0
#: request.started 上下文缓存的上限（正常流程都会在 on_llm_post 里取走）
PENDING_LIMIT = 2048
#: 内存里保留的日汇总分组数上限
GROUP_CACHE_LIMIT = 4096

#: summary 的分组维度 -> SQL 表达式
GROUP_EXPRESSIONS: dict[str, str] = {
    "model": "model",
    "alias": "alias",
    "client": "client",
    "task": "task_id",
    "day": "substr(ts, 1, 10)",
}

#: query / summary 支持的等值过滤列
FILTER_COLUMNS = (
    "alias",
    "provider",
    "model",
    "client",
    "task_id",
    "status",
    "conversation_id",
    "trace_id",
)

_RELATIVE_RE = re.compile(r"^(\d+)\s*([smhdw])$")
_RELATIVE_UNITS = {
    "s": timedelta(seconds=1),
    "m": timedelta(minutes=1),
    "h": timedelta(hours=1),
    "d": timedelta(days=1),
    "w": timedelta(weeks=1),
}


class Config(BaseModel):
    """插件配置：多余键直接报错（extra=forbid）。"""

    model_config = ConfigDict(extra="forbid")

    #: 价格表：键是 `provider/model`，值是「每 1M token」的单价，币种见 currency。
    #: 它覆盖内置价目表（`src/portico/kernel/pricing_book.yaml`）与 budgets.yaml，按字段合并。
    pricing: dict[str, dict[str, Any]] = Field(default_factory=dict)
    #: 价格与账单的币种（USD / CNY）。表里的数字按这个币种解释，界面按它显示符号。
    #: 留空则用内置价目表声明的币种（当前是 CNY）。
    currency: Literal["USD", "CNY"] | None = None
    #: 价格版本：报表里记录它，改价后历史账单不失真。留空则用内置价目表的 version。
    price_version: str = ""
    #: 换一份价目表（内网/离线部署）：留空用随代码发布的 `kernel/pricing_book.yaml`。
    pricing_book: str | None = None
    #: 落库文件名；缺省用内核的默认库
    db_name: str | None = None
    #: 厂商没回 usage 时是否本地估算
    estimate: bool = True


@dataclass(frozen=True)
class Price:
    """某个 `provider/model` 的价格（每 1M tokens，币种见价目表 / 配置的 currency）。"""

    input: float = 0.0
    output: float = 0.0
    cached_read: float = 0.0
    cached_write: float = 0.0
    #: 价格出处（厂商定价页 / 「按某型号同价」等），只给人排查用，不参与计算。
    source: str = ""

    @classmethod
    def from_mapping(cls, data: dict[str, Any]) -> Price:
        def number(key: str) -> float:
            try:
                return float(data.get(key, 0.0))
            except (TypeError, ValueError):
                return 0.0

        return cls(
            input=number("input"),
            output=number("output"),
            cached_read=number("cached_read"),
            cached_write=number("cached_write"),
            source=str(data.get("source") or ""),
        )


@dataclass
class _GroupAgg:
    """单个日汇总分组的增量状态。

    `ttft_sum/ttft_count` 维护平均 TTFT（精确，覆盖分组内全部样本）；
    `latencies` 只留最近 `LATENCY_WINDOW` 个时延样本，p95 由它近似。
    """

    ttft_sum: float = 0.0
    ttft_count: int = 0
    latencies: deque[int] = field(default_factory=lambda: deque(maxlen=LATENCY_WINDOW))


def compute_cost(usage: Usage, price: Price | None) -> float | None:
    """§07 的成本公式：价格缺失时返回 None（成本留空，但价格版本照记）。

    （输入 − 缓存命中）× 输入价 + 缓存命中 × 缓存读价 + 缓存写入 × 缓存写价 + 输出 × 输出价，
    推理 token 计入输出。缓存命中数被夹到输入以内，避免厂商数据不一致时算出负成本。
    """
    if price is None:
        return None
    cached = min(usage.cached_tokens, usage.input_tokens)
    output = usage.output_tokens + usage.reasoning_tokens
    total = (
        (usage.input_tokens - cached) * price.input
        + cached * price.cached_read
        + usage.cache_write_tokens * price.cached_write
        + output * price.output
    )
    return total / 1_000_000


@dataclass(frozen=True)
class PricingBook:
    """合并后的价目表 + 它的元信息（版本、币种、汇率）。"""

    models: dict[str, Price] = field(default_factory=dict)
    #: 内置价目表的版本（`YYYY-MM-DD`），写进 usage_events.price_version
    version: str = ""
    #: 内置价目表声明的币种；插件配置显式给了 currency 时以配置为准
    currency: str | None = None
    #: 美元等外币标价折算成本币的汇率（仅兜底外国模型时用）
    exchange_rates: dict[str, float] = field(default_factory=dict)


def default_pricing_book() -> Path | None:
    """随代码发布的内置价目表路径；找不到（例如被裁剪的安装）时返回 None。"""
    try:
        import portico
    except ImportError:
        return None
    module_file = getattr(portico, "__file__", None)
    if not module_file:
        return None
    path = Path(module_file).parent / "kernel" / "pricing_book.yaml"
    return path if path.is_file() else None


def load_pricing(
    config_pricing: dict[str, dict[str, Any]],
    budgets_file: Path | None,
    book_path: Path | str | None = None,
) -> PricingBook:
    """三层合并价格表，后层按字段覆盖前层。

    优先级：内置价目表 ``pricing_book.yaml`` < ``budgets.yaml`` 的 ``pricing:`` 段
    < 插件配置 ``plugins.meter.sqlite.config.pricing``。只写一个字段就只改那个字段
    （例如只写 ``output``，输入价与缓存价沿用下层）。

    ``book_path`` 留空用随代码发布的价目表；读不到时降级为空表（不影响记账，
    只是成本留空），并把版本留给上层配置。
    """
    merged: dict[str, dict[str, Any]] = {}
    version = ""
    book_currency: str | None = None
    exchange_rates: dict[str, float] = {}

    path = Path(book_path).expanduser() if book_path is not None else default_pricing_book()
    document: Any = None
    if path is not None and path.is_file():
        try:
            document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except (OSError, yaml.YAMLError):
            document = None
    section = document.get("pricing_book") if isinstance(document, dict) else None
    if isinstance(section, dict):
        version = str(section.get("version") or "")
        currency_value = section.get("currency")
        if isinstance(currency_value, str) and currency_value.strip():
            book_currency = currency_value.strip().upper()
        rates = section.get("exchange_rates")
        if isinstance(rates, dict):
            for code, rate in rates.items():
                try:
                    exchange_rates[str(code).strip().upper()] = float(rate)
                except (TypeError, ValueError):
                    continue
        models = section.get("models")
        if isinstance(models, dict):
            for key, value in models.items():
                if isinstance(value, dict):
                    merged[str(key)] = dict(value)

    if budgets_file is not None:
        budgets = Path(budgets_file).expanduser()
        if budgets.is_file():
            try:
                document = yaml.safe_load(budgets.read_text(encoding="utf-8")) or {}
            except (OSError, yaml.YAMLError):
                document = {}
            section = document.get("pricing") if isinstance(document, dict) else None
            if isinstance(section, dict):
                for key, value in section.items():
                    if isinstance(value, dict):
                        merged.setdefault(str(key), {}).update(value)
    for key, value in config_pricing.items():
        merged.setdefault(key, {}).update(value)
    return PricingBook(
        models={key: Price.from_mapping(value) for key, value in merged.items()},
        version=version,
        currency=book_currency,
        exchange_rates=exchange_rates,
    )


def _is_cjk(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF  # 基本区
        or 0x3400 <= code <= 0x4DBF  # 扩展 A
        or 0xF900 <= code <= 0xFAFF  # 兼容表意
        or 0x3000 <= code <= 0x303F  # CJK 标点
        or 0xFF00 <= code <= 0xFFEF  # 全角
    )


def rough_token_count(text: str) -> int:
    """兜底估算：CJK 逐字 1 token，其余非 ASCII 字符 1 token，ASCII 每 4 字符 1 token。"""
    cjk = 0
    ascii_chars = 0
    other = 0
    for ch in text:
        if ch.isascii():
            ascii_chars += 1
        elif _is_cjk(ch):
            cjk += 1
        else:
            other += 1
    return int(math.ceil(cjk + other + ascii_chars / 4))


def request_text(req: CanonicalRequest) -> str:
    """请求侧文本：条目 + 注入的系统块。"""
    parts = [item.text() for item in req.items]
    parts.extend(block.text for block in req.system_blocks)
    return "\n".join(part for part in parts if part)


def response_text(resp: CanonicalResponse) -> str:
    """响应侧文本：已生成的条目。"""
    return "\n".join(item.text() for item in resp.items if item.text())


_counter_holder: list[Callable[..., int] | None] = []
_counter_event = threading.Event()


def _load_counter() -> None:
    """导入 LiteLLM 并取它的分词器（只做一次）。"""
    counter: Callable[..., int] | None = None
    try:
        # 插件没有出网权限：禁用 LiteLLM 导入时的价格表联网刷新，只用本地映射
        os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")
        import litellm

        counter = getattr(litellm, "token_counter", None)
        if counter is not None:
            try:
                counter(model="gpt-4o", text="a")  # 预热分词器，别让第一次请求替它买单
            except Exception:  # noqa: BLE001
                pass
    except Exception:  # noqa: BLE001
        counter = None
    _counter_holder.append(counter)
    _counter_event.set()


def preload_counter() -> None:
    """后台预热分词器：导入 LiteLLM 要十几秒，不能占住请求路径。"""
    if _counter_holder or _counter_event.is_set():
        return
    threading.Thread(target=_load_counter, name="portico-meter-litellm", daemon=True).start()


def litellm_counter(timeout: float = 0.0) -> Callable[..., int] | None:
    """取 LiteLLM 的分词器；超时或不可用时返回 None（调用方改用粗略估算）。"""
    if _counter_holder:
        return _counter_holder[0]
    if timeout > 0 and _counter_event.wait(timeout):
        return _counter_holder[0] if _counter_holder else None
    return None


def count_tokens(counter: Callable[..., int] | None, model: str, text: str) -> int:
    """优先用 LiteLLM 的分词器，失败则回退到粗略估算。"""
    if counter is not None:
        try:
            return int(counter(model=model, text=text))
        except Exception:  # noqa: BLE001
            pass
    return rough_token_count(text)


def _iso(moment: datetime) -> str:
    """统一的 ISO8601 UTC 表示（定长微秒，方便按字符串比较时间范围）。"""
    return moment.astimezone(UTC).isoformat(timespec="microseconds")


def parse_time(value: Any, *, end: bool = False) -> datetime | None:
    """解析时间过滤条件：ISO 日期/时间、纪元秒或相对时间（如 "7d"）。

    相对时间一律是"距今 N"，与 `since`/`until` 的方向无关。
    只给日期时，`since` 取当天零点，`until` 取当天末尾。
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=UTC)
        return moment.astimezone(UTC)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return datetime.fromtimestamp(float(value), UTC)
    text = str(value).strip()
    if not text:
        return None
    match = _RELATIVE_RE.match(text.lower())
    if match:
        amount = int(match.group(1))
        return datetime.now(UTC) - _RELATIVE_UNITS[match.group(2)] * amount
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=UTC)
    moment = moment.astimezone(UTC)
    if end and len(text) <= 10:
        moment = moment.replace(hour=23, minute=59, second=59, microsecond=999999)
    return moment


def percentile95(samples: list[int]) -> float | None:
    """最近秩法取 p95（近似：只统计分组内最近的 `LATENCY_WINDOW` 个样本）。"""
    if not samples:
        return None
    ordered = sorted(samples)
    index = max(0, math.ceil(0.95 * len(ordered)) - 1)
    return float(ordered[index])


def _as_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)


def _where(filters: dict[str, Any]) -> tuple[list[str], list[Any]]:
    """把过滤条件翻译成 SQL 片段（参数化，不拼字符串）。"""
    clauses: list[str] = []
    params: list[Any] = []
    since = parse_time(filters.get("since"))
    until = parse_time(filters.get("until"), end=True)
    if since is not None:
        clauses.append("ts >= ?")
        params.append(_iso(since))
    if until is not None:
        clauses.append("ts <= ?")
        params.append(_iso(until))
    for column in FILTER_COLUMNS:
        value = filters.get(column)
        if value is not None:
            clauses.append(f"{column} = ?")
            params.append(value)
    return clauses, params


class SqliteMeter:
    """`meter` 能力的实现：落库、日汇总维护、查询与聚合。"""

    def __init__(
        self,
        conn: sqlite3.Connection,
        pricing: dict[str, Price],
        price_version: str,
        *,
        currency: str = "CNY",
        estimate: bool = True,
        publish: Callable[[str, dict[str, Any]], Awaitable[None]] | None = None,
    ) -> None:
        self._conn = conn
        self._pricing = pricing
        self._price_version = price_version
        self._currency = (currency or "CNY").upper()
        self._estimate = estimate
        self._publish = publish
        self._lock = asyncio.Lock()
        self._groups: dict[tuple[str, str, str, str, str, str], _GroupAgg] = {}

    # ---------- 写入 ----------

    async def record(self, record: UsageRecord) -> None:
        """记一条用量（request_id 幂等：重复记录直接忽略）。"""
        await self._write(record)

    def price_for(self, provider: str, model: str) -> Price | None:
        """按 `provider/model` 查价格；没有配置就是 None。"""
        return self._pricing.get(f"{provider}/{model}")

    @property
    def currency(self) -> str:
        """价格与 cost 字段的币种。"""
        return self._currency

    @property
    def price_version(self) -> str:
        """价目表版本（`YYYY-MM-DD`）：写进每条记录，改价后旧账仍能对上号。"""
        return self._price_version

    async def _write(self, record: UsageRecord) -> bool:
        cost = record.cost_usd
        if cost is None:
            cost = compute_cost(record.usage, self.price_for(record.provider, record.model))
        # 有成本就带币种：账单不能只给一个数字，历史行（NULL）按当时的 USD 口径解释。
        currency = (record.cost_currency or self._currency) if cost is not None else None
        record = record.model_copy(
            update={
                "cost_usd": cost,
                "cost_currency": currency,
                "price_version": record.price_version or self._price_version,
            }
        )
        row = self._row(record)
        async with self._lock:
            with self._conn:
                group = self._group(row)
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO usage_events ("
                    " request_id, ts, trace_id, conversation_id, task_id, node_id,"
                    " client, endpoint, alias, provider, model, input_tokens, output_tokens,"
                    " reasoning_tokens, cached_tokens, cache_write_tokens, usage_source,"
                    " cost_usd, cost_currency, price_version, injected_memory_tokens,"
                    " injected_kb_tokens, ttft_ms, latency_ms, status, retries"
                    ") VALUES ("
                    " :request_id, :ts, :trace_id, :conversation_id, :task_id, :node_id,"
                    " :client, :endpoint, :alias, :provider, :model, :input_tokens, :output_tokens,"
                    " :reasoning_tokens, :cached_tokens, :cache_write_tokens, :usage_source,"
                    " :cost_usd, :cost_currency, :price_version, :injected_memory_tokens,"
                    " :injected_kb_tokens, :ttft_ms, :latency_ms, :status, :retries"
                    ")",
                    row,
                )
                if cursor.rowcount == 0:
                    return False  # request_id 重复：忽略，日汇总也不重复累加
                self._apply(group, row)
                self._upsert_daily(row, group)
        if self._publish is not None:
            await self._publish("usage.recorded", record.model_dump())
        return True

    @staticmethod
    def _row(record: UsageRecord) -> dict[str, Any]:
        usage = record.usage
        return {
            "request_id": record.request_id,
            "ts": _iso(record.ts),
            "trace_id": record.trace_id,
            "conversation_id": record.conversation_id,
            "task_id": record.task_id,
            "node_id": record.node_id,
            "client": record.client,
            "endpoint": record.endpoint,
            "alias": record.alias,
            "provider": record.provider,
            "model": record.model,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "reasoning_tokens": usage.reasoning_tokens,
            "cached_tokens": usage.cached_tokens,
            "cache_write_tokens": usage.cache_write_tokens,
            "usage_source": usage.source,
            "cost_usd": record.cost_usd,
            "cost_currency": record.cost_currency,
            "price_version": record.price_version,
            "injected_memory_tokens": usage.injected_memory_tokens,
            "injected_kb_tokens": usage.injected_kb_tokens,
            "ttft_ms": record.ttft_ms,
            "latency_ms": record.latency_ms,
            "status": record.status,
            "retries": record.retries,
        }

    def _group(self, row: dict[str, Any]) -> _GroupAgg:
        """取分组聚合状态；首次遇到该分组时从库里回填已有样本。"""
        day = row["ts"][:10]
        # SQLite 的唯一索引把 NULL 视为互不相等，主键列统一存空串，日汇总才能命中同一条
        key = (
            day,
            row["alias"] or "",
            row["provider"],
            row["model"],
            row["client"] or "",
            row["task_id"] or "",
        )
        group = self._groups.get(key)
        if group is None:
            group = _GroupAgg()
            self._seed(group, row)
            if len(self._groups) >= GROUP_CACHE_LIMIT:
                self._groups.clear()  # 分组太多时整体重建，状态会从库里回填
            self._groups[key] = group
        return group

    def _seed(self, group: _GroupAgg, row: dict[str, Any]) -> None:
        """用库里已有的明细回填分组状态（重启后也不会把平均值算错）。"""
        day = row["ts"][:10]
        next_day = (datetime.fromisoformat(day) + timedelta(days=1)).date().isoformat()
        cursor = self._conn.execute(
            "SELECT ttft_ms, latency_ms FROM usage_events"
            " WHERE alias IS ? AND provider IS ? AND model IS ? AND client IS ? AND task_id IS ?"
            "   AND ts >= ? AND ts < ?",
            (
                row["alias"],
                row["provider"],
                row["model"],
                row["client"],
                row["task_id"],
                f"{day}T00:00:00.000000+00:00",
                f"{next_day}T00:00:00.000000+00:00",
            ),
        )
        for ttft_ms, latency_ms in cursor:
            if ttft_ms is not None:
                group.ttft_sum += ttft_ms
                group.ttft_count += 1
            if latency_ms is not None:
                group.latencies.append(latency_ms)

    @staticmethod
    def _apply(group: _GroupAgg, row: dict[str, Any]) -> None:
        if row["ttft_ms"] is not None:
            group.ttft_sum += row["ttft_ms"]
            group.ttft_count += 1
        if row["latency_ms"] is not None:
            group.latencies.append(row["latency_ms"])

    def _upsert_daily(self, row: dict[str, Any], group: _GroupAgg) -> None:
        day = row["ts"][:10]
        avg_ttft = group.ttft_sum / group.ttft_count if group.ttft_count else None
        p95_latency = percentile95(list(group.latencies))
        # NULL 传播：没配价的请求不能把这一组的成本拉成 0（0 是「免费」的意思）。
        # 全组都没价 → cost_usd 保持 NULL；部分有价 → 记有价之和，另记未计价条数。
        unpriced = 0 if row["cost_usd"] is not None else 1
        self._conn.execute(
            "INSERT INTO usage_daily ("
            " day, alias, provider, model, client, task_id, requests, input_tokens,"
            " output_tokens, cached_tokens, cost_usd, cost_currency, unpriced_requests,"
            " avg_ttft_ms, p95_latency_ms, errors"
            ") VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?)"
            " ON CONFLICT(day, alias, provider, model, client, task_id) DO UPDATE SET"
            "  requests = requests + 1,"
            "  input_tokens = usage_daily.input_tokens + excluded.input_tokens,"
            "  output_tokens = usage_daily.output_tokens + excluded.output_tokens,"
            "  cached_tokens = usage_daily.cached_tokens + excluded.cached_tokens,"
            "  cost_usd = CASE WHEN excluded.cost_usd IS NULL THEN usage_daily.cost_usd"
            "    ELSE COALESCE(usage_daily.cost_usd, 0) + excluded.cost_usd END,"
            "  cost_currency = COALESCE(excluded.cost_currency, usage_daily.cost_currency),"
            "  unpriced_requests = usage_daily.unpriced_requests + excluded.unpriced_requests,"
            "  avg_ttft_ms = COALESCE(excluded.avg_ttft_ms, usage_daily.avg_ttft_ms),"
            "  p95_latency_ms = COALESCE(excluded.p95_latency_ms, usage_daily.p95_latency_ms),"
            "  errors = usage_daily.errors + excluded.errors",
            (
                day,
                row["alias"] or "",
                row["provider"],
                row["model"],
                row["client"] or "",
                row["task_id"] or "",
                row["input_tokens"],
                row["output_tokens"],
                row["cached_tokens"],
                row["cost_usd"],
                row["cost_currency"],
                unpriced,
                avg_ttft,
                p95_latency,
                1 if row["status"] == "failed" else 0,
            ),
        )

    # ---------- 查询 ----------

    async def query(self, **filters: Any) -> list[dict[str, Any]]:
        """查明细（usage_events），返回字典列表，按时间倒序。"""
        clauses, params = _where(filters)
        sql = "SELECT * FROM usage_events"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY ts DESC"
        limit = filters.get("limit")
        if limit is not None:
            sql += " LIMIT ?"
            params.append(int(limit))
        return [dict(row) for row in self._conn.execute(sql, params)]

    async def summary(self, **filters: Any) -> dict[str, Any]:
        """按 group_by 聚合：model / alias / client / task / day。"""
        group_by = str(filters.get("group_by") or "model")
        expression = GROUP_EXPRESSIONS.get(group_by)
        if expression is None:
            raise ValueError(
                f"未知的 group_by：{group_by}（可选：{'、'.join(sorted(GROUP_EXPRESSIONS))}）"
            )
        clauses, params = _where(filters)
        where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
        # 成本列不加 COALESCE：SUM 全为 NULL 时结果就是 NULL，表示「这些请求都没配价」。
        # 免费型号的 0 会正常累加成 0——0 与 NULL 必须能分辨出来。
        rows = self._conn.execute(
            "SELECT " + expression + " AS grp,"
            " COUNT(*) AS requests,"
            " COALESCE(SUM(input_tokens), 0) AS input_tokens,"
            " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
            " COALESCE(SUM(cached_tokens), 0) AS cached_tokens,"
            " SUM(cost_usd) AS cost_usd,"
            " SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_requests,"
            " SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS errors,"
            " AVG(ttft_ms) AS avg_ttft_ms"
            " FROM usage_events" + where + " GROUP BY grp ORDER BY requests DESC, grp",
            params,
        ).fetchall()
        total = self._conn.execute(
            "SELECT COUNT(*) AS requests,"
            " COALESCE(SUM(input_tokens), 0) AS input_tokens,"
            " COALESCE(SUM(output_tokens), 0) AS output_tokens,"
            " COALESCE(SUM(cached_tokens), 0) AS cached_tokens,"
            " SUM(cost_usd) AS cost_usd,"
            " SUM(CASE WHEN cost_usd IS NULL THEN 1 ELSE 0 END) AS unpriced_requests,"
            " SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS errors,"
            " AVG(ttft_ms) AS avg_ttft_ms"
            " FROM usage_events" + where,
            params,
        ).fetchone()
        groups = [
            {
                "key": row["grp"],
                "requests": row["requests"],
                "input_tokens": row["input_tokens"],
                "output_tokens": row["output_tokens"],
                "cached_tokens": row["cached_tokens"],
                "cost_usd": row["cost_usd"],
                "unpriced_requests": row["unpriced_requests"] or 0,
                "errors": row["errors"],
                "avg_ttft_ms": row["avg_ttft_ms"],
            }
            for row in rows
        ]
        return {
            "group_by": group_by,
            "filters": {
                "since": filters.get("since"),
                "until": filters.get("until"),
                **{column: filters.get(column) for column in FILTER_COLUMNS},
            },
            "totals": {
                "requests": total["requests"],
                "input_tokens": total["input_tokens"],
                "output_tokens": total["output_tokens"],
                "cached_tokens": total["cached_tokens"],
                "cost_usd": total["cost_usd"],
                "currency": self._currency,
                "unpriced_requests": total["unpriced_requests"] or 0,
                "errors": total["errors"],
                "avg_ttft_ms": total["avg_ttft_ms"],
            },
            "groups": groups,
        }

    async def daily(self, **filters: Any) -> list[dict[str, Any]]:
        """读日汇总（usage_daily）：报表与用量页直接用它。"""
        clauses: list[str] = []
        params: list[Any] = []
        since = parse_time(filters.get("since"))
        until = parse_time(filters.get("until"), end=True)
        if since is not None:
            clauses.append("day >= ?")
            params.append(since.date().isoformat())
        if until is not None:
            clauses.append("day <= ?")
            params.append(until.date().isoformat())
        for column in ("alias", "provider", "model", "client", "task_id"):
            value = filters.get(column)
            if value is not None:
                clauses.append(f"{column} = ?")
                params.append(value)
        sql = "SELECT * FROM usage_daily"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY day DESC, requests DESC"
        rows = []
        for row in self._conn.execute(sql, params):
            item = dict(row)
            for column in ("alias", "client", "task_id"):
                if item.get(column) == "":
                    item[column] = None
            rows.append(item)
        return rows


class Plugin(PluginBase):
    """meter.sqlite：把每次调用的 token、成本与时延落进 SQLite。"""

    config_model = Config

    def __init__(self) -> None:
        self._cfg: Config | None = None
        self._conn: sqlite3.Connection | None = None
        self._meter: SqliteMeter | None = None
        self._pending: dict[str, dict[str, Any]] = {}

    async def setup(self, ctx: Any) -> None:
        cfg: Config = ctx.config
        self._cfg = cfg
        conn = ctx.storage.sqlite(name=cfg.db_name) if cfg.db_name else ctx.storage.sqlite()
        migrate(conn, ctx.plugin_id, MIGRATIONS_DIR)
        self._conn = conn
        book = load_pricing(
            cfg.pricing,
            getattr(ctx.runtime.config, "budgets_file", None),
            cfg.pricing_book or None,
        )
        # 版本号：插件配置显式写了就用它（运维对账口径），否则用内置价目表的 version。
        # 币种同理：配置优先，其次价目表声明的币种，最后兜底 CNY。
        self._meter = SqliteMeter(
            conn,
            book.models,
            cfg.price_version or book.version or "unknown",
            currency=cfg.currency or book.currency or "CNY",
            estimate=cfg.estimate,
            publish=ctx.events.publish,
        )
        ctx.capabilities.provide("meter", self._meter)
        ctx.events.subscribe("request.started", self._on_request_started)
        preload_counter()

    async def teardown(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        self._meter = None

    # ---------- 钩子 ----------

    @hook("on_llm_post")
    async def on_llm_post(self, req: CanonicalRequest, resp: CanonicalResponse) -> None:
        """响应结束（含 cancelled / failed）时记账：已产生的 token 照算。"""
        meter = self._meter
        if meter is None:
            return
        request_id = resp.request_id or req.id
        context = self._pending.pop(request_id, None) or {}
        usage = resp.usage
        if self._needs_estimate(resp):
            usage = await self._estimate(req, resp)
        deployment = req.deployment
        # 把成本写回响应：api.v1 落库的 usage_json 与 turn 卡片上的费用都读它。
        # （meter 的 cost 列保留同名，币种由 pricing.currency 决定。）
        if usage.cost_usd is None:
            price = meter.price_for(
                resp.provider or (deployment.provider if deployment else "unknown"),
                resp.model or (deployment.model if deployment else "unknown"),
            )
            if price is not None:
                target = resp.usage if usage is resp.usage else usage
                target.cost_usd = compute_cost(usage, price)
                target.cost_currency = meter.currency
                # 版本取 meter 生效的那个（插件配置 > 价目表 version），与落库口径一致。
                target.price_version = getattr(meter, "price_version", None)
        record = UsageRecord(
            request_id=request_id,
            ts=datetime.now(UTC),
            trace_id=req.trace_id,
            conversation_id=req.conversation_id or context.get("conversation_id"),
            task_id=_as_str(req.metadata.get("task_id")),
            node_id=_as_str(req.metadata.get("node_id")),
            client=context.get("client") or _as_str(req.metadata.get("client")),
            endpoint=context.get("endpoint") or _as_str(req.metadata.get("endpoint")),
            alias=self._alias(req, resp),
            provider=resp.provider or (deployment.provider if deployment else None) or "unknown",
            model=resp.model or (deployment.model if deployment else None) or "unknown",
            usage=usage,
            status=resp.status,
            ttft_ms=resp.ttft_ms,
            latency_ms=resp.latency_ms,
            retries=max(0, (resp.attempts or 1) - 1),
        )
        await meter.record(record)

    # ---------- 内部 ----------

    def _alias(self, req: CanonicalRequest, resp: CanonicalResponse) -> str | None:
        """别名：优先取响应里的；没有部署信息时请求里的 model 还是别名。"""
        if resp.alias:
            return resp.alias
        if req.deployment is None:
            return req.model or None
        return None

    def _needs_estimate(self, resp: CanonicalResponse) -> bool:
        cfg = self._cfg
        usage = resp.usage
        return bool(
            cfg is not None
            and cfg.estimate
            and usage.source == "provider"
            and usage.input_tokens == 0
            and usage.output_tokens == 0
            and (resp.items or resp.status == "cancelled")
        )

    async def _estimate(self, req: CanonicalRequest, resp: CanonicalResponse) -> Usage:
        """厂商没给 usage 时本地估算，并把来源标记成 estimated。"""
        provider = resp.provider or ""
        model = resp.model or ""
        target = f"{provider}/{model}" if provider and model else (model or "unknown")
        counter = await asyncio.to_thread(litellm_counter, ESTIMATE_WAIT_S)
        prompt = request_text(req)
        completion = response_text(resp)
        input_tokens, output_tokens = await asyncio.gather(
            asyncio.to_thread(count_tokens, counter, target, prompt),
            asyncio.to_thread(count_tokens, counter, target, completion),
        )
        return resp.usage.model_copy(
            update={
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "source": "estimated",
            }
        )

    def _on_request_started(self, name: str, payload: dict[str, Any]) -> None:
        """缓存入口上下文（client / endpoint），on_llm_post 取走即删。"""
        request_id = payload.get("request_id")
        if not request_id:
            return
        if len(self._pending) >= PENDING_LIMIT:
            for key in list(self._pending)[: len(self._pending) - PENDING_LIMIT + 1]:
                self._pending.pop(key, None)
        self._pending[request_id] = {
            "client": payload.get("client"),
            "endpoint": payload.get("endpoint"),
            "conversation_id": payload.get("conversation_id"),
        }
