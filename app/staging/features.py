"""Per-epoch feature extraction from ResMed flow and O2Ring pulse/motion."""

from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np
import pandas as pd
from scipy.signal import butter, find_peaks, sosfiltfilt

from app.ingest.o2ring import OximetryNight
from app.ingest.resmed import FlowSegment, ResmedNight

EPOCH_S = 30
CONTEXT_S = 45  # features use epoch +/- 45 s (2-minute window) for stability
MIN_BREATHS = 6


def detect_breaths(seg: FlowSegment) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Return (breath peak times [s from seg.start], tidal amplitudes, filtered flow)."""
    fs = seg.fs
    flow = np.nan_to_num(seg.flow)
    if len(flow) < fs * 20:
        return np.array([]), np.array([]), flow
    sos = butter(2, [0.08, min(1.2, fs / 2 * 0.9)], btype="band", fs=fs, output="sos")
    filt = sosfiltfilt(sos, flow)
    ref = np.percentile(np.abs(filt), 90) or 1e-6
    peaks, props = find_peaks(filt, distance=int(1.2 * fs), prominence=0.2 * ref)
    # tidal proxy: peak-to-preceding-trough excursion
    amps = props["prominences"]
    return peaks / fs, amps, filt


def breath_phases(filt: np.ndarray, fs: float) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per-breath inspiratory / expiratory time from the band-passed flow.

    A breath is one up-crossing of zero (inspiration starts; ResMed reports + = inspiration)
    to the next down-crossing (expiration starts) to the up-crossing after it. Crossings
    closer than 0.3 s are noise chatter and dropped in pairs. Returns
    (breath start s, Ti s, Te s), keeping only physiologically plausible breaths.
    """
    if len(filt) < fs * 20:
        return np.array([]), np.array([]), np.array([])
    sign = np.signbit(filt)  # True below zero
    cross = np.flatnonzero(sign[1:] != sign[:-1]) + 1
    if len(cross) < 3:
        return np.array([]), np.array([]), np.array([])
    keep = np.ones(len(cross), dtype=bool)
    gaps = np.diff(cross) / fs
    for i in np.flatnonzero(gaps < 0.3):
        if keep[i] and keep[i + 1]:
            keep[i] = keep[i + 1] = False
    cross = cross[keep]
    up = ~sign[cross]  # crossing goes to >= 0: start of inspiration
    out_t, out_ti, out_te = [], [], []
    i = 0
    while i + 2 < len(cross):
        if up[i] and not up[i + 1] and up[i + 2]:
            ti = (cross[i + 1] - cross[i]) / fs
            te = (cross[i + 2] - cross[i + 1]) / fs
            if 0.4 <= ti <= 6.0 and 0.6 <= te <= 12.0:
                out_t.append(cross[i] / fs)
                out_ti.append(ti)
                out_te.append(te)
            i += 2
        else:
            i += 1
    return np.array(out_t), np.array(out_ti), np.array(out_te)


STEADY_CHUNK_S = 20  # flow is judged in chunks this long
STEADY_WINDOW = 6  # ...and the chunk-to-chunk change over this many chunks (2 min)
STEADY_THRESHOLD = 10.0  # flagged "steady" at or below this (percent change per chunk)
STEADY_MIN_S = 60  # ...for at least this long
STEADY_MIN_RMS = 0.02  # chunks quieter than this (L/s) are mask-off / no breathing


def steady_breathing(flow: np.ndarray, fs: float) -> np.ndarray:
    """Steadiness of the breathing, one value per 20-s chunk (lower = steadier, NaN = none).

    The idea follows the "steady breathing" measure OSCAR borrowed from Loewenstein's deep
    sleep event: how much the breathing *amplitude* changes from one 20-s chunk to the
    next, judged over two minutes. Deep NREM breathes like a metronome, so the amplitude
    barely moves. Computed here as: RMS of each chunk (mean removed) -> percent change from
    the previous chunk -> RMS of those changes over the last 6 chunks -> a leaky average
    (step 1/6) to smooth it. Unlike the epoch features above it ignores the breath-to-
    breath interval and looks only at the size of the breaths.
    """
    n = int(round(fs * STEADY_CHUNK_S))
    k = len(flow) // n if n else 0
    if k < 3:
        return np.array([])
    x = np.nan_to_num(np.asarray(flow[: k * n], dtype=float)).reshape(k, n)
    rms = np.sqrt(((x - x.mean(axis=1, keepdims=True)) ** 2).mean(axis=1))
    live = rms >= STEADY_MIN_RMS
    prev = np.concatenate([[rms[0]], rms[:-1]])
    ok = live & (prev >= STEADY_MIN_RMS)
    diff = np.where(ok, 100.0 * (rms - prev) / np.where(prev > 0, prev, 1.0), np.nan)
    win = pd.Series(diff ** 2).rolling(STEADY_WINDOW, min_periods=3).mean()
    sq = np.sqrt(win.to_numpy())
    out = np.full(k, np.nan)
    f = np.nan
    for i in range(k):
        v = sq[i]
        if not np.isfinite(v):
            continue
        f = v if not np.isfinite(f) else f + (v - f) / STEADY_WINDOW
        out[i] = f
    out[~live] = np.nan
    return out


def leak_excess(df: pd.DataFrame, pct: float = 10.0) -> pd.Series:
    """Leak above this night's own floor at the same therapy pressure (L/min).

    A fixed "large leak" level cannot tell a mask that leaks a little at 14 cmH2O from one
    that leaks a lot at 6: the vent flow itself grows with pressure. ResMed already
    subtracts the vent flow it expects for the mask type you chose, but a wrong mask
    setting leaves a pressure-shaped offset. So each epoch's leak is compared with the low
    end (``pct`` percentile) of the epochs at the same pressure (1 cmH2O bins) on the same
    night. A steady offset drops out; a real leak episode stays.
    """
    out = pd.Series(np.nan, index=df.index)
    ok = df["leak"].notna() & df["pressure"].notna()
    if ok.sum() < 20:
        return out
    bins = df.loc[ok, "pressure"].round()
    floor_by = df.loc[ok, "leak"].groupby(bins).agg(lambda v: np.percentile(v, pct) if len(v) >= 10 else np.nan)
    overall = np.percentile(df.loc[ok, "leak"], pct)
    floor = bins.map(floor_by).fillna(overall)
    out[ok] = (df.loc[ok, "leak"] - floor).clip(lower=0)
    return out


def build_epochs(resmed: ResmedNight | None, oxi: OximetryNight | None) -> pd.DataFrame:
    """Build the 30-s epoch feature table covering the union of all recordings."""
    starts, ends = [], []
    if resmed and resmed.segments:
        starts.append(resmed.segments[0].start)
        ends.append(max(s.end for s in resmed.segments))
    if oxi is not None and not oxi.data.empty:
        starts.append(oxi.data["time"].iloc[0].to_pydatetime())
        ends.append(oxi.data["time"].iloc[-1].to_pydatetime())
    if not starts:
        raise ValueError("No usable ResMed BRP or O2Ring data found in upload")
    t0 = min(starts).replace(microsecond=0)
    t0 = t0 - timedelta(seconds=t0.second % EPOCH_S)
    n = int(np.ceil((max(ends) - t0).total_seconds() / EPOCH_S))
    ep_start = np.arange(n) * EPOCH_S
    ep_mid = ep_start + EPOCH_S / 2
    df = pd.DataFrame({"t": [t0 + timedelta(seconds=int(s)) for s in ep_start]})

    # ---------------- respiratory (ResMed BRP) ----------------
    cols = {k: np.full(n, np.nan) for k in
            ("resp_rate", "breath_cv", "amp_cv", "flow_present", "resp_events")}
    ti_d, te_d = np.full(n, np.nan), np.full(n, np.nan)  # derived from the flow
    steady_val = np.full(n * EPOCH_S, np.nan)  # steadiness, per second
    steady_flag = np.zeros(n * EPOCH_S)
    cols["flow_present"][:] = 0.0 if resmed and resmed.segments else np.nan
    if resmed and resmed.segments:
        all_t, all_a = [], []
        ph_t, ph_ti, ph_te = [], [], []
        for seg in resmed.segments:
            off = (seg.start - t0).total_seconds()
            bt, ba, filt = detect_breaths(seg)
            all_t.append(bt + off)
            all_a.append(ba)
            pt_, pti, pte = breath_phases(filt, seg.fs)
            ph_t.append(pt_ + off)
            ph_ti.append(pti)
            ph_te.append(pte)
            sv = steady_breathing(seg.flow, seg.fs)
            if len(sv):
                a = int(round(off))
                span = STEADY_CHUNK_S
                run = 0
                for ci, v in enumerate(sv):
                    lo_s, hi_s = a + ci * span, a + (ci + 1) * span
                    if lo_s < 0 or hi_s > len(steady_val):
                        continue
                    steady_val[lo_s:hi_s] = v
                    run = run + 1 if np.isfinite(v) and v <= STEADY_THRESHOLD else 0
                    if run * span >= STEADY_MIN_S:  # paint the whole run once it is long enough
                        steady_flag[hi_s - run * span:hi_s] = 1.0
            # flow present = epoch where >=50% of 1-s blocks carry real breathing signal
            fsi = max(1, int(round(seg.fs)))
            nsec = len(seg.flow) // fsi
            sec_std = np.nanstd(seg.flow[: nsec * fsi].reshape(nsec, fsi), axis=1) > 0.02
            sec_ep = ((off + np.arange(nsec)) // EPOCH_S).astype(int)
            ok = (sec_ep >= 0) & (sec_ep < n)
            on = np.bincount(sec_ep[ok], weights=sec_std[ok], minlength=n)
            frac = on / EPOCH_S
            cols["flow_present"] = np.where(frac >= 0.5, 1.0, cols["flow_present"])
        bt = np.concatenate(all_t)
        ba = np.concatenate(all_a)
        order = np.argsort(bt)
        bt, ba = bt[order], ba[order]
        lo = np.searchsorted(bt, ep_mid - EPOCH_S / 2 - CONTEXT_S)
        hi = np.searchsorted(bt, ep_mid + EPOCH_S / 2 + CONTEXT_S)
        for i in range(n):
            if cols["flow_present"][i] < 1:
                continue
            t, a = bt[lo[i]:hi[i]], ba[lo[i]:hi[i]]
            if len(t) < MIN_BREATHS:
                continue
            ii = np.diff(t)
            ii = ii[ii < 15]  # ignore gaps between sessions
            if len(ii) < MIN_BREATHS - 1:
                continue
            cols["resp_rate"][i] = 60.0 / np.median(ii)
            cols["breath_cv"][i] = np.std(ii) / np.mean(ii)
            cols["amp_cv"][i] = np.std(a) / max(np.mean(a), 1e-6)
        pt_all = np.concatenate(ph_t) if ph_t else np.array([])
        if len(pt_all):
            pti_all, pte_all = np.concatenate(ph_ti), np.concatenate(ph_te)
            order = np.argsort(pt_all)
            pt_all, pti_all, pte_all = pt_all[order], pti_all[order], pte_all[order]
            plo = np.searchsorted(pt_all, ep_mid - EPOCH_S / 2 - CONTEXT_S)
            phi = np.searchsorted(pt_all, ep_mid + EPOCH_S / 2 + CONTEXT_S)
            for i in range(n):
                if cols["flow_present"][i] < 1 or phi[i] - plo[i] < MIN_BREATHS:
                    continue
                ti_d[i] = np.median(pti_all[plo[i]:phi[i]])
                te_d[i] = np.median(pte_all[plo[i]:phi[i]])
        cols["resp_events"][:] = 0
        for ev in resmed.events:
            e = int((ev.start - t0).total_seconds() // EPOCH_S)
            if 0 <= e < n:
                cols["resp_events"][e] += 1
    for k, v in cols.items():
        df[k] = v

    # ---------------- machine data (ResMed PLD, every 2 s) ----------------
    # what the machine did and saw: therapy pressure and leak (median per epoch), flow
    # limitation and snoring (max per epoch)
    for k in ("pressure", "leak", "flow_lim", "snore", "resp_rate_dev", "tidal_vol",
              "minute_vent", "ti", "te"):
        df[k] = np.nan
    if resmed and resmed.pld:
        acc: dict[str, list[pd.Series]] = {}
        for q in resmed.pld:
            off = (q.start - t0).total_seconds()
            for k, v in q.channels.items():
                ep = ((off + np.arange(len(v)) / q.fs) // EPOCH_S).astype(int)
                ok = (ep >= 0) & (ep < n) & np.isfinite(v)
                acc.setdefault(k, []).append(pd.Series(v[ok], index=ep[ok]))
        for k, parts in acc.items():
            ser = pd.concat(parts)
            agg = ser.groupby(level=0).max() if k in ("flow_lim", "snore") else ser.groupby(level=0).median()
            df.loc[agg.index, k] = agg.to_numpy()

    # inspiratory / expiratory time: the machine's own value when the PLD has it, else
    # measured from the flow (the median of the breaths around each epoch)
    df["ti"] = df["ti"].fillna(pd.Series(ti_d, index=df.index))
    df["te"] = df["te"].fillna(pd.Series(te_d, index=df.index))

    # steady breathing (see steady_breathing): value and "steady for 1+ min" flag per epoch
    sv = pd.DataFrame({"v": steady_val, "f": steady_flag, "e": np.arange(n * EPOCH_S) // EPOCH_S})
    g = sv.groupby("e")
    df["steady_idx"] = g["v"].mean().reindex(range(n)).to_numpy()
    df["steady"] = np.where(df["steady_idx"].notna(), (g["f"].mean().reindex(range(n)).to_numpy() >= 0.5).astype(float), np.nan)

    # leak above this night's floor at the same pressure
    df["leak_excess"] = leak_excess(df)

    # ---------------- oximetry (O2Ring) ----------------
    for k in ("hr", "hr_std", "spo2", "spo2_min", "motion"):
        df[k] = np.nan
    if oxi is not None and not oxi.data.empty:
        o = oxi.data.copy()
        o["s"] = (o["time"] - pd.Timestamp(t0)).dt.total_seconds()
        o["ep"] = (o["s"] // EPOCH_S).astype(int)
        o = o[(o["ep"] >= 0) & (o["ep"] < n)]
        g = o.groupby("ep")
        df.loc[g.size().index, "hr"] = g["pulse"].mean()
        df.loc[g.size().index, "spo2"] = g["spo2"].mean()
        df.loc[g.size().index, "spo2_min"] = g["spo2"].min()
        df.loc[g.size().index, "motion"] = g["motion"].sum(min_count=1)
        # pulse variability over the 2-minute context window (1 Hz grid)
        hr = o.set_index(pd.to_timedelta(o["s"], unit="s"))["pulse"].resample("1s").mean() \
            .interpolate(limit=6, limit_area="inside")
        win = int(EPOCH_S + 2 * CONTEXT_S)
        hr_std = hr.rolling(win, center=True, min_periods=win // 3).std()
        idx = pd.to_timedelta(ep_mid, unit="s")
        df["hr_std"] = hr_std.reindex(idx, method="nearest", tolerance=pd.Timedelta("20s")).to_numpy()
    return df
