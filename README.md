# Codex Quota Pilot

Windows 版 **OpenAI Codex 桌面客户端**的顶栏内嵌多账号管理与实时额度监控看板（免修改 MSIX 签名包、零侵入、原生高分屏异构多显示器适配）。

![Codex Quota Pilot Preview](./assets/preview.png)

## 核心特性

- **Codex 顶栏原位贴合与多屏自愈**：通过 Win32 物理工作区与窗口真实 DPI 自动贴合在 Codex 窗口顶栏右侧（「`+ 线程`」按钮左侧空白区）；支持异构多显示器（如 175% 竖屏副屏 + 150% 横屏主屏）、Z-Order 真实上层遮挡退让、窗口沉底与显示器息屏唤醒自动归位。
- **官方 `app-server` 免切号并发查额度**：在独立短生命周期沙盒目录中并发调用本机最新版 `codex.exe app-server`（`account/read` + `account/rateLimits/read`），无需来回切换当前活跃号即可一屏查看所有账号的 **5h 滚动额度、7d 周额度、重置倒计时与官方免费重置券**（自适应 Pro 单周窗口与 Plus/Team 双窗口，`<20%` 珊瑚红、`20%~49%` 琥珀橙告警着色）。
- **防 Token 轮换丢失与原子切号**：每次切号前自动将当前活跃 `~/.codex/auth.json` 最新轮换过的 `refresh_token` 回存归档，再通过同目录临时文件原子替换（绝不修改 `~/.codex/config.toml`）；支持 `⚡ 智能切最优号`、卡片一键改备注 `✎`、一键移除本地快照与切号后平滑重启桌面端生效。
- **无痕友好的隔离官方登录**：点击「`+ 官方登录新号`」通过官方 `account/login/start` 生成授权链接，自动打开浏览器并复制链接到剪贴板（方便粘贴至浏览器无痕窗口添加第 2、第 3 个账号，全程不打断当前主号会话）。
- **本地会话与 Token 遥测**：只读连接 `~/.codex/state_5.sqlite`，实时统计今日活跃主会话数、累计 Token、主力模型与近 7 日活跃趋势图。

---

## 快速安装与启动

环境要求：Windows 10/11、已安装 OpenAI Codex 桌面客户端、Python 3.11+ 与 `PyQt5`（`pip install PyQt5`）。

```powershell
# 1. 一键部署到 %LOCALAPPDATA%\CodexQuotaPilot 并开启登录自启
python cli.py install --autostart

# 2. 无黑框后台启动顶栏内嵌看板（运行中再次执行会自动唤醒并展开面板）
wscript.exe "$env:LOCALAPPDATA\CodexQuotaPilot\Start-CodexQuotaPilot.vbs"
```

---

## 命令行（CLI）常用操作

安装后可直接调用 `%LOCALAPPDATA%\CodexQuotaPilot\codex-pilot.cmd`（或在源码目录运行 `python cli.py`）：

```powershell
# 查看安装状态与已纳管账号列表
python cli.py status

# 并发查询所有已存账号的实时 5h / 7d 剩余额度（支持 --json）
python cli.py quota --all

# 在隔离目录拉起官方 OAuth 登录新增备用账号
python cli.py login --label "备用开发号"

# 导入已有 auth.json 快照 / 修改备注 / 移除备用快照
python cli.py import D:\backup\auth.json --label "团队号"
python cli.py label 2 "主力科研号"
python cli.py remove 2

# 一键切换到指定账号或健康度评分最高的最优账号（可选 --restart-app 立即刷新桌面端界面）
python cli.py switch best --restart-app

# 干净卸载（默认保留 state/profiles 账号备份；彻底清除可加 --purge-accounts）
python cli.py uninstall
```

---

## 环境变量说明

| 环境变量 | 说明 |
| :--- | :--- |
| `CODEX_PILOT_INSTALL_ROOT` | 自定义全局安装目录（默认 `%LOCALAPPDATA%\CodexQuotaPilot`） |
| `CODEX_PILOT_STATE_DIR` | 自定义账号保险箱、单实例锁与额度缓存目录（默认 `<install_root>\state`） |
| `CODEX_PILOT_CODEX_HOME` | 自定义 Codex 主目录（默认 `%USERPROFILE%\.codex`） |
| `CODEX_PILOT_CODEX_EXE` | 显式指定 `codex.exe` 路径（默认自动选取 `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe` 最新版本） |

---

## 运行隔离测试套件

全部单元测试与验收脚本均在临时隔离目录中执行，绝不读写修改本机真实的 `~/.codex` 凭据或配置：

```powershell
$pilotTest = Join-Path ([IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString('N'))
$env:CODEX_PILOT_STATE_DIR = Join-Path $pilotTest 'state'
$env:CODEX_PILOT_CODEX_HOME = Join-Path $pilotTest 'home'
$env:CODEX_PILOT_INSTALL_ROOT = Join-Path $pilotTest 'install'
$env:QT_QPA_PLATFORM = 'offscreen'
New-Item -ItemType Directory -Path $env:CODEX_PILOT_CODEX_HOME -Force | Out-Null

python -m unittest discover -s tests -p "test_*.py" -v
python tests/judge_acceptance.py
```

## License

[MIT](./LICENSE)
