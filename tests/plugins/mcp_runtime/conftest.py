"""mcp.runtime 插件测试的模块加载。"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest

PLUGIN_DIR = Path(__file__).resolve().parents[3] / "plugins" / "mcp_runtime"

# 插件是「一个目录一个 sys.path 条目」的多模块布局（见 kernel/plugins.py）：
# 直接按文件加载时没有那条路径，跨模块 import 会失败。
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))


def _load(name: str):
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, PLUGIN_DIR / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="session")
def mcp_module():
    """主模块。常量与 SSE 解析都从这里取，测试不必关心它们定义在哪个文件。"""
    module = _load("portico_mcp_runtime")
    if not hasattr(module, "parse_sse_block"):
        transports = _load("portico_mcp_transports")
        module.parse_sse_block = transports.parse_sse_block
    return module
