# 让 AI 帮你一键安装

如果你在用能操作本机终端的 AI 编程助手（Claude Code、Codex、Antigravity、Cursor Agent 等），
把下面整段提示词复制给它即可。它会先检查、再安装，遇到需要你本人操作的地方（管理员授权、重启、
登录 Google）会停下来问你。

> 提示：AI 只负责装环境。**Google 账号登录永远由你自己在浏览器里完成**，不要把密码、验证码或令牌发给 AI。

---

```text
请帮我在这台 Windows 电脑上安装开源项目 Google AI Manager（https://github.com/fanfan2289/google-ai-manager）。

要求与步骤：
1. 如果当前目录还没有这个项目，先用 git clone 到一个不含空格的路径（例如 D:\apps\google-ai-manager）；
   没有 git 就下载 main 分支的 ZIP 解压。后续命令都在项目根目录执行。
2. 先只做检查，不改任何东西：
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1 -CheckOnly
   把检查结果用一张表告诉我。
3. 再正式安装：
   powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1 -Yes
   - 退出码 0 = 完成；2 = 已发起 WSL 安装，需要我重启电脑并在 Ubuntu 里创建 Linux 用户，
     之后你再运行一次同样的命令；1 = 失败，请根据输出排查。
   - 失败多半是网络问题：访问 Google / PyPI 不通时，先问我本机代理地址（例如 http://127.0.0.1:7890），
     再设置 HTTPS_PROXY / HTTP_PROXY 环境变量后重试。不要自行猜测或修改系统代理。
4. 安装完成后再运行一次 -CheckOnly，确认所有项都是 OK。
5. 告诉我怎么启动（桌面快捷方式 "Google AI Manager"），以及下一步要我自己在应用里
   「账号管理 → 添加账号 → 开始 OAuth 授权」登录 Google。

安全约束（必须遵守）：
- 需要管理员权限、重启电脑、删除文件或修改 WSL 默认用户之前，先征得我同意（脚本会提示时也要先问我）。
- 不要替我登录 Google、不要读取或复制任何 OAuth 令牌 / Cookie / 密码，也不要运行 `colab account login`。
- 不要运行会创建 Colab GPU 实例的命令（例如 Invoke-GAM.ps1 run、抢卡相关接口）。
- 不要修改项目源码；只运行安装脚本和必要的诊断命令。
```

---

## 手动安装（不用 AI）

在项目根目录打开 PowerShell，运行：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
```

| 参数 | 作用 |
|---|---|
| `-CheckOnly` | 只检查环境，不做任何修改 |
| `-SkipWsl` | 只装桌面端，跳过 WSL 后端 |
| `-NoShortcut` | 不创建桌面快捷方式 |
| `-Yes` | 所有确认提示自动选"是"（不会自动重启电脑） |

脚本做的事：检查 Windows / WebView2 → 准备 Python 3.11+ 与 `.venv-desktop` → 检查 WSL2 与 Ubuntu
（缺失时可代为发起 `wsl --install -d Ubuntu`）→ 在 Ubuntu 里运行 `scripts/wsl_setup_env.sh`
安装 uv、google-colab-cli、colab-ext → 创建桌面快捷方式。可重复运行，已完成的步骤会跳过。

注意：`wsl_setup_env.sh` 会在 Ubuntu 里创建用户 `ubuntu` 并把它设为该发行版的默认登录用户
（原有用户和文件不受影响）；脚本执行前会提示确认。
