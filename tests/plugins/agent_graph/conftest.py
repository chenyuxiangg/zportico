"""agent.graph 插件测试的模块加载（插件目录不在包路径内，用 importlib 加载）。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "agent_graph"


def _load(name: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def graph_store_cls():
    return _load("portico_agent_graph_store").GraphStore


@pytest.fixture(scope="session")
def graph_service_cls():
    _load("portico_agent_graph_store")
    return _load("portico_agent_graph_service").GraphService
