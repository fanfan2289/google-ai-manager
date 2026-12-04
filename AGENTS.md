# AGENTS.md — Google AI Manager Collaboration Guide

This repository (`google-ai-manager`) is collaboratively developed by multiple AI coding agents (e.g., Claude Code and Antigravity) and the repository owner. Follow these conventions to keep changes consistent, safe, and free of credential leaks.

## 1. Architecture Overview

- **Windows Desktop Shell (`desktop_app/colab_gpu_tools.py`)**
  - Native Edge WebView2 window (`pywebview`) + System Tray (`pystray`) + single-instance Win32 mutex.
  - Spawns and monitors the WSL2 backend daemon (`scripts/colab_gpu_monitor.py`) via `wsl.exe` with `CREATE_NO_WINDOW`.
  - **Windows GUI rule**: `webview.start(func=...)` runs `func` on a background thread; never mutate WinForms controls directly off the UI thread—use thread-safe Win32 messages (e.g., `SendMessageW` for `WM_SETICON`) or `pywebview` APIs.
  - Keep `js_api` bound to a minimal `JsBridge` wrapper (never expose objects containing `PIL.Image`, `pystray.Icon`, or `threading.Event`).
  - **Antigravity switching** (`desktop_app/antigravity_switch.py`): completely standalone (zero Antigravity Tools dependency). Reuses the user's own OAuth tokens already authorized in `~/.google-ai-manager/antigravity_accounts.json` via the desktop-only `python3 -m providers.antigravity export-cred <email>` helper (tokens never pass through HTTP `/api/*`, `monitor_ui.html`, JSBridge return values, or logs), writes Windows Credential Manager (`gemini:antigravity`) + `~/.gemini/` files (`jetski-standalone-oauth-token`, `oauth_creds.json`, `google_accounts.json`, `antigravity-cli/antigravity-oauth-token`), hot-restarts `language_server.exe` (falling back to full restart of `Antigravity.exe` if the supervisor does not respawn it), and verifies real reload / `[AuthBootstrap]` (`/onboarding?login=true` rejection detection).
- **Backend Daemon & Anti-Ghost-Billing Core (`scripts/colab_gpu_monitor.py`, `scripts/colab_meter.py`)**
  - Runs inside WSL2 Ubuntu using `google-colab-cli`'s `uv` tool venv (`~/.local/share/uv/tools/google-colab-cli/bin/python`).
  - Serves `scripts/monitor_ui.html`, REST APIs (`/api/health`, `/api/state`, `/api/probe-now`, `/api/grab-now`, `/api/hold/*` incl. `run-command` / `mount-drive`, `/api/job/{log,stop}`, `/api/stop-all`, `/api/shutdown`), and SSE (`/api/events`) on `127.0.0.1:8765`.
  - **Local API guard** (`providers/localguard.py`, pure, offline-tested in `tests/test_localguard.py`): every GET / POST first checks `host_allowed()` — the `Host` header must be `127.0.0.1` / `localhost` / `[::1]` (or an explicit `--host`) on the server's own port, otherwise 403 (blocks DNS rebinding, where `Origin` and `Host` both carry the attacker's domain). POSTs then also go through `cross_origin()`. New endpoints must not bypass either check.
  - **UI rule**: every change to `scripts/monitor_ui.html` follows [DESIGN.md](./DESIGN.md) (type scale, 4px grid, one accent colour, one box level, line-SVG icons, motion) and must pass `scripts/design_lint.py` plus a rendered check on the read-only 8766 backend.
  - Persists probe history in `logs/gpu_monitor.db`, user config in `logs/gpu_monitor_config.json`, and active lock state in `logs/active_hold.json`.
- **Quota Providers (`providers/`)**
  - `base.py`: `QuotaProvider` interface → `ProviderSnapshot` of generic `Metric`s (read-only, never carry tokens). `ProviderHub` (`__init__.py`) caches per (provider, account), serialises refreshes and converts exceptions into `status="error"` snapshots.
  - `colab.py` (CCU / burn rate / live VMs / GPU eligibility), `google_storage.py` (official Drive v3 `about.storageQuota`, reuses the per-account DriveFS refresh token).
  - `netcfg.py`: the single source of truth for proxy settings (`auto` / `manual` / `off`), stored in `~/.google-ai-manager/settings.json` (`0600`). Python code calls `netcfg.apply_proxy_env()`; shell scripts run `eval "$(python3 providers/netcfg.py shell-env)"`. Never hard-code proxy ports elsewhere.
  - `paths.py`: user-private app home `~/.google-ai-manager/` (override with `GAM_HOME`). All user settings / labels / future credentials go here, never into the repo.
  - REST: `GET /api/providers[?account=&refresh=1]`, `GET /api/settings`, `POST /api/settings/proxy`, `POST /api/settings/proxy/test`.
- **Accounts Hub (`providers/accounts_hub.py`)**
  - Reads colab-ext's registry in-process (offline); every write (OAuth `--url-only` / `--code`, DriveFS consent, removal) goes through the public `colab` CLI in a subprocess — the app never handles tokens.
  - "Current account" is the monitor's own `config["account"]` (`None` = follow the CLI's active account). Never call `colab account use` from the app: the CLI's global active account is shared with other tools / older backends.
  - Switching is refused while a hold or cloud job is active and waits for `_probe_lock` (probe cycles bind `(account, State)` once). Removal is refused for the current account, a holding account, or one with live VMs; unverifiable accounts need an explicit second confirmation.
  - Labels / notes / tags / colour: `~/.google-ai-manager/accounts.json` (`0600`).
  - REST: `GET /api/accounts`, `GET /api/accounts/overview[?refresh=1]`, `POST /api/accounts/{add-start,login-start,login-finish,drive-start,drive-finish,use,remove,meta}`. All POSTs reject cross-origin browser requests (`Origin` ≠ `Host`) after the loopback `Host` check.
  - `release_hold()` kills on `hold["account"]`, never on whatever account is configured now.
- **Multi-account safety & failover (M3)**
  - While a GPU is held, `refresh_account_snapshot()` (watchdog 25 s sync, release, post-lock) follows `hold["account"]`; the "VM disappeared externally" check therefore never compares against another account.
  - `emergency_stop_all()` targets hold account + configured account + last probe account by default; `{"all_accounts": true}` covers every profile; `{"accounts": [...]}` an explicit list. The hold record is cleared only when *its* account verifies 0 remaining VMs.
  - Failover (`failover_on`, ordered `failover_accounts`, `min_ccu_threshold`): `choose_probe_account()` (pure, in `accounts_hub.py`) picks the account per probe cycle / grab under `_probe_lock`. 429 / 412 / 401-403 block only that account (`ACCOUNT_BLOCK_SECONDS`); the global back-off applies only when failover is off or every candidate is blocked.
  - Engine tests with mocked Colab: `tests/test_engine_accounts.py` (run with the google-colab-cli venv python in WSL; skipped elsewhere).
- **M4: more providers, benefits center, self-check, task templates**
  - **v2.10 standalone Antigravity quota** (`providers/antigravity_client.py` + `providers/antigravity.py`): zero dependency on Antigravity Manager / Antigravity Tools (clean-room MIT implementation). In-process loopback OAuth (`http://localhost:<port>/oauth-callback` with `aicode`/`cclog`/`experimentsandconfigs`/`cloud-platform` scopes), token refresh with 15-min skew, and direct concurrent Cloud Code API calls (`loadCodeAssist` + `fetchAvailableModels` + `retrieveUserQuotaSummary` in parallel, Daily -> Sandbox). Batch refresh runs concurrently across accounts (`GAM_ANTIGRAVITY_CONCURRENCY`, default 5, clamped 1–20, 0.2s per-worker pacing), skips accounts in 10-min `VALIDATION_REQUIRED` cooldown (bypassed on single-account manual re-check), and a background daemon thread refreshes on startup and every 10 min (disabled under `--no-probe`). OAuth client credentials live only in env (`GAM_ANTIGRAVITY_CLIENT_ID`/`GAM_ANTIGRAVITY_CLIENT_SECRET`) or `~/.google-ai-manager/antigravity_oauth.json` (`0600`); per-account tokens & quota cache live in `~/.google-ai-manager/antigravity_accounts.json` (`0600`) and tokens never leave `providers/antigravity.py`. REST: `GET /api/antigravity[?refresh=1]`, `POST /api/antigravity/{oauth-config,oauth-start,oauth-status,oauth-cancel,oauth-code,refresh,remove}`. Never commit `GOCSPX-` or any OAuth secrets to the repo. (The Gemini CLI provider was removed in v2.5: AI Pro logins moved to Antigravity CLI on 2026-06-18.)
  - `benefits.py`: static Pro catalog + `EXTERNAL_URL_PREFIXES`, which must equal the desktop shell's allow-list (`JsBridge.open_external_url`; a test enforces it).
  - `selfcheck.py` + `MonitorEngine.self_check()` → `GET /api/selfcheck`; `GET /api/benefits`.
- **v2.3: generic runner, no drama-specific code in the app**
  - `remote_runner.py` builds the argv for `scripts/wsl_run_remote.sh` → `POST /api/hold/run-command {command, max_minutes, mount_drive}`. The runner owns session / GPU / account / `--fallback-gpu none` / `--max-minutes` / `--reuse-session`; the user command is passed as the single argv element after `-c` (never through a local shell).
  - `wsl_run_remote.sh` requires `-c`; Drive is mounted only with `--mount-drive` (DriveFS credentials are checked only then).
  - Drive auto-mount after a hold defaults to off (`auto_mount_drive`); `migrate_config()` turns it off once for configs saved before `config_version` 3 and renames the legacy `h3work` session default to `gpuwork`.
  - Colab session manager: `colab_sessions.py` (pure validation + payload) → `GET /api/colab/sessions[?refresh=1]`, `POST /api/colab/session/{stop,url,info,ls,log,download,upload,restart-kernel}`. Every CLI call is `colab -a <registered account> <cmd>` with argv only; session names / remote paths are validated (no leading `-`), the session must be live for that account. `stop` unassigns exactly one endpoint (`colab_meter._terminate_endpoint`); stopping the held GPU goes through `release_hold()`. Downloads land in git-ignored `downloads/<account>/<session>/`. New sessions reuse `POST /api/grab-now` with a mandatory `hold_minutes`, so they are always watchdog-protected. Desktop bridge: `open_session_terminal` (new console with a real shell: first confirms the session in a fresh `GET /api/colab/sessions?refresh=1` because `colab ssh -s` would create a missing session, then `colab ssh -s NAME --rm -i ~/.ssh/gam_colab_ed25519.pub` with an app-owned key generated on first use — never touch the user's own keys; regexes must equal `colab_sessions`; a test enforces it), `choose_upload_file` (pywebview dialog), `open_downloads_folder`.
- **v2.4: Google Flow credits (experimental, `flow_credits_on`, default off)**
  - Reader: `desktop_app/flow_credits.py` (Windows). One dedicated Edge user-data-dir per account under `%LOCALAPPDATA%\GoogleAIManager\flow\<account>`; `login` opens a normal window at flow.google.com, `read` starts it headless with a 127.0.0.1 DevTools port, navigates to flow.google.com and runs `PAGE_SCRIPT` in the page: `WIZ_global_data.SNlM0e` (per-document `at`) → POST `/_/AiSandboxAngularFrontend/data/batchexecute?rpcids=nzlxg` → `[0]` is the balance. The page returns only the balance and an `email_match` flag; never return or log the `at` token, cookies or e-mail. (The old labs.google `/fx/api/auth/session` → aisandbox `/v1/credits` path answers 410 since 2026-10-22.)
  - A browser left running on the profile (Edge background mode) blocks headless launch: `close_profile_browser` closes it gracefully first (so cookies flush), then forcibly. It only ever targets processes whose `--user-data-dir` is the dedicated profile.
  - Desktop: `JsBridge.flow_{status,connect,refresh,disconnect}` + `_flow_loop` (every 30 min when enabled) → `POST /api/flow/report` (numbers only; `providers/flow_credits.validate_report` drops everything else) / `POST /api/flow/forget`; `GET /api/flow`. Backend store `~/.google-ai-manager/flow_credits.json` (0600); provider `flow_credits` feeds the benefits center and account cards.
- **v2.5: Google Cloud credits (experimental, `gcp_credits_on`, default off)**
  - Same dedicated profile, same launch (`flow_credits.read_account(..., gcp=True)`): Developer Program benefits page (`me.developers.google.com/benefits`) → program state; Cloud console `/billing` → billing account ids (the console renders inside shadow roots: use the `DEEP_JS` helpers; readyState may never reach `complete`), then `/billing/<id>/credits[/all]` rows with money amounts. Only `state`, counts and amounts are reported (`POST /api/gcp/report`, `providers/gcp_credits.validate_gcp_report`); billing ids never leave the page. The "active" (claimed) path is untested until a billing account exists.
  - Desktop refresh: Flow every 30 min, Cloud credits every 6 h, one browser launch when both are due.
  - Replacing an older backend: the desktop shell waits until port 8765 is free (the old backend finishes its in-flight probe first).
- **v2.6 UI** (top app bar since v2.7.1 — the sidebar is gone; nav items are `.topnav .nav-item[data-view]`, the five-line summary lives in the `#miniPanel` dropdown of the CCU chip): default view `overview` (five allowance cards from `/api/accounts/overview` + a to-do list built from state, self-check and provider snapshots); nav groups 概览 / Colab 算力 / AI 额度 / 系统; `stats` view merges the heatmap and history (`setStatsTab`); Colab-only controls (`topModePill`, `topNextPill`, `btnProbeNow`, `btnTogglePause`) live in the `dashboard` view's `.colab-bar`. Window title / `APP_TITLE` is "Google AI Manager" (the single-instance mutex name is unchanged).
- **v2.7 one-click OAuth**: `AccountsHub.start_oauth(kind=add|login|drive)` → `POST /api/accounts/oauth-{start,status,cancel,code}`. Colab login runs `scripts/gam_oauth_loopback.py` (colab venv): same Cloud SDK client and scopes as the CLI but redirect `http://localhost:<port>/` (the client accepts loopback, as gcloud does), writes colab-ext's normal pending-login file, listens on 127.0.0.1 (WSL localhost forwarding makes it reachable from the Windows browser), checks `state`, then finishes with the public `colab account login <name> --code` — no token ever passes through the app. Drive uses `colab drive consent --flavor dfs --no-browser` (built-in loopback). "add" registers a temporary `gam-new-*` profile, renames it after the Google e-mail (`derive_account_name`), and removes it if the flow fails or is cancelled. Pasting the address-bar URL (`oauth-code`) finishes through the same pending file.
- **v2.8**: one `colab` nav entry → `COLAB_VIEWS` sub-tabs (`#colabTabs`, last sub-view in localStorage). Flow: `FlowHistory` (`~/.google-ai-manager/flow_history.json`, 90 days, one point per 6 h when unchanged), `usage_stats` (decreases only), `GET /api/flow/history`, `flow_low_threshold` toast on crossing. Cloud: reports carry `trial_state` and a sanitised `credits` list (kind / remaining / original / expires YYYY-MM-DD); `expiring()` → once-a-day toast 14 days before expiry. Drive: UI-only breakdown from `storage_drive / storage_trash / storage_other`. Reminders go through `MonitorEngine._notify` (respects `windows_toast`).
- **Settings / About (v2.9)**: settings panes `.set-pane[data-pane]` + `setSettingsTab()`; `GET /static/<name>.png|svg` serves `scripts/static/` (flat names only, `STATIC_RE`). The column layout needs `min-height: 0` on `.main-area` / `.content-scroll` or long pages cannot scroll to the bottom.
- **Icon (v2.9.1)**: `desktop_app/google_ai_manager.ico` is drawn by `_draw_app_icon()` (quota gauge in `GOOGLE_COLORS` (blue / red / yellow / green) on a white tile, 4x supersampled; the tray adds a status dot). The UI header / About logo is the same shape as inline SVG. Delete the .ico to regenerate it. Taskbar identity: `APP_USER_MODEL_ID` is set for the process and stamped on the main window together with the Relaunch command / icon / name (`_set_window_app_id`), otherwise Windows groups the window under pythonw.exe with the Python icon.
- **UI (v2.9.1)**: Antigravity windows render as bar tiles (`agBars()`: group · window · reset countdown · %); the overview and benefits views share a view-only account picker (`renderViewAccountSwitch()`, `localStorage.gamOvAccount`, `/api/benefits?account=`) that never changes the probe / grab account.
- **Manual-claim kernel keep-alive (v2.9.6)**: `providers/hold_keepalive.py` (pure, offline-tested) + the `manual-keepalive` engine thread. Only `CLAIMED_MANUAL` holds get a `colab -a <hold account> exec -s <hold session>` with `pass` every `manual_keepalive_sec` (default 300, clamped 60–900; `manual_keepalive_on` default true), because Colab reclaims an idle kernel after ~20–25 min even while `nohup` services run. Before each beat the hold's endpoint must be live on the hold account under the hold's session name; it never writes `expires_at_ts`, stops `PROC_TIMEOUT_S` before expiry, and `release_hold()` / `emergency_stop_all()` / `stop()` fence the endpoint (kills an in-flight beat) before killing anything. Failures only log; a lost session is cleared by the watchdog's external-stop check. Not started on a `--no-probe` backend. The hold records `last_keepalive_{ts,iso,ok,detail}`.
- **Themes (v2.8.1)**: `:root[data-theme="light"]` (default) / dark (original palette). Colours go through CSS variables (`--text-strong`, `--text-blue/amber/crimson/emerald`, `--fill-deep`, `--toast-*`, `--log-*`, `--nav-active-*`); do not hard-code hex text colours in new UI. The theme is set before first paint from `localStorage.gamTheme`; `toggleTheme()` switches it.
  - `cloud_workstation/` (ComfyUI drama example) is local-only and git-ignored: never re-add it or any video-generation / model-download scripts to the repo, and never add drama-specific code to the app, backend or desktop shell.

## 2. Non-Negotiable Safety Invariants

1. **Zero Secret / PII Commits**: Never commit emails, OAuth tokens, refresh tokens, API keys, `logs/`, `outputs/`, `*.db`, `active_hold.json`, `gpu_monitor_config.json`, or `.venv-desktop/`. Always check `git status` and `git diff --cached` before committing.
   - Everything pushed to GitHub must be desensitised. API keys (Gemini / AI Studio key pools), per-key RPM / RPD usage and liveness results, account names and e-mails live only under `~/.google-ai-manager/` (`0600`), never in the repo, fixtures, screenshots, logs or Notion. Tests use obviously fake values (`AIzaFAKE…`, `pro@example.com`); the UI and logs show keys masked (last 4 characters only).
   - Run the secret scan in §4 before every push.
2. **Anti-Ghost-Billing**:
   - Any probe allocation NOT intentionally held MUST be unassigned immediately in a `finally` block and verified via `list_assignments()`.
   - Any held VM (`HOLDING` or `CLAIMED_MANUAL`) MUST be persisted to `logs/active_hold.json` and enforced by the independent 1-second `_hold_watchdog_loop()` auto-shutdown timer.
   - Never terminate or disturb pre-existing user Colab VMs during automated testing unless explicitly asked.

## 3. Status & Roadmap

Released **v1.0.0** (first stable release; internal builds before it were numbered v2.0–v2.10.4, which is why section 1 mentions v2.x). Releases are git tags `vX.Y.Z` on `main`; `APP_VERSION` / `EXPECTED_VERSION` must equal the tag without the `v`.

Done (v1.0.0): standalone Antigravity OAuth quota (v2.10), accounts hub with one-click OAuth, failover, provider layer (Colab, storage, Antigravity, Flow, Cloud credits), overview dashboard, Colab session manager, command runner, light/dark themes, settings tabs + About. Product scope: deep-track only the five monthly Pro allowances (Colab CCU, Flow, Cloud credits, storage, Antigravity); other benefits are links only. Do not add drama/model-download features back into the app.

Next:
1. Verify Cloud credit parsing once a billing account / free trial exists (claimed and trial-active pages are untested).
2. Balance-floor auto-stop for Colab; port forwarding from a session to 127.0.0.1.
3. Gemini / AI Studio API key management (never store keys in the repo).
4. Long-term: pure Windows runtime (WSL2 optional) and an installer.

## 4. Quick Verification Commands

```powershell
# Environment check / one-click install (scripts/install.ps1; -CheckOnly never changes anything)
powershell -NoProfile -ExecutionPolicy Bypass -File scripts\install.ps1 -CheckOnly

# Desktop Python syntax check
.\.venv-desktop\Scripts\python.exe -m py_compile desktop_app\colab_gpu_tools.py

# WSL backend syntax check
wsl.exe -d Ubuntu -e bash -lc 'bash -n scripts/wsl_run_remote.sh && $HOME/.local/share/uv/tools/google-colab-cli/bin/python -m py_compile scripts/colab_gpu_monitor.py scripts/colab_meter.py'

# UI design lint (DESIGN.md: type scale, 4px grid, radius, gradients, emoji, transitions; must report 0)
.\.venv-desktop\Scripts\python.exe scripts\design_lint.py

# Offline unit tests (no network / Colab / credentials)
.\.venv-desktop\Scripts\python.exe -m unittest discover -s tests -v

# + engine tests (mocked Colab) inside the google-colab-cli venv
wsl.exe -d Ubuntu -e bash -lc '$HOME/.local/share/uv/tools/google-colab-cli/bin/python -m unittest discover -s tests'

# Secret scan before pushing (must print nothing)
git grep -nIE 'AIza[0-9A-Za-z_-]{30,}|ya29\.|1//0[0-9A-Za-z_-]{20,}|GOCSPX-|sk-[A-Za-z0-9]{20,}|ghp_[A-Za-z0-9]{20,}|BEGIN [A-Z ]*PRIVATE KEY|@gmail\.com' -- ':!AGENTS.md' ':!CONTRIBUTING.md'

# Safe live test: read-only backend on a spare port (never probes or allocates GPUs,
# does not disturb the production backend on 8765). Stop it with POST /api/shutdown.
wsl.exe -d Ubuntu -e python3 -u scripts/colab_gpu_monitor.py --port 8766 --no-probe
```

`APP_VERSION` in `scripts/colab_gpu_monitor.py` and `EXPECTED_VERSION` in `desktop_app/colab_gpu_tools.py` must always match (the desktop app restarts a backend whose version differs).
