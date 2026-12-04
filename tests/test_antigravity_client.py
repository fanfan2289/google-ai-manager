"""Offline unit tests for standalone Antigravity OAuth & Cloud Code quota client.

No network calls, no real credentials, no Antigravity Tools installation required.
Run:  python -m unittest tests/test_antigravity_client.py -v
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
import urllib.parse
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from providers import antigravity_client as agc  # noqa: E402
from providers.antigravity import AntigravityAccountStore, AntigravityProvider, parse_quota  # noqa: E402
from providers.base import ERROR, NOT_CONFIGURED, OK, UNAUTHORIZED  # noqa: E402

FAKE_CID = "1234567890-fakeclient.apps.googleusercontent.com"
FAKE_CSEC = "FAKE_OAUTH_CLIENT_SECRET_VALUE"


class OAuthConfigTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_save_load_and_mask_never_leaks_secret(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("GAM_ANTIGRAVITY_CLIENT_ID", None)
            os.environ.pop("GAM_ANTIGRAVITY_CLIENT_SECRET", None)
            self.assertFalse(agc.public_oauth_config_view(self.home)["configured"])

            pub = agc.save_oauth_client_config(client_id=FAKE_CID, client_secret=FAKE_CSEC, home=self.home)
            self.assertTrue(pub["configured"])
            self.assertEqual(pub["source"], "file")
            self.assertNotIn(FAKE_CSEC, json.dumps(pub))
            self.assertIn("…", pub["client_id_masked"])

            loaded = agc.load_oauth_client_config(self.home)
            self.assertEqual((loaded["client_id"], loaded["client_secret"]), (FAKE_CID, FAKE_CSEC))

    def test_accepts_google_installed_json_format(self) -> None:
        raw = json.dumps({"installed": {"client_id": FAKE_CID, "client_secret": FAKE_CSEC}})
        pub = agc.save_oauth_client_config(raw_json=raw, home=self.home)
        self.assertTrue(pub["configured"])
        loaded = agc.load_oauth_client_config(self.home)
        self.assertEqual(loaded["client_id"], FAKE_CID)

    def test_env_overrides_file(self) -> None:
        agc.save_oauth_client_config(client_id=FAKE_CID, client_secret=FAKE_CSEC, home=self.home)
        with mock.patch.dict(
            os.environ,
            {"GAM_ANTIGRAVITY_CLIENT_ID": "env-client-id-1234567890", "GAM_ANTIGRAVITY_CLIENT_SECRET": "ENV_SECRET"},
        ):
            cfg = agc.load_oauth_client_config(self.home)
            self.assertEqual(cfg["source"], "env")
            self.assertEqual(cfg["client_id"], "env-client-id-1234567890")
            pub = agc.public_oauth_config_view(self.home)
            self.assertEqual(pub["source"], "env")
            self.assertNotIn("ENV_SECRET", json.dumps(pub))

    def test_rejects_incomplete_or_bad_config(self) -> None:
        with self.assertRaises(agc.AntigravityConfigError):
            agc.save_oauth_client_config(client_id=FAKE_CID, client_secret="", home=self.home)
        with self.assertRaises(agc.AntigravityConfigError):
            agc.save_oauth_client_config(raw_json="{bad json", home=self.home)


class OAuthFlowHelpersTests(unittest.TestCase):
    def test_auth_url_contains_aicode_scope_and_hint(self) -> None:
        url = agc.build_auth_url(FAKE_CID, "http://localhost:9999/oauth-callback", "state-abc", login_hint="pro@example.com")
        parsed = urllib.parse.urlparse(url)
        qs = urllib.parse.parse_qs(parsed.query)
        self.assertEqual(qs["client_id"], [FAKE_CID])
        self.assertEqual(qs["state"], ["state-abc"])
        self.assertEqual(qs["login_hint"], ["pro@example.com"])
        self.assertEqual(qs["access_type"], ["offline"])
        scopes = qs["scope"][0].split()
        self.assertIn("https://www.googleapis.com/auth/aicode", scopes)
        self.assertIn("https://www.googleapis.com/auth/cclog", scopes)
        self.assertIn("https://www.googleapis.com/auth/cloud-platform", scopes)

    def test_normalize_oauth_code_accepts_redirect_url_or_bare_code(self) -> None:
        self.assertEqual(
            agc.normalize_oauth_code("http://localhost:54321/oauth-callback?state=s1&code=4/0AFAKECODE123456"),
            "4/0AFAKECODE123456",
        )
        self.assertEqual(agc.normalize_oauth_code("4/0AFAKECODE123456"), "4/0AFAKECODE123456")
        with self.assertRaises(agc.AntigravityError):
            agc.normalize_oauth_code("short")

    def test_exchange_code_retries_5xx_not_4xx(self) -> None:
        calls = []

        def fake_http(url, **kw):
            calls.append(url)
            if len(calls) == 1:
                return 503, "unavailable"
            return 200, json.dumps({"access_token": "tok-1", "refresh_token": "ref-1", "expires_in": 3600})

        res = agc.exchange_code(FAKE_CID, FAKE_CSEC, "code-1234567890", "http://localhost:1/oauth-callback",
                                http_call=fake_http, sleep=lambda _: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["access_token"], "tok-1")
        self.assertEqual(res["refresh_token"], "ref-1")

        calls.clear()

        def fake_400(url, **kw):
            calls.append(url)
            return 400, json.dumps({"error": "invalid_grant", "error_description": "expired"})

        with self.assertRaises(agc.AntigravityAuthError):
            agc.exchange_code(FAKE_CID, FAKE_CSEC, "code-1234567890", "http://localhost:1/oauth-callback",
                              http_call=fake_400, sleep=lambda _: None)
        self.assertEqual(len(calls), 1)

    def test_refresh_retries_invalid_grant_once_and_preserves_refresh_token(self) -> None:
        calls = []

        def fake_http(url, **kw):
            calls.append(1)
            if len(calls) == 1:
                return 400, json.dumps({"error": "invalid_grant"})
            return 200, json.dumps({"access_token": "new-tok", "expires_in": 1800})

        res = agc.refresh_access_token(FAKE_CID, FAKE_CSEC, "orig-refresh", http_call=fake_http, sleep=lambda _: None)
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["access_token"], "new-tok")
        self.assertEqual(res["refresh_token"], "orig-refresh")


class TierAndQuotaApiTests(unittest.TestCase):
    def test_normalize_subscription_tier_matches_antigravity_manager(self) -> None:
        self.assertEqual(agc.normalize_subscription_tier("free-tier"), "FREE")
        self.assertEqual(agc.normalize_subscription_tier("Antigravity Starter Quota"), "FREE")
        self.assertEqual(agc.normalize_subscription_tier("g1-pro-tier"), "PRO")
        self.assertEqual(agc.normalize_subscription_tier("Google AI Pro"), "PRO")
        self.assertEqual(agc.normalize_subscription_tier("g1-ultra-tier"), "ULTRA")
        self.assertEqual(agc.normalize_subscription_tier("GOOGLE_ONE_HELIUM"), "ULTRA")
        self.assertEqual(agc.normalize_subscription_tier("standard-tier"), "ENTERPRISE")
        self.assertEqual(agc.normalize_subscription_tier("GCP_GE_PAYGO_TIER"), "ENTERPRISE")
        self.assertEqual(agc.resolve_subscription_tier("unknown-tier"), "FREE")

    def test_fetch_quota_daily_to_sandbox_fallback_and_3p_isolation(self) -> None:
        seen = []

        def fake_http(url, **kw):
            seen.append(url)
            if "loadCodeAssist" in url:
                return 200, json.dumps({
                    "cloudaicompanionProject": "proj-123",
                    "paidTier": {"id": "g1-pro-tier", "name": "Google AI Pro"},
                })
            if "fetchAvailableModels" in url:
                # Only Gemini active (no Claude/GPT) -> 3P group must be dropped
                return 200, json.dumps({
                    "agentModelSorts": [{"groups": [{"modelIds": ["gemini-3.8-flash"]}]}],
                    "models": {
                        "gemini-3.8-flash": {"quotaInfo": {"remainingFraction": 0.9}},
                        "claude-sonnet-disabled": {"disabled": True},
                    },
                })
            if "retrieveUserQuotaSummary" in url:
                if "sandbox" not in url:
                    return 503, "daily down"
                return 200, json.dumps({
                    "groups": [
                        {
                            "displayName": "Gemini Models",
                            "buckets": [
                                {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.85, "resetTime": "2026-12-02T00:00:00Z"},
                                {"bucketId": "gemini-weekly", "window": "weekly", "resetTime": "2026-12-07T00:00:00Z"},  # proto3 omitted 0.0
                            ],
                        },
                        {
                            "displayName": "Claude and GPT models",
                            "buckets": [{"bucketId": "3p-5h", "window": "5h", "remainingFraction": 1.0}],
                        },
                    ]
                })
            raise AssertionError(f"Unexpected URL: {url}")

        quota, pid = agc.fetch_quota("fake-access", http_call=fake_http, sleep=lambda _: None)
        self.assertEqual(pid, "proj-123")
        self.assertEqual(quota["subscription_tier"], "PRO")
        self.assertFalse(quota["is_forbidden"])
        # 3P group isolated out because fetchAvailableModels had no Claude/GPT
        self.assertEqual([g["display_name"] for g in quota["quota_groups"]], ["Gemini Models"])
        ms = parse_quota(quota)
        self.assertEqual([m.key for m in ms], ["ag_gemini-5h", "ag_gemini-weekly"])
        self.assertEqual(ms[0].remaining_fraction, 0.85)
        self.assertEqual(ms[1].remaining_fraction, 0.0)
        self.assertEqual(ms[1].detail, "已用尽")
        self.assertTrue(any("sandbox" in u for u in seen))

    def test_fetch_quota_403_validation_and_fallback_from_models(self) -> None:
        def fake_403(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({"currentTier": {"id": "free-tier"}})
            return 403, json.dumps({"error": {"message": "VALIDATION_REQUIRED: verify your account"}})

        q, _ = agc.fetch_quota("fake-access", http_call=fake_403, sleep=lambda _: None)
        self.assertTrue(q["is_forbidden"])
        self.assertTrue(q["validation_blocked"])
        self.assertIn("VALIDATION_REQUIRED", q["forbidden_reason"])

        def fake_no_summary(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({"paidTier": {"id": "g1-ultra-tier"}})
            if "fetchAvailableModels" in url:
                return 200, json.dumps({
                    "models": {
                        "gemini-4-neon": {"quotaInfo": {"remainingFraction": 0.42, "resetTime": "2026-12-02T01:00:00Z"}},
                        "claude-sonnet-4-6": {"quotaInfo": {"resetTime": "2026-12-02T02:00:00Z"}},  # 0.0 omitted
                    }
                })
            return 500, "summary error"

        q2, _ = agc.fetch_quota("fake-access", http_call=fake_no_summary, sleep=lambda _: None)
        self.assertEqual(q2["subscription_tier"], "ULTRA")
        self.assertEqual(len(q2["quota_groups"]), 2)
        ms = parse_quota(q2)
        by_key = {m.key: m for m in ms}
        self.assertAlmostEqual(by_key["ag_gemini-5h"].remaining_fraction, 0.42)
        self.assertEqual(by_key["ag_3p-5h"].remaining_fraction, 0.0)

    def test_null_paid_and_current_tier_is_free_and_summary_403_not_masked(self) -> None:
        models_body = {"models": {"gemini-4-neon": {"quotaInfo": {"remainingFraction": 0.4}}}}

        def fake_unverified(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({
                    "allowedTiers": [{"id": "standard-tier", "name": "Antigravity", "isDefault": True}],
                    "ineligibleTiers": [{"tierId": "free-tier", "reasonCode": "VALIDATION_REQUIRED"}],
                })
            if "fetchAvailableModels" in url:
                return 200, json.dumps(models_body)
            if "retrieveUserQuotaSummary" in url:
                return 403, json.dumps({"error": {"code": 403, "message": "Verify your account to continue.",
                                                  "details": [{"reason": "VALIDATION_REQUIRED"}]}})
            raise AssertionError(url)

        # Summary gated, but the models endpoint still carries real per-model quota: show it, flag the gate.
        q, _ = agc.fetch_quota("fake-access", http_call=fake_unverified, sleep=lambda _: None)
        self.assertEqual(q["subscription_tier"], "FREE")
        self.assertEqual(q["raw_tier"], "free-tier")
        self.assertFalse(q["is_forbidden"])
        self.assertTrue(q["validation_blocked"])
        self.assertTrue(q["summary_blocked"])
        by_key = {m.key: m for m in parse_quota(q)}
        self.assertAlmostEqual(by_key["ag_gemini-5h"].remaining_fraction, 0.4)

        # No model-level quota to fall back on: the block is reported, never a fake 100%.
        models_body = {"models": {"gemini-4-neon": {}}}
        q2, _ = agc.fetch_quota("fake-access", http_call=fake_unverified, sleep=lambda _: None)
        self.assertTrue(q2["is_forbidden"])
        self.assertTrue(q2["validation_blocked"])
        self.assertEqual(q2["quota_groups"], [])

    def test_summary_403_without_validation_stays_forbidden(self) -> None:
        def fake(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({"paidTier": {"id": "g1-pro-tier"}})
            if "fetchAvailableModels" in url:
                return 200, json.dumps({"models": {"gemini-4": {"quotaInfo": {"remainingFraction": 0.9}}}})
            return 403, json.dumps({"error": {"code": 403, "message": "PERMISSION_DENIED"}})

        q, _ = agc.fetch_quota("fake-access", http_call=fake, sleep=lambda _: None)
        self.assertTrue(q["is_forbidden"])
        self.assertFalse(q["validation_blocked"])
        self.assertEqual(q["quota_groups"], [])

    def test_model_level_window_follows_reset_time(self) -> None:
        now = 1_800_000_000.0  # fixed clock
        iso = lambda dt: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + dt))
        self.assertEqual(agc._window_for_reset(iso(3 * 3600), now), "5h")
        self.assertEqual(agc._window_for_reset(iso(7 * 86400), now), "weekly")  # free tier: weekly only
        self.assertEqual(agc._window_for_reset(iso(-60), now), "5h")
        self.assertEqual(agc._window_for_reset("", now), "5h")

    def test_extract_validation_url_only_trusts_google_https(self) -> None:
        body = json.dumps({"error": {"code": 403, "message": "VALIDATION_REQUIRED", "details": [
            {"metadata": {"validation_url": "https://accounts.google.com/signin/continue?x=1"}}]}})
        self.assertEqual(agc.extract_validation_url(body), "https://accounts.google.com/signin/continue?x=1")
        self.assertEqual(agc.extract_validation_url({"validationUrl": "https://support.google.com/a"}),
                         "https://support.google.com/a")
        self.assertEqual(agc.extract_validation_url("see https://support.google.com/x/y. ok"),
                         "https://support.google.com/x/y")
        for bad in ("https://evil.example.com/x", "http://accounts.google.com/x",
                    "https://google.com.evil.example/x", "https://user:pw@accounts.google.com/x",
                    "javascript:alert(1)"):
            self.assertIsNone(agc.extract_validation_url({"validation_url": bad}), bad)
        self.assertIsNone(agc.extract_validation_url("no link here"))

    def test_fetch_quota_carries_validation_url(self) -> None:
        def fake(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({"ineligibleTiers": [{
                    "tierId": "free-tier", "reasonCode": "VALIDATION_REQUIRED",
                    "validationUrl": "https://accounts.google.com/verify-from-lca"}]})
            return 403, json.dumps({"error": {"message": "VALIDATION_REQUIRED: verify your account"}})

        q, _ = agc.fetch_quota("fake-access", http_call=fake, sleep=lambda _: None)
        self.assertTrue(q["validation_blocked"])
        self.assertEqual(q["validation_url"], "https://accounts.google.com/verify-from-lca")

        def fake_body(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({"currentTier": {"id": "free-tier"}})
            return 403, json.dumps({"error": {"message": "VALIDATION_REQUIRED", "details": [
                {"metadata": {"validation_url": "https://accounts.google.com/from-403"}}]}})

        q2, _ = agc.fetch_quota("fake-access", http_call=fake_body, sleep=lambda _: None)
        self.assertEqual(q2["validation_url"], "https://accounts.google.com/from-403")


class ProviderAndOAuthManagerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.home = Path(self.tmp.name)
        agc.save_oauth_client_config(client_id=FAKE_CID, client_secret=FAKE_CSEC, home=self.home)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_provider_refreshes_expired_token_and_never_leaks_tokens(self) -> None:
        calls = []

        def fake_http(url, **kw):
            calls.append(url)
            if url == agc.TOKEN_URL:
                return 200, json.dumps({"access_token": "FRESH_SECRET_TOK", "expires_in": 3600})
            if "loadCodeAssist" in url:
                return 200, json.dumps({"cloudaicompanionProject": "p1", "paidTier": {"id": "g1-pro-tier"}})
            if "fetchAvailableModels" in url:
                return 200, json.dumps({"models": {"gemini-4": {}, "claude-opus": {}}})
            if "retrieveUserQuotaSummary" in url:
                return 200, json.dumps({
                    "groups": [{
                        "displayName": "Gemini Models",
                        "buckets": [{"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.77}],
                    }]
                })
            raise AssertionError(url)

        emails = {"main": "pro@example.com"}
        p = AntigravityProvider(email_of=emails.get, home=self.home, http_call=fake_http)
        p.store.upsert(
            "pro@example.com",
            name="Pro User",
            token={"access_token": "EXPIRED_TOK", "refresh_token": "SECRET_REFRESH", "expiry_ts": 1},
        )
        snap = p.snapshot("main")
        self.assertEqual(snap.status, OK)
        self.assertEqual(snap.extra["tier"], "PRO")
        self.assertEqual(snap.metrics[0].remaining_fraction, 0.77)
        dumped = json.dumps(snap.to_dict())
        self.assertNotIn("FRESH_SECRET_TOK", dumped)
        self.assertNotIn("SECRET_REFRESH", dumped)
        self.assertNotIn("EXPIRED_TOK", dumped)
        self.assertIn(agc.TOKEN_URL, calls)

        # list_accounts must also strip token block
        listed = json.dumps(p.list_accounts())
        self.assertNotIn("SECRET_REFRESH", listed)
        self.assertNotIn("FRESH_SECRET_TOK", listed)

    def test_provider_marks_unauthorized_on_revoked_token(self) -> None:
        def fake_revoked(url, **kw):
            if url == agc.TOKEN_URL:
                return 400, json.dumps({"error": "invalid_grant"})
            return 401, "unauthorized"

        p = AntigravityProvider(email_of={"main": "pro@example.com"}.get, home=self.home, http_call=fake_revoked)
        p.store.upsert(
            "pro@example.com",
            token={"access_token": "OLD", "refresh_token": "REVOKED", "expiry_ts": int(time.time()) + 3600},
        )
        snap = p.refresh_account("pro@example.com", force=True)
        self.assertEqual(snap.status, UNAUTHORIZED)
        self.assertIn("invalid_grant", snap.error)

    def test_validation_block_exposes_link_not_tokens(self) -> None:
        def fake(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({"currentTier": {"id": "free-tier"}})
            return 403, json.dumps({"error": {"message": "VALIDATION_REQUIRED", "details": [
                {"metadata": {"validation_url": "https://accounts.google.com/from-403"}}]}})

        p = AntigravityProvider(email_of={}.get, home=self.home, http_call=fake)
        p.store.upsert("v@example.com", token={"access_token": "LIVE_TOK", "refresh_token": "R_TOK",
                                               "expiry_ts": int(time.time()) + 3600})
        snap = p.refresh_account("v@example.com", force=True)
        self.assertEqual(snap.status, ERROR)
        self.assertTrue(snap.extra["validation_blocked"])
        self.assertTrue(snap.extra["forbidden"])
        self.assertEqual(snap.extra["validation_url"], "https://accounts.google.com/from-403")
        dumped = json.dumps(snap.to_dict())
        self.assertNotIn("LIVE_TOK", dumped)
        self.assertNotIn("R_TOK", dumped)

    def test_summary_only_validation_keeps_5h_quota_ok(self) -> None:
        def fake(url, **kw):
            if "loadCodeAssist" in url:
                return 200, json.dumps({"paidTier": {"id": "g1-pro-tier"}})
            if "fetchAvailableModels" in url:
                return 200, json.dumps({"models": {"gemini-4": {"quotaInfo": {"remainingFraction": 0.7}}}})
            return 403, json.dumps({"error": {"message": "VALIDATION_REQUIRED", "details": [
                {"metadata": {"validation_url": "https://accounts.google.com/from-403"}}]}})

        p = AntigravityProvider(email_of={}.get, home=self.home, http_call=fake)
        p.store.upsert("w@example.com", token={"access_token": "LIVE_TOK", "refresh_token": "R_TOK",
                                               "expiry_ts": int(time.time()) + 3600})
        snap = p.refresh_account("w@example.com", force=True)
        self.assertEqual(snap.status, OK)
        self.assertTrue(snap.extra["summary_blocked"])
        self.assertTrue(snap.extra["validation_blocked"])
        self.assertEqual(snap.extra["validation_url"], "https://accounts.google.com/from-403")
        self.assertAlmostEqual(snap.metrics[0].remaining_fraction, 0.7)

    def test_loopback_oauth_callback_and_manual_code(self) -> None:
        def fake_http(url, **kw):
            if url == agc.TOKEN_URL:
                return 200, json.dumps({"access_token": "AT1", "refresh_token": "RT1", "expires_in": 3600})
            if url == agc.USERINFO_URL:
                return 200, json.dumps({"email": "new@example.com", "name": "New User"})
            if "loadCodeAssist" in url:
                return 200, json.dumps({"paidTier": {"id": "g1-pro-tier"}})
            if "fetchAvailableModels" in url:
                return 200, json.dumps({"models": {"gemini-4": {}}})
            if "retrieveUserQuotaSummary" in url:
                return 200, json.dumps({"groups": [{"displayName": "Gemini Models", "buckets": [
                    {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.91}
                ]}]})
            raise AssertionError(url)

        p = AntigravityProvider(home=self.home, http_call=fake_http)
        job = p.oauth.start(email_hint="new@example.com")
        self.assertEqual(job["state"], "waiting")
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(job["url"]).query)
        redirect_uri = qs["redirect_uri"][0]
        state = qs["state"][0]

        # Bad state is rejected with 400
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(f"{redirect_uri}?state=wrong&code=4/0AFAKECODE123456", timeout=5)
        self.assertEqual(ctx.exception.code, 400)

        # Valid callback completes job and persists account + quota
        with urllib.request.urlopen(f"{redirect_uri}?state={state}&code=4/0AFAKECODE123456", timeout=5) as resp:
            self.assertEqual(resp.status, 200)

        deadline = time.time() + 5
        st = p.oauth.status(job["id"])
        while st["state"] in ("waiting", "finishing") and time.time() < deadline:
            time.sleep(0.05)
            st = p.oauth.status(job["id"])
        self.assertEqual(st["state"], "done")
        self.assertEqual(st["email"], "new@example.com")
        self.assertEqual(len(p.list_accounts()), 1)
        self.assertEqual(p.all_accounts()[0]["status"], OK)

        # Remove cleans up
        self.assertTrue(p.remove_account("new@example.com"))
        self.assertEqual(p.list_accounts(), [])

    def test_fetch_quota_runs_three_endpoints_concurrently(self) -> None:
        import threading

        barrier = threading.Barrier(3, timeout=3.0)

        def fake_http(url, **kw):
            barrier.wait()  # only succeeds if all 3 calls are in flight simultaneously
            if "loadCodeAssist" in url:
                return 200, json.dumps({"cloudaicompanionProject": "p1", "paidTier": {"id": "g1-pro-tier"}})
            if "fetchAvailableModels" in url:
                return 200, json.dumps({"models": {"gemini-4": {}}})
            if "retrieveUserQuotaSummary" in url:
                return 200, json.dumps({"groups": [{"displayName": "Gemini Models", "buckets": [
                    {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.8}
                ]}]})
            raise AssertionError(url)

        q, pid = agc.fetch_quota("fake-tok", cached_project_id="p1", http_call=fake_http, sleep=lambda _: None)
        self.assertEqual(pid, "p1")
        self.assertEqual(q["subscription_tier"], "PRO")
        self.assertEqual(len(q["quota_groups"]), 1)

    def test_all_accounts_refreshes_in_parallel_and_skips_validation_cooldown(self) -> None:
        import threading
        from providers.antigravity import resolve_batch_concurrency

        self.assertEqual(resolve_batch_concurrency(0), 1)
        self.assertEqual(resolve_batch_concurrency(99), 20)
        self.assertEqual(resolve_batch_concurrency(4), 4)

        # 3 normal accounts must enter fetch concurrently + 1 validation-cooldown account must be skipped in batch.
        barrier = threading.Barrier(3, timeout=3.0)
        seen_tokens: list[str] = []
        seen_lock = threading.Lock()

        def fake_http(url, **kw):
            tok = (kw.get("headers") or {}).get("Authorization", "")
            if "loadCodeAssist" in url:
                with seen_lock:
                    seen_tokens.append(tok)
                if "TOK_COOLDOWN" not in tok:
                    barrier.wait()
                return 200, json.dumps({"paidTier": {"id": "g1-pro-tier"}})
            if "fetchAvailableModels" in url:
                return 200, json.dumps({"models": {"gemini-4": {}}})
            if "retrieveUserQuotaSummary" in url:
                return 200, json.dumps({"groups": [{"displayName": "Gemini Models", "buckets": [
                    {"bucketId": "gemini-5h", "window": "5h", "remainingFraction": 0.5}
                ]}]})
            raise AssertionError(url)

        p = AntigravityProvider(home=self.home, http_call=fake_http)
        future_exp = int(time.time()) + 3600
        for idx in (1, 2, 3):
            p.store.upsert(
                f"u{idx}@example.com",
                token={"access_token": f"TOK_{idx}", "refresh_token": f"RT_{idx}", "expiry_ts": future_exp},
                quota={"last_updated": 0, "quota_groups": []},
            )
        p.store.upsert(
            "u4@example.com",
            token={"access_token": "TOK_COOLDOWN", "refresh_token": "RT_4", "expiry_ts": future_exp},
            quota={
                "last_updated": int(time.time()) - 120,
                "is_forbidden": True,
                "validation_blocked": True,
                "validation_blocked_until": int(time.time()) + 300,
                "quota_groups": [],
            },
        )

        rows = p.all_accounts(refresh=True, concurrency=5, pacing_seconds=0)
        self.assertEqual([r["account"] for r in rows], [f"u{i}@example.com" for i in (1, 2, 3, 4)])
        self.assertEqual([r["status"] for r in rows[:3]], [OK, OK, OK])
        self.assertEqual(rows[3]["status"], ERROR)
        # Cooldown account was skipped during batch refresh
        self.assertFalse(any("TOK_COOLDOWN" in t for t in seen_tokens))

        # Single-account manual recheck bypasses cooldown
        snap = p.refresh_account("u4@example.com", force=True, bypass_cooldown=True)
        self.assertEqual(snap.status, OK)
        self.assertTrue(any("TOK_COOLDOWN" in t for t in seen_tokens))

    def test_export_fresh_credentials_refreshes_when_id_token_missing(self) -> None:
        calls: list[str] = []

        def fake_http(url, **kw):
            calls.append(url)
            self.assertIn("oauth2.googleapis.com/token", url)
            return 200, json.dumps({
                "access_token": "NEW_AT",
                "id_token": "NEW_ID_JWT",
                "expires_in": 3600,
                "token_type": "Bearer",
            })

        p = AntigravityProvider(home=self.home, http_call=fake_http)
        p.save_oauth_config(client_id="fake-cid.apps.googleusercontent.com", client_secret="fake-secret")
        p.store.upsert(
            "pro@example.com",
            token={"access_token": "OLD_AT", "refresh_token": "RT_PRO", "expiry_ts": int(time.time()) + 3600},
        )
        cred = p.export_fresh_credentials("Pro@Example.com")
        self.assertEqual(len(calls), 1)
        self.assertEqual(cred["email"], "pro@example.com")
        self.assertEqual(cred["access_token"], "NEW_AT")
        self.assertEqual(cred["refresh_token"], "RT_PRO")
        self.assertEqual(cred["id_token"], "NEW_ID_JWT")
        # Second call reuses cached id_token + fresh access_token without another HTTP call
        cred2 = p.export_fresh_credentials("pro@example.com")
        self.assertEqual(len(calls), 1)
        self.assertEqual(cred2["id_token"], "NEW_ID_JWT")


if __name__ == "__main__":
    unittest.main()
