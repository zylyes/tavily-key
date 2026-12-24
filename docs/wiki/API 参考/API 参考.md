# API 参考

<cite>来源：<a href="file://app/dashboard.py">app/dashboard.py</a> · <a href="file://app/routes/__init__.py">app/routes/__init__.py</a> · <a href="file://app/settings.py">app/settings.py</a> · <a href="file://README.md">README.md</a></cite>

## 目录

- [概述](#概述)
- [基础信息](#基础信息)
  - [Base URL](#base-url)
  - [数据格式](#数据格式)
- [鉴权](#鉴权)
  - [X-Auth-Token 请求头（唯一鉴权方式）](#x-auth-token-请求头唯一鉴权方式)
  - [Host 白名单校验（未启用令牌且 local 模式时）](#host-白名单校验未启用令牌且-local-模式时)
- [响应格式](#响应格式)
  - [成功响应](#成功响应)
  - [错误响应](#错误响应)
- [端点总览](#端点总览)
- [MCP 服务接入](#mcp-服务接入)
  - [stdio 传输](#stdio-传输)
  - [网络传输](#网络传输)
- [错误码映射](#错误码映射)
- [相关源代码](#相关源代码)

## 概述

Tavily Key Pool Dashboard 对外提供两类接口：

1. **REST API**——基于 FastAPI 构建的管理接口，覆盖 Key 池管理、用量同步、服务控制、日志检索等业务域，统一挂载在 `/api/*` 路径下。
2. **MCP 服务**——Model Context Protocol 工具服务，支持 stdio 与网络两种传输方式。

本页面向集成方和客户端开发者，介绍调用 API 前的必要基础：Base URL、鉴权方式、响应格式、端点组织与错误码约定。具体端点签名与 MCP 工具清单分别见《REST API 端点》与《MCP 工具参考》页面。

下图为一次 `/api/*` 请求的完整处理流程（`query string ?token=` 已不再认证；`server` 模式空 `auth_token` 或损坏配置 fail-closed 返回 `503`）：

```mermaid
flowchart TD
    A[客户端] -->|HTTP 请求| B[FastAPI 应用]
    B --> C{config 损坏?}
    C -->|是| Z[503 service unavailable]
    C -->|否| D{已配置 auth_token?}
    D -->|是| E{X-Auth-Token 匹配?}
    E -->|否| F[401 unauthorized]
    E -->|是| G[路由分发]
    D -->|否| H{mode == server?}
    H -->|是| Z
    H -->|否| I{Host 白名单校验}
    I -->|拒绝| J[403 forbidden host]
    I -->|通过| G
    G --> K[TTL 缓存]
    G --> L[KeyPool / mcp_manager / proxy_manager]
    K --> M[JSON 响应]
    L --> M
```

## 基础信息

### Base URL

Base URL 由部署形态决定（部署模式在 `config.json` 中配置，读取逻辑见 <a href="file://app/settings.py">app/settings.py</a>）：

| 部署形态 | 默认 Base URL | 说明 |
|---------|--------------|------|
| `local` | `http://127.0.0.1:8000/` | Windows 本地，WebView2 套壳或浏览器访问 |
| `server` | `https://your-domain.example.com/` | Linux 服务器，绑定域名对外提供服务 |

端口由 `port` 配置控制，默认 `8000`。

### 数据格式

请求与响应均使用 JSON（`Content-Type: application/json`）。所有 `/api/*` 端点统一返回包裹结构，承载成功与错误信息。

## 鉴权

面板通过 `config.json` 中的 `auth_token` 字段控制访问鉴权。该字段在 <a href="file://app/dashboard.py">app/dashboard.py</a> 的 HTTP 中间件中校验：

- **已设置 `auth_token`**：所有 `/api/*` 请求必须携带 `X-Auth-Token` 请求头且值匹配，否则返回 `401 {"ok": false, "error": "unauthorized"}`；`query string ?token=` 已不再认证。
- **未设置 `auth_token`**：`server` 模式必须配置非空 `auth_token`，否则所有 `/api/*` 返回 `503 {"ok": false, "error": "service unavailable: auth not configured"}`；`local` 模式不校验令牌，但启用 Host 白名单校验（见下文）。
- **损坏配置**：`config.json` 解析失败或非法时 fail-closed，所有 `/api/*` 返回 `503 {"ok": false, "error": "service unavailable"}`，不会回退为空鉴权。

```json
{
  "auth_token": "your-auth-token"
}
```

### X-Auth-Token 请求头（唯一鉴权方式）

仅支持通过请求头携带令牌（`query string ?token=` 已移除，不再认证）：

```bash
curl -H "X-Auth-Token: your-auth-token" \
     http://127.0.0.1:8000/api/keys
```

令牌校验使用 `secrets.compare_digest` 做常量时间比较，避免时序侧信道攻击。核心实现节选（已移除 `query_params.get("token")` 旁路）：

```python
@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    token = (get_settings().get("auth_token") or "").strip()
    if token and request.url.path.startswith("/api/"):
        provided = request.headers.get("X-Auth-Token") or ""
        if not secrets.compare_digest(provided, token):
            return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})
```

### Host 白名单校验（未启用令牌且 local 模式时）

`local` 模式且未启用令牌时，中间件叠加一层 Host 校验，用于防御 DNS rebinding 攻击：拒绝带点的外部域名 Host，仅放行本地回环（`localhost`、`127.0.0.1`、`::1`）、本机局域网 IP、裸主机名、`.local` / `.localhost` 后缀以及配置的对外域名。`server` 模式未配置 `auth_token` 或配置损坏时不进入此分支，直接返回 `503` fail-closed：

```bash
# 以下请求会返回 403 {"ok": false, "error": "forbidden host"}
curl -H "Host: evil.example.com" http://127.0.0.1:8000/api/keys
```

## 响应格式

### 成功响应

业务数据统一放在 `data` 字段中：

```json
{
  "ok": true,
  "data": {
    "total": 12,
    "active": 8,
    "exhausted": 4
  }
}
```

### 错误响应

错误时 `ok` 为 `false`，`error` 字段给出机器可读的错误标识：

```json
{
  "ok": false,
  "error": "unauthorized"
}
```

HTTP 状态码与 `error` 标识的对应关系见[错误码映射](#错误码映射)。

## 端点总览

REST API 按业务域拆分到 `app/routes/` 包（路由注册见 <a href="file://app/routes/__init__.py">app/routes/__init__.py</a>；完整端点签名详见《REST API 端点》页面）：

```mermaid
flowchart LR
    subgraph API["/api/*"]
        K[keys] --> KP[Key 池管理]
        U[usage] --> US[用量同步与月度恢复]
        R[research] --> RS[Research 任务]
        L[logs] --> LG[日志检索]
        S[services] --> SV[MCP / 代理控制]
        A[admin] --> AD[配置热更新 / 实例激活]
        UP[update] --> UC[更新检查与公告]
    end
```

| 业务域 | 路由模块 | 典型端点 | 说明 |
|--------|---------|---------|------|
| Key 池 | `routes/keys.py` | `/api/keys`（GET/POST/DELETE） | 查看、添加、移除 API Key |
| 用量 | `routes/usage.py` | `/api/usage`（GET）、`/api/usage-sync`（POST） | 查询用量、同步官方配额、月度额度自动恢复 |
| Research | `routes/research.py` | `/api/research`（POST） | 提交研究任务 |
| 日志 | `routes/logs.py` | `/api/logs`（GET） | 服务日志检索 |
| 服务控制 | `routes/services.py` | `/api/mcp`、`/api/proxy`（GET/POST） | MCP 服务与搜索代理启停、状态查询 |
| 管理 | `routes/admin.py` | `/api/settings`（GET/POST）、`/api/activate`（POST） | 配置热更新、打包版单实例激活 |
| 更新 | `routes/update.py` | `/api/update/check`（GET/POST） | 检查更新、消费更新公告 |
| 健康检查 | app 内定义 | `/api/health`（GET/POST） | 服务健康状态 |

**_缓存注意_**：只读端点启用短 TTL 缓存（默认 1.0s，TTL 配置见 <a href="file://app/settings.py">app/settings.py</a> 的 `cache_ttls`），以吸收前端高频轮询；写操作端点（`keys` / `health` / `usage-sync` / `mcp` / `proxy` / `settings`）会显式失效缓存，保证读取一致性。

## MCP 服务接入

MCP 服务由 `mcp_manager` 管理，提供两种接入方式，由配置文件决定（服务生命周期管理见 <a href="file://app/dashboard.py">app/dashboard.py</a>）。

### stdio 传输

本地客户端（如 Claude Desktop、自定义脚本）以子进程方式拉起 MCP 服务，通过标准输入/输出交换 JSON-RPC 消息：

```json
{
  "mcpServers": {
    "tavily": {
      "command": "tavily-mcp",
      "args": []
    }
  }
}
```

配置了 `mcp_auto_start` 时，面板启动会在后台自动拉起该子进程。

### 网络传输

网络模式下 MCP 服务监听网络端口，客户端通过 HTTP/SSE 访问：

```bash
curl -N http://127.0.0.1:8000/mcp \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc": "2.0", "method": "tools/list", "id": 1}'
```

> **注意**：鉴权中间件仅覆盖 `/api/*` 路径；网络模式的 MCP 端点如需访问控制，建议在部署层（如反向代理）配置。

> MCP 工具完整清单与参数说明详见《MCP 工具参考》页面。

## 错误码映射

| 状态码 | 错误标识 | 含义 | 处理建议 |
|-------|---------|------|---------|
| 400 | `bad_request` | 请求参数缺失或格式非法 | 检查请求体与参数类型 |
| 401 | `unauthorized` | `X-Auth-Token` 缺失或错误 | 核对 `auth_token` 配置与请求头 |
| 403 | `forbidden host` | Host 不在白名单（DNS rebinding 防护） | 使用本地回环地址或配置的域名访问 |
| 404 | `not_found` | 端点路径不存在 | 检查请求路径 |
| 429 | `rate_limited` | 请求过于频繁（上游限流） | 降低调用频率，等待后重试 |
| 432 | `invalid_api_key` | 上游 Tavily API Key 无效 | 检查 Key 池中对应 Key 的状态 |
| 503 | `service_unavailable` / `service unavailable: auth not configured` | 上游服务不可用或子进程未运行；或 `server` 模式未配置 `auth_token` / 配置损坏 fail-closed | 检查 MCP / 代理子进程状态并重启；`server` 模式请配置非空 `auth_token` 并修复 `config.json` |

其中 `401`、`403`、`503`（鉴权 fail-closed）由面板的鉴权中间件直接产生；`432`、`429`、`503`（上游）等 Tavily API 错误码会经 MCP / 代理服务按标准 HTTP 语义透传给调用方。

## 相关源代码

- <a href="file://app/dashboard.py">app/dashboard.py</a> —— FastAPI 应用入口：鉴权中间件、生命周期管理、后台任务、路由注册
- <a href="file://app/routes/__init__.py">app/routes/__init__.py</a> —— REST API 路由按业务域拆分与注册
- <a href="file://app/settings.py">app/settings.py</a> —— 配置读取：端口、令牌、部署形态、缓存 TTL
- <a href="file://README.md">README.md</a> —— 项目总览与快速开始