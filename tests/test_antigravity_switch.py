"""Offline tests for standalone desktop_app/antigravity_switch.py (zero Antigravity Tools dependency).

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "desktop_app"))

import antigravity_switch as ags  # noqa: E402

_NO_DESKTOP = {
    "ag_pids": set(),
    "ls_pids": set(),
    "desktop_running": False,
    "desktop_email": None,
    "storage_mtime": None,
    "log_size": 0,
    "bootstrap": None,
    "desktop_logged_out": False,
}

_FAKE_CRED = {
    "email": "new@example.com",
    "access_token": "FAKE_ACCESS_TOKEN",
    "refresh_token": "FAKE_REFRESH_TOKEN",
    "id_token": "FAKE_ID_TOKEN",
    "expiry_ts": 1800000000,
    "token_type": "Bearer",
}


class AntigravitySwitchTests(unittest.TestCase):
    def test_build_payloads_match_antigravity_2x_schema(self) -> None:
        jetski = ags.build_jetski_payload(_FAKE_CRED, now_ts=1799996400)
        self.assertEqual(jetski["auth_method"], "consumer")
        self.assertEqual(jetski["id_token_email"], "new@example.com")
        self.assertEqual(jetski["id_token"], "FAKE_ID_TOKEN")
        self.assertEqual(jetski["token"]["access_token"], "FAKE_ACCESS_TOKEN")
        self.assertEqual(jetski["token"]["refresh_token"], "FAKE_REFRESH_TOKEN")
        self.assertEqual(jetski["token"]["token_type"], "Bearer")
        self.assertEqual(jetski["token"]["expires_in"], 3600)
        self.assertTrue(jetski["token"]["expiry"].endswith(".000000Z"))

        oc = ags.build_oauth_creds_payload(_FAKE_CRED)
        self.assertEqual(oc["expiry_date"], 1800000000 * 1000)
        self.assertEqual(oc["id_token"], "FAKE_ID_TOKEN")
        self.assertIn("openid", oc["scope"])

        ga = ags.build_google_accounts_payload("new@example.com", {"active": "old@example.com", "old": ["a@example.com"]})
        self.assertEqual(ga, {"active": "new@example.com", "old": ["old@example.com", "a@example.com"]})

    def test_apply_credentials_writes_files_and_keyring(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            gdir = Path(td)
            with mock.patch.object(ags, "write_windows_credential") as cred_write:
                ags._apply_credentials(_FAKE_CRED, "classic", gemini_dir=gdir)
            cred_write.assert_called_once()
            target, user, blob = cred_write.call_args[0]
            self.assertEqual(target, ags.KEYRING_TARGET)
            self.assertEqual(user, ags.KEYRING_USER)
            self.assertEqual(ags._extract_email_from_cred_blob(blob), "new@example.com")
            self.assertEqual(ags._read_json_email(gdir / "jetski-standalone-oauth-token"), "new@example.com")
            self.assertEqual(ags._read_json_email(gdir / "google_accounts.json", "active"), "new@example.com")
            self.assertTrue((gdir / "oauth_creds.json").is_file())

            with mock.patch.object(ags, "write_windows_credential") as cred_write_cli:
                ags._apply_credentials(_FAKE_CRED, "agy", gemini_dir=gdir)
            cred_write_cli.assert_not_called()
            self.assertEqual(
                ags._read_json_email(gdir / "antigravity-cli" / "antigravity-oauth-token"),
                "new@example.com",
            )

    def test_parse_auth_bootstrap_and_reload(self) -> None:
        log = (
            "[2026-12-03 21:57:49] [AuthBootstrap] Loading Hub window URL: https://127.0.0.1:54234/c/abc\n"
            "[2026-12-03 21:57:58] [AuthBootstrap] Loading Hub window URL: "
            "https://127.0.0.1:52827/onboarding?login=true&redirect=%2Fc%2Fabc\n"
        )
        self.assertEqual(ags.parse_auth_bootstrap(log), "onboarding")
        log2 = log + "[2026-12-03 21:58:15] [AuthBootstrap] Loading Hub window URL: https://127.0.0.1:58418/c/abc\n"
        self.assertEqual(ags.parse_auth_bootstrap(log2), "hub")
        self.assertTrue(ags.log_shows_reload("Spawning: C:\\...\\language_server.exe --standalone"))
        self.assertTrue(ags.log_shows_reload("Starting app (v2.34.0) with dynamic port"))
        self.assertFalse(ags.log_shows_reload("[AutoUpdater] Update downloaded: 2.38.0"))

    def test_read_desktop_login_email(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "app_storage.json"
            p.write_text(json.dumps({"agy.onboarding.lastLoginUsername": "pro@example.com"}), encoding="utf-8")
            email, mtime = ags.read_desktop_login_email(p)
            self.assertEqual(email, "pro@example.com")
            self.assertIsNotNone(mtime)

            p.write_text(json.dumps({"agy.onboarding.lastLoginUsername": "not-an-email"}), encoding="utf-8")
            email2, _ = ags.read_desktop_login_email(p)
            self.assertIsNone(email2)

    def test_current_is_standalone_and_detects_mismatch_and_logged_out(self) -> None:
        ds_mismatch = {
            **_NO_DESKTOP,
            "ag_pids": {100},
            "desktop_running": True,
            "desktop_email": "old@example.com",
            "desktop_logged_out": False,
        }
        with mock.patch.object(ags, "_desktop_snapshot", return_value=ds_mismatch), \
             mock.patch.object(ags, "_read_stored_emails", return_value=("new@example.com", "cli@example.com")):
            res = ags.current()
        self.assertTrue(res["ok"])
        self.assertTrue(res["standalone"])
        self.assertEqual(res["current"], {"classic": "old@example.com", "agy": "cli@example.com"})
        self.assertTrue(res["classic_mismatch"])

        ds_logged_out = {**ds_mismatch, "desktop_logged_out": True}
        with mock.patch.object(ags, "_desktop_snapshot", return_value=ds_logged_out), \
             mock.patch.object(ags, "_read_stored_emails", return_value=("restricted@example.com", None)):
            res2 = ags.current()
        self.assertIsNone(res2["current"]["classic"])
        self.assertTrue(res2["desktop_logged_out"])
        self.assertTrue(res2["classic_mismatch"])

    def test_switch_rejects_bad_input_and_unsupported_ide(self) -> None:
        with mock.patch.object(ags, "_fetch_credentials") as fetch:
            self.assertFalse(ags.switch("not-an-email", "classic")["ok"])
            self.assertFalse(ags.switch("a@example.com; calc", "classic")["ok"])
            self.assertFalse(ags.switch("a@example.com", "--target")["ok"])
            res_ide = ags.switch("a@example.com", "ide")
            self.assertFalse(res_ide["ok"])
            self.assertEqual(res_ide["reason"], "unsupported_target")
            fetch.assert_not_called()

    def test_switch_offline_when_desktop_not_running(self) -> None:
        with mock.patch.object(ags, "_desktop_snapshot", return_value=_NO_DESKTOP), \
             mock.patch.object(ags, "_fetch_credentials", return_value=_FAKE_CRED), \
             mock.patch.object(ags, "_apply_credentials") as apply_mock, \
             mock.patch.object(ags, "_read_stored_emails", return_value=("new@example.com", None)):
            res = ags.switch("new@example.com", "classic")
        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "offline_write")
        self.assertEqual(res["current"]["classic"], "new@example.com")
        apply_mock.assert_called_once_with(_FAKE_CRED, "classic")

    def test_switch_hot_switches_language_server_and_reasserts_credentials(self) -> None:
        before_ds = {
            **_NO_DESKTOP,
            "ag_pids": {1000},
            "ls_pids": {2000},
            "desktop_running": True,
            "desktop_email": "old@example.com",
            "log_size": 120,
        }
        after_ds = {**before_ds, "ls_pids": {3000}, "desktop_email": "new@example.com"}
        after_log = (
            "[info] Spawning: C:\\...\\language_server.exe --standalone\n"
            "[info] [AuthBootstrap] Loading Hub window URL: https://127.0.0.1:54323/c/abc\n"
        )
        with mock.patch.object(ags, "_desktop_snapshot", side_effect=[before_ds, after_ds]), \
             mock.patch.object(ags, "_fetch_credentials", return_value=_FAKE_CRED), \
             mock.patch.object(ags, "_apply_credentials") as apply_mock, \
             mock.patch.object(ags, "_terminate_pids", return_value=1) as kill_mock, \
             mock.patch.object(ags, "_list_process_pids", return_value={"antigravity.exe": {1000}, "language_server.exe": {3000}}), \
             mock.patch.object(ags, "_read_log_tail", return_value=(after_log, 300)), \
             mock.patch.object(ags, "read_desktop_login_email", return_value=("new@example.com", 9999999999.0)), \
             mock.patch.object(ags, "_read_stored_emails", return_value=("new@example.com", None)), \
             mock.patch.object(ags, "HOT_SWITCH_REASSERT_DELAY", 0.0), \
             mock.patch.object(ags, "VERIFY_POLL_SECONDS", 0.05), \
             mock.patch.object(ags, "VERIFY_POLL_INTERVAL", 0.0):
            res = ags.switch("new@example.com", "classic")

        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "hot_switch")
        kill_mock.assert_called_once_with({2000})
        self.assertEqual(apply_mock.call_count, 2)  # pre-kill + post-kill re-assert

    def test_switch_falls_back_to_full_restart_if_hot_switch_does_not_respawn(self) -> None:
        before_ds = {
            **_NO_DESKTOP,
            "ag_pids": {1000},
            "ls_pids": {2000},
            "desktop_running": True,
            "desktop_email": "old@example.com",
            "log_size": 120,
        }
        after_restart_ds = {**before_ds, "ag_pids": {4000}, "ls_pids": {4001}, "desktop_email": "new@example.com"}
        restart_log = (
            "[info] Starting app (v2.34.0) with dynamic port\n"
            "[info] [AuthBootstrap] Loading Hub window URL: https://127.0.0.1:54323/c/abc\n"
        )
        # First poll sees no respawn; second poll (after full restart) sees new Antigravity + hub load.
        pids_seq = [
            {"antigravity.exe": {1000}, "language_server.exe": set()},
            {"antigravity.exe": {4000}, "language_server.exe": {4001}},
        ]
        log_seq = [("", 120), (restart_log, 400)]

        with mock.patch.object(ags, "_desktop_snapshot", side_effect=[before_ds, before_ds, after_restart_ds]), \
             mock.patch.object(ags, "_fetch_credentials", return_value=_FAKE_CRED), \
             mock.patch.object(ags, "_apply_credentials"), \
             mock.patch.object(ags, "_terminate_pids", return_value=1) as kill_mock, \
             mock.patch.object(ags, "_find_antigravity_exe", return_value=Path("C:/Antigravity.exe")), \
             mock.patch.object(ags, "_launch_antigravity", return_value=True) as launch_mock, \
             mock.patch.object(ags, "_list_process_pids", side_effect=pids_seq), \
             mock.patch.object(ags, "_read_log_tail", side_effect=log_seq), \
             mock.patch.object(ags, "read_desktop_login_email", return_value=("new@example.com", 9999999999.0)), \
             mock.patch.object(ags, "_read_stored_emails", return_value=("new@example.com", None)), \
             mock.patch.object(ags, "HOT_SWITCH_REASSERT_DELAY", 0.0), \
             mock.patch.object(ags, "VERIFY_POLL_SECONDS", 0.0), \
             mock.patch.object(ags, "FULL_RESTART_POLL_SECONDS", 0.05), \
             mock.patch.object(ags, "VERIFY_POLL_INTERVAL", 0.0):
            res = ags.switch("new@example.com", "classic")

        self.assertTrue(res["ok"])
        self.assertEqual(res["mode"], "full_restart")
        self.assertEqual(kill_mock.call_count, 2)
        launch_mock.assert_called_once()

    def test_switch_fails_honestly_when_google_restriction_bounces_to_onboarding(self) -> None:
        before_ds = {
            **_NO_DESKTOP,
            "ag_pids": {1000},
            "ls_pids": {2000},
            "desktop_running": True,
            "desktop_email": "old@example.com",
            "log_size": 120,
        }
        after_ds = {**before_ds, "ls_pids": {3000}, "desktop_logged_out": True}
        after_log = (
            "[info] Spawning: C:\\...\\language_server.exe --standalone\n"
            "[info] [AuthBootstrap] Loading Hub window URL: https://127.0.0.1:52827/onboarding?login=true&redirect=%2Fc%2F1\n"
        )
        with mock.patch.object(ags, "_desktop_snapshot", side_effect=[before_ds, after_ds]), \
             mock.patch.object(ags, "_fetch_credentials", return_value=_FAKE_CRED), \
             mock.patch.object(ags, "_apply_credentials"), \
             mock.patch.object(ags, "_terminate_pids", return_value=1), \
             mock.patch.object(ags, "_list_process_pids", return_value={"antigravity.exe": {1000}, "language_server.exe": {3000}}), \
             mock.patch.object(ags, "_read_log_tail", return_value=(after_log, 300)), \
             mock.patch.object(ags, "read_desktop_login_email", return_value=("old@example.com", 10.0)), \
             mock.patch.object(ags, "_read_stored_emails", return_value=("new@example.com", None)), \
             mock.patch.object(ags, "HOT_SWITCH_REASSERT_DELAY", 0.0), \
             mock.patch.object(ags, "VERIFY_POLL_SECONDS", 0.05), \
             mock.patch.object(ags, "VERIFY_POLL_INTERVAL", 0.0):
            res = ags.switch("new@example.com", "classic")

        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "auth_rejected")
        self.assertIsNone(res["current"]["classic"])
        self.assertIn("登录页", res["error"])

    def test_switch_reports_missing_authorization(self) -> None:
        with mock.patch.object(ags, "_desktop_snapshot", return_value=_NO_DESKTOP), \
             mock.patch.object(ags, "_fetch_credentials", side_effect=RuntimeError("尚未完成 Antigravity 授权")), \
             mock.patch.object(ags, "_read_stored_emails", return_value=(None, None)):
            res = ags.switch("unauth@example.com", "classic")
        self.assertFalse(res["ok"])
        self.assertEqual(res["reason"], "cred_unavailable")


if __name__ == "__main__":
    unittest.main()
