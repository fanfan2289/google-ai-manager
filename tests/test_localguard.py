"""Local API request guards: Host allow-list (DNS rebinding) and Origin check.

The pure checks run everywhere. ``DashboardHttpTests`` drives the real handler over HTTP with a stub
engine; it needs google-colab-cli importable (WSL venv) and is skipped elsewhere.
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from providers import localguard  # noqa: E402

HAVE_COLAB = importlib.util.find_spec("colab_cli") is not None
if HAVE_COLAB:
    sys.path.insert(0, str(ROOT / "scripts"))
    import colab_gpu_monitor as mon  # noqa: E402


class HostAllowedTests(unittest.TestCase):
    def test_loopback_names_on_our_port(self) -> None:
        for host in ("127.0.0.1:8765", "localhost:8765", "LOCALHOST:8765", "[::1]:8765", " 127.0.0.1:8765 "):
            self.assertTrue(localguard.host_allowed(host, 8765), host)

    def test_rebinding_domain_refused(self) -> None:
        for host in ("evil.example:8765", "127.0.0.1.evil.example:8765", "localhost.evil.example:8765",
                     "attacker.test", "0.0.0.0:8765", "192.168.1.5:8765"):
            self.assertFalse(localguard.host_allowed(host, 8765), host)

    def test_wrong_or_missing_port(self) -> None:
        self.assertFalse(localguard.host_allowed("127.0.0.1:8766", 8765))
        self.assertFalse(localguard.host_allowed("127.0.0.1", 8765))  # implies port 80
        self.assertTrue(localguard.host_allowed("localhost", 80))

    def test_malformed_or_empty(self) -> None:
        for host in (None, "", "127.0.0.1:", "127.0.0.1:abc", "user@127.0.0.1:8765", "[::1:8765",
                     "127.0.0.1:8765/x", "127.0.0.1:8765 evil"):
            self.assertFalse(localguard.host_allowed(host, 8765), repr(host))

    def test_explicit_listen_host_is_allowed(self) -> None:
        self.assertTrue(localguard.host_allowed("192.168.1.5:8765", 8765, "192.168.1.5"))
        self.assertFalse(localguard.host_allowed("192.168.1.5:8765", 8765, "127.0.0.1"))
        # a wildcard bind never widens the allow-list to arbitrary names
        self.assertFalse(localguard.host_allowed("evil.example:8765", 8765, "0.0.0.0"))
        self.assertTrue(localguard.host_allowed("[fe80::1]:8765", 8765, "fe80::1"))


class CrossOriginTests(unittest.TestCase):
    def test_no_origin_is_trusted_client(self) -> None:
        self.assertFalse(localguard.cross_origin(None, "127.0.0.1:8765"))
        self.assertFalse(localguard.cross_origin("", "127.0.0.1:8765"))

    def test_own_page(self) -> None:
        self.assertFalse(localguard.cross_origin("http://127.0.0.1:8765", "127.0.0.1:8765"))

    def test_other_pages_refused(self) -> None:
        self.assertTrue(localguard.cross_origin("https://evil.example", "127.0.0.1:8765"))
        self.assertTrue(localguard.cross_origin("http://localhost:8765", "127.0.0.1:8765"))
        self.assertTrue(localguard.cross_origin("null", "127.0.0.1:8765"))
        self.assertTrue(localguard.cross_origin("file://", "127.0.0.1:8765"))
        self.assertTrue(localguard.cross_origin("http://127.0.0.1:8765", None))


@unittest.skipUnless(HAVE_COLAB, "google-colab-cli not importable in this interpreter")
class DashboardHttpTests(unittest.TestCase):
    """Real HTTP round trips against make_handler (stub engine: only /api/health is served)."""

    def setUp(self) -> None:
        engine = SimpleNamespace(probe_disabled=True, active_hold=None)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), mon.make_handler(engine, "127.0.0.1"))
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def _req(self, method: str, path: str, headers: dict[str, str]) -> tuple[int, dict]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            conn.putrequest(method, path, skip_host=True)
            for k, v in headers.items():
                conn.putheader(k, v)
            body = b"{}" if method == "POST" else b""
            if method == "POST":
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(len(body)))
            conn.endheaders(body or None)
            resp = conn.getresponse()
            return resp.status, json.loads(resp.read() or b"{}")
        finally:
            conn.close()

    def test_loopback_host_served(self) -> None:
        status, data = self._req("GET", "/api/health", {"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])

    def test_rebinding_host_refused_for_get_and_post(self) -> None:
        host = f"evil.example:{self.port}"
        status, _ = self._req("GET", "/api/health", {"Host": host})
        self.assertEqual(status, 403)
        status, _ = self._req("POST", "/api/stop-all", {"Host": host, "Origin": f"http://{host}"})
        self.assertEqual(status, 403)

    def test_cross_origin_post_refused(self) -> None:
        status, data = self._req("POST", "/api/stop-all",
                                 {"Host": f"127.0.0.1:{self.port}", "Origin": "https://evil.example"})
        self.assertEqual(status, 403)
        self.assertIn("cross-origin", data["error"])


if __name__ == "__main__":
    unittest.main()
