# Google AI Manager

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](./LICENSE)
![Platform](https://img.shields.io/badge/platform-Windows%2010%2F11%20%2B%20WSL2-0078D6)
![Python](https://img.shields.io/badge/python-3.11%2B-3776AB)
[![Release](https://img.shields.io/github/v/release/fanfan2289/google-ai-manager)](https://github.com/fanfan2289/google-ai-manager/releases)

**One panel for your five monthly Google AI Pro allowances — and Colab GPU grabbing without ghost billing.**

<!-- Screenshot slot: a desensitised overview screenshot, e.g. docs/images/overview.png -->

> **Disclaimer**: Unofficial open-source community tool. Not affiliated with, endorsed by, or sponsored by Google LLC.
>
> [中文说明](./README.md)

**Google AI Manager** is a Windows desktop app (Edge WebView2 + system tray, backend in WSL2) for
**Google AI Pro** users. It gathers the monthly allowances of one or more Google accounts into one
panel and adds Colab GPU grabbing with strict anti-ghost-billing guards.

Current version: **v1.0.0** — the first stable release ([release notes](https://github.com/fanfan2289/google-ai-manager/releases)).
Before 1.0 the app was numbered v2.x internally; those builds were never released separately.

## Features

- **Overview of the five monthly Pro allowances**
  - Colab compute units: balance, burn rate, running VMs.
  - Flow credits: balance, 24 h / 7 d usage, trend chart, estimated Veo clips left (experimental).
  - Google Cloud credits: $300 free-trial status, Developer Program $10/month, per-credit expiry (experimental).
  - Google One storage: usage and breakdown (Drive files / Gmail & Photos / trash).
  - Antigravity: 5-hour and weekly windows for both the Gemini and Claude / GPT model groups, plus the
    subscription tier (FREE / PRO / ULTRA). Read directly from the Cloud Code API after the app's own
    OAuth sign-in; Antigravity Tools is not required. Refreshed concurrently every 10 minutes.
  - A to-do list highlights holds, self-check issues, unclaimed or expiring credits and low balances.
- **Accounts**: one-click OAuth sign-in (the browser login completes through a localhost callback; no
  code to paste), Drive consent, labels and notes, guarded removal, totals across accounts, and
  failover to backup accounts when grabbing GPUs. Accounts that Google asks to verify
  (`VALIDATION_REQUIRED`) show "verification needed" with a link instead of a fake 100 %. The
  Antigravity page also switches the Antigravity Desktop and CLI accounts directly (hot-reloading
  `language_server.exe` with real post-switch verification — zero Antigravity Tools dependency).
- **Colab** (one entry, four sub-tabs): grab & hold GPUs with auto-shutdown; a session manager for every
  billed VM (open in Colab web, terminal, GPU status, files, restart kernel, stop one VM); run a command
  on the held GPU; probe statistics.
- **Anti-ghost-billing**: probe allocations released in `finally` and verified; persisted holds with a
  1-second watchdog; dead-man watchdog for commands; one-click emergency stop.
- Light / dark theme, proxy settings, first-run self-check, About page.

## Quick start (Windows + WSL2)

**One-click installer (recommended).** Clone or download the repo, open PowerShell in its root and run:

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1
```

It checks and prepares Windows / WebView2, Python 3.11+ and the desktop dependencies, WSL2 + Ubuntu, the
WSL backend (uv, google-colab-cli, colab-ext) and a desktop shortcut. It is safe to re-run; `-CheckOnly`
only reports. Using an AI coding agent? Paste the prompt in [docs/INSTALL_WITH_AI.md](./docs/INSTALL_WITH_AI.md)
(the Google sign-in always stays with you).

**Manual install:**

1. Desktop shell (Python 3.11+):
   ```powershell
   py -3.12 -m venv .venv-desktop
   .\.venv-desktop\Scripts\python.exe -m pip install -r requirements-desktop.txt
   ```
2. Backend (WSL2 Ubuntu): `wsl.exe -d Ubuntu -e bash scripts/wsl_setup_env.sh`
3. Start `desktop_app\start.bat` (or make a desktop shortcut to it; `--web` for browser mode on `http://127.0.0.1:8765`).
   Command-line tools: `.\scripts\Invoke-GAM.ps1 stop | status | run | auth | monitor`.
4. **Accounts → Add account → Start OAuth**.
5. Optional: enable Flow / Cloud credit reading in **Settings → Experimental**, then **Connect** on an
   account card and sign in once in the dedicated Edge window.
6. Optional: on the **Antigravity** page, enter an OAuth client (client_id / client_secret) once, then
   authorise each account to read its Antigravity quota.

## Privacy & security

- Colab / Drive credentials stay with `google-colab-cli` / `colab-ext` in WSL (`0600`); the app never handles them.
- Antigravity uses the app's own OAuth: the client config and per-account tokens live only in
  `~/.google-ai-manager/antigravity_oauth.json` and `antigravity_accounts.json` (`0600`), are used only to
  query quota, and are never logged or committed.
- Flow and Cloud credits are read inside a dedicated per-account browser page; only numbers and states
  leave it. Unofficial and off by default.
- App settings, notes and history live in `~/.google-ai-manager/` (`0700` / `0600`), never in the repo.
- The local API listens on `127.0.0.1` only, accepts loopback `Host` headers only (DNS-rebinding guard)
  and refuses cross-origin requests. Report vulnerabilities privately as described in [SECURITY.md](./SECURITY.md).

## Development

```powershell
.\.venv-desktop\Scripts\python.exe -m unittest discover -s tests
wsl.exe -d Ubuntu -e bash -lc '$HOME/.local/share/uv/tools/google-colab-cli/bin/python -m unittest discover -s tests'
wsl.exe -d Ubuntu -e python3 -u scripts/colab_gpu_monitor.py --port 8766 --no-probe   # safe read-only backend
```

See [AGENTS.md](./AGENTS.md) for architecture and safety invariants, [DESIGN.md](./DESIGN.md) for the UI spec and
[CONTRIBUTING.md](./CONTRIBUTING.md) before opening a pull request. Licensed under MIT.
The bundled UI fonts [Geist / Geist Mono](https://github.com/vercel/geist-font) (Vercel) are under the SIL Open Font License 1.1, see [scripts/static/geist-OFL.txt](./scripts/static/geist-OFL.txt).
