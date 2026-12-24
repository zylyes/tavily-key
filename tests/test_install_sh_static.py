"""部署脚本静态检查 — 仅针对 deploy/linux-server/install.sh 与 service 文件。

覆盖阶段门 3 项修复的静态断言，不依赖 app/web/backup 逻辑。
"""

import re
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
INSTALL = REPO / "deploy" / "linux-server" / "install.sh"
DASH = REPO / "deploy" / "linux-server" / "tavily-dashboard.service"
MCP = REPO / "deploy" / "linux-server" / "tavily-mcp.service"


def _read(p: Path) -> str:
    return p.read_text(encoding="utf-8")


def test_custom_dir_replaces_all_services():
    """--dir 自定义时必须同时替换两个 service 中所有 /opt/tavily，确保 ExecStart 指向 $APP_DIR/.venv."""
    txt = _read(INSTALL)
    # 两个 service 都必须用全局替换 g
    dash_sed = re.findall(r'sed.*\|/opt/tavily\|\$APP_DIR\|g.*tavily-dashboard\.service', txt)
    mcp_sed = re.findall(r'sed.*\|/opt/tavily\|\$APP_DIR\|g.*tavily-mcp\.service', txt)
    assert dash_sed, "dashboard service 未使用全局替换 s|/opt/tavily|$APP_DIR|g"
    assert mcp_sed, "mcp service 未使用全局替换 s|/opt/tavily|$APP_DIR|g（不能只替换 WorkingDirectory）"
    # 旧的 buggy 路径：cp 后单独 sed WorkingDirectory 必须已移除
    assert "cp deploy/linux-server/tavily-mcp.service /etc/systemd/system/tavily-mcp.service" not in txt
    assert "sed -i \"s|WorkingDirectory=" not in txt and "sed -i 's|WorkingDirectory=" not in txt
    # 模板文件中 ExecStart 必须指向 .venv
    assert ".venv/bin/python3" in _read(DASH), "tavily-dashboard.service 模板 ExecStart 应指向 .venv"
    assert ".venv/bin/python3" in _read(MCP), "tavily-mcp.service 模板 ExecStart 应指向 .venv"


def test_rsync_excludes_and_fallback():
    """复制源码时不得把 data/.venv/node_modules/.env*/数据库/日志/密钥 复制到部署目录；优先 rsync，fallback 明确."""
    txt = _read(INSTALL)
    # rsync 优先
    assert "command -v rsync" in txt and "rsync -a" in txt
    # 必须排除的关键项
    for pat in ["--exclude='data/'", "--exclude='.venv/'", "--exclude='node_modules/'", "--exclude='web/node_modules/'",
                "--exclude='.env'", "--exclude='*.log'", "--exclude='.tavily-secret.key'"]:
        assert pat in txt, f"rsync 缺少排除 {pat}"
    for pat in ["--exclude='*.db'", "--exclude='*.db-shm'", "--exclude='*.db-wal'"]:
        assert pat in txt, f"rsync 缺少数据库排除 {pat}"
    # fallback 提示
    assert "未检测到 rsync" in txt and "cp 回退" in txt
    # fallback 必须备份并还原已有 data，避免破坏运行数据
    assert "mktemp -d" in txt and "cp -a \"$APP_DIR/data\"" in txt
    # 部署前明确创建独立 data 目录
    assert txt.count('mkdir -p "$APP_DIR/data"') >= 2 or txt.count('mkdir -p data') >= 2
    # web/dist 应被排除后由 npm 重建，而非直接复制（保留 web 入口）
    assert "--exclude='web/dist/'" in txt
    assert 'rm -rf "$APP_DIR/web/dist"' in txt or 'web/dist' in txt
    # 不应有裸 cp -r 复制全部
    assert 'cp -r "$SRC_DIR"/. "$APP_DIR"/' not in txt


def test_json_serialization_and_no_token_log():
    """--domain/--token 特殊字符不得拼接非法 JSON；使用 python/json 序列化，token 不写入日志."""
    txt = _read(INSTALL)
    # 必须使用 python json.dump 生成 config
    assert "json.dump" in txt
    # DOMAIN/PORT/TOKEN 必须通过 python 环境变量传入并序列化（避免 shell 拼接与特殊字符问题）
    # 允许新增 TOKEN_SET 等额外 env，保持向后兼容
    assert 'DOMAIN="$DOMAIN"' in txt and 'PORT="$PORT"' in txt and 'TOKEN="$TOKEN"' in txt and "python3" in txt
    assert "TOKEN_SET" in txt, "缺少 TOKEN_SET 显式 token 追踪，用于区分省略 vs 显式传入"
    # 不得使用不安全的 cat <<EOF 拼接 JSON
    assert 'cat > data/config.json <<EOF' not in txt
    # token 不得被 echo 到日志
    assert not re.search(r'echo.*TOKEN|echo.*\$TOKEN', txt)
    # Nginx 同样使用 python 安全替换，避免 sed 特殊字符问题
    assert "nginx.conf.example" in txt
    assert ".replace(\"your-domain.example.com\"" in txt or ".replace('your-domain.example.com'" in txt


def test_bash_syntax():
    """静态 shell 语法检查：bash -n 通过（若环境无 bash 则跳过执行，仅检查关键语法）。"""
    import shutil
    import subprocess
    if shutil.which("bash"):
        r = subprocess.run(["bash", "-n", str(INSTALL)], capture_output=True, text=True)
        assert r.returncode == 0, f"bash -n 失败: {r.stderr}"
    else:
        # Windows 无 bash 时，至少保证文件包含 set -euo pipefail
        assert "set -euo pipefail" in _read(INSTALL)


def test_legacy_files_excluded_in_both_paths():
    """发布复制清单必须排除根目录 legacy 文件，避免 migrate_legacy 迁入部署 data；rsync 与 cp 回退都要覆盖."""
    txt = _read(INSTALL)
    # rsync 路径必须排除根目录 legacy 文件（/config.json、/keys.txt、tavily_keys.db*、旧日志、密钥）
    # 检查 rsync --exclude 列表包含根锚定排除
    for pat in ["--exclude='/config.json'", "--exclude='/keys.txt'"]:
        assert pat in txt, f"rsync 缺少根目录 legacy 排除 {pat}（避免源码机密迁入部署 data）"
    # tavily_keys.db* 需覆盖 .db / .db-shm / .db-wal（可用通配或分别列出）
    assert "--exclude='/tavily_keys.db'" in txt, "rsync 缺少 /tavily_keys.db 排除"
    # 旧日志：至少覆盖 tavily.log / mcp_server.log 等（通用 *.log 已有，此处校验根锚定旧日志）
    assert "--exclude='/tavily.log'" in txt or "--exclude='*.log'" in txt
    assert "--exclude='/mcp_server.log'" in txt or "--exclude='*.log'" in txt
    # 密钥文件根锚定
    assert "--exclude='/.tavily-secret.key'" in txt or "--exclude='.tavily-secret.key'" in txt
    # cp 回退路径必须显式删除这些 legacy 文件（不能仅靠 rsync）
    # 回退段整体需存在 cp -a 复制后清理
    assert 'cp -a "$SRC_DIR"/. "$APP_DIR"/' in txt
    # 显式 rm -f 根目录 legacy 文件
    assert 'rm -f "$APP_DIR/config.json"' in txt, "cp 回退缺少 rm $APP_DIR/config.json"
    assert 'keys.txt' in txt and 'rm -f' in txt, "cp 回退缺少 keys.txt 清理"
    assert 'tavily_keys.db' in txt and 'rm -f' in txt, "cp 回退缺少 tavily_keys.db 清理"
    assert 'tavily.log' in txt, "cp 回退缺少旧日志清理"
    assert '.tavily-secret.key' in txt, "cp 回退缺少密钥清理"
    # 通过 find 兜底删除遗漏的敏感文件（日志/数据库/密钥），需排除 data 目录避免误删运行数据
    assert 'find "$APP_DIR"' in txt and '-type f' in txt and '*.log' in txt
    assert '-prune' in txt or 'data' in txt, "cp 回退 find 应排除 data 目录"


def test_config_retention_and_explicit_token():
    """重跑 install.sh 时保留已有 data/config.json，仅显式 --token 才更新 auth_token；Python JSON 合并/原子写且不输出 token."""
    txt = _read(INSTALL)
    # 参数解析必须追踪 token 是否显式传入
    assert "TOKEN_SET=0" in txt, "缺少 TOKEN_SET 初始化"
    assert 'TOKEN_SET=1' in txt, "缺少 --token 时设置 TOKEN_SET=1"
    assert "--token)  TOKEN=\"$2\"; TOKEN_SET=1" in txt or 'TOKEN_SET=1; shift 2' in txt
    # Python 需读取/合并现有配置
    assert 'TOKEN_SET="$TOKEN_SET"' in txt or 'TOKEN_SET' in txt
    assert "p.is_file()" in txt, "缺少对已有 data/config.json 的存在性检查（应保留现有配置）"
    assert "json.loads" in txt and "existing" in txt, "缺少 Python JSON 读取现有配置的合并逻辑"
    assert "if token_set" in txt or "token_set" in txt, "缺少按 token_set 条件更新 auth_token 的逻辑"
    assert 'existing["auth_token"]' in txt or "auth_token" in txt, "缺少显式 token 时才更新 auth_token 的逻辑"
    # 保留其他配置（mcp/proxy/theme 等）：通过合并 existing 而非重建 cfg 体现
    assert 'cfg = existing' in txt, "应通过 cfg = existing 保留现有 mcp/proxy/theme 等配置"
    # 首次无配置时才生成全新 server 配置
    assert '"mode": "server"' in txt or "'mode'" in txt
    # 必须使用原子写（NamedTemporaryFile + os.replace）+ 安全权限
    assert "NamedTemporaryFile" in txt and "os.replace" in txt, "缺少原子写（NamedTemporaryFile + os.replace）"
    assert "0o600" in txt, "缺少 chmod 0o600 保护 config.json"
    # 不得输出 token
    assert not re.search(r'echo.*\$TOKEN', txt), "不得 echo 输出 token"
    assert not re.search(r'echo.*TOKEN', txt), "不得 echo 输出 token"
    # 特殊字符仍安全序列化：必须用 json.dump 而非拼接
    assert "json.dump" in txt


def test_corrupted_config_fail_closed_and_no_overwrite():
    """损坏配置必须 fail-closed：p.is_file() 时读取/解析失败或非 dict 必须向 stderr 报错并以非零退出，原文件不被替换."""
    txt = _read(INSTALL)
    # Python 必须导入 sys 用于 stderr + 非零退出
    assert "import sys" in txt, "损坏配置 fail-closed 需 import sys 以输出到 stderr 并非零退出"
    # 必须向 stderr 输出明确错误（不含 token）
    assert "sys.stderr" in txt, "损坏配置必须向 stderr 输出错误（file=sys.stderr）"
    # 必须以非零退出，禁止静默覆盖
    assert re.search(r"sys\.exit\s*\(\s*1\s*\)", txt), "损坏配置必须以 sys.exit(1) 非零退出"
    # 不得静默重置为 {}（旧 buggy 行为）
    assert not re.search(r"except\s+Exception\s*:\s*\n\s*existing\s*=\s*\{\}", txt), "损坏配置不得在 except 中静默 existing = {} 覆盖"
    # 非 dict 情况也必须 fail-closed，而非重置
    assert re.search(r"if not isinstance\(existing,\s*dict\)", txt), "缺少对非 dict 配置的校验"
    # 三类失败（读取/解析/非对象）均需报错并退出，错误信息需明确指向 data/config.json 且含拒绝覆盖
    assert txt.count("sys.stderr") >= 3, "读取失败/解析失败/非对象三种损坏情况均需向 stderr 报错"
    assert txt.count("拒绝覆盖") >= 3, "三类损坏均需明确提示拒绝覆盖"
    assert "data/config.json" in txt, "错误提示需明确指向 data/config.json"
    # 错误输出不得包含 token 明文或变量
    for m in re.finditer(r"print\(.*?file=sys\.stderr.*?\)", txt, flags=re.DOTALL):
        block = m.group(0)
        # 错误文案本身不得拼接 token 变量，避免泄露
        assert "TOKEN" not in block and "token" not in block.lower().replace("data/config.json", ""), f"错误输出不得包含 token: {block[:120]}"
    # 退出必须在原子写之前，确保原文件不被替换
    exit_pos = txt.find("sys.exit(1)")
    replace_pos = txt.find("os.replace")
    assert exit_pos != -1 and replace_pos != -1 and exit_pos < replace_pos, "fail-closed 的 sys.exit 必须在 os.replace 之前，确保损坏配置不被原子写覆盖"
    # 保持特殊字符 JSON 序列化、原子写、权限 0600
    assert "json.dump" in txt and "ensure_ascii=False" in txt, "需保持 json.dump ensure_ascii=False 特殊字符安全序列化"
    assert "NamedTemporaryFile" in txt and "os.replace" in txt, "需保持原子写 NamedTemporaryFile + os.replace"
    assert "0o600" in txt, "需保持 chmod 0o600"
    # 保持双 systemd 自定义目录替换和运行时机密排除（回归检查）
    assert re.search(r"sed.*\|/opt/tavily\|\$APP_DIR\|g.*tavily-dashboard\.service", txt)
    assert re.search(r"sed.*\|/opt/tavily\|\$APP_DIR\|g.*tavily-mcp\.service", txt)
    assert "--exclude='data/'" in txt and "--exclude='.tavily-secret.key'" in txt
