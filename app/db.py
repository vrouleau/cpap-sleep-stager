from __future__ import annotations

import os
from datetime import date, datetime

from sqlalchemy import (JSON, Boolean, Date, DateTime, Float, ForeignKey, Integer, String,
                        Text, create_engine, inspect, text)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, sessionmaker

DATA_DIR = os.environ.get("DATA_DIR", "/data")
DATABASE_URL = os.environ.get("DATABASE_URL", f"sqlite:///{DATA_DIR}/sleep.db")

engine = create_engine(
    DATABASE_URL,
    connect_args={"check_same_thread": False} if DATABASE_URL.startswith("sqlite") else {},
)
SessionLocal = sessionmaker(bind=engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


class Night(Base):
    __tablename__ = "nights"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    night_date: Mapped[date] = mapped_column(Date, index=True, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    start: Mapped[datetime | None] = mapped_column(DateTime)
    end: Mapped[datetime | None] = mapped_column(DateTime)
    engine: Mapped[str] = mapped_column(String(32), default="heuristic")
    has_resmed: Mapped[bool] = mapped_column(Boolean, default=False)
    has_o2ring: Mapped[bool] = mapped_column(Boolean, default=False)
    cpap_offset_s: Mapped[float] = mapped_column(Float, default=0.0)
    age: Mapped[int | None] = mapped_column(Integer)
    gender: Mapped[str | None] = mapped_column(String(8))
    notes: Mapped[str | None] = mapped_column(Text)
    files: Mapped[list] = mapped_column(JSON, default=list)
    summary: Mapped[dict] = mapped_column(JSON, default=dict)
    oximetry: Mapped[dict | None] = mapped_column(JSON)
    # periods you remember being awake: [{"start": iso, "end": iso}], your ground truth
    wake_log: Mapped[list | None] = mapped_column(JSON)

    epochs: Mapped[list["Epoch"]] = relationship(
        back_populates="night", cascade="all, delete-orphan", order_by="Epoch.idx")
    events: Mapped[list["Event"]] = relationship(
        back_populates="night", cascade="all, delete-orphan", order_by="Event.t")


class Epoch(Base):
    __tablename__ = "epochs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    night_id: Mapped[int] = mapped_column(ForeignKey("nights.id", ondelete="CASCADE"), index=True)
    idx: Mapped[int] = mapped_column(Integer)
    t: Mapped[datetime] = mapped_column(DateTime)
    stage: Mapped[str] = mapped_column(String(8))
    resp_rate: Mapped[float | None] = mapped_column(Float)
    breath_cv: Mapped[float | None] = mapped_column(Float)
    amp_cv: Mapped[float | None] = mapped_column(Float)
    flow_present: Mapped[float | None] = mapped_column(Float)
    resp_events: Mapped[float | None] = mapped_column(Float)
    hr: Mapped[float | None] = mapped_column(Float)
    hr_std: Mapped[float | None] = mapped_column(Float)
    spo2: Mapped[float | None] = mapped_column(Float)
    spo2_min: Mapped[float | None] = mapped_column(Float)
    motion: Mapped[float | None] = mapped_column(Float)
    wake_score: Mapped[float | None] = mapped_column(Float)
    rem_score: Mapped[float | None] = mapped_column(Float)
    deep: Mapped[float | None] = mapped_column(Float)  # 1 = deep NREM, NaN = unknown (no ring)
    arousal: Mapped[float | None] = mapped_column(Float)  # 1 = brief arousal, still asleep
    # ResMed PLD (machine data): therapy pressure cmH2O, leak L/min, flow limitation, snore
    pressure: Mapped[float | None] = mapped_column(Float)
    leak: Mapped[float | None] = mapped_column(Float)
    flow_lim: Mapped[float | None] = mapped_column(Float)
    snore: Mapped[float | None] = mapped_column(Float)
    # what the machine itself measured (PLD) - or, for Ti/Te, measured from the flow
    resp_rate_dev: Mapped[float | None] = mapped_column(Float)  # breaths/min
    tidal_vol: Mapped[float | None] = mapped_column(Float)  # mL
    minute_vent: Mapped[float | None] = mapped_column(Float)  # L/min
    ti: Mapped[float | None] = mapped_column(Float)  # inspiratory time, s
    te: Mapped[float | None] = mapped_column(Float)  # expiratory time, s
    # steady breathing: amplitude steadiness (lower = steadier) and the 1+ min flag
    steady_idx: Mapped[float | None] = mapped_column(Float)
    steady: Mapped[float | None] = mapped_column(Float)
    leak_excess: Mapped[float | None] = mapped_column(Float)  # L/min above the night's floor
    night: Mapped[Night] = relationship(back_populates="epochs")


class Event(Base):
    __tablename__ = "events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    night_id: Mapped[int] = mapped_column(ForeignKey("nights.id", ondelete="CASCADE"), index=True)
    t: Mapped[datetime] = mapped_column(DateTime)
    duration_s: Mapped[float] = mapped_column(Float)
    kind: Mapped[str] = mapped_column(String(32))
    source: Mapped[str] = mapped_column(String(16))
    night: Mapped[Night] = relationship(back_populates="events")


class MachineDay(Base):
    """The machine's own summary of one night, from STR.edf (mask on/off, AHI, leak...).

    Kept apart from the nights so STR.edf can be imported before, after, or without the
    flow files, and a night picks it up by date. Times are on the CPAP clock, unshifted.
    """
    __tablename__ = "machine_days"
    night_date: Mapped[date] = mapped_column(Date, primary_key=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)


EPOCH_FIELDS = ["resp_rate", "breath_cv", "amp_cv", "flow_present", "resp_events", "hr",
                "hr_std", "spo2", "spo2_min", "motion", "wake_score", "rem_score", "deep",
                "arousal", "pressure", "leak", "flow_lim", "snore", "resp_rate_dev", "tidal_vol",
                "minute_vent", "ti", "te", "steady_idx", "steady", "leak_excess"]


def init_db() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    Base.metadata.create_all(engine)
    # lightweight migrations for columns added after a database was created
    cols = {c["name"] for c in inspect(engine).get_columns("nights")}
    with engine.begin() as conn:
        if "wake_log" not in cols:
            conn.execute(text("ALTER TABLE nights ADD COLUMN wake_log JSON"))
        ecols = {c["name"] for c in inspect(engine).get_columns("epochs")}
        for col in ("deep", "arousal", "pressure", "leak", "flow_lim", "snore", "resp_rate_dev",
                    "tidal_vol", "minute_vent", "ti", "te", "steady_idx", "steady", "leak_excess"):
            if col not in ecols:
                conn.execute(text(f"ALTER TABLE epochs ADD COLUMN {col} FLOAT"))
