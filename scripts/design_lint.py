"""Check scripts/monitor_ui.html against DESIGN.md (type scale, 4px grid, radius, colour, emoji, motion).

Usage:  python scripts/design_lint.py [path ...]      exit code 1 when anything is off-spec.
It reads CSS declarations anywhere in the file (the <style> block, inline style="" and JS template strings).
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

FONT_SIZES = {12, 14, 16, 18, 24, 32}
RADII = {8, 12, 16, 24, 40}           # plus fully round: >= 99px or 50%
EMOJI_OK = {"✓", "✕"}                 # typographic marks, not emoji

DECL = re.compile(r"(?<![-\w])(font-size|padding(?:-(?:top|right|bottom|left))?|margin(?:-(?:top|right|bottom|left))?|"
                  r"gap|row-gap|column-gap|border-radius)\s*:\s*([^;\"'}{\n]+)")
PX = re.compile(r"-?(\d+(?:\.\d+)?)px")
EMOJI = re.compile("[\U0001F000-\U0001FAFF⌀-⏿☀-➿⬀-⯿ℹ]")
GRADIENT = re.compile(r"(?:linear|radial|conic)-gradient\((?!transparent, transparent\))")
TRANSITION_ALL = re.compile(r"transition\s*:\s*(?:all\b|[\d.]+m?s\b)")


def lint(path: Path) -> list[str]:
    problems: list[str] = []
    for no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        for m in DECL.finditer(line):
            prop, value = m.group(1), m.group(2)
            for px in PX.finditer(value):
                v = float(px.group(1))
                if prop == "font-size":
                    ok = v in FONT_SIZES
                elif prop == "border-radius":
                    ok = v in RADII or v >= 99
                else:
                    ok = v % 4 == 0
                if not ok:
                    problems.append(f"{path.name}:{no}: {prop} {px.group(0)} is off-spec")
        if GRADIENT.search(line):
            problems.append(f"{path.name}:{no}: gradient")
        if TRANSITION_ALL.search(line):
            problems.append(f"{path.name}:{no}: transition must name its properties")
        for e in set(EMOJI.findall(line)) - EMOJI_OK:
            problems.append(f"{path.name}:{no}: emoji U+{ord(e):04X} (use a line SVG icon or plain text)")
    return problems


def main(argv: list[str]) -> int:
    paths = [Path(p) for p in argv] or [Path(__file__).with_name("monitor_ui.html")]
    problems = [p for path in paths for p in lint(path)]
    for p in problems:
        print(p)
    print(f"design_lint: {len(problems)} problem(s)", file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
