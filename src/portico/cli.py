"""命令行入口：`portico serve` / `portico plugin list|check`。"""
from __future__ import annotations

import argparse
import json
import sys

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

    kernel = Kernel(config)
    kernel.plugins.discover()
    if args.plugin_command == "list":
        kernel.plugins.validate()
        print(json.dumps(kernel.plugin_infos(), ensure_ascii=False, indent=2))
        return 0
    results = kernel.plugins.check()
    print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0 if all(item["ok"] for item in results) else 1


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
