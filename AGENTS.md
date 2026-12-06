# cpap-sleep-stager — AI Context

## What this is
Self-hosted FastAPI web app that turns a **ResMed CPAP SD card** (`DATALOG/`, `STR.edf`) and/or a **Wellue O2Ring** (`.vld` / `.csv`) into a night-by-night sleep picture: an **Awake / NREM / REM** timeline with estimated deep sleep and arousals, CPAP and oxygen trends, and a printable/PDF report. Nights and original uploaded files are stored so nights can be re-analysed after algorithm or clock-offset changes.

## Repository layout
- `app/main.py` — FastAPI routes, HTML views, JSON/CSV exports, upload & re-analysis endpoints
- `app/pipeline.py` — End-to-end night analysis pipeline (ingest → sync → feature extraction → staging → DB)
- `app/db.py` — SQLAlchemy models, SQLite/Postgres engine setup, schema migrations at startup
- `app/flow.py` — `BRP.edf` flow signal reader for the timeline Flow panel
- `app/ingest/` — Input parsers:
  - `resmed.py` — ResMed SD card (`BRP.edf`, `EVE.edf`, `PLD.edf`, `STR.edf`)
  - `o2ring.py` — Wellue O2Ring data
- `app/staging/` — Sleep staging & event detection on 30-second epochs:
  - `sync.py` — CPAP ↔ O2Ring clock alignment
  - `features.py` — Breathing, pulse, SpO₂, and movement feature extraction
  - `engine.py` — Heuristic sleep staging engine
  - `sleepecg_engine.py` — Optional `sleepecg` ML engine (enabled via `SLEEPECG=true`)
  - `arousal.py`, `awakenings.py` — Brief arousal and awakening detection
- `app/templates/` & `app/static/` — Jinja2 HTML templates, vanilla JS (`charts.js`, `trends.js`, `upload.js`), CSS
- `tests/` — `pytest` test suite
- `scripts/` — `make_demo_data.py` (synthetic demo data), `release.sh`

## How to run & test
- **Tests**: `pytest`
- **Dev server**: `uvicorn app.main:app --reload` (port 8000)
- **Docker**: `docker compose up -d --build`
- **Key env vars**:
  - `TZ` — Time zone (e.g. `America/Toronto`)
  - `SLEEPECG` — `"true"` to enable the optional `sleepecg` ML engine; `"false"` for heuristic only
  - `DATABASE_URL` — Optional Postgres URL; defaults to SQLite in `./data/sleep.db`
