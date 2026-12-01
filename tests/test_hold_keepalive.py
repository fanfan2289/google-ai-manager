"""Offline tests for the CLAIMED_MANUAL kernel keep-alive (providers/hold_keepalive.py).

No network, no Colab, no credentials: the colab CLI is replaced by fake processes.
Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import subprocess
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from providers import hold_keepalive as ka  # noqa: E402

T0 = 1_000_000.0


class FakeProc:
    def __init__(self, rc: int = 0, out: str = "", err: str = "", on_communicate=None, exc: Exception | None = None):
        self.returncode: int | None = None
        self._rc, self._out, self._err = rc, out, err
        self._on_communicate = on_communicate
        self._exc = exc
        self.killed = False
        self.input: str | None = None

    def communicate(self, input=None, timeout=None):  # noqa: A002 - mirrors Popen
        self.input = input
        if self._on_communicate:
            self._on_communicate()
        if self._exc:
            raise self._exc
        self.returncode = self._rc
        return self._out, self._err

    def poll(self):
        return self.returncode

    def kill(self):
        self.killed = True
        self.returncode = -9


class Harness:
    """A ManualKeepalive wired to in-memory fakes."""

    def __init__(self, state: str = "CLAIMED_MANUAL", *, minutes: float = 120, enabled: bool = True,
                 interval: int = 300) -> None:
        self.now = T0
        self.hold: dict | None = {
            "state": state, "account": "main", "session_name": "gpuwork", "endpoint": "ep-hold",
            "gpu": "G4", "locked_at_ts": T0 - 600, "expires_at_ts": T0 + minutes * 60,
        }
        self.enabled, self.interval = enabled, interval
        self.live = [{"name": "gpuwork", "endpoint": "ep-hold"}, {"name": "other", "endpoint": "ep-x"}]
        self.spawned: list[tuple[str, str]] = []
        self.procs: list[FakeProc] = []
        self.records: list[tuple] = []
        self.logs: list[str] = []
        self.next_proc = lambda: FakeProc()
        self.list_live_hook = None
        self.worker = ka.ManualKeepalive(
            get_hold=lambda: dict(self.hold) if self.hold else None,
            get_settings=lambda: (self.enabled, self.interval),
            list_live=self._list_live,
            spawn=self._spawn,
            record=lambda *a: self.records.append(a),
            log=self.logs.append,
            clock=lambda: self.now,
        )

    def _list_live(self, account):
        assert account == "main"
        if self.list_live_hook:
            self.list_live_hook()
        return list(self.live)

    def _spawn(self, account, session):
        self.spawned.append((account, session))
        proc = self.next_proc()
        self.procs.append(proc)
        return proc


class ScopeTests(unittest.TestCase):
    """① only CLAIMED_MANUAL holds get beats."""

    def test_claimed_manual_beats(self):
        h = Harness()
        self.assertEqual(h.worker.tick(), ka.OK)
        self.assertEqual(h.spawned, [("main", "gpuwork")])
        self.assertEqual(h.procs[0].input, ka.KEEPALIVE_CODE)
        self.assertTrue(ka.KEEPALIVE_CODE.strip())  # blank stdin would make `colab exec` skip the kernel
        self.assertEqual(h.records[-1][0], "ep-hold")
        self.assertTrue(h.records[-1][2])

    def test_holding_and_job_never_beat(self):
        for state in ("HOLDING", "CLAIMED_JOB", None):
            h = Harness(state)
            for _ in range(3):
                self.assertEqual(h.worker.tick(), ka.SKIP)
                h.now += 600
            self.assertEqual(h.spawned, [], state)

    def test_disabled_or_no_hold(self):
        h = Harness(enabled=False)
        self.assertEqual(h.worker.tick(), ka.SKIP)
        h = Harness()
        h.hold = None
        self.assertEqual(h.worker.tick(), ka.SKIP)
        self.assertEqual(h.spawned, [])

    def test_interval(self):
        h = Harness(interval=300)
        self.assertEqual(h.worker.tick(), ka.OK)
        h.now += 299
        self.assertEqual(h.worker.tick(), ka.SKIP)
        h.now += 1
        self.assertEqual(h.worker.tick(), ka.OK)
        self.assertEqual(len(h.spawned), 2)

    def test_interval_is_clamped(self):
        self.assertEqual(ka.clamp_interval(5), ka.MIN_INTERVAL_S)
        self.assertEqual(ka.clamp_interval(99999), ka.MAX_INTERVAL_S)
        self.assertEqual(ka.clamp_interval("bad"), ka.DEFAULT_INTERVAL_S)
        self.assertLess(ka.MAX_INTERVAL_S, 20 * 60)  # must beat Colab's ~20 min idle reclaim

    def test_exec_argv(self):
        self.assertEqual(ka.exec_argv("colab", "main", "gpuwork"),
                         ["colab", "-a", "main", "exec", "-s", "gpuwork", "--timeout", str(ka.EXEC_TIMEOUT_S)])


class LivenessTests(unittest.TestCase):
    """The session must be live with the hold's endpoint AND name before any `colab exec`."""

    def test_endpoint_gone_never_execs(self):
        h = Harness()
        h.live = [{"name": "gpuwork", "endpoint": "ep-new"}]  # same name, different VM
        self.assertEqual(h.worker.tick(), ka.GONE)
        self.assertEqual(h.spawned, [])
        self.assertEqual(h.records, [])  # cleanup is left to the watchdog's external-stop check

    def test_endpoint_under_other_name_never_execs(self):
        h = Harness()
        h.live = [{"name": "?", "endpoint": "ep-hold"}]
        self.assertEqual(h.worker.tick(), ka.SKIP)
        self.assertEqual(h.spawned, [])

    def test_lost_session_output_is_gone(self):
        h = Harness()
        h.next_proc = lambda: FakeProc(rc=1, out="[colab] Session 'gpuwork' appears to be lost (404/401). Cleaning up.")
        self.assertEqual(h.worker.tick(), ka.GONE)
        self.assertFalse(h.records[-1][2])
        self.assertEqual(ka.classify(1, "HTTP 401 Unauthorized")[0], ka.GONE)
        self.assertEqual(ka.classify(2, "boom")[0], ka.ERROR)
        self.assertEqual(ka.classify(0, "")[0], ka.OK)


class ExpiryTests(unittest.TestCase):
    """② the 120-minute guard is never extended and beats stop before it."""

    def test_stops_before_expiry_and_never_extends(self):
        h = Harness(minutes=10, interval=60)
        exp = h.hold["expires_at_ts"]
        sent = 0
        while h.now < exp + 300:
            if h.worker.tick() == ka.OK:
                sent += 1
                self.assertLess(h.now + ka.PROC_TIMEOUT_S, exp)
            h.now += 5
        self.assertGreater(sent, 0)
        self.assertEqual(h.hold["expires_at_ts"], exp)
        last_beat = max(r[1] for r in h.records)
        self.assertLess(last_beat + ka.PROC_TIMEOUT_S, exp)

    def test_expired_hold_never_beats(self):
        h = Harness(minutes=0)
        self.assertEqual(h.worker.tick(), ka.SKIP)
        self.assertEqual(h.spawned, [])


class FailureTests(unittest.TestCase):
    """③ a failing beat only logs; it never raises out of tick() or stops the loop."""

    def test_spawn_raises(self):
        h = Harness()

        def boom():
            raise OSError("colab not found")
        h.next_proc = boom
        self.assertEqual(h.worker.tick(), ka.ERROR)
        self.assertTrue(any("内核保活" in m for m in h.logs))

    def test_listing_raises(self):
        h = Harness()

        def boom():
            raise RuntimeError("network down")
        h.list_live_hook = boom
        self.assertEqual(h.worker.tick(), ka.ERROR)
        self.assertEqual(h.spawned, [])
        # Retries after FAIL_RETRY_S, not immediately and not only after the full interval.
        h.list_live_hook = None
        h.now += ka.FAIL_RETRY_S - 1
        self.assertEqual(h.worker.tick(), ka.SKIP)
        h.now += 1
        self.assertEqual(h.worker.tick(), ka.OK)

    def test_timeout_kills_local_process_and_records(self):
        h = Harness()
        h.next_proc = lambda: FakeProc(exc=subprocess.TimeoutExpired("colab", ka.PROC_TIMEOUT_S))
        self.assertEqual(h.worker.tick(), ka.ERROR)
        self.assertTrue(h.procs[0].killed)
        self.assertFalse(h.records[-1][2])

    def test_hold_reader_raises(self):
        h = Harness()

        def boom():
            raise RuntimeError("lock error")
        h.worker._get_hold = boom
        self.assertEqual(h.worker.tick(), ka.ERROR)

    def test_run_loop_survives_errors(self):
        h = Harness()
        calls = []

        def boom(_account):
            calls.append(1)
            raise RuntimeError("flaky")
        h.worker._list_live = boom
        h.worker._next_ts = {}
        h.now = T0
        # Make every tick due again so each loop iteration hits the failure.
        h.worker._clock = lambda: T0 + len(calls) * 3600
        h.hold["expires_at_ts"] = T0 + 10 ** 9
        stop = threading.Event()
        t = threading.Thread(target=h.worker.run, args=(stop, 0.001), daemon=True)
        t.start()
        for _ in range(500):
            if len(calls) >= 3:
                break
            threading.Event().wait(0.01)
        self.assertTrue(t.is_alive())
        stop.set()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertGreaterEqual(len(calls), 3)


class FenceTests(unittest.TestCase):
    """④ after release_hold() / emergency stop / stop() no further beat is sent."""

    def test_fenced_endpoint_never_beats(self):
        h = Harness()
        self.assertEqual(h.worker.tick(), ka.OK)
        h.worker.fence("ep-hold")  # release_hold() starts
        for _ in range(5):
            h.now += 600
            self.assertEqual(h.worker.tick(), ka.SKIP)
        self.assertEqual(len(h.spawned), 1)

    def test_fence_between_liveness_check_and_spawn(self):
        h = Harness()
        h.list_live_hook = lambda: h.worker.fence("ep-hold")
        self.assertEqual(h.worker.tick(), ka.SKIP)
        self.assertEqual(h.spawned, [])

    def test_fence_kills_in_flight_beat_and_drops_result(self):
        h = Harness()
        h.next_proc = lambda: FakeProc(on_communicate=lambda: h.worker.fence("ep-hold"))
        self.assertEqual(h.worker.tick(), ka.SKIP)
        self.assertTrue(h.procs[0].killed)
        self.assertEqual(h.records, [])

    def test_hold_cleared_meanwhile(self):
        h = Harness()

        def released():
            h.hold = None
        h.list_live_hook = released
        self.assertEqual(h.worker.tick(), ka.SKIP)
        self.assertEqual(h.spawned, [])

    def test_shutdown_fence_stops_loop(self):
        h = Harness()
        h.worker.fence(None)
        self.assertTrue(h.worker.is_fenced("anything"))
        self.assertEqual(h.worker.tick(), ka.SKIP)
        stop = threading.Event()
        t = threading.Thread(target=h.worker.run, args=(stop, 0.001), daemon=True)
        t.start()
        t.join(2)
        self.assertFalse(t.is_alive())
        self.assertEqual(h.spawned, [])

    def test_new_hold_after_release_can_beat(self):
        h = Harness()
        h.worker.fence("ep-hold")
        h.hold["endpoint"] = "ep-next"
        h.live = [{"name": "gpuwork", "endpoint": "ep-next"}]
        self.assertEqual(h.worker.tick(), ka.OK)


if __name__ == "__main__":
    unittest.main()
