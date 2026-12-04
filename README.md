# Google AI Manager

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20%2B%20WSL2-0078D6)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)
[![Release](https://img.shields.io/github/v/release/fanfan2289/google-ai-manager)](https://github.com/fanfan2289/google-ai-manager/releases)

**一个面板管好 Google AI Pro 的五项每月额度，抢 Colab GPU 也不怕"幽灵扣费"。**

<!-- 截图位：放一张打码后的总览页截图，例如 docs/images/overview.png（不要露出邮箱、账号名或余额细节） -->

> **声明**：非官方开源社区工具，与 Google LLC 无关联，也未获其认可或赞助。
>
> [English README](./README.en.md)

**Google AI Manager** 是一款给 **Google AI Pro** 用户用的 Windows 桌面应用（Edge WebView2 + 系统托盘，后端运行在 WSL2）。它把一个或多个 Google 账号每月发放的额度集中到一个面板里，同时提供 Colab GPU 抢卡、锁卡和防扣费保护。

当前版本：**v1.0.0**（首个正式版，[下载与更新说明](https://github.com/fanfan2289/google-ai-manager/releases)）

---

## 它能做什么

### 🏠 总览：AI Pro 五项每月额度
| 额度 | 显示内容 | 数据来源 |
|---|---|---|
| ⚡ **Colab 计算单元** | CCU 余额、实时消耗、运行中的实例 | colab 命令行（官方客户端） |
| 🎬 **Flow 积分** | 余额、近 24 小时 / 7 天用量、余额曲线、还能生成约多少条 Veo 视频 | Flow 网页自身的只读查询（实验性） |
| ☁️ **Google Cloud 赠金** | $300 免费试用状态、开发者计划每月 $10、每笔剩余金额与到期日 | 开发者计划权益页与 Cloud 结算页（实验性） |
| 💾 **云盘存储** | 已用 / 总量、云盘文件 / Gmail 与相册 / 回收站构成 | Drive v3 官方接口 |
| 🛸 **Antigravity（反重力）** | Gemini、Claude / GPT 两组模型的 5 小时与每周剩余、订阅等级（FREE / PRO / ULTRA） | 本工具独立 OAuth 授权后直连 Cloud Code 接口（只读查询，每 10 分钟自动刷新） |

首页下方的「需要处理」会列出：锁卡中的 GPU、环境自检问题、未领取或快到期的赠金、Flow 余额不足、回收站过大等。

### 👤 多账号
- **一键添加 / 重新登录**：点「开始 OAuth 授权」，在默认浏览器里登录 Google 即自动完成，无需复制授权码；账号名按邮箱自动生成。
- 云盘授权同样一键完成；支持显示名称、标签、颜色、备注，以及带保护的删除。
- 多账号额度汇总，账号卡片显示订阅等级徽章；抢卡时主号余额不足、被限流或授权失效会自动切换到备用号。

### 🛸 Antigravity 额度
- 在 Antigravity 页一键授权后即可查看每个账号的额度，**不需要安装 Antigravity Tools**；多账号并发刷新。
- 只在 Antigravity 页授权过的邮箱会标为「仅 Antigravity」；Google 要求账号验证（`VALIDATION_REQUIRED`）时显示「需验证」并给出验证入口，不会显示假的 100%。
- 支持在 Antigravity 页直接一键切换 Antigravity 桌面版（热重载 + 自动兜底重启 + 登录结果实测校验）与 CLI 账号，**完全不依赖 Antigravity Tools**；Google 受限账号自动拦截/提示，不再误报成功。
- 首次使用需在 Antigravity 页填写一次 OAuth 客户端（client_id / client_secret），仅保存在本机私有目录。

### ⚡ Colab 算力（一个入口，四个子页）
- **抢卡与锁卡**：探测 G4 / A100 / H100 / L4 / T4 余量（缺货不扣费），命中后可自动锁卡（默认关闭，只记录不锁卡，需在抢卡页打开）；无人认领到时自动关机。
- **会话管理**：列出所有账号正在计费的实例（本工具锁卡 / 命令行 / 未跟踪），可在 Colab 网页打开、开终端、看 GPU 状态、上传下载文件、重启内核、单独停止、带自动关机的新建会话。
- **运行命令**：在锁定的 GPU 上运行一条命令，结束后自动关机对账。
- **探测统计**：24 小时放卡规律热力图与探测记录。

### 🛡️ 防扣费保护
- 探测命中但不锁卡时，实例在 `finally` 中立即释放并复核为 0。
- 锁卡状态持久化到 `logs/active_hold.json`，由独立的 1 秒看门狗按时关机。
- 运行命令时另有独立的死人开关看门狗，以及 Bash 信号兜底、Windows 侧二次复核。
- Colab 算力页右上角 🛑 一键强杀（在抢卡、会话、运行命令、探测统计各子页都可见；托盘菜单也有）：关闭相关账号下的全部实例（含孤儿实例）并复核。

### 其他
- 浅色 / 深色主题切换；可视化网络代理设置（自动探测 / 手动 / 直连）；首次启动环境自检。
- 设置分为：通用、网络代理、Colab 与防扣费、实验功能、关于。

---

## 快速开始（Windows + WSL2）

### 方式一：一键安装脚本（推荐）

下载或 `git clone` 本仓库，在项目根目录打开 PowerShell：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
```

脚本会依次检查并准备：Windows / WebView2 → Python 3.11+ 与桌面端依赖 → WSL2 + Ubuntu → WSL 后端
（uv、google-colab-cli、colab-ext）→ 桌面快捷方式。可重复运行，已完成的步骤自动跳过；
加 `-CheckOnly` 只检查不修改。装好后双击桌面上的 **Google AI Manager**，在「账号管理 → 添加账号」登录 Google。

### 方式二：让 AI 帮你装

用 Claude Code / Codex / Antigravity 等能操作终端的 AI 助手？把
[docs/INSTALL_WITH_AI.md](./docs/INSTALL_WITH_AI.md) 里的提示词整段复制给它即可（登录 Google 仍由你本人完成）。

### 方式三：手动安装

1. **桌面端**（Windows，Python 3.11+）：
   ```powershell
   py -3.12 -m venv .venv-desktop
   .\.venv-desktop\Scripts\python.exe -m pip install -r requirements-desktop.txt
   ```
2. **后端**（WSL2 Ubuntu）：安装 `uv`、`google-colab-cli` 与 `colab-ext`：
   ```powershell
   wsl.exe -d Ubuntu -e bash scripts/wsl_setup_env.sh
   ```
3. **启动**：双击 `desktop_app\start.bat`，或给它建一个桌面快捷方式（加 `--web` 参数改用浏览器打开 `http://127.0.0.1:8765`）。
4. **添加账号**：打开「👤 账号管理 → 添加账号 → 开始 OAuth 授权」。
5. **可选**：在「设置 → 实验功能」打开 Flow 积分与 Cloud 赠金读取，然后在账号卡片上点「🔗 连接」，在弹出的专用 Edge 窗口里登录一次。
6. **可选**：在「🛸 Antigravity」页填写 OAuth 客户端后点授权，即可读取 Antigravity 额度。

### 命令行入口（可选）
统一用 `.\scripts\Invoke-GAM.ps1 <模式>` 调用：

| 模式 | 作用 |
|---|---|
| `stop` | 强杀所有账号的全部 Colab 实例并复核 |
| `status` | 查看各账号的实例与 CCU 余额 |
| `run -g L4 -c "nvidia-smi"` | 抢一台 GPU 运行一条命令，跑完自动关机 |
| `auth` | 命令行方式登录 Colab 与授权云盘（一般用界面的一键授权即可） |
| `monitor --open` | 只启动后端并用浏览器打开面板 |

---

## 目录结构

```text
google-ai-manager/
├── desktop_app/
│   ├── start.bat               # 启动桌面端（双击或建快捷方式）
│   ├── colab_gpu_tools.py      # Windows 桌面外壳：WebView2 窗口 + 系统托盘 + JS 桥
│   ├── antigravity_switch.py   # 独立切换 Antigravity 桌面版 / CLI 账号（零 Tools 依赖）
│   └── flow_credits.py         # 专用 Edge 配置的网页读取（Flow 积分、Cloud 赠金）
├── scripts/
│   ├── colab_gpu_monitor.py    # 后端：探测、锁卡、看门狗、会话管理、REST + SSE 接口（127.0.0.1:8765）
│   ├── monitor_ui.html         # 前端界面（单文件）
│   ├── colab_meter.py          # CCU 对账、全量强杀、死人开关看门狗
│   ├── gam_oauth_loopback.py   # 一键登录（本机回调）
│   ├── wsl_run_remote.sh       # 在 GPU 上运行命令的通用运行器
│   ├── install.ps1             # 一键安装 / 环境检查
│   ├── design_lint.py          # 界面规范检查（DESIGN.md）
│   ├── wsl_setup_env.sh / wsl_auth.sh / Invoke-GAM.ps1
│   └── static/                 # 字体与关于页图片
├── providers/                  # 额度插件：colab / google_storage / antigravity(+antigravity_client) / flow_credits / gcp_credits
│                               #   accounts_hub(多账号) / colab_sessions / remote_runner / hold_keepalive / benefits
│                               #   selfcheck / localguard(本地接口防护) / netcfg / paths
├── docs/                       # INSTALL_WITH_AI.md 等文档
└── tests/                      # 单元测试
```

---

## 安全与隐私

- **Colab / 云盘令牌**：Google 账号凭据由 colab-ext 保存在 WSL 本机（权限 0600），本工具不接触、不保存这些令牌。一键登录只把一次性授权码交给官方 `colab` 命令行。
- **Antigravity 令牌**：Antigravity 额度使用本工具自己的 OAuth 授权，OAuth 客户端与各账号令牌只保存在本机 `~/.google-ai-manager/`（`antigravity_oauth.json`、`antigravity_accounts.json`，权限 0600），只用于查询额度，不写日志、不进仓库、不发往 Google 以外的地址。
- **网页读取**：Flow 积分与 Cloud 赠金在每个账号专用的 Edge 配置里、在网页内部完成查询，只把数字和状态传回应用；登录状态、Cookie、邮箱、结算账号编号都不离开浏览器页面。这是非官方方式，网页改版可能失效，默认关闭。
- **本地数据**：设置、账号备注、额度历史保存在 `~/.google-ai-manager/`（目录 0700 / 文件 0600）。
- **不进仓库**：`logs/`、`outputs/`、`downloads/`、`*.db`、`active_hold.json`、`gpu_monitor_config.json`、`.venv-desktop/` 均已加入 `.gitignore`。
- 本地接口只监听 `127.0.0.1`，只接受 Host 为本机地址的请求（防 DNS 重绑定），并拒绝跨站请求。
- 发现安全问题请按 [SECURITY.md](./SECURITY.md) 私下报告，不要直接开公开 Issue。

---

## 开发

```powershell
# 单元测试（离线，不访问网络、不需要凭据）
.\.venv-desktop\Scripts\python.exe -m unittest discover -s tests

# 后端引擎测试（模拟 Colab，在 WSL 的 colab 环境里运行）
wsl.exe -d Ubuntu -e bash -lc '$HOME/.local/share/uv/tools/google-colab-cli/bin/python -m unittest discover -s tests'

# 安全实测：在空闲端口启动只读后端（不探测、不开机）
wsl.exe -d Ubuntu -e python3 -u scripts/colab_gpu_monitor.py --port 8766 --no-probe
```

架构说明与开发约定见 [AGENTS.md](./AGENTS.md)，参与贡献请先读 [CONTRIBUTING.md](./CONTRIBUTING.md)。

---

## 版本记录

### v1.0.0（首个正式版）
- 总览五项每月额度：Colab 计算单元、Flow 积分、Google Cloud 赠金、云盘存储、Antigravity
- 多账号一键 OAuth、订阅等级徽章（FREE / PRO / ULTRA）、抢卡失败自动切换备用号
- Antigravity 独立 OAuth 直连额度：两组模型的 5 小时与每周窗口、多账号并发刷新、每 10 分钟自动刷新、账号验证提示
- Colab 抢卡 / 锁卡 / 会话管理 / 运行命令 / 探测统计，Colab 页可直接添加账号
- 防扣费保护：探测即释放并复核、锁卡持久化 + 1 秒看门狗、死人开关、一键强杀
- 一键安装脚本、本地接口防 DNS 重绑定、浅色 / 深色主题、网络代理设置

### 1.0 之前的开发版本

正式版之前，应用内部按 v2.x 编号迭代（以下版本没有单独发布）。

| 版本 | 主要内容 |
|---|---|
| v2.10.4 | 总览 Antigravity 卡片显示两组模型的 5 小时与每周额度；FREE / PRO / ULTRA 徽章；Colab 页增加「添加账号」 |
| v2.10.3 | Antigravity 与总览并发刷新；账号验证冷却；每 10 分钟自动刷新 |
| v2.10.2 | Antigravity 账号验证（VALIDATION_REQUIRED）提示与降级显示；账号同步；卡片溢出修复 |
| v2.10.1 | Antigravity 独立 OAuth，直连 Cloud Code 接口读取额度，不再依赖 Antigravity Tools 缓存 |
| v2.9.6 | 手动使用（CLAIMED_MANUAL）期间每 5 分钟向内核发一次空语句心跳，防止 nohup 后台服务所在的空闲内核被 Colab 提前回收；不延长 120 分钟兜底时间，未认领 / 运行命令中的卡不发；可在 `manual_keepalive_on` / `manual_keepalive_sec` 关闭或调整 |
| v2.9.5 | 顶部导航始终显示文字；环境自检并入设置；左上角改为通用连接状态；Colab 抢卡页控件合并为一行；Antigravity 的 IDE 改称"桌面版" |
| v2.9.4 | 添加账号改为"一个邮箱 = 一个账号"：重复邮箱不再建第二个账号；账号卡片按服务（Colab / 云盘 / Antigravity / 网页读取）分行显示授权状态并可单独补授权 |
| v2.9.3 | 总览汇总所有账号、Antigravity 置顶并显示 5 小时额度；新增 Antigravity 页（IDE / CLI 切换）；账号页精简，全局不再带 Colab 痕迹 |
| v2.9.1 | 界面按 [DESIGN.md](./DESIGN.md) 重做（中性配色、单层卡片、4px 网格、线性图标）；Geist 字体打包到本地，离线可用 |
| v2.9 | 设置分页 + 关于页；修复长页面滚动不到底；清理模型下载与根目录 .bat 等遗留脚本 |
| v2.8 | Colab 合并为一个入口；Flow 余额趋势与提醒；Cloud 免费试用与赠金到期提醒；云盘空间构成；浅色主题 |
| v2.7 | 一键 OAuth 添加 / 登录账号；顶部横向导航 |
| v2.6 | 界面改为额度管理面板（总览首页） |
| v2.5 | Google Cloud 赠金（实验性）；去掉已不适用的 Gemini CLI |
| v2.4 | Google Flow 积分（实验性） |
| v2.3 | Colab 会话管理；去掉短剧专用功能，改为通用的「运行命令」 |
| v2.2 | 多账号中心、自动切换、Pro 权益中心、Antigravity 额度、环境自检 |
| v2.0 | Colab GPU 监控、命中即锁卡、超时自动关机、桌面端与托盘 |

## 路线图
- 余额下限自动停机、实例端口转发到本机
- Gemini / AI Studio API Key 管理与用量
- 纯 Windows 运行（不依赖 WSL2）与安装包

---

## 许可与支持

[MIT License](./LICENSE)。界面字体 [Geist / Geist Mono](https://github.com/vercel/geist-font)（Vercel）随仓库分发，使用 SIL Open Font License 1.1，见 [scripts/static/geist-OFL.txt](./scripts/static/geist-OFL.txt)。觉得有用的话，可以在应用的「设置 → 关于」页面请作者喝杯咖啡。
