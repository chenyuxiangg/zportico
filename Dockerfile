# syntax=docker/dockerfile:1.7
# ZPortico：多阶段构建（Web 静态产物 + Python 运行时）。

FROM node:22-bookworm-slim AS web
ARG NPM_REGISTRY=""
ARG APP_VERSION="0.1.0"
WORKDIR /build/web
COPY web/package.json web/package-lock.json ./
RUN if [ -n "$NPM_REGISTRY" ]; then npm config set registry "$NPM_REGISTRY"; fi \
    && npm ci --no-audit --no-fund
COPY web/ ./
RUN VITE_APP_VERSION="$APP_VERSION" npm run build

FROM python:3.13-slim-bookworm AS runtime

# 可选构建参数：国内服务器可用镜像源显著提速；默认保持官方源。
ARG APT_MIRROR=""
ARG PIP_INDEX_URL=""
ARG APP_VERSION="0.1.0"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PORTICO_VERSION="$APP_VERSION" \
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
# 依赖层只依赖 pyproject.toml：源码变更不会让 400MB+ 的依赖层重装/重推
RUN if [ -n "$PIP_INDEX_URL" ]; then \
      pip config set global.index-url "$PIP_INDEX_URL"; \
    fi \
    && python -c "import tomllib; print('\n'.join(tomllib.load(open('pyproject.toml','rb'))['project']['dependencies']))" > /tmp/requirements.txt \
    && pip install --upgrade pip \
    && pip install -r /tmp/requirements.txt

COPY src ./src
COPY plugins ./plugins
COPY deploy ./deploy
COPY --from=web /build/web/dist ./web/dist
RUN pip install --no-deps .

RUN mkdir -p /app/config /data /workspaces \
    && chmod 755 /app/deploy/docker-entrypoint.sh

EXPOSE 8787
VOLUME ["/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=25s --retries=3 \
  CMD python -c "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8787/api/v1/health', timeout=3).status == 200 else 1)"

ENTRYPOINT ["/app/deploy/docker-entrypoint.sh"]
CMD ["portico", "-c", "/app/config/portico.yaml", "serve"]


# 自开发/质量门镜像：带 pytest、ruff、Node/npm 和前端依赖。
# 生产仍用 runtime target；自开发部署可用 target=dev。
FROM runtime AS dev

ARG PIP_INDEX_URL=""

RUN if [ -n "$PIP_INDEX_URL" ]; then \
      pip config set global.index-url "$PIP_INDEX_URL"; \
    fi \
    && pip install pytest pytest-asyncio ruff \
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
COPY --from=web /build/web/dist /app/web/dist
COPY web/package.json web/package-lock.json web/tsconfig.json web/vite.config.ts web/index.html web/playwright.config.ts /app/web/
COPY web/src /app/web/src
COPY web/e2e /app/web/e2e

# 后端测试
COPY tests ./tests

# 默认构建目标仍是精简 runtime（dev 仅供自开发/质量门使用）
FROM runtime AS release
