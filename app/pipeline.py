"""Upload handling, night grouping, staging and persistence."""

from __future__ import annotations

import logging
import shutil
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from dataclasses import replace as replace_opts
from datetime import date, datetime, timedelta
from pathlib import Path, PurePosixPath

import numpy as np
import pandas as pd

from app.db import DATA_DIR, EPOCH_FIELDS, Epoch, Event, MachineDay, Night, SessionLocal
from app.ingest.o2ring import is_o2ring_raw, load_o2ring, looks_like_o2ring, raw_start
from app.ingest.resmed import (_RESMED_NAME, classify_resmed_file, drop_stray_sessions,
                               load_resmed, read_str)
from app.staging import engine as heuristic
from app.staging import sleepecg_engine
from app.staging import arousal as arousals_mod
from app.staging import awakenings as awakenings_mod
from app.staging import sync as clocksync
from app.staging.features import EPOCH_S, build_epochs

logger = logging.getLogger(__name__)
UPLOAD_ROOT = Path(DATA_DIR) / "uploads"
APNEA_KINDS = {"Obstructive apnea", "Central apnea", "Apnea", "Hypopnea"}
KEEP_EXT = {".edf", ".csv", ".txt"}
KEEP_RESMED = {"BRP", "EVE", "PLD"}


@dataclass
class ProcessOptions:
    engine: str = "heuristic"  # heuristic | sleepecg
    cpap_offset_s: float = 0.0  # added to ResMed timestamps (O2Ring/phone = real time)
    dayfirst: bool = False
    auto_sync: bool = False  # apply the detected CPAP clock correction when confident
    age: int | None = None
    gender: str | None = None
    params: dict = field(default_factory=dict)


def sleep_date(ts: datetime) -> date:
    """Nights run noon-to-noon and are named after the evening they start."""
    return (ts - timedelta(hours=12)).date()


# ------------------------------------------------------------------------------------
# Upload staging
# ------------------------------------------------------------------------------------
def extract_upload(files: list[tuple[str, bytes]], workdir: Path,
                   str_out: list[Path] | None = None) -> list[Path]:
    """Write uploaded files (and zip contents) into ``workdir``; returns useful files.

    ``STR.edf`` (the machine's daily summary) is not a night file: it goes to ``str_out``
    when given and is dropped otherwise."""
    workdir.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []

    def keep(name: str, data: bytes):
        base = PurePosixPath(name.replace("\\", "/")).name
        if base.lower() == "str.edf":
            if str_out is not None:
                dest = workdir / f"STR_{len(str_out)}.edf"
                dest.write_bytes(data)
                str_out.append(dest)
            return
        # raw O2Ring recordings have no extension: recognise them by content
        if not base or (Path(base).suffix.lower() not in KEEP_EXT
                        and not is_o2ring_raw(data[:40], len(data))):
            return
        m = _RESMED_NAME.search(base)
        if m and m.group(2).upper() not in KEEP_RESMED:
            return  # skip SAD/CSL/... - not used
        dest = workdir / base
        i = 1
        while dest.exists():
            dest = workdir / f"{Path(base).stem}_{i}{Path(base).suffix}"
            i += 1
        dest.write_bytes(data)
        out.append(dest)

    for name, data in files:
        if name.lower().endswith(".zip"):
            import io
            with zipfile.ZipFile(io.BytesIO(data)) as zf:
                for info in zf.infolist():
                    if not info.is_dir() and info.file_size < 500 * 1024 * 1024:
                        keep(info.filename, zf.read(info))
        else:
            keep(name, data)
    return out


def group_by_night(paths: list[Path], dayfirst: bool = False) -> dict[date, list[Path]]:
    groups: dict[date, list[Path]] = defaultdict(list)
    for p in paths:
        kind = classify_resmed_file(p) if p.suffix.lower() == ".edf" else None
        if kind == "STR":
            continue  # handled by import_str, not a night file
        if kind:
            m = _RESMED_NAME.search(p.name)
            if m:
                ts = datetime.strptime(m.group(1), "%Y%m%d_%H%M%S")
            else:
                from app.ingest.resmed import _parse_edf_header
                ts = _parse_edf_header(p.read_bytes()[:16384])["start"]
            groups[sleep_date(ts)].append(p)
        elif looks_like_o2ring(p):
            try:
                if p.suffix.lower() not in {".csv", ".txt"}:
                    groups[sleep_date(raw_start(p))].append(p)
                    continue
                from o2ring_analyzer.parser import parse_file
                t0 = parse_file(p, dayfirst=dayfirst).data["time"].iloc[0].to_pydatetime()
                groups[sleep_date(t0)].append(p)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Ignoring %s: not an O2Ring export (%s)", p.name, exc)
    return dict(groups)


# ------------------------------------------------------------------------------------
# Analysis
# ------------------------------------------------------------------------------------
def analyze(paths: list[Path], opts: ProcessOptions) -> dict:
    edf = [p for p in paths if p.suffix.lower() == ".edf"]
    csv = [p for p in paths if looks_like_o2ring(p)]
    resmed = load_resmed(edf) if edf else None
    if resmed and not resmed.segments:
        resmed = None if not resmed.events else resmed
    if resmed and opts.cpap_offset_s:
        shift = timedelta(seconds=opts.cpap_offset_s)
        for seg in resmed.segments:
            seg.start += shift
        for ev in resmed.events:
            ev.start += shift
        for q in resmed.pld:
            q.start += shift
    # machine/mask tests hours away from the night would otherwise read as hours awake
    oxi = load_o2ring(csv, dayfirst=opts.dayfirst) if csv else None
    ring = [(oxi.data["time"].iloc[0].to_pydatetime(), oxi.data["time"].iloc[-1].to_pydatetime())]         if oxi is not None and not oxi.data.empty else []
    trimmed = drop_stray_sessions(resmed, ring) if resmed else []
    if trimmed:
        logger.info("Ignoring short CPAP sessions away from the night: %s", trimmed)
    if resmed is not None and not resmed.segments and not resmed.events:
        resmed = None

    epochs = build_epochs(resmed, oxi)
    engine_used = "heuristic"
    prior = None
    if opts.engine == "sleepecg" and oxi is not None:
        if sleepecg_engine.available():
            try:
                prior = sleepecg_engine.prior_probs(epochs, oxi.data, opts.age, opts.gender)
                engine_used = "sleepecg+resp" if resmed else "sleepecg"
            except Exception as exc:  # noqa: BLE001
                logger.warning("sleepecg failed, falling back to heuristic: %s", exc)
        else:
            logger.warning("sleepecg requested but not installed; using heuristic")
    staged = heuristic.stage(epochs, opts.params, prior_probs=prior)

    events = []
    if resmed:
        events += [dict(t=e.start, duration_s=e.duration_s, kind=e.kind, source="resmed")
                   for e in resmed.events]
    if oxi is not None:
        for ev in (oxi.metrics.get("events", {}).get("4") or []):
            t = ev.get("start") or ev.get("start_time")
            if t:
                events.append(dict(t=pd.Timestamp(t).to_pydatetime(),
                                   duration_s=float(ev.get("duration_s", 0) or 0),
                                   kind="Desat ≥4%", source="o2ring"))
        # arousals: pulse surges in sleep + brief wake marks kept asleep, with a cause
        for a in arousals_mod.detect(staged, oxi.data, events):
            events.append(dict(t=a["t"], duration_s=a["duration_s"],
                               kind=arousals_mod.kind_for(a["cause"]), source="arousal"))
    events.sort(key=lambda e: e["t"])
    sync = None
    if resmed and resmed.segments and oxi is not None:
        try:
            sync = clocksync.estimate(resmed.segments, events, oxi.data, opts.cpap_offset_s)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Clock-sync estimate failed: %s", exc)
    if sync and opts.auto_sync and sync.get("confidence") == "high" and sync.get("needs_change"):
        from dataclasses import replace
        logger.info("Auto-sync: CPAP clock correction %s -> %s s", opts.cpap_offset_s,
                    sync["suggested_offset_s"])
        again = analyze(paths, replace(opts, cpap_offset_s=float(sync["suggested_offset_s"]),
                                       auto_sync=False))
        again["sync"] = {**(again.get("sync") or {}), "auto_applied_from": opts.cpap_offset_s}
        return again
    return {
        "sync": sync,
        "offset_used": opts.cpap_offset_s,
        "epochs": staged,
        "events": events,
        "oximetry": oxi.metrics if oxi is not None else None,
        "has_resmed": resmed is not None and bool(resmed.segments),
        "has_o2ring": oxi is not None,
        "engine": engine_used,        "trimmed": trimmed,
        "recorded_min": _recorded_min(resmed, oxi),
        # what each awakening looked like (pulse ramp, stage before, trigger, mask off)
        "wakeups": awakenings_mod.detect(staged, oxi.data if oxi is not None else None, events),
    }


MIN_NIGHT_MIN = 60  # less recording than this is a machine / mask test, not a night


def _recorded_min(resmed, oxi) -> float:
    if resmed is not None and resmed.segments:
        return sum((s.end - s.start).total_seconds() for s in resmed.segments) / 60
    if oxi is not None and not oxi.data.empty:
        t = oxi.data["time"]
        return (t.iloc[-1] - t.iloc[0]).total_seconds() / 60
    return 0.0


def segments(epochs: pd.DataFrame) -> list[dict]:
    out = []
    st = epochs["stage"].to_numpy()
    for s, e, lb in heuristic._runs(st):
        t0 = epochs["t"].iloc[s]
        out.append({"stage": lb, "start": t0, "end": t0 + timedelta(seconds=(e - s) * EPOCH_S),
                    "minutes": (e - s) * EPOCH_S / 60})
    return out


def summarize(epochs: pd.DataFrame, events: list[dict], oxi: dict | None) -> dict:
    st = epochs["stage"].to_numpy()
    ep_min = EPOCH_S / 60
    sleep = st != heuristic.WAKE
    s: dict = {"epochs": int(len(st)), "tib_min": round(len(st) * ep_min, 1)}
    if not sleep.any():
        s.update(tst_min=0, sleep_efficiency=0)
        return s
    first, last = int(np.argmax(sleep)), int(len(sleep) - 1 - np.argmax(sleep[::-1]))
    period = st[first:last + 1]
    tst = sleep.sum() * ep_min
    s.update(
        sleep_onset=epochs["t"].iloc[first].isoformat(),
        final_wake=(epochs["t"].iloc[last] + timedelta(seconds=EPOCH_S)).isoformat(),
        sol_min=round(first * ep_min, 1),
        tst_min=round(tst, 1),
        waso_min=round((period == heuristic.WAKE).sum() * ep_min, 1),
        sleep_efficiency=round(100 * tst / (len(st) * ep_min), 1),
        awake_min=round((st == heuristic.WAKE).sum() * ep_min, 1),
        nrem_min=round((st == heuristic.NREM).sum() * ep_min, 1),
        rem_min=round((st == heuristic.REM).sum() * ep_min, 1),
    )
    s["nrem_pct_tst"] = round(100 * s["nrem_min"] / tst, 1)
    s["rem_pct_tst"] = round(100 * s["rem_min"] / tst, 1)
    if "deep" in epochs and epochs["deep"].notna().any():
        deep = epochs["deep"].fillna(0).to_numpy() > 0
        s["deep_min"] = round(deep.sum() * ep_min, 1)
        s["deep_pct_tst"] = round(100 * s["deep_min"] / tst, 1)
        s["deep_periods"] = sum(1 for _, _, lb in heuristic._runs(deep) if lb)
    if "arousal" in epochs and epochs["arousal"].notna().any():
        # O2Ring night: arousal events (pulse surges + brief wake marks kept asleep),
        # each tagged with a likely cause
        ar = [{"cause": arousals_mod.cause_of(e["kind"])} for e in events
              if e["source"] == "arousal"]
        s.update(arousals_mod.summarize(ar, tst))
    rem_idx = np.where(st == heuristic.REM)[0]
    s["rem_latency_min"] = round((rem_idx[0] - first) * ep_min, 1) if len(rem_idx) else None
    s["rem_periods"] = sum(1 for _, _, lb in heuristic._runs(period) if lb == heuristic.REM)
    s["awakenings"] = sum(1 for a, b, lb in heuristic._runs(period)
                          if lb == heuristic.WAKE and b - a >= 2)
    t0 = epochs["t"].iloc[0]
    apneas = [e for e in events if e["source"] == "resmed" and e["kind"] in APNEA_KINDS]
    if any(e["source"] == "resmed" for e in events) or "resp_events" in epochs and \
            epochs["resp_events"].notna().any():
        in_sleep = [e for e in apneas
                    if 0 <= int((e["t"] - t0).total_seconds() // EPOCH_S) < len(st)
                    and sleep[int((e["t"] - t0).total_seconds() // EPOCH_S)]]
        s["ahi_sleep"] = round(len(in_sleep) / (tst / 60), 1) if tst else None
        s["resp_events"] = len(apneas)
        # AHI split by event type, for the CPAP trend chart (same in-sleep rule)
        s["ahi_by_kind"] = {k: round(sum(e["kind"] == k for e in in_sleep) / (tst / 60), 2)
                            for k in sorted(APNEA_KINDS)} if tst else {}
        s["rera_count"] = sum(1 for e in events if e["source"] == "resmed"
                              and e["kind"] not in APNEA_KINDS)
    if "flow_present" in epochs and epochs["flow_present"].notna().any():
        # CPAP use: time with the mask on, and how often it came off and went back on
        on = epochs["flow_present"].fillna(0).to_numpy() >= 1
        s["usage_min"] = round(on.sum() * ep_min, 1)
        if on.any():
            a, b = int(np.argmax(on)), int(len(on) - np.argmax(on[::-1]))
            s["mask_breaks"] = sum(1 for _, _, lb in heuristic._runs(on[a:b]) if not lb)
    hr_sleep = epochs.loc[sleep, "hr"]
    if hr_sleep.notna().any():
        s["hr_sleep_mean"] = round(float(hr_sleep.mean()), 1)
        s["hr_rem_mean"] = round(float(epochs.loc[st == heuristic.REM, "hr"].mean()), 1) \
            if (st == heuristic.REM).any() else None
        s["hr_nrem_mean"] = round(float(epochs.loc[st == heuristic.NREM, "hr"].mean()), 1)
    rr = epochs.loc[sleep, "resp_rate"]
    if rr.notna().any():
        s["resp_rate_sleep"] = round(float(rr.median()), 1)
    # what the machine itself measured breath by breath (PLD), and Ti / Te
    for k in ("resp_rate_dev", "tidal_vol", "minute_vent", "ti", "te"):
        if k in epochs and epochs.loc[sleep, k].notna().any():
            s[f"{k}_sleep"] = round(float(epochs.loc[sleep, k].median()), 2)
    if "resp_rate_dev_sleep" in s and "resp_rate_sleep" in s:
        # our breath count from the flow vs the machine's: they should agree within ~1/min
        s["resp_rate_diff"] = round(s["resp_rate_sleep"] - s["resp_rate_dev_sleep"], 1)
    if "ti_sleep" in s and "te_sleep" in s and s["te_sleep"]:
        s["ie_ratio"] = round(s["ti_sleep"] / s["te_sleep"], 2)
    if "steady" in epochs and epochs["steady"].notna().any():
        # steady breathing (breath-size steadiness over 2 min): how much of the sleep, and
        # how it lines up with the ring-based deep estimate when both exist
        st_on = epochs["steady"].fillna(0).to_numpy() > 0
        s["steady_min"] = round(float((st_on & sleep).sum()) * ep_min, 1)
        s["steady_pct_tst"] = round(100 * s["steady_min"] / tst, 1) if tst else None
        if "deep" in epochs and epochs["deep"].notna().any():
            deep = epochs["deep"].fillna(0).to_numpy() > 0
            both = int((st_on & deep).sum())
            s["steady_deep"] = {
                "deep_epochs": int(deep.sum()), "steady_epochs": int((st_on & sleep).sum()),
                "both": both,
                "of_deep": round(both / deep.sum(), 2) if deep.sum() else None,
                "of_steady": round(both / (st_on & sleep).sum(), 2) if (st_on & sleep).sum() else None}
    if oxi:
        s["spo2_mean"] = (oxi.get("spo2") or {}).get("mean")
        s["spo2_min"] = (oxi.get("spo2") or {}).get("min")
        s["odi4"] = (oxi.get("odi") or {}).get("odi4")
        t90 = next((t for t in oxi.get("threshold_times", []) if t["label"] == "T90"), None)
        s["t90_min"] = t90["minutes"] if t90 else None
    return {k: (round(v, 1) if isinstance(v, float) else v) for k, v in s.items()}


# ------------------------------------------------------------------------------------
# Machine summary (STR.edf)
# ------------------------------------------------------------------------------------
def import_str(path: Path) -> int:
    """Store the per-day summary of a ResMed STR.edf and attach it to nights already imported.

    Returns the number of days with a mask session. Staging does not use it (the flow
    files already say when the mask was on); it adds the exact mask on/off instants, the
    machine's own AHI and leak figures, and a cross-check of our analysis against them."""
    days = read_str(path)
    with SessionLocal() as db:
        for d, day in days.items():
            row = db.get(MachineDay, d)
            if row is None:
                db.add(MachineDay(night_date=d, data=day.as_dict()))
            else:
                row.data = day.as_dict()
        db.flush()
        for n in db.query(Night).filter(Night.night_date.in_(list(days))):
            _attach_machine(n, days[n.night_date].as_dict())
        db.commit()
    return len(days)


def _shift_iso(ts: str, shift_s: float) -> str:
    return (datetime.fromisoformat(ts) + timedelta(seconds=shift_s)).isoformat()


def _attach_machine(night: Night, data: dict | None) -> None:
    """Put the machine's STR summary into the night's summary (on the corrected clock)."""
    summary = dict(night.summary or {})
    if not data:
        summary.pop("machine", None)
    else:
        shift = night.cpap_offset_s or 0.0
        m = {**data, "sessions": [{**x, "on": _shift_iso(x["on"], shift), "off": _shift_iso(x["off"], shift)}
                                  for x in data["sessions"]]}
        if summary.get("usage_min") is not None:
            # flow-derived mask time vs the machine's: a gap means missing flow files
            m["usage_gap_min"] = round(summary["usage_min"] - m["usage_min"], 1)
        ahi = (m.get("stats") or {}).get("ahi")
        if ahi is not None and summary.get("ahi_sleep") is not None:
            m["ahi_gap"] = round(summary["ahi_sleep"] - ahi, 1)
        summary["machine"] = m
    night.summary = summary  # reassigned: SQLAlchemy does not see in-place JSON edits


# ------------------------------------------------------------------------------------
# Persistence
# ------------------------------------------------------------------------------------
def _clean(v):
    return None if v is None or (isinstance(v, float) and not np.isfinite(v)) else float(v)


def save_night(night_date: date, paths: list[Path], opts: ProcessOptions,
               replace: bool = True, notes: str | None = None) -> tuple[Night | None, str]:
    with SessionLocal() as db:
        existing = db.query(Night).filter_by(night_date=night_date).one_or_none()
        night_dir = UPLOAD_ROOT / night_date.isoformat()
        added = len(paths)
        if existing:
            if not replace:
                # Without "replace", an existing night still takes files it doesn't have
                # yet - e.g. the O2Ring recording imported after the SD card - and is
                # re-analysed with them; files it already has are left alone.
                have = set(existing.files or [])
                if night_dir.exists():
                    have |= {q.name for q in night_dir.iterdir() if q.is_file()}
                paths = [p for p in paths if p.name not in have]
                added = len(paths)
                if not paths:
                    return existing, "skipped (already imported)"
            if not opts.cpap_offset_s and existing.cpap_offset_s:
                # keep this night's CPAP clock correction unless one was given
                opts = replace_opts(opts, cpap_offset_s=existing.cpap_offset_s)
        # move files into the night's permanent folder (kept for re-processing); files
        # already there with the same name are replaced, everything else is kept
        new_dir = not night_dir.exists()
        night_dir.mkdir(parents=True, exist_ok=True)
        for p in paths:
            dest = night_dir / p.name
            if p.parent != night_dir:
                if dest.exists():
                    dest.unlink()
                shutil.move(str(p), dest)
        all_paths = sorted(q for q in night_dir.iterdir() if q.is_file())
        opts, inherited = _maybe_inherit(db, night_date, all_paths, opts)
        result = analyze(all_paths, opts)
        if inherited:
            result["sync"] = inherited
        if not existing and result["recorded_min"] < MIN_NIGHT_MIN:
            if new_dir:
                shutil.rmtree(night_dir, ignore_errors=True)
            return None, f"skipped (only {result['recorded_min']:.0f} min recorded)"
        night = existing or Night(night_date=night_date)
        if existing:
            night.epochs.clear()
            night.events.clear()
        _fill(night, result, opts, all_paths, db)
        if notes is not None:
            night.notes = notes
        db.add(night)
        db.commit()
        if not existing:
            return night, "created"
        return night, "replaced" if replace else f"updated (+{added} file{'s' if added != 1 else ''})"


def _fill(night: Night, result: dict, opts: ProcessOptions, paths: list[Path], db=None) -> None:
    ep = result["epochs"]
    night.start = ep["t"].iloc[0].to_pydatetime() if hasattr(ep["t"].iloc[0], "to_pydatetime") \
        else ep["t"].iloc[0]
    night.end = night.start + timedelta(seconds=len(ep) * EPOCH_S)
    night.engine = result["engine"]
    night.has_resmed = result["has_resmed"]
    night.has_o2ring = result["has_o2ring"]
    night.cpap_offset_s = result["offset_used"]
    night.age, night.gender = opts.age, opts.gender
    night.files = [p.name for p in paths]
    night.summary = summarize(ep, result["events"], result["oximetry"])
    night.summary.update(_jsonable(awakenings_mod.summarize(ep, result.get("wakeups") or [])))
    if result.get("sync"):
        night.summary["sync"] = _jsonable(result["sync"])
    if result.get("trimmed"):
        night.summary["trimmed_sessions"] = result["trimmed"]
    night.oximetry = _jsonable(result["oximetry"]) if result["oximetry"] else None
    md = db.get(MachineDay, night.night_date) if db is not None and night.night_date else None
    if md is not None:
        _attach_machine(night, md.data)
    for i, row in enumerate(ep.itertuples(index=False)):
        night.epochs.append(Epoch(idx=i, t=pd.Timestamp(row.t).to_pydatetime(), stage=row.stage,
                                  **{f: _clean(getattr(row, f)) for f in EPOCH_FIELDS}))
    for e in result["events"]:
        night.events.append(Event(**e))


def _jsonable(o):
    if isinstance(o, dict):
        return {k: _jsonable(v) for k, v in o.items() if k != "events"}
    if isinstance(o, list):
        return [_jsonable(v) for v in o]
    if isinstance(o, (np.floating, float)):
        return None if not np.isfinite(o) else float(o)
    if isinstance(o, np.integer):
        return int(o)
    if isinstance(o, np.bool_):
        return bool(o)
    if isinstance(o, np.str_):
        return str(o)
    return o


INHERIT_MAX_DAYS = 60


def _maybe_inherit(db, night_date: date, paths: list[Path], opts: ProcessOptions):
    """CPAP-only night + auto-sync: reuse the correction found on the nearest earlier
    night that had both devices (e.g. a run of mask-only nights after a DST change)."""
    from dataclasses import replace as dc_replace

    has_csv = any(looks_like_o2ring(p) for p in paths)
    has_edf = any(p.suffix.lower() == ".edf" for p in paths)
    if not opts.auto_sync or opts.cpap_offset_s or has_csv or not has_edf:
        return opts, None
    prev = (db.query(Night)
            .filter(Night.night_date < night_date, Night.has_o2ring.is_(True),
                    Night.has_resmed.is_(True),
                    Night.night_date >= night_date - timedelta(days=INHERIT_MAX_DAYS))
            .order_by(Night.night_date.desc()).all())
    for n in prev:
        sync = (n.summary or {}).get("sync") or {}
        if sync.get("confidence") == "high" and not sync.get("needs_change"):
            if not n.cpap_offset_s:
                return opts, None  # nearest reliable night says the clock was fine
            return dc_replace(opts, cpap_offset_s=float(n.cpap_offset_s)), {
                "inherited_from": n.night_date.isoformat(), "inherited_id": n.id,
                "confidence": "inherited", "needs_change": False,
                "suggested_offset_s": n.cpap_offset_s,
                "dst_suspected": abs(abs(n.cpap_offset_s) - 3600) <= 600,
            }
    return opts, None


def reprocess(night_id: int, opts: ProcessOptions) -> Night:
    with SessionLocal() as db:
        night = db.get(Night, night_id)
        if night is None:
            raise KeyError(night_id)
        night_dir = UPLOAD_ROOT / night.night_date.isoformat()
        paths = sorted(q for q in night_dir.iterdir() if q.is_file())
        opts, inherited = _maybe_inherit(db, night.night_date, paths, opts)
        result = analyze(paths, opts)
        if inherited:
            result["sync"] = inherited
        night.epochs.clear()
        night.events.clear()
        db.flush()
        _fill(night, result, opts, paths, db)
        db.commit()
        return night
