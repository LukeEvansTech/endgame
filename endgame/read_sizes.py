"""How large the shop feeds and pages are that ``sources.fetch`` reads: reads counted by size,
for choosing a byte limit. ``summary`` gives the counts as plain data and ``text`` as lines for
the log and the Runs page.

A size is that of the body after decompression, which the limit is checked against. Only counts
are kept, under a short label from this app's code: no address, host or content.

shortcut: a counter of this app's own, of the same shape as fieldkit's ``read_sizes`` (the same
functions and buckets), which the fieldkit pinned today does not have. After the next fieldkit
pin that has it, import that one instead and delete this file: it counts ``collect.http_get`` too.
"""

from __future__ import annotations

import re
import threading
from bisect import bisect_left
from typing import TypedDict

# The largest size in bytes of each bucket but the last, which has no upper end. In decimal
# bytes, as the limit is: a feed that fits in 4 MB is counted at or below 4,000,000.
EDGES = (250_000, 500_000, 1_000_000, 2_000_000, 4_000_000, 8_000_000, 20_000_000)
_ENDS: tuple[int | None, ...] = (*EDGES, None)
OTHER = "other"  # a read whose label is not of the form below, or came after MAX_LABELS
MAX_LABELS = 20
_LABEL = re.compile(r"[A-Za-z][A-Za-z0-9 _-]{0,29}")  # no dot, colon or slash, so no address


class Sizes(TypedDict):
    """The reads under one label. ``sizes`` has a pair for every bucket, smallest first: its
    largest size in bytes (None for the last bucket) and the whole reads in it. ``stopped``
    counts the reads that ended at their limit, whose whole size is not known."""

    sizes: list[tuple[int | None, int]]
    stopped: int


# In memory, so a restart starts the counts again.
_counts: dict[str, list[int]] = {}  # for each label, a count per bucket and then the stopped
_lock = threading.Lock()


def record(size: int | None, label: str) -> None:
    """Count one read of ``size`` bytes, or one stopped at its limit when ``size`` is None.
    ``label`` is a word or two written in the code: up to 30 letters, digits, spaces, ``_`` or
    ``-``, starting with a letter. Any other is counted as ``other``. Safe from any thread."""
    place = len(EDGES) + 1 if size is None else bisect_left(EDGES, size)
    if not isinstance(label, str) or not _LABEL.fullmatch(label):
        label = OTHER
    with _lock:
        if label not in _counts and len(_counts) >= MAX_LABELS:
            label = OTHER
        _counts.setdefault(label, [0] * (len(EDGES) + 2))[place] += 1


def summary() -> dict[str, Sizes]:
    """The counts since the process started, by label."""
    with _lock:
        kept = {label: list(counts) for label, counts in sorted(_counts.items())}
    return {
        label: {"sizes": list(zip(_ENDS, counts)), "stopped": counts[-1]}
        for label, counts in kept.items()
    }


def _size(edge: int) -> str:
    return f"{edge // 1_000_000} MB" if edge >= 1_000_000 else f"{edge // 1_000} kB"


def text() -> str:
    """The counts as text, one line for each label; empty buckets are left out."""
    starts = ["0 kB", *(_size(edge) for edge in EDGES)]
    lines = []
    for label, got in summary().items():
        parts = [
            f"{start} to {_size(edge)}: {count}" if edge else f"over {start}: {count}"
            for start, (edge, count) in zip(starts, got["sizes"])
            if count
        ]
        parts.append(f"stopped at the limit: {got['stopped']}")
        lines.append(f"{label}: " + ", ".join(parts))
    return "\n".join(lines) or "No feed read since the start."


def reset() -> None:
    """Forget every count, for a test."""
    with _lock:
        _counts.clear()
