# Windows 本地部署

<cite>来源：[deploy/windows-local/README.md](file://deploy/windows-local/README.md) · [install_service.ps1](file://deploy/windows-local/install_service.ps1) · [config.local.json](file://deploy/windows-local/config.local.json) · [start_dashboard.bat](file://deploy/windows-local/start_dashboard.bat) · [start_mcp.bat](file://deploy/windows-local/start_mcp.bat)</cite>

## 目录

- [概述](#概述)
- [部署方式选择](#部署方式选择)
- [方式一：打包为 onedir 应用（推荐）](#方式一打包为-onedir-应用推荐)
- [方式二：源码运行](#方式二源码运行)
- [首次使用与配置](#首次使用与配置)
- [开机自启与任务计划](#开机自启与任务计划)
- [局域网访问与防火墙](#局域网访问与防火墙)
- [日志与运行数据](#日志与运行数据)
- [验证运行](#验证运行)
- [相关页面](#相关页面)

## 概述

Tavily Key Pool 提供面向 **Windows 本机/局域网**的部署形态，默认监听 `0.0.0.0`，局域网内设备可直接访问，适合个人开发机或内网环境。使用前可先阅读[快速开始](../快速开始/快速开始.md)了解整体功能。

Windows 本地版支持两种运行形态：**源码运行**（开发/调试）与 **打包成 onedir 应用文件夹**（免安装分发）。

## 部署方式选择

```mermaid
flowchart TD
    A[选择部署方式] --> B[打包 onedir 应用<br>免安装分发]
    A --> C[源码运行<br>开发/调试]
    B --> D[scripts/build_win.bat]
    D --> E[产物 out/dist/Tavily]
    E --> F[双击 Tavily.exe 启动]
    C --> G[创建 .venv 并安装依赖]
    G --> H[复制 config.local.json 到 data/config.json]
    H --> I[start_dashboard.bat 或 start_mcp.bat]
```

| 对比项 | onedir 应用 | 源码运行 |
| --- | --- | --- |
| 适用场景 | 免安装分发、直接使用 | 开发调试、二次修改 |
| 前置依赖 | 无需 Python/依赖 | Python 3 + Node.js（构建前端） |
| 启动方式 | 双击 `Tavily.exe` | 批处理脚本或手动执行 |
| 数据目录 | exe 同目录 `data\` | 项目根目录 `data\` |

## 方式一：打包为 onedir 应用（推荐）

### 构建打包

在项目根目录执行一键打包脚本（需联网安装 PyInstaller；**需安装 Node.js LTS**——v0.8.0 起构建脚本会先自动构建前端 `web/dist`）：

```bat
scripts\build_win.bat
```

### 应用目录结构

产物位于 `out\dist\Tavily\` 目录（onedir 应用文件夹）：

```text
out\dist\Tavily\
├── Tavily.exe          # 主程序：双击运行打开控制台面板
├── _internal\          # 打包的库与静态资源（必须与 exe 放在一起，勿删）
└── data\               # 运行时数据（首次运行自动生成）
```

**特点**：

- onedir 文件夹免安装，无需本机安装 Python/依赖即可运行；启动不再解压临时目录，退出不会弹 `_MEI` 删除失败对话框；
- 首次运行会在 **exe 同目录的 `data\` 文件夹**自动生成 `config.json`（默认局域网模式）与 `tavily_keys.db`；
- 面板「MCP 服务」页可启动/停止 MCP 服务，**服务地址自动复制到剪贴板**；
- 可通过 Web 设置页或直接编辑 `data\config.json` 修改端口/域名/访问令牌/MCP 配置；
- 分发时**整体拷贝 `out\dist\Tavily\` 文件夹**（或压缩为 zip）到目标机器即可。

> **打包注意事项**：MCP Server 依赖 `mcp` 包（**必须为 1.x**，2.x 已移除 FastMCP API，见 `requirements.txt` 版本约束）。打包脚本优先使用 `.venv` 环境执行。MCP 服务日志写入 exe 同目录 `data\mcp_server.log`。

## 方式二：源码运行

### 安装依赖

在项目根目录执行：

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```

### 启动 Dashboard

```bat
deploy\windows-local\start_dashboard.bat
```

脚本内容（[start_dashboard.bat](file://deploy/windows-local/start_dashboard.bat)）：

```bat
@echo off
rem Tavily Key Pool - Windows local Dashboard launcher
rem Reads host/port from data/config.json; opens the app window (WebView2)
cd /d "%~dp0..\.."

if exist ".venv\Scripts\python.exe" (
  set "PY=.venv\Scripts\python.exe"
) else (
  set "PY=python"
)

echo Starting Tavily Dashboard (data/config.json) ...
%PY% app\dashboard.py
pause
```

启动后浏览器访问 `http://127.0.0.1:8000`（端口以 `data/config.json` 为准，可在设置页修改）。MCP 服务在面板「MCP 服务」页启动/停止（SSE / Streamable HTTP，默认 `0.0.0.0:8001`，局域网可用）。

### 启动 MCP 服务（stdio）

如需单独以 stdio 方式启动 MCP Server，可使用 [start_mcp.bat](file://deploy/windows-local/start_mcp.bat)：

```bat
@echo off
rem Tavily Key Pool - Windows local MCP Server launcher (stdio)
cd /d "%~dp0..\.."

if exist ".venv\Scripts\python.exe" (
  set "PY=.venv\Scripts\python.exe"
) else (
  set "PY=python"
)

echo Starting Tavily MCP Server ...
%PY% app\mcp_server.py
pause
```

## 首次使用与配置

### 生成 data/config.json

源码运行时，首次启动也会自动生成 `data\config.json`。也可以手动初始化 local 模式配置：

```powershell
New-Item -ItemType Directory -Force data | Out-Null
Copy-Item deploy\windows-local\config.local.json data\config.json
```

### 配置字段说明

[config.local.json](file://deploy/windows-local/config.local.json) 模板内容如下：

```json
{
  "mode": "local",
  "domain": "",
  "host": "127.0.0.1",
  "port": 8000,
  "auth_token": ""
}
```

| 字段 | 说明 |
| --- | --- |
| `mode` | 运行模式，本地部署固定为 `local` |
| `domain` | 域名（留空表示不使用域名访问） |
| `host` | 监听地址，`127.0.0.1` 仅本机访问；`0.0.0.0` 开启局域网访问 |
| `port` | Dashboard Web 服务端口，默认 `8000` |
| `auth_token` | 访问令牌，保护 `/api/*` 接口（局域网共享时强烈建议设置） |

更多配置项说明参见[配置管理](../配置管理/配置管理.md)。

## 开机自启与任务计划

使用 Windows「任务计划程序」注册 `TavilyDashboard` 任务，开机自动启动、崩溃自动重启，无需安装额外工具。

```mermaid
flowchart LR
    A[管理员身份 PowerShell] --> B[install_service.ps1]
    B --> C[注册 TavilyDashboard 任务]
    C --> D[开机自动启动]
    C --> E[崩溃自动重启 3 次<br>间隔 1 分钟]
    B -. "-Uninstall" .-> F[移除开机自启任务]
```

### 安装 / 卸载

以**管理员**身份打开 PowerShell：

```powershell
.\deploy\windows-local\install_service.ps1            # 安装并立即启动
.\deploy\windows-local\install_service.ps1 -Uninstall  # 卸载
```

脚本（[install_service.ps1](file://deploy/windows-local/install_service.ps1)）会自动定位 Python 解释器：优先使用项目 `.venv\Scripts\python.exe`，否则回退到系统中的 `python`。注册任务时使用以下参数：

- 操作：`<Python> app\dashboard.py`
- 工作目录：项目根目录
- 触发器：开机（AtStartup）
- 设置：崩溃后最多重启 3 次，间隔 1 分钟

### 可选：注册为真正的 Windows 服务（NSSM）

如需注册为真正的 Windows 服务，可下载 [NSSM](https://nssm.cc) 后执行：

```powershell
nssm install TavilyDashboard "<项目根目录>\.venv\Scripts\python.exe" "app\dashboard.py"
nssm set TavilyDashboard AppDirectory "<项目根目录>"
nssm start TavilyDashboard
```

## 局域网访问与防火墙

默认监听 `0.0.0.0`，局域网内其他设备可直接访问：

1. 控制台地址：`http://<本机IP>:8000`（设置页自动显示局域网地址）；
2. MCP 服务地址：`http://<本机IP>:8001/sse`（或 `/mcp`，面板自动复制）；
3. 在 Windows 防火墙中放行对应端口（如 8000、8001）。

以管理员身份执行以下命令放行端口：

```powershell
New-NetFirewallRule -DisplayName "Tavily Dashboard 8000" -Direction Inbound -Protocol TCP -LocalPort 8000 -Action Allow
New-NetFirewallRule -DisplayName "Tavily MCP 8001" -Direction Inbound -Protocol TCP -LocalPort 8001 -Action Allow
```

如需仅本机访问，将 `host`/`mcp_host` 改为 `127.0.0.1` 后重启。

## 日志与运行数据

| 路径 | 说明 |
| --- | --- |
| `data\config.json` | 运行时配置（端口、域名、访问令牌、MCP 配置） |
| `data\tavily_keys.db` | Key 池 SQLite 数据库（见 [Key 池管理与用量追踪](../核心功能/Key%20池管理与用量追踪.md)） |
| `data\mcp_server.log` | MCP 服务日志（打包版位于 exe 同目录 `data\` 下） |

修改 `data\config.json`（或设置页的 Host/端口/MCP 配置）后需重启服务（或重新启动 MCP 服务）生效。MCP 服务由面板管理，关闭软件时自动停止 MCP 服务。

## 验证运行

按以下步骤确认部署成功：

1. **Dashboard**：浏览器访问 `http://127.0.0.1:8000`，确认控制台页面正常加载；
2. **MCP 服务**：在控制台「MCP 服务」页启动服务，确认服务地址已自动复制到剪贴板；也可用 curl 验证：

   ```bat
   curl http://127.0.0.1:8001/sse
   ```

3. **检查日志**：查看 `data\mcp_server.log`，确认无启动错误；
4. **局域网访问**：在另一台设备访问 `http://<本机IP>:8000`，确认可打开页面；
5. **开机自启**：重启电脑后，确认 `TavilyDashboard` 任务已自动启动，控制台页面可正常访问。

MCP 服务集成细节见[服务集成：MCP、搜索代理、Research 与通知](../核心功能/服务集成.md)，开发环境搭建见[环境搭建与测试](../开发指南/环境搭建与测试.md)。

## 相关页面

- [快速开始](../快速开始/快速开始.md)
- [配置管理](../配置管理/配置管理.md)
- [服务集成：MCP、搜索代理、Research 与通知](../核心功能/服务集成.md)
- [环境搭建与测试](../开发指南/环境搭建与测试.md)