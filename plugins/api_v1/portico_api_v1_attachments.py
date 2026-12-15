"""附件存储与「请求展开」（对齐 DSH 的 attachment / image-offload）。

上传即落盘，消息里只存引用——这是本模块唯一的取舍：

- 磁盘上是原始字节（`storage.files/attachments/<session>/<id><ext>`），
  库里 `attachments` 表记元数据；
- 消息 `content_json` 里只放 `{"type": "image", "vendor": {"attachment_id": …}}`
  这样的引用，所以 `/messages` 分页、会话同步流不会被几 MB 的 base64 拖死；
- 真正发给模型前，`expand_parts` 把引用现读现展开成厂商要的形态
  （图片 → data URL、文本 → 内联正文、其它 → `file` 分段）。

对齐 DSH 的 image-offload：历史里的图片不是无限往请求里塞。按「最近优先」
分配内联预算，超预算的旧图片退化成一行文字占位，既保住上下文又不炸窗口。
"""

from __future__ import annotations

import base64
import hashlib
import sqlite3
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from portico_api_v1_store import new_id, utcnow_iso

from portico.kernel.errors import GatewayError, InvalidRequest, NotFound
from portico.kernel.types import ContentPart, Item

#: 落盘根目录（相对 `storage.files`）。
ATTACHMENT_DIR = "attachments"

#: 只有这几种图片允许按原 MIME 内联返回给浏览器；其余一律当下载，
#: 否则上传的 HTML/SVG 能在同源上跑脚本。
INLINE_IMAGE_MIMES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})

#: 认作文本的扩展名（厂商不一定支持 file 分段，文本直接内联更稳）。
TEXT_EXTENSIONS = frozenset(
    {
        ".txt", ".md", ".markdown", ".rst", ".log", ".csv", ".tsv",
        ".json", ".jsonl", ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf",
        ".xml", ".html", ".htm", ".css", ".scss", ".less",
        ".py", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx",
        ".go", ".rs", ".java", ".kt", ".c", ".h", ".cc", ".cpp", ".hpp",
        ".rb", ".php", ".swift", ".m", ".mm", ".cs", ".scala", ".sh", ".bash",
        ".zsh", ".fish", ".ps1", ".sql", ".graphql", ".proto", ".diff", ".patch",
    }
)

KIND_IMAGE = "image"
KIND_TEXT = "text"
KIND_FILE = "file"


@dataclass(frozen=True)
class Limits:
    """附件限额。来自插件配置，接口与管理都走这一份。"""

    max_bytes: int = 32 * 1024 * 1024
    #: 一次请求里内联图片的总字节预算（超出后旧图退化成占位文字）。
    max_inline_image_bytes: int = 20 * 1024 * 1024
    #: 单个文本附件内联进 prompt 的上限（超了截断并说明）。
    inline_text_bytes: int = 200 * 1024
    #: 一次请求里内联**文本附件**的总字节预算（超出后旧附件退化成占位文字）。
    #:
    #: 单文件上限管不住总量：20 份 60KB 的设计文档照样是 1.2MB，合起来
    #: 三十多万 token，一次就把上下文撑爆——线上踩过：整条用户消息被按
    #: 比例截断，20 字的指令被砍到只剩 3 个字，模型只看到「将这些…」。
    max_inline_text_bytes_total: int = 512 * 1024
    #: 非文本、非图片附件内联成 `file` 分段的上限。
    max_inline_file_bytes: int = 8 * 1024 * 1024


def classify(filename: str, mime_type: str) -> str:
    """图片 / 文本 / 其它：决定展开时走哪条路。"""
    mime = (mime_type or "").lower()
    if mime.startswith("image/"):
        return KIND_IMAGE
    if mime.startswith("text/") or mime in {"application/json", "application/xml", "application/yaml"}:
        return KIND_TEXT
    if Path(filename or "").suffix.lower() in TEXT_EXTENSIONS:
        return KIND_TEXT
    return KIND_FILE


def safe_filename(raw: str) -> str:
    """只保留最后一段并去掉控制字符：磁盘上永远用 id 命名，这里只为展示/下载头。"""
    name = (raw or "").replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(ch for ch in name if ch.isprintable()).strip()
    return name[:200] or "attachment"


def _attachment_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "session_id": row["session_id"],
        "filename": row["filename"],
        "mime_type": row["mime_type"],
        "kind": row["kind"],
        "size": int(row["size"]),
        "sha256": row["sha256"],
        "created_at": row["created_at"],
    }


class AttachmentStore:
    """附件表 + 磁盘文件。同步方法，调用点不得在事务中 await。"""

    def __init__(self, conn: sqlite3.Connection, root: Path) -> None:
        self._conn = conn
        self._root = Path(root)

    # ---------- 路径 ----------

    def path_of(self, attachment_id: str) -> Path:
        # 按 id 的 hash 前缀分两级目录：单目录几万个文件会拖慢列目录。
        bucket = attachment_id[-2:]
        return self._root / ATTACHMENT_DIR / bucket / attachment_id

    # ---------- 写入 ----------

    async def save(
        self,
        *,
        session_id: str,
        filename: str,
        mime_type: str,
        chunks: AsyncIterator[bytes],
        limits: Limits,
    ) -> dict[str, Any]:
        """流式落盘（边读边算 hash，不把整份文件堆在内存里）。"""
        name = safe_filename(filename)
        mime = (mime_type or "").split(";")[0].strip().lower() or "application/octet-stream"
        kind = classify(name, mime)
        ident = new_id("att")
        target = self.path_of(ident)
        target.parent.mkdir(parents=True, exist_ok=True)
        digest = hashlib.sha256()
        size = 0
        try:
            with target.open("wb") as handle:
                async for chunk in chunks:
                    if not chunk:
                        continue
                    size += len(chunk)
                    if size > limits.max_bytes:
                        raise GatewayError(
                            f"附件超过上限（{_human(limits.max_bytes)}），请压缩后再上传",
                            code="attachment_too_large",
                            status=413,
                        )
                    digest.update(chunk)
                    handle.write(chunk)
            if size == 0:
                raise InvalidRequest("附件是空的（0 字节）")
        except BaseException:
            target.unlink(missing_ok=True)
            raise
        row = {
            "id": ident,
            "session_id": session_id,
            "filename": name,
            "mime_type": mime,
            "kind": kind,
            "size": size,
            "sha256": digest.hexdigest(),
            "path": str(target.relative_to(self._root)),
            "created_at": utcnow_iso(),
        }
        with self._conn:
            self._conn.execute(
                "INSERT INTO attachments"
                " (id, session_id, filename, mime_type, kind, size, sha256, path, created_at)"
                " VALUES (:id, :session_id, :filename, :mime_type, :kind, :size, :sha256,"
                " :path, :created_at)",
                row,
            )
        return _attachment_dict(
            self._conn.execute("SELECT * FROM attachments WHERE id = ?", (ident,)).fetchone()
        )

    # ---------- 读取 ----------

    def get(self, session_id: str, attachment_id: str) -> dict[str, Any] | None:
        row = self._conn.execute(
            "SELECT * FROM attachments WHERE id = ? AND session_id = ?",
            (attachment_id, session_id),
        ).fetchone()
        return _attachment_dict(row) if row is not None else None

    def list(self, session_id: str) -> list[dict[str, Any]]:
        rows = self._conn.execute(
            "SELECT * FROM attachments WHERE session_id = ? ORDER BY created_at ASC, id ASC",
            (session_id,),
        ).fetchall()
        return [_attachment_dict(row) for row in rows]

    def file_path(self, session_id: str, attachment_id: str) -> Path:
        row = self._conn.execute(
            "SELECT path FROM attachments WHERE id = ? AND session_id = ?",
            (attachment_id, session_id),
        ).fetchone()
        if row is None:
            raise NotFound(f"未知附件：{attachment_id}")
        return self._root / str(row["path"])

    def read_bytes(self, session_id: str, attachment_id: str) -> bytes:
        return self.file_path(session_id, attachment_id).read_bytes()

    # ---------- 删除 ----------

    def delete(self, session_id: str, attachment_id: str) -> bool:
        row = self._conn.execute(
            "SELECT path FROM attachments WHERE id = ? AND session_id = ?",
            (attachment_id, session_id),
        ).fetchone()
        if row is None:
            return False
        with self._conn:
            self._conn.execute("DELETE FROM attachments WHERE id = ?", (attachment_id,))
        with_suffix = self._root / str(row["path"])
        with_suffix.unlink(missing_ok=True)
        return True

    def delete_session(self, session_id: str) -> int:
        """会话删除时连带清理：库里按外键级联，磁盘这里自己扫。"""
        rows = self._conn.execute(
            "SELECT path FROM attachments WHERE session_id = ?", (session_id,)
        ).fetchall()
        for row in rows:
            (self._root / str(row["path"])).unlink(missing_ok=True)
        with self._conn:
            self._conn.execute("DELETE FROM attachments WHERE session_id = ?", (session_id,))
        return len(rows)


# ---------------------------------------------------------------------------
# 请求展开（引用 → 厂商可读分段）
# ---------------------------------------------------------------------------


def attachment_ref(part: ContentPart) -> str | None:
    """内容分段里引用的附件 id（没有就返回 None）。"""
    reference = (part.vendor or {}).get("attachment_id")
    return str(reference) if reference else None


def _placeholder(part: ContentPart, reason: str, *, name: str | None = None) -> ContentPart:
    """占位文字：模型至少要知道「有这个文件，但内容没过来」。"""
    label = name or (part.vendor or {}).get("filename") or "附件"
    return ContentPart(type="text", text=f"[{label}{reason}]")


def _text_part(filename: str, text: str) -> ContentPart:
    return ContentPart(
        type="text",
        text=f'<attachment name="{filename}">\n{text}\n</attachment>',
    )


def expand_parts(
    parts: Sequence[ContentPart],
    *,
    store: AttachmentStore,
    session_id: str,
    limits: Limits,
    image_budget: list[int],
    text_budget: list[int],
    seen: set[str],
) -> list[ContentPart]:
    """把带 `vendor.attachment_id` 的分段展开成模型能读的分段。

    `image_budget` / `text_budget` 是单元素列表（跨条目共享的剩余字节预算），
    `seen` 记录已经展开过的附件：同一条请求里重复引用只算一次，避免同一张
    图被塞两边。
    """
    expanded: list[ContentPart] = []
    for part in parts:
        reference = attachment_ref(part)
        if reference is None:
            expanded.append(part)
            continue
        row = store.get(session_id, reference)
        if row is None:
            expanded.append(_placeholder(part, "：附件已删除"))
            continue
        name = row["filename"] or "附件"
        kind = row["kind"]
        size = int(row["size"])
        try:
            payload = store.read_bytes(session_id, reference)
        except OSError:
            expanded.append(_placeholder(part, "：附件文件丢失"))
            continue
        if kind == KIND_IMAGE:
            if size > image_budget[0]:
                # 对齐 DSH 的 image-offload：超预算的旧图退化成一行说明。
                expanded.append(_placeholder(part, "：图片已省略（上下文预算）"))
                continue
            image_budget[0] -= size
            expanded.append(
                ContentPart(
                    type="image",
                    data=base64.b64encode(payload).decode("ascii"),
                    mime_type=row["mime_type"],
                    vendor={"filename": name, "attachment_id": reference},
                )
            )
            continue
        if kind == KIND_TEXT:
            take = min(size, limits.inline_text_bytes)
            if take > text_budget[0]:
                # 文本总量预算用完了：这个附件只留名字，内容不进上下文。
                # 和图片一个路子（image-offload），只是文本更占 token，预算更紧。
                expanded.append(
                    _placeholder(
                        part,
                        f"：内容未随请求上传（本次上下文文本预算只剩 "
                        f"{_human(text_budget[0])}），需要内容请让用户改用仓库里的"
                        f"文件或分段提供",
                        name=name,
                    )
                )
                continue
            text_budget[0] -= take
            text = payload[:take].decode("utf-8", errors="replace")
            if size > take:
                text += f"\n…（附件共 {_human(size)}，这里只内联了前 {_human(take)}）"
            expanded.append(_text_part(name, text))
            continue
        if size <= limits.max_inline_file_bytes and reference not in seen:
            seen.add(reference)
            expanded.append(
                ContentPart(
                    type="file",
                    data=base64.b64encode(payload).decode("ascii"),
                    mime_type=row["mime_type"],
                    vendor={"filename": name, "attachment_id": reference},
                )
            )
            continue
        expanded.append(
            _placeholder(
                part,
                f"：{_human(size)} 的 {row['mime_type']} 文件没有随请求上传，"
                "需要内容请让用户改用文本或图片",
            )
        )
    return expanded


def _human(size: int) -> str:
    value = float(size)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def expand_items(
    items: Sequence[Item],
    *,
    store: AttachmentStore,
    session_id: str,
    limits: Limits,
) -> list[Item]:
    """把整条请求里的附件引用展开成厂商可读分段。

    内联预算按「最近优先」分配（对齐 DSH 的 image-offload）：从最后一条往前
    走，越新的图片越可能留在上下文里，老图退化成占位文字。文本附件共用
    另一份总量预算——单文件上限管不住总量，二十份文档能把上下文一次撑爆。
    """
    if not any(has_attachment_refs(item.content) for item in items):
        return list(items)
    budget = [limits.max_inline_image_bytes]
    text_budget = [limits.max_inline_text_bytes_total]
    seen: set[str] = set()
    expanded: list[Item | None] = [None] * len(items)
    for index in range(len(items) - 1, -1, -1):
        item = items[index]
        parts = expand_parts(
            item.content,
            store=store,
            session_id=session_id,
            limits=limits,
            image_budget=budget,
            text_budget=text_budget,
            seen=seen,
        )
        expanded[index] = item.model_copy(update={"content": parts})
    return [item for item in expanded if item is not None]


def has_attachment_refs(parts: Sequence[ContentPart]) -> bool:
    """这条消息里有没有附件引用（前端渲染与测试共用）。"""
    return any(attachment_ref(part) is not None for part in parts)


__all__ = [
    "ATTACHMENT_DIR",
    "INLINE_IMAGE_MIMES",
    "AttachmentStore",
    "KIND_FILE",
    "KIND_IMAGE",
    "KIND_TEXT",
    "Limits",
    "attachment_ref",
    "classify",
    "expand_items",
    "expand_parts",
    "has_attachment_refs",
    "safe_filename",
]
