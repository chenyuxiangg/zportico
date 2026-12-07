from __future__ import annotations

from pathlib import Path

from helpers import collect, make_rc, make_request

from portico.kernel.harness import PluginHarness
from portico.kernel.plugins import PluginState
from portico.sdk import Deployment, ModelCaps

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "router_priority"

MODELS = """
models:
  auto:
    - { provider: fake, model: fake-smart, priority: 1 }
    - { provider: fake, model: fake-batch, priority: 2 }
    - { provider: fake, model: fake-fast, priority: 2, tags: [fast] }
    - { provider: fake, model: fake-tools, priority: 3, caps: { tools: true } }
    - { provider: fake, model: fake-vision, priority: 4, caps: { vision: true } }
  batch:
    - { provider: fake, model: fake-batch, priority: 2 }
  fast:
    - { provider: fake, model: fake-fast, priority: 2, tags: [fast] }
  other:
    - { provider: fake, model: fake-other, priority: 1 }
  tagged:
    - { provider: fake, model: fake-plain, priority: 1 }
    - { provider: fake, model: fake-tagged, priority: 1, tags: [fast] }
routing:
  default: auto
  rules:
    - { when: { task: "memory.extract" }, use: batch }
    - { when: { required_caps: [tools] }, use: batch }
    - { when: { tenant: "acme" }, use: fast }
    - { when: { labels: ["beta"] }, use: fast }
    - { when: { task: "other.task" }, use: other }
"""


async def _boot(tmp_path: Path, *, models: str = MODELS, **config):
    """起一个内核并加载 router.priority，返回 (harness, 插件实例)。"""
    models_path = tmp_path / "models.yaml"
    models_path.write_text(models, encoding="utf-8")
    harness = PluginHarness(root=tmp_path)
    harness.kernel.config.models_file = models_path
    await harness.start()
    record = await harness.load(PLUGIN_DIR, config=config or None)
    assert record.state is PluginState.ACTIVE, record.error
    plugin = harness.kernel.plugins.get("router.priority").instance
    return harness, plugin


def _candidates(harness: PluginHarness, alias: str) -> list[Deployment]:
    return harness.kernel.registry.resolve(alias)


# ---------- 排序 ----------

async def test_priority_order_and_stability(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto")
    ordered = plugin.rank_candidates(req, _candidates(h, "auto"))
    # priority 升序；priority 相同（fake-batch / fake-fast）保持注册表里的原有顺序
    assert [d.model for d in ordered] == [
        "fake-smart",
        "fake-batch",
        "fake-fast",
        "fake-tools",
        "fake-vision",
    ]
    assert plugin.route(req, ordered).model == "fake-smart"
    await h.stop()


async def test_prefer_tags_wins_within_same_priority(tmp_path):
    h, plugin = await _boot(tmp_path, prefer_tags=["fast"])
    req = make_request(model="tagged")
    ordered = plugin.rank_candidates(req, _candidates(h, "tagged"))
    assert [d.model for d in ordered] == ["fake-tagged", "fake-plain"]
    assert plugin.route(req, ordered).model == "fake-tagged"
    await h.stop()


async def test_tag_preference_only_affects_equal_priority(tmp_path):
    h, plugin = await _boot(tmp_path, prefer_tags=["fast"])
    req = make_request(model="auto")
    ordered = plugin.rank_candidates(req, _candidates(h, "auto"))
    # fake-smart 的 priority 更小，tag 偏好只在同一优先级内生效
    assert [d.model for d in ordered] == [
        "fake-smart",
        "fake-fast",
        "fake-batch",
        "fake-tools",
        "fake-vision",
    ]
    await h.stop()


# ---------- 能力偏好 ----------

async def test_declared_capability_support_ranks_first(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", required_caps={"vision"})
    ordered = plugin.rank_candidates(req, _candidates(h, "auto"))
    # fake-vision 明确支持 vision（虽然 priority 最大），排在未声明 caps 的候选之前
    assert ordered[0].model == "fake-vision"
    assert plugin.route(req, ordered).model == "fake-vision"
    await h.stop()


async def test_undeclared_caps_sits_between_support_and_refusal(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", required_caps={"vision"})
    candidates = [
        Deployment(provider="fake", model="refuses", priority=1, caps=ModelCaps(vision=False)),
        Deployment(provider="fake", model="undeclared", priority=2),
        Deployment(provider="fake", model="supports", priority=9, caps=ModelCaps(vision=True)),
    ]
    assert [d.model for d in plugin.rank_candidates(req, candidates)] == [
        "supports",
        "undeclared",
        "refuses",
    ]
    await h.stop()


async def test_no_capability_preference_without_required_caps(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto")
    candidates = [
        Deployment(provider="fake", model="refuses", priority=1, caps=ModelCaps(vision=False)),
        Deployment(provider="fake", model="undeclared", priority=1),
    ]
    # 没有 required_caps 时不看 caps：同优先级保持原有顺序
    assert [d.model for d in plugin.rank_candidates(req, candidates)] == [
        "refuses",
        "undeclared",
    ]
    await h.stop()


# ---------- 规则 ----------

async def test_rule_matches_task_metadata(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", metadata={"task": "memory.extract"})
    assert plugin.route(req, _candidates(h, "auto")).model == "fake-batch"
    # 没有 task 时回到默认排序
    plain = make_request(model="auto")
    assert plugin.route(plain, _candidates(h, "auto")).model == "fake-smart"
    await h.stop()


async def test_rule_matches_required_caps(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", required_caps={"tools"})
    assert plugin.route(req, _candidates(h, "auto")).model == "fake-batch"
    # 规则要求的能力被声明时命中（多声明一个也算命中）
    both = make_request(model="auto", required_caps={"tools", "vision"})
    assert plugin.route(both, _candidates(h, "auto")).model == "fake-batch"
    # 规则要求的能力没被声明时不命中 → 回退默认排序
    other = make_request(model="auto", required_caps={"audio"})
    assert plugin.route(other, _candidates(h, "auto")).model == "fake-smart"
    await h.stop()


async def test_rule_matches_other_metadata_key(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", metadata={"tenant": "acme"})
    assert plugin.route(req, _candidates(h, "auto")).model == "fake-fast"
    await h.stop()


async def test_rule_with_list_value_matches_by_containment(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", metadata={"labels": ["beta", "canary"]})
    assert plugin.route(req, _candidates(h, "auto")).model == "fake-fast"
    other = make_request(model="auto", metadata={"labels": ["stable"]})
    assert plugin.route(other, _candidates(h, "auto")).model == "fake-smart"
    await h.stop()


async def test_rule_switches_to_disjoint_alias(tmp_path):
    h, plugin = await _boot(tmp_path)
    # other 别名里的部署不在 auto 的候选里：策略级切换，直接用它
    req = make_request(model="auto", metadata={"task": "other.task"})
    assert plugin.route(req, _candidates(h, "auto")).model == "fake-other"
    await h.stop()


async def test_rule_falls_back_when_alias_has_no_capable_deployment(tmp_path):
    models = """
models:
  auto:
    - { provider: fake, model: fake-smart, priority: 1 }
  blind:
    - { provider: fake, model: fake-blind, priority: 1, caps: { vision: false } }
routing:
  default: auto
  rules:
    - { when: { task: "look" }, use: blind }
"""
    h, plugin = await _boot(tmp_path, models=models)
    # 规则指向的别名里没有满足 required_caps 的部署 → 回退默认排序
    req = make_request(model="auto", metadata={"task": "look"}, required_caps={"vision"})
    assert plugin.route(req, _candidates(h, "auto")).model == "fake-smart"
    await h.stop()


async def test_kernel_uses_rule_selected_alias(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", metadata={"task": "other.task"})
    await collect(h.kernel.stream_chat(req, make_rc()))
    assert h.fake_llm.requests[0].deployment.model == "fake-other"
    await h.stop()


async def test_first_matching_rule_wins(tmp_path):
    h, plugin = await _boot(tmp_path)
    # task 规则声明在 tenant 规则前面：命中 task 就用 batch，不再看 tenant
    req = make_request(model="auto", metadata={"task": "memory.extract", "tenant": "acme"})
    assert plugin.route(req, _candidates(h, "auto")).model == "fake-batch"
    await h.stop()


# ---------- 兜底 ----------

async def test_empty_candidates_returns_none(tmp_path):
    h, plugin = await _boot(tmp_path)
    assert plugin.route(make_request(model="auto"), []) is None
    await h.stop()


# ---------- 钩子与能力 ----------

async def test_hook_and_router_capability_are_available(tmp_path):
    h, plugin = await _boot(tmp_path)
    impls = h.kernel.hooks.impls("on_route")
    assert [impl.plugin_id for impl in impls] == ["router.priority"]
    assert impls[0].priority == 50
    assert h.kernel.capabilities.get_from("router.priority", "router") is plugin
    assert "router" in h.kernel.capabilities.names()
    # 钩子本身可用：返回第一个非 None 的结果
    req = make_request(model="auto")
    chosen = await h.kernel.hooks.first_result("on_route", req=req, candidates=_candidates(h, "auto"))
    assert chosen.model == "fake-smart"
    await h.stop()


# ---------- 端到端 ----------

async def test_kernel_routes_through_plugin(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", metadata={"task": "memory.extract"})
    events = await collect(h.kernel.stream_chat(req, make_rc()))
    assert [ev.type for ev in events] == ["start", "text.delta", "usage", "end"]
    assert h.fake_llm.requests[0].deployment.model == "fake-batch"
    await h.stop()


async def test_disabled_plugin_falls_back_to_first_candidate(tmp_path):
    h, plugin = await _boot(tmp_path)
    req = make_request(model="auto", metadata={"task": "memory.extract"})
    await collect(h.kernel.stream_chat(req, make_rc()))
    assert h.fake_llm.requests[0].deployment.model == "fake-batch"

    await h.kernel.disable_plugin("router.priority")
    assert h.kernel.capabilities.get_from("router.priority", "router") is None

    second = make_request(id="req_2", model="auto", metadata={"task": "memory.extract"})
    await collect(h.kernel.stream_chat(second, make_rc()))
    # 插件停用后内核退化为取第一个候选
    assert h.kernel.registry.resolve("auto")[0].model == "fake-smart"
    assert h.fake_llm.requests[1].deployment.model == "fake-smart"
    await h.stop()


async def test_invalid_config_fails_plugin_without_breaking_chat(tmp_path):
    models_path = tmp_path / "models.yaml"
    models_path.write_text(MODELS, encoding="utf-8")
    h = PluginHarness(root=tmp_path)
    h.kernel.config.models_file = models_path
    await h.start()
    record = await h.load(PLUGIN_DIR, config={"unknown_key": 1})
    assert record.state is PluginState.FAILED
    assert "配置非法" in (record.error or "")
    assert h.kernel.capabilities.get_from("router.priority", "router") is None

    # 配置非法不影响对话：内核退化取第一个候选
    events = await collect(h.kernel.stream_chat(make_request(model="auto"), make_rc()))
    assert any(ev.type == "end" for ev in events)
    assert h.fake_llm.requests[0].deployment.model == "fake-smart"
    await h.stop()
