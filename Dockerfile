# syntax=docker/dockerfile:1.7
# ZPortico：多阶段构建（Web 静态产物 + Python 运行时）。

FROM node:22-bookworm-slim AS web
ARG NPM_REGISTRY=""
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN if [ -n "$NPM_REGISTRY" ]; then npm config set registry "$NPM_REGISTRY"; fi \
    && npm ci --no-audit --no-fund
COPY web/ ./
# 版本号唯一来源在 src/portico/version.py，vite.config.ts 从这里读出来注入前端。
# 只复制这一个文件，版本没变时这一层仍然命中缓存。
COPY src/portico/version.py /build/src/portico/version.py
RUN npm run build


# toolchain 只放系统依赖与 Python 依赖，不包含 src/plugins/dist。
# 这样源码或 tag 变化不会让 apt/pip 层失效；dev 的 Chromium/node 层也能复用。
FROM python:3.13-slim-bookworm AS toolchain

ARG APT_MIRROR=""
ARG PIP_INDEX_URL=""

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# bubblewrap 是 Linux bash 沙箱的执行器；git 供 worktree 使用。
RUN if [ -n "$APT_MIRROR" ]; then \
      sed -i "s|deb.debian.org|$APT_MIRROR|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get -o Acquire::ForceIPv4=true -o Acquire::Retries=5 update \
    && apt-get -o Acquire::ForceIPv4=true install -y --no-install-recommends \
       bubblewrap git ca-certificates openssh-client \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# agent 在 worktree 里本地 commit 需要身份
RUN git config --system user.name "ZPortico Agent" \
    && git config --system user.email "zportico-agent@localhost"

COPY pyproject.toml README.md ./
RUN if [ -n "$PIP_INDEX_URL" ]; then \
      pip config set global.index-url "$PIP_INDEX_URL"; \
    fi \
    && python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install --upgrade pip \
    && pip install -r /tmp/requirements.txt

RUN mkdir -p /app/config /data /workspaces

EXPOSE 8787
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/api/v1/health', timeout=3).status == 200 else 1)"

ENTRYPOINT ["/app/deploy/docker-entrypoint.sh"]
CMD ["portico", "-c", "/app/config/portico.yaml", "serve"]


# 生产 runtime：在 toolchain 上叠加源码与前端产物；版本层只影响很小的尾部。
FROM toolchain AS runtime

COPY src ./src
COPY plugins ./plugins
COPY deploy ./deploy
COPY scripts ./scripts
COPY --from=web /build/web/dist ./web/dist
RUN pip install --no-deps . \
    && chmod 755 /app/deploy/docker-entrypoint.sh


# 自开发/质量门镜像：先装测试工具链，再叠加源码，避免源码/tag 变化让大层失效。
FROM toolchain AS dev

ARG PIP_INDEX_URL=""

RUN if [ -n "$PIP_INDEX_URL" ]; then \
      pip config set global.index-url "$PIP_INDEX_URL"; \
    fi \
    && pip install pytest pytest-asyncio ruff hatchling \
    && apt-get -o Acquire::ForceIPv4=true update \
    && apt-get -o Acquire::ForceIPv4=true install -y --no-install-recommends \
       chromium fonts-liberation \
    && rm -rf /var/lib/apt/lists/*

# 复用 web 构建阶段的 Node 22（Debian bookworm 的 nodejs 版本太旧）
COPY --from=web /usr/local/bin/node /usr/local/bin/node
COPY --from=web /usr/local/lib/node_modules /usr/local/lib/node_modules
RUN ln -sf /usr/local/lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -sf /usr/local/lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# 前端测试依赖与源码（worktree 通过符号链接复用 node_modules）
COPY --from=web /build/web/node_modules /app/web/node_modules
COPY web/package.json web/package-lock.json web/tsconfig.json web/vite.config.ts web/index.html web/playwright.config.ts /app/web/
COPY web/src /app/web/src
COPY web/e2e /app/web/e2e

# 应用源码与测试
COPY src ./src
COPY plugins ./plugins
COPY deploy ./deploy
COPY --from=web /build/web/dist ./web/dist
RUN pip install --no-deps . \
    && chmod 755 /app/deploy/docker-entrypoint.sh
COPY tests ./tests
# tests/kernel/test_version.py 守着「版本号只有一处字面量」这条不变量，要读
# Dockerfile / release-image.yml / scripts/bump-version.py 的原文。dev 镜像的 COPY
# 清单是刻意收窄的，不补这几个文件 pytest 会以 FileNotFoundError 失败（v0.1.81
# 首次带这个测试发布时即因此挂掉 CI）。
COPY Dockerfile ./
COPY scripts ./scripts
COPY .github/workflows/release-image.yml ./.github/workflows/release-image.yml
# tests/kernel/test_workspace_path_invariant.py 要读 docker-compose.yml 原文
# （容器里的工作区挂载点固定 /workspaces、宿主侧由 PORTICO_WORKSPACES 配）。
# 同样属于「dev 镜像 COPY 清单刻意收窄」漏掉的文件，v0.1.103 首次带这个测试
# 发布时即因此挂掉 CI。
COPY docker-compose.yml ./

# 默认构建目标仍是精简 runtime（dev 仅供自开发/质量门使用）
FROM runtime AS release
