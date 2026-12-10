# zgraph-tool-exec 构建说明（macOS arm64）

随包二进制：`zgraph-tool-exec`（4.0 MB，zgraph v0.5.0 / commit `78b2fdb`）。
用途：`tools.code` 插件的 L1 执行器——每次工具调用一进程，JSON stdin/stdout，
WorkspaceJail + macOS Seatbelt 由 zgraph 提供（见 `docs/zgraph-integration.md`）。

## 一次性准备

```bash
# 本地 zgraph 检出（v0.5.0，干净 HEAD）
git -C ~/lczyzs/code/zgraph checkout v0.5.0
ln -s ~/lczyzs/code/zgraph <zportico>/.zgraph   # 已在 .gitignore 排除
```

在 zgraph 仓新增 crate `crates/zgraph-tool-exec`（目录与源码如下；同时在
`Cargo.toml` 的 `members` 里加 `"crates/zgraph-tool-exec"`）：

`crates/zgraph-tool-exec/Cargo.toml`

```toml
[package]
name = "zgraph-tool-exec"
version = "0.5.0"
edition = "2021"
rust-version = "1.99"
license = "Apache-2.0"

[[bin]]
name = "zgraph-tool-exec"
path = "src/main.rs"

[dependencies]
serde_json = { workspace = true }
zgraph-harness = { path = "../zgraph-harness" }
```

`crates/zgraph-tool-exec/src/main.rs` 实现三个入口：

- `--version`：输出 `{"version":"0.5.0"}`（Portico 用它做协议漂移校验）；
- `--list`：输出内置工具定义数组（name/description/parameters/timeout_ms）；
  在嵌套沙箱里 bash 初始化失败时退回「仅文件/搜索工具」并在 stderr 说明；
- 默认：从 stdin 读 `{workspace, allow_paths?, allow_write_paths?, allow_bash,
  tool, args, bash_timeout_ms?}`，用 `BuiltinToolSet::new_with_paths` 构造后
  `set.call(tool, args)`，成功输出 `{"ok":true,"content":...}`，失败输出
  `{"ok":false,"error":{"code","message"}}`；`bash_timeout_ms` 折进
  `args.timeout_ms`（zgraph 的 bash 从参数读超时）。

完整源码已在本次开发中写到 zgraph 仓的该路径（未提交到 zgraph 仓库，也未提交到
本仓；本仓只带二进制）。`--list` 的 stub 与 `overwrite` 映射要点：

- `--list` 先尝试带 bash 构造；失败（嵌套 Seatbelt）则退回无 bash 构造并打印
  `bash unavailable: ... (file tools only)`；
- Portico 的 `write` 语义是「新建或覆盖」，适配器会补 `overwrite=true`
  （审批在 Portico 侧先行），因为 zgraph 的 write 默认拒绝覆盖（CAS）。

## 构建

```bash
cd ~/lczyzs/code/zgraph
cargo build -p zgraph-tool-exec --release \
  --config 'source.crates-io.replace-with="ustc"' \
  --config 'source.ustc.registry="sparse+https://mirrors.ustc.edu.cn/crates.io-index/"'
cp target/release/zgraph-tool-exec <zportico>/plugins/tools_code/bin/
chmod +x <zportico>/plugins/tools_code/bin/zgraph-tool-exec
```

直连 crates.io 慢时用上面的 USTC 镜像；本机 `~/.cargo/config.toml` 里也有代理说明。
`cargo build` 只需要 Rust 工具链（本次用 cargo 1.100.1），产物不要求运行时 Rust。

## 验证

```bash
B=plugins/tools_code/bin/zgraph-tool-exec
$B --version                      # {"version":"0.5.0"}
$B --list | head -c 200            # 工具定义 JSON
uv run pytest tests/plugins/tools_code/test_zgraph_real.py -q
```

真实集成测试共 6 项：version/list、read/glob/grep、write/edit（含 Portico 侧
diff）、jail 逃逸拒绝、bash（嵌套沙箱时自动 skip 并说明）。
校验和：

```
SHA256(zgraph-tool-exec) = 477b3690e31442d9e9ae9098d884492883b8dde46c407a2ae48787b7e1ca0b23
```
