from __future__ import annotations

import csv
import io
import json
import logging
import os
import tempfile
from contextlib import asynccontextmanager
from datetime import date, datetime, time, timedelta
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import pipeline
from app import flow as flow_mod
from app.db import EPOCH_FIELDS, Night, SessionLocal, init_db
from app.staging import sleepecg_engine
from app.staging.features import EPOCH_S

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
BASE = Path(__file__).parent


@asynccontextmanager
async def lifespan(_app):
    init_db()
    # SLEEPECG=true: the optional engine (baked into the image) is used; load it once
    sleepecg_engine.bootstrap()
    yield


app = FastAPI(title="CPAP Sleep Stager", version="0.1.0", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=BASE / "static"), name="static")
templates = Jinja2Templates(directory=BASE / "templates")


def _static(name: str) -> str:
    """URL of a static file with its modification time appended, so browsers fetch a
    changed stylesheet or script instead of reusing a stale cached copy after an update."""
    try:
        v = int((BASE / "static" / name).stat().st_mtime)
    except OSError:
        v = 0
    return f"/static/{name}?v={v}"


templates.env.globals["static"] = _static

REPO_URL = "https://github.com/vrouleau/cpap-sleep-stager"


def _app_version() -> dict:
    """What is running: a release ("0.2.0", "0.2.0-sleepecg" from the image build), the
    main-branch build ("edge"), a git checkout (git describe), or "dev"."""
    import re
    import subprocess

    raw = os.environ.get("APP_VERSION", "").strip()
    commit = os.environ.get("APP_COMMIT", "").strip()
    if not raw or raw == "dev":
        try:  # running from a source checkout
            raw = subprocess.run(["git", "describe", "--tags", "--always", "--dirty"], cwd=BASE.parent,
                                 capture_output=True, text=True, timeout=3).stdout.strip() or "dev"
        except (OSError, subprocess.SubprocessError):
            raw = "dev"
    variant = " · sleepecg" if raw.endswith("-sleepecg") else ""
    base = raw.removesuffix("-sleepecg")
    if re.fullmatch(r"v?\d+\.\d+\.\d+", base):
        tag = "v" + base.lstrip("v")
        return {"version": tag, "label": tag + variant, "url": f"{REPO_URL}/releases/tag/{tag}"}
    if base == "edge":
        short = commit[:7]
        return {"version": "edge", "label": f"edge{' · ' + short if short else ''}{variant}",
                "url": f"{REPO_URL}/commit/{commit}" if commit else REPO_URL}
    return {"version": base, "label": base + variant, "url": REPO_URL}


APP_VERSION = _app_version()
templates.env.globals["app_version"] = APP_VERSION


def _fmt_min(m):
    if m is None:
        return "–"
    m = float(m)
    return f"{int(m // 60)}h{int(round(m % 60)):02d}" if m >= 60 else f"{m:.0f} min"


templates.env.filters["hm"] = _fmt_min


def _fmt_offset(sec):
    """Signed seconds -> '+1 h 0 min 12 s' / '-23 s'."""
    if sec is None:
        return "–"
    sec = int(round(float(sec)))
    sign = "−" if sec < 0 else "+"
    a = abs(sec)
    h, rem = divmod(a, 3600)
    m, s_ = divmod(rem, 60)
    parts = [f"{v} {u}" for v, u in ((h, "h"), (m, "min"), (s_, "s")) if v]
    return sign + " ".join(parts) if sec else "0 s"


templates.env.filters["offset"] = _fmt_offset


# ---------------------------------------------------------------- helpers
def _night_dict(n: Night, with_epochs: bool = False) -> dict:
    d = {
        "id": n.id, "night_date": n.night_date.isoformat(), "start": n.start, "end": n.end,
        "engine": n.engine, "has_resmed": n.has_resmed, "has_o2ring": n.has_o2ring,
        "summary": n.summary, "files": n.files, "notes": n.notes,
        "cpap_offset_s": n.cpap_offset_s, "wake_log": _wake_log_check(n),
    }
    if with_epochs:
        d["epoch_s"] = EPOCH_S
        d["epochs"] = [{"t": e.t.isoformat(), "stage": e.stage,
                        **{f: getattr(e, f) for f in EPOCH_FIELDS}} for e in n.epochs]
        d["events"] = [{"t": e.t.isoformat(), "duration_s": e.duration_s, "kind": e.kind,
                        "source": e.source} for e in n.events]
        d["oximetry"] = n.oximetry
    return d


def _segments(n: Night) -> list[dict]:
    out = []
    for e in n.epochs:
        st = "Deep" if e.stage == "NREM" and e.deep and e.deep > 0 else e.stage
        if out and out[-1]["stage"] == st:
            out[-1]["epochs"] += 1
        else:
            out.append({"stage": st, "start": e.t, "epochs": 1})
    from datetime import timedelta
    for s in out:
        s["end"] = s["start"] + timedelta(seconds=s["epochs"] * EPOCH_S)
        s["minutes"] = s["epochs"] * EPOCH_S / 60
    return out


def _resolve_clock(night_date: date, value: str) -> datetime:
    """'HH:MM' on the night of ``night_date`` (evening -> that date, before noon -> the
    next morning), or a full ISO timestamp."""
    value = value.strip()
    try:
        if "T" in value or len(value) > 8:
            return datetime.fromisoformat(value).replace(tzinfo=None)
        t = time.fromisoformat(value)
    except ValueError as exc:
        raise HTTPException(400, f"Not a time: {value!r} (use HH:MM)") from exc
    day = night_date if t.hour >= 12 else night_date + timedelta(days=1)
    return datetime.combine(day, t)


def _wake_log_check(n: Night) -> dict:
    """Compare what you logged as awake against what the app staged."""
    entries, tot_min, tot_hit = [], 0.0, 0.0
    epochs = [(e.t, e.stage) for e in n.epochs] if n.wake_log else []
    for i, w in enumerate(n.wake_log or []):
        a, b = datetime.fromisoformat(w["start"]), datetime.fromisoformat(w["end"])
        inside = [st for t, st in epochs if a <= t + timedelta(seconds=EPOCH_S / 2) < b]
        hit = sum(st == "Awake" for st in inside) * EPOCH_S / 60
        mins = len(inside) * EPOCH_S / 60
        tot_min, tot_hit = tot_min + mins, tot_hit + hit
        entries.append({"i": i, "start": w["start"], "end": w["end"],
                        "minutes": round((b - a).total_seconds() / 60, 1),
                        "recorded_min": mins, "staged_awake_min": hit,
                        "agreement_pct": round(100 * hit / mins) if mins else None})
    return {"entries": entries, "logged_min": tot_min, "staged_awake_min": tot_hit,
            "agreement_pct": round(100 * tot_hit / tot_min) if tot_min else None}


def _add_wake(night_id: int, start: str, end: str) -> None:
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        a, b = _resolve_clock(n.night_date, start), _resolve_clock(n.night_date, end)
        if b <= a:
            b += timedelta(days=1) if (a - b) > timedelta(hours=12) else timedelta(0)
        if b <= a:
            raise HTTPException(400, "End must be after start")
        log = list(n.wake_log or []) + [{"start": a.isoformat(), "end": b.isoformat()}]
        n.wake_log = sorted(log, key=lambda w: w["start"])
        db.commit()


def _remove_wake(night_id: int, i: int) -> None:
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        log = list(n.wake_log or [])
        if not 0 <= i < len(log):
            raise HTTPException(404)
        del log[i]
        n.wake_log = log
        db.commit()


async def _ingest(files: list[UploadFile], opts: pipeline.ProcessOptions, replace: bool,
                  notes: str | None) -> list[dict]:
    payload = [(f.filename or "upload", await f.read()) for f in files]
    with tempfile.TemporaryDirectory() as tmp:
        str_files: list[Path] = []
        paths = pipeline.extract_upload(payload, Path(tmp), str_out=str_files)
        if not paths and not str_files:
            raise HTTPException(400, "No BRP.edf / EVE.edf / O2Ring .csv files found in upload")
        results, str_results = [], []
        for sf in str_files:  # the machine's daily summary: stored by date, any order
            try:
                days = pipeline.import_str(sf)
                str_results.append({"night_date": "STR.edf", "status": f"machine summary: {days} days"})
            except Exception as exc:  # noqa: BLE001
                logging.exception("Failed STR.edf")
                str_results.append({"night_date": "STR.edf", "status": f"error: {exc}"})
        groups = pipeline.group_by_night(paths, dayfirst=opts.dayfirst) if paths else {}
        if not groups and not str_files:
            raise HTTPException(400, "Could not recognise any ResMed or O2Ring recordings")
        for d, ps in sorted(groups.items()):
            try:
                night, status = pipeline.save_night(d, ps, opts, replace=replace, notes=notes)
                results.append({"night_date": d.isoformat(), "status": status,
                                **({"id": night.id} if night else {})})
            except Exception as exc:  # noqa: BLE001
                logging.exception("Failed night %s", d)
                results.append({"night_date": d.isoformat(), "status": f"error: {exc}"})
        return results + str_results  # nights first: callers read the first entries as nights


def _opts(engine: str, offset: float, dayfirst: bool, age: str | None, gender: str | None,
          auto_sync: bool = False):
    if engine not in ("heuristic", "sleepecg"):  # not chosen: follow the SLEEPECG switch
        engine = sleepecg_engine.default_engine()
    return pipeline.ProcessOptions(
        engine=engine, cpap_offset_s=offset, dayfirst=dayfirst, auto_sync=auto_sync,
        age=int(age) if age else None, gender=gender or None)


# ---------------------------------------------------------------- HTML
def _trend_rows() -> list[dict]:
    """Per-night summaries for the trend dashboards (charts filter them by range)."""
    with SessionLocal() as db:
        rows = db.query(Night.id, Night.night_date, Night.has_resmed, Night.has_o2ring,
                        Night.summary).order_by(Night.night_date).all()
    return [{"id": r.id, "d": r.night_date.isoformat(), "cpap": r.has_resmed,
             "ring": r.has_o2ring, "s": {k: v for k, v in (r.summary or {}).items() if k != "sync"}}
            for r in rows]


def _trends(request: Request, page: str, title: str):
    rows = _trend_rows()
    if not rows:
        return RedirectResponse("/import", status_code=303)
    # embedded in a <script type="application/json">: keep "</" out of it
    data = json.dumps(_jsonsafe(rows)).replace("</", "<\\/")
    return templates.TemplateResponse(request, "trends.html", {
        "active": page, "page": page, "title": title, "has_nights": bool(rows),
        "nights_json": data})


@app.get("/", response_class=HTMLResponse)
def sleep_trends(request: Request):
    return _trends(request, "sleep", "Sleep trends")


@app.get("/cpap", response_class=HTMLResponse)
def cpap_trends(request: Request):
    return _trends(request, "cpap", "CPAP trends")


@app.get("/reports", response_class=HTMLResponse)
def reports(request: Request):
    rows = _trend_rows()
    if not rows:
        return RedirectResponse("/import", status_code=303)
    data = json.dumps(_jsonsafe(rows)).replace("</", "<\\/")
    return templates.TemplateResponse(request, "report.html", {"active": "reports", "nights_json": data})


NIGHTS_PER_PAGE = 30

# ------------------------------------------------------------- re-analyse all nights
# After an app update (new arousal causes, wake-up analysis...) existing nights only get
# the new numbers once re-analysed. Runs in the background, oldest night first (so a
# CPAP clock correction can carry forward), each night with the settings it had.
_REPROCESS = {"running": False, "done": 0, "total": 0, "errors": [], "finished": None}


def _reprocess_all(dayfirst: bool) -> None:
    with SessionLocal() as db:
        rows = [(n.id, n.night_date.isoformat(), n.engine or "", n.cpap_offset_s or 0.0, n.age, n.gender)
                for n in db.query(Night).order_by(Night.night_date)]
    _REPROCESS.update(running=True, done=0, total=len(rows), errors=[], finished=None)
    try:
        for nid, d, eng, off, age, gender in rows:
            try:
                pipeline.reprocess(nid, pipeline.ProcessOptions(
                    engine="sleepecg" if "sleepecg" in eng else "heuristic", cpap_offset_s=off,
                    dayfirst=dayfirst, age=age, gender=gender))
            except Exception as exc:  # noqa: BLE001 - keep going, report at the end
                logging.exception("Re-analysis failed for %s", d)
                _REPROCESS["errors"].append(f"{d}: {exc}")
            _REPROCESS["done"] += 1
    finally:
        _REPROCESS.update(running=False, finished=datetime.now().isoformat(timespec="seconds"))


def start_reprocess_all(dayfirst: bool = False, background: bool = True) -> bool:
    if _REPROCESS["running"]:
        return False
    _REPROCESS["running"] = True
    if background:
        import threading
        threading.Thread(target=_reprocess_all, args=(dayfirst,), name="reprocess-all", daemon=True).start()
    else:
        _reprocess_all(dayfirst)
    return True


@app.post("/nights/reprocess-all")
def reprocess_all_form(dayfirst: bool = Form(False)):
    start_reprocess_all(dayfirst)
    return RedirectResponse("/nights", status_code=303)


@app.get("/api/reprocess-all")
def api_reprocess_all_status():
    return dict(_REPROCESS)


@app.post("/api/reprocess-all")
def api_reprocess_all(dayfirst: bool = False):
    return {"started": start_reprocess_all(dayfirst), **_REPROCESS}


def _pager(page: int, pages: int) -> list[int | None]:
    """Page numbers to show: first, last, and two either side of the current one
    (None = a gap)."""
    keep = {1, pages, *range(page - 2, page + 3)}
    out: list[int | None] = []
    for p in range(1, pages + 1):
        if p in keep:
            out.append(p)
        elif out and out[-1] is not None:
            out.append(None)
    return out


@app.get("/nights", response_class=HTMLResponse)
def nights_page(request: Request, page: int = 1):
    with SessionLocal() as db:
        total = db.query(Night).count()
        pages = max(1, -(-total // NIGHTS_PER_PAGE))
        page = min(max(1, page), pages)
        rows = [_night_dict(n) for n in db.query(Night).order_by(Night.night_date.desc())
                .offset((page - 1) * NIGHTS_PER_PAGE).limit(NIGHTS_PER_PAGE)]
    first = (page - 1) * NIGHTS_PER_PAGE + 1 if total else 0
    return templates.TemplateResponse(request, "nights.html", {
        "active": "nights", "nights": rows, "total": total, "page": page, "pages": pages,
        "first": first, "last": first + len(rows) - 1, "pager": _pager(page, pages),
        "reprocess": dict(_REPROCESS)})


@app.get("/import", response_class=HTMLResponse)
def import_page(request: Request, imported: int | None = None):
    with SessionLocal() as db:
        recent = db.query(Night).order_by(Night.created_at.desc()).limit(30).all()
        recent = [{"id": n.id, "night_date": n.night_date, "has_resmed": n.has_resmed,
                   "has_o2ring": n.has_o2ring, "files": n.files or [], "created_at": n.created_at}
                  for n in recent]
    return templates.TemplateResponse(request, "import.html", {
        "active": "import", "recent": recent, "imported": imported,
        "sleepecg": sleepecg_engine.available(),
        "sleepecg_status": sleepecg_engine.status()})


@app.post("/settings/sleepecg")
def sleepecg_setting_form(request: Request, enabled: bool = Form(False)):
    sleepecg_engine.set_enabled(enabled)
    back = request.headers.get("referer") or "/import"
    return RedirectResponse(back if back.startswith(str(request.base_url)) else "/import", status_code=303)


@app.get("/api/settings")
def api_settings():
    return {"sleepecg": sleepecg_engine.status()}


@app.put("/api/settings")
def api_settings_put(body: dict):
    if "sleepecg" in body:
        sleepecg_engine.set_enabled(bool(body["sleepecg"]))
    return {"sleepecg": sleepecg_engine.status()}


@app.post("/upload")
async def upload_form(files: list[UploadFile] = File(...), engine: str = Form("auto"),
                      offset: float = Form(0.0), dayfirst: bool = Form(False),
                      replace: bool = Form(False), age: str | None = Form(None),
                      gender: str | None = Form(None), notes: str | None = Form(None),
                      auto_sync: bool = Form(False)):
    results = await _ingest(files, _opts(engine, offset, dayfirst, age, gender, auto_sync), replace,
                            notes or None)
    ok = [r for r in results if "id" in r]
    if len(ok) == 1:
        return RedirectResponse(f"/nights/{ok[0]['id']}", status_code=303)
    return RedirectResponse("/import?imported=" + str(len(ok)), status_code=303)


@app.get("/nights/{night_id}", response_class=HTMLResponse)
def night_page(request: Request, night_id: int):
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        prev_n = db.query(Night).filter(Night.night_date < n.night_date) \
            .order_by(Night.night_date.desc()).first()
        next_n = db.query(Night).filter(Night.night_date > n.night_date) \
            .order_by(Night.night_date).first()
        # the Nights page (newest first) that lists this night, for the back link
        newer = db.query(Night).filter(Night.night_date > n.night_date).count()
        ctx = {"n": _night_dict(n), "segments": _segments(n),
               "events": [e for e in n.events if e.source == "resmed"],
               "prev_id": prev_n.id if prev_n else None, "next_id": next_n.id if next_n else None,
               "sleepecg": sleepecg_engine.available(),
               "sleepecg_status": sleepecg_engine.status(), "active": "nights",
               "list_page": newer // NIGHTS_PER_PAGE + 1}
    return templates.TemplateResponse(request, "night.html", ctx)


@app.post("/nights/{night_id}/reprocess")
def reprocess_form(night_id: int, engine: str = Form("heuristic"), offset: float = Form(0.0),
                   dayfirst: bool = Form(False), age: str | None = Form(None),
                   gender: str | None = Form(None), auto_sync: bool = Form(False)):
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        age = age or (str(n.age) if n.age else None)
        gender = gender or n.gender
    pipeline.reprocess(night_id, _opts(engine, offset, dayfirst, age, gender, auto_sync))
    return RedirectResponse(f"/nights/{night_id}", status_code=303)


@app.post("/nights/{night_id}/wake-log")
def wake_log_form(night_id: int, start: str = Form(...), end: str = Form(...)):
    _add_wake(night_id, start, end)
    return RedirectResponse(f"/nights/{night_id}#wake-log", status_code=303)


@app.post("/nights/{night_id}/wake-log/{i}/delete")
def wake_log_delete_form(night_id: int, i: int):
    _remove_wake(night_id, i)
    return RedirectResponse(f"/nights/{night_id}#wake-log", status_code=303)


@app.post("/nights/{night_id}/delete")
def delete_form(night_id: int):
    _delete(night_id)
    return RedirectResponse("/nights", status_code=303)


# ---------------------------------------------------------------- JSON API
@app.get("/api/health")
def health():
    return {"ok": True, "sleepecg": sleepecg_engine.available(),
            "sleepecg_status": sleepecg_engine.status(), "version": APP_VERSION["label"]}


@app.get("/api/nights")
def api_nights():
    with SessionLocal() as db:
        return [_night_dict(n) for n in db.query(Night).order_by(Night.night_date.desc())]


@app.post("/api/nights")
async def api_upload(files: list[UploadFile] = File(...), engine: str = Form("auto"),
                     offset: float = Form(0.0), dayfirst: bool = Form(False),
                     replace: bool = Form(True), age: str | None = Form(None),
                     gender: str | None = Form(None), auto_sync: bool = Form(False),
                     notes: str | None = Form(None)):
    return await _ingest(files, _opts(engine, offset, dayfirst, age, gender, auto_sync),
                         replace, notes or None)


@app.get("/api/nights/{night_id}")
def api_night(night_id: int):
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        return JSONResponse(_jsonsafe(_night_dict(n, with_epochs=True)))


@app.get("/api/nights/{night_id}/flow")
def api_flow(night_id: int, start: str, end: str, points: int = 1000):
    """Flow rate (L/min) between two local times, summarised to ``points`` buckets."""
    try:
        a, b = datetime.fromisoformat(start), datetime.fromisoformat(end)
    except ValueError:
        raise HTTPException(400, "start / end must be ISO local times") from None
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        night_dir = pipeline.UPLOAD_ROOT / n.night_date.isoformat()
        offset = n.cpap_offset_s or 0.0
    return {"unit": "L/min", "segments": flow_mod.flow_window(night_dir, offset, a, b, points)}


@app.get("/api/nights/{night_id}/segments")
def api_segments(night_id: int):
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        return [{**s, "start": s["start"].isoformat(), "end": s["end"].isoformat()}
                for s in _segments(n)]


@app.get("/api/nights/{night_id}/epochs.csv")
def api_epochs_csv(night_id: int):
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["time", "stage", *EPOCH_FIELDS])
        for e in n.epochs:
            w.writerow([e.t.isoformat(), e.stage, *[getattr(e, f) for f in EPOCH_FIELDS]])
        name = f"sleep_{n.night_date.isoformat()}.csv"
    buf.seek(0)
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{name}"'})


@app.post("/api/nights/{night_id}/wake-log")
def api_wake_log_add(night_id: int, body: dict):
    """Body: {"start": "01:30", "end": "05:15"} (or ISO timestamps)."""
    _add_wake(night_id, str(body.get("start", "")), str(body.get("end", "")))
    with SessionLocal() as db:
        return _wake_log_check(db.get(Night, night_id))


@app.delete("/api/nights/{night_id}/wake-log/{i}")
def api_wake_log_delete(night_id: int, i: int):
    _remove_wake(night_id, i)
    with SessionLocal() as db:
        return _wake_log_check(db.get(Night, night_id))


@app.delete("/api/nights/{night_id}")
def api_delete(night_id: int):
    _delete(night_id)
    return {"deleted": night_id}


def _delete(night_id: int):
    import shutil
    with SessionLocal() as db:
        n = db.get(Night, night_id)
        if n is None:
            raise HTTPException(404)
        shutil.rmtree(pipeline.UPLOAD_ROOT / n.night_date.isoformat(), ignore_errors=True)
        db.delete(n)
        db.commit()


def _jsonsafe(o):
    from datetime import datetime
    if isinstance(o, dict):
        return {k: _jsonsafe(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_jsonsafe(v) for v in o]
    if isinstance(o, (datetime, date)):
        return o.isoformat()
    return o
