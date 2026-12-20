#!/bin/sh
# 首次启动时把镜像里的默认配置种到 /app/config，之后 settings 写入器直接改这个文件。
set -eu
mkdir -p /app/config /data /workspaces
if [ ! -f /app/config/portico.yaml ]; then
  cp /app/deploy/portico.container.yaml /app/config/portico.yaml
fi
# git 的系统配置：工作区归服务账号所有时，容器内 git 以 root 跑会被
# "dubious ownership" 拒绝所有操作（GIT_CONFIG_SYSTEM 指向这里）。
if [ ! -f /app/config/gitconfig ]; then
  cp /app/deploy/gitconfig /app/config/gitconfig
fi
exec "$@"
