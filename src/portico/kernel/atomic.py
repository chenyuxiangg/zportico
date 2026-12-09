"""原子写文件：先写临时文件再 rename。

直接 `write_text` 会在写到一半时留下半截文件——配置写坏会让网关起不来，
密钥写坏会把所有密钥一起弄丢。临时文件与目标在同一目录，rename 是原子的。
"""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def atomic_write_text(path: str | Path, text: str, *, mode: int | None = None) -> Path:
    """把 `text` 原子地写进 `path`。

    `mode` 缺省时沿用原文件的权限（文件不存在则用 0644）。
    临时文件在 rename 之前就设好权限：密钥文件不能有一瞬间是 0644。
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if mode is None:
        try:
            mode = stat.S_IMODE(target.stat().st_mode)
        except FileNotFoundError:
            mode = 0o644

    fd, tmp_name = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, target)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return target
