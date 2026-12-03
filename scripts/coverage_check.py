"""Dependency-free line coverage for ``modules/`` (Python >= 3.12, uses ``sys.monitoring``).

    python scripts/coverage_check.py [--fail-under 80] [--missing] [-- pytest args...]

Runs the test-suite in-process (default: everything except ``-m e2e``) and prints per-file line coverage.  If
coverage.py is installed, ``make cov`` prefers it; this script exists so the 80 % target can be checked offline.
Executable lines = lines that appear in any code object's line table (docstrings/blank/comments are excluded);
lines marked ``# pragma: no cover`` are excluded, as are ``if TYPE_CHECKING`` blocks and ``...`` protocol stubs.
"""
from __future__ import annotations

import argparse
import dis
import re
import sys
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "modules"
TOOL_ID = sys.monitoring.COVERAGE_ID

hit: dict[str, set[int]] = {}


def _line(code: types.CodeType, line: int):
    f = code.co_filename
    if f.startswith(str(TARGET)):
        hit.setdefault(f, set()).add(line)
        return None
    return sys.monitoring.DISABLE


def start() -> None:
    sys.monitoring.use_tool_id(TOOL_ID, "vh-coverage")
    sys.monitoring.register_callback(TOOL_ID, sys.monitoring.events.LINE, _line)
    sys.monitoring.set_events(TOOL_ID, sys.monitoring.events.LINE)


def stop() -> None:
    sys.monitoring.set_events(TOOL_ID, 0)
    sys.monitoring.free_tool_id(TOOL_ID)


def _code_lines(code: types.CodeType) -> set[int]:
    lines = {ln for _, _, ln in code.co_lines() if ln}
    for const in code.co_consts:
        if isinstance(const, types.CodeType):
            lines |= _code_lines(const)
    return lines


def executable(path: Path) -> set[int]:
    src = path.read_text("utf-8")
    lines = _code_lines(compile(src, str(path), "exec"))
    text = src.splitlines()
    drop: set[int] = set()
    i = 0
    while i < len(text):
        t = text[i].strip()
        if "pragma: no cover" in t:
            indent = len(text[i]) - len(text[i].lstrip())
            drop.add(i + 1)
            if t.endswith(":"):                                   # exclude the whole block
                j = i + 1
                while j < len(text) and (not text[j].strip() or len(text[j]) - len(text[j].lstrip()) > indent):
                    drop.add(j + 1)
                    j += 1
        if t in ("...", "pass") or re.match(r"^(def .*: \.\.\.|class .*: \.\.\.)$", t):
            drop.add(i + 1)
        i += 1
    return lines - drop


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--fail-under", type=float, default=80.0)
    ap.add_argument("--missing", action="store_true", help="list uncovered line ranges")
    args, rest = ap.parse_known_args()
    pytest_args = [a for a in rest if a != "--"] or ["tests", "-q", "-p", "no:cacheprovider", "-m", "not e2e"]
    sys.path.insert(0, str(ROOT))
    import pytest
    start()
    code = pytest.main(pytest_args)
    stop()
    rows, total_exec, total_hit = [], 0, 0
    for f in sorted(TARGET.glob("*.py")):
        if f.name == "__init__.py":
            continue
        ex = executable(f)
        h = hit.get(str(f), set()) & ex
        miss = sorted(ex - h)
        total_exec += len(ex)
        total_hit += len(h)
        rows.append((f.name, len(ex), len(h), 100.0 * len(h) / max(1, len(ex)), miss))
    print(f"\n{'file':<18}{'lines':>7}{'hit':>7}{'cover':>8}")
    for name, n, h, pct, miss in rows:
        print(f"{name:<18}{n:>7}{h:>7}{pct:>7.1f}%")
        if args.missing and miss:
            spans, start_ = [], miss[0]
            for a, b in zip(miss, miss[1:] + [None]):
                if b != a + 1:
                    spans.append(f"{start_}-{a}" if start_ != a else str(a))
                    start_ = b
            print("    missing:", ", ".join(spans))
    pct = 100.0 * total_hit / max(1, total_exec)
    print(f"{'TOTAL':<18}{total_exec:>7}{total_hit:>7}{pct:>7.1f}%")
    if code not in (0, 5):
        print("tests failed")
        return int(code)
    if pct < args.fail_under:
        print(f"coverage {pct:.1f}% is below {args.fail_under}%")
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
