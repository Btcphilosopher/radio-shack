"""
Radio-Shack :: core.py
======================
Central orchestration layer. Owns the application lifecycle, wires together every
sub-system, and exposes a clean API that both the GUI and CLI entry-points consume.

Architecture:
    RadioShackCore  ──►  AudioInput
                    ──►  AudioProcessor
                    ──►  StreamingServer
                    ──►  PlaylistManager
                    ──►  AIAutomation
                    ──►  Micropayments
                    ──►  Database
"""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from pathlib import Path
from typing import Callable, Optional

from utils import get_logger, load_config
from db import Database
from audio_input import AudioInput, InputType
from audio_processing import AudioProcessor
from streaming import StreamingServer
from playlist_manager import PlaylistManager
from ai_automation import AIAutomation
from micropayments import MicropaymentEngine

logger = get_logger(__name__)


class SystemState(Enum):
    """Overall platform lifecycle states."""
    IDLE = auto()
    INITIALISING = auto()
    RUNNING = auto()
    PAUSED = auto()
    STOPPING = auto()
    ERROR = auto()


@dataclass
class BroadcastStats:
    """Live snapshot of broadcast health — polled by the dashboard."""
    state: SystemState = SystemState.IDLE
    active_streams: int = 0
    listener_count: int = 0
    current_track: str = ""
    elapsed_seconds: float = 0.0
    cpu_percent: float = 0.0
    bandwidth_kbps: float = 0.0
    uptime_seconds: float = 0.0
    timestamp: datetime = field(default_factory=datetime.utcnow)


class RadioShackCore:
    """
    Top-level orchestrator for the Radio-Shack platform.

    Responsibilities:
        - Bootstrap and teardown all sub-systems in the correct order.
        - Provide an event-bus via callbacks so the GUI can react to state changes.
        - Run a continuous broadcast loop in a dedicated background thread.
        - Expose simple start / stop / skip / pause controls.
    """

    # ──────────────────────────────────────────────────────────────────────────
    # Construction
    # ──────────────────────────────────────────────────────────────────────────

    def __init__(self, config_path: str = "config/settings.yaml") -> None:
        self.cfg = load_config(config_path)
        self.state = SystemState.IDLE
        self._start_time: Optional[float] = None
        self._broadcast_thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()
        self._lock = threading.RLock()

        # Registered callback hooks so external components (GUI, REST) can react
        self._on_state_change: list[Callable[[SystemState], None]] = []
        self._on_track_change: list[Callable[[str], None]] = []
        self._on_stats_update: list[Callable[[BroadcastStats], None]] = []

        # Sub-system instances (initialised lazily in .start())
        self.db: Optional[Database] = None
        self.audio_input: Optional[AudioInput] = None
        self.audio_processor: Optional[AudioProcessor] = None
        self.streaming_server: Optional[StreamingServer] = None
        self.playlist_manager: Optional[PlaylistManager] = None
        self.ai_automation: Optional[AIAutomation] = None
        self.micropayments: Optional[MicropaymentEngine] = None

        logger.info("RadioShackCore created — config loaded from %s", config_path)

    # ──────────────────────────────────────────────────────────────────────────
    # Public lifecycle API
    # ──────────────────────────────────────────────────────────────────────────

    def start(self) -> bool:
        """
        Initialise every sub-system and begin broadcasting.
        Returns True on success, False if something failed during boot.
        """
        with self._lock:
            if self.state not in (SystemState.IDLE, SystemState.ERROR):
                logger.warning("start() called while in state %s — ignored", self.state)
                return False

            self._set_state(SystemState.INITIALISING)

            try:
                self._boot_subsystems()
            except Exception as exc:
                logger.exception("Boot failed: %s", exc)
                self._set_state(SystemState.ERROR)
                return False

            self._stop_event.clear()
            self._start_time = time.monotonic()
            self._broadcast_thread = threading.Thread(
                target=self._broadcast_loop,
                name="BroadcastLoop",
                daemon=True,
            )
            self._broadcast_thread.start()

            self._set_state(SystemState.RUNNING)
            logger.info("Radio-Shack is ON AIR 🎙️")
            return True

    def stop(self) -> None:
        """Gracefully shut down the broadcast and all sub-systems."""
        with self._lock:
            if self.state == SystemState.IDLE:
                return
            self._set_state(SystemState.STOPPING)

        self._stop_event.set()
        if self._broadcast_thread and self._broadcast_thread.is_alive():
            self._broadcast_thread.join(timeout=10)

        self._teardown_subsystems()
        self._set_state(SystemState.IDLE)
        logger.info("Radio-Shack shut down cleanly.")

    def pause(self) -> None:
        """Pause the current broadcast without full teardown."""
        with self._lock:
            if self.state == SystemState.RUNNING:
                self._set_state(SystemState.PAUSED)
                if self.streaming_server:
                    self.streaming_server.pause()
                logger.info("Broadcast paused.")

    def resume(self) -> None:
        """Resume a paused broadcast."""
        with self._lock:
            if self.state == SystemState.PAUSED:
                self._set_state(SystemState.RUNNING)
                if self.streaming_server:
                    self.streaming_server.resume()
                logger.info("Broadcast resumed.")

    def skip_track(self) -> None:
        """Skip to the next item in the active playlist."""
        if self.playlist_manager:
            self.playlist_manager.advance()
            logger.info("Track skipped by operator.")

    def get_stats(self) -> BroadcastStats:
        """Return a live snapshot of broadcast health for the dashboard."""
        stats = BroadcastStats(state=self.state)

        if self._start_time:
            stats.uptime_seconds = time.monotonic() - self._start_time

        if self.streaming_server:
            stats.active_streams = self.streaming_server.active_stream_count()
            stats.listener_count = self.streaming_server.total_listener_count()
            stats.bandwidth_kbps = self.streaming_server.current_bandwidth_kbps()

        if self.playlist_manager:
            current = self.playlist_manager.current_track()
            stats.current_track = current.title if current else "—"

        try:
            import psutil
            stats.cpu_percent = psutil.cpu_percent(interval=None)
        except ImportError:
            pass

        stats.timestamp = datetime.utcnow()
        return stats

    # ──────────────────────────────────────────────────────────────────────────
    # Callback registration
    # ──────────────────────────────────────────────────────────────────────────

    def on_state_change(self, fn: Callable[[SystemState], None]) -> None:
        self._on_state_change.append(fn)

    def on_track_change(self, fn: Callable[[str], None]) -> None:
        self._on_track_change.append(fn)

    def on_stats_update(self, fn: Callable[[BroadcastStats], None]) -> None:
        self._on_stats_update.append(fn)

    # ──────────────────────────────────────────────────────────────────────────
    # Internal helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _set_state(self, new_state: SystemState) -> None:
        self.state = new_state
        for cb in self._on_state_change:
            try:
                cb(new_state)
            except Exception:
                logger.exception("State-change callback raised")

    def _boot_subsystems(self) -> None:
        """Instantiate and connect every sub-system in dependency order."""
        logger.info("Booting sub-systems…")

        # 1. Persistence layer — everything else may need it
        self.db = Database(self.cfg.get("database", {}))
        self.db.initialise()

        # 2. Audio pipeline
        self.audio_input = AudioInput(self.cfg.get("audio_input", {}))
        self.audio_processor = AudioProcessor(self.cfg.get("audio_processing", {}))

        # 3. Streaming server
        self.streaming_server = StreamingServer(self.cfg.get("streaming", {}))
        self.streaming_server.start()

        # 4. Playlist / scheduling
        self.playlist_manager = PlaylistManager(
            self.cfg.get("playlist", {}), db=self.db
        )
        self.playlist_manager.load_default_playlist()

        # 5. Optional AI layer
        if self.cfg.get("ai_automation", {}).get("enabled", False):
            self.ai_automation = AIAutomation(
                self.cfg["ai_automation"], playlist_manager=self.playlist_manager
            )

        # 6. Optional micropayments
        if self.cfg.get("micropayments", {}).get("enabled", False):
            self.micropayments = MicropaymentEngine(self.cfg["micropayments"])

        logger.info("All sub-systems booted successfully.")

    def _teardown_subsystems(self) -> None:
        """Shut down every sub-system in reverse dependency order."""
        if self.micropayments:
            self.micropayments.close()
        if self.ai_automation:
            self.ai_automation.close()
        if self.playlist_manager:
            self.playlist_manager.close()
        if self.streaming_server:
            self.streaming_server.stop()
        if self.audio_processor:
            self.audio_processor.close()
        if self.audio_input:
            self.audio_input.close()
        if self.db:
            self.db.close()

    def _broadcast_loop(self) -> None:
        """
        Main broadcast loop — runs in the BroadcastLoop background thread.

        Flow per iteration:
            1. Ask PlaylistManager for the next audio item.
            2. Run the item through AudioProcessor (normalise, encode, effects).
            3. Feed the processed frames into StreamingServer.
            4. Advance playlist and fire track-change events.
            5. Optionally ask AIAutomation to mutate the upcoming queue.
            6. Persist play event to DB.
        """
        logger.info("Broadcast loop started.")
        stats_interval = 2.0  # seconds between stats broadcasts
        last_stats_push = 0.0

        while not self._stop_event.is_set():
            if self.state == SystemState.PAUSED:
                time.sleep(0.1)
                continue

            try:
                track = self.playlist_manager.current_track()
                if track is None:
                    # No content — wait then retry
                    logger.debug("Playlist empty, waiting…")
                    time.sleep(1)
                    continue

                logger.info("Now broadcasting: %s", track.title)

                # Fire track-change callbacks
                for cb in self._on_track_change:
                    try:
                        cb(track.title)
                    except Exception:
                        logger.exception("Track-change callback raised")

                # Open audio source
                audio_frames = self.audio_input.read_track(track)

                # Process and stream frames
                for raw_frame in audio_frames:
                    if self._stop_event.is_set() or self.state == SystemState.PAUSED:
                        break

                    processed = self.audio_processor.process_frame(raw_frame)
                    self.streaming_server.push_frame(processed)

                    # Throttled stats push
                    now = time.monotonic()
                    if now - last_stats_push >= stats_interval:
                        stats = self.get_stats()
                        for cb in self._on_stats_update:
                            try:
                                cb(stats)
                            except Exception:
                                pass
                        last_stats_push = now

                # Record play in DB
                if self.db:
                    self.db.record_play_event(track)

                # Optionally let AI reorder upcoming tracks
                if self.ai_automation:
                    self.ai_automation.optimise_queue(
                        self.playlist_manager,
                        self.streaming_server.listener_profiles(),
                    )

                # Advance to next track
                self.playlist_manager.advance()

            except Exception as exc:
                logger.exception("Error in broadcast loop: %s", exc)
                time.sleep(2)  # Back-off before retrying

        logger.info("Broadcast loop exited.")
