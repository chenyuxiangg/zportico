"""配置平面：三个 YAML 文件的唯一写入口。

写配置与写密钥是两件原子性不同的事，所以分开处理：

- 配置（`portico.yaml` / `models.yaml`）：先校验、再备份 `.bak`、原子落盘。
  校验不只看新内容本身，还会用**真实的读取路径**把整份文件复核一遍，
  保证写进去的一定能读回来——写坏了网关起不来，这是不能赌的。
- 密钥（`secrets.yaml`）：0600、原子落盘、**不做备份**。备份会把密钥复制到
  另一个文件里，多一个泄露面。

界面与接口都只能通过这里改配置；别处不允许直接写这三个文件。
"""

from __future__ import annotations

import logging
import os
import re
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import yaml
from pydantic import ValidationError

from .atomic import atomic_write_text
from .config import AgentConfig, KernelConfig, VendorConfig, load_config
from .errors import ConfigError
from .model_caps import parse_override
from .pricing import (
    RATE_KEYS,
    PricingError,
    check_version,
    requires_tier_version,
    validate_pricing,
)
from .registry import ModelRegistry, RoutingConfig
from .secrets import SecretStore
from .types import Deployment

#: 密钥名的合法形式（与 `secrets.py` 里 `${secret:NAME}` 的解析规则一致）。
SECRET_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SECRET_REF_RE = re.compile(r"^\$\{secret:([A-Za-z_][A-Za-z0-9_]*)\}$")

#: 部署优先级的合法范围（越小越优先）。内核给目录发现的型号用 0，所以下限是 0。
PRIORITY_MIN = 0
PRIORITY_MAX = 1_000_000

#: 预览原文时只要键名里带这些字样，值就按敏感处理——宁可多盖，不能漏。
_SENSITIVE_KEY_RE = re.compile(
    r"([A-Za-z0-9_]*(?:key|secret|token|password)[A-Za-z0-9_]*)\s*:\s*"
    r"(\"[^\"]*\"|'[^']*'|[^,}\]\s][^,}\]]*)",
    re.IGNORECASE,
)
#: 这些键名虽然带敏感字样，但值不是密钥（是后端名、路径、状态标记），别误伤。
_SAFE_KEY_NAMES = frozenset(
    {"secrets_backend", "secrets_file", "secrets_path", "key_configured", "key_name"}
)
#: 这些段下面的子键是厂商名（`openai:`），不含敏感字样，但值就是密钥——整段强制盖掉。
_SECRET_BLOCK_RE = re.compile(
    r"^(\s*(?:-\s*)?)([A-Za-z0-9_]*(?:api_keys|credentials)[A-Za-z0-9_]*)\s*:\s*(.*)$",
    re.IGNORECASE,
)
#: 块内的一行：`  openai: sk-xxx`。
_BLOCK_LINE_RE = re.compile(r"^(\s*(?:-\s*)?[A-Za-z0-9_.\-]+\s*:\s*)(.+?)\s*$")
#: 正文里的 `${secret:NAME}` 引用：先换成占位符，脱敏完再换回来，
#: 否则引用里的 `secret:` 会被当成敏感键，值里的 `}` 还会把行内映射的边界搞乱。
_SECRET_REF_ANY_RE = re.compile(r"\$\{secret:[A-Za-z_][A-Za-z0-9_]*\}")
_PLACEHOLDER_PREFIX = "\x00ref"
_EMPTY_VALUES = frozenset({"", "''", '""', "{}", "[]", "~", "null", "None"})


def _is_reference(value: str) -> bool:
    """值是不是 `${secret:NAME}` 引用或占位符——是的话原样保留。"""
    bare = value.strip().strip("'\"")
    return bool(bare) and (_SECRET_REF_RE.fullmatch(bare) is not None or bare.startswith(_PLACEHOLDER_PREFIX))


def _without_rules(pricing: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """只留单价字段（去掉 `tiers` / `peak` / `source`）：判断「改了价没有」。"""
    return {
        key: {name: value for name, value in row.items() if name in RATE_KEYS}
        for key, row in pricing.items()
        if any(name in row for name in RATE_KEYS)
    }


def _only_rules(pricing: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """只留档位规则（`tiers` / `peak`）：判断「改了档位没有」。空规则一律归一成 {}。"""
    rules: dict[str, dict[str, Any]] = {}
    for key, row in pricing.items():
        entry = {name: row[name] for name in ("tiers", "peak") if row.get(name)}
        if entry:
            rules[key] = entry
    return rules


def redact_raw_text(text: str) -> tuple[str, int]:
    """把配置原文里疑似明文密钥的值换成 `***`，返回（脱敏后的文本，替换处数）。

    原文预览要让人看见手写注释，但手写的配置里 `key:` 后面未必是 `${secret:NAME}`，
    `api_keys:` 段下面的子键更是厂商名（`openai:`）——键名里没有敏感字样，值却是密钥。
    所以规则是：键名带 key/secret/token/password 的值一律盖掉；`api_keys` 与
    `credentials` 段内的值一律盖掉；`${secret:NAME}` 引用原样保留。
    """
    refs: list[str] = []

    def stash(match: re.Match[str]) -> str:
        refs.append(match.group(0))
        return f"{_PLACEHOLDER_PREFIX}{len(refs) - 1}\x00"

    protected = _SECRET_REF_ANY_RE.sub(stash, text)
    redacted = 0
    out: list[str] = []
    block_indent: int | None = None

    for line in protected.splitlines():
        stripped = line.strip()
        indent = len(line) - len(line.lstrip())
        if block_indent is not None and stripped and indent <= block_indent:
            block_indent = None  # 缩进回到段级别：这段结束了

        header = _SECRET_BLOCK_RE.match(line) if block_indent is None else None
        if header is not None:
            block_indent = indent
            head, key, value = header.group(1), header.group(2), header.group(3)
            if value.strip() and not _is_reference(value) and value.strip() not in _EMPTY_VALUES:
                line, redacted = f"{head}{key}: ***", redacted + 1
        elif block_indent is not None:
            entry = _BLOCK_LINE_RE.match(line)
            if entry is not None:
                head, value = entry.group(1), entry.group(2)
                if not _is_reference(value) and value.strip() not in _EMPTY_VALUES:
                    line, redacted = f"{head}***", redacted + 1
        else:
            def replace(match: re.Match[str]) -> str:
                nonlocal redacted
                key, value = match.group(1), match.group(2)
                if key.lower() in _SAFE_KEY_NAMES or _is_reference(value):
                    return match.group(0)
                if value.strip().strip("'\"") in _EMPTY_VALUES:
                    return match.group(0)
                redacted += 1
                return f"{key}: ***"

            line = _SENSITIVE_KEY_RE.sub(replace, line)
        out.append(line)

    result = "\n".join(out) + ("\n" if text.endswith("\n") else "")
    for index, reference in enumerate(refs):
        result = result.replace(f"{_PLACEHOLDER_PREFIX}{index}\x00", reference)
    return result, redacted


class SettingsError(ConfigError):
    """配置写入被拒绝：内容不合法，或原文件本身读不懂。"""


@dataclass(frozen=True)
class WriteResult:
    """一次写入的结果：改了哪个文件、备份在哪。"""

    path: Path
    backup: Path | None
    changed: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "backup": str(self.backup) if self.backup else None,
            "changed": self.changed,
        }


class SettingsWriter:
    """`portico.yaml` / `models.yaml` / `secrets.yaml` 的唯一写入口。"""

    def __init__(
        self,
        *,
        config_path: str | Path,
        models_path: str | Path | None,
        secrets: SecretStore,
        secrets_path: str | Path,
        budgets_path: str | Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._config_path = Path(config_path).expanduser()
        self._models_path = Path(models_path).expanduser() if models_path else None
        self._secrets = secrets
        self._secrets_path = Path(secrets_path).expanduser()
        self._budgets_path = Path(budgets_path).expanduser() if budgets_path else None
        self._logger = logger or logging.getLogger("portico")

    # ---------- 读（脱敏） ----------

    def snapshot(self) -> dict[str, Any]:
        """当前配置。**只给密钥名与是否已配置，绝不回显密钥值。**"""
        config = self._load_config()
        vendors = []
        for vendor in config.vendors:
            entry = vendor.model_dump()
            entry["key_configured"] = self._key_configured(vendor.key)
            vendors.append(entry)

        models: dict[str, Any] = {}
        routing: dict[str, Any] = {}
        if self._models_path is not None and self._models_path.exists():
            registry = ModelRegistry(self._models_path, logger=self._logger)
            try:
                registry.load()
            except ConfigError as exc:
                raise SettingsError(f"模型注册表读不懂：{exc}") from exc
            described = registry.describe()
            models = described.get("aliases") or {}
            routing = described.get("routing") or {}

        return {
            "config_path": str(self._config_path),
            "models_path": str(self._models_path) if self._models_path else None,
            "secrets_path": str(self._secrets_path),
            "vendors": vendors,
            "models": models,
            "routing": routing,
            "secrets": [{"name": name, "configured": True} for name in self._secrets.names()],
        }

    def _key_configured(self, reference: str) -> bool:
        match = _SECRET_REF_RE.fullmatch((reference or "").strip())
        if match is None:
            return False
        return self._secrets.get(match.group(1)) is not None

    # ---------- 读：配置原文（脱敏） ----------

    #: 只能预览这三个文件；`secrets.yaml` 是密钥本体，任何界面都不该看到它。
    _RAW_FILES = ("config", "models", "budgets")

    def raw(self, which: str) -> dict[str, Any]:
        """配置文件原文（已脱敏），给界面预览与保存前核对用。

        预览的意义在于看见手写注释——写回时注释会被冲掉，用户得先知道原文件长什么样。
        """
        name = (which or "").strip().lower()
        if name not in self._RAW_FILES:
            raise SettingsError(f"只能预览 {' / '.join(self._RAW_FILES)}，收到 {which!r}")
        if name == "config":
            path = self._config_path
        elif name == "models":
            path = self._models_path
        else:
            path = self._budgets_path
        if path is None:
            raise SettingsError(f"没有配置 {name} 文件路径，无法预览")
        if not path.exists():
            return {"path": str(path), "exists": False, "text": "", "redacted": 0}
        try:
            text = path.read_text(encoding="utf-8")
        except OSError as exc:
            raise SettingsError(f"读不到 {path.name}：{exc}") from exc
        redacted_text, count = redact_raw_text(text)
        return {"path": str(path), "exists": True, "text": redacted_text, "redacted": count}

    # ---------- 写：厂商表 ----------

    def write_vendors(self, vendors: list[dict[str, Any]]) -> WriteResult:
        """整体替换 `portico.yaml` 的 `vendors` 段。"""
        if not isinstance(vendors, list):
            raise SettingsError("vendors 必须是列表")

        cleaned: list[dict[str, Any]] = []
        seen: set[str] = set()
        for index, item in enumerate(vendors):
            try:
                vendor = VendorConfig.model_validate(item)
            except ValidationError as exc:
                raise SettingsError(f"第 {index + 1} 个厂商的配置非法：{exc}") from exc
            reference = (vendor.key or "").strip()
            if reference and _SECRET_REF_RE.fullmatch(reference) is None:
                raise SettingsError(
                    f"厂商 {vendor.provider} 的 key 必须是 ${{secret:NAME}} 形式或留空，"
                    f"不能直接写明文密钥：{reference}"
                )
            if vendor.provider in seen:
                # 密钥按 provider 归并，同名会互相覆盖：一个厂商只能有一条。
                raise SettingsError(f"厂商 {vendor.provider} 重复了；同一 provider 只能有一条")
            seen.add(vendor.provider)
            cleaned.append(vendor.model_dump())

        raw = self._read_yaml(self._config_path)
        raw["vendors"] = cleaned
        return self._commit_yaml(self._config_path, raw, verify=self._verify_config)

    # ---------- 写：agent 段（沙箱与 worktree 边界） ----------

    def write_agent(self, agent: dict[str, Any]) -> WriteResult:
        """整体替换 `portico.yaml` 的 `agent` 段。

        和厂商表走同一条写入路径（先 staged 复核、再 `.bak`、原子替换）；
        额外做语义校验：允许目录必须存在、默认工作区必须落在允许目录内、
        写坏的 agent 段会让工具/沙箱启动失败，不能赌。
        """
        if not isinstance(agent, dict):
            raise SettingsError("agent 必须是映射")
        try:
            cleaned = AgentConfig.model_validate(agent).model_dump()
        except ValidationError as exc:
            raise SettingsError(f"agent 段非法：{exc}") from exc

        roots = [Path(str(root)).expanduser() for root in cleaned["allowed_roots"] if str(root).strip()]
        if not roots:
            raise SettingsError("agent.allowed_roots 不能为空：至少给一个允许的目录")
        for root in roots:
            if not root.is_dir():
                raise SettingsError(f"allowed_roots 里的目录不存在：{root}")

        default_workspace = str(cleaned.get("default_workspace") or "").strip()
        if default_workspace:
            target = Path(default_workspace).expanduser().resolve()
            resolved_roots = [root.resolve() for root in roots]
            if not any(target == root or root in target.parents for root in resolved_roots):
                raise SettingsError("default_workspace 必须落在 allowed_roots 之内")

        worktrees_root = str(cleaned.get("worktrees_root") or ".ade/worktrees").strip()
        if Path(worktrees_root).is_absolute() or ".." in Path(worktrees_root).parts:
            raise SettingsError("worktrees_root 必须是仓库内的相对路径（不能绝对路径，也不能含 ..）")

        turn_tokens = int(cleaned.get("max_turn_input_tokens") or 0)
        if turn_tokens < 0:
            raise SettingsError("max_turn_input_tokens 必须是 0（不限制）或正整数")
        turn_cost = float(cleaned.get("max_turn_cost") or 0.0)
        if turn_cost < 0:
            raise SettingsError("max_turn_cost 必须是 0（不限制）或正数")
        turn_rounds = int(cleaned.get("max_turn_rounds") or 0)
        if turn_rounds < 0:
            raise SettingsError("max_turn_rounds 必须是 0（不限制）或正整数")

        detached_tokens = int(cleaned.get("detached_max_turn_input_tokens") or 0)
        if detached_tokens < 0:
            raise SettingsError("detached_max_turn_input_tokens 必须是 0（不额外限制）或正整数")
        detached_cost = float(cleaned.get("detached_max_turn_cost") or 0.0)
        if detached_cost < 0:
            raise SettingsError("detached_max_turn_cost 必须是 0（不额外限制）或正数")

        stall_nudge = int(cleaned.get("no_progress_nudge_rounds") or 0)
        if stall_nudge < 0:
            raise SettingsError("no_progress_nudge_rounds 必须是 0（关闭）或正整数")
        thrash = int(cleaned.get("no_progress_compaction_rounds") or 0)
        if thrash < 0:
            raise SettingsError("no_progress_compaction_rounds 必须是 0（关闭）或正整数")
        silence = int(cleaned.get("no_progress_silence_rounds") or 0)
        if silence < 0:
            raise SettingsError("no_progress_silence_rounds 必须是 0（关闭）或正整数")

        auto_age = int(cleaned.get("auto_resume_max_age_s") if cleaned.get("auto_resume_max_age_s") is not None else 86400)
        if auto_age < 0:
            raise SettingsError("auto_resume_max_age_s 必须是 0（不按时间过滤）或正整数")
        settle_ms = int(cleaned.get("auto_resume_settle_ms") if cleaned.get("auto_resume_settle_ms") is not None else 60000)
        if settle_ms < 0:
            raise SettingsError("auto_resume_settle_ms 必须是 0 或正整数")
        concurrency = int(cleaned.get("auto_resume_concurrency") if cleaned.get("auto_resume_concurrency") is not None else 2)
        if concurrency < 1:
            raise SettingsError("auto_resume_concurrency 至少为 1")
        selection = int(cleaned.get("auto_resume_selection_limit") if cleaned.get("auto_resume_selection_limit") is not None else 10)
        if selection < 1:
            raise SettingsError("auto_resume_selection_limit 至少为 1")

        # `deliverable_extensions` 的规范化与非法字符拒绝在 `AgentConfig` 的
        # field_validator 里（`normalize_extensions`），上面 model_validate 已经
        # 走过了：这里不重复校验，避免出现两套规则。

        raw = self._read_yaml(self._config_path)
        raw["agent"] = cleaned
        return self._commit_yaml(self._config_path, raw, verify=self._verify_config)

    # ---------- 写：plugins.tools.web.config（Web 搜索） ----------

    #: tools.web 允许的搜索后端（与插件 Config 的 Literal 保持一致）。
    WEB_PROVIDERS = ("auto", "searxng", "tavily", "deepseek", "brave", "serper", "duckduckgo")

    def write_web(self, web: dict[str, Any]) -> WriteResult:
        """整体替换 `plugins.tools.web.config`。

        校验是保守的白名单：多一个键、类型不对都会拒绝。写坏的配置只会在
        下一次 web 工具调用时才炸，那里离用户太远。
        """
        if not isinstance(web, dict):
            raise SettingsError("web 配置必须是映射")

        allowed = {
            "search_provider",
            "searxng_url",
            "deepseek_base_url",
            "max_results",
            "max_queries",
            "timeout_s",
            "max_fetch_bytes",
            "max_fetch_chars",
            "max_redirects",
            "allow_private_hosts",
        }
        unknown = sorted(set(web) - allowed)
        if unknown:
            raise SettingsError(f"web 配置里有不认识的字段：{', '.join(unknown)}")

        cleaned: dict[str, Any] = {}
        provider = str(web.get("search_provider") or "auto").strip()
        if provider not in self.WEB_PROVIDERS:
            raise SettingsError(
                f"search_provider 只能是 {' / '.join(self.WEB_PROVIDERS)}：{provider}"
            )
        cleaned["search_provider"] = provider

        searxng_url = str(web.get("searxng_url") or "").strip()
        if searxng_url:
            parsed = urlparse(searxng_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise SettingsError("searxng_url 必须是 http(s):// 开头的地址")
        cleaned["searxng_url"] = searxng_url

        deepseek_base_url = str(web.get("deepseek_base_url") or "").strip()
        if deepseek_base_url:
            parsed = urlparse(deepseek_base_url)
            if parsed.scheme not in ("http", "https") or not parsed.netloc:
                raise SettingsError("deepseek_base_url 必须是 http(s):// 开头的地址")
        cleaned["deepseek_base_url"] = deepseek_base_url

        def bounded_int(name: str, low: int, high: int, default: int) -> int:
            try:
                value = int(web.get(name, default))
            except (TypeError, ValueError) as exc:
                raise SettingsError(f"{name} 必须是整数") from exc
            if not low <= value <= high:
                raise SettingsError(f"{name} 必须在 {low}–{high} 之间")
            return value

        cleaned["max_results"] = bounded_int("max_results", 1, 20, 8)
        cleaned["max_queries"] = bounded_int("max_queries", 1, 10, 10)
        cleaned["max_redirects"] = bounded_int("max_redirects", 0, 10, 5)
        cleaned["max_fetch_bytes"] = bounded_int("max_fetch_bytes", 16_384, 20_000_000, 2_000_000)
        cleaned["max_fetch_chars"] = bounded_int("max_fetch_chars", 1_000, 500_000, 100_000)

        try:
            timeout_s = float(web.get("timeout_s", 15.0))
        except (TypeError, ValueError) as exc:
            raise SettingsError("timeout_s 必须是数字") from exc
        if not 1.0 <= timeout_s <= 120.0:
            raise SettingsError("timeout_s 必须在 1–120 秒之间")
        cleaned["timeout_s"] = timeout_s

        cleaned["allow_private_hosts"] = bool(web.get("allow_private_hosts", False))

        raw = self._read_yaml(self._config_path)
        plugins = raw.get("plugins")
        if not isinstance(plugins, dict):
            plugins = {}
        entry = plugins.get("tools.web")
        if not isinstance(entry, dict):
            entry = {}
        entry["config"] = cleaned
        entry.setdefault("enabled", True)
        plugins["tools.web"] = entry
        raw["plugins"] = plugins
        return self._commit_yaml(self._config_path, raw, verify=self._verify_config)

    # ---------- 写：价目表（budgets.yaml） ----------

    def budgets_pricing(self) -> dict[str, Any]:
        """`budgets.yaml` 里的价目表覆盖（**不合并**内置表；合并由 meter 负责）。

        界面要同时看见两层：meter 给的「合并后生效价」与这里的「部署改过什么」。
        写回时只需要后者——把合并结果整份写进 budgets.yaml 会把内置价复制一遍，
        以后改内置表就不再影响这份部署了。
        """
        path = self._require_budgets_path()
        if not path.exists():
            return {"path": str(path), "exists": False, "pricing": {}, "version": "", "tier_version": ""}
        raw = self._read_yaml(path)
        section = raw.get("pricing")
        return {
            "path": str(path),
            "exists": True,
            "pricing": section if isinstance(section, dict) else {},
            "version": str(raw.get("pricing_version") or ""),
            "tier_version": str(raw.get("pricing_tier_version") or ""),
            "raw": redact_raw_text(path.read_text(encoding="utf-8"))[0],
        }

    def write_pricing(
        self,
        pricing: dict[str, Any],
        *,
        version: str | None = None,
        tier_version: str | None = None,
    ) -> WriteResult:
        """把价目表覆盖写进 `budgets.yaml` 的 `pricing:` 段（+ 两个版本键）。

        三条硬规则，都为了「历史账能复现」：

        1. 改了单价就必须换 `pricing_version`（同版本两套价 → 快照撞唯一键、也复现
           不出当时的钱）；
        2. 改了 `tiers:` / `peak:` 就必须换 `pricing_tier_version`（它拼进
           `price_version`，规则变了版本不变等于换了算法却说是同一份）；
        3. 校验不通过就不落盘（原文件字节不变，留一份 `.bak`）。
        """
        path = self._require_budgets_path()
        try:
            cleaned = validate_pricing(pricing)
        except PricingError as exc:
            raise SettingsError(str(exc)) from exc

        raw = self._read_yaml(path) if path.exists() else {}
        try:
            old = validate_pricing(raw.get("pricing"))
        except PricingError:
            # 手写的旧段读不懂（例如多了个注释字段）：不做「有没有改动」的判断，
            # 但仍然要求新版本号——这次写回正好把它规范掉。
            old = None
        old_version = str(raw.get("pricing_version") or "").strip()
        old_tier = str(raw.get("pricing_tier_version") or "").strip()

        new_version = str(version or "").strip() or old_version
        new_tier = str(tier_version or "").strip() or old_tier
        try:
            if cleaned:
                new_version = check_version(new_version, where="pricing_version")
                if requires_tier_version(cleaned) or new_tier:
                    new_tier = check_version(new_tier, where="pricing_tier_version")
        except PricingError as exc:
            raise SettingsError(str(exc)) from exc

        if old is not None and cleaned == old and new_version == old_version and new_tier == old_tier:
            return WriteResult(path=path, backup=None, changed=False)

        if cleaned:
            if old is not None:
                old_rates = _without_rules(old)
                new_rates = _without_rules(cleaned)
                if old_rates != new_rates and new_version == old_version:
                    raise SettingsError(
                        "改了单价就必须换 pricing_version：同一个版本号对应两套价格，"
                        f"历史账单与对账快照都对不上（当前版本 {old_version or '未设置'}）"
                    )
                if _only_rules(old) != _only_rules(cleaned) and new_tier == old_tier:
                    raise SettingsError(
                        "改了 tiers/peak 就必须换 pricing_tier_version：档位规则变了而"
                        f"版本不变，等于换了算法却挂同一个 price_version（当前 tier 版本 "
                        f"{old_tier or '未设置'}）"
                    )
            raw["pricing"] = cleaned
            raw["pricing_version"] = new_version
            if new_tier:
                raw["pricing_tier_version"] = new_tier
            else:
                raw.pop("pricing_tier_version", None)
        else:
            # 清空覆盖：把两个版本键一起摘掉，别留一份「有版本没价格」的悬空记录。
            raw.pop("pricing", None)
            raw.pop("pricing_version", None)
            raw.pop("pricing_tier_version", None)

        return self._commit_yaml(path, raw, verify=self._verify_budgets)

    def _require_budgets_path(self) -> Path:
        if self._budgets_path is None:
            raise SettingsError(
                "没有配置 budgets_file，也定位不到配置文件目录：无法读写 budgets.yaml"
            )
        return self._budgets_path

    def _verify_budgets(self, path: Path) -> None:
        """用读侧的形状复核：版本键 + pricing 段都要能原样读回来。"""
        document = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        if not isinstance(document, dict):
            raise SettingsError("budgets.yaml 的顶层必须是映射")
        section = document.get("pricing")
        if section is not None:
            validate_pricing(section)
            check_version(document.get("pricing_version"), where="pricing_version")
            if requires_tier_version(validate_pricing(section)):
                check_version(document.get("pricing_tier_version"), where="pricing_tier_version")

    # ---------- 写：模型注册表 ----------

    def write_models(
        self,
        models: dict[str, list[dict[str, Any]]],
        routing: dict[str, Any] | None = None,
        context_windows: dict[str, Any] | None = None,
        model_caps: dict[str, Any] | None = None,
    ) -> WriteResult:
        """整体替换 `models.yaml` 的别名与（可选的）routing / context_windows / model_caps 段。"""
        if self._models_path is None:
            raise SettingsError("没有配置 models_file，无法写入模型注册表")
        if not isinstance(models, dict):
            raise SettingsError("models 必须是「别名 → 部署列表」的映射")

        cleaned: dict[str, list[dict[str, Any]]] = {}
        for alias, items in models.items():
            name = str(alias).strip()
            if not name:
                raise SettingsError("别名不能为空")
            if not isinstance(items, list) or not items:
                raise SettingsError(f"别名 {name} 必须是非空部署列表")
            deployments = []
            for index, item in enumerate(items):
                try:
                    deployment = Deployment.model_validate(item)
                except ValidationError as exc:
                    raise SettingsError(f"别名 {name} 的第 {index + 1} 个部署非法：{exc}") from exc
                if not PRIORITY_MIN <= deployment.priority <= PRIORITY_MAX:
                    raise SettingsError(
                        f"别名 {name} 的第 {index + 1} 个部署的 priority 超出范围："
                        f"{deployment.priority}（允许 {PRIORITY_MIN}–{PRIORITY_MAX}，越小越优先）"
                    )
                deployments.append(deployment.model_dump(exclude_none=True))
            cleaned[name] = deployments

        raw = self._read_yaml(self._models_path)
        raw["models"] = cleaned
        if routing is not None:
            try:
                raw["routing"] = RoutingConfig.model_validate(routing).model_dump()
            except ValidationError as exc:
                raise SettingsError(f"routing 段非法：{exc}") from exc
        if context_windows is not None:
            windows: dict[str, int] = {}
            for key, value in context_windows.items():
                name = str(key).strip()
                if not name or "/" not in name:
                    raise SettingsError(
                        f"context_windows 的键必须是 provider/model（收到：{key!r}）"
                    )
                try:
                    window = int(value)
                except (TypeError, ValueError) as exc:
                    raise SettingsError(
                        f"context_windows[{name}] 必须是整数 token 数"
                    ) from exc
                if window <= 0:
                    raise SettingsError(f"context_windows[{name}] 必须大于 0")
                windows[name] = window
            raw["context_windows"] = windows
        if model_caps is not None:
            caps: dict[str, dict[str, Any]] = {}
            for key, value in model_caps.items():
                name = str(key).strip()
                if not name or "/" not in name:
                    raise SettingsError(
                        f"model_caps 的键必须是 provider/model（收到：{key!r}）"
                    )
                try:
                    parsed = parse_override(name, value)
                except ValueError as exc:
                    raise SettingsError(str(exc)) from exc
                caps[name] = {
                    "context_window": parsed.context_window,
                    "compaction_window": parsed.compaction_window,
                    "degradation_token": parsed.degradation_token,
                    "max_output_tokens": parsed.max_output_tokens,
                    "reasoning_efforts": list(parsed.reasoning_efforts),
                    "default_reasoning_effort": parsed.default_reasoning_effort,
                    "thinking": parsed.thinking,
                }
            raw["model_caps"] = caps
        return self._commit_yaml(self._models_path, raw, verify=self._verify_models)

    # ---------- 写：密钥 ----------

    def write_secret(self, name: str, value: str) -> WriteResult:
        """写入一个密钥。响应里只有名字，值永不回显。"""
        self._check_secret_name(name)
        if not isinstance(value, str) or not value.strip():
            raise SettingsError("密钥值不能为空；要清掉这个密钥请用删除")
        self._secrets.set(name, value)
        return WriteResult(path=self._secrets_path, backup=None, changed=True)

    def delete_secret(self, name: str) -> WriteResult:
        self._check_secret_name(name)
        delete = getattr(self._secrets, "delete", None)
        if delete is None:
            raise SettingsError("当前的密钥后端不支持删除")
        delete(name)
        return WriteResult(path=self._secrets_path, backup=None, changed=True)

    def _check_secret_name(self, name: str) -> None:
        if not isinstance(name, str) or SECRET_NAME_RE.fullmatch(name) is None:
            raise SettingsError(
                f"密钥名 {name!r} 不合法：只能由字母、数字、下划线组成，且不能以数字开头"
            )

    # ---------- 内部 ----------

    def _load_config(self) -> KernelConfig:
        try:
            return load_config(self._config_path)
        except ConfigError as exc:
            raise SettingsError(f"配置文件读不懂：{exc}") from exc

    @staticmethod
    def _read_yaml(path: Path) -> dict[str, Any]:
        if not path.exists():
            return {}
        try:
            raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        except yaml.YAMLError as exc:
            raise SettingsError(f"{path.name} 不是合法 YAML：{exc}") from exc
        if not isinstance(raw, dict):
            raise SettingsError(f"{path.name} 的顶层必须是映射")
        return raw

    def _verify_config(self, path: Path) -> None:
        load_config(path)

    def _verify_models(self, path: Path) -> None:
        ModelRegistry(path, logger=self._logger).load()

    def _commit_yaml(
        self, target: Path, raw: dict[str, Any], *, verify: Callable[[Path], None]
    ) -> WriteResult:
        """校验 → 备份 → 原子落盘。任何一步失败，原文件都保持字节不变。"""
        text = yaml.safe_dump(raw, allow_unicode=True, sort_keys=False, default_flow_style=False)
        if not text.endswith("\n"):
            text += "\n"

        staged = target.with_name(target.name + ".staged")
        atomic_write_text(staged, text)
        try:
            verify(staged)
        except Exception as exc:  # noqa: BLE001 - 任何读不回来的情况都要变成可读的错误
            staged.unlink(missing_ok=True)
            raise SettingsError(f"写入被拒绝（校验未通过，原文件未改动）：{exc}") from exc

        backup: Path | None = None
        if target.exists():
            backup = target.with_name(target.name + ".bak")
            shutil.copy2(target, backup)
        os.replace(staged, target)
        self._logger.info("配置已写入 %s（备份：%s）", target, backup or "无")
        return WriteResult(path=target, backup=backup, changed=True)
