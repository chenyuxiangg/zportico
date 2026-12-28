# ZPortico 仓库约定

## 提交与分支

- 一特性一分支，合入 main 用 `git merge --no-ff`（用户在当轮明确要求「直接推 main」时可省略分支）。
- 提交信息用单行长消息：`类型：Feature|Fix 本次修改详细说明：… 测试用例说明：… 测试报告：… 遗留问题：…`。
- 提交一定要使用 chenyuxiangg 身份

## 共享环境

- 依赖由仓库根的 `.portico/env.toml` 声明；`.venv` / `web/node_modules` 可能是指向项目共享环境的软链，
  不要 `rm -rf`，也不要在 worktree 里重新 `npm ci`。
- 装包先看 `env_status`；用 `env_step`（加锁、新代际、冒烟后切换）而不是直接 `pip install` / `npm install`。
- 不要 `pip install -e .`：项目自身走 `PYTHONPATH`，console script 用 shim。
- 改工具链版本只改 `.portico/env.toml` 的 `[toolchain]`；不要写死宿主路径或版本。
- 每轮的 `## Shared environment` 卡片给出当前 root / 工具链 / pending，以它为准。

## 发布前检查（必须自己跑，不要跳过）

在 worktree 根执行，任何一项失败都不要发布：

```bash
# 后端
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check src plugins tests

# 前端（改了 web/ 才需要）
cd web && npx tsc --noEmit && npx vitest run && npm run build

# 改了对话/审批/文件树等 UI 时再跑 E2E（必须带 PLAYWRIGHT_CHROMIUM，见下）
cd web && PLAYWRIGHT_CHROMIUM=/workspaces/toolchain/browsers/chrome npx playwright test
```

- 先在本地跑，失败先修；不要把同一个失败命令反复重跑刷屏。
- 报告里写清通过数量与仍未跑的项目（例如没装 `web/node_modules` 时的 E2E）。
- **不用手动加 `PYTHONPATH=src`**：`pyproject.toml` 的 `[tool.pytest.ini_options]`
  已配 `pythonpath = ["src"]`，`python -m pytest` 一定测这份 checkout 的源码。
  曾经缺这一行时，`import portico` 会落到 site-packages 里的安装副本上，改完代码
  跑的是旧包（表现：改动没生效、version 断言报「0.1.83 != 0.1.82」）。
  守卫用例 `tests/kernel/test_version.py::test_imports_come_from_this_checkout`
  会在这一行被删掉时立刻失败。

### E2E 用哪只浏览器

E2E 一律走部署机上的便携 Chrome：

```bash
/workspaces/toolchain/browsers/chrome --version
# Google Chrome for Testing 161.0.8219.4
```

- 跑 E2E 时**必须**带 `PLAYWRIGHT_CHROMIUM=/workspaces/toolchain/browsers/chrome`。
  `web/playwright.config.ts` 按「`PLAYWRIGHT_CHROMIUM` → `/usr/bin/chromium` 等 → Playwright `chrome` 通道」
  解析浏览器，前两条不满足时它会去用本机 Chrome 通道，然后直接失败。
- 版本：部署机上装的是 **161.0.8219.4**（Playwright chromium revision 1260，即 `@playwright/test@1.66.1` 的配套版本）。
  `web/package-lock.json` 目前钉的是 **1.66.0**（revision 1259 / 160.0.8195.19），实测 1.66.0 驱动 161.0.8219.4 正常
  （启动、`setContent`、截图、真实 HTTP 页面都过），所以不必强制对齐；但升 `@playwright/test` 时要顺手核对
  `playwright-core/browsers.json` 里的 `browserVersion`，跨大版本可能 CDP 协议不匹配。
- 装在哪：`/workspaces/toolchain/browsers/`
  目录里带 `sysroot/` 补齐缺失的运行库和字体、中文用文泉驿。
  丢失或升级时照 `/workspaces/toolchain/browsers/README.md` 重建，不要用 `npx playwright install`——
  `cdn.playwright.dev` 会 302 到不可达域名。
- 兜底路径：系统真的没有 `/workspaces/toolchain/browsers/chrome` 时，先按那份 README 重装（约 5 分钟），
  不要跳过 E2E 直接报「没有浏览器」。

## 版本号

- **唯一来源：`src/portico/version.py` 的 `__version__`**。仓库里只有这一处写着版本号字面量。
- 派生关系：`pyproject.toml`（`dynamic = ["version"]` + `[tool.hatch.version]`）打包时读它；
  `web/vite.config.ts` 读它并注入 `__APP_VERSION__`，供 `web/src/lib/version.ts` 使用；
  `/api/v1/health`、`portico version`、侧栏的 `v{版本}` 全都来自它。
- 改版本只改这一处：`python3 scripts/bump-version.py`（默认 patch +1，也可以 `0.2.0`）。
  不要再去改 `package.json` / Dockerfile / CI 里的版本——那些地方已经不再持有版本号。
- `scripts/bump-version.py --check` 与 `tests/kernel/test_version.py` 守住这条不变量：
  谁再写一份版本号进去，测试就会失败。
- CI 会用 Git tag 校验该文件：`v0.1.82` 的 tag 配 `0.1.81` 的源码会直接失败，不会推出错版本镜像。

## 发布

- 用户明确说“发布”时，意思是：回合到main + 推送main + 打tag，当有冲突时先解决冲突；
