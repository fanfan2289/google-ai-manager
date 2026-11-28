"""Switch the signed-in Antigravity account through Antigravity Tools' own CLI (Windows).

Antigravity Tools (installed separately) ships a CLI inside its executable:
    antigravity-tools.exe current
    antigravity-tools.exe switch <email> --target agy|ide|classic

Credential rotation happens entirely inside that process. This module only passes an email address
and a target name and reads the plain-text result; it never reads, stores or forwards any token.
"""
from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

CREATE_NO_WINDOW = 0x08000000
TARGETS = ("agy", "ide", "classic")
_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,190}\.[A-Za-z]{2,24}$")
_LINE_RE = re.compile(r"^\s*(agy|ide|classic)\s*:\s*(\S+)\s*$", re.I)


def tools_exe() -> Path | None:
    """Antigravity Tools' executable from its per-user (default) or machine-wide install."""
    candidates = []
    for env in ("LOCALAPPDATA", "ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "Antigravity Tools" / "antigravity-tools.exe")
    return next((p for p in candidates if p.is_file()), None)


def _run(args: list[str], timeout: float) -> tuple[int | None, str]:
    exe = tools_exe()
    if exe is None:
        raise FileNotFoundError("未找到 Antigravity Tools（antigravity-tools.exe），请先安装")
    proc = subprocess.run(
        [str(exe), *args], capture_output=True, timeout=timeout, creationflags=CREATE_NO_WINDOW, check=False,
    )
    text = (proc.stdout or b"").decode("utf-8", "replace") + (proc.stderr or b"").decode("utf-8", "replace")
    return proc.returncode, text.strip()


def parse_current(text: str) -> dict[str, str | None]:
    """`current` prints one `<target>: <email|none>` line per client."""
    out: dict[str, str | None] = {t: None for t in TARGETS}
    for line in text.splitlines():
        m = _LINE_RE.match(line)
        if m:
            value = m.group(2)
            out[m.group(1).lower()] = None if value.lower() == "none" else value
    return out


def current() -> dict[str, Any]:
    try:
        _, text = _run(["current"], timeout=20)
    except FileNotFoundError as exc:
        return {"ok": False, "installed": False, "error": str(exc)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "installed": True, "error": "Antigravity Tools 没有响应（超时）"}
    return {"ok": True, "installed": True, "current": parse_current(text)}


def switch(email: str, target: str) -> dict[str, Any]:
    email, target = str(email or "").strip(), str(target or "").strip().lower()
    if not _EMAIL_RE.match(email):
        return {"ok": False, "error": "邮箱格式不正确"}
    if target not in TARGETS:
        return {"ok": False, "error": f"未知的客户端：{target}"}
    try:
        rc, text = _run(["switch", email, "--target", target], timeout=120)
    except FileNotFoundError as exc:
        return {"ok": False, "error": str(exc)}
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "切换超时（120 秒），请在 Antigravity Tools 中确认结果"}
    after = current()
    now = (after.get("current") or {}).get(target)
    switched = bool(now) and now.lower() == email.lower()
    return {"ok": switched, "current": after.get("current"), "returncode": rc,
            "output": text[-800:], "error": "" if switched else "切换后当前账号没有变化，请查看输出后重试"}
