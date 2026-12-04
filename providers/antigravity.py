"""Standalone Google Antigravity quota provider (direct Cloud Code API, zero external tool dependency).

Accounts and OAuth tokens are stored privately in `~/.google-ai-manager/antigravity_accounts.json`
(`0600`, outside the repository). Quotas are fetched directly from Google's Cloud Code internal
endpoints (`loadCodeAssist`, `fetchAvailableModels`, `retrieveUserQuotaSummary`) using the same
protocol as the open-source Antigravity Manager.

Security invariants:
  * The `token` block never leaves this module (dropped by `list_accounts()` and never placed
    into `ProviderSnapshot.extra`, API responses, or error messages).
  * OAuth client credentials live only in env vars or `~/.google-ai-manager/antigravity_oauth.json`.

Quota windows: per model group (e.g. "Gemini Models", "Claude and GPT models") a 5-hour and a
weekly bucket with `remaining_fraction` + `reset_time`. A missing fraction means 0 left.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable

from . import antigravity_client as agc
from . import paths
from .base import ERROR, NOT_CONFIGURED, OK, UNAUTHORIZED, Metric, ProviderSnapshot, QuotaProvider

WINDOW_LABELS = {"5h": "5 小时", "weekly": "每周", "daily": "每日"}
WINDOW_ORDER = {"5h": 0, "daily": 1, "weekly": 2}
STALE_AFTER_S = 6 * 3600
FORCE_FLOOR_S = 15
VALIDATION_COOLDOWN_S = 600
DEFAULT_BATCH_CONCURRENCY = 5
MAX_BATCH_CONCURRENCY = 20
BATCH_PACING_S = 0.2


def resolve_batch_concurrency(concurrency: int | None = None) -> int:
    """Clamp batch refresh worker count to 1..20 (default 5; override with GAM_ANTIGRAVITY_CONCURRENCY)."""
    raw: Any = concurrency if concurrency is not None else os.environ.get("GAM_ANTIGRAVITY_CONCURRENCY")
    try:
        n = int(raw) if raw not in (None, "") else DEFAULT_BATCH_CONCURRENCY
    except (TypeError, ValueError):
        n = DEFAULT_BATCH_CONCURRENCY
    return max(1, min(MAX_BATCH_CONCURRENCY, n))


def _iso_from_unix(ts: Any) -> str | None:
    try:
        return dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc).astimezone().isoformat(timespec="seconds")
    except (TypeError, ValueError, OSError):
        return None


def _norm_email(email: str | None) -> str:
    return str(email or "").strip().lower()


def parse_quota(quota: dict[str, Any]) -> list[Metric]:
    """Antigravity `quota` block -> one percentage Metric per bucket (5h first, then weekly)."""
    metrics: list[Metric] = []
    for group in quota.get("quota_groups") or []:
        if not isinstance(group, dict):
            continue
        gname = str(group.get("display_name") or "额度")
        buckets = sorted(
            [b for b in (group.get("buckets") or []) if isinstance(b, dict)],
            key=lambda b: WINDOW_ORDER.get(str(b.get("window")), 9),
        )
        for b in buckets:
            win = str(b.get("window") or "")
            frac = b.get("remaining_fraction")
            frac = 0.0 if b.get("disabled") or not isinstance(frac, (int, float)) else max(0.0, min(1.0, float(frac)))
            pct = round(frac * 100.0, 1)
            metrics.append(
                Metric(
                    key=f"ag_{b.get('bucket_id') or gname + '_' + win}",
                    label=f"{gname} · {WINDOW_LABELS.get(win, win or '窗口')}",
                    unit="%",
                    total=100.0,
                    used=round(100.0 - pct, 1),
                    remaining_fraction=frac,
                    reset_at_iso=b.get("reset_time") or None,
                    detail="已用尽" if b.get("disabled") else "",
                )
            )
    return metrics


def accounts_store_path(home: Path | None = None) -> Path:
    base = home if home is not None else paths.app_home()
    return base / "antigravity_accounts.json"


class AntigravityAccountStore:
    """Private JSON store (`0600`) for Antigravity OAuth tokens and cached quota snapshots."""

    def __init__(self, path: Path | None = None, home: Path | None = None) -> None:
        self._path = path
        self._home = home
        self._lock = threading.Lock()

    @property
    def path(self) -> Path:
        return self._path or accounts_store_path(self._home)

    def _load_raw(self) -> dict[str, dict[str, Any]]:
        data = paths.read_json(self.path, {})
        accts = data.get("accounts") if isinstance(data, dict) else None
        if not isinstance(accts, dict):
            return {}
        return {
            _norm_email(k): v
            for k, v in accts.items()
            if _norm_email(k) and isinstance(v, dict)
        }

    def _save_raw(self, accts: dict[str, dict[str, Any]]) -> None:
        paths.write_private_json(self.path, {"version": 1, "accounts": accts})

    def list_public(self) -> list[dict[str, Any]]:
        """Public metadata for every signed-in account (tokens are stripped)."""
        with self._lock:
            accts = self._load_raw()
        out: list[dict[str, Any]] = []
        for key in sorted(accts):
            rec = accts[key]
            out.append({
                "id": key,
                "email": rec.get("email") or key,
                "name": rec.get("name"),
                "auth_error": rec.get("auth_error"),
                "has_quota": bool(rec.get("quota")),
                "added_at": rec.get("added_at"),
            })
        return out

    def get_internal(self, email: str) -> dict[str, Any] | None:
        key = _norm_email(email)
        if not key:
            return None
        with self._lock:
            rec = self._load_raw().get(key)
        return dict(rec) if isinstance(rec, dict) else None

    def upsert(
        self,
        email: str,
        *,
        name: str | None = None,
        token: dict[str, Any] | None = None,
        quota: dict[str, Any] | None = None,
        auth_error: str | None = None,
        clear_auth_error: bool = False,
    ) -> dict[str, Any]:
        key = _norm_email(email)
        if not key or "@" not in key:
            raise agc.AntigravityError("邮箱格式不正确")
        with self._lock:
            accts = self._load_raw()
            prev = dict(accts.get(key) or {})
            rec: dict[str, Any] = {
                "email": key,
                "name": name if name is not None else prev.get("name"),
                "token": dict(prev.get("token") or {}),
                "quota": prev.get("quota"),
                "auth_error": prev.get("auth_error"),
                "added_at": prev.get("added_at") or int(time.time()),
                "updated_at": int(time.time()),
            }
            if token is not None:
                merged_tok = {**rec["token"], **{k: v for k, v in token.items() if v is not None}}
                rec["token"] = merged_tok
            if quota is not None:
                rec["quota"] = quota
            if clear_auth_error:
                rec["auth_error"] = None
            elif auth_error is not None:
                rec["auth_error"] = auth_error
            accts[key] = rec
            self._save_raw(accts)
        return {k: v for k, v in rec.items() if k != "token"}

    def remove(self, email: str) -> bool:
        key = _norm_email(email)
        if not key:
            return False
        with self._lock:
            accts = self._load_raw()
            if accts.pop(key, None) is None:
                return False
            self._save_raw(accts)
            return True


class AntigravityProvider(QuotaProvider):
    id = "antigravity"
    label = "Google Antigravity"
    category = "ai_quota"
    official_api = False
    min_refresh_seconds = 30
    docs_url = "https://antigravity.google/"
    description = "5 小时 / 每周窗口剩余额度（直连 Google Cloud Code 接口，不依赖 Antigravity Tools）"

    def __init__(
        self,
        email_of: Callable[[str], str | None] | None = None,
        *,
        home: Path | None = None,
        store: AntigravityAccountStore | None = None,
        http_call: Callable[..., tuple[int, str]] | None = None,
        on_account_changed: Callable[[str], None] | None = None,
    ) -> None:
        self._email_of = email_of
        self._home = home
        self.store = store or AntigravityAccountStore(home=home)
        self._http_call = http_call or agc._http_call
        self._on_account_changed = on_account_changed
        self._acct_locks_guard = threading.Lock()
        self._acct_locks: dict[str, threading.Lock] = {}
        self.oauth = agc.AntigravityOAuthManager(
            on_authorized=self._handle_authorized,
            home=home,
            http_call=self._http_call,
        )

    def _lock_for(self, email: str) -> threading.Lock:
        key = _norm_email(email)
        with self._acct_locks_guard:
            return self._acct_locks.setdefault(key, threading.Lock())

    # ------------------------------------------------------------------ config & OAuth
    def oauth_config(self) -> dict[str, Any]:
        return agc.public_oauth_config_view(self._home)

    def save_oauth_config(
        self,
        *,
        client_id: str | None = None,
        client_secret: str | None = None,
        raw_json: str | None = None,
    ) -> dict[str, Any]:
        return agc.save_oauth_client_config(
            client_id=client_id, client_secret=client_secret, raw_json=raw_json, home=self._home
        )

    def _handle_authorized(self, tok: dict[str, Any], user: dict[str, str | None]) -> dict[str, Any]:
        email = _norm_email(user.get("email"))
        name = user.get("name")
        quota: dict[str, Any] | None = None
        project_id: str | None = None
        try:
            quota, project_id = agc.fetch_quota(tok["access_token"], http_call=self._http_call)
        except Exception:  # noqa: BLE001 - still persist the authorized token if initial quota fails
            quota = None
        token_record = {
            "access_token": tok["access_token"],
            "refresh_token": tok["refresh_token"],
            "expiry_ts": tok["expiry_ts"],
            "project_id": project_id,
        }
        if tok.get("id_token"):
            token_record["id_token"] = tok["id_token"]
        saved = self.store.upsert(
            email,
            name=name,
            token=token_record,
            quota=quota,
            clear_auth_error=True,
        )
        if self._on_account_changed:
            try:
                self._on_account_changed(email)
            except Exception:
                pass
        return saved

    def availability(self) -> tuple[bool, str]:
        if self.store.list_public():
            return True, ""
        if agc.load_oauth_client_config(self._home):
            return True, ""
        return False, "尚未配置 Antigravity OAuth 客户端或授权账号（打开「Antigravity」页面完成设置）"

    def list_accounts(self) -> list[dict[str, Any]]:
        return self.store.list_public()

    def remove_account(self, email: str) -> bool:
        key = _norm_email(email)
        removed = self.store.remove(key)
        if removed and self._on_account_changed:
            try:
                self._on_account_changed(key)
            except Exception:
                pass
        return removed

    # ------------------------------------------------------------------ live refresh
    def _ensure_access_token(self, email: str, rec: dict[str, Any], *, force_refresh: bool = False) -> str:
        tok = rec.get("token") if isinstance(rec.get("token"), dict) else {}
        access = str(tok.get("access_token") or "").strip()
        refresh = str(tok.get("refresh_token") or "").strip()
        expiry = float(tok.get("expiry_ts") or 0)
        now = time.time()
        if access and not force_refresh and expiry > now + agc.TOKEN_REFRESH_SKEW_S:
            return access
        if not refresh:
            raise agc.AntigravityAuthError("缺少 refresh_token，请重新授权 Antigravity")
        cfg = agc.load_oauth_client_config(self._home)
        if not cfg:
            raise agc.AntigravityConfigError("未找到 OAuth 客户端配置，无法刷新令牌")
        refreshed = agc.refresh_access_token(
            cfg["client_id"], cfg["client_secret"], refresh, http_call=self._http_call
        )
        new_tok: dict[str, Any] = {
            "access_token": refreshed["access_token"],
            "refresh_token": refreshed["refresh_token"],
            "expiry_ts": refreshed["expiry_ts"],
        }
        if refreshed.get("id_token"):
            new_tok["id_token"] = refreshed["id_token"]
        self.store.upsert(
            email,
            token=new_tok,
            clear_auth_error=True,
        )
        return refreshed["access_token"]

    def export_fresh_credentials(self, email: str) -> dict[str, Any]:
        """Return fresh OAuth credentials for local desktop switching (never expose over HTTP APIs)."""
        key = _norm_email(email)
        rec = self.store.get_internal(key)
        if not rec:
            raise agc.AntigravityConfigError(f"账号 {email} 尚未在 Google AI Manager 中完成 Antigravity 授权")
        tok = rec.get("token") if isinstance(rec.get("token"), dict) else {}
        need_refresh = not str(tok.get("id_token") or "").strip()
        self._ensure_access_token(key, rec, force_refresh=need_refresh)
        fresh = self.store.get_internal(key) or rec
        ftok = fresh.get("token") if isinstance(fresh.get("token"), dict) else {}
        access = str(ftok.get("access_token") or "").strip()
        refresh = str(ftok.get("refresh_token") or "").strip()
        if not access or not refresh:
            raise agc.AntigravityAuthError("账号凭据不完整，请重新授权 Antigravity")
        expiry_ts = int(float(ftok.get("expiry_ts") or (time.time() + 3600)))
        return {
            "email": str(fresh.get("email") or key),
            "access_token": access,
            "refresh_token": refresh,
            "id_token": str(ftok.get("id_token") or "").strip() or None,
            "expiry_ts": expiry_ts,
            "token_type": "Bearer",
        }

    def _record_to_snapshot(self, rec: dict[str, Any], account_label: str, *, error_override: str | None = None) -> ProviderSnapshot:
        email = str(rec.get("email") or account_label)
        quota = rec.get("quota") if isinstance(rec.get("quota"), dict) else {}
        last = quota.get("last_updated")
        extra: dict[str, Any] = {
            "antigravity_account": rec.get("name") or email,
            "email": email,
            "tier": quota.get("subscription_tier"),
            "last_updated_iso": _iso_from_unix(last),
            "stale": isinstance(last, (int, float)) and (time.time() - float(last)) > STALE_AFTER_S,
            "source": "direct",
        }
        if quota.get("models_count"):
            extra["models_count"] = int(quota["models_count"])
        if rec.get("auth_error"):
            return ProviderSnapshot(
                provider=self.id,
                account=account_label,
                status=UNAUTHORIZED,
                extra=extra,
                error=str(rec["auth_error"]),
            )
        if quota.get("is_forbidden"):
            reason = quota.get("forbidden_reason") or "账号被封禁或受限"
            extra["validation_blocked"] = bool(quota.get("validation_blocked"))
            if extra["validation_blocked"]:
                # The OAuth grant is fine; Google gates the quota API until the owner finishes a browser step.
                reason = "授权正常，但 Google 要求这个账号先完成一次验证才能读取额度（VALIDATION_REQUIRED）。重新授权解决不了，请点「去 Google 验证」，在浏览器里按提示完成后再点「重新检查」"
            extra["forbidden"] = True
            vurl = agc.extract_validation_url(quota.get("validation_url") or "") if extra["validation_blocked"] else None
            if vurl:
                extra["validation_url"] = vurl
            return ProviderSnapshot(
                provider=self.id,
                account=account_label,
                status=ERROR,
                extra=extra,
                error=reason if extra["validation_blocked"] else f"Antigravity 拒绝访问：{reason}",
            )
        metrics = parse_quota(quota)
        if error_override and not metrics:
            return ProviderSnapshot(
                provider=self.id,
                account=account_label,
                status=ERROR,
                extra=extra,
                error=error_override,
            )
        if not metrics:
            return ProviderSnapshot(
                provider=self.id,
                account=account_label,
                status=NOT_CONFIGURED,
                extra=extra,
                error="还没有这个账号的额度数据，请点击刷新",
            )
        if error_override:
            extra["refresh_error"] = error_override
        if quota.get("summary_blocked"):
            # 5h quota read per model; the weekly summary waits for the owner's Google verification.
            extra["validation_blocked"] = True
            extra["summary_blocked"] = True
            vurl = agc.extract_validation_url(quota.get("validation_url") or "")
            if vurl:
                extra["validation_url"] = vurl
        return ProviderSnapshot(
            provider=self.id,
            account=account_label,
            status=OK,
            metrics=metrics,
            updated_at_iso=extra["last_updated_iso"] or "",
            extra=extra,
        )

    def _in_validation_cooldown(self, quota: dict[str, Any], *, now: float | None = None) -> bool:
        if not quota.get("validation_blocked"):
            return False
        until = quota.get("validation_blocked_until")
        if not isinstance(until, (int, float)):
            return False
        return float(until) > (time.time() if now is None else now)

    def refresh_account(
        self,
        email: str,
        *,
        account_label: str | None = None,
        force: bool = True,
        bypass_cooldown: bool = True,
        min_age_seconds: float | None = None,
    ) -> ProviderSnapshot:
        """Fetch live quota from Google for one authorized Antigravity account."""
        key = _norm_email(email)
        label = account_label or key
        with self._lock_for(key):
            rec = self.store.get_internal(key)
            if not rec:
                return ProviderSnapshot(
                    provider=self.id,
                    account=label,
                    status=NOT_CONFIGURED,
                    error="该邮箱尚未授权 Antigravity",
                )
            quota = rec.get("quota") if isinstance(rec.get("quota"), dict) else {}
            now = time.time()
            last = float(quota.get("last_updated") or 0)
            age = now - last
            floor = float(min_age_seconds) if min_age_seconds is not None else float(
                FORCE_FLOOR_S if force else self.min_refresh_seconds
            )
            if quota and not rec.get("auth_error") and age < floor:
                return self._record_to_snapshot(rec, label)
            if not bypass_cooldown and quota and not rec.get("auth_error") and self._in_validation_cooldown(quota, now=now):
                return self._record_to_snapshot(rec, label)

            tok = rec.get("token") if isinstance(rec.get("token"), dict) else {}
            cached_pid = tok.get("project_id")
            existing_tier = quota.get("subscription_tier")
            existing_raw = quota.get("raw_tier")

            try:
                access = self._ensure_access_token(key, rec, force_refresh=False)
                try:
                    fresh_quota, new_pid = agc.fetch_quota(
                        access,
                        cached_project_id=cached_pid,
                        existing_tier=existing_tier,
                        existing_raw_tier=existing_raw,
                        http_call=self._http_call,
                    )
                except agc.AntigravityAuthError:
                    # Access token rejected early -> force refresh once and retry.
                    access = self._ensure_access_token(key, rec, force_refresh=True)
                    fresh_quota, new_pid = agc.fetch_quota(
                        access,
                        cached_project_id=cached_pid,
                        existing_tier=existing_tier,
                        existing_raw_tier=existing_raw,
                        http_call=self._http_call,
                    )
            except agc.AntigravityAuthError as exc:
                self.store.upsert(key, auth_error=str(exc))
                updated = self.store.get_internal(key) or rec
                return self._record_to_snapshot(updated, label)
            except agc.AntigravityConfigError as exc:
                return self._record_to_snapshot(rec, label, error_override=str(exc))
            except agc.AntigravityError as exc:
                return self._record_to_snapshot(rec, label, error_override=str(exc))

            if fresh_quota.get("validation_blocked"):
                fresh_quota = {**fresh_quota, "validation_blocked_until": int(time.time()) + VALIDATION_COOLDOWN_S}
            self.store.upsert(
                key,
                token={"project_id": new_pid} if new_pid else None,
                quota=fresh_quota,
                clear_auth_error=True,
            )
            updated = self.store.get_internal(key) or rec
            return self._record_to_snapshot(updated, label)

    def snapshot(self, account: str) -> ProviderSnapshot:
        email = (self._email_of(account) if self._email_of else None) or (account if "@" in account else None)
        if not email:
            return ProviderSnapshot(
                provider=self.id,
                account=account,
                status=NOT_CONFIGURED,
                error="账号邮箱未知，无法匹配 Antigravity 授权",
            )
        rec = self.store.get_internal(email)
        if not rec:
            return ProviderSnapshot(
                provider=self.id,
                account=account,
                status=NOT_CONFIGURED,
                error="该账号尚未授权 Antigravity（请在账号卡片或 Antigravity 页面点击「授权」）",
            )
        quota = rec.get("quota") if isinstance(rec.get("quota"), dict) else {}
        last = float(quota.get("last_updated") or 0)
        if not quota or (
            not rec.get("auth_error")
            and time.time() - last >= self.min_refresh_seconds
            and not self._in_validation_cooldown(quota)
        ):
            return self.refresh_account(email, account_label=account, force=False, bypass_cooldown=False)
        return self._record_to_snapshot(rec, account)

    def tools_settings(self) -> dict[str, Any]:
        """Kept empty for API compatibility; Antigravity quota no longer depends on Antigravity Tools."""
        return {}

    def all_accounts(
        self,
        *,
        refresh: bool = False,
        concurrency: int | None = None,
        min_age_seconds: float | None = None,
        pacing_seconds: float = BATCH_PACING_S,
    ) -> list[dict[str, Any]]:
        """Snapshots for every directly authorized Antigravity account.

        When `refresh=True`, refreshes accounts concurrently (default 5 workers, clamped 1..20),
        skips accounts currently in validation cooldown, and gently paces consecutive tasks on
        the same worker by `pacing_seconds`.
        """
        items = self.list_accounts()
        if not items:
            return []
        if not refresh:
            rows: list[dict[str, Any]] = []
            for item in items:
                email = item["email"]
                rec = self.store.get_internal(email)
                snap = (
                    self._record_to_snapshot(rec, email)
                    if rec
                    else ProviderSnapshot(provider=self.id, account=email, status=NOT_CONFIGURED)
                )
                rows.append(snap.to_dict())
            return rows

        workers = min(resolve_batch_concurrency(concurrency), len(items))
        worker_state = threading.local()

        def _refresh_one(email: str) -> dict[str, Any]:
            if getattr(worker_state, "used", False) and pacing_seconds > 0:
                time.sleep(pacing_seconds)
            worker_state.used = True
            snap = self.refresh_account(
                email,
                account_label=email,
                force=True,
                bypass_cooldown=False,
                min_age_seconds=min_age_seconds,
            )
            return snap.to_dict()

        if workers <= 1:
            return [_refresh_one(item["email"]) for item in items]

        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="ag-batch") as pool:
            futures = [pool.submit(_refresh_one, item["email"]) for item in items]
            return [fut.result() for fut in futures]


__all__ = [
    "AntigravityAccountStore",
    "AntigravityProvider",
    "BATCH_PACING_S",
    "DEFAULT_BATCH_CONCURRENCY",
    "MAX_BATCH_CONCURRENCY",
    "STALE_AFTER_S",
    "VALIDATION_COOLDOWN_S",
    "WINDOW_LABELS",
    "WINDOW_ORDER",
    "accounts_store_path",
    "parse_quota",
    "resolve_batch_concurrency",
]


def _cli_main(argv: list[str] | None = None) -> int:
    """Private local CLI used by the Windows desktop shell for standalone Antigravity switching."""
    import json
    import sys
    from . import netcfg

    args = sys.argv[1:] if argv is None else list(argv)
    if len(args) != 2 or args[0] != "export-cred":
        sys.stderr.write("usage: python3 -m providers.antigravity export-cred <email>\n")
        return 2
    email = args[1].strip()
    try:
        netcfg.apply_proxy_env()
    except Exception:
        pass
    try:
        cred = AntigravityProvider().export_fresh_credentials(email)
        sys.stdout.write(json.dumps({"ok": True, "cred": cred}, ensure_ascii=False) + "\n")
        return 0
    except agc.AntigravityAuthError as exc:
        sys.stdout.write(json.dumps({"ok": False, "kind": "auth", "error": str(exc)}, ensure_ascii=False) + "\n")
        return 1
    except agc.AntigravityConfigError as exc:
        sys.stdout.write(json.dumps({"ok": False, "kind": "config", "error": str(exc)}, ensure_ascii=False) + "\n")
        return 1
    except Exception as exc:  # noqa: BLE001
        sys.stdout.write(json.dumps({"ok": False, "kind": "error", "error": str(exc)}, ensure_ascii=False) + "\n")
        return 1


if __name__ == "__main__":
    raise SystemExit(_cli_main())
