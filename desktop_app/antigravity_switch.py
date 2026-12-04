"""Standalone Antigravity account switcher (Windows, zero Antigravity Tools dependency).

Reuses the OAuth tokens already authorized inside Google AI Manager
(`~/.google-ai-manager/antigravity_accounts.json`, refreshed on demand via
`providers.antigravity export-cred`), writes the standard Antigravity 2.x client
credentials to Windows Credential Manager (`gemini:antigravity`) and `~/.gemini/`,
triggers a hot-switch of `language_server.exe` (with full-restart fallback if the
supervisor does not respawn it), and verifies the live desktop state via process PIDs,
`app_storage.json` (`agy.onboarding.lastLoginUsername`), and `main.log` (`[AuthBootstrap]`).

Security invariants:
  * Tokens never pass through HTTP `/api/*`, `monitor_ui.html`, JSBridge return values, or logs.
  * Only non-secret status fields (emails, booleans, reason codes) are returned to callers.
"""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

PROJECT_DIR = Path(__file__).resolve().parent.parent

CREATE_NO_WINDOW = 0x08000000
DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

TARGETS = ("agy", "classic")
KEYRING_TARGET = "gemini:antigravity"
KEYRING_USER = "antigravity"
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
OAUTH_CREDS_SCOPE = (
    "https://www.googleapis.com/auth/userinfo.email openid "
    "https://www.googleapis.com/auth/cloud-platform "
    "https://www.googleapis.com/auth/userinfo.profile"
)

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_AUTH_BOOTSTRAP_RE = re.compile(r"\[AuthBootstrap\]\s+Loading Hub window URL:\s*(\S+)")
_RELOAD_LOG_RE = re.compile(
    r"(?:Spawning:[^\r\n]*language_server|\[Auto-Restart\]\s+Port changed|Starting app\s*\()",
    re.I,
)

HOT_SWITCH_REASSERT_DELAY = 0.25
VERIFY_POLL_SECONDS = 7.0
VERIFY_POLL_INTERVAL = 0.35
FULL_RESTART_POLL_SECONDS = 10.0


def _antigravity_data_dir() -> Path | None:
    appdata = os.environ.get("APPDATA")
    return (Path(appdata) / "Antigravity") if appdata else None


def _gemini_dir() -> Path:
    return Path.home() / ".gemini"


def _to_wsl_path(win_path: Path) -> str:
    drive = win_path.drive.rstrip(":").lower()
    rest = win_path.as_posix().split(":", 1)[-1]
    return f"/mnt/{drive}{rest}"


def _find_antigravity_exe() -> Path | None:
    """Locate Antigravity Desktop executable for full-restart fallback."""
    candidates = []
    for env, rel in (
        ("LOCALAPPDATA", Path("Programs") / "antigravity" / "Antigravity.exe"),
        ("ProgramFiles", Path("Antigravity") / "Antigravity.exe"),
        ("ProgramFiles(x86)", Path("Antigravity") / "Antigravity.exe"),
    ):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / rel)
    return next((p for p in candidates if p.is_file()), None)


# --------------------------------------------------------------------------- Win32 process helpers
def _list_process_pids(names: tuple[str, ...]) -> dict[str, set[int]]:
    """Return `{lowercase_image_name: {pid, ...}}` via Toolhelp32 on Windows (no subprocess)."""
    targets = {n.lower() for n in names}
    out: dict[str, set[int]] = {n: set() for n in targets}
    if os.name != "nt":
        return out
    try:
        import ctypes.wintypes as wt

        TH32CS_SNAPPROCESS = 0x00000002
        INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wt.DWORD),
                ("cntUsage", wt.DWORD),
                ("th32ProcessID", wt.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wt.DWORD),
                ("cntThreads", wt.DWORD),
                ("th32ParentProcessID", wt.DWORD),
                ("pcPriClassBase", wt.LONG),
                ("dwFlags", wt.DWORD),
                ("szExeFile", wt.WCHAR * 260),
            ]

        k32 = ctypes.windll.kernel32
        k32.CreateToolhelp32Snapshot.restype = wt.HANDLE
        k32.CreateToolhelp32Snapshot.argtypes = [wt.DWORD, wt.DWORD]
        k32.CloseHandle.argtypes = [wt.HANDLE]
        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or snap == INVALID_HANDLE_VALUE:
            return out
        try:
            pe = PROCESSENTRY32W()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
            if k32.Process32FirstW(snap, ctypes.byref(pe)):
                while True:
                    img = pe.szExeFile.lower()
                    if img in targets:
                        out[img].add(int(pe.th32ProcessID))
                    if not k32.Process32NextW(snap, ctypes.byref(pe)):
                        break
        finally:
            k32.CloseHandle(snap)
    except Exception:
        return out
    return out


def _terminate_pids(pids: set[int]) -> int:
    """Terminate exact PIDs on Windows via Win32 TerminateProcess (never kills unrelated apps)."""
    if os.name != "nt" or not pids:
        return 0
    import ctypes.wintypes as wt

    PROCESS_TERMINATE = 0x0001
    k32 = ctypes.windll.kernel32
    k32.OpenProcess.argtypes = [wt.DWORD, wt.BOOL, wt.DWORD]
    k32.OpenProcess.restype = wt.HANDLE
    k32.TerminateProcess.argtypes = [wt.HANDLE, wt.UINT]
    k32.TerminateProcess.restype = wt.BOOL
    k32.CloseHandle.argtypes = [wt.HANDLE]

    killed = 0
    for pid in sorted(pids):
        if pid <= 0:
            continue
        handle = k32.OpenProcess(PROCESS_TERMINATE, False, int(pid))
        if not handle:
            continue
        try:
            if k32.TerminateProcess(handle, 1):
                killed += 1
        finally:
            k32.CloseHandle(handle)
    return killed


def _launch_antigravity(exe: Path) -> bool:
    if os.name != "nt" or not exe.is_file():
        return False
    try:
        subprocess.Popen(
            [str(exe)],
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )
        return True
    except OSError:
        return False


# --------------------------------------------------------------------------- Win32 Credential Manager
def _credential_struct_class() -> type:
    import ctypes.wintypes as wt

    class CREDENTIALW(ctypes.Structure):
        _fields_ = [
            ("Flags", wt.DWORD),
            ("Type", wt.DWORD),
            ("TargetName", wt.LPWSTR),
            ("Comment", wt.LPWSTR),
            ("LastWritten", wt.FILETIME),
            ("CredentialBlobSize", wt.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
            ("Persist", wt.DWORD),
            ("AttributeCount", wt.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wt.LPWSTR),
            ("UserName", wt.LPWSTR),
        ]

    return CREDENTIALW


def _extract_email_from_cred_blob(raw: bytes) -> str | None:
    """Extract only the non-secret `id_token_email` from a credential JSON blob."""
    for enc in ("utf-8", "utf-16-le"):
        try:
            data = json.loads(raw.decode(enc))
        except Exception:
            continue
        if isinstance(data, dict):
            em = str(data.get("id_token_email") or data.get("email") or "").strip()
            if _EMAIL_RE.match(em):
                return em
        break
    return None


def read_keyring_email(target_name: str = KEYRING_TARGET) -> str | None:
    """Read only the non-secret email label stored in Windows Credential Manager."""
    if os.name != "nt":
        return None
    try:
        import ctypes.wintypes as wt

        CREDENTIALW = _credential_struct_class()
        adv = ctypes.windll.advapi32
        adv.CredReadW.argtypes = [wt.LPCWSTR, wt.DWORD, wt.DWORD, ctypes.POINTER(ctypes.POINTER(CREDENTIALW))]
        adv.CredReadW.restype = wt.BOOL
        adv.CredFree.argtypes = [ctypes.c_void_p]

        pcred = ctypes.POINTER(CREDENTIALW)()
        if not adv.CredReadW(target_name, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)):
            return None
        try:
            c = pcred.contents
            blob = bytes(c.CredentialBlob[: c.CredentialBlobSize])
            return _extract_email_from_cred_blob(blob)
        finally:
            adv.CredFree(pcred)
    except Exception:
        return None


def write_windows_credential(target_name: str, username: str, secret_utf8: bytes) -> None:
    """Write a UTF-8 credential blob into Windows Credential Manager (`CredWriteW`)."""
    if os.name != "nt":
        return
    import ctypes.wintypes as wt

    if len(secret_utf8) > 2560:
        raise ValueError(f"凭据体积过大（{len(secret_utf8)} 字节，超过 Windows 凭据管理器上限）")

    CREDENTIALW = _credential_struct_class()
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), wt.DWORD]
    adv.CredWriteW.restype = wt.BOOL

    buf = (ctypes.c_ubyte * len(secret_utf8)).from_buffer_copy(secret_utf8)
    cred = CREDENTIALW()
    cred.Flags = 0
    cred.Type = CRED_TYPE_GENERIC
    cred.TargetName = target_name
    cred.Comment = None
    cred.CredentialBlobSize = len(secret_utf8)
    cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
    cred.Persist = CRED_PERSIST_LOCAL_MACHINE
    cred.AttributeCount = 0
    cred.Attributes = None
    cred.TargetAlias = None
    cred.UserName = username

    if not adv.CredWriteW(ctypes.byref(cred), 0):
        err = ctypes.get_last_error()
        raise OSError(f"写入 Windows 凭据管理器失败（错误码 {err}）")


# --------------------------------------------------------------------------- Credential payload builders
def build_jetski_payload(cred: dict[str, Any], *, now_ts: float | None = None) -> dict[str, Any]:
    """Build the Antigravity 2.x (`gemini:antigravity` / `jetski-standalone-oauth-token`) JSON payload."""
    email = str(cred.get("email") or "").strip()
    access = str(cred.get("access_token") or "").strip()
    refresh = str(cred.get("refresh_token") or "").strip()
    if not _EMAIL_RE.match(email) or not access or not refresh:
        raise ValueError("凭据缺少有效邮箱或 OAuth 令牌")
    now = time.time() if now_ts is None else float(now_ts)
    expiry_ts = int(float(cred.get("expiry_ts") or (now + 3600)))
    expiry_iso = dt.datetime.fromtimestamp(expiry_ts, tz=dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000000Z")
    expires_in = max(60, int(expiry_ts - now))
    payload: dict[str, Any] = {
        "token": {
            "access_token": access,
            "token_type": str(cred.get("token_type") or "Bearer"),
            "refresh_token": refresh,
            "expiry": expiry_iso,
            "expires_in": expires_in,
        },
        "auth_method": "consumer",
        "id_token_email": email,
    }
    id_token = str(cred.get("id_token") or "").strip()
    if id_token:
        payload["id_token"] = id_token
    return payload


def build_oauth_creds_payload(cred: dict[str, Any]) -> dict[str, Any]:
    """Build the `~/.gemini/oauth_creds.json` fallback credential payload."""
    access = str(cred.get("access_token") or "").strip()
    refresh = str(cred.get("refresh_token") or "").strip()
    if not access or not refresh:
        raise ValueError("凭据缺少 OAuth 令牌")
    expiry_ts = int(float(cred.get("expiry_ts") or (time.time() + 3600)))
    payload: dict[str, Any] = {
        "access_token": access,
        "refresh_token": refresh,
        "token_type": str(cred.get("token_type") or "Bearer"),
        "expiry_date": expiry_ts * 1000,
        "scope": OAUTH_CREDS_SCOPE,
    }
    id_token = str(cred.get("id_token") or "").strip()
    if id_token:
        payload["id_token"] = id_token
    return payload


def build_google_accounts_payload(email: str, existing: dict[str, Any] | None = None) -> dict[str, Any]:
    """Update `~/.gemini/google_accounts.json` while preserving prior emails in `old`."""
    old_list: list[str] = []
    seen = {email.lower()}
    if isinstance(existing, dict):
        prev_active = str(existing.get("active") or "").strip()
        candidates = ([prev_active] if prev_active else []) + [
            str(x or "").strip() for x in (existing.get("old") or []) if isinstance(x, str)
        ]
        for item in candidates:
            if _EMAIL_RE.match(item) and item.lower() not in seen:
                seen.add(item.lower())
                old_list.append(item)
                if len(old_list) >= 20:
                    break
    return {"active": email, "old": old_list}


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _read_json_email(path: Path, key: str = "id_token_email") -> str | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    val = str(data.get(key) or "").strip()
    return val if _EMAIL_RE.match(val) else None


def _apply_credentials(cred: dict[str, Any], target: str, *, gemini_dir: Path | None = None) -> None:
    """Write credentials for `classic` (Antigravity Desktop 2.x) or `agy` (Antigravity CLI)."""
    gdir = _gemini_dir() if gemini_dir is None else gemini_dir
    jetski = build_jetski_payload(cred)
    oauth_creds = build_oauth_creds_payload(cred)
    email = jetski["id_token_email"]

    accounts_path = gdir / "google_accounts.json"
    existing_accts: dict[str, Any] | None = None
    try:
        existing_accts = json.loads(accounts_path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        existing_accts = None

    if target == "classic":
        # Compact UTF-8 JSON keeps the blob well under Windows Credential Manager's 2560-byte cap.
        blob = json.dumps(jetski, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
        write_windows_credential(KEYRING_TARGET, KEYRING_USER, blob)
        _write_json_atomic(gdir / "jetski-standalone-oauth-token", jetski)
        _write_json_atomic(gdir / "oauth_creds.json", oauth_creds)
        _write_json_atomic(accounts_path, build_google_accounts_payload(email, existing_accts))
    elif target == "agy":
        _write_json_atomic(gdir / "antigravity-cli" / "antigravity-oauth-token", jetski)
        _write_json_atomic(gdir / "oauth_creds.json", oauth_creds)
        _write_json_atomic(accounts_path, build_google_accounts_payload(email, existing_accts))
    else:
        raise ValueError(f"不支持的客户端目标：{target}")


# --------------------------------------------------------------------------- Credential loader (local or WSL)
def _local_store_exists() -> bool:
    raw = os.environ.get("GAM_HOME")
    home = Path(raw).expanduser() if raw else (Path.home() / ".google-ai-manager")
    return (home / "antigravity_accounts.json").is_file()


def _fetch_credentials(email: str) -> dict[str, Any]:
    """Fetch fresh OAuth credentials from Google AI Manager's private store (local or WSL)."""
    if _local_store_exists() or os.name != "nt":
        if str(PROJECT_DIR) not in sys.path:
            sys.path.insert(0, str(PROJECT_DIR))
        from providers import antigravity as ag_mod
        from providers import netcfg

        try:
            netcfg.apply_proxy_env()
        except Exception:
            pass
        return ag_mod.AntigravityProvider().export_fresh_credentials(email)

    wsl_proj = _to_wsl_path(PROJECT_DIR)
    env = dict(os.environ)
    env["WSL_UTF8"] = "1"
    proc = subprocess.run(
        [
            "wsl.exe",
            "-d",
            "Ubuntu",
            "-e",
            "bash",
            "-lc",
            'cd "$1" && exec python3 -m providers.antigravity export-cred "$2"',
            "--",
            wsl_proj,
            email,
        ],
        capture_output=True,
        timeout=35,
        creationflags=CREATE_NO_WINDOW,
        stdin=subprocess.DEVNULL,
        env=env,
        check=False,
    )
    stdout = (proc.stdout or b"").decode("utf-8", "replace").strip()
    stderr = (proc.stderr or b"").decode("utf-8", "replace").strip()
    payload: dict[str, Any] | None = None
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                payload = json.loads(line)
                break
            except ValueError:
                pass
    if isinstance(payload, dict) and payload.get("ok") and isinstance(payload.get("cred"), dict):
        return payload["cred"]
    err = (payload or {}).get("error") if isinstance(payload, dict) else ""
    if not err:
        err = stderr[-300:] or f"无法从本地账号库获取 {email} 的授权凭据（退出码 {proc.returncode}）"
    raise RuntimeError(str(err))


# --------------------------------------------------------------------------- Live Antigravity Desktop inspection
def read_desktop_login_email(path: Path | None = None) -> tuple[str | None, float | None]:
    """Read only the non-secret `agy.onboarding.lastLoginUsername` from Antigravity's app_storage.json."""
    if path is None:
        base = _antigravity_data_dir()
        if base is None:
            return None, None
        path = base / "app_storage.json"
    try:
        st = path.stat()
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None, None
    if not isinstance(data, dict):
        return None, st.st_mtime
    raw = str(data.get("agy.onboarding.lastLoginUsername") or "").strip()
    return (raw if _EMAIL_RE.match(raw) else None), st.st_mtime


def _read_log_tail(
    path: Path | None = None,
    offset: int | None = None,
    max_bytes: int = 65536,
) -> tuple[str, int]:
    """Read the end of Antigravity Desktop's `main.log` (or bytes appended since `offset`)."""
    if path is None:
        base = _antigravity_data_dir()
        if base is None:
            return "", 0
        path = base / "logs" / "main.log"
    try:
        size = path.stat().st_size
        with path.open("rb") as fh:
            if offset is None:
                start = max(0, size - max_bytes)
            else:
                start = 0 if size < offset else offset
                if size - start > max_bytes:
                    start = size - max_bytes
            fh.seek(start)
            raw = fh.read(max_bytes)
        return raw.decode("utf-8", "replace"), size
    except OSError:
        return "", 0


def parse_auth_bootstrap(log_text: str) -> str | None:
    """Return 'onboarding' if the latest AuthBootstrap URL bounced to login, 'hub' otherwise, or None."""
    matches = _AUTH_BOOTSTRAP_RE.findall(log_text or "")
    if not matches:
        return None
    url = matches[-1].lower()
    if "/onboarding" in url and "login=true" in url:
        return "onboarding"
    return "hub"


def log_shows_reload(log_text: str) -> bool:
    return bool(_RELOAD_LOG_RE.search(log_text or ""))


def _desktop_snapshot() -> dict[str, Any]:
    pids = _list_process_pids(("antigravity.exe", "language_server.exe"))
    ag_pids = pids.get("antigravity.exe", set())
    ls_pids = pids.get("language_server.exe", set())
    desktop_running = bool(ag_pids)
    desktop_email, storage_mtime = read_desktop_login_email()
    tail, log_size = _read_log_tail()
    bootstrap = parse_auth_bootstrap(tail)
    desktop_logged_out = desktop_running and bootstrap == "onboarding"
    return {
        "ag_pids": ag_pids,
        "ls_pids": ls_pids,
        "desktop_running": desktop_running,
        "desktop_email": desktop_email,
        "storage_mtime": storage_mtime,
        "log_size": log_size,
        "bootstrap": bootstrap,
        "desktop_logged_out": desktop_logged_out,
    }


def _read_stored_emails(gemini_dir: Path | None = None) -> tuple[str | None, str | None]:
    """Return `(desktop_cred_email, cli_cred_email)` from system Keyring and `~/.gemini/` (no tokens)."""
    gdir = _gemini_dir() if gemini_dir is None else gemini_dir
    desktop_cred = (
        read_keyring_email(KEYRING_TARGET)
        or _read_json_email(gdir / "jetski-standalone-oauth-token", "id_token_email")
        or _read_json_email(gdir / "google_accounts.json", "active")
    )
    cli_cred = _read_json_email(gdir / "antigravity-cli" / "antigravity-oauth-token", "id_token_email")
    return desktop_cred, cli_cred


def current() -> dict[str, Any]:
    """Report the active Antigravity Desktop and CLI accounts directly (no Antigravity Tools needed)."""
    ds = _desktop_snapshot()
    cred_email, cli_email = _read_stored_emails()
    desktop_running = ds["desktop_running"]
    desktop_actual = ds["desktop_email"]
    desktop_logged_out = ds["desktop_logged_out"]

    if desktop_running:
        if desktop_logged_out:
            classic_email = None
        else:
            classic_email = desktop_actual or cred_email
    else:
        classic_email = cred_email or desktop_actual

    classic_mismatch = bool(
        desktop_running
        and cred_email
        and (
            desktop_logged_out
            or (desktop_actual and desktop_actual.lower() != cred_email.lower())
        )
    )

    return {
        "ok": True,
        "installed": True,
        "standalone": True,
        "current": {"classic": classic_email, "agy": cli_email},
        "desktop_running": desktop_running,
        "desktop_actual": desktop_actual,
        "desktop_logged_out": desktop_logged_out,
        "cred_email": cred_email,
        "classic_mismatch": classic_mismatch,
    }


def _verify_desktop_reload(
    email: str,
    before: dict[str, Any],
    started_at: float,
    *,
    poll_seconds: float = VERIFY_POLL_SECONDS,
) -> dict[str, Any]:
    """Wait for Antigravity Desktop to respawn `language_server.exe` (or restart) and check auth result."""
    deadline = time.monotonic() + poll_seconds
    reloaded = False
    bootstrap: str | None = None
    actual_email: str | None = before.get("desktop_email")
    storage_mtime: float | None = before.get("storage_mtime")

    while True:
        new_log, _ = _read_log_tail(offset=before["log_size"])
        now_pids = _list_process_pids(("antigravity.exe", "language_server.exe"))
        new_ls = now_pids.get("language_server.exe", set()) - before["ls_pids"]
        new_ag = now_pids.get("antigravity.exe", set()) - before["ag_pids"]
        reloaded = reloaded or bool(new_ls) or bool(new_ag) or log_shows_reload(new_log)
        bootstrap = parse_auth_bootstrap(new_log)
        actual_email, storage_mtime = read_desktop_login_email()

        if reloaded and bootstrap == "onboarding":
            break
        if reloaded and bootstrap == "hub" and (
            actual_email is None or actual_email.lower() == email.lower()
        ):
            break
        if time.monotonic() >= deadline:
            break
        time.sleep(VERIFY_POLL_INTERVAL)

    if bootstrap == "onboarding":
        return {
            "ok": False,
            "reloaded": True,
            "reason": "auth_rejected",
            "error": (
                "Antigravity 桌面版已重载，但目标账号登录被拒并退回到登录页"
                "（该账号可能受 Google 验证限制，或本机配置的 OAuth 客户端与 Antigravity 桌面版不一致）"
            ),
        }

    if not reloaded:
        return {
            "ok": False,
            "reloaded": False,
            "reason": "client_not_reloaded",
            "error": "新凭据已写入，但运行中的 Antigravity 桌面版未能在预期时间内完成重载，请手动重启 Antigravity 桌面版。",
        }

    if (
        actual_email
        and actual_email.lower() != email.lower()
        and storage_mtime is not None
        and storage_mtime >= started_at
    ):
        return {
            "ok": False,
            "reloaded": True,
            "reason": "account_mismatch",
            "error": (
                f"Antigravity 桌面版重载后仍停留在 {actual_email}，未能切换到 {email}"
                "（目标账号可能受 Google 限制或凭据异常）"
            ),
        }

    return {"ok": True, "reloaded": True, "reason": ""}


def switch(email: str, target: str) -> dict[str, Any]:
    """Switch Antigravity Desktop (`classic`) or CLI (`agy`) without Antigravity Tools."""
    email, target = str(email or "").strip(), str(target or "").strip().lower()
    if not _EMAIL_RE.match(email):
        return {"ok": False, "reason": "invalid_input", "error": "邮箱格式不正确"}
    if target == "ide":
        return {
            "ok": False,
            "reason": "unsupported_target",
            "error": "独立切换暂不支持旧版 Antigravity IDE (VS Code)，请使用桌面版或 CLI",
        }
    if target not in TARGETS:
        return {"ok": False, "reason": "invalid_input", "error": f"未知的客户端：{target}"}

    before = _desktop_snapshot() if target == "classic" else None
    started_at = time.time()

    try:
        cred = _fetch_credentials(email)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "reason": "cred_unavailable",
            "current": current().get("current"),
            "error": str(exc),
        }

    try:
        _apply_credentials(cred, target)
    except Exception as exc:  # noqa: BLE001
        return {
            "ok": False,
            "reason": "write_failed",
            "current": current().get("current"),
            "error": f"写入本机凭据失败：{exc}",
        }

    if target == "agy":
        after = current()
        return {
            "ok": True,
            "reason": "",
            "mode": "cli_files",
            "current": after.get("current"),
            "error": "",
        }

    # target == "classic"
    if before and before["desktop_running"]:
        if before["ls_pids"]:
            _terminate_pids(before["ls_pids"])
            if HOT_SWITCH_REASSERT_DELAY > 0:
                time.sleep(HOT_SWITCH_REASSERT_DELAY)
            try:
                _apply_credentials(cred, "classic")
            except Exception:
                pass  # pre-kill write is already in place
            verdict = _verify_desktop_reload(email, before, started_at, poll_seconds=VERIFY_POLL_SECONDS)
            mode = "hot_switch"
        else:
            verdict = {"ok": False, "reloaded": False, "reason": "client_not_reloaded", "error": ""}
            mode = "full_restart"

        # If hot-switch did not respawn language_server (e.g. Electron supervisor hit its 3/3 cap),
        # fall back to a clean restart of Antigravity Desktop so the window is not left stranded.
        if not verdict["ok"] and verdict.get("reason") == "client_not_reloaded":
            exe = _find_antigravity_exe()
            if exe is not None:
                restart_before = _desktop_snapshot()
                _terminate_pids(restart_before["ag_pids"] | restart_before["ls_pids"])
                if HOT_SWITCH_REASSERT_DELAY > 0:
                    time.sleep(max(0.5, HOT_SWITCH_REASSERT_DELAY))
                try:
                    _apply_credentials(cred, "classic")
                except Exception:
                    pass
                if _launch_antigravity(exe):
                    mode = "full_restart"
                    verdict = _verify_desktop_reload(
                        email, restart_before, time.time(), poll_seconds=FULL_RESTART_POLL_SECONDS
                    )

        after = current()
        if not verdict["ok"]:
            return {
                "ok": False,
                "reason": verdict["reason"],
                "mode": mode,
                "current": after.get("current"),
                "error": verdict["error"],
            }
        return {
            "ok": True,
            "reason": "",
            "mode": mode,
            "current": after.get("current"),
            "error": "",
        }

    after = current()
    return {
        "ok": True,
        "reason": "",
        "mode": "offline_write",
        "current": after.get("current"),
        "error": "",
    }
