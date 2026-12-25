"""api.v1 的价目表与对账路由：`/pricing`（读/写）+ `/usage/reprice` + `/usage/snapshots`。

挂到 api.v1 的同一个 router 上（沿用它的错误格式、本机来源守卫与统一错误体）。

这里的边界很重要：

- **读**走 meter 能力的 `pricing_snapshot()`（合并后的生效价 + 每字段来自哪一层）；
- **写**只写 `budgets.yaml` 的 `pricing:` 段（经 `SettingsWriter`：校验 → `.bak` →
  原子替换），**不写**内置价目表，也不整份复制合并结果——否则以后改内置表这份
  部署就跟不上了；
- **对账**只读 `usage_events`、只写 `cost_snapshots`（`reprice(dry_run=True)` 连
  快照都不写），原账永远不动。

和 mcp 路由一样，这里只通过能力接口说话，不 import meter 插件模块本身——插件可以
被停用，依赖它的 Python 符号会把 api.v1 一起拖死。
"""

from __future__ import annotations

import inspect
from typing import Any

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, ConfigDict, Field

from portico.kernel.errors import GatewayError, InvalidRequest
from portico.kernel.settings import SettingsError

METER_CAPABILITY = "meter"


class PricingWrite(BaseModel):
    """写一份价目表覆盖。`pricing` 是「provider/model → 单价」的映射（差量）。"""

    model_config = ConfigDict(extra="forbid")

    pricing: dict[str, Any] = Field(default_factory=dict)
    #: 改了价就必须换版本号；省略时沿用 budgets.yaml 里已有的。
    version: str | None = None
    #: 改了 tiers/peak 就必须换它；省略时沿用已有的。
    tier_version: str | None = None


class RepriceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    since: str | None = None
    until: str | None = None
    #: 缺省就是 dry-run：界面先看差额，确认了再落库。
    dry_run: bool = True
    force: bool = False
    limit: int | None = Field(default=None, ge=1)


def _meter(runtime: Any) -> Any:
    meter = runtime.capabilities.get(METER_CAPABILITY)
    if meter is None:
        raise GatewayError(
            "计量能力未启用（meter.sqlite 插件未启动），价目表接口暂不可用",
            code="not_implemented",
            status=501,
        )
    return meter


async def _call(target: Any, *args: Any, **kwargs: Any) -> Any:
    """meter 的方法可能是同步的也可能是协程（第三方实现两种都有）。"""
    result = target(*args, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


def _deployments(runtime: Any) -> list[str]:
    """注册表里正在用的 `provider/model`：用来提示「这些型号没有价」。"""
    keys: list[str] = []
    registry = getattr(runtime, "registry", None)
    try:
        deployments = registry.all_deployments() if registry is not None else []
    except Exception:  # noqa: BLE001 - 注册表出问题不该让价目表打不开
        deployments = []
    for deployment in deployments:
        key = f"{deployment.provider}/{deployment.model}"
        if key not in keys:
            keys.append(key)
    return keys


def _budgets_overlay(runtime: Any) -> dict[str, Any]:
    """`budgets.yaml` 里这份部署实际写了什么（界面用它算「和生效价的差」）。"""
    try:
        return runtime.settings().budgets_pricing()
    except Exception as exc:  # noqa: BLE001 - 读不到就报空，别把整页拦住
        return {"path": "", "exists": False, "pricing": {}, "version": "", "tier_version": "", "error": str(exc)}


def _pricing_payload(runtime: Any, meter: Any) -> dict[str, Any]:
    snapshot = getattr(meter, "pricing_snapshot", None)
    if snapshot is None:
        raise GatewayError(
            "当前计量实现不支持导出价目表（缺少 pricing_snapshot）",
            code="not_implemented",
            status=501,
        )
    payload = dict(snapshot(models=_deployments(runtime)))
    payload["budgets"] = _budgets_overlay(runtime)
    # 界面要「按型号一行」编辑：把 meter 导出的行摊平成映射，省得前端再拼一遍。
    payload["effective"] = {
        row["key"]: {
            "rates": row.get("rates") or {},
            "source": row.get("source") or "",
            "tiers": row.get("tiers") or [],
            "peak": row.get("peak"),
            "origins": row.get("origins") or {},
        }
        for row in payload.get("rows") or []
    }
    return payload


def register_pricing_routes(router: APIRouter, *, runtime: Any, require_local_origin: Any) -> None:
    """把价目表 / 对账端点注册到 api.v1 的 router。"""

    @router.get("/pricing", summary="合并后的价目表（含分层来源、版本、币种、未配价型号）")
    async def get_pricing() -> dict[str, Any]:
        return _pricing_payload(runtime, _meter(runtime))

    @router.put("/pricing", summary="写入 budgets.yaml 的 pricing: 段并让 meter 重载")
    async def put_pricing(request: Request, body: PricingWrite) -> dict[str, Any]:
        require_local_origin(request)
        # 没有 meter 就别让人写价：写进去也没人读（501 比静默成功诚实）。
        _meter(runtime)
        try:
            result = runtime.settings().write_pricing(
                body.pricing, version=body.version, tier_version=body.tier_version
            )
        except SettingsError as exc:
            raise InvalidRequest(str(exc)) from exc
        applied = await runtime.apply_settings()
        # 重载可能失败（例如被别的插件硬依赖）；写盘已经成功，如实报告即可。
        return {
            "write": result.to_dict(),
            "applied": applied,
            "pricing": _pricing_payload(runtime, _meter(runtime)),
        }

    @router.post("/usage/reprice", summary="按当前价目表重算历史明细（默认 dry-run）")
    async def post_usage_reprice(request: Request, body: RepriceRequest) -> dict[str, Any]:
        require_local_origin(request)
        meter = _meter(runtime)
        reprice = getattr(meter, "reprice", None)
        if reprice is None:
            raise GatewayError(
                "当前计量实现不支持对账（缺少 reprice）", code="not_implemented", status=501
            )
        result = await _call(
            reprice,
            since=body.since,
            until=body.until,
            dry_run=body.dry_run,
            force=body.force,
            limit=body.limit,
        )
        return dict(result)

    @router.get("/usage/snapshots", summary="对账快照与原账并排（按 request_id 对齐）")
    async def get_usage_snapshots(
        since: str | None = Query(default=None, description="按快照时间过滤（ISO8601）"),
        until: str | None = Query(default=None, description="按快照时间过滤（ISO8601）"),
        price_version: str | None = Query(default=None, description="只看某个价目表版本"),
        request_id: str | None = Query(default=None, description="只看某一次调用"),
        limit: int = Query(default=200, ge=1, le=2000),
    ) -> dict[str, Any]:
        meter = _meter(runtime)
        view = getattr(meter, "reconciliation", None) or getattr(meter, "snapshots", None)
        if view is None:
            raise GatewayError(
                "当前计量实现不支持读对账快照", code="not_implemented", status=501
            )
        items = await _call(
            view,
            since=since,
            until=until,
            price_version=price_version,
            request_id=request_id,
            limit=limit,
        )
        return {
            "items": list(items),
            "price_version": getattr(meter, "price_version", None),
            "currency": getattr(meter, "currency", None),
        }
