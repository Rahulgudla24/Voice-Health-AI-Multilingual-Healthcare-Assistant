"""Fuzzy string similarity on a 0-100 scale.

Uses ``rapidfuzz`` when it is installed.  Otherwise a pure-python implementation of the
same measure is used: ``fuzz.ratio`` is ``100 * 2 * LCS(a, b) / (len(a) + len(b))`` (normalised
Indel similarity), so both back-ends return identical values.
"""
from __future__ import annotations

from typing import Iterable

try:  # pragma: no cover - depends on the environment
    from rapidfuzz import fuzz as _rf_fuzz
    HAVE_RAPIDFUZZ = True
except ImportError:  # pragma: no cover
    _rf_fuzz = None
    HAVE_RAPIDFUZZ = False


def _lcs_len(a: str, b: str) -> int:
    """Length of the longest common subsequence (bit-parallel algorithm: O(len(b)) big-int operations)."""
    if not a or not b:
        return 0
    if len(a) < len(b):
        a, b = b, a
    masks: dict[str, int] = {}
    for i, ch in enumerate(a):
        masks[ch] = masks.get(ch, 0) | (1 << i)
    full = (1 << len(a)) - 1
    v = full
    for ch in b:
        u = v & masks.get(ch, 0)
        v = ((v + u) | (v - u)) & full
    return len(a) - bin(v).count("1")


def _py_ratio(a: str, b: str) -> float:
    if not a and not b:
        return 100.0
    if not a or not b:
        return 0.0
    return 100.0 * 2 * _lcs_len(a, b) / (len(a) + len(b))


def ratio(a: str, b: str) -> float:
    """Similarity of ``a`` and ``b`` in ``[0, 100]``."""
    if HAVE_RAPIDFUZZ:  # pragma: no cover
        return float(_rf_fuzz.ratio(a, b))
    return _py_ratio(a, b)


def best_match(query: str, choices: Iterable[str], cutoff: float = 0.0) -> tuple[str, float] | None:
    """Return ``(choice, score)`` with the highest score >= ``cutoff`` (first wins ties)."""
    best: tuple[str, float] | None = None
    for choice in choices:
        score = ratio(query, choice)
        if score >= cutoff and (best is None or score > best[1]):
            best = (choice, score)
    return best
