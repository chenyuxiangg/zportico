#!/bin/sh
# 首次启动时把镜像里的默认配置种到 /app/config，之后 settings 写入器直接改这个文件。
set -eu
mkdir -p /app/config /data /workspaces
if [ ! -f /app/config/portico.yaml ]; then
  cp /app/deploy/portico.container.yaml /app/config/portico.yaml
fi
exec "$@"
