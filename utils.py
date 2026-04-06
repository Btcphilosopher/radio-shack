"""
Radio-Shack :: utils.py
========================
Shared utilities consumed across all modules:
    - Structured logging setup
    - YAML / JSON configuration loader with environment variable overrides
    - Timing helpers
    - Audio file scanning utilities
    - Signal / slot mini event bus
    - HTTP helpers for remote metadata
"""

from __future__ import annotations

import logging
import logging.handlers
import os
import time
import json
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

_LOG_FORMAT = "%(asctime)s  %(levelname)-8s  %(name)-30s  %(message)s"
_DATE_FORMAT = "%H:%M:%S"
_root_configured = False


def configure_logging(
    level: str = "INFO",
    log_file: Optional[str] = None,
    max_bytes: int = 10 * 1024 * 1024,
    backup_count: int = 5,
) -> None:
    """
    Configure the root logger with a console handler and optional rotating
    file handler.  Call once at startup from main.py.
    """
    global _root_configured
    if _root_configured:
        return

    root = logging.getLogger()
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    fmt = logging.Formatter(_LOG_FORMAT, datefmt=_DATE_FORMAT)

    # Console handler
    ch = logging.StreamHandler(sys.stdout)
    ch.setFormatter(fmt)
    root.addHandler(ch)

    # Rotating file handler
    if log_file:
        Path(log_file).parent.mkdir(parents=True, exist_ok=True)
        fh = logging.handlers.RotatingFileHandler(
            log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
        )
        fh.setFormatter(fmt)
        root.addHandler(fh)

    # Quiet noisy third-party libraries
    for lib in ("urllib3", "requests", "engineio", "socketio", "werkzeug"):
        logging.getLogger(lib).setLevel(logging.WARNING)

    _root_configured = True


def get_logger(name: str) -> logging.Logger:
    """Return a module-level logger.  Always works even before configure_logging()."""
    if not _root_configured:
        configure_logging()
    return logging.getLogger(name)


# ---------------------------------------------------------------------------
# Configuration loader
# ---------------------------------------------------------------------------

_DEFAULT_CONFIG: Dict[str, Any] = {
    "database": {
        "url": "sqlite:///radio_shack.db",
    },
    "audio_input": {
        "sample_rate": 44100,
        "channels": 2,
        "frame_size": 2048,
        "mic_device_id": None,
    },
    "audio_processing": {
        "noise_gate_enabled": True,
        "normalisation_enabled": True,
        "compressor_enabled": True,
        "eq_enabled": False,
        "limiter_enabled": True,
        "codec": "pcm",
        "bitrate_kbps": 128,
    },
    "streaming": {
        "http_host": "0.0.0.0",
        "http_port": 8000,
        "mounts": [
            {"name": "/live", "bitrate": 128, "content_type": "audio/mpeg"},
            {"name": "/hq", "bitrate": 320, "content_type": "audio/mpeg"},
        ],
        "icecast": {"enabled": False},
        "hls": {"enabled": False, "output_dir": "/tmp/hls"},
    },
    "playlist": {
        "playlist_dir": "playlists",
        "default_playlist": "default",
        "jingle_interval": 5,
    },
    "ai_automation": {
        "enabled": False,
        "aggressiveness": 0.5,
        "optimise_interval_tracks": 3,
    },
    "micropayments": {
        "enabled": False,
        "backend": "mock",
    },
    "logging": {
        "level": "INFO",
        "log_file": "logs/radio_shack.log",
    },
}


def _deep_merge(base: dict, override: dict) -> dict:
    """Recursively merge `override` into `base`, returning a new dict."""
    result = dict(base)
    for key, val in override.items():
        if key in result and isinstance(result[key], dict) and isinstance(val, dict):
            result[key] = _deep_merge(result[key], val)
        else:
            result[key] = val
    return result


def _apply_env_overrides(config: dict, prefix: str = "RS_") -> dict:
    """
    Apply environment variable overrides.
    Convention: RS_STREAMING__HTTP_PORT=9000 sets config["streaming"]["http_port"] = 9000
    Double underscore separates nesting levels.
    """
    for key, val in os.environ.items():
        if not key.startswith(prefix):
            continue
        parts = key[len(prefix):].lower().split("__")
        node = config
        for part in parts[:-1]:
            node = node.setdefault(part, {})
        leaf = parts[-1]
        # Type coercion: try int, float, bool, then string
        for converter in (int, float):
            try:
                val = converter(val)
                break
            except ValueError:
                pass
        if val in ("true", "True", "TRUE"):
            val = True
        elif val in ("false", "False", "FALSE"):
            val = False
        node[leaf] = val
    return config


def load_config(path: str = "config/settings.yaml") -> dict:
    """
    Load configuration from a YAML or JSON file, merged over defaults,
    then apply environment variable overrides.
    """
    config = dict(_DEFAULT_CONFIG)

    file_config: dict = {}
    p = Path(path)
    if p.exists():
        try:
            if p.suffix in (".yaml", ".yml"):
                try:
                    import yaml
                    file_config = yaml.safe_load(p.read_text()) or {}
                except ImportError:
                    # PyYAML not installed — try JSON
                    pass
            elif p.suffix == ".json":
                file_config = json.loads(p.read_text())
        except Exception as exc:
            logging.getLogger(__name__).warning("Config load error (%s): %s", path, exc)
    else:
        logging.getLogger(__name__).info("Config file not found at %s — using defaults.", path)

    config = _deep_merge(config, file_config)
    config = _apply_env_overrides(config)
    return config


# ---------------------------------------------------------------------------
# Timing helpers
# ---------------------------------------------------------------------------

class Stopwatch:
    """A simple stopwatch context manager for performance profiling."""

    def __init__(self, label: str = "", logger: Optional[logging.Logger] = None) -> None:
        self.label = label
        self._logger = logger
        self.elapsed: float = 0.0

    def __enter__(self) -> "Stopwatch":
        self._start = time.perf_counter()
        return self

    def __exit__(self, *_) -> None:
        self.elapsed = time.perf_counter() - self._start
        if self._logger and self.label:
            self._logger.debug("%s: %.3f ms", self.label, self.elapsed * 1000)


# ---------------------------------------------------------------------------
# Audio file scanner
# ---------------------------------------------------------------------------

AUDIO_EXTENSIONS = {
    ".mp3", ".wav", ".flac", ".ogg", ".aac", ".m4a", ".opus", ".aiff", ".wma"
}


def scan_audio_files(directory: str) -> List[dict]:
    """
    Recursively scan `directory` for audio files.
    Returns a list of dicts with `path`, `title`, `ext` keys.
    """
    results = []
    for p in Path(directory).rglob("*"):
        if p.suffix.lower() in AUDIO_EXTENSIONS:
            results.append({
                "path": str(p),
                "title": p.stem,
                "ext": p.suffix.lower(),
                "size_bytes": p.stat().st_size,
            })
    return results


def duration_from_file(path: str) -> float:
    """
    Attempt to read audio duration from a file.
    Returns 0.0 if unable to determine.
    """
    try:
        import soundfile as sf
        with sf.SoundFile(path) as f:
            return f.frames / f.samplerate
    except Exception:
        pass

    try:
        from pydub import AudioSegment
        seg = AudioSegment.from_file(path)
        return len(seg) / 1000.0
    except Exception:
        pass

    return 0.0


# ---------------------------------------------------------------------------
# Event bus (simple observer pattern)
# ---------------------------------------------------------------------------

class EventBus:
    """
    Thread-safe publish / subscribe event bus.

    Usage:
        bus = EventBus()
        bus.subscribe("track_changed", lambda data: print(data))
        bus.publish("track_changed", {"title": "Song Name"})
    """

    def __init__(self) -> None:
        self._subscribers: Dict[str, List[Callable]] = {}
        self._lock = threading.Lock()

    def subscribe(self, event: str, fn: Callable) -> None:
        with self._lock:
            self._subscribers.setdefault(event, []).append(fn)

    def unsubscribe(self, event: str, fn: Callable) -> None:
        with self._lock:
            subs = self._subscribers.get(event, [])
            if fn in subs:
                subs.remove(fn)

    def publish(self, event: str, data: Any = None) -> None:
        with self._lock:
            handlers = list(self._subscribers.get(event, []))
        for handler in handlers:
            try:
                handler(data)
            except Exception:
                logging.getLogger(__name__).exception("EventBus handler raised for '%s'", event)


# Global shared event bus
bus = EventBus()


# ---------------------------------------------------------------------------
# Network helpers
# ---------------------------------------------------------------------------

def fetch_json(url: str, timeout: int = 5) -> Optional[dict]:
    """Fetch JSON from a URL; return None on error."""
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            return json.loads(resp.read())
    except Exception:
        return None


def get_public_ip() -> str:
    """Return the machine's public IP address (best-effort)."""
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip"):
        try:
            import urllib.request
            with urllib.request.urlopen(url, timeout=3) as r:
                return r.read().decode().strip()
        except Exception:
            pass
    return "unknown"


# ---------------------------------------------------------------------------
# Human-readable formatting
# ---------------------------------------------------------------------------

def format_duration(seconds: float) -> str:
    """Format seconds as mm:ss or h:mm:ss."""
    s = int(seconds)
    h, rem = divmod(s, 3600)
    m, sec = divmod(rem, 60)
    if h:
        return f"{h}:{m:02d}:{sec:02d}"
    return f"{m}:{sec:02d}"


def format_bytes(n: int) -> str:
    """Format a byte count as human-readable string."""
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024:
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} PB"


def format_sats(sats: int) -> str:
    """Format satoshis as a human-readable string with BTC equivalent."""
    btc = sats / 100_000_000
    if btc >= 0.001:
        return f"{sats:,} sats ({btc:.4f} BTC)"
    return f"{sats:,} sats"
