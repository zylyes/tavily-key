# Linux Server 部署

<cite>来源：[file://deploy/linux-server/README.md](file://deploy/linux-server/README.md) · [file://deploy/linux-server/install.sh](file://deploy/linux-server/install.sh) · [file://deploy/linux-server/config.server.json](file://deploy/linux-server/config.server.json)</cite>

## 目录

- [概述](#概述)
- [部署架构](#部署架构)
- [前置条件](#前置条件)
- [一键部署](#一键部署)
- [手动部署](#手动部署)
- [配置说明](#配置说明)
- [systemd 服务](#systemd-服务)
- [Nginx 反向代理](#nginx-反向代理)
- [启动与验证](#启动与验证)
- [安全建议](#安全建议)
- [常见问题](#常见问题)
- [相关文档](#相关文档)

## 概述

Tavily Key Pool 的 Linux Server 版面向 **Linux 云服务器**，通过 **域名** 对外提供服务，适合部署在公网 VPS 上，供多人 / 多 Agent 访问。本文介绍两种部署路径：

- **一键部署**：使用 [file://deploy/linux-server/install.sh](file://deploy/linux-server/install.sh) 自动完成依赖安装、前端构建、配置生成、systemd 服务注册和 Nginx 反向代理配置。
- **手动部署**：分步执行上述操作，便于自定义安装路径、端口和后续排障。

部署完成后，服务以 `tavily-dashboard` 与 `tavily-mcp` 两个 systemd 服务运行，由 Nginx 对外绑定域名。项目整体信息可参见[项目概述](项目概述/项目概述.md)。

## 部署架构

```mermaid
flowchart LR
    Client["浏览器 / Agent 客户端"]
    Nginx["Nginx 反向代理<br/>server_name 绑定域名"]
    Dashboard["tavily-dashboard<br/>systemd 服务"]
    MCP["tavily-mcp<br/>systemd 服务"]
    Config["data/config.json"]

    Client -->|"HTTPS / HTTP"| Nginx
    Nginx -->|"proxy_pass 127.0.0.1:PORT"| Dashboard
    Dashboard -->|"读取"| Config
    Dashboard -. "按需启动" .-> MCP
```

## 前置条件

| 条件 | 说明 |
| --- | --- |
| Linux 服务器 | Ubuntu / Debian / CentOS 均可，安装 `python3`、`python3-venv`、`pip` |
| Node.js LTS | v0.8.0 起 Dashboard 前端为 Vue 3 工程，须构建 `web/dist`；一键脚本会自动构建，手动部署需自行构建 |
| 域名 | 已备案 / 可访问的域名，A 记录解析到服务器公网 IP |
| Nginx（推荐） | `sudo apt install nginx` |

## 一键部署

进入脚本目录并执行：

```bash
cd deploy/linux-server
sudo ./install.sh --domain api.example.com --port 8000 --token 你的访问令牌
```

### 参数说明

| 参数 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `--domain` | 是 | — | 对外服务的域名，须与 DNS A 记录一致 |
| `--port` | 否 | `8000` | 后端监听端口 |
| `--token` | 否 | 空 | 访问令牌，公网部署强烈建议设置 |
| `--dir` | 否 | `/opt/tavily` | 项目安装目录 |

脚本必须以 root 权限运行，因为它需要写入 `/etc/systemd/system` 与 `/etc/nginx`。

### 脚本执行流程

```mermaid
flowchart TD
    A["sudo ./install.sh --domain api.example.com"]
    B["复制项目到 APP_DIR"]
    C["安装 Python 依赖"]
    D["构建前端 web/dist"]
    E["生成 data/config.json"]
    F["安装 systemd 服务"]
    G["生成 Nginx 配置"]
    H["部署完成"]

    A --> B --> C --> D --> E --> F --> G --> H
```

脚本自动完成以下步骤：

| 步骤 | 操作 | 说明 |
| --- | --- | --- |
| 1 | 复制项目 | 复制到 `/opt/tavily`（可用 `--dir` 修改） |
| 2 | 安装依赖 | 创建 `.venv` 并安装 `requirements.txt` |
| 3 | 构建前端 | `npm ci && npm run build` 产出 `web/dist`（v0.8.0 起 Dashboard 必需） |
| 4 | 生成配置 | 生成 `data/config.json`（mode=server，绑定域名，监听 0.0.0.0） |
| 5 | 安装服务 | 启动 `tavily-dashboard`，注册 `tavily-mcp` |
| 6 | Nginx | 生成 `/etc/nginx/conf.d/tavily.conf` 并执行 `nginx -t` 校验后重载 |

> 若服务器未检测到 Node.js/npm，脚本会中止执行。请先安装 **Node.js LTS** 后重新运行。

## 手动部署

如果不使用一键脚本，可参考 [file://deploy/linux-server/README.md](file://deploy/linux-server/README.md) 的步骤手动完成。

### 1. 安装依赖

```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 2. 构建前端

```bash
cd web
npm ci
npm run build
cd ..
```

v0.8.0 起 Dashboard 需要 `web/dist` 构建产物，缺失时服务无法启动。

### 3. 生成 server 模式配置

```bash
mkdir -p data
cp deploy/linux-server/config.server.json data/config.json
```

编辑 `data/config.json`，将 `domain` 替换为你的域名，并填写 `auth_token`。模板内容可参考 [file://deploy/linux-server/config.server.json](file://deploy/linux-server/config.server.json)：

```json
{
  "mode": "server",
  "domain": "your-domain.example.com",
  "host": "0.0.0.0",
  "port": 8000,
  "auth_token": ""
}
```

### 4. 安装 systemd 服务

```bash
sudo cp deploy/linux-server/tavily-dashboard.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now tavily-dashboard
```

### 5. 配置 Nginx 反向代理

```bash
sudo cp deploy/linux-server/nginx.conf.example /etc/nginx/conf.d/tavily.conf
# 编辑: server_name 换成你的域名，proxy_pass 端口与 data/config.json 一致
sudo nginx -t && sudo systemctl reload nginx
```

## 配置说明

`data/config.json` 是 server 模式的核心配置文件：

| 字段 | 说明 |
| --- | --- |
| `mode` | 运行模式，固定为 `server` |
| `domain` | 对外域名 |
| `host` | 监听地址，固定为 `0.0.0.0` |
| `port` | 监听端口，须与 Nginx `proxy_pass` 一致 |
| `auth_token` | 访问令牌；公网部署强烈建议设置 |

更完整的配置说明请参考[配置管理](配置管理/配置管理.md)页面。修改配置文件后需重启服务才能生效：

```bash
sudo systemctl restart tavily-dashboard
```

## systemd 服务

部署涉及两个 systemd 服务：

| 服务 | 作用 | 默认状态 |
| --- | --- | --- |
| `tavily-dashboard` | 运行 Dashboard 主服务（读取 `data/config.json`） | 随部署自动启动 |
| `tavily-mcp` | MCP Server（供 MCP 客户端调用） | 注册但默认不启动，按需手动启动 |

MCP 服务的具体能力参见[服务集成：MCP、搜索代理、Research 与通知](核心功能/服务集成.md)。

常用运维命令：

```bash
systemctl status tavily-dashboard      # 查看状态
systemctl restart tavily-dashboard     # 重启
journalctl -u tavily-dashboard -n 100  # 查看最近 100 行日志
systemctl start tavily-mcp             # 手动启动 MCP
```

## Nginx 反向代理

Nginx 配置由部署脚本根据 `nginx.conf.example` 模板生成，写入 `/etc/nginx/conf.d/tavily.conf`，配置要点：

- `server_name` 绑定部署域名
- `proxy_pass` 指向 `127.0.0.1:<port>`

配置完成后校验并重载：

```bash
sudo nginx -t
sudo systemctl reload nginx
```

如需启用 HTTPS，可借助 certbot 一键签发并自动续期：

```bash
sudo certbot --nginx -d api.example.com
```

## 启动与验证

部署完成后可按以下顺序验证：

1. 查看服务状态：

   ```bash
   systemctl status tavily-dashboard
   ```

2. 本机自测：

   ```bash
   curl http://127.0.0.1:8000
   ```

3. 浏览器访问 `http://你的域名`，确认 Dashboard 可正常打开。

4. 登录后在**设置页**设置访问令牌，避免公网裸奔。

## 安全建议

- 公网部署务必设置访问令牌，防止未授权访问。
- 推荐启用 HTTPS，使用 `certbot --nginx -d api.example.com` 自动签发与续期。
- 修改 `data/config.json` 后需重启 `tavily-dashboard` 才能生效。

## 常见问题

### 端口被占用

如果默认的 `8000` 端口已被占用，可改用 `--port` 指定其他端口，或先释放端口：

```bash
ss -lntp | grep 8000
```

### 权限不足

脚本需要写入 `/etc/systemd/system` 与 `/etc/nginx`，必须以 `sudo` 运行，否则报错：

```text
错误: 请使用 sudo 运行
```

### 未安装 Node.js / npm

v0.8.0 起 Dashboard 前端为 Vue 3 工程，必须安装 Node.js LTS 后才能构建 `web/dist`。脚本检测不到 Node.js/npm 时会直接中止并提示安装。

### npm ci 失败

可配置国内镜像后重试：

```bash
npm config set registry https://registry.npmmirror.com
```

### 前端构建未产出 web/dist

脚本会检查 `web/dist/index.html` 是否存在。若构建成功但文件缺失，请检查 npm 输出与项目目录结构。

### nginx -t 校验失败

脚本会写入配置但不会强制重载 Nginx。请手动检查 `/etc/nginx/conf.d/tavily.conf` 中的域名与端口，修正后执行：

```bash
sudo nginx -t && sudo systemctl reload nginx
```

## 相关文档

- [快速开始](快速开始/快速开始.md)
- [配置管理](配置管理/配置管理.md)
- [后端架构](架构设计/后端架构.md)
- [服务集成：MCP、搜索代理、Research 与通知](核心功能/服务集成.md)