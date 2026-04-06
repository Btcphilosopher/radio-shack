"""
Radio-Shack :: db.py
=====================
Persistence layer using SQLAlchemy (Core or ORM).

Tables:
    tracks          — Audio file / stream metadata catalogue
    playlists       — Named playlist definitions
    playlist_tracks — Many-to-many playlist membership
    play_events     — Playback history (what played, when, how long)
    listener_sessions — Per-listener connection records
    stream_metrics  — Hourly snapshots of stream health
    revenue_events  — Payment records from micropayments module

Also provides:
    - Import / export of playlists as JSON
    - Analytics queries (top tracks, peak listener hours, revenue totals)
    - Automatic schema migration via alembic (optional)
"""

from __future__ import annotations

import json
import logging
import os
import threading
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Any

from utils import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# SQLAlchemy setup
# ---------------------------------------------------------------------------

try:
    import sqlalchemy as sa
    from sqlalchemy.orm import declarative_base, Session, relationship
    _SA_AVAILABLE = True
except ImportError:
    _SA_AVAILABLE = False
    logger.warning("SQLAlchemy not found — using JSON flat-file persistence fallback.")


if _SA_AVAILABLE:
    Base = declarative_base()

    class TrackRecord(Base):
        __tablename__ = "tracks"
        id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
        title = sa.Column(sa.String(512), nullable=False, index=True)
        artist = sa.Column(sa.String(256), default="")
        source = sa.Column(sa.String(1024), unique=True)
        input_type = sa.Column(sa.String(32), default="FILE")
        duration_s = sa.Column(sa.Float, default=0.0)
        tags_json = sa.Column(sa.Text, default="{}")
        is_jingle = sa.Column(sa.Boolean, default=False)
        added_at = sa.Column(sa.DateTime, default=datetime.utcnow)

    class PlaylistRecord(Base):
        __tablename__ = "playlists"
        id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
        name = sa.Column(sa.String(256), unique=True, nullable=False)
        mode = sa.Column(sa.String(32), default="sequential")
        repeat = sa.Column(sa.Boolean, default=True)
        created_at = sa.Column(sa.DateTime, default=datetime.utcnow)

    class PlayEvent(Base):
        __tablename__ = "play_events"
        id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
        track_title = sa.Column(sa.String(512))
        artist = sa.Column(sa.String(256), default="")
        source = sa.Column(sa.String(1024))
        playlist_name = sa.Column(sa.String(256), default="")
        started_at = sa.Column(sa.DateTime, default=datetime.utcnow, index=True)
        duration_s = sa.Column(sa.Float, default=0.0)

    class ListenerSession(Base):
        __tablename__ = "listener_sessions"
        id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
        listener_id = sa.Column(sa.String(128), index=True)
        ip_address = sa.Column(sa.String(64))
        mount_point = sa.Column(sa.String(128))
        connected_at = sa.Column(sa.DateTime, default=datetime.utcnow)
        disconnected_at = sa.Column(sa.DateTime, nullable=True)
        bytes_sent = sa.Column(sa.BigInteger, default=0)
        user_agent = sa.Column(sa.String(512), default="")
        country = sa.Column(sa.String(64), default="")

    class StreamMetric(Base):
        __tablename__ = "stream_metrics"
        id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
        timestamp = sa.Column(sa.DateTime, default=datetime.utcnow, index=True)
        listener_count = sa.Column(sa.Integer, default=0)
        bandwidth_kbps = sa.Column(sa.Float, default=0.0)
        cpu_percent = sa.Column(sa.Float, default=0.0)
        active_streams = sa.Column(sa.Integer, default=0)

    class RevenueRecord(Base):
        __tablename__ = "revenue_events"
        id = sa.Column(sa.Integer, primary_key=True, autoincrement=True)
        event_id = sa.Column(sa.String(64), unique=True)
        event_type = sa.Column(sa.String(32))
        amount_sats = sa.Column(sa.Integer)
        listener_id = sa.Column(sa.String(128), index=True)
        show_id = sa.Column(sa.String(128), default="")
        invoice_id = sa.Column(sa.String(128), default="")
        timestamp = sa.Column(sa.DateTime, default=datetime.utcnow, index=True)


# ---------------------------------------------------------------------------
# JSON fallback store (used when SQLAlchemy is absent)
# ---------------------------------------------------------------------------

class _JSONStore:
    """Minimal JSON flat-file store that mimics the Database public API."""

    def __init__(self, path: str) -> None:
        self._path = Path(path)
        self._data: dict = {"play_events": [], "metrics": [], "revenue": []}
        if self._path.exists():
            try:
                self._data = json.loads(self._path.read_text())
            except Exception:
                pass
        self._lock = threading.Lock()

    def save(self) -> None:
        self._path.write_text(json.dumps(self._data, default=str, indent=2))

    def append(self, table: str, record: dict) -> None:
        with self._lock:
            self._data.setdefault(table, []).append(record)
            if len(self._data[table]) > 10_000:
                self._data[table] = self._data[table][-5_000:]
            self.save()

    def query(self, table: str) -> List[dict]:
        with self._lock:
            return list(self._data.get(table, []))


# ---------------------------------------------------------------------------
# Database
# ---------------------------------------------------------------------------

class Database:
    """
    Persistence facade that adapts to SQLAlchemy or JSON fallback.

    Public methods are identical regardless of backend, so the rest of
    the codebase never needs to know which engine is running.
    """

    def __init__(self, config: dict) -> None:
        self.cfg = config
        self._engine = None
        self._session_factory = None
        self._json_store: Optional[_JSONStore] = None
        self._lock = threading.RLock()

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def initialise(self) -> None:
        db_url = self.cfg.get(
            "url", f"sqlite:///radio_shack.db"
        )
        if _SA_AVAILABLE:
            try:
                self._engine = sa.create_engine(
                    db_url,
                    connect_args={"check_same_thread": False} if "sqlite" in db_url else {},
                    pool_pre_ping=True,
                )
                Base.metadata.create_all(self._engine)
                from sqlalchemy.orm import sessionmaker
                self._session_factory = sessionmaker(bind=self._engine)
                logger.info("Database initialised: %s", db_url)
                return
            except Exception as exc:
                logger.error("SQLAlchemy init failed: %s — falling back to JSON", exc)

        # JSON fallback
        self._json_store = _JSONStore(self.cfg.get("json_fallback_path", "radio_shack_data.json"))
        logger.info("Database: JSON flat-file mode.")

    def close(self) -> None:
        if self._engine:
            self._engine.dispose()
        logger.info("Database closed.")

    # ── Write helpers ─────────────────────────────────────────────────────────

    def record_play_event(self, track) -> None:
        """Persist a play event from the broadcast loop."""
        record = {
            "track_title": track.title,
            "artist": getattr(track, "artist", ""),
            "source": track.source,
            "started_at": datetime.utcnow(),
        }

        if self._session_factory:
            with self._make_session() as session:
                session.add(PlayEvent(**record))
                session.commit()
        elif self._json_store:
            self._json_store.append("play_events", record)

    def record_listener_session(
        self,
        listener_id: str,
        ip_address: str,
        mount_point: str,
        user_agent: str = "",
    ) -> None:
        """Open a listener session record when a new connection arrives."""
        record = {
            "listener_id": listener_id,
            "ip_address": ip_address,
            "mount_point": mount_point,
            "connected_at": datetime.utcnow().isoformat(),
            "user_agent": user_agent,
        }
        if self._session_factory:
            with self._make_session() as session:
                session.add(ListenerSession(**record))
                session.commit()
        elif self._json_store:
            self._json_store.append("listener_sessions", record)

    def record_stream_metric(self, stats) -> None:
        """Snapshot stream health metrics (called periodically by broadcast loop)."""
        record = {
            "timestamp": datetime.utcnow().isoformat(),
            "listener_count": getattr(stats, "listener_count", 0),
            "bandwidth_kbps": getattr(stats, "bandwidth_kbps", 0.0),
            "cpu_percent": getattr(stats, "cpu_percent", 0.0),
            "active_streams": getattr(stats, "active_streams", 0),
        }
        if self._session_factory:
            with self._make_session() as session:
                session.add(StreamMetric(**record))
                session.commit()
        elif self._json_store:
            self._json_store.append("stream_metrics", record)

    def record_revenue_event(self, event) -> None:
        """Persist a payment / revenue event."""
        record = {
            "event_id": event.event_id,
            "event_type": event.event_type,
            "amount_sats": event.amount_sats,
            "listener_id": event.listener_id,
            "show_id": event.show_id,
            "invoice_id": event.invoice_id,
            "timestamp": event.timestamp.isoformat(),
        }
        if self._session_factory:
            with self._make_session() as session:
                session.add(RevenueRecord(**record))
                session.commit()
        elif self._json_store:
            self._json_store.append("revenue_events", record)

    # ── Read / Analytics ──────────────────────────────────────────────────────

    def top_tracks(self, limit: int = 20) -> List[dict]:
        """Return the most-played tracks."""
        if self._session_factory:
            with self._make_session() as session:
                rows = (
                    session.query(
                        PlayEvent.track_title,
                        PlayEvent.artist,
                        sa.func.count(PlayEvent.id).label("play_count"),
                    )
                    .group_by(PlayEvent.track_title, PlayEvent.artist)
                    .order_by(sa.desc("play_count"))
                    .limit(limit)
                    .all()
                )
                return [{"title": r[0], "artist": r[1], "play_count": r[2]} for r in rows]

        if self._json_store:
            from collections import Counter
            events = self._json_store.query("play_events")
            counts = Counter(e["track_title"] for e in events)
            return [{"title": t, "play_count": c} for t, c in counts.most_common(limit)]

        return []

    def listener_stats(self, hours: int = 24) -> dict:
        """Return listener count time series for the last `hours`."""
        cutoff = datetime.utcnow() - timedelta(hours=hours)
        if self._session_factory:
            with self._make_session() as session:
                metrics = (
                    session.query(StreamMetric)
                    .filter(StreamMetric.timestamp >= cutoff)
                    .order_by(StreamMetric.timestamp)
                    .all()
                )
                return {
                    "timestamps": [m.timestamp.isoformat() for m in metrics],
                    "listener_counts": [m.listener_count for m in metrics],
                    "bandwidths_kbps": [m.bandwidth_kbps for m in metrics],
                }

        if self._json_store:
            metrics = [
                m for m in self._json_store.query("stream_metrics")
                if m["timestamp"] >= cutoff.isoformat()
            ]
            return {
                "timestamps": [m["timestamp"] for m in metrics],
                "listener_counts": [m.get("listener_count", 0) for m in metrics],
            }

        return {}

    def revenue_total(self) -> int:
        """Return total revenue in satoshis."""
        if self._session_factory:
            with self._make_session() as session:
                result = session.query(sa.func.sum(RevenueRecord.amount_sats)).scalar()
                return result or 0
        if self._json_store:
            return sum(e.get("amount_sats", 0) for e in self._json_store.query("revenue_events"))
        return 0

    def export_play_history(self, path: str) -> None:
        """Export full play history to a JSON file."""
        if self._session_factory:
            with self._make_session() as session:
                events = session.query(PlayEvent).order_by(PlayEvent.started_at).all()
                data = [
                    {
                        "title": e.track_title,
                        "artist": e.artist,
                        "source": e.source,
                        "started_at": e.started_at.isoformat(),
                        "playlist": e.playlist_name,
                    }
                    for e in events
                ]
        elif self._json_store:
            data = self._json_store.query("play_events")
        else:
            data = []

        Path(path).write_text(json.dumps(data, indent=2, default=str))
        logger.info("Play history exported to %s (%d events)", path, len(data))

    # ──────────────────────────────────────────────────────────────────────────
    # Internal
    # ──────────────────────────────────────────────────────────────────────────

    def _make_session(self):
        """Context manager that yields an ORM session."""
        import contextlib

        @contextlib.contextmanager
        def _ctx():
            session: Session = self._session_factory()
            try:
                yield session
            except Exception:
                session.rollback()
                raise
            finally:
                session.close()

        return _ctx()
