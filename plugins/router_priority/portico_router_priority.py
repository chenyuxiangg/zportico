"""router.priority：按规则、能力与优先级挑一个部署。

M0 的选择策略（自上而下）：

1. **规则**：模型注册表 ``routing.rules`` 里第一条命中的规则生效（策略级高于请求级）：
   把候选换成该规则 ``use`` 指向的别名下的部署——已在候选里就收窄；与请求别名不相交时
   直接取注册表里该别名下满足 ``required_caps`` 的部署。该别名下没有可用部署时回退默认排序，
   且不再看后续规则。
2. **能力偏好**：请求声明了 ``required_caps`` 时，明确支持这些能力的候选靠前；
   未声明 ``caps`` 的候选排在"明确支持"之后、"明确不支持"之前。
3. **优先级**：``Deployment.priority`` 升序；同一优先级保持注册表里的原有顺序（排序稳定）。
4. **tag 偏好**：命中 ``prefer_tags`` 的候选在同一优先级内靠前。

M0 不做故障转移、健康检查与熔断（计划在 M1 的 ``feat/failover`` 落地）：
``_healthy()`` 是留给那一层的接入点，M0 恒为真。
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from portico.sdk import CanonicalRequest, Deployment, PluginBase, hook


class Config(BaseModel):
    model_config = ConfigDict(extra="forbid")

    prefer_tags: list[str] = Field(default_factory=list)
    sticky: bool = False  # M0 保留字段：会话级粘住同一部署，M1 启用


def _value_matches(expected: Any, actual: Any) -> bool:
    """规则里的期望值与请求 metadata 的实际值是否相等（期望值是列表时按"包含"匹配）。"""
    if isinstance(expected, (list, tuple, set)):
        if isinstance(actual, (list, tuple, set)):
            return all(item in actual for item in expected)
        return actual in expected
    return expected == actual


class Plugin(PluginBase):
    """默认路由器：规则 → 能力偏好 → 优先级 → tag 偏好。"""

    config_model = Config

    def __init__(self) -> None:
        self._ctx: Any = None
        self._prefer_tags: list[str] = []

    async def setup(self, ctx: Any) -> None:
        self._ctx = ctx
        self._prefer_tags = list(ctx.config.prefer_tags)
        ctx.capabilities.provide("router", self)

    async def teardown(self) -> None:
        self._ctx = None

    # ---------- 钩子 ----------

    @hook("on_route")
    async def on_route(
        self, req: CanonicalRequest, candidates: list[Deployment]
    ) -> Deployment | None:
        """内核路由钩子：内部转调 router 能力的同名方法。"""
        return self.route(req, candidates)

    # ---------- 能力：router ----------

    def route(self, req: CanonicalRequest, candidates: list[Deployment]) -> Deployment | None:
        """从候选里挑一个部署；候选为空返回 None（内核据此报 no_candidate）。"""
        if not candidates:
            return None
        chosen = self._apply_rules(req, candidates)
        if chosen is not None:
            return chosen
        ordered = self.rank_candidates(req, candidates)
        return ordered[0] if ordered else None

    def rank_candidates(
        self, req: CanonicalRequest, candidates: list[Deployment]
    ) -> list[Deployment]:
        """按策略给候选排序：健康 → 能力偏好 → 优先级 → tag 偏好 → 原有顺序。"""
        required = set(req.required_caps)
        keyed = [
            (
                (
                    0 if self._healthy(deployment) else 1,
                    self._cap_rank(deployment, required),
                    deployment.priority,
                    self._tag_rank(deployment),
                    index,
                ),
                deployment,
            )
            for index, deployment in enumerate(candidates)
        ]
        keyed.sort(key=lambda item: item[0])  # 稳定排序：末位下标保证同键时保持原顺序
        return [deployment for _, deployment in keyed]

    # ---------- 规则 ----------

    def _apply_rules(
        self, req: CanonicalRequest, candidates: list[Deployment]
    ) -> Deployment | None:
        """按声明顺序找第一条命中的规则；没有规则可用时返回 None（走默认排序）。"""
        registry = self._registry()
        for rule in self._rules():
            use = rule.get("use")
            if not isinstance(use, str) or not use:
                continue
            when = rule.get("when")
            if not isinstance(when, dict):
                when = {}
            if not self._rule_matches(when, req):
                continue
            allowed = {d.key for d in registry.deployments(use)} if registry else set()
            subset = [d for d in candidates if d.key in allowed]
            if not subset and registry is not None:
                # 策略级切换：规则指向的别名与请求别名不相交，直接取该别名下满足能力的部署
                subset = [
                    d
                    for d in registry.deployments(use)
                    if d.enabled and self._caps_ok(d, req.required_caps)
                ]
            if subset:
                return self.rank_candidates(req, subset)[0]
            # 规则命中但该别名下没有可用部署：回退默认排序，不再看后续规则
            return None
        return None

    @staticmethod
    def _caps_ok(deployment: Deployment, required: set[str]) -> bool:
        """与内核一致：只排除明确不支持的候选；未声明 caps 时放行。"""
        if not required or deployment.caps is None:
            return True
        return all(deployment.caps.supports(cap) is not False for cap in required)

    @staticmethod
    def _rule_matches(when: dict[str, Any], req: CanonicalRequest) -> bool:
        """when 的每个键都要命中：metadata 同名值相等（列表按包含），required_caps 全覆盖。"""
        for key, expected in when.items():
            if key == "required_caps":
                if isinstance(expected, str):
                    required = {expected}
                else:
                    required = {str(cap) for cap in (expected or [])}
                if not required.issubset(req.required_caps):
                    return False
                continue
            if not _value_matches(expected, req.metadata.get(key)):
                return False
        return True

    def _rules(self) -> list[dict[str, Any]]:
        registry = self._registry()
        if registry is None:
            return []
        try:
            rules = registry.routing().rules
        except Exception:  # noqa: BLE001
            return []
        return [rule for rule in rules if isinstance(rule, dict)]

    # ---------- 排序细节 ----------

    @staticmethod
    def _cap_rank(deployment: Deployment, required: set[str]) -> tuple[int, int]:
        """能力档位与明确支持数：档位越小越靠前。"""
        if not required:
            return (0, 0)
        caps = deployment.caps
        if caps is None:
            return (1, 0)  # 未声明 caps：排在明确支持之后、明确不支持之前
        supports = sum(1 for cap in required if caps.supports(cap) is True)
        refuses = sum(1 for cap in required if caps.supports(cap) is False)
        if refuses and not supports:
            return (2, supports)  # 明确不支持
        if supports:
            return (0, supports)  # 明确支持：支持得越多越靠前
        return (1, 0)  # 声明了 caps 但没有明确结论

    def _tag_rank(self, deployment: Deployment) -> int:
        """命中 prefer_tags 的靠前；靠前程度按配置里的顺序。"""
        tags = set(deployment.tags)
        for index, tag in enumerate(self._prefer_tags):
            if tag in tags:
                return index
        return len(self._prefer_tags)

    @staticmethod
    def _healthy(deployment: Deployment) -> bool:
        """M1（feat/failover）接入点：熔断状态与厂商健康检查。

        M0 不做故障转移 / 健康检查 / 熔断，这里恒为真。届时健康检查失败的候选
        会被排到后面，配合内核的尝试循环退到下一个候选。
        """
        return True

    def _registry(self) -> Any:
        ctx = self._ctx
        return getattr(ctx.runtime, "registry", None) if ctx is not None else None
