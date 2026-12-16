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
        uvicorn.run(
            create_app(config, config_path=args.config),
            host=config.server.host,
            port=config.server.port,
            log_level=config.log_level.lower(),
            workers=1,
        )
        return 0

    if args.command == "models":
        return asyncio.run(_models_probe(config, args))

    kernel = Kernel(config)
    kernel.plugins.discover()
    if args.plugin_command == "list":
        kernel.plugins.validate()
        print(json.dumps(kernel.plugin_infos(), ensure_ascii=False, indent=2))
        return 0
    results = kernel.plugins.check()
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(item["ok"] for item in results) else 1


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
