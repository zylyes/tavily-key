#!/usr/bin/env bash
# Tavily Key Pool — Linux Server 版一键部署脚本
# 用法:
#   sudo ./install.sh --domain api.example.com [--port 8000] [--token 访问令牌] [--dir /opt/tavily]
#
# 功能:
#   1. 安装 Python 依赖
#   2. 构建前端（web/dist，v0.8.0 起 Dashboard 必需）
#   3. 生成 server 模式 data/config.json（绑定域名、0.0.0.0 监听）
#   4. 安装 systemd 服务（dashboard + mcp）
#   5. 生成 Nginx 反向代理配置（绑定域名）
set -euo pipefail

DOMAIN=""
PORT="8000"
TOKEN=""
TOKEN_SET=0
APP_DIR="/opt/tavily"
SRC_DIR="$(cd "$(dirname "$0")/../.." && pwd)"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --domain) DOMAIN="$2"; shift 2 ;;
    --port)   PORT="$2";   shift 2 ;;
    --token)  TOKEN="$2"; TOKEN_SET=1; shift 2 ;;
    --dir)    APP_DIR="$2"; shift 2 ;;
    *) echo "未知参数: $1"; exit 1 ;;
  esac
done

if [[ -z "$DOMAIN" ]]; then
  echo "错误: 请通过 --domain 指定域名，例如: sudo ./install.sh --domain api.example.com"
  exit 1
fi

if [[ "$(id -u)" -ne 0 ]]; then
  echo "错误: 请使用 sudo 运行（需要写入 /etc/systemd/system 与 /etc/nginx）。"
  exit 1
fi

echo "==> 1/6 复制项目到 $APP_DIR"
mkdir -p "$APP_DIR"
# 部署前明确创建独立 data 目录（仅用于运行时数据，不从源码复制，避免覆盖已有运行数据）
mkdir -p "$APP_DIR/data"

if [[ "$SRC_DIR" != "$APP_DIR" ]]; then
  if command -v rsync >/dev/null 2>&1; then
    rsync -a --delete \
      --exclude='data/' \
      --exclude='.venv/' \
      --exclude='venv/' \
      --exclude='node_modules/' \
      --exclude='web/node_modules/' \
      --exclude='web/dist/' \
      --exclude='.env' \
      --exclude='.env.*' \
      --exclude='*.db' \
      --exclude='*.db-shm' \
      --exclude='*.db-wal' \
      --exclude='*.sqlite' \
      --exclude='*.sqlite-*' \
      --exclude='*.log' \
      --exclude='.tavily-secret.key' \
      --exclude='/config.json' \
      --exclude='/keys.txt' \
      --exclude='/tavily_keys.db' \
      --exclude='/tavily_keys.db-shm' \
      --exclude='/tavily_keys.db-wal' \
      --exclude='/tavily.log' \
      --exclude='/mcp_server.log' \
      --exclude='/dashboard_server.log' \
      --exclude='/dashboard_server.err.log' \
      --exclude='/.tavily-secret.key' \
      --exclude='.git/' \
      --exclude='__pycache__/' \
      --exclude='.pytest_cache/' \
      --exclude='.ruff_cache/' \
      --exclude='out/' \
      --exclude='build/' \
      --exclude='dist/' \
      "$SRC_DIR"/ "$APP_DIR"/
  else
    echo "    未检测到 rsync，使用 cp 回退方案（显式排除敏感/运行时文件）"
    _data_backup=""
    if [[ -d "$APP_DIR/data" ]]; then
      _data_backup="$(mktemp -d)"
      cp -a "$APP_DIR/data" "$_data_backup"/ 2>/dev/null || true
    fi
    cp -a "$SRC_DIR"/. "$APP_DIR"/
    if [[ -n "$_data_backup" && -d "$_data_backup/data" ]]; then
      rm -rf "$APP_DIR/data"
      cp -a "$_data_backup/data" "$APP_DIR"/
      rm -rf "$_data_backup"
    else
      rm -rf "$APP_DIR/data"
      [[ -n "$_data_backup" ]] && rm -rf "$_data_backup" || true
    fi
    rm -rf "$APP_DIR/.venv" "$APP_DIR/venv" "$APP_DIR/node_modules" "$APP_DIR/web/node_modules" "$APP_DIR/web/dist" \
           "$APP_DIR/.git" "$APP_DIR/__pycache__" "$APP_DIR/.pytest_cache" "$APP_DIR/.ruff_cache" "$APP_DIR/out" "$APP_DIR/build" "$APP_DIR/dist" 2>/dev/null || true
    rm -f "$APP_DIR"/.env "$APP_DIR"/.env.* 2>/dev/null || true
    # 显式移除根目录 legacy 文件，避免 paths.migrate_legacy() 把源码机密迁入部署 data
    rm -f "$APP_DIR/config.json" "$APP_DIR/keys.txt" "$APP_DIR/tavily_keys.db" "$APP_DIR/tavily_keys.db-shm" "$APP_DIR/tavily_keys.db-wal" \
          "$APP_DIR/tavily.log" "$APP_DIR/mcp_server.log" "$APP_DIR/dashboard_server.log" "$APP_DIR/dashboard_server.err.log" "$APP_DIR/.tavily-secret.key" 2>/dev/null || true
    find "$APP_DIR" -path "$APP_DIR/data" -prune -o -type f \( -name "*.log" -o -name ".tavily-secret.key" -o -name "*.db" -o -name "*.db-shm" -o -name "*.db-wal" -o -name "*.sqlite" -o -name "*.sqlite-*" \) -delete 2>/dev/null || true
    find "$APP_DIR" -maxdepth 1 -type f \( -name "config.json" -o -name "keys.txt" \) -delete 2>/dev/null || true
    find "$APP_DIR" -path "$APP_DIR/data" -prune -o -type d -name "__pycache__" -exec rm -rf {} + 2>/dev/null || true
    mkdir -p "$APP_DIR/data"
  fi
else
  echo "    源目录与目标目录相同，跳过复制"
fi
cd "$APP_DIR"

echo "==> 2/6 安装 Python 依赖"
if [[ ! -x .venv/bin/python3 ]]; then
  python3 -m venv .venv
fi
.venv/bin/pip install --upgrade pip -q
.venv/bin/pip install -r requirements.txt -q

echo "==> 3/6 构建前端（web/dist，v0.8.0 起 Dashboard 必需）"
if command -v npm >/dev/null 2>&1 && command -v node >/dev/null 2>&1; then
  cd web
  npm ci -q || { echo "错误: npm ci 失败，可尝试镜像: npm config set registry https://registry.npmmirror.com"; exit 1; }
  npm run build -q || { echo "错误: 前端构建失败，请检查上方 npm 输出"; exit 1; }
  cd "$APP_DIR"
  if [[ ! -f web/dist/index.html ]]; then
    echo "错误: 前端构建未产出 web/dist/index.html"
    exit 1
  fi
  echo "    前端构建完成: web/dist"
else
  echo "错误: 未检测到 Node.js/npm——v0.8.0 起 Dashboard 前端（Vue 3）需要 Node.js LTS 构建，否则服务无法启动。"
  echo "请先安装 Node.js LTS（https://nodejs.org/）后重新运行本脚本。"
  exit 1
fi

echo "==> 4/6 生成 data/config.json（server 模式）"
mkdir -p data
DOMAIN="$DOMAIN" PORT="$PORT" TOKEN="$TOKEN" TOKEN_SET="$TOKEN_SET" python3 - << 'PY'
import json
import os
import sys
import tempfile
from pathlib import Path

domain = os.environ.get("DOMAIN", "")
port_raw = os.environ.get("PORT", "8000")
token = os.environ.get("TOKEN", "")
token_set = os.environ.get("TOKEN_SET", "0") == "1"
try:
    port = int(port_raw)
except ValueError:
    port = 8000
p = Path("data/config.json")
p.parent.mkdir(parents=True, exist_ok=True)
# 仅在首次没有配置时生成全新 server 配置；重跑时保留现有合法配置，显式 --token 才更新 auth_token
# 已有配置解析失败或非对象时 fail-closed：向 stderr 报错并以非零退出，原文件不被替换
if p.is_file():
    try:
        raw = p.read_text(encoding="utf-8-sig")
    except Exception:
        print("错误: data/config.json 读取失败，拒绝覆盖损坏配置", file=sys.stderr)
        sys.exit(1)
    try:
        existing = json.loads(raw)
    except Exception:
        print("错误: data/config.json 解析失败，拒绝覆盖损坏配置", file=sys.stderr)
        sys.exit(1)
    if not isinstance(existing, dict):
        print("错误: data/config.json 非对象类型，拒绝覆盖损坏配置", file=sys.stderr)
        sys.exit(1)
    existing["mode"] = "server"
    existing["domain"] = domain
    existing["host"] = "0.0.0.0"
    existing["port"] = port
    if token_set:
        existing["auth_token"] = token
    cfg = existing
else:
    cfg = {
        "mode": "server",
        "domain": domain,
        "host": "0.0.0.0",
        "port": port,
        "auth_token": token,
    }
with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=str(p.parent), delete=False) as tf:
    json.dump(cfg, tf, ensure_ascii=False, indent=2)
    tf.write("\n")
    tmp = tf.name
os.replace(tmp, p)
try:
    os.chmod(p, 0o600)
except OSError:
    pass
PY
if [[ "$TOKEN_SET" -eq 1 ]]; then
  echo "    已处理 data/config.json（已更新 domain/port，auth_token 已按显式 --token 更新）"
else
  echo "    已处理 data/config.json（保留现有 token/mcp/proxy/theme 等配置，已更新 domain/port）"
fi

echo "==> 5/6 安装 systemd 服务"
sed -e "s|/opt/tavily|$APP_DIR|g" deploy/linux-server/tavily-dashboard.service > /etc/systemd/system/tavily-dashboard.service
sed -e "s|/opt/tavily|$APP_DIR|g" deploy/linux-server/tavily-mcp.service > /etc/systemd/system/tavily-mcp.service
systemctl daemon-reload
systemctl enable --now tavily-dashboard
systemctl enable tavily-mcp || true
echo "    Dashboard 服务已启动: systemctl status tavily-dashboard"
echo "    MCP 服务已注册(默认不启动): systemctl start tavily-mcp"

echo "==> 6/6 生成 Nginx 反向代理配置"
if command -v nginx >/dev/null 2>&1; then
  DOMAIN="$DOMAIN" PORT="$PORT" python3 - << 'PY'
import os
from pathlib import Path
domain = os.environ["DOMAIN"]
port = os.environ["PORT"]
tpl = Path("deploy/linux-server/nginx.conf.example").read_text(encoding="utf-8")
out = tpl.replace("your-domain.example.com", domain).replace("127.0.0.1:8000", f"127.0.0.1:{port}")
Path("/etc/nginx/conf.d/tavily.conf").write_text(out, encoding="utf-8")
PY
  if nginx -t 2>/dev/null; then
    systemctl reload nginx || true
    echo "    Nginx 已配置并重载: http://$DOMAIN"
  else
    echo "    Nginx 配置已写入 /etc/nginx/conf.d/tavily.conf，但 nginx -t 校验未通过，请手动检查后 reload。"
  fi
else
  echo "    未检测到 Nginx，跳过。可稍后手动部署 deploy/linux-server/nginx.conf.example"
fi

echo ""
echo "部署完成！"
echo "  - 访问地址: http://$DOMAIN"
echo "  - 配置文件: $APP_DIR/data/config.json"
echo "  - 管理命令: systemctl {status|restart|stop} tavily-dashboard"
