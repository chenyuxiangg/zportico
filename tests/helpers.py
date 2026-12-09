"""测试辅助：生成插件目录、构造规范请求。"""
from __future__ import annotations

import itertools
from pathlib import Path

from portico.kernel.types import CanonicalRequest, ContentPart, Item, RequestContext

_counter = itertools.count(1)

MODELS_YAML = """
models:
  smart:
    - { provider: fake, model: fake-model, priority: 1 }
    - { provider: fake, model: fake-model-2, priority: 2 }
  novision:
    - { provider: fake, model: plain, priority: 1, caps: { vision: false, tools: false } }
  small:
    - { provider: fake, model: fake-small, priority: 1, caps: { context_window: 1000 } }
routing:
  default: smart
"""


def write_plugin(
    root: Path,
    plugin_id: str,
    *,
    manifest: str = "",
    code: str = "",
    module: str | None = None,
    entry: str | None = None,
    api: str = "1",
    dirname: str | None = None,
) -> Path:
    """在 root 下生成一个插件目录（plugin.toml + 入口模块）。"""
    module = module or f"portico_test_{next(_counter)}"
    directory = root / (dirname or plugin_id.replace(".", "_"))
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "plugin.toml").write_text(
        f'[plugin]\nid = "{plugin_id}"\nname = "{plugin_id}"\nversion = "0.1.0"\napi = "{api}"\n'
        f'entry = "{entry or f"{module}:Plugin"}"\n{manifest}\n',
        encoding="utf-8",
    )
    (directory / f"{module}.py").write_text(code, encoding="utf-8")
    return directory


def make_request(**kwargs) -> CanonicalRequest:
    data: dict = {
        "id": "req_1",
        "trace_id": "trace_1",
        "model": "smart",
        "items": [Item(type="message", role="user", content=[ContentPart(type="text", text="你好")])],
    }
    data.update(kwargs)
    return CanonicalRequest(**data)


def make_rc(**kwargs) -> RequestContext:
    data: dict = {"request_id": "req_1", "trace_id": "trace_1"}
    data.update(kwargs)
    return RequestContext(**data)


async def collect(agen) -> list:
    return [ev async for ev in agen]
