# Key 池管理与用量追踪

<cite>本文档根据以下源文件生成：<br>
[app/key_pool.py](file://app/key_pool.py)<br>
[app/cli.py](file://app/cli.py)<br>
[app/routes/keys.py](file://app/routes/keys.py)<br>
[app/routes/usage.py](file://app/routes/usage.py)<br>
[app/routes/logs.py](file://app/routes/logs.py)<br>
[web/src/views/KeysView.vue](file://web/src/views/KeysView.vue)<br>
[web/src/views/StatsView.vue](file://web/src/views/StatsView.vue)<br>
[web/src/views/LogsView.vue](file://web/src/views/LogsView.vue)</cite>

- [概述](#概述)
- [Key 管理](#key-管理)
- [负载均衡与限流](#负载均衡与限流)
- [健康检查与自动停用](#健康检查与自动停用)
- [异常识别](#异常识别)
- [用量追踪与日志](#用量追踪与日志)
- [官方用量同步和对账](#官方用量同步和对账)
- [管理接口 API 与 CLI](#管理接口-api-与-cli)
- [前端界面](#前端界面)
- [数据模型与配置建议](#数据模型与配置建议)

## 概述

Key 池是面向 Tavily API 的多 Key 管理组件，核心实现位于 [app/key_pool.py](file://app/key_pool.py)。它以 SQLite 数据库 `tavily_keys.db` 为存储后端，提供以下能力：

- 集中管理多个 Tavily API Key，支持批量导入、禁用、删除。
- 通过 `round-robin` 或 `least-used` 策略负载均衡，降低单 Key 被限流或额度耗尽的风险。
- 按 `endpoint` 建立独立令牌桶，匹配官方各接口独立 RPM 限制。
- 自动健康检查与异常识别，及时停用失效 Key。
- 记录每次请求的用量、延迟、错误和来源，支持日志查询与聚合统计。
- 从官方 `/usage` 接口同步真实额度用量，并在月度重置后自动恢复 Key。

`KeyPool` 是进程内单例，被 REST API、CLI、MCP/Proxy 子进程共享。它通过信号文件 mtime 广播跨进程缓存失效，保证多进程下展示一致性。

```mermaid
graph TD
    A[调用方: MCP / Proxy / CLI] --> B[KeyPool 选择与限流]
    B --> C[Tavily API]
    C --> D[记录 request_log]
    D --> E[更新 Key 状态与用量]
    E --> F[异常识别与健康检查]
```

## Key 管理

### CRUD 方法

- `add_key(key)`：添加单个 Key，自动加密存储并生成掩码。
- `add_keys_batch(keys)`：批量添加，重复 Key 自动跳过。
- `remove_key(masked_or_key)`：删除指定 Key。
- `deactivate_key(masked, reason)`：停用 Key 并记录原因。
- `activate_key(masked)`：重新启用，同时清零错误计数和 exhausted 标记。
- `mark_exhausted(masked, reason)`：标记额度耗尽，移出轮询，保留可恢复状态。
- `mark_recovered(masked)`：清除额度耗尽标记，通常在月度重置后调用。
- `update_key(masked, alias=None, group_name=None)`：更新 Key 的别名 / 分组（`None` 表示不修改，空字符串表示清空）。

### 别名与分组（P1-4）

每个 Key 可设置两个自定义展示标签（仅用于面板识别，不参与选 Key / 限流逻辑）：

- **别名（alias）**：如「生产主账号」「测试账号」。
- **分组（group_name）**：如 `prod` / `dev` / 团队名。

两者均可在 Key 列表的行内编辑按钮（铅笔图标）中修改，最长 100 字符，留空即未设置。适合多账号池中按用途区分不同 Tavily 账号对应的 Key。

### 密钥安全存储

数据库中的 `key` 字段保存的是密文（`encrypt_text`），`masked` 字段为明文掩码。由于同一明文每次加密结果不同，主键不再适合唯一性判断，因此唯一性由 `masked` 保证。`_decrypt_or_migrate()` 会解密存储的 Key；若检测到旧库中的明文 Key，会自动加密写回完成迁移。

批量添加代码示例：

```python
def add_keys_batch(self, keys: list[str]) -> int:
    added = 0
    conn = self._get_conn()
    now = time.time()
    for k in keys:
        k = k.strip()
        if not k:
            continue
        masked = _mask(k)
        exists = conn.execute(
            "SELECT 1 FROM api_keys WHERE masked=?", (masked,)
        ).fetchone()
        if exists:
            continue
        conn.execute(
            "INSERT INTO api_keys (key, masked, added_at) VALUES (?,?,?)",
            (encrypt_text(k), masked, now),
        )
        added += 1
    conn.commit()
    if added:
        self._invalidate_caches()
    return added
```

## 负载均衡与限流

### 选择策略

通过配置 `key_strategy` 控制取 Key 方式：

- `round-robin`（默认）：`next_key()` 按顺序轮询可用的 active Key。
- `least-used`：`next_key_least_used()` 优先选择剩余额度最多的 Key；剩余额度相同的 Key 在组内随机打散，避免固定顺序导致请求集中命中。

`next_available_key()` 是请求层的高层入口：先按策略选 Key，并跳过当前 endpoint 令牌不足的 Key；如果全部受限，则选择等待时间最短的 Key 并阻塞等待最多 `rate_limit_max_wait` 秒。

```python
def next_key(self, endpoint="search", skip_limited=False):
    rows = self._active_rows()
    if not rows:
        return None
    with self._index_lock:
        idx = self._next_index % len(rows)
        self._next_index = (idx + 1) % len(rows)
    for off in range(len(rows)):
        row = rows[(idx + off) % len(rows)]
        masked = row["masked"]
        if not skip_limited or self._bucket(masked, endpoint).wait_time() <= 0:
            self._consume_bucket(masked, endpoint)
            return (self._decrypt_or_migrate(row["key"], masked), masked)
    return None
```

### 令牌桶限流

每个 `masked × endpoint` 组合有独立的令牌桶 `_TokenBucket`。速率来自配置 `endpoint_rpm`，未配置时回退到 `rate_limit_rpm`。官方对 research、crawl、search 等接口的 RPM 限制相互独立，因此按 endpoint 分别建桶。配置调整后，桶会依据 `rate_per_min` 自动重建。

```mermaid
flowchart TD
    A[收到请求] --> B{key_strategy 配置}
    B -->|least-used| C[按剩余额度排序，同组随机打散]
    B -->|round-robin| D[取下一个轮询索引]
    C --> E[检查 endpoint 令牌桶]
    D --> E
    E -->|有令牌| F[消耗令牌并返回 Key]
    E -->|无令牌| G{是否跳过受限?}
    G -->|否| H[选择等待时间最短的 Key]
    G -->|是| I[尝试下一个 Key]
    H --> J[等待后返回 Key]
```

## 健康检查与自动停用

`check_health()` 会并发探测所有 active Key（最多 5 个并行），使用轻量搜索请求判断可用性，超时 5 秒。

防误伤策略：

- `tavily` 库不可用：直接返回全局 fatal 错误，不处理任何 Key。
- 认证错误（401/403/Unauthorized）：立即停用。
- 空响应：立即停用。
- 其他临时错误（超时、网络抖动）：累计 `error_count`，连续失败 ≥ 2 次才停用。
- 配额错误（432/433）：标记 exhausted。

```python
if cat == "auth":
    self.deactivate_key(r["masked"], f"health-check auth: {r['error'][:200]}")
elif cat == "empty":
    self.deactivate_key(r["masked"], "health-check: empty response")
elif cat == "quota":
    self.mark_exhausted(r["masked"], f"health-check quota: {r['error'][:200]}")
else:
    # 临时错误：累计 error_count，连续失败 >= 2 次才停用
    conn = self._get_conn()
    conn.execute(
        "UPDATE api_keys SET error_count=error_count+1, last_error=? WHERE masked=?",
        (r["error"][:500], r["masked"]),
    )
    conn.commit()
    k2 = self.get_key(r["masked"])
    if k2 is not None and k2.error_count >= 2:
        self.deactivate_key(r["masked"], f"health-check consecutive: {r['error'][:200]}")
```

## 异常识别

`detect_anomalies()` 扫描所有 Key 并返回异常列表，每项包含 `flags` 和 `reasons`。结果有 TTL 缓存（默认 5 秒），写操作或跨进程失效信号会清空缓存。

| flag | 触发条件 |
| --- | --- |
| `exhausted` | 官方额度已耗尽，`is_exhausted=True` |
| `near_exhausted` | 官方用量占比 ≥ 90% |
| `suspected_leak` | 官方用量 − 本地可对账积分 − 官方 research 用量 ≥ `leak_diff_credits` |
| `high_error_rate` | 近 24h 服务器错误率 > `error_rate`（客户端 4xx 不计） |
| `stale` | active 且超过 `stale_days` 天无本地调用 |
| `slow` | 近 24h 平均延迟 > 池均值 × `slow_ratio`，且 > 100ms |

阈值来自配置 `anomaly_thresholds`。

```mermaid
flowchart TD
    A[Key 数据] --> B{已耗尽?}
    B -->|是| E[exhausted]
    B -->|否| C{用量百分比 ≥ 90%?}
    C -->|是| F[near_exhausted]
    C -->|否| D{官方量 - 本地量 ≥ 阈值?}
    D -->|是| G[suspected_leak]
    D -->|否| H{错误率超限?}
    H -->|是| I[high_error_rate]
    H -->|否| J{多日未使用?}
    J -->|是| K[stale]
    J -->|否| L{延迟异常?}
    L -->|是| M[slow]
```

## 用量追踪与日志

每次请求完成后，`record_request()` 会写入 `request_log` 并同步更新 `api_keys` 中的累计字段：

- 成功时：`request_count+1`，`credits_used += credits`。
- 失败时：`error_count+1`，记录 `last_error`，并根据错误类别自动停用或标记耗尽。
- 每次请求记录 endpoint、延迟、积分消耗、错误信息、请求来源、项目归属等。

`usage_source` 表示积分来源：

- `response`：接口响应包含 usage（如 search/extract）。
- `unknown`：接口不返回 usage（如 Research）。
- `none`：失败请求。

日志保留策略默认 90 天（`log_retention_days`），每插入 500 条触发一次清理。`request_log` 建有多个组合索引（key/endpoint/source/project + created_at），确保分页、趋势聚合和异常检测在长期运行后仍保持性能。

聚合统计：

- `get_aggregate()` 返回全池总积分、已用积分、剩余积分（均为各账号之和）、可用 Key 数量和使用百分比。
- 日志 API 可基于 `request_log` 统计总请求数、成功/失败数、积分消耗。
- 趋势图数据按天聚合，带 30 秒 TTL 缓存。

## 官方用量同步和对账

`sync_usage()` 从官方 `/usage` 接口拉取计费周期真实用量，每个 active Key 并发拉取（最多 8 并发），结果缓存默认 60 秒（`usage_cache_ttl`）。

同步内容：

- Key 自身 `credits_used`、`credits_limit`（官方 limit 为 null 时回退套餐 `plan_limit`）。
- 账户套餐 `plan`、`plan_usage`、`plan_limit`。
- `research_usage`（官方单独统计）。
- 同步时间 `usage_synced_at`。

月度重置自动恢复：若 exhausted Key 的官方 usage 已低于 limit，说明进入新计费周期，自动调用 `mark_recovered()` 恢复可用。

对账逻辑中，`_local_credits()` 只统计 `usage_source != 'unknown'` 的成功请求，因为 Research 接口响应不包含 usage。`suspected_leak` 计算时也会先从官方用量中扣除 `research_usage`，避免正常 Research 使用被误判为泄漏。

## 管理接口 API 与 CLI

### REST API

相关路由文件：

- [app/routes/keys.py](file://app/routes/keys.py)
- [app/routes/usage.py](file://app/routes/usage.py)
- [app/routes/logs.py](file://app/routes/logs.py)

典型端点（以实际路由文件为准）：

```text
GET   /api/keys                          Key 列表
POST  /api/keys                          添加单个 Key
POST  /api/keys/batch                    批量添加
DELETE /api/keys/<masked>                删除 Key
POST  /api/keys/<masked>/deactivate      停用
POST  /api/keys/<masked>/activate        启用
POST  /api/keys/check-health             触发健康检查
POST  /api/keys/sync-usage               同步官方用量
GET   /api/usage/aggregate               聚合统计
GET   /api/logs                          请求日志筛选/分页
```

### CLI

[app/cli.py](file://app/cli.py) 提供命令行管理能力，具体子命令以 `python app/cli.py --help` 为准。示意：

```bash
# 批量导入 Key
python app/cli.py keys add sk-xxx sk-yyy

# 查看全部 Key
python app/cli.py keys list

# 禁用某个 Key
python app/cli.py keys deactivate --masked sk-xxx****

# 查看聚合用量
python app/cli.py usage stats

# 导出请求日志
python app/cli.py logs export --days 30
```

## 前端界面

- [web/src/views/KeysView.vue](file://web/src/views/KeysView.vue)：Key 池管理页。提供 Key 列表、批量添加、启用/停用操作，以及一键健康检查和官方用量同步；异常 flags 会以标签形式展示。
- [web/src/views/StatsView.vue](file://web/src/views/StatsView.vue)：用量统计页。展示聚合卡片与按日期维度的趋势图。
- [web/src/views/LogsView.vue](file://web/src/views/LogsView.vue)：请求日志页。支持按时间、endpoint、source、project 筛选，分页查看并可导出。

## 数据模型与配置建议

`api_keys` 主要字段：

- `key` / `masked`
- `is_active` / `is_exhausted`
- `request_count` / `error_count`
- `credits_used` / `credits_limit`
- `plan` / `plan_usage` / `plan_limit`
- `research_usage`
- `last_used_at` / `added_at` / `last_error` / `usage_synced_at`

`request_log` 主要字段：

- `key_masked` / `endpoint`
- `credits_consumed` / `success` / `error_msg`
- `latency_ms` / `request_id`
- `usage_source` / `is_client_error`
- `source` / `project_id`
- `created_at`

常用配置项：

- `key_strategy`：`round-robin` 或 `least-used`
- `rate_limit_rpm`、`endpoint_rpm`
- `rate_limit_max_wait`
- `usage_cache_ttl`
- `anomaly_thresholds.*`
- `log_retention_days`

这些配置由 `settings` 模块管理，支持热更新。令牌桶等运行时状态会在配置变化后自动重建，无需重启进程。