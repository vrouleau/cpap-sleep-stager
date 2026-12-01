"""STR.edf (machine summary), the machine's own breath channels, Ti/Te from the flow,
steady breathing and the pressure-aware leak."""

import io
import zipfile
from datetime import date, datetime
from pathlib import Path

import numpy as np
import pandas as pd

from app.ingest.resmed import read_pld, read_str
from app.pipeline import ProcessOptions, analyze, summarize


def _files(d: Path, ring=True):
    fs = [p for p in d.rglob("*") if p.is_file() and not p.name.startswith("truth")
          and p.name != "STR.edf"]
    return fs if ring else [p for p in fs if p.suffix == ".edf"]


def _truth(demo_dir):
    (t,) = demo_dir.glob("truth_*.csv")
    return pd.read_csv(t, parse_dates=["t"])


def _epochs_with_truth(demo_dir, ring=True):
    r = analyze(_files(demo_dir, ring), ProcessOptions())
    m = r["epochs"].merge(_truth(demo_dir), on="t", suffixes=("", "_true"))
    return r, m


# ------------------------------------------------------------------ STR.edf
def test_str_sessions_and_stats(demo_dir):
    days = read_str(demo_dir / "STR.edf")
    assert list(days) == [date(2026, 11, 12)]
    d = days[date(2026, 11, 12)]
    assert len(d.sessions) == 2  # mask off for the bathroom break
    (a0, b0), (a1, b1) = d.sessions
    assert abs((a0 - datetime(2026, 11, 12, 22, 50)).total_seconds()) < 60
    assert 0 < (a1 - b0).total_seconds() < 15 * 60  # the gap is the break
    assert d.mask_events == 4  # 2 sessions x (on, off)
    assert 5 < d.stats["leak_p95"] < 12  # L/s converted to L/min
    assert 330 < d.stats["tidal_vol_med"] < 350  # L -> mL
    assert d.stats["ahi"] > 0


def test_str_s9_labels_and_gaps(tmp_path):
    import make_demo_data as m

    days = {date(2026, 11, 1): {"sessions": [(600.0, 900.0)], "stats": {"AHI": 3.0}},
            date(2026, 11, 3): {"sessions": [(610.0, 700.0), (720.0, 800.0)], "stats": {"AHI": 1.0}}}
    m.write_str(tmp_path / "STR.edf", days, s9=True)  # "Mask On" with a space; day 2 empty
    got = read_str(tmp_path / "STR.edf")
    assert sorted(got) == [date(2026, 11, 1), date(2026, 11, 3)]
    assert len(got[date(2026, 11, 3)].sessions) == 2
    assert abs((got[date(2026, 11, 1)].sessions[0][0] - datetime(2026, 11, 1, 22, 0)).total_seconds()) < 5


def test_str_not_a_night_file(demo_dir):
    from app.pipeline import extract_upload, group_by_night

    sink = []
    kept = extract_upload([("STR.edf", (demo_dir / "STR.edf").read_bytes())], demo_dir / "w", str_out=sink)
    assert kept == [] and [p.name for p in sink] == ["STR_0.edf"]
    assert extract_upload([("STR.edf", b"x")], demo_dir / "w2") == []  # dropped without a sink
    assert group_by_night([demo_dir / "STR.edf"]) == {}  # never treated as flow / events


def test_str_import_attaches_to_night(demo_dir):
    from fastapi.testclient import TestClient

    from app.db import MachineDay, SessionLocal
    from app.main import app

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for p in _files(demo_dir):
            zf.write(p, p.relative_to(demo_dir))
    with TestClient(app) as c:
        with SessionLocal() as db:  # other tests share this database and may have stored STR days
            db.query(MachineDay).delete()
            db.commit()
        # nights first, STR.edf afterwards: the night picks it up without re-analysis
        r = c.post("/api/nights", files=[("files", ("sd.zip", buf.getvalue(), "application/zip"))])
        nid = r.json()[0]["id"]
        assert "machine" not in c.get(f"/api/nights/{nid}").json()["summary"]
        r = c.post("/api/nights", files=[("files", ("STR.edf", (demo_dir / "STR.edf").read_bytes(),
                                                    "application/octet-stream"))])
        assert r.status_code == 200 and r.json()[0]["status"].startswith("machine summary")
        m = c.get(f"/api/nights/{nid}").json()["summary"]["machine"]
        assert len(m["sessions"]) == 2 and 430 < m["usage_min"] < 460
        assert abs(m["usage_gap_min"]) < 15  # flow-derived mask time agrees with the machine's
        # ...and a re-run (or an import with STR already stored) keeps it
        c.post(f"/nights/{nid}/reprocess", data={"engine": "heuristic", "offset": "0"})
        assert c.get(f"/api/nights/{nid}").json()["summary"]["machine"]["usage_min"] == m["usage_min"]
        # the CPAP clock correction moves the machine's mask times too
        c.post(f"/nights/{nid}/reprocess", data={"engine": "heuristic", "offset": "3600"})
        shifted = c.get(f"/api/nights/{nid}").json()["summary"]["machine"]["sessions"][0]["on"]
        assert shifted[11:13] == str((int(m["sessions"][0]["on"][11:13]) + 1) % 24).zfill(2)
        page = c.get(f"/nights/{nid}").text
        assert "Machine summary" in page
        c.delete(f"/api/nights/{nid}")


# ------------------------------------------------------- machine channels
def test_machine_breath_channels(demo_dir):
    r, m = _epochs_with_truth(demo_dir)
    s = summarize(r["epochs"], r["events"], r["oximetry"])
    assert 4 < s["minute_vent_sleep"] < 8 and 250 < s["tidal_vol_sleep"] < 500
    # the breaths/min we count from the flow agree with the machine's own figure
    assert abs(s["resp_rate_diff"]) < 2.5
    assert 0.55 < s["ie_ratio"] < 0.8


def test_ti_te_measured_from_flow(demo_dir):
    """Without the PLD's Ti/Te the flow gives them: the generator breathes 40 % in / 60 % out."""
    r, m = _epochs_with_truth(demo_dir, ring=False)
    ep = r["epochs"]
    for col in ("ti", "te"):
        assert ep[col].notna().sum() > 0.8 * len(ep[ep.flow_present == 1])
    nrem = m[(m.stage_true == "NREM") & m.ti.notna()]
    assert abs(nrem.ti.median() - 0.4 * 4.3) < 0.12  # the simulated NREM breath is 4.3 s
    assert abs(nrem.te.median() - 0.6 * 4.3) < 0.15
    assert (m[m.stage_true == "NREM"].ti.median() / m[m.stage_true == "NREM"].te.median()) < 0.8


def test_ti_te_from_pld_when_available(demo_dir):
    q = read_pld(sorted(demo_dir.rglob("*_PLD.edf"))[0])
    assert 1.4 < q.channels["ti"].mean() < 1.9 and 2.1 < q.channels["te"].mean() < 2.8


# --------------------------------------------------------- steady breathing
def test_steady_breathing_separates_sleep_from_wake(demo_dir):
    r, m = _epochs_with_truth(demo_dir, ring=False)
    by = m.groupby("stage_true")
    flag = by["steady"].mean()
    assert flag["NREM"] > 0.5 and flag["REM"] < 0.35 and flag["Awake"] < 0.1
    idx = by["steady_idx"].median()
    assert idx["NREM"] < idx["REM"] < idx["Awake"]


def test_steady_breathing_unit():
    from app.staging.features import steady_breathing

    fs = 25
    t = np.arange(0, 600, 1 / fs)
    even = 0.4 * np.sin(2 * np.pi * t / 4.3)
    swell = (0.4 + 0.25 * np.sin(2 * np.pi * t / 90)) * np.sin(2 * np.pi * t / 4.3)  # waxing-waning
    flat = np.zeros_like(t)
    s_even, s_swell = steady_breathing(even, fs), steady_breathing(swell, fs)
    assert np.nanmedian(s_even) < 5 < np.nanmedian(s_swell)
    assert np.isnan(steady_breathing(flat, fs)).all()  # mask off: no judgement
    assert steady_breathing(even[: fs * 30], fs).size == 0  # under three chunks: too little to judge


def test_deep_steady_weight_is_opt_in(demo_dir):
    from app.staging import engine

    r = analyze(_files(demo_dir), ProcessOptions())
    ep = r["epochs"].drop(columns=["stage", "deep", "arousal", "wake_score", "rem_score", "no_data"])
    base = engine.stage(ep)
    again = engine.stage(ep, {"deep_steady_weight": 0.0})
    pd.testing.assert_series_equal(base["deep"], again["deep"])
    mixed = engine.stage(ep, {"deep_steady_weight": 1.0})  # runs, same stages
    assert (mixed["stage"] == base["stage"]).all()
    s = summarize(r["epochs"], r["events"], r["oximetry"])
    assert s["steady_min"] > 0 and "steady_deep" in s


# ------------------------------------------------------------ leak
def test_leak_excess_ignores_pressure_shaped_offset():
    from app.staging.features import leak_excess

    rng = np.random.default_rng(3)
    n = 600
    pressure = np.where(np.arange(n) % 2 == 0, 6.0, 14.0)
    leak = 18 + 1.5 * (pressure - 6) + np.abs(rng.normal(0, 0.8, n))  # a big offset that grows with pressure
    leak[300:310] += 25  # one real episode
    df = pd.DataFrame({"pressure": pressure, "leak": leak})
    ex = leak_excess(df)
    assert ex.drop(range(300, 310)).median() < 1.5  # the offset drops out
    assert ex.iloc[300:310].min() > 18  # the episode stays
    assert leak_excess(df.iloc[:10]).isna().all()  # too little data to judge


def test_large_leak_needs_excess_over_the_nights_floor():
    """A night that leaks 30 L/min throughout must not blame every wake-up on leak."""
    from app.staging import awakenings

    n = 400
    t0 = pd.Timestamp("2026-11-12 23:00")
    st = np.array(["NREM"] * n, dtype=object)
    st[200:210] = "Awake"
    ep = pd.DataFrame({"t": [t0 + pd.Timedelta(seconds=30 * i) for i in range(n)], "stage": st,
                       "hr": np.nan, "flow_present": 1.0, "motion": 0.0,
                       "leak": 30.0, "pressure": 8.0})
    ep["leak_excess"] = 0.0
    flat = awakenings.detect(ep, None, [])
    ep.loc[195:199, ["leak", "leak_excess"]] = [45.0, 15.0]
    spike = awakenings.detect(ep, None, [])
    assert flat and "leak" not in flat[0]["before"]
    assert spike and "leak" in spike[0]["before"]


# ------------------------------------------------------------------ flow for the timeline
def test_flow_window_raw_and_envelope(demo_dir):
    from app.flow import flow_window

    day = demo_dir / "DATALOG" / "20261112"
    segs = flow_window(day, 0.0, datetime(2026, 11, 12, 23, 0), datetime(2026, 11, 12, 23, 2), 2000)
    assert segs and "hi" not in segs[0]  # 2 min = 3000 samples fits in 2 x 2000: raw
    raw = np.array(segs[0]["lo"])
    assert raw.max() > 10 and raw.min() < -5  # L/min both ways
    assert abs(segs[0]["step_ms"] - 40) < 1e-6
    env = flow_window(day, 0.0, datetime(2026, 11, 12, 22, 0), datetime(2026, 11, 13, 7, 0), 500)
    assert len(env) == 2  # the bathroom break splits the night
    assert all(len(e["hi"]) == 500 and len(e["lo"]) == 500 for e in env)
    assert all(h >= l for e in env for h, l in zip(e["hi"], e["lo"]))
    assert max(max(e["hi"]) for e in env) >= raw.max() - 1  # the envelope keeps the peaks
    later = flow_window(day, 3600.0, datetime(2026, 11, 13, 0, 0), datetime(2026, 11, 13, 0, 2), 2000)
    assert later and later[0]["lo"][5:200] == raw.round(1).tolist()[5:200]  # the clock correction moves it 1 h


def test_flow_api(demo_dir):
    from fastapi.testclient import TestClient

    from app.main import app

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for p in _files(demo_dir):
            zf.write(p, p.relative_to(demo_dir))
    with TestClient(app) as c:
        nid = c.post("/api/nights", files=[("files", ("sd.zip", buf.getvalue(), "application/zip"))]).json()[0]["id"]
        r = c.get(f"/api/nights/{nid}/flow", params={"start": "2026-11-12T22:00:00", "end": "2026-11-13T07:00:00", "points": 300})
        assert r.status_code == 200 and r.json()["unit"] == "L/min"
        assert sum(len(s["lo"]) for s in r.json()["segments"]) == 600
        assert c.get(f"/api/nights/{nid}/flow", params={"start": "x", "end": "y"}).status_code == 400
        assert c.get("/api/nights/999999/flow", params={"start": "2026-11-12T22:00:00", "end": "2026-11-12T23:00:00"}).status_code == 404
        c.delete(f"/api/nights/{nid}")
