"""Flow rate for the timeline, served on demand from the night's stored BRP files.

A night is ~700 000 samples at 25 Hz, far too much to keep per epoch or to send whole, so
the browser asks for the window it is showing and gets at most ``points`` buckets of it:
the raw samples when they fit, else each bucket's minimum and maximum (an envelope that
keeps every breath's peak visible at any zoom).
"""

from __future__ import annotations

import logging
from collections import OrderedDict
from datetime import timedelta
from pathlib import Path

import numpy as np

from app.ingest.resmed import classify_resmed_file, read_brp

logger = logging.getLogger(__name__)
_CACHE: OrderedDict = OrderedDict()  # (night dir, offset, file signature) -> [(start, fs, flow)]
_CACHE_NIGHTS = 3
MAX_POINTS = 4000


def _segments(night_dir: Path, offset_s: float):
    files = sorted(p for p in night_dir.glob("*.edf") if classify_resmed_file(p) == "BRP")
    key = (str(night_dir), offset_s, tuple((p.name, p.stat().st_mtime_ns) for p in files))
    if key in _CACHE:
        _CACHE.move_to_end(key)
        return _CACHE[key]
    segs = []
    for p in files:
        try:
            s = read_brp(p)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Flow: skipping %s: %s", p.name, exc)
            continue
        segs.append((s.start + timedelta(seconds=offset_s), s.fs,
                     (np.nan_to_num(s.flow) * 60.0).astype(np.float32)))  # L/s -> L/min
    segs.sort(key=lambda s: s[0])
    _CACHE[key] = segs
    while len(_CACHE) > _CACHE_NIGHTS:
        _CACHE.popitem(last=False)
    return segs


def flow_window(night_dir: Path, offset_s: float, start, end, points: int = 1000) -> list[dict]:
    """Flow between two naive datetimes, per recorded session (L/min, + = inspiration).

    Each item: ``start`` (ISO), ``step_ms`` between values, ``lo`` and, when summarised,
    ``hi`` (an envelope). Raw samples have no ``hi``."""
    points = max(50, min(int(points), MAX_POINTS))
    out = []
    for s0, fs, flow in _segments(night_dir, offset_s):
        i0 = max(0, int((start - s0).total_seconds() * fs) - 1)
        i1 = min(len(flow), int((end - s0).total_seconds() * fs) + 2)
        if i1 - i0 < 2:
            continue
        part = flow[i0:i1]
        n = len(part)
        if n <= 2 * points:
            out.append({"start": (s0 + timedelta(seconds=i0 / fs)).isoformat(),
                        "step_ms": 1000.0 / fs, "lo": np.round(part.astype(float), 1).tolist()})
            continue
        edges = np.linspace(0, n, points + 1).astype(int)[:-1]
        out.append({"start": (s0 + timedelta(seconds=i0 / fs)).isoformat(),
                    "step_ms": n / points * 1000.0 / fs,
                    "lo": np.round(np.minimum.reduceat(part, edges).astype(float), 1).tolist(),
                    "hi": np.round(np.maximum.reduceat(part, edges).astype(float), 1).tolist()})
    return out
