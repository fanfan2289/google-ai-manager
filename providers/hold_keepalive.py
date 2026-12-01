"""Jupyter-kernel keep-alive for ``CLAIMED_MANUAL`` holds (pure, offline-testable).

Why: Colab reclaims a VM whose kernel has been idle for ~20-25 minutes, even while services
started with ``nohup`` keep running in the background (LiveTalking / ComfyUI / ...). When the
user claimed the held GPU for manual use but has no Colab tab or ``colab exec`` open, the
watchdog later sees the endpoint vanish ("已在外部关闭") although the 120-minute guard has not
expired. A tiny ``colab exec`` every few minutes keeps the kernel "active".

Anti-ghost-billing rules enforced here (see AGENTS.md §2):
  * Only ``CLAIMED_MANUAL`` holds are kept alive; never ``HOLDING`` (unclaimed GPUs must still
    time out) nor ``CLAIMED_JOB`` (the runner talks to the kernel itself).
  * ``expires_at_ts`` is read, never written: a beat is only sent while the whole beat fits
    before expiry, so the watchdog's hard stop is never delayed or bypassed.
  * Before each beat the session must be live on ``hold["account"]`` with the hold's endpoint
    *and* the hold's session name (``colab exec -s`` on an unknown name must never be risked).
    ``colab exec`` itself never creates a VM.
  * ``fence()`` (called by ``release_hold`` / ``emergency_stop_all`` / ``stop``) blocks every
    further beat for that endpoint and kills an in-flight beat; the check-and-spawn runs under
    the same lock, so a beat can never start after a fence.
  * A failing beat only logs; a 404/401 ("session lost") is left to the watchdog's own
    external-stop detection, which clears the hold.
"""

from __future__ import annotations

import re
import threading
import time
from typing import Any, Callable, Iterable

# Executed in the remote kernel: a no-op that still counts as kernel activity.
# (`colab exec` exits without contacting the kernel when stdin is blank, so it must not be empty.)
KEEPALIVE_CODE = "pass\n"

DEFAULT_INTERVAL_S = 300
MIN_INTERVAL_S = 60
MAX_INTERVAL_S = 900  # stay well below Colab's ~20-25 min idle reclaim
EXEC_TIMEOUT_S = 20  # `colab exec --timeout`
PROC_TIMEOUT_S = 45  # hard limit for the local CLI process
FAIL_RETRY_S = 60  # retry sooner after a failed / skipped beat (still >= MIN_INTERVAL_S)

OK, SKIP, GONE, ERROR = "ok", "skip", "gone", "error"
_GONE_RE = re.compile(r"appears to be lost|\b40[14]\b", re.IGNORECASE)


def clamp_interval(value: Any, default: int = DEFAULT_INTERVAL_S) -> int:
    try:
        return max(MIN_INTERVAL_S, min(MAX_INTERVAL_S, int(value)))
    except (TypeError, ValueError):
        return default


def exec_argv(colab_bin: str, account: str, session: str) -> list[str]:
    """argv for one beat (no shell; the code goes through stdin)."""
    return [colab_bin, "-a", account, "exec", "-s", session, "--timeout", str(EXEC_TIMEOUT_S)]


def eligible(hold: dict[str, Any] | None, *, now: float, enabled: bool) -> tuple[bool, str]:
    """Whether this hold may be kept alive at all (independent of the beat interval)."""
    if not enabled:
        return False, "disabled"
    if not hold:
        return False, "no hold"
    if hold.get("state") != "CLAIMED_MANUAL":
        return False, f"state {hold.get('state')}"
    if not (hold.get("account") and hold.get("session_name") and hold.get("endpoint")):
        return False, "hold record incomplete"
    try:
        exp = float(hold.get("expires_at_ts") or 0.0)
    except (TypeError, ValueError):
        return False, "bad expiry"
    # The whole beat (incl. the local process timeout) must finish before the hard stop.
    if now + PROC_TIMEOUT_S >= exp:
        return False, "expiring"
    return True, ""


def check_live(hold: dict[str, Any], assignments: Iterable[dict[str, Any]]) -> tuple[str, str]:
    """(OK|GONE|SKIP, reason): is the held session live with the same endpoint and name?"""
    for a in assignments or []:
        if a.get("endpoint") != hold.get("endpoint"):
            continue
        if a.get("name") == hold.get("session_name"):
            return OK, ""
        return SKIP, f"endpoint is tracked under another name ({a.get('name')!r})"
    return GONE, "endpoint no longer live on this account"


def classify(returncode: int | None, output: str) -> tuple[str, str]:
    """(OK|GONE|ERROR, short detail) for a finished `colab exec`."""
    text = (output or "").strip()
    last = text.splitlines()[-1][:160] if text else ""
    if _GONE_RE.search(text):
        return GONE, last or "session lost (404/401)"
    if returncode == 0:
        return OK, ""
    return ERROR, f"rc={returncode}" + (f": {last}" if last else "")


class ManualKeepalive:
    """Drives the beats; all Colab / engine access goes through injected callables.

    get_hold()            -> copy of the active hold (or None)
    get_settings()        -> (enabled: bool, interval_s: int)
    list_live(account)    -> live assignments of that account: [{"name", "endpoint"}, ...]
    spawn(account, sess)  -> Popen-like object (communicate(input=, timeout=), kill(), poll(), returncode)
    record(endpoint, ts, ok, detail) -> store last_keepalive_* on the hold (endpoint-checked)
    log(msg)
    """

    def __init__(
        self,
        *,
        get_hold: Callable[[], dict[str, Any] | None],
        get_settings: Callable[[], tuple[bool, int]],
        list_live: Callable[[str], list[dict[str, Any]]],
        spawn: Callable[[str, str], Any],
        record: Callable[[str, float, bool, str], None],
        log: Callable[[str], None] = lambda _m: None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._get_hold = get_hold
        self._get_settings = get_settings
        self._list_live = list_live
        self._spawn = spawn
        self._record = record
        self._log = log
        self._clock = clock
        self._lock = threading.Lock()
        self._fenced: set[str] = set()
        self._closed = False
        self._proc: Any = None
        self._next_ts: dict[str, float] = {}  # endpoint -> earliest next beat

    # ------------------------------------------------------------------ fencing
    def fence(self, endpoint: str | None = None) -> None:
        """Stop beats for `endpoint` (None = for good, e.g. engine shutdown); kill an in-flight beat."""
        with self._lock:
            if endpoint:
                self._fenced.add(str(endpoint))
            else:
                self._closed = True
            proc, self._proc = self._proc, None
        _kill(proc)

    def is_fenced(self, endpoint: str | None) -> bool:
        with self._lock:
            return self._closed or (endpoint in self._fenced)

    # ------------------------------------------------------------------ one decision
    def tick(self) -> str:
        """Send at most one beat if one is due. Returns OK / SKIP / GONE / ERROR (never raises)."""
        try:
            return self._tick()
        except Exception as exc:  # a beat must never take anything else down
            self._log(f"内核保活异常（忽略）：{exc}")
            return ERROR

    def _tick(self) -> str:
        now = self._clock()
        enabled, interval = self._get_settings()
        interval = clamp_interval(interval)
        hold = self._get_hold()
        ok, _why = eligible(hold, now=now, enabled=enabled)
        if not ok or self.is_fenced(hold.get("endpoint")):
            return SKIP
        endpoint, account, session = hold["endpoint"], hold["account"], hold["session_name"]
        if now < self._next_ts.get(endpoint, 0.0):
            return SKIP
        self._next_ts = {endpoint: now + min(FAIL_RETRY_S, interval)}  # until we know the outcome

        live, why = check_live(hold, self._list_live(account))
        if live != OK:
            # GONE: the watchdog's 25 s sync notices and clears the hold; never recreate anything.
            self._next_ts = {endpoint: now + interval}
            self._log(f"内核保活跳过 {session}：{why}")
            return GONE if live == GONE else SKIP

        with self._lock:
            # Re-check under the fence lock: release / stop may have started meanwhile.
            cur = self._get_hold()
            still, _ = eligible(cur, now=self._clock(), enabled=self._get_settings()[0])
            if (self._closed or endpoint in self._fenced or not still
                    or (cur or {}).get("endpoint") != endpoint):
                return SKIP
            proc = self._spawn(account, session)
            self._proc = proc

        try:
            out, err = proc.communicate(input=KEEPALIVE_CODE, timeout=PROC_TIMEOUT_S)
            result, detail = classify(proc.returncode, f"{out or ''}\n{err or ''}")
        except Exception as exc:  # timeout / broken pipe: kill the local CLI process, keep going
            _kill(proc)
            result, detail = ERROR, f"{type(exc).__name__}: {str(exc)[:120]}"
        finally:
            with self._lock:
                if self._proc is proc:
                    self._proc = None
        if self.is_fenced(endpoint):  # released while the beat ran: report nothing
            return SKIP
        done = self._clock()
        if result == OK:
            self._next_ts = {endpoint: done + interval}
        self._record(endpoint, done, result == OK, detail)
        if result != OK:
            self._log(f"内核保活失败 {session}：{detail or result}")
        return result

    # ------------------------------------------------------------------ thread body
    def run(self, stop_event: threading.Event, poll_s: float = 5.0) -> None:
        while not stop_event.is_set() and not self._closed:
            self.tick()
            stop_event.wait(timeout=poll_s)


def _kill(proc: Any) -> None:
    if proc is None:
        return
    try:
        if proc.poll() is None:
            proc.kill()
    except Exception:
        pass
