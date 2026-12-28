"""上下文里的敏感值脱敏（工具结果 / 历史回放 / 压缩摘要）。

为什么需要单独一层：现有防护是**路径级**的（`kernel/sandbox.secret_mask_paths`
把 data、源码父目录、`~/.ssh` 从沙箱里遮掉），拦不住 `docker inspect`、`env`、
`cat deploy/.env` 这类把**内容**打出来的命令。线上真实事故：5 个会话的
`messages` 里各留了一份 `PORTICO_GIT_TOKEN=github_pat_…`（93 字符完整值）与
`PORTICO_AUTH_PASSWORD=…`，随每一轮请求发给了厂商。

三条原则：
- 只在**值**上动手，保留键名（模型仍知道「这里有个凭据被遮了」）；
- 不误伤普通文本：`${VAR}` 引用、URL、路径、纯数字、布尔词、已经遮过的都不碰；
- 幂等：重复脱敏不产生新改动。
"""

from __future__ import annotations

import re

from .types import Item

#: 遮掉的值统一换成它。
MASK = "***"

#: 键名里出现这些**独立分段**才算敏感（`MAX_TOKENS` 不算，`AUTH_MODE` 不算）。
_SENSITIVE_SEGMENTS = frozenset(
    {"TOKEN", "SECRET", "PASSWORD", "PASSWD", "APIKEY", "CREDENTIAL", "PAT"}
)

#: 键名以这些结尾时说明值不是凭据本身（地址、路径、开关、数量）。
_NOT_A_SECRET_SUFFIX = (
    "_URL",
    "_URI",
    "_PATH",
    "_FILE",
    "_DIR",
    "_NAME",
    "_MODE",
    "_LIMIT",
    "_COUNT",
    "_TTL",
    "_EXPIRES",
    "_HEADER",
    "_COST",
)

_SAFE_VALUES = frozenset(
    {
        "",
        "***",
        "**",
        "none",
        "null",
        "nil",
        "true",
        "false",
        "yes",
        "no",
        "on",
        "off",
        "changeme",
        "redacted",
        "disabled",
        "enabled",
        "auto",
        "always",
        "never",
        "manual",
        "partition",
    }
)

#: `NAME=value` / `NAME: value` / `"name": "value"`（引号可有可无，值到空白/引号/逗号为止）。
_ASSIGN = re.compile(
    r"(?P<kq>[\"']?)(?P<key>[A-Za-z0-9_.\-]{2,})(?P=kq)"
    r"(?P<sep>\s*[=:]\s*)"
    r"(?P<vq>[\"']?)(?P<value>[^\s\"'`,;]+)(?P=vq)"
)

#: 遮的时候保留这些前缀（它们本身不是秘密，还能让排查的人认出是哪家的令牌）。
_KEEP_PREFIXES = (
    "github_pat_",
    "ghp_",
    "gho_",
    "ghu_",
    "ghs_",
    "ghr_",
    "sk-",
    "xoxb-",
    "xoxp-",
    "xoxa-",
    "xoxs-",
    "xoxr-",
)

#: 已知厂商令牌前缀：没有 `NAME=` 也要遮。
_TOKEN_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"github_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"sk-[A-Za-z0-9_\-]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9\-]{10,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_\-]{35}"),
)
_BEARER = re.compile(r"(?i)\b(bearer)\s+([A-Za-z0-9._\-]{16,})")
_URL_CRED = re.compile(r"(?P<scheme>https?://)(?P<user>[^/\s:@]{1,64}):(?P<password>[^/\s@]{6,})@")
_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.DOTALL)

#: 便宜的前置判断：整段都没这些字样就完全不跑正则。
_HINT = re.compile(
    r"(?i)token|secret|password|passwd|api[_-]?key|credential|bearer|private key|://"
    r"|github_pat_|gh[pousr]_|sk-|xox[baprs]-|AKIA|AIza"
)


def redact_secrets(text: str) -> tuple[str, int]:
    """把文本里疑似凭据的值换成 `***`；返回（脱敏后的文本，改动处数）。"""
    if not text or _HINT.search(text) is None:
        return text, 0
    changed = 0

    def replace_assign(match: re.Match[str]) -> str:
        nonlocal changed
        key = match.group("key")
        value = match.group("value")
        if not _is_secret_key(key) or not _looks_like_secret(value):
            return match.group(0)
        changed += 1
        return (
            f"{match.group('kq')}{key}{match.group('kq')}{match.group('sep')}"
            f"{match.group('vq')}{MASK}{match.group('vq')}"
        )

    result = _ASSIGN.sub(replace_assign, text)

    def hide(match: re.Match[str]) -> str:
        nonlocal changed
        changed += 1
        token = match.group(0)
        for prefix in _KEEP_PREFIXES:
            if token.startswith(prefix):
                return prefix + MASK
        return token[:4] + MASK

    for pattern in _TOKEN_PATTERNS:
        result = pattern.sub(hide, result)

    result, bearer_hits = _BEARER.subn(lambda m: f"{m.group(1)} {MASK}", result)
    changed += bearer_hits
    result, url_hits = _URL_CRED.subn(
        lambda m: f"{m.group('scheme')}{m.group('user')}:{MASK}@", result
    )
    changed += url_hits
    result, key_hits = _PRIVATE_KEY.subn("-----BEGIN PRIVATE KEY----- [redacted] -----END PRIVATE KEY-----", result)
    changed += key_hits
    return result, changed


def redact_item_secrets(item: Item) -> Item:
    """条目副本：文本分段脱敏（图片/音频等其它分段原样保留）。"""
    if not item.content:
        return item
    parts = []
    touched = False
    for part in item.content:
        if part.type == "text" and part.text:
            cleaned, hits = redact_secrets(part.text)
            if hits:
                touched = True
                parts.append(part.model_copy(update={"text": cleaned}))
                continue
        parts.append(part)
    if not touched:
        return item
    return item.model_copy(update={"content": parts})


def redact_items_secrets(items: list[Item]) -> list[Item]:
    """整批条目脱敏（只动正文，条目身份/配对字段原样）。"""
    return [redact_item_secrets(item) for item in items]


def _is_secret_key(key: str) -> bool:
    upper = key.upper()
    if upper.endswith(_NOT_A_SECRET_SUFFIX):
        return False
    segments = re.split(r"[._\-]", upper)
    # 价格/计费类字段（`output_cost_per_token`）不是凭据。
    if "COST" in segments or "PRICE" in segments:
        return False
    return any(segment in _SENSITIVE_SEGMENTS for segment in segments)


#: 明文凭据的形状：字母数字加 base64/URL-safe 的几个符号，8~200 字符。
#: 代码片段（`os.environ.get(`、`page.goto('/')`）会被字符集挡掉。
_VALUE_SHAPE = re.compile(r"[A-Za-z0-9_\-+/=.~]{8,200}")


def _looks_like_secret(value: str) -> bool:
    text = value.strip()
    if not text or text.lower() in _SAFE_VALUES:
        return False
    # 引用、占位、模板、已遮过：都不是明文
    if text[0] in "$<{(" or text.startswith("%"):
        return False
    if not _VALUE_SHAPE.fullmatch(text):
        return False
    # 代码与配置值通常只含字母（`partition`）或只含数字（`4096`）；真凭据两者都有。
    return any(char.isdigit() for char in text) and any(char.isalpha() for char in text)
