# MCP 工具参考

<cite>来源：本文档基于 [app/mcp_server.py](file://app/mcp_server.py)（MCP Server 与工具实现）、[app/mcp_manager.py](file://app/mcp_manager.py)（服务进程管理）与 [tests/test_mcp_server.py](file://tests/test_mcp_server.py)（自动化测试）编写。</cite>

> 本页面向 AI 客户端开发者，介绍 MCP Server 暴露的全部工具：`tavily_search`、`tavily_extract`、`tavily_crawl`、`tavily_map`、`tavily_research` 与 `tavily_research_status`，涵盖参数、输出结构、连接方式与错误处理。

## 目录

- [概述](#概述)
- [连接与调用方式](#连接与调用方式)
- [工具总览](#工具总览)
- [tavily_search](#tavily_search)
- [tavily_extract](#tavily_extract)
- [tavily_crawl](#tavily_crawl)
- [tavily_map](#tavily_map)
- [tavily_research](#tavily_research)
- [tavily_research_status](#tavily_research_status)
- [通用行为与错误处理](#通用行为与错误处理)
- [相关文档](#相关文档)

## 概述

MCP Server 的进程名为 **Tavily Web Search**，注册时附带服务说明：_"Use this server to search the web, extract content from URLs, crawl websites, map site structures, and conduct AI-powered research."_ 服务基于 FastMCP 构建，向 MCP 客户端暴露 6 个工具，覆盖 Tavily 的搜索、提取、爬取、站点映射与 AI 深度研究能力。

**设计要点：**

- 所有工具均为异步函数；耗时的 Tavily API 调用通过 `anyio.to_thread.run_sync` 在线程池中执行，避免阻塞 MCP 事件循环（MCP 调用自身 180 秒超时）。
- API Key 由 KeyPool 统一管理，支持 `round-robin` / `least-used` 负载均衡策略，按端点划分独立限流桶；research 创建任务使用独立的 20 RPM 桶（详见 [核心功能概览](../核心功能/核心功能.md)）。
- 失败自动重试：额度耗尽（quota）/ 认证失效（auth）自动切换 key；429 依据 `retry-after` 决定同 key 等待或切换 key。
- Research 任务按 key 隔离：提交与状态查询必须使用同一 key，提交参数持久化到 `data/research_keys.json`，服务重启后仍可查询、可在面板重试失败任务。
- 支持通过配置项 `mcp_default_parameters` 为任意工具注入默认参数，热刷新即时生效。
- 工具注册、重试与 key 策略逻辑见 [app/mcp_server.py](file://app/mcp_server.py)，服务进程生命周期管理见 [app/mcp_manager.py](file://app/mcp_manager.py)。

## 连接与调用方式

### stdio（本地进程，默认）

FastMCP SDK 默认使用 stdio 传输；本软件默认 `mcp_transport` 为 `streamable-http`（网络模式），stdio 需在配置中显式指定。AI 客户端将服务配置为本地命令，由客户端拉起进程：

```json
{
  "mcpServers": {
    "tavily": {
      "command": "python",
      "args": ["app/mcp_server.py"]
    }
  }
}
```

API Key 由 KeyPool 统一管理，通过 CLI 或管理面板添加，无需在客户端配置中存放 key。需要由程序统一管理 MCP 进程的部署中，进程的启动与停止由 [app/mcp_manager.py](file://app/mcp_manager.py) 负责。

### 网络模式（streamable HTTP）

FastMCP 同时支持 streamable HTTP 传输。以网络模式部署时，客户端通过 URL 连接，协议仍为 JSON-RPC：

```json
{
  "mcpServers": {
    "tavily": {
      "url": "http://127.0.0.1:8000/mcp"
    }
  }
}
```

无论 stdio 还是网络模式，工具名、参数与返回结构完全一致。

### 使用 MCP 客户端调用（Python 示例）

```python
import asyncio
import json

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main() -> None:
    params = StdioServerParameters(command="python", args=["app/mcp_server.py"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            # 列出全部工具：tavily_search、tavily_extract、...
            tools = await session.list_tools()
            print([t.name for t in tools])

            # 调用工具：参数为 dict，返回结果为 JSON 字符串
            result = await session.call_tool(
                "tavily_search",
                {"query": "MCP protocol", "max_results": 3},
            )
            data = json.loads(result.content[0].text)
            print(data["results"])


asyncio.run(main())
```

## 工具总览

| 工具 | 能力 | 典型场景 |
|------|------|----------|
| [tavily_search](#tavily_search) | 网络搜索，返回 LLM 优化后的结果 | 信息检索、事实核查、带答案 / 原始内容的搜索 |
| [tavily_extract](#tavily_extract) | 从 URL 列表提取清洗后的正文 | 读取文章 / 文档、处理 JS 渲染页面 |
| [tavily_crawl](#tavily_crawl) | 从起始 URL 递归爬取多个页面 | 整站内容采集、文档站镜像 |
| [tavily_map](#tavily_map) | 快速发现站点内的 URL 列表 | 先摸清站点结构，再决定提取哪些页面 |
| [tavily_research](#tavily_research) | AI 深度研究，生成带引用的综合报告 | 综述撰写、多源信息整理、结构化输出 |
| [tavily_research_status](#tavily_research_status) | 查询异步 research 任务的状态与结果 | 配合 `wait=false` 的长任务轮询、任务看板 |

各工具与基础架构的关系：

```mermaid
flowchart LR
    C[AI 客户端] -->|JSON-RPC| M[Tavily MCP Server]
    M --> S[tavily_search]
    M --> E[tavily_extract]
    M --> X[tavily_crawl]
    M --> P[tavily_map]
    M --> R[tavily_research]
    M --> RS[tavily_research_status]
    S --> K[KeyPool<br/>round-robin / least-used]
    E --> K
    X --> K
    P --> K
    R --> K
    RS -.->|优先使用提交时的同一 key| K
    K --> T[Tavily API]
```

## tavily_search

网络搜索工具。返回结果包含标题、URL、内容片段、相关度分数等，可选 LLM 生成的答案（`include_answer`）与清洗后的原始内容（`include_raw_content`）。

### 参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `query` | string | 必填 | 搜索查询语句 |
| `search_depth` | string | `"basic"` | `basic`（1 积分）、`advanced`（2 积分）、`fast`（低延迟）、`ultra-fast`（更低延迟） |
| `topic` | string | `"general"` | `general`、`news`、`finance` |
| `time_range` | string | `""` | `day` / `week` / `month` / `year` 或 `d` / `w` / `m` / `y` |
| `start_date` | string | `""` | `YYYY-MM-DD`，仅返回该日期之后的结果 |
| `end_date` | string | `""` | `YYYY-MM-DD`，仅返回该日期之前的结果 |
| `max_results` | int | `5` | 结果数量，0–20 |
| `chunks_per_source` | int | `3` | 每个来源的最大内容块数（1–3），仅 basic / advanced / fast 深度生效 |
| `include_images` | bool | `false` | 结果中包含图片 |
| `include_image_descriptions` | bool | `false` | 同时返回图片描述 |
| `include_answer` | bool / string | `false` | 包含 LLM 生成答案：`true` / `basic` 快速版，`advanced` 详细版 |
| `include_raw_content` | bool / string | `false` | 包含清洗后内容：`true` / `markdown` 输出 Markdown，`text` 输出纯文本 |
| `include_domains` | string[] | `null` | 限定搜索范围（最多 300 个域名） |
| `exclude_domains` | string[] | `null` | 排除的域名（最多 150 个） |
| `country` | string | `""` | 两位 ISO 3166-1 国家代码，仅在 `topic=general` 时有效 |
| `exact_match` | bool | `false` | 仅返回包含精确短语的结果 |
| `include_favicon` | bool | `false` | 包含网站图标 URL |
| `auto_parameters` | bool | `false` | 由 Tavily 根据查询意图自动调优参数 |
| `safe_search` | bool | `false` | 安全搜索，过滤成人内容 |
| `include_usage` | bool | `true` | 响应中包含积分消耗（默认开启，便于用量追踪） |

### 调用示例

```python
result = await session.call_tool("tavily_search", {
    "query": "MCP 与 A2A 协议对比",
    "search_depth": "advanced",
    "max_results": 5,
    "include_answer": "basic",
    "include_raw_content": "markdown",
    "topic": "general",
    "time_range": "month",
})
```

### 输出结构

典型响应（字段随参数变化）：

```json
{
  "query": "MCP 与 A2A 协议对比",
  "results": [
    {
      "title": "…",
      "url": "https://…",
      "content": "…",
      "score": 0.98,
      "raw_content": "…（include_raw_content 时返回）",
      "published_date": "2025-01-01"
    }
  ],
  "answer": "…（include_answer 时返回）",
  "images": [],
  "response_time": 1.23,
  "usage": { "credits": 1 },
  "request_id": "0f8a…"
}
```

### 行为说明

- **日期与 time_range 互斥**：同时指定 `start_date` / `end_date` 与 `time_range` 时，服务端忽略 `time_range`（与官方 tavily-mcp 行为一致）。
- **字符串归一化**：`include_answer`、`include_raw_content` 接受 `"true"` / `"false"` 字符串，以及 `'Basic'` / `'Advanced'` / `'Markdown'` / `'Text'` 等大小写变体，服务端自动归一化，避免类型 / 大小写问题触发 400。
- **country 前置校验**：非法国家代码直接返回中文错误提示，不会发请求到 API。
- `include_domains` 与 `exclude_domains` 可同时使用，分别限制与排除域名。

## tavily_extract

从 URL 列表提取内容，支持 JavaScript 渲染的页面，适合抓取文章正文与文档内容。

### 参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `urls` | string[] | 必填 | 要提取的 URL 列表（最多 20 个） |
| `extract_depth` | string | `"basic"` | `basic`（每 5 个 URL 1 积分）、`advanced`（每 5 个 URL 2 积分） |
| `format` | string | `"markdown"` | `markdown` 或 `text` |
| `include_images` | bool | `false` | 包含提取的图片 |
| `include_favicon` | bool | `false` | 包含网站图标 URL |
| `include_usage` | bool | `true` | 包含积分消耗 |
| `query` | string | `""` | 用户意图，用于对内容块按相关性重排 |
| `chunks_per_source` | int | `3` | 每个来源最大块数（1–5），需配合 `query` |
| `timeout` | float | `30.0` | 每个 URL 最大等待秒数（1–60） |

### 调用示例

```python
result = await session.call_tool("tavily_extract", {
    "urls": [
        "https://example.com/articles/1",
        "https://example.com/articles/2",
    ],
    "extract_depth": "advanced",
    "format": "markdown",
    "query": "MCP 工具调用细节",
    "chunks_per_source": 3,
})
```

### 输出结构

```json
{
  "results": [
    {
      "url": "https://example.com/articles/1",
      "raw_content": "# 标题\n\n正文……",
      "images": []
    }
  ],
  "response_time": 2.1,
  "usage": { "credits": 1 },
  "request_id": "…"
}
```

### 行为说明

- `urls` 最多 20 个。
- `timeout` 未显式传入时统一使用 30 秒（对齐官方 API 默认值）。页面较慢被截断时可显式调大（上限 60 秒），同时注意保持低于 MCP 客户端自身的请求超时。
- `query` 用于内容块重排，必须与 `chunks_per_source`（1–5）配合使用；不传 `query` 时 `chunks_per_source` 不生效。

## tavily_crawl

从起始 URL 开始沿链接递归爬取，提取多个页面的内容，适合整站采集。

### 参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `url` | string | 必填 | 爬取起始 URL |
| `max_depth` | int | `2` | 跟随链接的层数 |
| `max_breadth` | int | `20` | 每层每个页面最多跟随的链接数 |
| `limit` | int | `10` | 最大爬取页数 |
| `instructions` | string | `""` | 自然语言指令做语义聚焦；提供后成本变为每 10 页 2 积分（默认 1 积分） |
| `chunks_per_source` | int | `3` | 每个来源最大块数（1–5），需配合 `instructions` |
| `include_images` | bool | `false` | 包含提取的图片 |
| `include_favicon` | bool | `false` | 包含网站图标 URL |
| `include_usage` | bool | `true` | 包含积分消耗 |
| `select_paths` | string[] | `null` | 路径包含的正则模式 |
| `select_domains` | string[] | `null` | 限制特定域名 / 子域的正则模式 |
| `exclude_paths` | string[] | `null` | 路径排除的正则模式 |
| `exclude_domains` | string[] | `null` | 域名排除的正则模式 |
| `allow_external` | bool | `true` | 最终结果是否包含外部链接 |
| `extract_depth` | string | `"basic"` | `basic` 或 `advanced`（可提取表格与嵌入内容，成功率更高） |
| `format` | string | `"markdown"` | `markdown` 或 `text` |
| `timeout` | float | `60.0` | 爬取最大秒数（10–60），需低于 MCP 客户端请求超时 |

### 调用示例

```python
result = await session.call_tool("tavily_crawl", {
    "url": "https://example.com/docs",
    "max_depth": 2,
    "max_breadth": 20,
    "limit": 20,
    "instructions": "只保留 API 参考相关页面",
    "select_paths": ["^/docs/api/"],
    "exclude_domains": ["cdn.example.com"],
    "extract_depth": "advanced",
})
```

### 输出结构

```json
{
  "results": [
    {
      "url": "https://example.com/docs/api/…",
      "raw_content": "…"
    }
  ],
  "usage": { "credits": 2 },
  "request_id": "…"
}
```

### 行为说明

- `instructions` 提供语义聚焦后，成本由 1 积分 / 10 页变为 2 积分 / 10 页，且 `chunks_per_source`（1–5）生效。
- `select_paths` / `select_domains` / `exclude_paths` / `exclude_domains` 均为正则表达式（Python 风格）。
- `allow_external=false` 时最终结果不包含外部链接。
- `timeout` 建议明显低于 MCP 客户端请求超时（例如客户端 120 秒，可设 60 秒）。

## tavily_map

快速发现站点内的 URL 列表，不提取正文。比 crawl 快得多，适合先摸清站点结构，再针对性地执行 extract / crawl。

### 参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `url` | string | 必填 | 起始 URL |
| `max_depth` | int | `2` | 探索的链接层数 |
| `max_breadth` | int | `20` | 每层每个页面最多跟随的链接数 |
| `limit` | int | `100` | 最大发现 URL 数 |
| `instructions` | string | `""` | 自然语言指令过滤页面；提供后成本变为每 10 页 2 积分（默认 1 积分） |
| `select_paths` | string[] | `null` | 路径包含的正则模式 |
| `select_domains` | string[] | `null` | 限制特定域名 / 子域的正则模式 |
| `exclude_paths` | string[] | `null` | 路径排除的正则模式 |
| `exclude_domains` | string[] | `null` | 域名排除的正则模式 |
| `allow_external` | bool | `true` | 最终结果是否包含外部链接 |
| `include_usage` | bool | `true` | 包含积分消耗 |
| `timeout` | float | `60.0` | 最大秒数（10–60），需低于 MCP 客户端请求超时 |

### 调用示例

```python
result = await session.call_tool("tavily_map", {
    "url": "https://example.com",
    "max_depth": 1,
    "max_breadth": 20,
    "limit": 50,
})
```

### 输出结构

```json
{
  "urls": [
    "https://example.com/",
    "https://example.com/docs/",
    "https://example.com/blog/"
  ],
  "usage": { "credits": 1 },
  "request_id": "…"
}
```

### 行为说明

- 与 crawl 的区别：map 只返回 URL 列表，不提取内容；`limit` 默认 100（crawl 默认 10）。
- `instructions` 提供语义过滤；提供后成本为 2 积分 / 10 页（默认 1 积分）。
- 过滤参数与 crawl 一致，均为正则模式。

## tavily_research

AI 深度研究工具：基于多来源生成带引用的综合报告，通常耗时 30–120 秒。

### 两种调用模式

- **`wait=true`（默认）**：服务端提交任务并轮询直至终态，直接返回完整报告。内部优先走 SDK 原生流式（官方 API 已强制流式）；若流式提交失败（连接 / 认证等），自动回退为「提交 + 轮询」；若流已开始但中断，返回部分结果，不会重新提交（避免重复任务与双倍积分消耗）。
- **`wait=false`**：提交后立即返回 `request_id`，配合 [tavily_research_status](#tavily_research_status) 轮询，避免长时间阻塞当前调用——适合长内容研究、Agent 并发执行多个研究的场景。

```mermaid
sequenceDiagram
    autonumber
    participant C as MCP 客户端
    participant S as MCP Server
    participant K as KeyPool
    participant T as Tavily API

    C->>S: tavily_research(wait=false, input="...")
    S->>K: 取 key（research 独立 20 RPM 桶）
    K-->>S: masked key
    S->>T: POST /research
    T-->>S: request_id
    S-->>C: {"request_id", "status": "submitted"}
    C->>S: tavily_research_status(request_id)
    S->>T: GET /research/{id}（固定提交时的同一 key）
    T-->>S: 状态 / 结果
    S-->>C: 状态与结果
    Note over C, T: wait=true 时，服务端收到 request_id 后内部轮询至终态，<br/>最终直接返回完整报告，无需客户端再查状态
```

### 参数

| 参数 | 类型 | 默认值 | 说明 |
|------|------|--------|------|
| `input` | string | 必填 | 研究问题或主题 |
| `model` | string | `"auto"` | `auto` / `mini` / `pro`；`pro` 分析更全面 |
| `citation_format` | string | `"numbered"` | `numbered`、`mla`、`apa`、`chicago` |
| `include_domains` | string[] | `null` | 来源域名偏好（软约束，最多 20 个） |
| `exclude_domains` | string[] | `null` | 排除域名黑名单（硬约束，最多 20 个） |
| `wait` | bool | `true` | `true` 轮询至完成；`false` 立即返回 `request_id` |
| `timeout` | float | 模型默认 | `mini` / `auto` 300 秒，`pro` 900 秒；低于模型默认值时自动提升（见下文） |
| `poll_interval` | float | `2.0` | 状态轮询间隔（秒） |
| `output_length` | string | `"standard"` | `short`、`standard`、`long` |
| `output_schema` | object | `null` | JSON Schema（dict），请求结构化输出 |
| `max_sources` | int | `null` | 使用的来源数（3–10） |
| `max_subsources` | int | `null` | 每个来源的子来源数（1–8） |

以 JSON Schema 形式描述输入（供客户端工具发现 / 参数补全参考）：

```json
{
  "name": "tavily_research",
  "inputSchema": {
    "type": "object",
    "properties": {
      "input": { "type": "string" },
      "model": { "enum": ["auto", "mini", "pro"], "default": "auto" },
      "citation_format": { "enum": ["numbered", "mla", "apa", "chicago"], "default": "numbered" },
      "wait": { "type": "boolean", "default": true },
      "timeout": { "type": "number", "description": "低于模型默认值时自动提升" },
      "output_length": { "enum": ["short", "standard", "long"], "default": "standard" },
      "output_schema": { "type": "object", "description": "JSON Schema，结构化输出" },
      "max_sources": { "type": "integer", "minimum": 3, "maximum": 10 },
      "max_subsources": { "type": "integer", "minimum": 1, "maximum": 8 },
      "include_domains": { "type": "array", "items": { "type": "string" } },
      "exclude_domains": { "type": "array", "items": { "type": "string" } }
    },
    "required": ["input"]
  }
}
```

### 调用示例

**wait=true（默认）**

```python
result = await session.call_tool("tavily_research", {
    "input": "MCP（Model Context Protocol）的现状与生态",
    "model": "auto",
    "max_sources": 8,
    "citation_format": "numbered",
})
report = json.loads(result.content[0].text)
print(report["content"])
```

注意：客户端自身的请求超时必须大于服务端生成时长（默认 `mini` / `auto` 300 秒、`pro` 900 秒），否则会在服务端返回前被客户端掐断。

**wait=false + 状态轮询**

```python
submitted = await session.call_tool("tavily_research", {
    "input": "2025 年 AI Agent 框架对比",
    "wait": False,
    "max_sources": 10,
})
sub = json.loads(submitted.content[0].text)
# {"request_id": "…", "status": "submitted", "key_used": "tvly-***abcd"}

while True:
    await asyncio.sleep(10)
    res = await session.call_tool("tavily_research_status", {
        "request_id": sub["request_id"],
    })
    status = json.loads(res.content[0].text)
    if status.get("status") in ("completed", "failed", "error", "cancelled"):
        break
```

**结构化输出（output_schema）**

```python
schema = {
    "type": "object",
    "properties": {
        "summary": {"type": "string", "description": "结论摘要"},
        "sections": {"type": "array", "items": {"type": "string"}},
        "citedUrls": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["summary", "sections", "citedUrls"],
}

result = await session.call_tool("tavily_research", {
    "input": "MCP 与 A2A 协议的区别",
    "output_schema": schema,
    "max_sources": 5,
})
# 返回结构化对象（而非 Markdown 报告），便于 Agent 直接消费
```

### 输出结构

- **`wait=false`**：立即返回 `{"request_id": "...", "status": "submitted", "key_used": "tvly-***masked"}`。
- **`wait=true`**：返回终态结果，`status` 取值 `completed` / `failed` / `error` / `cancelled`；成功时 `content` 为带引用的完整报告。
- Research API 响应不含 `usage` 字段，积分消耗以官方用量接口 / 看板的 `research_usage` 为准。
- 若客户端传入的 `timeout` 低于模型默认值，服务端自动提升并在响应中附加说明字段：

```json
{
  "timeout_raised": {
    "requested": 120.0,
    "applied": 300.0,
    "note": "客户端传入 timeout=120s 低于模型默认 300.0s，已自动提升避免 research 生成中被过早掐断"
  }
}
```

### 参数校验（客户端侧提前拦截）

以下参数在发请求前本地校验，非法值直接返回中文错误提示，不消耗 API 调用：

| 参数 | 合法值 |
|------|--------|
| `output_length` | `short` / `standard` / `long` |
| `output_schema` | 必须是 dict（JSON Schema 对象） |
| `max_sources` | 整数，3–10 |
| `max_subsources` | 整数，1–8 |

## tavily_research_status

查询已提交 research 任务的状态与结果。

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `request_id` | string | 是 | `tavily_research(wait=false)` 返回的任务 ID |

### 行为说明

- **按 key 隔离查询**：research 任务与提交时的 key 绑定，用其他 key 查询会返回 404。服务端记录 `request_id → masked key` 映射（持久化到 `data/research_keys.json`，兼容旧格式与带 BOM 的 UTF-8 文件），状态查询自动使用同一 key；服务重启后仍可查询。
- **映射容量上限**：超过 1000 条时裁剪最旧记录，超龄任务的 status 查询回退为轮询。
- **任务看板**（同进程内的异步任务面板）另有 TTL 缓存保护：进行中任务缓存 30 秒、终态任务缓存 300 秒、落盘终态任务 7 天内免调用官方 API；单次刷新最多实际查询 15 个任务、单任务查询 10 秒超时；看板返回的 `content` 截断为前 200 字符摘要。面板「重试失败任务」功能复用提交时保存的参数。

### 响应示例

```json
{
  "status": "completed",
  "content": "报告内容…",
  "request_id": "…"
}
```

失败时返回 `{"error": "...", "request_id": "..."}`。

## 通用行为与错误处理

### 返回与错误格式

- 所有工具返回 JSON 字符串（`indent=2`），客户端 `json.loads` 即可解析。
- 错误统一结构：`{"error": "错误信息", "key_used": "tvly-***masked"}`；429 限流场景额外包含 `retry_after`（秒），客户端可据此退避。

### 重试与 key 切换

```mermaid
flowchart TD
    A[工具调用] --> B[KeyPool 取 key<br/>按端点的限流桶]
    B --> C[调用 Tavily API]
    C -->|成功| G[记录 request_log<br/>返回结果 JSON]
    C -->|429 且 retry-after < 5s| D[同 key 等待 retry-after 秒<br/>最多 2 次]
    C -->|quota / auth| E[切换其他 key<br/>最多重试 2 轮]
    C -->|429 且 retry-after ≥ 5s| E
    C -->|其他错误| F[返回错误 JSON<br/>error + key_used + retry_after]
    D --> C
    E --> B
    F --> H[MCP 客户端]
    G --> H
```

| 错误类别 | 处理方式 |
|----------|----------|
| 客户端错误（HTTP 400 / 参数校验失败） | 直接返回错误，不计入 key 健康度 |
| 额度耗尽（quota）/ 认证失效（auth） | 自动切换其他 key 重试（最多 2 次） |
| 限流 429，`retry-after < 5s` | 同 key 等待后重试，不白白消耗其他 key 的限流预算 |
| 限流 429，`retry-after ≥ 5s` | 切换其他 key 重试 |
| 401 / 403 / 429 / 432 / 433 / 5xx / 超时 / 网络错误 | 计入 key 错误率，影响健康度评估 |

### 参数相关

- 各工具 `include_usage=true`（默认），成功响应的 `usage.credits` 写入请求日志，供统计看板使用。
- `mcp_default_parameters`：可在配置中预设任意工具的默认参数；客户端未显式传入（参数值等于声明默认值）时，使用配置值覆盖。配置热刷新，面板修改后无需重启 MCP 即生效。
- 服务端对 `country`（两位 ISO 代码）、`output_length`、`max_sources`、`max_subsources`、`output_schema` 等做前置校验，错误信息为中文。
- `include_answer` / `include_raw_content` 等参数支持字符串布尔值与枚举大小写变体，自动归一化。

### 会话与归属

- 每个服务进程生成唯一会话 ID，经 SDK 原生 `session_id` 转发 `X-Session-Id` 头（进程内所有请求共用），便于 Tavily 侧按会话聚合分析。
- 可选配置 `mcp_human_id` / `mcp_project_id` 通过 `X-Human-Id` / `X-Project-ID` 头转发；MCP 请求默认归属 `mcp_project_id` 配置值。
- research 创建任务走独立 20 RPM 限流桶（官方按 key 独立），状态轮询 / 看板查询走默认桶。
- 自动化测试覆盖工具调用与错误分支，见 [tests/test_mcp_server.py](file://tests/test_mcp_server.py)。

## 相关文档

- [核心功能概览](../核心功能/核心功能.md) —— Key 池管理、负载均衡策略、用量统计与积分追踪
- [后端架构](../架构设计/后端架构.md) —— MCP 服务端在整体架构中的位置与进程模型
- 源码：[app/mcp_server.py](file://app/mcp_server.py) · [app/mcp_manager.py](file://app/mcp_manager.py) · [tests/test_mcp_server.py](file://tests/test_mcp_server.py)