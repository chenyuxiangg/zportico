"""审批模式自检：auto 必须在启动时喊出来。

`approval_mode=auto` 意味着 bash / write / edit / git_* 一律不经人工确认直接执行。
容器里这只是「写容器内目录」，宿主原生之后它等于「直接在真实机器上动手」——
而这两种部署的差别只有一行配置。静默降级比报错更危险，所以启动时必须喊。
"""

from __future__ import annotations

import logging

import pytest


async def test_auto_approval_mode_warns_at_startup(make_harness, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="portico")
    harness = make_harness(config_overrides={"agent": {"approval_mode": "auto"}})
    await harness.start()
    try:
        messages = [record.getMessage() for record in caplog.records]
        assert any("approval_mode=auto" in message for message in messages), messages
        assert any("manual" in message for message in messages), messages
    finally:
        await harness.stop()


async def test_manual_approval_mode_stays_quiet(make_harness, caplog) -> None:
    caplog.set_level(logging.WARNING, logger="portico")
    harness = make_harness(config_overrides={"agent": {"approval_mode": "manual"}})
    await harness.start()
    try:
        messages = [record.getMessage() for record in caplog.records]
        assert not any("approval_mode=auto" in message for message in messages), messages
    finally:
        await harness.stop()


@pytest.mark.parametrize("mode", ["partition", "always"])
async def test_other_modes_stay_quiet(make_harness, caplog, mode: str) -> None:
    """partition / always 都会问人（只是问的范围不同），不该被当成降级告警。"""
    caplog.set_level(logging.WARNING, logger="portico")
    harness = make_harness(config_overrides={"agent": {"approval_mode": mode}})
    await harness.start()
    try:
        messages = [record.getMessage() for record in caplog.records]
        assert not any("approval_mode=auto" in message for message in messages), messages
    finally:
        await harness.stop()
