#!/usr/bin/env python3
"""把已有的 `turn.context` / `request.bound` 完整请求摘要换成瘦身引用形式。

用法（**先停服务**：迁移要改写几百 MB 的行，库里不能有并发写）：

    python3 scripts/slim-request-traces.py --db /opt/zportico/data/api_v1.db --dry-run
    python3 scripts/slim-request-traces.py --db /opt/zportico/data/api_v1.db --backup

说明：

- 只改写 `payload.request`；行的 id / turn_id / seq / stream_seq / created_at 一律不动，
  `turn.context` 的 message_id / alias / compactions 原样保留（重启对账锚点与同步通道靠它们）。
- header（工具集 + 系统块）按摘要去重：一个会话里同一份 header 只在首次出现的行写全量，
  其余行写 `ref` 指向那一行。
- 幂等：已经是瘦身形式的行只用来推进 header 缓存，不会二次改写。
- **不做 VACUUM**：删掉的空间进空闲页，文件不会变小。要回收磁盘另跑 VACUUM（同样需停服）。
- 只依赖标准库：线上宿主机没有 portico 包，也能直接跑。
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import shutil
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any

#: 瘦身后的表示由这个模块定义（与写入路径共用，避免两套格式漂移）。
DEFAULT_TRACE_MODULE = (
    Path(__file__).resolve().parents[1] / "plugins" / "api_v1" / "portico_api_v1_trace.py"
)
TRACE_TYPES = ("turn.context", "request.bound")


def load_trace(module_path: Path) -> Any:
    """按路径加载瘦身处模块（宿主机上没有 portico 包，不能走正常 import）。"""
    spec = importlib.util.spec_from_file_location("portico_api_v1_trace", module_path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"无法加载瘦身处模块：{module_path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _backup(db: Path) -> list[str]:
    """把库与它的 WAL/SHM 一起拷走：三者合起来才是一份完整的备份。"""
    stamp = time.strftime("%Y%m%d-%H%M%S")
    copied: list[str] = []
    for suffix in ("", "-wal", "-shm"):
        source = Path(f"{db}{suffix}")
        if not source.exists():
            continue
        target = Path(f"{db}.pre-slim-{stamp}{suffix}.bak")
        shutil.copy2(source, target)
        copied.append(str(target))
    return copied


def slim_database(
    db: str | Path,
    *,
    dry_run: bool = False,
    backup: bool = False,
    trace_module: Path = DEFAULT_TRACE_MODULE,
) -> dict[str, Any]:
    """把库里所有请求留痕换成瘦身形式，返回统计。"""
    trace = load_trace(Path(trace_module))
    path = Path(db)
    stats: dict[str, Any] = {
        "rows_scanned": 0,
        "rows_rewritten": 0,
        "rows_already_slim": 0,
        "rows_skipped": 0,
        "full_header_rows": 0,
        "ref_header_rows": 0,
        "bytes_before": 0,
        "bytes_after": 0,
        "backup": [],
    }
    if backup and not dry_run:
        stats["backup"] = _backup(path)

    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    try:
        sessions = [
            str(row[0])
            for row in conn.execute(
                "SELECT DISTINCT session_id FROM session_events"
                " WHERE type IN (?, ?) ORDER BY session_id",
                TRACE_TYPES,
            )
        ]
        for session_id in sessions:
            rows = conn.execute(
                "SELECT id, turn_id, seq, stream_seq, payload_json FROM session_events"
                " WHERE session_id = ? AND type IN (?, ?) ORDER BY stream_seq",
                (session_id, *TRACE_TYPES),
            ).fetchall()
            #: 这一会话里最近一次写了全量 header 的那一行。
            last: dict[str, Any] | None = None
            updates: list[tuple[str, str]] = []
            for row in rows:
                stats["rows_scanned"] += 1
                raw = row["payload_json"] or "{}"
                before = len(raw.encode("utf-8"))
                stats["bytes_before"] += before
                try:
                    payload = json.loads(raw)
                except json.JSONDecodeError:
                    stats["rows_skipped"] += 1
                    stats["bytes_after"] += before
                    continue
                request = payload.get("request") if isinstance(payload, dict) else None
                if not isinstance(request, dict):
                    stats["rows_skipped"] += 1
                    stats["bytes_after"] += before
                    continue
                own_ref = {
                    "turn_id": row["turn_id"],
                    "seq": row["seq"],
                    "stream_seq": row["stream_seq"],
                }
                if trace.is_slim(request):
                    # 已经是瘦身形式：只推进 header 缓存，不改写。
                    stats["rows_already_slim"] += 1
                    stats["bytes_after"] += before
                    header = request["header"]
                    ref = own_ref if header.get("full") else header.get("ref")
                    if isinstance(ref, dict):
                        last = {"digest": header.get("digest"), "ref": ref}
                    continue
                digest = trace.header_digest(
                    list(request.get("tools") or []), list(request.get("system_blocks") or [])
                )
                if last is not None and last.get("digest") == digest:
                    slim = trace.slim_request(request, header_full=False, header_ref=last["ref"])
                    stats["ref_header_rows"] += 1
                else:
                    slim = trace.slim_request(request, header_full=True)
                    stats["full_header_rows"] += 1
                    last = {"digest": digest, "ref": own_ref}
                payload["request"] = slim
                encoded = json.dumps(payload, ensure_ascii=False, default=str)
                stats["bytes_after"] += len(encoded.encode("utf-8"))
                stats["rows_rewritten"] += 1
                updates.append((encoded, str(row["id"])))
            if updates and not dry_run:
                with conn:
                    conn.executemany(
                        "UPDATE session_events SET payload_json = ? WHERE id = ?", updates
                    )
    finally:
        conn.close()
    return stats


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="api_v1.db 路径")
    parser.add_argument("--dry-run", action="store_true", help="只统计，不写入")
    parser.add_argument("--backup", action="store_true", help="写入前生成 .pre-slim-*.bak")
    parser.add_argument(
        "--trace-module",
        default=str(DEFAULT_TRACE_MODULE),
        help="瘦身处模块路径（默认取仓库里的 plugins/api_v1/portico_api_v1_trace.py）",
    )
    args = parser.parse_args(argv)

    try:
        stats = slim_database(
            args.db,
            dry_run=args.dry_run,
            backup=args.backup,
            trace_module=Path(args.trace_module),
        )
    except Exception as exc:  # noqa: BLE001 - CLI 直接报错退出
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 1
    print(json.dumps(stats, ensure_ascii=False, indent=2))
    saved = stats["bytes_before"] - stats["bytes_after"]
    print(
        f"载荷 {stats['bytes_before'] / 1048576:.1f} MB → {stats['bytes_after'] / 1048576:.1f} MB"
        f"（省 {saved / 1048576:.1f} MB）；文件不会变小，要回收磁盘另跑 VACUUM。",
        file=sys.stderr,
    )
    if not args.dry_run:
        print("完成；重启服务后用 /events 抽查 request.bound 的 header/items。", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
