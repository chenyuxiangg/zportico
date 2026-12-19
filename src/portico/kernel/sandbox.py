"""沙箱要遮蔽的宿主敏感路径。

遮蔽列表**不能写死容器路径**：换到宿主原生部署后 `/data`、`/app/config` 这些
路径根本不存在，而旧实现是「路径不存在就跳过」——遮蔽会静默失效，agent 的 bash
就能直接读到 `secrets.yaml` 与模型密钥。这里改成从运行期配置推导：

- **必须遮蔽**：数据目录（SQLite / `secrets.yaml`）与配置文件所在目录；
  两者必须真实存在，否则沙箱不给力（fail-closed），而不是悄悄放过。
- **可选遮蔽**：运行账号的 `~/.ssh`，以及部署方在 `agent.secret_masks` 里点名的
  路径。点名的路径按「必须存在」处理：部署方明确要求遮蔽却指了个不存在的路径，
  属于配置错误，要说出来而不是当作没遮。
"""

from __future__ import annotations

from pathlib import Path

from .config import KernelConfig


def _dedupe(paths: list[Path]) -> list[Path]:
    seen: set[str] = set()
    out: list[Path] = []
    for path in paths:
        key = str(path)
        if key in seen:
            continue
        seen.add(key)
        out.append(path)
    return out


def secret_mask_paths(config: KernelConfig) -> tuple[list[Path], list[Path]]:
    """返回 `(必须遮蔽, 可选遮蔽)` 两组宿主路径。

    必须遮蔽的路径若不存在，调用方要按沙箱不可用处理；可选的路径不存在就跳过。
    """
    required: list[Path] = [config.base_dir]
    if config.source_path is not None:
        required.append(config.source_path.parent)

    optional: list[Path] = [Path("~/.ssh").expanduser()]
    for raw in config.agent.secret_masks:
        # 部署方点名的路径按必须遮蔽处理：写错路径要报错，不能当作没遮。
        required.append(Path(raw).expanduser())

    return _dedupe(required), _dedupe(optional)


__all__ = ["secret_mask_paths"]
