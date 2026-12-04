"""Standalone Google Antigravity OAuth & Cloud Code quota API client (stdlib only).

Clean-room MIT implementation so Google AI Manager fetches Antigravity quotas directly with
zero dependency on Antigravity Manager / Antigravity Tools:

  1. OAuth 2.0 loopback sign-in (`http://localhost:<port>/oauth-callback`) requesting the
     Antigravity scopes (`cloud-platform`, `cclog`, `experimentsandconfigs`, `aicode`, etc.).
  2. Token refresh (`oauth2.googleapis.com/token`) with 15-minute skew and transient retry.
  3. Direct quota retrieval against Google Cloud Code internal endpoints (Daily -> Sandbox),
     issuing the three read-only calls concurrently per account:
       * `v1internal:loadCodeAssist`           -> project_id + authoritative subscription tier
       * `v1internal:fetchAvailableModels`     -> 403 / validation check, 3P availability, fallback quota
       * `v1internal:retrieveUserQuotaSummary` -> 5-hour & weekly grouped quota buckets

Security invariants:
  * No OAuth client secret is ever committed to the repository. Load from environment
    (`GAM_ANTIGRAVITY_CLIENT_ID` / `GAM_ANTIGRAVITY_CLIENT_SECRET`) or the user-private file
    `~/.google-ai-manager/antigravity_oauth.json` (`0600`).
  * Tokens and secrets are never logged or returned in public views / exceptions.
  * Every HTTP request uses a fresh `urllib` opener so runtime proxy changes (`netcfg`) apply.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, Callable

from . import paths

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
USERINFO_URL = "https://www.googleapis.com/oauth2/v2/userinfo"

SCOPES = (
    "openid",
    "https://www.googleapis.com/auth/cloud-platform",
    "https://www.googleapis.com/auth/userinfo.email",
    "https://www.googleapis.com/auth/userinfo.profile",
    "https://www.googleapis.com/auth/cclog",
    "https://www.googleapis.com/auth/experimentsandconfigs",
    "https://www.googleapis.com/auth/aicode",
)

# Matches Antigravity Manager's verified outbound client fingerprints.
KNOWN_STABLE_VERSION = "4.3.0"
OFFICIAL_HUB_VERSION = "2.33.0"
OFFICIAL_HUB_CL = "1023160026"
OAUTH_USER_AGENT = f"vscode/1.X.X (Antigravity/{KNOWN_STABLE_VERSION})"
API_USER_AGENT = (
    f"antigravity/hub/{OFFICIAL_HUB_VERSION} "
    f"(aidev_client; os_type=windows; arch=amd64; cl={OFFICIAL_HUB_CL})"
)

# Endpoint fallback chains (Daily primary -> Sandbox backup; Prod is intentionally excluded
# from model/quota endpoints because Prod returns inconsistent Gemini quota numbers).
LOAD_CODE_ASSIST_ENDPOINTS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:loadCodeAssist",
    "https://cloudcode-pa.googleapis.com/v1internal:loadCodeAssist",
)
FETCH_MODELS_ENDPOINTS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:fetchAvailableModels",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:fetchAvailableModels",
)
QUOTA_SUMMARY_ENDPOINTS = (
    "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary",
    "https://daily-cloudcode-pa.sandbox.googleapis.com/v1internal:retrieveUserQuotaSummary",
)

TOKEN_REFRESH_SKEW_S = 900
OAUTH_TIMEOUT_S = 600
HTTP_TIMEOUT_S = 15.0
OAUTH_HTTP_TIMEOUT_S = 30.0

KNOWN_TIERS = ("ULTRA", "PRO", "FREE", "ENTERPRISE")
_CODE_RE = re.compile(r"^[A-Za-z0-9/_.~%+-]{10,1024}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")

_SUCCESS_HTML = """<!doctype html><meta charset="utf-8"><title>Antigravity 授权成功</title>
<body style="font-family:system-ui,-apple-system,sans-serif;background:#0e0e0f;color:#ededed;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
<div style="text-align:center;max-width:420px;padding:24px"><h2 style="margin:0 0 12px">Antigravity 授权成功</h2>
<p style="color:#a1a1a1;line-height:1.6">Google AI Manager 正在获取额度数据，可以关闭此页面并返回应用。</p></div></body>"""

_ERROR_HTML = """<!doctype html><meta charset="utf-8"><title>Antigravity 授权未完成</title>
<body style="font-family:system-ui,-apple-system,sans-serif;background:#0e0e0f;color:#ededed;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
<div style="text-align:center;max-width:420px;padding:24px"><h2 style="margin:0 0 12px">授权未完成</h2>
<p style="color:#a1a1a1;line-height:1.6">{msg}</p><p style="color:#a1a1a1">请返回 Google AI Manager 重试。</p></div></body>"""


class AntigravityError(RuntimeError):
    """Base error for Antigravity OAuth / quota operations."""


class AntigravityConfigError(AntigravityError):
    """OAuth client credentials are missing or invalid."""


class AntigravityAuthError(AntigravityError):
    """Access/refresh token was rejected or revoked (re-login required)."""


class AntigravityApiError(AntigravityError):
    """Upstream Cloud Code API returned an error or was unreachable."""

    def __init__(self, message: str, *, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


# --------------------------------------------------------------------------- OAuth client config
def oauth_config_path(home: Path | None = None) -> Path:
    base = home if home is not None else paths.app_home()
    return base / "antigravity_oauth.json"


def _mask_client_id(cid: str) -> str:
    s = (cid or "").strip()
    if len(s) <= 14:
        return s[:4] + "…" if s else ""
    return f"{s[:8]}…{s[-6:]}"


def parse_oauth_client_payload(raw: Any) -> tuple[str, str]:
    """Accept flat `{client_id, client_secret}`, Google's `{installed: ...}` / `{web: ...}`, or JSON string."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise AntigravityConfigError("OAuth 配置 JSON 格式不正确") from exc
    if not isinstance(raw, dict):
        raise AntigravityConfigError("OAuth 配置必须是 JSON 对象")
    node = raw.get("installed") or raw.get("web") or raw
    if not isinstance(node, dict):
        raise AntigravityConfigError("OAuth 配置结构无效")
    cid = str(node.get("client_id") or "").strip()
    csec = str(node.get("client_secret") or "").strip()
    if not cid or not csec:
        raise AntigravityConfigError("请同时填写 client_id 和 client_secret")
    if len(cid) > 256 or len(csec) > 256 or any(ch.isspace() for ch in cid + csec):
        raise AntigravityConfigError("client_id 或 client_secret 格式不正确")
    return cid, csec


def load_oauth_client_config(home: Path | None = None) -> dict[str, str] | None:
    """Resolve OAuth client credentials from env vars or `~/.google-ai-manager/antigravity_oauth.json`."""
    env_id = (os.environ.get("GAM_ANTIGRAVITY_CLIENT_ID") or "").strip()
    env_sec = (os.environ.get("GAM_ANTIGRAVITY_CLIENT_SECRET") or "").strip()
    if env_id and env_sec:
        return {"client_id": env_id, "client_secret": env_sec, "source": "env"}
    stored = paths.read_json(oauth_config_path(home), None)
    if isinstance(stored, dict):
        try:
            cid, csec = parse_oauth_client_payload(stored)
            return {"client_id": cid, "client_secret": csec, "source": "file"}
        except AntigravityConfigError:
            pass
    return None


def save_oauth_client_config(
    *,
    client_id: str | None = None,
    client_secret: str | None = None,
    raw_json: str | None = None,
    home: Path | None = None,
) -> dict[str, Any]:
    """Validate and save OAuth client config to `~/.google-ai-manager/antigravity_oauth.json` (0600)."""
    if raw_json and str(raw_json).strip():
        cid, csec = parse_oauth_client_payload(str(raw_json).strip())
    else:
        cid, csec = parse_oauth_client_payload({"client_id": client_id, "client_secret": client_secret})
    paths.write_private_json(
        oauth_config_path(home),
        {"version": 1, "client_id": cid, "client_secret": csec},
    )
    return public_oauth_config_view(home)


def public_oauth_config_view(home: Path | None = None) -> dict[str, Any]:
    """Non-secret OAuth configuration status safe for REST responses and UI."""
    cfg = load_oauth_client_config(home)
    if not cfg:
        return {"configured": False, "source": "none", "client_id_masked": ""}
    return {
        "configured": True,
        "source": cfg["source"],
        "client_id_masked": _mask_client_id(cfg["client_id"]),
    }


def egress_user_agent() -> str:
    custom = (os.environ.get("GAM_ANTIGRAVITY_USER_AGENT") or "").strip()
    if custom and "antigravity" in custom.lower():
        return custom
    return API_USER_AGENT


# --------------------------------------------------------------------------- HTTP helper
def _http_call(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    json_body: dict[str, Any] | None = None,
    form_body: dict[str, str] | None = None,
    timeout: float = HTTP_TIMEOUT_S,
) -> tuple[int, str]:
    """Execute one HTTP request with a fresh ProxyHandler opener (honours runtime proxy updates)."""
    hdrs = dict(headers or {})
    data: bytes | None = None
    if json_body is not None:
        data = json.dumps(json_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    elif form_body is not None:
        data = urllib.parse.urlencode(form_body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/x-www-form-urlencoded")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        body = ""
        try:
            body = exc.read().decode("utf-8", "replace")
        except Exception:
            pass
        return int(exc.code), body
    except urllib.error.URLError as exc:
        raise AntigravityApiError(f"网络请求失败：{exc.reason}") from exc
    except OSError as exc:
        raise AntigravityApiError(f"网络连接异常：{exc}") from exc


# --------------------------------------------------------------------------- OAuth 2.0 primitives
def normalize_oauth_code(raw: str) -> str:
    """Accept a bare authorization code or a pasted redirect URL containing `?code=...`."""
    s = (raw or "").strip()
    if s.startswith(("http://", "https://")):
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(s).query)
        s = (qs.get("code") or [""])[0].strip()
    if not _CODE_RE.match(s):
        raise AntigravityError("授权码格式不正确：请粘贴浏览器地址栏里的完整回调网址或授权码")
    return s


def build_auth_url(
    client_id: str,
    redirect_uri: str,
    state: str,
    *,
    login_hint: str | None = None,
) -> str:
    params: list[tuple[str, str]] = [
        ("client_id", client_id),
        ("redirect_uri", redirect_uri),
        ("response_type", "code"),
        ("scope", " ".join(SCOPES)),
        ("access_type", "offline"),
        ("prompt", "consent select_account"),
        ("include_granted_scopes", "true"),
        ("state", state),
    ]
    hint = (login_hint or "").strip()
    if hint and _EMAIL_RE.match(hint):
        params.append(("login_hint", hint))
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def is_transient_status(status: int | None) -> bool:
    return status is None or status == 429 or status >= 500


def exchange_code(
    client_id: str,
    client_secret: str,
    code: str,
    redirect_uri: str,
    *,
    http_call: Callable[..., tuple[int, str]] = _http_call,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Exchange an OAuth authorization code for access + refresh tokens."""
    form = {
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "redirect_uri": redirect_uri,
        "grant_type": "authorization_code",
    }
    headers = {"User-Agent": OAUTH_USER_AGENT}
    last_err = "令牌交换失败"
    for attempt in range(3):
        if attempt > 0:
            sleep(0.5 * attempt)
        try:
            status, body = http_call(
                TOKEN_URL, method="POST", headers=headers, form_body=form, timeout=OAUTH_HTTP_TIMEOUT_S
            )
        except AntigravityApiError as exc:
            last_err = f"无法连接 Google 授权服务器（请检查代理设置）：{exc}"
            continue
        if 200 <= status < 300:
            try:
                data = json.loads(body)
            except ValueError as exc:
                raise AntigravityError("Google 返回的令牌数据无法解析") from exc
            access_token = str(data.get("access_token") or "").strip()
            if not access_token:
                raise AntigravityError("Google 未返回 access_token")
            expires_in = int(data.get("expires_in") or 3600)
            return {
                "access_token": access_token,
                "refresh_token": str(data.get("refresh_token") or "").strip() or None,
                "id_token": str(data.get("id_token") or "").strip() or None,
                "expires_in": expires_in,
                "expiry_ts": int(time.time()) + max(60, expires_in),
                "token_type": str(data.get("token_type") or "Bearer"),
            }
        last_err = _format_oauth_error(status, body)
        if not is_transient_status(status):
            raise AntigravityAuthError(last_err)
    raise AntigravityApiError(last_err)


def refresh_access_token(
    client_id: str,
    client_secret: str,
    refresh_token: str,
    *,
    http_call: Callable[..., tuple[int, str]] = _http_call,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Refresh an access token; retries a single transient `invalid_grant` after 500 ms (matching oauth.rs)."""
    form = {
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }
    headers = {"User-Agent": OAUTH_USER_AGENT}
    last_err = "刷新令牌失败"
    for attempt in range(2):
        if attempt > 0:
            sleep(0.5)
        status, body = http_call(
            TOKEN_URL, method="POST", headers=headers, form_body=form, timeout=OAUTH_HTTP_TIMEOUT_S
        )
        if 200 <= status < 300:
            try:
                data = json.loads(body)
            except ValueError as exc:
                raise AntigravityError("刷新令牌响应无法解析") from exc
            access_token = str(data.get("access_token") or "").strip()
            if not access_token:
                raise AntigravityError("刷新响应缺少 access_token")
            expires_in = int(data.get("expires_in") or 3600)
            return {
                "access_token": access_token,
                "refresh_token": str(data.get("refresh_token") or "").strip() or refresh_token,
                "id_token": str(data.get("id_token") or "").strip() or None,
                "expires_in": expires_in,
                "expiry_ts": int(time.time()) + max(60, expires_in),
                "token_type": str(data.get("token_type") or "Bearer"),
            }
        last_err = _format_oauth_error(status, body)
        if ("invalid_grant" in body.lower() or is_transient_status(status)) and attempt == 0:
            continue
        if status in (400, 401, 403):
            raise AntigravityAuthError(last_err)
        raise AntigravityApiError(last_err, status=status)
    raise AntigravityAuthError(last_err)


def _format_oauth_error(status: int, body: str) -> str:
    err_code, desc = "", ""
    try:
        obj = json.loads(body)
        if isinstance(obj, dict):
            err_code = str(obj.get("error") or "")
            desc = str(obj.get("error_description") or "")
    except ValueError:
        pass
    if err_code == "invalid_grant":
        return "Google 授权已失效或被撤销（invalid_grant），请重新授权"
    if err_code in ("invalid_client", "unauthorized_client"):
        return f"OAuth 客户端配置无效（{err_code}），请检查 client_id 和 client_secret"
    detail = f"{err_code}: {desc}".strip(": ") if (err_code or desc) else body.strip()[:160]
    return f"OAuth 请求失败 (HTTP {status}){'：' + detail if detail else ''}"


def fetch_user_info(
    access_token: str,
    *,
    http_call: Callable[..., tuple[int, str]] = _http_call,
) -> dict[str, str | None]:
    """Fetch Google account email and display name via userinfo v2."""
    status, body = http_call(
        USERINFO_URL,
        method="GET",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=HTTP_TIMEOUT_S,
    )
    if not (200 <= status < 300):
        if status in (401, 403):
            raise AntigravityAuthError(f"获取用户信息被拒绝 (HTTP {status})")
        raise AntigravityApiError(f"获取用户信息失败 (HTTP {status})", status=status)
    try:
        data = json.loads(body)
    except ValueError as exc:
        raise AntigravityApiError("用户信息响应无法解析") from exc
    email = str(data.get("email") or "").strip().lower()
    if not email or "@" not in email:
        raise AntigravityApiError("Google 未返回账号邮箱")
    name = str(data.get("name") or "").strip()
    if not name:
        given = str(data.get("given_name") or "").strip()
        family = str(data.get("family_name") or "").strip()
        name = " ".join(p for p in (given, family) if p)
    return {"email": email, "name": name or None}


# --------------------------------------------------------------------------- Tier normalization
def normalize_subscription_tier(tier: str | None) -> str:
    """Normalize upstream `loadCodeAssist` tier id/name into ULTRA | PRO | FREE | ENTERPRISE."""
    raw = str(tier or "").strip()
    lower = raw.lower()
    if not lower:
        return ""
    if "ultra" in lower or "helium" in lower:
        return "ULTRA"
    if "free" in lower or "starter" in lower:
        return "FREE"
    if "pro" in lower or "premium" in lower or "advanced" in lower:
        return "PRO"
    if (
        "enterprise" in lower
        or "standard" in lower
        or "business" in lower
        or lower.startswith("gcp_")
        or "vertex" in lower
    ):
        return "ENTERPRISE"
    return raw


def resolve_subscription_tier(raw_tier: str | None) -> str:
    """Resolve tier with FREE fallback when unrecognized (never guesses from model catalog)."""
    norm = normalize_subscription_tier(raw_tier)
    return norm if norm in KNOWN_TIERS else "FREE"


# --------------------------------------------------------------------------- Cloud Code quota API
def _api_headers(access_token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "User-Agent": egress_user_agent(),
    }


def fetch_project_and_tier(
    access_token: str,
    *,
    http_call: Callable[..., tuple[int, str]] = _http_call,
    info: dict[str, Any] | None = None,
) -> tuple[str | None, str | None, str | None]:
    """Call `v1internal:loadCodeAssist` (Daily -> Sandbox -> Prod) for project_id and tier.

    When `info` is given, a Google verification link found in the response (e.g. on an
    `ineligibleTiers` entry) is stored as `info["validation_url"]`.
    """
    payload = {"metadata": {"ideType": "ANTIGRAVITY"}}
    headers = _api_headers(access_token)
    for ep in LOAD_CODE_ASSIST_ENDPOINTS:
        try:
            status, body = http_call(ep, method="POST", headers=headers, json_body=payload, timeout=HTTP_TIMEOUT_S)
        except AntigravityApiError:
            continue
        if status == 401:
            raise AntigravityAuthError("访问令牌已过期或无效 (HTTP 401)")
        if not (200 <= status < 300):
            continue
        try:
            data = json.loads(body)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if info is not None:
            vurl = extract_validation_url(data)
            if vurl:
                info["validation_url"] = vurl
        project_id = data.get("cloudaicompanionProject")
        project_id = str(project_id).strip() if isinstance(project_id, str) and project_id.strip() else None

        def _tier_val(obj: Any) -> str | None:
            if not isinstance(obj, dict):
                return None
            val = obj.get("id") or obj.get("name")
            return str(val).strip() if isinstance(val, str) and val.strip() else None

        raw_tier = _tier_val(data.get("paidTier")) or _tier_val(data.get("currentTier"))
        if not raw_tier:
            # When both paidTier and currentTier are null (e.g. unverified / region-gated /
            # VALIDATION_REQUIRED personal accounts), never promote from `allowedTiers`
            # (which may list `standard-tier` as default when `free-tier` is ineligible).
            return project_id, "FREE", "free-tier"
        norm = normalize_subscription_tier(raw_tier)
        sub_tier = norm if norm in KNOWN_TIERS else "FREE"
        return project_id, sub_tier, raw_tier
    return None, None, None


_URL_RE = re.compile(r"""https://[^\s"'<>\\]+""")


def _safe_validation_url(raw: Any) -> str | None:
    """Accept only `https://` links on google.com (or its subdomains); anything else is dropped."""
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not (host == "google.com" or host.endswith(".google.com")):
        return None
    if parts.username or parts.password or parts.port not in (None, 443):
        return None
    return url[:2048]


def extract_validation_url(payload: Any) -> str | None:
    """Find Google's verification link in a 403 / loadCodeAssist body (JSON or text).

    Looks for `validation_url` / `validationUrl` keys first (anywhere in the JSON tree), then any
    google.com https link in the text. Returns None when nothing safe is found.
    """
    obj = payload
    if isinstance(payload, str):
        try:
            obj = json.loads(payload)
        except ValueError:
            obj = None
    stack: list[Any] = [obj] if obj is not None else []
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).replace("_", "").lower() == "validationurl":
                    url = _safe_validation_url(v)
                    if url:
                        return url
                if isinstance(v, (dict, list)):
                    stack.append(v)
        elif isinstance(node, list):
            stack.extend(node)
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False) if payload is not None else ""
    for m in _URL_RE.finditer(text):
        url = _safe_validation_url(m.group(0).rstrip(".,);]"))
        if url:
            return url
    return None


def _is_validation_block(text: str) -> bool:
    low = (text or "").lower()
    return (
        "validation_required" in low
        or "verify your account" in low
        or "validation_url" in low
        or "further action is required" in low
    )


def _extract_model_quota_fraction(quota_info: Any) -> tuple[float | None, str]:
    """Derive model-level remaining fraction; proto3 omits 0.0 when only resetTime is present."""
    if not isinstance(quota_info, dict):
        return None, ""
    reset = str(quota_info.get("resetTime") or "").strip()
    frac = quota_info.get("remainingFraction")
    if isinstance(frac, (int, float)) and not isinstance(frac, bool):
        return max(0.0, min(1.0, float(frac))), reset
    if reset:
        return 0.0, reset
    return None, ""


def _window_for_reset(reset: str, now: float | None = None) -> str:
    """Model-level quotaInfo has no window name: a reset more than 6 hours away is the weekly window
    (free tier only has that one), anything sooner is the 5-hour window."""
    try:
        from datetime import datetime
        ts = datetime.fromisoformat(str(reset).strip().replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return "5h"
    return "weekly" if ts - (time.time() if now is None else now) > 6 * 3600 else "5h"


def fetch_available_models(
    access_token: str,
    project_id: str | None = None,
    *,
    http_call: Callable[..., tuple[int, str]] = _http_call,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Call `v1internal:fetchAvailableModels` (Daily -> Sandbox).

    Returns a dict with:
      * `forbidden`: bool, `validation_blocked`: bool, `forbidden_reason`: str | None
      * `has_claude_or_gpt`: bool
      * `models_count`: int
      * `fallback_groups`: synthesized quota_groups from model-level `quotaInfo` (backup if summary fails)
    """
    payload = {"project": project_id} if project_id else {}
    headers = _api_headers(access_token)
    last_err: str | None = None
    for idx, ep in enumerate(FETCH_MODELS_ENDPOINTS):
        has_next = idx + 1 < len(FETCH_MODELS_ENDPOINTS)
        try:
            status, body = http_call(ep, method="POST", headers=headers, json_body=payload, timeout=HTTP_TIMEOUT_S)
        except AntigravityApiError as exc:
            last_err = str(exc)
            if has_next:
                sleep(1.0)
            continue
        if status == 401:
            raise AntigravityAuthError("访问令牌已过期或无效 (HTTP 401)")
        if status == 403:
            is_val = _is_validation_block(body)
            reason = "账号需要完成 Google 验证（VALIDATION_REQUIRED）" if is_val else (body.strip()[:240] or "HTTP 403 Forbidden")
            return {
                "ok": False,
                "forbidden": True,
                "validation_blocked": is_val,
                "forbidden_reason": reason,
                "validation_url": extract_validation_url(body) if is_val else None,
                "has_claude_or_gpt": False,
                "models_count": 0,
                "fallback_groups": [],
            }
        if not (200 <= status < 300):
            last_err = f"HTTP {status}"
            if has_next and (status == 429 or status >= 500):
                sleep(1.0)
                continue
            raise AntigravityApiError(f"fetchAvailableModels 返回 HTTP {status}", status=status)
        try:
            data = json.loads(body)
        except ValueError as exc:
            raise AntigravityApiError("fetchAvailableModels 响应无法解析") from exc
        if not isinstance(data, dict):
            raise AntigravityApiError("fetchAvailableModels 响应格式异常")
        return _parse_available_models(data)
    raise AntigravityApiError(last_err or "fetchAvailableModels 所有端点均不可用")


def _parse_available_models(data: dict[str, Any]) -> dict[str, Any]:
    models_map = data.get("models") if isinstance(data.get("models"), dict) else {}
    official_ids: set[str] = set()
    for sort in data.get("agentModelSorts") or []:
        if not isinstance(sort, dict):
            continue
        for grp in sort.get("groups") or []:
            if not isinstance(grp, dict):
                continue
            for mid in grp.get("modelIds") or []:
                if isinstance(mid, str) and mid.strip():
                    official_ids.add(mid.strip().lower())
    for mid in data.get("imageGenerationModelIds") or []:
        if isinstance(mid, str) and mid.strip():
            official_ids.add(mid.strip().lower())
    tiered = data.get("tieredModelIds")
    if isinstance(tiered, dict):
        for ids in tiered.values():
            for mid in ids or []:
                if isinstance(mid, str) and mid.strip():
                    official_ids.add(mid.strip().lower())

    active_names: list[str] = []
    gem_min: tuple[float, str] | None = None
    tp_min: tuple[float, str] | None = None

    for name, info in models_map.items():
        if not isinstance(info, dict):
            continue
        nl = str(name).strip().lower()
        if (
            info.get("disabled") is True
            or info.get("isDisabled") is True
            or "-disabled" in nl
            or nl.endswith("_disabled")
            or nl == "gemini-flash-worker-agy"
        ):
            continue
        if official_ids and nl not in official_ids:
            continue
        active_names.append(nl)
        frac, reset = _extract_model_quota_fraction(info.get("quotaInfo"))
        if frac is None:
            continue
        if nl.startswith(("claude", "gpt")):
            if tp_min is None or frac < tp_min[0]:
                tp_min = (frac, reset)
        elif "gemini" in nl:
            if gem_min is None or frac < gem_min[0]:
                gem_min = (frac, reset)

    has_3p = any(n.startswith(("claude", "gpt")) for n in active_names)
    fallback_groups: list[dict[str, Any]] = []
    if gem_min is not None:
        win = _window_for_reset(gem_min[1])
        fallback_groups.append({
            "display_name": "Gemini Models",
            "buckets": [{
                "bucket_id": f"gemini-{win}",
                "window": win,
                "remaining_fraction": gem_min[0],
                "reset_time": gem_min[1],
                "disabled": gem_min[0] <= 0.0,
            }],
        })
    if has_3p and tp_min is not None:
        win = _window_for_reset(tp_min[1])
        fallback_groups.append({
            "display_name": "Claude and GPT models",
            "buckets": [{
                "bucket_id": f"3p-{win}",
                "window": win,
                "remaining_fraction": tp_min[0],
                "reset_time": tp_min[1],
                "disabled": tp_min[0] <= 0.0,
            }],
        })
    return {
        "ok": True,
        "forbidden": False,
        "validation_blocked": False,
        "forbidden_reason": None,
        "has_claude_or_gpt": has_3p,
        "models_count": len(active_names),
        "fallback_groups": fallback_groups,
    }


def fetch_quota_summary(
    access_token: str,
    project_id: str | None = None,
    *,
    http_call: Callable[..., tuple[int, str]] = _http_call,
) -> dict[str, Any]:
    """Call `v1internal:retrieveUserQuotaSummary` (Daily -> Sandbox) for 5h + weekly grouped buckets.

    Returns a dict:
      * `groups`: list of parsed groups, or `None` on transient failure
      * `forbidden`: True when upstream explicitly returned HTTP 403 (must NOT fall back to 100%)
      * `validation_blocked`: True when 403 is a `VALIDATION_REQUIRED` challenge
      * `forbidden_reason`: human-readable 403 reason
    """
    payload = {"project": project_id} if project_id else {}
    headers = _api_headers(access_token)
    for ep in QUOTA_SUMMARY_ENDPOINTS:
        try:
            status, body = http_call(ep, method="POST", headers=headers, json_body=payload, timeout=HTTP_TIMEOUT_S)
        except AntigravityApiError:
            continue
        if status == 401:
            raise AntigravityAuthError("访问令牌已过期或无效 (HTTP 401)")
        if status == 403:
            is_val = _is_validation_block(body)
            reason = (
                "账号需要完成 Google 验证（VALIDATION_REQUIRED）"
                if is_val
                else (body.strip()[:240] or "HTTP 403 Forbidden")
            )
            return {
                "groups": None,
                "forbidden": True,
                "validation_blocked": is_val,
                "forbidden_reason": reason,
                "validation_url": extract_validation_url(body) if is_val else None,
            }
        if not (200 <= status < 300):
            continue
        try:
            data = json.loads(body)
        except ValueError:
            return {"groups": None, "forbidden": False, "validation_blocked": False, "forbidden_reason": None}
        if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
            return {"groups": None, "forbidden": False, "validation_blocked": False, "forbidden_reason": None}
        groups: list[dict[str, Any]] = []
        for g in data["groups"]:
            if not isinstance(g, dict):
                continue
            buckets: list[dict[str, Any]] = []
            for b in g.get("buckets") or []:
                if not isinstance(b, dict):
                    continue
                bid = str(b.get("bucketId") or b.get("bucket_id") or "").strip()
                win = str(b.get("window") or "").strip()
                reset = str(b.get("resetTime") or b.get("reset_time") or "").strip()
                raw_frac = b.get("remainingFraction")
                if raw_frac is None:
                    raw_frac = b.get("remaining_fraction")
                disabled = bool(b.get("disabled"))
                if isinstance(raw_frac, (int, float)) and not isinstance(raw_frac, bool):
                    frac: float | None = max(0.0, min(1.0, float(raw_frac)))
                elif reset or disabled or bid or win:
                    # Proto3 omits 0.0; an exhausted bucket still carries resetTime/bucketId.
                    frac = 0.0
                    disabled = True
                else:
                    continue
                item: dict[str, Any] = {
                    "bucket_id": bid,
                    "window": win,
                    "remaining_fraction": frac,
                    "reset_time": reset,
                }
                if disabled:
                    item["disabled"] = True
                if b.get("displayName") or b.get("display_name"):
                    item["display_name"] = str(b.get("displayName") or b.get("display_name"))
                buckets.append(item)
            if buckets:
                groups.append({
                    "display_name": str(g.get("displayName") or g.get("display_name") or "额度"),
                    "description": g.get("description"),
                    "buckets": buckets,
                })
        return {"groups": groups, "forbidden": False, "validation_blocked": False, "forbidden_reason": None}
    return {"groups": None, "forbidden": False, "validation_blocked": False, "forbidden_reason": None}


def _is_3p_group(group: dict[str, Any]) -> bool:
    name = str(group.get("display_name") or "").lower()
    return "claude" in name or "gpt" in name or "3p" in name


def fetch_quota(
    access_token: str,
    *,
    cached_project_id: str | None = None,
    existing_tier: str | None = None,
    existing_raw_tier: str | None = None,
    http_call: Callable[..., tuple[int, str]] = _http_call,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[dict[str, Any], str | None]:
    """Fetch complete Antigravity quota snapshot (tier + 5h/weekly groups + 403 detection).

    Issues `loadCodeAssist`, `fetchAvailableModels`, and `retrieveUserQuotaSummary` concurrently
    with `cached_project_id` (or `{}` when unknown), cutting per-account proxy latency ~3x.
    """
    lca_info: dict[str, Any] = {}
    auth_err: AntigravityAuthError | None = None
    models_err: Exception | None = None
    fresh_pid: str | None = None
    fresh_tier: str | None = None
    fresh_raw: str | None = None
    models_res: dict[str, Any] | None = None
    summary_res: dict[str, Any] | None = None

    with ThreadPoolExecutor(max_workers=3, thread_name_prefix="ag-api") as pool:
        f_lca = pool.submit(fetch_project_and_tier, access_token, http_call=http_call, info=lca_info)
        f_models = pool.submit(
            fetch_available_models, access_token, cached_project_id, http_call=http_call, sleep=sleep
        )
        f_summary = pool.submit(fetch_quota_summary, access_token, cached_project_id, http_call=http_call)

        try:
            fresh_pid, fresh_tier, fresh_raw = f_lca.result()
        except AntigravityAuthError as exc:
            auth_err = exc
        except Exception:
            pass

        try:
            models_res = f_models.result()
        except AntigravityAuthError as exc:
            auth_err = auth_err or exc
        except Exception as exc:
            models_err = exc

        try:
            summary_res = f_summary.result()
        except AntigravityAuthError as exc:
            auth_err = auth_err or exc
        except Exception:
            summary_res = None

    if auth_err is not None:
        raise auth_err

    project_id = fresh_pid or cached_project_id
    # If cached_project_id was missing and the initial call failed, retry once with the discovered project_id.
    if models_res is None and fresh_pid and fresh_pid != cached_project_id:
        models_err = None
        models_res = fetch_available_models(access_token, project_id, http_call=http_call, sleep=sleep)
        if summary_res is None:
            summary_res = fetch_quota_summary(access_token, project_id, http_call=http_call)
    if models_res is None:
        if models_err is not None:
            raise models_err
        raise AntigravityApiError("fetchAvailableModels 未返回结果")
    if summary_res is None:
        summary_res = {"groups": None, "forbidden": False, "validation_blocked": False, "forbidden_reason": None}

    sub_tier = resolve_subscription_tier(fresh_tier or existing_tier)
    raw_tier = fresh_raw or existing_raw_tier
    now_ts = int(time.time())

    if models_res.get("forbidden"):
        return {
            "last_updated": now_ts,
            "subscription_tier": sub_tier,
            "raw_tier": raw_tier,
            "is_forbidden": True,
            "validation_blocked": bool(models_res.get("validation_blocked")),
            "forbidden_reason": models_res.get("forbidden_reason"),
            "validation_url": (models_res.get("validation_url") or lca_info.get("validation_url"))
            if models_res.get("validation_blocked") else None,
            "quota_groups": [],
            "models_count": 0,
        }, project_id

    fallback = models_res.get("fallback_groups") or []
    if summary_res.get("forbidden") and summary_res.get("validation_blocked") and fallback:
        # Only the grouped 5h / weekly summary is gated behind VALIDATION_REQUIRED; the model-level 5h
        # quota from fetchAvailableModels (real per-model quotaInfo) still comes back, so show that and
        # flag the weekly window as needing the owner's verification.
        return {
            "last_updated": now_ts,
            "subscription_tier": sub_tier,
            "raw_tier": raw_tier,
            "is_forbidden": False,
            "validation_blocked": True,
            "summary_blocked": True,
            "forbidden_reason": summary_res.get("forbidden_reason"),
            "validation_url": summary_res.get("validation_url") or lca_info.get("validation_url"),
            "quota_groups": fallback,
            "models_count": int(models_res.get("models_count") or 0),
        }, project_id
    if summary_res.get("forbidden"):
        # Any other 403 (or no model-level quota to fall back on): report the block, never a fake 100%.
        return {
            "last_updated": now_ts,
            "subscription_tier": sub_tier,
            "raw_tier": raw_tier,
            "is_forbidden": True,
            "validation_blocked": bool(summary_res.get("validation_blocked")),
            "forbidden_reason": summary_res.get("forbidden_reason"),
            "validation_url": (summary_res.get("validation_url") or lca_info.get("validation_url"))
            if summary_res.get("validation_blocked") else None,
            "quota_groups": [],
            "models_count": 0,
        }, project_id

    groups = summary_res.get("groups")
    if groups is not None:
        # 3P isolation: drop placeholder Claude/GPT groups when account has no active 3P models.
        if models_res.get("models_count", 0) > 0 and not models_res.get("has_claude_or_gpt"):
            groups = [g for g in groups if not _is_3p_group(g)]
    if not groups:
        groups = models_res.get("fallback_groups") or []

    return {
        "last_updated": now_ts,
        "subscription_tier": sub_tier,
        "raw_tier": raw_tier,
        "is_forbidden": False,
        "validation_blocked": False,
        "forbidden_reason": None,
        "validation_url": None,
        "quota_groups": groups,
        "models_count": int(models_res.get("models_count") or 0),
    }, project_id


# --------------------------------------------------------------------------- In-process loopback OAuth
class AntigravityOAuthManager:
    """One-click browser OAuth with localhost callback + manual redirect-URL fallback."""

    def __init__(
        self,
        *,
        on_authorized: Callable[[dict[str, Any], dict[str, str | None]], dict[str, Any]],
        home: Path | None = None,
        http_call: Callable[..., tuple[int, str]] = _http_call,
    ) -> None:
        self._on_authorized = on_authorized
        self._home = home
        self._http_call = http_call
        self._lock = threading.Lock()
        self._job: dict[str, Any] | None = None

    @staticmethod
    def _public(job: dict[str, Any]) -> dict[str, Any]:
        return {
            k: job.get(k)
            for k in ("id", "state", "url", "email", "name", "error", "started_at")
        }

    def start(self, *, email_hint: str | None = None) -> dict[str, Any]:
        cfg = load_oauth_client_config(self._home)
        if not cfg:
            raise AntigravityConfigError("请先配置 Antigravity OAuth 客户端（client_id 与 client_secret）")
        hint = (email_hint or "").strip() or None
        if hint and not _EMAIL_RE.match(hint):
            raise AntigravityError("邮箱格式不正确")

        with self._lock:
            old = self._job
        if old and old.get("state") in ("starting", "waiting", "finishing"):
            self.cancel(old["id"])

        try:
            srv = HTTPServer(("127.0.0.1", 0), BaseHTTPRequestHandler)
        except OSError as exc:
            raise AntigravityError(f"无法启动本地 OAuth 回调监听：{exc}") from exc

        port = srv.server_address[1]
        redirect_uri = f"http://localhost:{port}/oauth-callback"
        oauth_state = secrets.token_urlsafe(24)
        auth_url = build_auth_url(cfg["client_id"], redirect_uri, oauth_state, login_hint=hint)

        stop_ev = threading.Event()
        job: dict[str, Any] = {
            "id": secrets.token_hex(6),
            "state": "waiting",
            "url": auth_url,
            "email": None,
            "name": None,
            "error": None,
            "started_at": time.time(),
            "_redirect_uri": redirect_uri,
            "_oauth_state": oauth_state,
            "_client_id": cfg["client_id"],
            "_client_secret": cfg["client_secret"],
            "_stop": stop_ev,
            "_server": srv,
            "_done_lock": threading.Lock(),
        }

        mgr = self

        class CallbackHandler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:
                return  # Never log query strings (they contain the authorization code).

            def _send_html(self, status_code: int, html: str) -> None:
                body = html.encode("utf-8")
                self.send_response(status_code)
                self.send_header("Content-Type", "text/html; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self) -> None:  # noqa: N802
                parsed = urllib.parse.urlparse(self.path)
                if parsed.path not in ("/oauth-callback", "/"):
                    self._send_html(404, _ERROR_HTML.format(msg="无效的回调路径"))
                    return
                qs = urllib.parse.parse_qs(parsed.query)
                if (qs.get("state") or [""])[0] != oauth_state:
                    self._send_html(400, _ERROR_HTML.format(msg="state 校验不匹配（可能是旧的授权页面）"))
                    return
                if qs.get("error"):
                    err = (qs.get("error") or ["denied"])[0][:80]
                    job.update(state="error", error=f"授权已取消（{err}）")
                    stop_ev.set()
                    self._send_html(400, _ERROR_HTML.format(msg="你在 Google 页面取消了授权"))
                    return
                code = (qs.get("code") or [""])[0]
                if not code:
                    self._send_html(400, _ERROR_HTML.format(msg="回调地址里没有授权码"))
                    return
                self._send_html(200, _SUCCESS_HTML)
                stop_ev.set()
                threading.Thread(
                    target=mgr._complete_job, args=(job, code), name="ag-oauth-finish", daemon=True
                ).start()

        srv.RequestHandlerClass = CallbackHandler
        srv.timeout = 1.0

        def _serve() -> None:
            deadline = time.time() + OAUTH_TIMEOUT_S
            try:
                while not stop_ev.is_set() and time.time() < deadline:
                    srv.handle_request()
            except OSError:
                pass
            finally:
                try:
                    srv.server_close()
                except Exception:
                    pass
                if not stop_ev.is_set() and job.get("state") == "waiting":
                    job.update(state="error", error="等待浏览器授权超时")

        with self._lock:
            self._job = job
        threading.Thread(target=_serve, name="ag-oauth-srv", daemon=True).start()
        return self._public(job)

    def _complete_job(self, job: dict[str, Any], code: str) -> None:
        with job["_done_lock"]:
            if job.get("state") in ("done", "cancelled", "error"):
                return
            job["state"] = "finishing"
        try:
            tok = exchange_code(
                job["_client_id"],
                job["_client_secret"],
                code,
                job["_redirect_uri"],
                http_call=self._http_call,
            )
            if not tok.get("refresh_token"):
                raise AntigravityAuthError(
                    "Google 未返回 refresh_token：请到 Google 账号第三方应用权限中撤销旧授权后重试"
                )
            user = fetch_user_info(tok["access_token"], http_call=self._http_call)
            saved = self._on_authorized(tok, user)
            job.update(
                state="done",
                email=saved.get("email") or user.get("email"),
                name=saved.get("name") or user.get("name"),
                error=None,
            )
        except Exception as exc:  # noqa: BLE001
            job.update(state="error", error=str(exc)[:300])

    def status(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._job
        if not job or job["id"] != job_id:
            raise AntigravityError("授权流程不存在或已过期")
        if job["state"] == "waiting" and time.time() - float(job["started_at"]) > OAUTH_TIMEOUT_S + 15:
            job["_stop"].set()
            job.update(state="error", error="等待浏览器授权超时")
        return self._public(job)

    def cancel(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._job
        if not job or job["id"] != job_id:
            return {"ok": True}
        if job.get("state") in ("starting", "waiting", "finishing"):
            job["state"] = "cancelled"
            job["_stop"].set()
            try:
                job["_server"].server_close()
            except Exception:
                pass
        return {"ok": True}

    def finish_with_code(self, job_id: str, raw_code: str) -> dict[str, Any]:
        with self._lock:
            job = self._job
        if not job or job["id"] != job_id or job.get("state") in ("done", "cancelled"):
            raise AntigravityError("当前没有可手动完成的 Antigravity 授权流程")
        code = normalize_oauth_code(raw_code)
        job["_stop"].set()
        try:
            job["_server"].server_close()
        except Exception:
            pass
        self._complete_job(job, code)
        if job.get("state") == "error":
            raise AntigravityError(job.get("error") or "授权完成失败")
        return self._public(job)


__all__ = [
    "API_USER_AGENT",
    "AUTH_URL",
    "AntigravityApiError",
    "AntigravityAuthError",
    "AntigravityConfigError",
    "AntigravityError",
    "AntigravityOAuthManager",
    "FETCH_MODELS_ENDPOINTS",
    "LOAD_CODE_ASSIST_ENDPOINTS",
    "OAUTH_USER_AGENT",
    "QUOTA_SUMMARY_ENDPOINTS",
    "SCOPES",
    "TOKEN_REFRESH_SKEW_S",
    "TOKEN_URL",
    "USERINFO_URL",
    "build_auth_url",
    "egress_user_agent",
    "exchange_code",
    "fetch_available_models",
    "fetch_project_and_tier",
    "extract_validation_url",
    "fetch_quota",
    "fetch_quota_summary",
    "fetch_user_info",
    "load_oauth_client_config",
    "normalize_oauth_code",
    "normalize_subscription_tier",
    "oauth_config_path",
    "parse_oauth_client_payload",
    "public_oauth_config_view",
    "refresh_access_token",
    "resolve_subscription_tier",
    "save_oauth_client_config",
]
