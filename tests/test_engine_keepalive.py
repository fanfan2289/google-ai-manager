"""Engine-level tests for the CLAIMED_MANUAL kernel keep-alive (mocked Colab; never touches real VMs).

Needs google-colab-cli importable (run with its uv venv python inside WSL):
    ~/.local/share/uv/tools/google-colab-cli/bin/python -m unittest tests.test_engine_keepalive -v
Skipped automatically elsewhere.
"""

from __future__ import annotations

import importlib.util
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
HAVE_COLAB = importlib.util.find_spec("colab_cli") is not None

if HAVE_COLAB:
    sys.path.insert(0, str(ROOT / "scripts"))
    sys.path.insert(0, str(ROOT))
    import colab_gpu_monitor as mon  # noqa: E402
    from providers import hold_keepalive as ka  # noqa: E402


class _Proc:
    def __init__(self, argv, **_kw):
        self.argv = argv
        self.returncode = None
        self.killed = False

    def communicate(self, input=None, timeout=None):  # noqa: A002
        self.input = input
        self.returncode = 0
        return "", ""

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True


@unittest.skipUnless(HAVE_COLAB, "google-colab-cli not importable in this interpreter")
class EngineKeepaliveTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        tmp = Path(self.tmp.name)
        self.live = [{"name": "gpuwork", "endpoint": "ep-hold"}]
        self.killed: list[str] = []
        self.popens: list[_Proc] = []

        def snap(name, _st):
            return {"account": name, "balance": 50.0, "rate_hourly": 0.0,
                    "assignments": [dict(a, hardware="G4", shape="STANDARD", variant="GPU") for a in self.live],
                    "eligible_gpus": [], "ineligible_gpus": [], "eligible_tpus": [],
                    "usage_error": None, "updated_at_iso": None}

        def terminate(*, acct_name, st, target_session, kill_orphans):
            self.killed.append(acct_name)
            self.live = []
            return 1, []

        def popen(argv, **kw):
            p = _Proc(argv, **kw)
            self.popens.append(p)
            return p

        self.patches = [
            mock.patch.object(mon, "CONFIG_PATH", tmp / "cfg.json"),
            mock.patch.object(mon, "HOLD_STATE_PATH", tmp / "hold.json"),
            mock.patch.object(mon.colab_meter, "_iter_states",
                              side_effect=lambda acct=None: [(acct or "main", object())]),
            mock.patch.object(mon.colab_provider, "fetch_account_snapshot", side_effect=snap),
            mock.patch.object(mon.colab_meter, "_terminate_account_sessions", side_effect=terminate),
            mock.patch.object(mon, "_send_windows_toast", lambda *a, **k: None),
            mock.patch.object(mon.subprocess, "Popen", side_effect=popen),
        ]
        for p in self.patches:
            p.start()
        self.engine = mon.MonitorEngine(mon.ProbeStore(tmp / "t.db"), mon.SSEBroker(), account="main",
                                        probe_disabled=True)
        self.engine.accounts.names = lambda: ["main"]

    def tearDown(self) -> None:
        self.engine._stop_event.set()
        for p in reversed(self.patches):
            p.stop()
        self.tmp.cleanup()

    def _hold(self, state: str, minutes: float = 120.0) -> None:
        now = time.time()
        self.engine.active_hold = {
            "account": "main", "endpoint": "ep-hold", "state": state, "gpu": "G4",
            "session_name": "gpuwork", "locked_at_ts": now - 600, "hold_minutes": 120,
            "expires_at_ts": now + minutes * 60.0, "ccu_at_lock": 50.0,
        }

    # ① scope
    def test_defaults_on_and_5_minutes(self):
        self.assertTrue(self.engine.config["manual_keepalive_on"])
        self.assertEqual(self.engine.config["manual_keepalive_sec"], 300)
        self.engine.update_config({"manual_keepalive_sec": 1, "manual_keepalive_on": False})
        self.assertEqual(self.engine.config["manual_keepalive_sec"], ka.MIN_INTERVAL_S)
        self.assertFalse(self.engine.config["manual_keepalive_on"])

    def test_claimed_manual_beats_on_hold_account(self):
        self._hold("CLAIMED_MANUAL")
        exp = self.engine.active_hold["expires_at_ts"]
        self.assertEqual(self.engine.keepalive.tick(), ka.OK)
        argv = self.popens[0].argv
        self.assertEqual(argv[1:], ["-a", "main", "exec", "-s", "gpuwork", "--timeout", str(ka.EXEC_TIMEOUT_S)])
        hold = self.engine.active_hold
        self.assertTrue(hold["last_keepalive_ok"])
        self.assertIn("last_keepalive_ts", hold)
        self.assertEqual(hold["expires_at_ts"], exp)  # never extended
        self.assertEqual(hold["state"], "CLAIMED_MANUAL")
        self.assertIn("last_keepalive_ts", self.engine.build_state_payload()["active_hold"])

    def test_holding_and_job_and_disabled_do_not_beat(self):
        for state in ("HOLDING", "CLAIMED_JOB"):
            self._hold(state)
            self.assertEqual(self.engine.keepalive.tick(), ka.SKIP)
        self._hold("CLAIMED_MANUAL")
        self.engine.update_config({"manual_keepalive_on": False})
        self.assertEqual(self.engine.keepalive.tick(), ka.SKIP)
        self.assertEqual(self.popens, [])

    def test_session_not_live_never_execs(self):
        self._hold("CLAIMED_MANUAL")
        self.live = [{"name": "gpuwork", "endpoint": "ep-other"}]
        self.assertEqual(self.engine.keepalive.tick(), ka.GONE)
        self.assertEqual(self.popens, [])

    # ② expiry
    def test_expiry_releases_and_stops_beats(self):
        self._hold("CLAIMED_MANUAL", minutes=-0.1)
        self.assertEqual(self.engine.keepalive.tick(), ka.SKIP)
        t = threading.Thread(target=self.engine._hold_watchdog_loop, daemon=True)
        t.start()
        for _ in range(50):
            if self.engine.active_hold is None:
                break
            time.sleep(0.1)
        self.engine._stop_event.set()
        t.join(3)
        self.assertIsNone(self.engine.active_hold)
        self.assertEqual(self.killed, ["main"])
        self.assertEqual(self.popens, [])

    # ③ a crashing keep-alive never affects the watchdog
    def test_watchdog_unaffected_by_failing_keepalive(self):
        self._hold("CLAIMED_MANUAL", minutes=-0.1)
        boom = mock.Mock(side_effect=RuntimeError("boom"))
        # Force the keep-alive past its own expiry check so it really hits the failing call
        # on every tick while the watchdog enforces the (already passed) hard stop.
        with mock.patch.object(self.engine.keepalive, "_list_live", boom), \
                mock.patch.object(ka, "eligible", return_value=(True, "")), \
                mock.patch.object(ka, "FAIL_RETRY_S", 0), mock.patch.object(ka, "MIN_INTERVAL_S", 0):
            ka_thread = threading.Thread(target=self.engine.keepalive.run, args=(self.engine._stop_event, 0.01),
                                         daemon=True)
            wd_thread = threading.Thread(target=self.engine._hold_watchdog_loop, daemon=True)
            ka_thread.start()
            wd_thread.start()
            for _ in range(50):
                if self.engine.active_hold is None:
                    break
                time.sleep(0.1)
            self.engine._stop_event.set()
            wd_thread.join(3)
            ka_thread.join(3)
        self.assertGreater(boom.call_count, 0)
        self.assertFalse(wd_thread.is_alive())
        self.assertIsNone(self.engine.active_hold)
        self.assertEqual(self.killed, ["main"])
        self.assertEqual(self.popens, [])

    # ④ release / emergency stop / stop fence further beats
    def test_release_hold_fences(self):
        self._hold("CLAIMED_MANUAL")
        self.assertEqual(self.engine.keepalive.tick(), ka.OK)
        self.engine.release_hold(reason="test")
        self.assertIsNone(self.engine.active_hold)
        # Even a stale hold record with the same endpoint must not get a beat any more.
        self._hold("CLAIMED_MANUAL")
        self.live = [{"name": "gpuwork", "endpoint": "ep-hold"}]
        self.engine.keepalive._next_ts = {}
        self.assertEqual(self.engine.keepalive.tick(), ka.SKIP)
        self.assertEqual(len(self.popens), 1)

    def test_emergency_stop_fences(self):
        self._hold("CLAIMED_MANUAL")
        self.engine.emergency_stop_all()
        self.assertTrue(self.engine.keepalive.is_fenced("ep-hold"))
        self.assertEqual(self.engine.keepalive.tick(), ka.SKIP)
        self.assertEqual(self.popens, [])

    def test_stop_fences_everything(self):
        self._hold("CLAIMED_MANUAL")
        self.engine.stop()
        self.assertEqual(self.engine.keepalive.tick(), ka.SKIP)
        self.assertEqual(self.popens, [])

    def test_read_only_backend_starts_no_keepalive_thread(self):
        self.engine.start()
        try:
            self.assertIsNone(self.engine._keepalive_thread)
        finally:
            self.engine.stop()


if __name__ == "__main__":
    unittest.main()
