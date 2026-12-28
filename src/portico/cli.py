"""命令行入口：`portico serve` / `portico plugin list|check` / `portico models probe`。"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

from . import __version__
from .kernel import Kernel, load_config


def _parser() -> argparse.ArgumentParser:
    # 子命令也接受 -c；用 SUPPRESS 避免子解析器的默认值覆盖顶层已给的值
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "-c", "--config", default=argparse.SUPPRESS, help="配置文件路径（默认 ~/.portico/portico.yaml）"
    )

    parser = argparse.ArgumentParser(prog="portico", description="Portico 个人大模型网关")
    parser.add_argument("-c", "--config", default=None, help="配置文件路径（默认 ~/.portico/portico.yaml）")
    sub = parser.add_subparsers(dest="command", required=True)

    serve = sub.add_parser("serve", parents=[common], help="启动网关")
    serve.add_argument("--host", default=None)
    serve.add_argument("--port", type=int, default=None)

    sub.add_parser("version", parents=[common], help="显示版本")

    plugin = sub.add_parser("plugin", parents=[common], help="插件管理")
    plugin_sub = plugin.add_subparsers(dest="plugin_command", required=True)
    plugin_sub.add_parser("list", parents=[common], help="列出插件与状态")
    plugin_sub.add_parser("check", parents=[common], help="校验清单、钩子签名、权限与依赖环")

    models = sub.add_parser("models", parents=[common], help="模型目录维护")
    models_sub = models.add_subparsers(dest="models_command", required=True)
    probe = models_sub.add_parser(
        "probe", parents=[common], help="逐型号实测可用性，写出可用清单"
    )
    probe.add_argument(
        "--timeout", type=float, default=None, help="单个型号的超时秒数（默认 30）"
    )
    probe.add_argument(
        "--concurrency", type=int, default=None, help="并发探测数（默认 4）"
    )
    probe.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="PROVIDER/MODEL",
        help="只测这些型号，可重复",
    )
    probe.add_argument(
        "--output",
        default=None,
        help="可用清单路径（默认 models.yaml 同目录 models.usable.yaml）",
    )
    probe.add_argument(
        "--dry-run", action="store_true", help="只列出要测的型号，不发请求"
    )
    probe.add_argument("--json", action="store_true", help="以 JSON 输出报告")

    usage = sub.add_parser("usage", parents=[common], help="用量与账单")
    usage_sub = usage.add_subparsers(dest="usage_command", required=True)
    reprice = usage_sub.add_parser(
        "reprice",
        parents=[common],
        help="按当前价目表重算历史明细，结果追加进 cost_snapshots（只追加不 UPDATE）",
    )
    reprice.add_argument(
        "--since", default=None, help="起点（ISO8601 / epoch / 相对时间如 7d），含"
    )
    reprice.add_argument("--until", default=None, help="终点（同上），含")
    reprice.add_argument(
        "--dry-run", action="store_true", help="只算不写：先看看差额有多大"
    )
    reprice.add_argument(
        "--force",
        action="store_true",
        help="重算并覆盖同一价目表版本已有的快照（默认跳过已算过的明细）",
    )
    reprice.add_argument("--limit", type=int, default=None, help="本次最多处理多少条")
    reprice.add_argument("--json", action="store_true", help="以 JSON 输出报告")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "version":
        print(__version__)
        return 0

    config = load_config(args.config)
    if args.command == "serve":
        import uvicorn

        from .kernel.app import create_app

        if args.host:
            config.server.host = args.host
        if args.port:
            config.server.port = args.port
        # 有界优雅停机：SSE 长连接不会无限期把 SIGTERM 拖到 systemd 的
        # TimeoutStopSec（90s）SIGKILL，进而跳过关机收口与写者租约释放。
        shutdown_timeout = float(config.server.shutdown_timeout_s or 0.0)
        uvicorn.run(
            create_app(config, config_path=args.config),
            host=config.server.host,
            port=config.server.port,
            log_level=config.log_level.lower(),
            workers=1,
            timeout_graceful_shutdown=shutdown_timeout or None,
        )
        return 0

    if args.command == "models":
        return asyncio.run(_models_probe(config, args))

    if args.command == "usage":
        return asyncio.run(_usage_reprice(config, args))

    kernel = Kernel(config)
    kernel.plugins.discover()
    if args.plugin_command == "list":
        kernel.plugins.validate()
        print(json.dumps(kernel.plugin_infos(), ensure_ascii=False, indent=2))
        return 0
    results = kernel.plugins.check()
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(item["ok"] for item in results) else 1


async def _usage_reprice(config, args) -> int:
    """`portico usage reprice`：按当前价目表重算历史明细，结果追加进 cost_snapshots。

    只读 usage_events、只写 cost_snapshots —— 「当时花了多少」永远不被改写。
    """
    kernel = Kernel(config, config_path=args.config)
    try:
        await kernel.startup()
        meter = None
        record = None
        for plugin_record in kernel.plugins.records():
            if "meter" in plugin_record.manifest.provides:
                record = plugin_record
                break
        if record is not None:
            meter = kernel.capabilities.get_from(record.manifest.id, "meter")
        if meter is None or not hasattr(meter, "reprice"):
            print(
                "没有可用的 meter.sqlite 插件（或该 meter 不支持 reprice）：检查插件是否启用",
                file=sys.stderr,
            )
            return 1
        report = await meter.reprice(
            since=args.since,
            until=args.until,
            dry_run=args.dry_run,
            force=args.force,
            limit=args.limit,
        )
    finally:
        await kernel.shutdown()

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    currency = report.get("currency") or ""
    scope = f"{report.get('since') or '最早'} → {report.get('until') or '现在'}"
    print(f"对账范围：{scope}，价目表版本 {report.get('price_version')}（{currency}）")
    print(f"扫描 {report['scanned']} 条明细，其中没配价 {report['unpriced_requests']} 条")
    print(
        f"重算后总额 {report['cost_after']:.4f}，原账 {report['cost_before']:.4f}，"
        f"差额 {report['delta']:+.4f}；金额有变化的 {report['changed']} 条"
    )
    if args.dry_run:
        print("dry-run：只算不写，未落任何快照。")
    else:
        print(f"已追加 {report['written']} 条快照到 cost_snapshots（usage_events 未改动）。")
    groups = report.get("groups") or {}
    if groups:
        print("按原价目表版本分组：")
        for version, item in sorted(groups.items()):
            print(
                f"  {version}: {item['requests']} 条，"
                f"{item['cost_before']:.4f} → {item['cost_after']:.4f}"
            )
    return 0


async def _models_probe(config, args) -> int:
    """`portico models probe`：实测每个对话型号，把能调的写进可用清单。"""
    kernel = Kernel(config, config_path=args.config)
    keys = kernel.vendor_keys()
    needs_key = [vendor for vendor in config.vendors if vendor.key]
    if needs_key and not keys:
        print(
            "没有任何厂商密钥可用：检查 vendors 的 key 引用与 secrets.yaml",
            file=sys.stderr,
        )
        return 1
    await kernel.catalog.discover(config.vendors, keys=keys)
    report = await kernel.catalog.probe(
        path=Path(args.output) if args.output else None,
        timeout_s=args.timeout,
        concurrency=args.concurrency,
        only=args.only,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    if report.get("dry_run"):
        candidates = report.get("candidates") or []
        print(f"将探测 {len(candidates)} 个型号（未发请求）：")
        for key in candidates:
            print(f"  {key}")
        return 0

    failed = report.get("failed") or {}
    skipped = report.get("skipped") or {}
    usable = report.get("usable") or []
    print(
        f"实测完成：可用 {len(usable)} / 暂时不可用 {len(skipped)}"
        f" / 确定不可用 {len(failed)}（共 {report.get('total', 0)}）"
    )
    if report.get("path"):
        print(f"可用清单：{report['path']}（{report.get('probed_at', '')}）")
        print("网关下次重载目录（POST /api/v1/catalog/reload）后按清单展示型号。")
    else:
        print("没有可写清单的路径（未配置 models_file），本次只输出报告。")
    if skipped:
        print("暂时不可用的型号（保留在选择器里，充值或恢复后照常可用）：")
        for key, detail in skipped.items():
            print(f"  {key}  {detail}")
    if failed:
        print("确定不可用的型号（已从选择器剔除）：")
        for key, detail in failed.items():
            print(f"  {key}  {detail}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
