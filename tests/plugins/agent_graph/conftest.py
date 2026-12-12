"""agent.graph 插件测试的模块加载与公共 fixtures。"""

from __future__ import annotations

import importlib.util
import sqlite3
import sys
from pathlib import Path

import pytest

from portico.kernel.storage import migrate

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "agent_graph"
MIGRATIONS = PLUGIN_DIR / "migrations"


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


@pytest.fixture(scope="session")
def graph_controller_cls():
    _load("portico_agent_graph_store")
    _load("portico_agent_graph_service")
    return _load("portico_agent_graph_controller").GraphController


@pytest.fixture
def conn():
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    migrate(connection, "agent.graph", MIGRATIONS)
    yield connection
    connection.close()


@pytest.fixture
def store(conn, graph_store_cls):
    return graph_store_cls(conn)


@pytest.fixture
def service(store, graph_service_cls):
    return graph_service_cls(store)
