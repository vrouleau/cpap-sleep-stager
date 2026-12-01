"""ResMed AirSense / AirCurve SD-card EDF readers.

The machine writes one folder per night under ``DATALOG/YYYYMMDD/``, with one set of
files per mask-on session::

    20261119_231502_BRP.edf   high-rate flow + pressure (25 Hz)   <- what we stage from
    20261119_231502_EVE.edf   EDF+ annotations: apneas, hypopneas, RERAs ...
    20261119_231502_PLD.edf   low-rate pressure / leak / flow limitation / snore (2 s)
    20261119_231502_SAD.edf   SpO2 / pulse when a ResMed oximeter is attached
    20261119_231502_CSL.edf   Cheyne-Stokes annotations

BRP, EVE and PLD are used here. Timestamps in the files are naive local machine time.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np

logger = logging.getLogger(__name__)

_RESMED_NAME = re.compile(r"(\d{8}_\d{6})_([A-Z]{3})\.edf$", re.IGNORECASE)


@dataclass
class FlowSegment:
    """One mask-on session from a BRP file."""

    source: str
    start: datetime
    fs: float
    flow: np.ndarray  # L/s (ResMed reports L/s; sign: + = inspiration)

    @property
    def end(self) -> datetime:
        return self.start + timedelta(seconds=len(self.flow) / self.fs)


@dataclass
class RespEvent:
    start: datetime
    duration_s: float
    kind: str
    source: str = "resmed"


@dataclass
class ResmedNight:
    segments: list[FlowSegment] = field(default_factory=list)
    events: list[RespEvent] = field(default_factory=list)
    pld: list["PldSegment"] = field(default_factory=list)


@dataclass
class PldSegment:
    """Low-rate machine data from a PLD file (one sample every 2 s): what the machine
    did (pressure) and what it saw (leak, flow limitation, snoring)."""

    source: str
    start: datetime
    fs: float
    channels: dict[str, np.ndarray]  # pressure (cmH2O), leak (L/min), flow_lim (0-1), snore

    @property
    def end(self) -> datetime:
        n = max((len(v) for v in self.channels.values()), default=0)
        return self.start + timedelta(seconds=n / self.fs) if self.fs else self.start


# Channel names differ between models (S9: "Therapy Pres", "FFL Index"; AirSense 10/11:
# "Press.2s", "FlowLim.2s", ...), so match by keyword. Order matters: first match wins.
_PLD_CHANNELS = {
    "pressure": ("therapy pres", "press.", "press"),
    "leak": ("leak",),
    "flow_lim": ("flowlim", "flow lim", "ffl"),
    "snore": ("snore",),
    # what the machine itself measured breath by breath (AirSense 10/11, AirCurve): a second
    # opinion on the breathing rate we derive from the flow, plus volumes and timing
    "resp_rate_dev": ("resprate", "resp rate"),
    "tidal_vol": ("tidvol", "tid vol"),
    "minute_vent": ("minvent", "min vent"),
}
_PLD_EXCLUDE = {"pressure": ("mask", "epr", "exp")}  # mask / expiratory pressure are not it
_PLD_EXCLUDE_ALL = ("tgt", "target")  # "TgtMinVent" etc. are the machine's targets, not readings
# inspiratory / expiratory time: labels are short ("Ti", "Te"), so they must *start* with it
_PLD_PREFIX = {"ti": ("b5itime", "ti"), "te": ("b5etime", "te")}


def _pld_find(labels: list[str], key: str) -> int | None:
    low = [lb.lower() for lb in labels]
    bad = _PLD_EXCLUDE.get(key, ()) + _PLD_EXCLUDE_ALL
    if key in _PLD_PREFIX:
        for w in _PLD_PREFIX[key]:
            for i, lb in enumerate(low):
                if lb == w or lb.startswith(w + ".") or (len(w) > 3 and lb.startswith(w)):
                    return i
        return None
    for w in _PLD_CHANNELS[key]:
        idx = next((i for i, lb in enumerate(low) if w in lb and not any(x in lb for x in bad)), None)
        if idx is not None:
            return idx
    return None


def _pld_scale(key: str, v: np.ndarray, dim: str) -> np.ndarray:
    """Bring a PLD channel to the units the app shows."""
    dim = dim.strip().lower()
    if key == "leak" and "s" in dim and "min" not in dim:  # ResMed stores L/s: show L/min
        return v * 60.0
    if key == "minute_vent" and "s" in dim and "min" not in dim:
        return v * 60.0
    if key == "tidal_vol" and dim in ("l", "litre", "liter", ""):  # L -> mL
        return v * 1000.0
    return v


def read_pld(path: Path) -> PldSegment:
    import pyedflib

    path = Path(path)
    f = pyedflib.EdfReader(str(path), check_file_size=pyedflib.REPAIR_FILE_SIZE_IF_WRONG)
    try:
        labels = [lb.strip() for lb in f.getSignalLabels()]
        start = f.getStartdatetime()
        chans, fs = {}, None
        for key in (*_PLD_CHANNELS, *_PLD_PREFIX):
            idx = _pld_find(labels, key)
            if idx is None:
                continue
            v = np.asarray(f.readSignal(idx), dtype=float)
            chans[key] = _pld_scale(key, v, f.getPhysicalDimension(idx))
            fs = fs or float(f.getSampleFrequency(idx))
    finally:
        f.close()
    if not chans:
        raise ValueError(f"{path.name}: no pressure / leak channels")
    return PldSegment(source=path.name, start=start, fs=fs or 0.5, channels=chans)


def classify_resmed_file(path: Path) -> str | None:
    """Return the ResMed file kind ('BRP', 'EVE', ...) or None if not a ResMed EDF."""
    if path.name.lower().startswith("str") and path.suffix.lower() == ".edf":
        return "STR"  # the daily summary (it has "BlowFlow" channels: never sniff it as a flow file)
    m = _RESMED_NAME.search(path.name)
    if m:
        return m.group(2).upper()
    if path.suffix.lower() == ".edf":
        # Unknown naming: sniff labels
        try:
            labels = _edf_labels(path)
        except Exception:  # noqa: BLE001
            return None
        if any("flow" in lb.lower() for lb in labels):
            return "BRP"
        if any("annotation" in lb.lower() for lb in labels):
            return "EVE"
    return None


# --------------------------------------------------------------------------------------
# Low-level EDF access: pyedflib first, minimal pure-python fallback for the odd
# non-compliant header that ResMed firmware sometimes produces.
# --------------------------------------------------------------------------------------
def _edf_labels(path: Path) -> list[str]:
    hdr = _parse_edf_header(path.read_bytes()[:256 * 64])
    return hdr["labels"]


def _parse_edf_header(raw: bytes) -> dict:
    ns = int(raw[252:256].decode("ascii", "replace").strip())
    hdr_bytes = int(raw[184:192].decode("ascii", "replace").strip())
    start_date = raw[168:176].decode("ascii", "replace").strip()  # dd.mm.yy
    start_time = raw[176:184].decode("ascii", "replace").strip()  # hh.mm.ss
    n_records = int(raw[236:244].decode("ascii", "replace").strip())
    rec_dur = float(raw[244:252].decode("ascii", "replace").strip())

    def field_(offset: int, width: int) -> list[str]:
        return [
            raw[offset + i * width: offset + (i + 1) * width].decode("ascii", "replace").strip()
            for i in range(ns)
        ]

    o = 256
    labels = field_(o, 16); o += 16 * ns
    o += 80 * ns  # transducer
    o += 8 * ns  # phys dim
    pmin = [float(x) for x in field_(o, 8)]; o += 8 * ns
    pmax = [float(x) for x in field_(o, 8)]; o += 8 * ns
    dmin = [float(x) for x in field_(o, 8)]; o += 8 * ns
    dmax = [float(x) for x in field_(o, 8)]; o += 8 * ns
    o += 80 * ns  # prefilter
    nsamp = [int(x) for x in field_(o, 8)]
    dd, mm, yy = (int(x) for x in start_date.split("."))
    hh, mi, ss = (int(x) for x in start_time.split("."))
    year = 2000 + yy if yy < 85 else 1900 + yy
    return {
        "ns": ns, "header_bytes": hdr_bytes, "labels": labels, "n_records": n_records,
        "record_duration": rec_dur, "pmin": pmin, "pmax": pmax, "dmin": dmin, "dmax": dmax,
        "nsamp": nsamp, "start": datetime(year, mm, dd, hh, mi, ss),
    }


def _fallback_read_signal(path: Path, label_substr: str) -> tuple[datetime, float, np.ndarray]:
    raw = path.read_bytes()
    h = _parse_edf_header(raw)
    idx = next(i for i, lb in enumerate(h["labels"]) if label_substr in lb.lower())
    rec_samples = sum(h["nsamp"])
    rec_bytes = rec_samples * 2
    body = raw[h["header_bytes"]:]
    n_rec = len(body) // rec_bytes  # tolerate truncated trailing record
    data = np.frombuffer(body[: n_rec * rec_bytes], dtype="<i2").reshape(n_rec, rec_samples)
    off = sum(h["nsamp"][:idx])
    dig = data[:, off: off + h["nsamp"][idx]].astype(float).ravel()
    scale = (h["pmax"][idx] - h["pmin"][idx]) / (h["dmax"][idx] - h["dmin"][idx])
    phys = (dig - h["dmin"][idx]) * scale + h["pmin"][idx]
    fs = h["nsamp"][idx] / h["record_duration"]
    return h["start"], fs, phys


def read_brp(path: Path) -> FlowSegment:
    """Read the flow channel of a ResMed BRP.edf file."""
    path = Path(path)
    try:
        import pyedflib

        f = pyedflib.EdfReader(str(path), check_file_size=pyedflib.REPAIR_FILE_SIZE_IF_WRONG)
        try:
            labels = f.getSignalLabels()
            idx = next(i for i, lb in enumerate(labels) if "flow" in lb.lower())
            fs = float(f.getSampleFrequency(idx))
            flow = f.readSignal(idx)
            start = f.getStartdatetime()
        finally:
            f.close()
    except StopIteration as exc:
        raise ValueError(f"{path.name}: no Flow channel found") from exc
    except Exception as exc:  # noqa: BLE001 - pyedflib raises OSError on odd headers
        logger.warning("pyedflib could not read %s (%s); using fallback reader", path.name, exc)
        start, fs, flow = _fallback_read_signal(path, "flow")
    return FlowSegment(source=path.name, start=start, fs=fs, flow=np.asarray(flow, dtype=float))


_EVENT_MAP = {
    "obstructive apnea": "Obstructive apnea",
    "central apnea": "Central apnea",
    "apnea": "Apnea",
    "hypopnea": "Hypopnea",
    "arousal": "RERA",
    "rera": "RERA",
    "unclassified apnea": "Apnea",
}


def _fallback_read_annotations(path: Path) -> tuple[datetime, list[tuple[float, float, str]]]:
    """Decode EDF+ annotations (TALs) directly.

    ResMed writes EVE.edf as EDF+D ("discontinuous"), which pyedflib refuses to open.
    Each data record's "EDF Annotations" signal holds Time-stamped Annotation Lists:
    ``+onset[\\x15duration]\\x14text\\x14[text\\x14...]\\x00``, onset in seconds from the
    file start. The record's first TAL (empty text) is only its timekeeping stamp.
    """
    raw = Path(path).read_bytes()
    h = _parse_edf_header(raw)
    idx = [i for i, lb in enumerate(h["labels"]) if lb.lower().startswith("edf annotations")]
    if not idx:
        raise ValueError(f"{Path(path).name}: no EDF Annotations signal")
    rec_bytes = sum(h["nsamp"]) * 2
    body = raw[h["header_bytes"]:]
    out: list[tuple[float, float, str]] = []
    for r in range(len(body) // rec_bytes):
        rec = body[r * rec_bytes:(r + 1) * rec_bytes]
        for i in idx:
            off = sum(h["nsamp"][:i]) * 2
            sig = rec[off: off + h["nsamp"][i] * 2]
            for tal in sig.split(b"\x00"):
                parts = tal.split(b"\x14")
                if len(parts) < 2 or not parts[0]:
                    continue
                head = parts[0].split(b"\x15")
                try:
                    onset = float(head[0])
                    dur = float(head[1]) if len(head) > 1 and head[1] else 0.0
                except ValueError:
                    continue
                for txt in parts[1:]:
                    if txt.strip():
                        out.append((onset, dur, txt.decode("utf-8", "replace").strip()))
    return h["start"], out


def read_eve(path: Path) -> list[RespEvent]:
    """Read respiratory events from a ResMed EVE.edf (EDF+ annotations)."""
    path = Path(path)
    try:
        import pyedflib

        f = pyedflib.EdfReader(str(path), check_file_size=pyedflib.REPAIR_FILE_SIZE_IF_WRONG)
        try:
            start = f.getStartdatetime()
            onsets, durations, descs = f.readAnnotations()
        finally:
            f.close()
    except Exception as exc:  # noqa: BLE001 - EDF+D files are rejected by pyedflib
        logger.debug("pyedflib could not read %s (%s); using fallback reader", path.name, exc)
        start, anns = _fallback_read_annotations(path)
        onsets, durations, descs = zip(*anns) if anns else ((), (), ())
    out: list[RespEvent] = []
    for onset, dur, desc in zip(onsets, durations, descs):
        d = str(desc).strip()
        key = d.lower()
        if not key or key.startswith("recording"):
            continue
        kind = next((v for k, v in _EVENT_MAP.items() if k in key), d)
        out.append(RespEvent(start=start + timedelta(seconds=float(onset)),
                             duration_s=float(dur) if dur and dur > 0 else 10.0, kind=kind))
    return out


STRAY_GAP_S = 2 * 3600  # sessions further than this from the rest form their own block
STRAY_MAX_S = 30 * 60  # ...and such a block shorter than this is a test / mask fitting


def drop_stray_sessions(night: ResmedNight,
                        other: list[tuple[datetime, datetime]] = ()) -> list[dict]:
    """Remove short CPAP sessions far away from the night's main recording.

    Pressing Start in the afternoon to test the machine or a mask, or for a minute the
    next morning, lands in the same noon-to-noon night and would otherwise turn the
    hours in between into "awake". Real nights have gaps of minutes between sessions
    (getting up, mask off); these tests sit hours away and last a few minutes.
    ``other`` are recordings from other devices (the O2Ring) that belong to the night:
    they count towards the main block but are never removed.
    Returns what was removed, for display.
    """
    items = sorted([(s.start, s.end, s) for s in night.segments]
                   + [(a, b, None) for a, b in other], key=lambda x: x[0])
    if len(items) < 2:
        return []
    blocks = [[items[0]]]
    for it in items[1:]:
        if (it[0] - max(x[1] for x in blocks[-1])).total_seconds() > STRAY_GAP_S:
            blocks.append([it])
        else:
            blocks[-1].append(it)
    if len(blocks) == 1:
        return []
    dur = [sum((b_ - a_).total_seconds() for a_, b_, _ in b) for b in blocks]
    main = int(np.argmax(dur))
    dropped = [[x[2] for x in b] for i, b in enumerate(blocks)
               if i != main and dur[i] < STRAY_MAX_S and all(x[2] is not None for x in b)]
    if not dropped:
        return []
    out = []
    for b in dropped:
        a, z = b[0].start, max(s.end for s in b)
        night.segments = [s for s in night.segments if s not in b]
        night.events = [e for e in night.events
                        if not a - timedelta(seconds=60) <= e.start <= z + timedelta(seconds=60)]
        night.pld = [q for q in night.pld
                     if not a - timedelta(seconds=60) <= q.start <= z + timedelta(seconds=60)]
        out.append({"start": a.isoformat(), "end": z.isoformat(),
                    "minutes": round((z - a).total_seconds() / 60, 1),
                    "files": [s.source for s in b]})
    return out


def load_resmed(paths: list[Path]) -> ResmedNight:
    night = ResmedNight()
    for p in sorted(paths):
        kind = classify_resmed_file(p)
        try:
            if kind == "BRP":
                night.segments.append(read_brp(p))
            elif kind == "EVE":
                night.events.extend(read_eve(p))
            elif kind == "PLD":
                night.pld.append(read_pld(p))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Skipping %s: %s", p.name, exc)
    night.segments.sort(key=lambda s: s.start)
    night.events.sort(key=lambda e: e.start)
    night.pld.sort(key=lambda s: s.start)
    return night


# --------------------------------------------------------------------------------------
# STR.edf: the machine's own day-by-day summary (one record per day, noon to noon)
# --------------------------------------------------------------------------------------
@dataclass
class StrDay:
    """What the machine itself recorded for one day (a night, named after the evening it
    starts). Times are on the CPAP clock, naive."""

    night: date
    sessions: list[tuple[datetime, datetime]] = field(default_factory=list)  # mask on / off
    mask_events: int | None = None
    stats: dict[str, float] = field(default_factory=dict)

    def as_dict(self, shift_s: float = 0.0) -> dict:
        sh = timedelta(seconds=shift_s)
        sess = [{"on": (a + sh).isoformat(), "off": (b + sh).isoformat(),
                 "minutes": round((b - a).total_seconds() / 60, 1)} for a, b in self.sessions]
        return {"night": self.night.isoformat(), "sessions": sess,
                "usage_min": round(sum(x["minutes"] for x in sess), 1),
                "mask_events": self.mask_events, "stats": self.stats}


# Daily statistics worth keeping, by the label the machine uses (S9 and AirSense differ a
# little: matched case-insensitively, ignoring spaces).
_STR_STATS = {
    "ahi": "ahi", "ai": "ai", "hi": "hi", "oai": "oai", "cai": "cai", "uai": "uai",
    "rin": "rera_index",
    "leak.50": "leak_med", "leak.95": "leak_p95", "leak.max": "leak_max",
    "tidvol.50": "tidal_vol_med", "minvent.50": "minute_vent_med",
    "resprate.50": "resp_rate_med", "blowpress.95": "pressure_p95",
    "maskpress.50": "pressure_med",
}


def _read_str_signals(path: Path):
    """(start, n_records, {label: (values, samples_per_record, dimension)}) for an EDF."""
    try:
        import pyedflib

        f = pyedflib.EdfReader(str(path), check_file_size=pyedflib.REPAIR_FILE_SIZE_IF_WRONG)
        try:
            n_rec = int(f.datarecords_in_file)
            ns = f.getNSamples()
            out = {}
            for i, lb in enumerate(f.getSignalLabels()):
                out[lb.strip()] = (np.asarray(f.readSignal(i), dtype=float),
                                   max(1, int(ns[i]) // max(n_rec, 1)),
                                   f.getPhysicalDimension(i).strip())
            return f.getStartdatetime(), n_rec, out
        finally:
            f.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("pyedflib could not read %s (%s); using fallback reader", path.name, exc)
    raw = Path(path).read_bytes()
    h = _parse_edf_header(raw)
    rec_samples = sum(h["nsamp"])
    body = raw[h["header_bytes"]:]
    n_rec = len(body) // (rec_samples * 2)
    data = np.frombuffer(body[: n_rec * rec_samples * 2], dtype="<i2").reshape(n_rec, rec_samples)
    out, off = {}, 0
    for i, lb in enumerate(h["labels"]):
        n = h["nsamp"][i]
        dig = data[:, off: off + n].astype(float).ravel()
        off += n
        scale = (h["pmax"][i] - h["pmin"][i]) / ((h["dmax"][i] - h["dmin"][i]) or 1)
        out[lb] = ((dig - h["dmin"][i]) * scale + h["pmin"][i], n, "")
    return h["start"], n_rec, out


def read_str(path: Path) -> dict[date, StrDay]:
    """Parse a ResMed STR.edf into one :class:`StrDay` per night with at least one session.

    ``Mask On`` / ``Mask Off`` hold minutes after the record's noon start (-1 = unused
    slot), so they give the exact mask-on and mask-off instants, which the flow files only
    show as session gaps. The same file carries the machine's AHI, leak and therapy
    statistics for the day.
    """
    start, n_rec, sig = _read_str_signals(Path(path))

    def find(*names):
        want = {n.replace(" ", "").lower() for n in names}
        for lb, v in sig.items():
            if lb.replace(" ", "").lower() in want:
                return v
        return None

    on, off, ev = find("MaskOn"), find("MaskOff"), find("MaskEvents")
    if on is None or off is None:
        raise ValueError(f"{Path(path).name}: no Mask On / Mask Off signals (not a STR.edf?)")
    per = on[1]
    stats = {}
    for lb, (v, spr, dim) in sig.items():
        key = _STR_STATS.get(lb.replace(" ", "").lower())
        if key and spr == 1 and len(v) >= n_rec:
            stats[key] = (v, dim.lower())
    days: dict[date, StrDay] = {}
    for r in range(n_rec):
        rec_start = start + timedelta(days=r)
        sessions = []
        for k in range(per):
            a, b = on[0][r * per + k], off[0][r * per + k]
            if a < 0 or b < 0 or b <= a:  # unused slot, or a mask-on with no matching off
                continue
            sessions.append((rec_start + timedelta(minutes=float(a)),
                             rec_start + timedelta(minutes=float(b))))
        if not sessions:
            continue
        day = StrDay(night=(rec_start - timedelta(hours=12)).date(), sessions=sessions)
        if ev is not None and ev[1] == 1:
            day.mask_events = int(round(ev[0][r]))
        for key, (v, dim) in stats.items():
            x = float(v[r])
            if not np.isfinite(x) or x < 0:
                continue
            if key.startswith("leak") and "min" not in dim and ("s" in dim or (dim == "" and x < 3)):
                x *= 60.0  # L/s -> L/min (an unlabelled value under 3 can only be L/s)
            if key == "tidal_vol_med" and dim in ("l", ""):
                x *= 1000.0
            day.stats[key] = round(x, 2)
        days[day.night] = day
    return days
