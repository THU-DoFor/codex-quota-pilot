# Codex Quota Pilot — Codex 桌面端内嵌顶栏多账号与额度看板工程规范 (SPEC.md)

## 1. 项目背景与定位
对标用户本机安装的 `antigravity-context-viewer` 交互与视觉体验，面向 Windows 版 **OpenAI Codex 桌面客户端**开发一套**免修改 MSIX 签名包、零二进制侵入、原位停靠于 Codex 窗口顶栏右侧**的多账号管理与实时额度监控插件（**Codex Quota Pilot**）。

- **工程开发根目录**：`./codex-quota-pilot`
- **全局部署运行目录**：`%LOCALAPPDATA%\CodexQuotaPilot\live-runtime`
- **全局状态与账号保险箱目录**：默认 `%LOCALAPPDATA%\CodexQuotaPilot\state`（可通过环境变量 `CODEX_PILOT_STATE_DIR` 覆盖，用于隔离测试）
- **Codex 主目录定位**：默认 `%USERPROFILE%\.codex`（可通过环境变量 `CODEX_PILOT_CODEX_HOME` 覆盖，**单元测试与裁判脚本中严禁读写修改用户真实的 `~/.codex/auth.json` 与 `~/.codex/config.toml`**）

---

## 2. 安全与环境红线（强制遵守）
1. **严禁修改 `~/.codex/config.toml`**：任何账号切换、登录或安装动作均不得触碰、重写或降级用户的 `config.toml`（必须 100% 保留用户原有的默认模型与 `model_reasoning_effort = "ultra"`）。
2. **严禁修改 `C:\Program Files\WindowsApps` 下的任何文件**：不得解包、篡改或注入签名应用二进制；顶栏内嵌体验通过标准 PyQt5 无边框透明圆角窗口 + Win32 `user32.dll` 窗口坐标跟随停靠实现。
3. **动态解析最新桌面端 `codex.exe`**：禁止调用 `PATH` 中旧版 npm `codex.cmd`/`codex.ps1`；必须在 `%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe` 中按修改时间降序选取最新可执行文件（同时兼容环境变量 `CODEX_PILOT_CODEX_EXE` 指定路径）。
4. **脱敏日志与输出**：CLI 文本输出（默认非 `--raw`）与日志不得打印明文 `access_token`、`refresh_token` 或 `id_token`。
5. **禁止修改只读裁判脚本**：`tests/judge_acceptance.py` 为独立验收裁判，开发过程中只允许运行，严禁修改其内容。

---

## 3. 模块架构与文件清单

请在 `./codex-quota-pilot` 下构建清晰、无第三方冷门依赖（仅依赖 Python 3 标准库 + 本机已安装的 `PyQt5`）的工程结构：

```text
codex-quota-pilot\
├── SPEC.md
├── README.md
├── cli.py                       # 统一命令行与生命周期管理入口
├── pilot_core\
│   ├── __init__.py
│   ├── paths.py                 # 路径解析、最新 codex.exe 定位、环境变量隔离支持
│   ├── models.py                # 数据结构与配额窗口标准化计算（支持 5h/7d/30d 动态窗口识别）
│   ├── appserver_client.py      # 基于 codex.exe app-server JSON-RPC 2.0 的官方账号与额度查询器
│   ├── accounts_vault.py        # 多账号保险箱、防刷新丢失回存、原子切换 auth.json、隔离 OAuth 登录
│   ├── telemetry.py             # 只读解析 state_5.sqlite 会话/项目/Token 用量与活跃度统计
│   ├── win_dock.py              # Win32 顶层窗口枚举、Codex 桌面主窗口顶栏停靠坐标与遮挡检测
│   ├── ui_widget.py             # PyQt5 顶栏内嵌胶囊条 + 弹出式多账号额度驾驶舱 + 系统托盘 + 离屏渲染导出
│   └── installer.py             # 全局安装/同步 live-runtime、生成快捷启动器与可选开机自启、干净卸载
└── tests\
    ├── judge_acceptance.py      # [只读] Gemini 独立裁判验收脚本（严禁修改）
    └── test_pilot_unit.py       # Codex 编写的完整单元测试套件
```

---

## 4. 核心功能与协议细则

### 4.1 官方 `codex.exe app-server` 额度与账号读取协议 (`pilot_core/appserver_client.py`)
通过子进程启动 `[codex_exe, "app-server"]`（标准输入/输出按行收发 JSON-RPC 消息）：
1. 发送握手请求：
   - `{"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "codex_quota_pilot", "version": "1.0.0"}}}`
   - 收到 `id=1` 响应后发送通知：`{"method": "initialized", "params": {}}`
2. 发送查询请求：
   - `{"id": 2, "method": "account/read", "params": {"refreshToken": False}}`
   - `{"id": 3, "method": "account/rateLimits/read", "params": None}`
3. **跨账号免切号并发查询机制**：
   - 查询非当前活跃的已保存账号时，在系统临时目录创建独立短生命周期目录 `temp_codex_home`，将目标账号快照写入 `temp_codex_home/auth.json`，并在子进程环境变量中设置 `CODEX_HOME=temp_codex_home` 启动 `codex.exe app-server` 读取实时额度；
   - 如果查询过程中 Codex 自动刷新了该临时目录下的 `auth.json`，同步回写更新该账号在保险箱中的 token 快照，随后安全删除临时目录；
   - 使用 `concurrent.futures.ThreadPoolExecutor(max_workers=4)` 支持多账号并发极速刷新，单账号超时默认 `12s`，网络异常时回退展示保险箱中缓存的上次额度快照并标记 `stale=True`。

### 4.2 配额窗口动态归一化 (`pilot_core/models.py`)
实测不同套餐返回的 `rateLimits`（位于 `result.rateLimits` 或 `result.rateLimitsByLimitId.codex`）结构存在差异，**严禁硬编码假设 `primary` 必定为 5h**：
- 每个窗口对象结构：`{"usedPercent": int, "windowDurationMins": int | None, "resetsAt": int | None}`。
- 必须计算：**`remaining_percent = max(0, min(100, 100 - int(usedPercent)))`**。
- 根据 `windowDurationMins` 识别窗口语义：
  - `240 <= mins <= 360`（典型值 `300`）：归类为 **`5h` 滚动窗口**（标签：`5h`）；
  - `9000 <= mins <= 11520`（典型值 `10080`）：归类为 **`7d` 周额度窗口**（标签：`7d`）；
  - `40000 <= mins <= 46000`（典型值 `43200`）：归类为 **`30d` 月额度窗口**（标签：`30d`）；
  - 其他正整数：若 `< 1440` 格式化为 `{round(mins/60)}h`，否则格式化为 `{round(mins/1440)}d`。
- **兼容 Pro 与 Plus/Team 双形态**：
  - 例如 **Pro 账号**实测 `primary` 为 `windowDurationMins=10080`（7d 周窗口），`secondary=None` -> 此时 `window_5h` 为 `None`，`window_7d` 指向该 `10080` 分钟窗口；
  - 例如 **Plus / Team 账号** `primary` 为 `300` 分钟（5h 窗口），`secondary` 为 `10080` 分钟（7d 窗口） -> 同时填充 `window_5h` 与 `window_7d`。
- 同时解析：
  - `plan_type`（如 `pro`, `plus`, `team`, `free`, `enterprise` 等，展示大写徽章如 `PRO`）；
  - `ordinary_usage_allowed`（`bool | None`，若为 `False` 则标记「触发限流」）；
  - `reset_credits_available`（读取 `result.rateLimitResetCredits.availableCount`，默认 `0`）；
  - `resets_in_human`：将 `resetsAt`（Unix 秒时间戳）与当前时间对比，格式化为中文易读倒计时（如 `2小时14分`、`6天23小时`、`即将重置`）。
- **智能选号健康度评分 (`compute_account_score`)**：
  - 若 `ordinary_usage_allowed is False` 或有效主窗口 `remaining_percent <= 0`，得分为 `0`；
  - 否则综合 `window_5h`（若有，权重 0.65）与 `window_7d`（若有，权重 0.35；若无 `5h` 如 Pro 号则 `window_7d` 权重 1.0 + Pro 套餐加分 `5` 分）计算 `0~105` 分，用于「⚡ 智能切最优号」。

### 4.3 多账号保险箱与原子切换引擎 (`pilot_core/accounts_vault.py`)
1. **自动纳管当前账号 (`sync_current_auth`)**：
   - 读取 `<codex_home>/auth.json`；若存在有效 `tokens.access_token`（或 `OPENAI_API_KEY`），提取唯一键 `account_key`（优先取 `tokens.account_id` 或 JWT payload 中的 ` email + chatgpt_account_id` 哈希前缀，确保同一人多工作区/Team 与 Personal 账号互不覆盖！）；
   - 将完整 `auth.json` 原样保存在 `<state_dir>/profiles/<account_key>.json`，并在 `<state_dir>/vault.json` 维护账号元数据（`account_key`, `label`, `email`, `plan_type`, `workspace_name`, `added_at`, `updated_at`, `last_quota_snapshot`）。
2. **安全原子切换 (`switch_account(target_key, restart_desktop=False)`)**：
   - **第一步（防丢失回存）**：若 `<codex_home>/auth.json` 存在，先调用 `sync_current_auth()` 把当前正在使用的账号最新刷新过的 `auth.json` 保存回其对应的 profile 文件，防止 OAuth `refresh_token` 轮换失效！
   - **第二步（原子写入）**：读取目标 profile 的 `auth.json` 内容，写入 `<codex_home>/auth.json.pilot.<pid>.tmp`，校验 JSON 合法性后调用 `os.replace(tmp_path, auth_path)` 原子覆盖 `<codex_home>/auth.json`。**严禁触碰 `<codex_home>/config.toml`**。
   - **第三步（可选桌面端热重载）**：当 `restart_desktop=True` 时，优雅结束当前用户的 `ChatGPT.exe`（仅限路径包含 `OpenAI.Codex` 的进程）并在 0.8s 后调用 `[codex_exe, "app"]` 重新拉起 Codex 桌面客户端。
3. **导入 / 备注 / 删除 / 隔离新增登录**：
   - `import_auth_file(file_path, label=None)`：校验外部 JSON 文件符合 Codex `auth.json` 结构后归档入库；
   - `set_account_label(target_key, label)`：修改自定义中文备注（如「主力 Pro」「备用号 A」）；
   - `isolated_oauth_login(label=None, timeout_sec=180)`：在独立临时目录 `staging_home` 下调用 `[codex_exe, "login"]`（设置 `CODEX_HOME=staging_home`），登录成功后自动导入生成的 `auth.json` 并清理临时目录。

### 4.4 本地会话与 Token 遥测 (`pilot_core/telemetry.py`)
- 以只读 URI `sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)` 打开 `<codex_home>/state_5.sqlite`（若不存在则优雅返回空统计）：
  - 统计：总项目数、今日活跃主会话数（排除 `source LIKE '%subagent%'`）、近 7 天每日会话活跃计数数组 `daily_counts_7d`（7 个整数，供面板渲染 7 日迷你热力柱）、最近一条活跃会话的模型名（`model`）、推理档位（`reasoning_effort`）及本地累计 `tokens_used`。

### 4.5 PyQt5 顶栏内嵌胶囊条与弹出式多账号驾驶舱 (`pilot_core/ui_widget.py` & `win_dock.py`)
视觉设计需精致现代、深色高对比度毛玻璃质感（致敬 `antigravity-context-viewer`）：
1. **高 DPI 与字体规范**：
   - 创建 `QApplication` 前启用 `Qt.AA_EnableHighDpiScaling` 与 `Qt.AA_UseHighDpiPixmaps`；优先选用 `"Microsoft YaHei UI", "Segoe UI", sans-serif` 中文字体，严禁乱码或文字裁切。
2. **顶栏内嵌胶囊条 (`QuotaPillWindow`)**：
   - 无边框、背景透明、不抢输入焦点（`Qt.FramelessWindowHint | Qt.Tool | Qt.WindowStaysOnTopHint`）；
   - 紧凑圆角胶囊（高度 `32px`，宽度自适应约 `290px~360px`），包含：
     - 彩色套餐徽章（如紫金渐变 `PRO`、蓝青 `PLUS`、靛蓝 `TEAM`）；
     - 活跃账号名称/脱敏邮箱（或自定义备注标签）；
     - 实时额度胶囊指标（若同时有 5h 和 7d 则显示 `5h 88% · 7d 95%` 及迷你双色进度条；若为 Pro 仅 7d 窗口则显示 `7d 余量 99%` + 进度条 + 若有重置券显示 `🎟×1`）；
     - 右侧快捷 `⇄` 切号/展开图标；
   - 点击胶囊任意区域展开/收起下方的 **弹出式多账号额度驾驶舱 (`QuotaCockpitPopup`)**；支持按住拖拽调整偏移量。
3. **弹出式多账号额度驾驶舱 (`QuotaCockpitPopup`)**：
   - 宽度 `440px`，深色圆角面板（背景 `#0F141C`，卡片 `#171F2C`，边框 `#283447`，主文字 `#F1F5F9`，次要文字 `#94A3B8`）：
   - **Header 区**：标题「Codex 多账号与额度驾驶舱」、停靠状态标签（`已内嵌 Codex 顶栏` / `桌面悬浮模式`）、`⟳ 刷新额度` 按钮、`⚡ 最优号` 一键切换按钮；
   - **多账号卡片区（可滚动）**：每张账号卡片清晰展示：
     - 备注名/脱敏邮箱、套餐徽章、`当前活跃` 绿色状态点（或右侧 `切换使用` 蓝色按钮）；
     - 5h 窗口与 7d 周窗口横向圆角进度条（剩余百分比醒目显示，右侧标注 `重置于 X天X小时`；对 Pro 单周窗口优雅显示全宽 7d 周额度条与免费重置券提示）；
   - **本地上下文与遥测底栏**：展示来自 `state_5.sqlite` 的「今日会话数 · 主力模型 · 累计 Token · 7日活跃迷你柱状图」；
   - **底部操作栏**：`+ 官方登录新号`、`导入 auth.json`、`[✓] 切号后自动重启 Codex 界面生效` 复选框。
4. **系统托盘 (`QSystemTrayIcon`)**：
   - 动态生成带当前主窗口剩余百分比数字的托盘图标，右键菜单列出所有账号及其余量百分比，支持一键切换、切换停靠模式与退出。
5. **Win32 顶栏原位停靠 (`win_dock.py`)**：
   - 每 `250ms` 轮询定位 Codex 桌面客户端主窗口（进程名 `ChatGPT` 且路径含 `OpenAI.Codex`，或标题含 `Codex` 的可见非最小化窗口）；
   - 找到时自动将胶囊定位到目标窗口矩形右上角内侧 `(rect.right - pill_width - 165, rect.top + 6)`（避开右上角最小化/最大化/关闭三键）；若当前前台窗口遮挡了 Codex 窗口区域则自动临时取消置顶或隐身，不遮挡用户其他全屏软件；
   - 若本机未打开 Codex 窗口或用户开启 `--floating` 自由悬浮模式，则停靠于屏幕右上角安全位置 `(screen_right - pill_width - 40, 12)`。
6. **离屏高清预览渲染模式 (`--offscreen-preview <output_png>`)**：
   - 当传入 `python cli.py live --offscreen-preview <output_png>` 时，自动设置 `QT_QPA_PLATFORM=offscreen`，使用当前本机真实数据（若只有 1 个真实账号，在预览渲染画布中可附带展示真实活跃账号卡片及完整操作区，不得伪造污染真实 vault 文件！）将「顶栏胶囊条」与展开的「多账号额度驾驶舱面板」上下排版渲染输出为一张高清抗锯齿 2x DPR PNG 图片并退出（返回码 `0`），供自动化视觉审查。

### 4.6 CLI 命令与全局部署器 (`cli.py` & `pilot_core/installer.py`)
`cli.py` 必须支持以下命令且退出码规范（成功返回 `0`）：
- `python cli.py status [--json]`：同步纳管当前账号，输出插件状态、全局安装路径、已保存账号数与当前活跃账号概要。
- `python cli.py quota [--all] [--json]`：通过 `app-server` 实时查询当前（或 `--all` 全部）账号额度并打印清晰对齐的中文表格（或 JSON）。
- `python cli.py import <path> [--label <name>]`：导入外部 `auth.json` 快照。
- `python cli.py switch <key_or_index> [--restart-app] [--json]`：安全原子切换活跃账号（支持传入 `best` 自动切换到评分最高的最优账号）。
- `python cli.py label <key_or_index> <new_label>`：设置账号备注名。
- `python cli.py login [--label <name>]`：隔离目录拉起官方 OAuth 登录新增账号。
- `python cli.py live [--floating] [--offscreen-preview <png_path>]`：启动桌面顶栏内嵌伴生组件（自带单实例 PID 锁防重开）。
- `python cli.py install [--autostart] [--json]`：
  - 将 `cli.py`、`pilot_core/`、`README.md` 完整同步复制到 `%LOCALAPPDATA%\CodexQuotaPilot\live-runtime\`；
  - 自动执行一次 `sync_current_auth()` 将本机当前已登录的 Codex 账号安全纳管进全局保险箱；
  - 在 `%LOCALAPPDATA%\CodexQuotaPilot\` 生成无黑框后台启动脚本 `Start-CodexQuotaPilot.vbs` 与命令行包装器 `codex-pilot.cmd`；
  - 若指定 `--autostart`，在 `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` 写入 `CodexQuotaPilot` 启动项（可通过 `uninstall` 干净移除）。
- `python cli.py uninstall [--json]`：停止运行中的守护进程、移除自启注册表项与 `live-runtime` 目录（默认保留 `state/profiles` 账号备份以防误删，除非显式传 `--purge-accounts`）。

---

## 5. 验收标准
1. 运行 `python -m unittest discover -s tests -p "test_*.py" -v` 全部通过；
2. 运行独立只读裁判脚本 `python tests/judge_acceptance.py` 返回码为 `0` 且输出 `ALL_ACCEPTANCE_CHECKS_PASSED`；
3. 生成离屏 UI 预览图 `preview_cockpit.png`，文字清晰、无重叠截断、中文渲染美观、真实反映配额进度条与多账号控制面板。
