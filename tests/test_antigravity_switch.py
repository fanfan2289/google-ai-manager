"""Offline tests for desktop_app/antigravity_switch.py (no Antigravity Tools process is started).

Run:  python -m unittest discover -s tests -v
"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "desktop_app"))

import antigravity_switch as ags  # noqa: E402


class AntigravitySwitchTests(unittest.TestCase):
    def test_parse_current(self) -> None:
        text = "agy: none\r\nide: None\nclassic: Work@Example.com\nnoise line\n"
        self.assertEqual(ags.parse_current(text), {"agy": None, "ide": None, "classic": "Work@Example.com"})

    def test_switch_rejects_bad_input_without_running_anything(self) -> None:
        with mock.patch.object(ags, "_run") as run:
            self.assertFalse(ags.switch("not-an-email", "classic")["ok"])
            self.assertFalse(ags.switch("a@example.com; calc", "classic")["ok"])
            self.assertFalse(ags.switch("a@example.com", "--target")["ok"])
            run.assert_not_called()

    def test_switch_passes_email_and_target_as_separate_args_and_verifies(self) -> None:
        calls = []

        def fake_run(args, timeout):
            calls.append(args)
            return 0, ("classic: b@example.com" if args[0] == "current" else "switched")

        with mock.patch.object(ags, "_run", side_effect=fake_run):
            res = ags.switch("B@example.com", "classic")
        self.assertTrue(res["ok"])
        self.assertEqual(calls[0], ["switch", "B@example.com", "--target", "classic"])
        self.assertEqual(calls[1], ["current"])

    def test_switch_reports_no_change(self) -> None:
        with mock.patch.object(ags, "_run", return_value=(0, "classic: other@example.com")):
            res = ags.switch("b@example.com", "classic")
        self.assertFalse(res["ok"])
        self.assertTrue(res["error"])

    def test_missing_tools(self) -> None:
        with mock.patch.object(ags, "tools_exe", return_value=None):
            self.assertEqual(ags.current()["installed"], False)
            self.assertFalse(ags.switch("a@example.com", "agy")["ok"])


if __name__ == "__main__":
    unittest.main()
