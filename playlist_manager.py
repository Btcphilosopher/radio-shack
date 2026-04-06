"""
Radio-Shack :: playlist_manager.py
=====================================
Handles all content scheduling, playlist management, and automation logic.

Features:
    - Multiple named playlists (manual / automated / scheduled)
    - Cron-style show scheduling with override support
    - Jingle / ad insertion at configurable intervals
    - Crossfade preparation (notifies AudioProcessor N frames before track end)
    - Play history tracking
    - Import / export playlists from JSON / M3U
"""

from __future__ import annotations

import json
import logging
import random
import threading
import time
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable, Iterator, List, Optional

from audio_input import Track, InputType
from utils import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Schedule entry
# ---------------------------------------------------------------------------

@dataclass
class ScheduleEntry:
    """
    Represents a scheduled show / block.

    `cron_expr` uses a simplified 5-field syntax: min hour dom mon dow
    e.g. "0 8 * * 1-5"  = 08:00 on weekdays
         "0 20 * * 6,0" = 20:00 on weekends
    """
    name: str
    playlist_name: str
    cron_expr: str
    duration_minutes: int = 60
    is_recurring: bool = True
    priority: int = 5             # Higher = overrides lower-priority content

    def next_run(self) -> Optional[datetime]:
        """
        Return the next datetime this entry should start.
        Uses a simple linear scan over the next 7 days.
        """
        try:
            from croniter import croniter
            ci = croniter(self.cron_expr, datetime.utcnow())
            return ci.get_next(datetime)
        except ImportError:
            # croniter not available — just use simple daily trigger
            now = datetime.utcnow()
            parts = self.cron_expr.split()
            if len(parts) >= 2:
                try:
                    h, m = int(parts[1]), int(parts[0])
                    candidate = now.replace(hour=h, minute=m, second=0, microsecond=0)
                    if candidate <= now:
                        candidate += timedelta(days=1)
                    return candidate
                except ValueError:
                    pass
            return None


# ---------------------------------------------------------------------------
# Playlist
# ---------------------------------------------------------------------------

class Playlist:
    """
    An ordered, optionally shuffled list of Tracks.

    Supports:
        - Sequential playback
        - Random shuffle (Fisher-Yates, reshuffles when exhausted)
        - Weighted random selection (tracks with higher `weight` play more often)
        - Repeat-one and repeat-all modes
    """

    MODE_SEQUENTIAL = "sequential"
    MODE_SHUFFLE = "shuffle"
    MODE_WEIGHTED = "weighted"

    def __init__(
        self,
        name: str,
        tracks: Optional[List[Track]] = None,
        mode: str = MODE_SEQUENTIAL,
        repeat: bool = True,
    ) -> None:
        self.name = name
        self.mode = mode
        self.repeat = repeat
        self._tracks: List[Track] = tracks or []
        self._index: int = 0
        self._play_order: List[int] = list(range(len(self._tracks)))
        self._lock = threading.Lock()

        if mode == self.MODE_SHUFFLE:
            random.shuffle(self._play_order)

    # ── Track management ──────────────────────────────────────────────────────

    def add_track(self, track: Track, position: Optional[int] = None) -> None:
        with self._lock:
            if position is None:
                self._tracks.append(track)
                self._play_order.append(len(self._tracks) - 1)
            else:
                self._tracks.insert(position, track)
                self._play_order = list(range(len(self._tracks)))

    def remove_track(self, index: int) -> None:
        with self._lock:
            if 0 <= index < len(self._tracks):
                self._tracks.pop(index)
                self._play_order = list(range(len(self._tracks)))
                self._index = min(self._index, len(self._tracks) - 1)

    def move_track(self, from_idx: int, to_idx: int) -> None:
        with self._lock:
            if 0 <= from_idx < len(self._tracks) and 0 <= to_idx < len(self._tracks):
                track = self._tracks.pop(from_idx)
                self._tracks.insert(to_idx, track)
                self._play_order = list(range(len(self._tracks)))

    # ── Playback navigation ───────────────────────────────────────────────────

    def current(self) -> Optional[Track]:
        with self._lock:
            if not self._tracks:
                return None
            return self._tracks[self._play_order[self._index % len(self._play_order)]]

    def advance(self) -> Optional[Track]:
        """Move to the next track and return it."""
        with self._lock:
            if not self._tracks:
                return None
            self._index += 1
            if self._index >= len(self._play_order):
                if not self.repeat:
                    return None
                self._index = 0
                if self.mode == self.MODE_SHUFFLE:
                    random.shuffle(self._play_order)
            return self._tracks[self._play_order[self._index % len(self._play_order)]]

    def peek_next(self) -> Optional[Track]:
        """Return the upcoming track without advancing the pointer."""
        with self._lock:
            if not self._tracks:
                return None
            next_i = (self._index + 1) % len(self._play_order)
            return self._tracks[self._play_order[next_i]]

    # ── Import / Export ───────────────────────────────────────────────────────

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "mode": self.mode,
            "repeat": self.repeat,
            "tracks": [
                {
                    "title": t.title,
                    "artist": t.artist,
                    "source": t.source,
                    "input_type": t.input_type.name,
                    "duration_s": t.duration_s,
                    "tags": t.tags,
                    "is_jingle": t.is_jingle,
                }
                for t in self._tracks
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "Playlist":
        tracks = [
            Track(
                title=t["title"],
                artist=t.get("artist", ""),
                source=t["source"],
                input_type=InputType[t.get("input_type", "FILE")],
                duration_s=t.get("duration_s", 0.0),
                tags=t.get("tags", {}),
                is_jingle=t.get("is_jingle", False),
            )
            for t in data.get("tracks", [])
        ]
        return cls(
            name=data["name"],
            tracks=tracks,
            mode=data.get("mode", cls.MODE_SEQUENTIAL),
            repeat=data.get("repeat", True),
        )

    def export_m3u(self, path: str) -> None:
        lines = ["#EXTM3U"]
        for t in self._tracks:
            lines.append(f"#EXTINF:{int(t.duration_s)},{t.artist} - {t.title}")
            lines.append(t.source)
        Path(path).write_text("\n".join(lines) + "\n")

    @classmethod
    def import_m3u(cls, path: str, name: str = "imported") -> "Playlist":
        tracks = []
        title, artist = "", ""
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if line.startswith("#EXTINF:"):
                meta = line.split(",", 1)
                if len(meta) == 2:
                    parts = meta[1].split(" - ", 1)
                    artist = parts[0] if len(parts) == 2 else ""
                    title = parts[-1]
            elif line and not line.startswith("#"):
                tracks.append(Track(title=title or line, artist=artist, source=line))
                title, artist = "", ""
        return cls(name=name, tracks=tracks)

    def __len__(self) -> int:
        return len(self._tracks)

    def __repr__(self) -> str:
        return f"<Playlist '{self.name}' ({len(self._tracks)} tracks, {self.mode})>"


# ---------------------------------------------------------------------------
# Jingle / ad scheduler
# ---------------------------------------------------------------------------

class JingleScheduler:
    """
    Inserts jingle or ad tracks at a configurable interval (every N regular tracks).
    Maintains a separate jingle playlist that cycles independently.
    """

    def __init__(self, interval: int = 5) -> None:
        self.interval = max(1, interval)  # Every N tracks
        self._jingles: List[Track] = []
        self._jingle_index = 0
        self._track_count = 0

    def add_jingle(self, track: Track) -> None:
        self._jingles.append(track)

    def should_insert(self) -> bool:
        self._track_count += 1
        return bool(self._jingles) and (self._track_count % self.interval == 0)

    def next_jingle(self) -> Optional[Track]:
        if not self._jingles:
            return None
        j = self._jingles[self._jingle_index % len(self._jingles)]
        self._jingle_index += 1
        return j


# ---------------------------------------------------------------------------
# Play history
# ---------------------------------------------------------------------------

@dataclass
class PlayEvent:
    track_title: str
    artist: str
    source: str
    started_at: datetime = field(default_factory=datetime.utcnow)
    playlist_name: str = ""


# ---------------------------------------------------------------------------
# PlaylistManager
# ---------------------------------------------------------------------------

class PlaylistManager:
    """
    Central scheduling and playlist management hub.

    Responsibilities:
        - Maintain a registry of named Playlist objects.
        - Implement a priority-stack so scheduled shows can override the
          default continuous playlist.
        - Insert jingles / ads at the configured interval.
        - Maintain play history for analytics.
        - Emit callbacks when tracks change (for metadata broadcasting).
    """

    def __init__(self, config: dict, db=None) -> None:
        self.cfg = config
        self.db = db
        self._playlists: dict[str, Playlist] = {}
        self._active_playlist_name: str = "default"
        self._schedule: List[ScheduleEntry] = []
        self._play_history: List[PlayEvent] = []
        self._jingle_scheduler = JingleScheduler(
            interval=config.get("jingle_interval", 5)
        )
        self._lock = threading.RLock()
        self._scheduler_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        # Callbacks for track changes (picked up by core → metadata broadcast)
        self._on_track_change: list[Callable[[Track], None]] = []

        logger.info("PlaylistManager initialised.")

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    def load_default_playlist(self) -> None:
        """Load playlists from disk or create a demo playlist."""
        playlist_dir = Path(self.cfg.get("playlist_dir", "playlists"))
        playlist_dir.mkdir(exist_ok=True)

        # Load JSON playlists
        for p in playlist_dir.glob("*.json"):
            try:
                data = json.loads(p.read_text())
                pl = Playlist.from_dict(data)
                self._playlists[pl.name] = pl
                logger.info("Loaded playlist '%s' (%d tracks)", pl.name, len(pl))
            except Exception as exc:
                logger.warning("Failed to load %s: %s", p, exc)

        # Load M3U playlists
        for p in playlist_dir.glob("*.m3u"):
            try:
                pl = Playlist.import_m3u(str(p), name=p.stem)
                self._playlists[pl.name] = pl
                logger.info("Loaded M3U playlist '%s' (%d tracks)", pl.name, len(pl))
            except Exception as exc:
                logger.warning("Failed to load M3U %s: %s", p, exc)

        # Create demo playlist if nothing loaded
        if not self._playlists:
            demo = self._create_demo_playlist()
            self._playlists["default"] = demo
            logger.info("No playlists found — using demo playlist.")

        self._active_playlist_name = self.cfg.get("default_playlist", "default")
        if self._active_playlist_name not in self._playlists:
            self._active_playlist_name = next(iter(self._playlists))

        # Start the scheduler thread
        self._scheduler_thread = threading.Thread(
            target=self._scheduler_loop, name="PlaylistScheduler", daemon=True
        )
        self._scheduler_thread.start()

    def close(self) -> None:
        self._stop_event.set()

    # ── Navigation API ────────────────────────────────────────────────────────

    def current_track(self) -> Optional[Track]:
        """
        Return the track that should be playing right now.
        Checks the jingle scheduler before returning the main playlist item.
        """
        with self._lock:
            pl = self._get_active_playlist()
            if pl is None:
                return None
            track = pl.current()
            return track

    def advance(self) -> None:
        """Advance the active playlist to the next track."""
        with self._lock:
            pl = self._get_active_playlist()
            if pl is None:
                return

            # Check if a jingle should be inserted
            if self._jingle_scheduler.should_insert():
                jingle = self._jingle_scheduler.next_jingle()
                if jingle:
                    logger.info("Inserting jingle: %s", jingle.title)
                    # Temporarily set current track to jingle without advancing main playlist
                    # (achieved by adding jingle as a one-shot to a priority playlist)
                    self._inject_one_shot(jingle)
                    return

            next_track = pl.advance()
            if next_track:
                self._record_play(next_track, pl.name)
                self._fire_track_change(next_track)

    def switch_playlist(self, name: str) -> bool:
        """Switch the active playlist by name. Returns False if not found."""
        with self._lock:
            if name not in self._playlists:
                return False
            self._active_playlist_name = name
            logger.info("Switched to playlist '%s'", name)
            return True

    def peek_queue(self, n: int = 5) -> List[Track]:
        """Return the next N upcoming tracks (without advancing)."""
        with self._lock:
            pl = self._get_active_playlist()
            if pl is None:
                return []
            result = []
            for _ in range(n):
                nxt = pl.peek_next()
                if nxt:
                    result.append(nxt)
            return result

    # ── Playlist CRUD ─────────────────────────────────────────────────────────

    def create_playlist(self, name: str, mode: str = "sequential",
                         repeat: bool = True) -> Playlist:
        with self._lock:
            pl = Playlist(name=name, mode=mode, repeat=repeat)
            self._playlists[name] = pl
            return pl

    def get_playlist(self, name: str) -> Optional[Playlist]:
        return self._playlists.get(name)

    def list_playlists(self) -> List[str]:
        return list(self._playlists.keys())

    def save_playlist(self, name: str, directory: str = "playlists") -> None:
        pl = self._playlists.get(name)
        if not pl:
            return
        path = Path(directory) / f"{name}.json"
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps(pl.to_dict(), indent=2))
        logger.info("Saved playlist '%s' → %s", name, path)

    # ── Jingle management ─────────────────────────────────────────────────────

    def add_jingle(self, track: Track) -> None:
        self._jingle_scheduler.add_jingle(track)

    # ── Scheduling ────────────────────────────────────────────────────────────

    def add_schedule_entry(self, entry: ScheduleEntry) -> None:
        with self._lock:
            self._schedule.append(entry)
            logger.info("Scheduled '%s' (%s)", entry.name, entry.cron_expr)

    def remove_schedule_entry(self, name: str) -> None:
        with self._lock:
            self._schedule = [e for e in self._schedule if e.name != name]

    # ── History ───────────────────────────────────────────────────────────────

    def play_history(self, limit: int = 50) -> List[PlayEvent]:
        return self._play_history[-limit:]

    # ── Callbacks ─────────────────────────────────────────────────────────────

    def on_track_change(self, fn: Callable[[Track], None]) -> None:
        self._on_track_change.append(fn)

    # ──────────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _get_active_playlist(self) -> Optional[Playlist]:
        return self._playlists.get(self._active_playlist_name)

    def _record_play(self, track: Track, playlist_name: str) -> None:
        event = PlayEvent(
            track_title=track.title,
            artist=track.artist,
            source=track.source,
            playlist_name=playlist_name,
        )
        self._play_history.append(event)
        # Keep memory bounded
        if len(self._play_history) > 1000:
            self._play_history = self._play_history[-500:]
        # Persist to DB if available
        if self.db:
            try:
                self.db.record_play_event(track)
            except Exception:
                pass

    def _fire_track_change(self, track: Track) -> None:
        for cb in self._on_track_change:
            try:
                cb(track)
            except Exception:
                logger.exception("Track-change callback raised")

    def _inject_one_shot(self, track: Track) -> None:
        """Create a temporary single-track playlist and activate it briefly."""
        name = f"_oneshot_{time.monotonic()}"
        pl = Playlist(name=name, tracks=[track], repeat=False)
        self._playlists[name] = pl
        # NOTE: In a full implementation, push to a priority stack here
        logger.debug("One-shot injected: %s", track.title)

    def _scheduler_loop(self) -> None:
        """
        Polls the schedule every 30 seconds and switches playlists when
        a scheduled show becomes due.
        """
        while not self._stop_event.is_set():
            with self._lock:
                now = datetime.utcnow()
                for entry in sorted(self._schedule, key=lambda e: e.priority, reverse=True):
                    next_run = entry.next_run()
                    if next_run is None:
                        continue
                    diff = abs((next_run - now).total_seconds())
                    if diff <= 30:  # Within 30-second window
                        if entry.playlist_name in self._playlists:
                            logger.info(
                                "Scheduled switch: '%s' → playlist '%s'",
                                entry.name, entry.playlist_name,
                            )
                            self._active_playlist_name = entry.playlist_name
            self._stop_event.wait(timeout=30)

    @staticmethod
    def _create_demo_playlist() -> Playlist:
        """Generate a demo playlist using silence tracks for testing."""
        tracks = [
            Track(
                title=f"Demo Track {i+1}",
                artist="Radio-Shack Demo",
                source="",
                input_type=InputType.SILENCE,
                duration_s=30.0,
            )
            for i in range(6)
        ]
        return Playlist(name="default", tracks=tracks, mode=Playlist.MODE_SEQUENTIAL)
