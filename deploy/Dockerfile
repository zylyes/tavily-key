# Tavily Key Pool — Docker 镜像（Linux Server 版容器化）
#
# 构建上下文 = 项目根目录（docker build -f deploy/Dockerfile .）
# 依赖 .dockerignore（根目录）控制传入构建上下文的内容。
#
# 说明：
#   - v0.8.0 起 Dashboard 必需 web/dist 前端构建产物（缺失则服务无法启动），
#     故先用 Node 阶段构建前端（与 deploy/linux-server/install.sh 一致：
#     npm ci && npm run build），再复制进运行时镜像。
#   - 面板服务入口 `python app/dashboard.py --server` 与 systemd 的
#     tavily-dashboard.service 等价（同一 FastAPI app、同一份 config.json）；
#     `--server` 为纯服务模式，容器内以前台进程运行。
#   - MCP / 搜索代理不单独开进程：与 Windows Local 形态一致，由面板 lifespan
#     按 config.json 的 mcp_auto_start / proxy_auto_start 作为子进程随动；
#     如需独立 MCP 容器，见 docker-compose.yml 的 mcp profile。
#   - 本镜像未经实测（Windows 无 Docker 环境，仅产出文件）。

# ── 阶段 1：构建前端（web/dist）──────────────────────────────
FROM node:22-alpine AS web-builder
WORKDIR /build/web
# 先复制锁文件以充分利用依赖层缓存
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

# ── 阶段 2：Python 运行时 ─────────────────────────────────────
FROM python:3.14-slim

# 时区/编码基础环境（日志时间、UTF-8）
ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

# 安装 Python 依赖（requirements.txt 与 systemd 部署一致）
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

# 非 root 运行用户（固定 UID/GID 10001，供 bind mount 卷 chown 使用）
RUN groupadd --gid 10001 tavily \
    && useradd --uid 10001 --gid 10001 --home-dir /app --no-create-home tavily

# 复制应用代码（仅运行所需：app/ 源码、前端构建产物、图标资源）
COPY --from=web-builder /build/web/dist /app/web/dist
COPY app/ /app/app/
COPY assets/ /app/assets/

# 数据目录：data/（config.json、.tavily-secret.key、tavily_keys.db、日志、backups/）
# 运行时以卷挂载持久化，见 docker-compose.yml
RUN mkdir -p /app/data && chown -R tavily:tavily /app

# 入口脚本：默认以 tavily 用户运行；以 root 启动时自动 chown 数据目录后降权
COPY deploy/docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod +x /usr/local/bin/docker-entrypoint.sh

USER tavily

# 面板 8000 / MCP 8001（settings 默认值）；搜索代理 8002 若需暴露请自行添加
EXPOSE 8000 8001

ENTRYPOINT ["docker-entrypoint.sh"]
# 与 tavily-dashboard.service 等价的前台服务模式
CMD ["python", "app/dashboard.py", "--server"]
