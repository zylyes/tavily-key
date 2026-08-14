#!/bin/sh
# Tavily Key Pool 容器入口脚本
#
# 默认镜像以非 root 用户（tavily，UID/GID 10001）运行。
# 若以 root 启动（如 bind mount 卷目录属主与 tavily 不一致时手动
# docker run --user 0 或 compose user: "0"），先修正 /app/data 属主
# 再降权执行主进程，避免数据目录权限问题。
set -e

if [ "$(id -u)" = "0" ]; then
    mkdir -p /app/data
    chown -R 10001:10001 /app/data
    # 降权到 tavily 用户后执行原始命令
    exec su -s /bin/sh -c 'exec "$@"' tavily -- "$@"
fi

exec "$@"
