# 参与贡献

感谢你愿意改进 Google AI Manager！这是一个运行在 Windows + WSL2 上的个人工具，会直接操作计费的 Colab
资源和多个 Google 账号，所以贡献规则比一般项目更看重**安全**和**脱敏**。

*English summary: open an issue before large changes; never commit e-mails, tokens, account names or quota
data; keep the anti-ghost-billing guarantees; run the offline tests, the design lint and the secret scan
before opening a PR.*

## 开始之前

- **大改动先开 Issue 讨论**：新功能、新的额度来源、界面结构调整，先说清楚要解决什么问题。
- **产品范围**：只深度跟踪五项 AI Pro 每月额度（Colab CCU、Flow 积分、Cloud 赠金、云盘存储、Antigravity），
  其他权益只放链接；不接受视频生成、模型下载等与额度管理无关的功能。
- 架构与安全约定见 [AGENTS.md](./AGENTS.md)，界面规范见 [DESIGN.md](./DESIGN.md)。

## 开发环境

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
```

安全实测请用**只读后端**（不探测、不开机，不影响正在用的 8765 后端）：

```powershell
wsl.exe -d Ubuntu -e python3 -u scripts/colab_gpu_monitor.py --port 8766 --no-probe
```

> 只读后端与正式后端共用 `logs/active_hold.json`，有锁定中的 GPU 时不要启动它。

## 不可违反的规则

1. **零敏感信息**：不提交邮箱、OAuth 令牌、API Key、账号名、额度数据、`logs/`、`outputs/`、`*.db`。
   测试只用明显的假数据（`pro@example.com`、`AIzaFAKE…`）；截图必须打码。
2. **防幽灵扣费**：探测分配到但不锁定的实例必须在 `finally` 中释放并复核；锁定中的实例必须持久化并由看门狗按时关机。
   不要在自动化测试里创建或关闭真实 Colab 实例。
3. **不碰令牌**：应用只通过官方 `colab` 命令行完成登录与授权，不读取、不保存、不转发任何令牌或 Cookie。
4. **本地接口**：新增接口要走现有的 Host / Origin 校验（`providers/localguard.py`），写操作一律用 POST。

## 提交 PR 前

```powershell
# 离线单元测试（不联网、不需要凭据）
.\.venv-desktop\Scripts\python.exe -m unittest discover -s tests

# 引擎测试（在 WSL 的 colab 环境里运行，模拟 Colab）
wsl.exe -d Ubuntu -e bash -lc '$HOME/.local/share/uv/tools/google-colab-cli/bin/python -m unittest discover -s tests'

# 改了 scripts/monitor_ui.html 时：界面规范检查必须为 0
.\.venv-desktop\Scripts\python.exe scripts\design_lint.py

# 密钥扫描（必须没有输出）
git grep -nIE 'AIza[0-9A-Za-z_-]{30,}|ya29\.|1//0[0-9A-Za-z_-]{20,}|GOCSPX-|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|BEGIN [A-Z ]*PRIVATE KEY|@gmail\.com' -- ':!AGENTS.md' ':!CONTRIBUTING.md'
```

- 提交信息用 `feat:` / `fix:` / `docs:` / `chore:` / `refactor:` 前缀，一个 PR 只做一件事。
- `APP_VERSION`（`scripts/colab_gpu_monitor.py`）与 `EXPECTED_VERSION`（`desktop_app/colab_gpu_tools.py`）必须一致；版本号遵循语义化版本（自 v1.0.0 起），发布时在 `main` 上打 `vX.Y.Z` tag，并在 README 的「版本记录」补一行。
- `.py` / `.sh` 用 LF 换行，`.ps1` / `.bat` 用 CRLF（见 `.gitattributes`）。

## 报告安全问题

请不要开公开 Issue，按 [SECURITY.md](./SECURITY.md) 私下报告。
