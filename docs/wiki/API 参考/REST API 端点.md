# REST API 端点

<cite>来源：  
- [file://app/routes/keys.py](file://app/routes/keys.py)  
- [file://app/routes/logs.py](file://app/routes/logs.py)  
- [file://app/routes/usage.py](file://app/routes/usage.py)  
- [file://app/routes/research.py](file://app/routes/research.py)  
- [file://app/routes/services.py](file://app/routes/services.py)  
- [file://app/routes/update.py](file://app/routes/update.py)  
- [file://app/routes/admin.py](file://app/routes/admin.py)  
- [file://app/dashboard.py](file://app/dashboard.py)  
</cite>

本文按业务域列出面板提供的全部 `/api/*` 端点，说明方法、请求参数、返回含义与访问限制。适合需要直接调用面板 HTTP 接口做集成、对账或自动化操作的开发者。

## 目录

- [认证与访问控制](#认证与访问控制)
- [Key 池管理](#key-池管理)
- [请求日志与审计](#请求日志与审计)
- [用量统计](#用量统计)
- [Research 任务与文档](#research-任务与文档)
- [服务管理（MCP / 搜索代理）](#服务管理mcp--搜索代理)
- [更新管理](#更新管理)
- [设置与备份](#设置与备份)
- [通用行为与注意事项](#通用行为与注意事项)
- [相关页面](#相关页面)

---

## 认证与访问控制

所有 API 请求都会经过 `dashboard.py` 中的 `auth_middleware` 中间件。访问规则取决于是否配置了 `auth_token`：

| 场景 | 规则 |
|---|---|
| 已设置 `auth_token` | 所有 `/api/*` 请求必须携带有效令牌，通过 `X-Auth-Token` 请求头或 `token` 查询参数传递；校验失败返回 `401` |
| 未设置 `auth_token` | 不校验令牌，但会校验 `Host` 头，拒绝带点的外部域名（防 DNS rebinding）；本机回环、局域网 IP、本机主机名与已配置的对外域名不受影响，违规请求返回 `403` |

另外，`update.py` 中的下载/暂停/继续/取消/应用等变更类端点额外受 **本机回环限制**：未配置 `auth_token` 时，仅允许来自 `127.0.0.1`、`::1`、`localhost` 的请求，否则返回 `403`；已配置 `auth_token` 时按令牌鉴权。

下图展示了请求的完整处理流程：

```mermaid
flowchart TD
    A[HTTP 请求 /api/*] --> B{auth_middleware}
    B --> C{已配置 auth_token?}
    C -- 是 --> D{校验令牌}
    D -- 通过 --> E[放行到路由]
    D -- 失败 --> F[401 unauthorized]
    C -- 否 --> G{Host 白名单校验}
    G -- 通过 --> H[放行到路由]
    G -- 不通过 --> I[403 forbidden host]
    E --> J[更新类变更端点?]
    J -- 是 --> K{_local_only 校验}
    K -- 本机回环或已有 token --> L[执行端点逻辑]
    K -- 其他来源 --> M[403 local only]
    J -- 否 --> L
```

代码中的中间件注册方式如下：

```python
@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    # 设置了 auth_token 时，所有 /api/* 请求都需要携带有效令牌
    if token and request.url.path.startswith("/api/"):
        provided = request.headers.get("X-Auth-Token") or ""
        if not provided:
            provided = request.query_params.get("token") or ""
        if not secrets.compare_digest(provided, token):
            return JSONResponse(status_code=401, content={"ok": False, "error": "unauthorized"})
    # 未鉴权时拒绝外部域名 Host（DNS rebinding 防护）
    if not token:
        host = request.headers.get("host") or ""
        if host and not _host_allowed(host):
            return JSONResponse(status_code=403, content={"ok": False, "error": "forbidden host"})
    return await call_next(request)
```

> 下文各表格中的「权限」列默认指：未配置 `auth_token` 时的最低要求；若已配置 `auth_token`，**所有**端点都需额外通过令牌校验。

---

## Key 池管理

路由模块：[file://app/routes/keys.py](file://app/routes/keys.py)  
覆盖端点：`/api/stats`、`/api/keys/*`、`/api/health*`。  
共享状态（`pool`、`_api_cache`）在运行时从 `dashboard` 模块读取，端点函数本身不持有全局状态。

| 路径 | 方法 | 功能 | 关键参数与默认值 | 权限 |
|---|---|---|---|---|
| `/api/stats` | GET | 获取 Key 池统计：池概览、最近 50 条日志、聚合容量、异常列表 | 无 | 无 |
| `/api/keys/add` | POST | 批量添加 Key | Body：`{"keys": ["..."]}` | 无 |
| `/api/keys/remove` | POST | 按脱敏值删除 Key | Body：`{"masked": "tvly-...****"}` | 无 |
| `/api/keys/deactivate` | POST | 停用某个 Key | Body：`{"masked": "...", "reason": "manual"}`，`reason` 可选，默认 `"manual"` | 无 |
| `/api/keys/activate` | POST | 重新启用某个 Key | Body：`{"masked": "..."}` | 无 |
| `/api/keys/update` | POST | 更新 Key 的别名 / 分组 | Body：`{"masked": "...", "alias": "生产", "group_name": "prod"}`；`alias`/`group_name` 缺省或 `null` 表示不修改，空字符串表示清空 | 无 |
| `/api/health` | POST | 检查池内所有 Key 的健康状态 | 无 | 无 |
| `/api/health/one` | POST | 检查单个 Key 的健康状态（供面板逐个进度展示） | Body：`{"masked": "..."}`（可选，留空则返回空结果） | 无 |
| `/api/keys/anomalies` | GET | 结合本地调用记录与官方用量，识别异常 Key（泄露/耗尽/高错误率/静默/慢） | 无 | 无 |
| `/api/keys/usage-sync` | POST | 从 Tavily 官方 `/usage` 同步所有 active key 的真实用量 | 无 | 无 |
| `/api/keys/usage-sync/one` | POST | 更新单个 Key 的官方用量 | Body：`{"masked": "..."}` | 无 |

### 示例

添加 Key：

```bash
curl -X POST http://localhost:8000/api/keys/add \
  -H "Content-Type: application/json" \
  -d '{"keys": ["tvly-xxxx", "tvly-yyyy"]}'
```

同步单个 Key 用量：

```bash
curl -X POST http://localhost:8000/api/keys/usage-sync/one \
  -H "Content-Type: application/json" \
  -d '{"masked": "tvly-xxxx"}'
```

---

## 请求日志与审计

路由模块：[file://app/routes/logs.py](file://app/routes/logs.py)  
覆盖端点：`/api/logs`、`/api/logs/clear`、`/api/logs/export.csv`、`/api/audit/export.zip`。  
`/api/logs` 带短 TTL 缓存，缓存键与 `_api_cache.invalidate("logs:")` 前缀匹配，写操作后会自动失效。

| 路径 | 方法 | 功能 | 关键参数与默认值 | 权限 |
|---|---|---|---|---|
| `/api/logs` | GET | 筛选请求日志，分页返回 | 查询参数：`endpoint=""`、`key=""`、`status=""`、`days=0`、`source=""`、`project=""`、`limit=200`（1–1000）、`offset=0` | 无 |
| `/api/logs/clear` | POST | 按条件清理请求日志（空条件 = 清空全部） | Body：字段与 `/api/logs` 相同：`endpoint`/`key`/`status`/`source`/`project`/`days` | 无 |
| `/api/logs/export.csv` | GET | 按当前筛选导出全部匹配日志为 CSV（最多 100,000 条） | 查询参数：`endpoint`/`key`/`status`/`days`/`source`/`project`（同 `/api/logs`，无 `limit`/`offset`） | 无 |
| `/api/audit/export.zip` | GET | 导出审计包：全量请求日志 CSV + Key 池状态 + 汇总 JSON | 无 | 无 |

### 示例

分页查询最近 7 天成功请求：

```bash
curl "http://localhost:8000/api/logs?days=7&status=success&limit=50"
```

导出审计包：

```bash
curl -OJ "http://localhost:8000/api/audit/export.zip"
```

CSV 导出列：`time`、`key_masked`、`endpoint`、`success`、`credits`、`latency_ms`、`request_id`、`usage_source`、`source`、`project_id`、`error`。  
审计 zip 不含 `.tavily-secret.key` 与任何密钥明文，仅含脱敏后的 Key 信息。

---

## 用量统计

路由模块：[file://app/routes/usage.py](file://app/routes/usage.py)  
覆盖端点：`/api/usage/aggregate`、`/api/usage/trend`、`/api/projects`、`/api/projects/budgets`。

| 路径 | 方法 | 功能 | 关键参数与默认值 | 权限 |
|---|---|---|---|---|
| `/api/usage/aggregate` | GET | 全池聚合容量（各账号之和）：剩余总积分、已用总积分、可用 key 数 | 无 | 无 |
| `/api/usage/trend` | GET | 按天聚合用量趋势（本地时区），可按来源/项目筛选 | 查询参数：`days=7`（范围 1–90）、`source=""`、`project=""` | 无 |
| `/api/projects` | GET | 请求日志中出现过的项目 ID 列表（供下拉筛选） | 无 | 无 |
| `/api/projects/budgets` | GET | 项目预算配置与当前用量状态（各项目是否超限）；未配置预算的项目不返回 | 无 | 无 |
| `/api/projects/budgets` | POST | 覆盖保存项目预算配置 | Body：`{"budgets": {"demo": {"rpm": 10, "daily_credits": 500}}}`；传 `{}` 清除全部 | 无 |

### 示例

查询最近 30 天按项目筛选的趋势：

```bash
curl "http://localhost:8000/api/usage/trend?days=30&project=demo"
```

---

## Research 任务与文档

路由模块：[file://app/routes/research.py](file://app/routes/research.py)  
覆盖端点：`/api/research/tasks`、`/api/research/retry`、`/api/docs/tree`、`/api/docs`。

| 路径 | 方法 | 功能 | 关键参数与默认值 | 权限 |
|---|---|---|---|---|
| `/api/research/tasks` | GET | Research 任务看板：最近提交的异步任务及状态（带 TTL 缓存） | 查询参数：`limit=50`（1–200） | 无 |
| `/api/research/retry` | POST | 用原任务参数重试失败的 Research 任务，返回新提交的 `request_id` | Body：`{"request_id": "..."}`；`request_id` 为空时返回业务错误 | 无 |
| `/api/docs/tree` | GET | wiki 文档目录树：分类 → 文档列表 | 无 | 无 |
| `/api/docs` | GET | 读取指定 wiki 文档（markdown 原文 + 标题） | 查询参数：`path=""`；路径限制在 `docs/wiki` 内；不存在时返回 `404` | 无 |

### 示例

重试失败任务：

```bash
curl -X POST http://localhost:8000/api/research/retry \
  -H "Content-Type: application/json" \
  -d '{"request_id": "task_xxx"}'
```

---

## 服务管理（MCP / 搜索代理）

路由模块：[file://app/routes/services.py](file://app/routes/services.py)  
覆盖端点：`/api/mcp/*`、`/api/proxy/*`、`/api/activate`。  
状态接口 `/api/mcp/status` 与 `/api/proxy/status` 只返回**脱敏后**的令牌（仅首尾 4 位），完整令牌仅由 `/api/settings` 提供。

| 路径 | 方法 | 功能 | 关键参数与默认值 | 权限 |
|---|---|---|---|---|
| `/api/mcp/status` | GET | MCP 服务运行状态 + 脱敏访问令牌（短 TTL 缓存） | 无 | 无 |
| `/api/mcp/start` | POST | 启动 MCP 服务 | 无 | 无 |
| `/api/mcp/stop` | POST | 停止 MCP 服务 | 无 | 无 |
| `/api/mcp/token/generate` | POST | 生成随机 MCP 访问令牌并保存 | 无 | 无 |
| `/api/proxy/status` | GET | 搜索代理运行状态 + 可用地址 + 脱敏代理密钥（短 TTL 缓存） | 无 | 无 |
| `/api/proxy/start` | POST | 启动搜索代理 | 无 | 无 |
| `/api/proxy/stop` | POST | 停止搜索代理 | 无 | 无 |
| `/api/proxy/token/generate` | POST | 生成随机代理密钥并保存 | 无 | 无 |
| `/api/activate` | POST | 打包版单实例激活：窗口恢复并前置；**仅供新实例检测使用，正常前端不调用** | 无 | 无 |

### 示例

启动 MCP 服务：

```bash
curl -X POST http://localhost:8000/api/mcp/start
```

---

## 更新管理

路由模块：[file://app/routes/update.py](file://app/routes/update.py)  
覆盖端点：`/api/update/*`。

> 变更类端点（`download`/`pause`/`resume`/`cancel`/`apply`）在未配置 `auth_token` 时**仅允许本机回环来源**，否则返回 `403 local only`。

| 路径 | 方法 | 功能 | 关键参数与默认值 | 权限 |
|---|---|---|---|---|
| `/api/update/check` | GET | 检查 GitHub 最新 release 并返回对比结果 | 查询参数：`force=0`（0 或 1；`1` 强制刷新网络，其他值返回 `422`） | 无 |
| `/api/update/download` | POST | 后台下载最新 release 打包产物（zip），进度经 `/api/update/status` 轮询 | 无 | 仅本机（未设 auth_token） |
| `/api/update/status` | GET | 下载进度：`idle/starting/downloading/paused/done/error/cancelled` + 已接收/总字节数 | 无 | 无 |
| `/api/update/pause` | POST | 暂停下载（保持连接，可继续） | 无 | 仅本机（未设 auth_token） |
| `/api/update/resume` | POST | 继续已暂停的下载 | 无 | 仅本机（未设 auth_token） |
| `/api/update/cancel` | POST | 取消下载并清理临时文件 | 无 | 仅本机（未设 auth_token） |
| `/api/update/apply` | POST | 应用已下载更新：结束本进程 → 部署新版并启动 | 无 | 仅本机（未设 auth_token） |
| `/api/update/announcement` | GET | 读取本次更新公告（一次性，读取后清除） | 无 | 无 |
| `/api/update/notice-pending` | GET | 读取系统通知点击后的待展示公告标记（一次性，读取后清除） | 无 | 无 |

### 示例

强制检查更新：

```bash
curl "http://localhost:8000/api/update/check?force=1"
```

---

## 设置与备份

路由模块：[file://app/routes/admin.py](file://app/routes/admin.py)  
覆盖端点：`/api/settings`、`/api/autostart`、`/api/backup`、`/api/restore`。  
`POST /api/settings` 保存后清空全部 API 缓存，因为配置可能影响服务地址、端口或令牌。

| 路径 | 方法 | 功能 | 关键参数与默认值 | 权限 |
|---|---|---|---|---|
| `/api/settings` | GET | 获取部署设置，并附加 `public_url`、`mcp_url`，`autostart` 以注册表实际状态为准 | 无 | 无 |
| `/api/settings` | POST | 更新设置（`validate_patch` 校验）；若含 `autostart` 会同步写入注册表；完成后清空 API 缓存 | Body：允许字段的子集（如 `auth_token`、`mcp_token`、`proxy_token`、`autostart`、`theme_mode` 等）；非法字段返回 `400` | 无 |
| `/api/autostart` | GET | 查询开机自启状态与命令行 | 无 | 无 |
| `/api/autostart` | POST | 设置开机自启 | Body：`{"enabled": true}`（布尔值，缺省为 `false`） | 无 |
| `/api/backup` | POST | 打包 `data/` 关键文件为 zip 下载 | 无 | 无 |
| `/api/restore` | POST | 从上传的备份 zip 恢复 `data/`；自动停止 MCP/代理子进程并释放 DB 连接 | Body：原始 zip 字节（`application/octet-stream`）；空请求返回 `400` | 无 |

### 示例

读取当前设置：

```bash
curl http://localhost:8000/api/settings
```

开启开机自启：

```bash
curl -X POST http://localhost:8000/api/autostart \
  -H "Content-Type: application/json" \
  -d '{"enabled": true}'
```

触发备份并下载：

```bash
curl -OJ -X POST http://localhost:8000/api/backup
```

---

## 通用行为与注意事项

- **缓存与失效**：`/api/logs`、`/api/mcp/status`、`/api/proxy/status`、`/api/research/tasks` 等读接口带短 TTL 缓存（默认 1 秒或由配置控制）。写操作（如增删 Key、清理日志、启停服务、保存设置）会显式失效相关缓存前缀。
- **分页与上限**：`/api/logs` 的 `limit` 上限为 1000；`/api/usage/trend` 的 `days` 上限为 90；`/api/research/tasks` 的 `limit` 上限为 200。这些限制由端点内部 `max/min` 钳制。
- **审计导出安全性**：`/api/audit/export.zip` 与 `/api/logs/export.csv` 均**不含任何密钥明文**，Key 字段一律以 `masked` 形式输出。
- **设置保存后的全局缓存清理**：`POST /api/settings` 调用 `_api_cache.clear()`，所有运行中的高频轮询应立即感知新配置。
- **打包版单实例**：`/api/activate` 仅在多实例启动时由新实例调用，普通前端页面不应调用该端点。
- 未配置 `auth_token` 时，`/api/update/*` 的变更类端点只有本机回环来源可调用，防止局域网设备误触发下载或进程终止。

---

## 相关页面

- [后端架构](file://架构设计/后端架构.md) —— 了解路由拆分、缓存与子进程管理的整体设计。