#!/usr/bin/env python3
"""能力表核对：把 models.yaml 里的每个部署都拿厂商真机试一遍。

用途：能力表（`src/portico/kernel/model_caps.py`）里的每个数字都该能指着
一次实测跑出来。这个脚本读线上配置与密钥，逐个部署试它声明的思考档位，
把厂商的判决打印出来——表与现实对不上时这里会红。

用法（容器内）：

    python3 scripts/probe-model-caps.py --config /app/config --secrets /data/secrets.yaml

只读配置、只发极小的请求（max_tokens=1~64），不改任何配置。
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

import yaml  # noqa: E402

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from portico.kernel.model_caps import EFFORT_OFF, lookup_capability  # noqa: E402

#: LiteLLM 认的厂商前缀（配置里写的是别名）。
PREFIX = {"zhipu": "zai", "zhipuai": "zai", "kimi": "moonshot"}


def load_yaml(path: Path) -> dict:
    if not path.exists():
        return {}
    return yaml.safe_load(path.read_text(encoding="utf-8")) or {}


def secret_name(spec: str | None) -> str:
    text = str(spec or "")
    if text.startswith("${secret:") and text.endswith("}"):
        return text[len("${secret:") : -1]
    return ""


#: 这些报错是账号状态（余额、限流），不是「厂商不认这个参数」。
_ACCOUNT_MARKERS = ("余额不足", "无可用资源包", "insufficient_balance", "RateLimit")


def deployments(models: dict) -> list[tuple[str, dict]]:
    """models.yaml 里的所有部署（别名 → 部署列表）。"""
    out: list[tuple[str, dict]] = []
    for alias, items in (models.get("models") or {}).items():
        for item in items or []:
            out.append((str(alias), dict(item)))
    return out


def _is_account_problem(text: str) -> bool:
    """余额不足 / 限流是账号状态，不能算「能力表写错了」。"""
    return any(marker in text for marker in _ACCOUNT_MARKERS)


def main() -> int:
    parser = argparse.ArgumentParser(description="核对能力表与厂商真机")
    parser.add_argument("--config", default="/app/config", help="配置目录（portico.yaml 在里面）")
    parser.add_argument("--secrets", default="/data/secrets.yaml", help="密钥文件")
    parser.add_argument("--max-tokens", type=int, default=64)
    parser.add_argument("--only", default="", help="只测某个部署（provider/model）")
    args = parser.parse_args()

    config_dir = Path(args.config)
    config = load_yaml(config_dir / "portico.yaml")
    models = load_yaml(config_dir / "models.yaml")
    secrets = {
        str(k): str(v)
        for k, v in (load_yaml(Path(args.secrets)) or {}).items()
        if isinstance(v, str)
    }

    vendors = {
        str(v.get("provider")): {
            "base_url": v.get("base_url"),
            "key": secret_name(v.get("key")),
        }
        for v in (config.get("vendors") or [])
    }

    import litellm

    litellm.suppress_debug_info = True

    failures = 0
    for alias, item in deployments(models):
        provider = str(item.get("provider") or "")
        model = str(item.get("model") or "")
        key_name = f"{provider}/{model}"
        if args.only and args.only != key_name:
            continue
        capability = lookup_capability(provider, model)
        vendor = vendors.get(provider) or {}
        api_key = secrets.get(vendor.get("key") or "")
        prefix = PREFIX.get(provider, provider)

        print(f"\n=== {alias} · {key_name} ===")
        if capability is None:
            print("  能力表：没有登记（带档位的请求会被网关拒绝）")
            continue
        print(
            f"  能力表：窗口 {capability.context_window} / 输出 {capability.max_output_tokens}"
            f" / 档位 {'、'.join(capability.reasoning_efforts) or '（无）'}"
            f" / 思考 {capability.thinking}"
        )
        if not api_key:
            print("  跳过：没有密钥")
            continue

        levels = list(capability.reasoning_efforts)
        if capability.can_disable_thinking:
            levels.append(EFFORT_OFF)
        for level in levels:
            body = (
                {"thinking": {"type": "disabled"}}
                if level == EFFORT_OFF
                else {"reasoning_effort": level}
            )
            try:
                litellm.completion(
                    model=f"{prefix}/{model}",
                    api_base=vendor.get("base_url"),
                    api_key=api_key,
                    messages=[{"role": "user", "content": "hi"}],
                    max_tokens=args.max_tokens,
                    stream=False,
                    timeout=60,
                    extra_body=body,
                )
                print(f"  {level:8s} → 厂商接受")
            except Exception as exc:  # noqa: BLE001 - 探针只记判决
                text = f"{type(exc).__name__}: {str(exc)[:200]}"
                if _is_account_problem(text):
                    # 余额不足 / 限流：账号状态，不是能力表写错了。
                    print(f"  {level:8s} → 账号暂时不可用（余额或限流），跳过判定")
                    continue
                print(f"  {level:8s} → 厂商拒绝：{text}")
                failures += 1

    print(f"\n结论：{failures} 个档位被厂商拒绝（余额/限流不计入）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
