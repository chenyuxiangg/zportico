#!/usr/bin/env python3
"""把旧 api_v1.db 的逐 token 事件迁移成无损 compact stream。

用法（在仓库根，先停服务）：

    PYTHONPATH=src .venv/bin/python scripts/compact-session-events.py \
        --db /opt/zportico/data/api_v1.db --backup --vacuum

先干跑看规模：

    PYTHONPATH=src .venv/bin/python scripts/compact-session-events.py \
        --db /opt/zportico/data/api_v1.db --dry-run

说明：迁移会删除旧的 `text.delta`/`reasoning.delta`/`tool_call.delta` 行，
换成每轮一条 `assistant.stream`；迁移后必须重启服务。VACUUM 会重写整个
数据库文件，耗时与库大小成正比，期间不要有其他进程写入。
"""

from __future__ import annotations

import argparse
import json
import sys

from portico.kernel.session_migration import compact_database


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="api_v1.db 路径")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写入")
    parser.add_argument("--backup", action="store_true", help="写入前生成 .pre-compact.bak")
    parser.add_argument("--vacuum", action="store_true", help="迁移后 VACUUM 回收文件空间")
    args = parser.parse_args(argv)

    try:
        stats = compact_database(
            args.db,
            dry_run=args.dry_run,
            vacuum=args.vacuum,
            backup=args.backup,
        )
    except Exception as exc:  # noqa: BLE001 - CLI 直接报错退出
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    if not args.dry_run:
        print("完成；重启服务后用 /events 抽查 assistant.stream。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
