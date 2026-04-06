"""
Radio-Shack :: streaming.py
============================
Central streaming server — accepts encoded audio frames from AudioProcessor
and broadcasts them to connected listeners.

Supported protocols / modes:
    - Icecast-compatible HTTP source client  (push to an external Icecast server)
    - Built-in HTTP chunk-transfer server    (no external Icecast needed)
    - HLS segment writer                     (Apple HTTP Live Streaming)
    - WebSocket broadcaster                  (low-latency in-browser delivery)

The StreamingServer exposes a single public method `push_frame(encoded_bytes)`
which every connected broadcaster calls per audio frame.  Internally, a
thread-per-mount-point architecture fans out bytes to all active listeners.
"""

from __future__ import annotations

import io
import logging
import os
import socket
import threading
import time
from collections import defaultdict
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Callable, Optional
import queue

from utils import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Data models
# ---------------------------------------------------------------------------

@dataclass
class ListenerInfo:
    """Per-connection listener metadata."""
    listener_id: str
    ip_address: str
    mount_point: str
    connected_at: float = field(default_factory=time.monotonic)
    bytes_sent: int = 0
    user_agent: str = ""
    country: str = ""            # GeoIP resolved asynchronously
    is_premium: bool = False     # Set by micropayments module


@dataclass
class MountPoint:
    """
    Represents a named audio stream (e.g. '/live', '/jazz', '/news').
    Holds the current broadcast queue and all connected listener queues.
    """
    name: str                          # e.g. '/live'
    description: str = ""
    content_type: str = "audio/mpeg"   # MIME type, changes with codec
    bitrate_kbps: int = 128
    is_live: bool = True
    _listeners: dict = field(default_factory=dict)  # listener_id → queue.Queue
    _lock: threading.Lock = field(default_factory=threading.Lock)

    def add_listener(self, listener_id: str) -> queue.Queue:
        q: queue.Queue = queue.Queue(maxsize=128)
        with self._lock:
            self._listeners[listener_id] = q
        return q

    def remove_listener(self, listener_id: str) -> None:
        with self._lock:
            self._listeners.pop(listener_id, None)

    def broadcast(self, data: bytes) -> None:
        """Fan out `data` to every connected listener queue."""
        with self._lock:
            dead = []
            for lid, q in self._listeners.items():
                try:
                    q.put_nowait(data)
                except queue.Full:
                    dead.append(lid)
            for lid in dead:
                del self._listeners[lid]

    @property
    def listener_count(self) -> int:
        with self._lock:
            return len(self._listeners)


# ---------------------------------------------------------------------------
# Icecast source-client
# ---------------------------------------------------------------------------

class IcecastSourceClient:
    """
    Pushes the broadcast stream to an external Icecast 2 server.

    Implements the SOURCE method handshake:
        SOURCE /mount HTTP/1.0
        Authorization: Basic <base64>
        Content-Type: audio/mpeg
        ...
    """

    def __init__(
        self,
        host: str,
        port: int,
        mount: str,
        password: str,
        content_type: str = "audio/mpeg",
    ) -> None:
        self.host = host
        self.port = port
        self.mount = mount
        self.password = password
        self.content_type = content_type
        self._sock: Optional[socket.socket] = None
        self._connected = False

    def connect(self) -> bool:
        """Open TCP connection and complete Icecast SOURCE handshake."""
        import base64
        try:
            self._sock = socket.create_connection((self.host, self.port), timeout=10)
            creds = base64.b64encode(f"source:{self.password}".encode()).decode()
            request = (
                f"SOURCE {self.mount} HTTP/1.0\r\n"
                f"Authorization: Basic {creds}\r\n"
                f"Content-Type: {self.content_type}\r\n"
                f"ice-name: Radio-Shack\r\n"
                f"ice-public: 1\r\n"
                f"\r\n"
            )
            self._sock.sendall(request.encode())
            # Read one-line response
            resp = self._sock.recv(256).decode(errors="ignore")
            if "200" in resp or "OK" in resp:
                self._connected = True
                logger.info("Connected to Icecast at %s:%d%s", self.host, self.port, self.mount)
                return True
            else:
                logger.error("Icecast handshake failed: %s", resp.strip())
                return False
        except Exception as exc:
            logger.error("Icecast connect error: %s", exc)
            return False

    def send(self, data: bytes) -> bool:
        """Send encoded audio bytes to Icecast. Returns False if disconnected."""
        if not self._connected or self._sock is None:
            return False
        try:
            self._sock.sendall(data)
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            self._connected = False
            return False

    def disconnect(self) -> None:
        if self._sock:
            try:
                self._sock.close()
            except Exception:
                pass
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected


# ---------------------------------------------------------------------------
# Built-in HTTP streaming server
# ---------------------------------------------------------------------------

class _StreamHandler(BaseHTTPRequestHandler):
    """
    Minimal HTTP/1.0 handler for Icecast-compatible streaming.
    Each GET to a recognised mount point opens a chunked-transfer stream
    that stays alive until the client disconnects.
    """

    # Injected by StreamingServer after handler class is defined
    server_ref: "StreamingServer" = None  # type: ignore

    def do_GET(self) -> None:
        mount = self.path.split("?")[0]  # strip query string

        if mount not in self.server_ref._mounts:
            self.send_error(404, "Mount point not found")
            return

        mp = self.server_ref._mounts[mount]
        listener_id = f"{self.client_address[0]}:{self.client_address[1]}:{time.monotonic()}"

        # Register listener
        info = ListenerInfo(
            listener_id=listener_id,
            ip_address=self.client_address[0],
            mount_point=mount,
            user_agent=self.headers.get("User-Agent", ""),
        )
        self.server_ref._add_listener(listener_id, info)
        q = mp.add_listener(listener_id)

        # Send ICY/HTTP headers
        self.send_response(200)
        self.send_header("Content-Type", mp.content_type)
        self.send_header("Connection", "close")
        self.send_header("icy-name", "Radio-Shack")
        self.send_header("icy-br", str(mp.bitrate_kbps))
        self.send_header("icy-metaint", "8192")
        self.end_headers()

        logger.info("Listener connected: %s → %s", listener_id, mount)

        try:
            while True:
                try:
                    chunk = q.get(timeout=5.0)
                    self.wfile.write(chunk)
                    self.wfile.flush()
                    info.bytes_sent += len(chunk)
                except queue.Empty:
                    continue
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            mp.remove_listener(listener_id)
            self.server_ref._remove_listener(listener_id)
            logger.info("Listener disconnected: %s", listener_id)

    def log_message(self, fmt, *args) -> None:  # type: ignore
        # Suppress default BaseHTTPRequestHandler console output
        pass


class _SilentHTTPServer(HTTPServer):
    """HTTPServer subclass that stores a back-reference to StreamingServer."""

    def __init__(self, server_address, handler_class, streaming_server: "StreamingServer"):
        # Patch class attribute before super().__init__ creates the socket
        handler_class.server_ref = streaming_server
        super().__init__(server_address, handler_class)


# ---------------------------------------------------------------------------
# HLS writer
# ---------------------------------------------------------------------------

class HLSWriter:
    """
    Writes HLS .ts segment files and a .m3u8 playlist.

    Listeners can point any HLS-capable player (VLC, Safari, hls.js) at
    /hls/playlist.m3u8 served by a static file server.
    """

    def __init__(self, output_dir: str, segment_duration_s: float = 6.0,
                 playlist_size: int = 5) -> None:
        self.dir = Path(output_dir)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.segment_duration = segment_duration_s
        self.playlist_size = playlist_size
        self._buffer = io.BytesIO()
        self._seg_start = time.monotonic()
        self._seg_index = 0
        self._segments: list[str] = []  # Rolling window of segment filenames

    def push(self, data: bytes) -> None:
        """Accumulate bytes; flush to a new segment when duration exceeded."""
        self._buffer.write(data)
        elapsed = time.monotonic() - self._seg_start
        if elapsed >= self.segment_duration:
            self._flush_segment()

    def _flush_segment(self) -> None:
        seg_name = f"seg_{self._seg_index:06d}.ts"
        seg_path = self.dir / seg_name
        seg_path.write_bytes(self._buffer.getvalue())
        self._buffer = io.BytesIO()
        self._seg_start = time.monotonic()
        self._seg_index += 1

        self._segments.append(seg_name)
        if len(self._segments) > self.playlist_size:
            old = self._segments.pop(0)
            try:
                (self.dir / old).unlink(missing_ok=True)
            except Exception:
                pass

        self._write_m3u8()

    def _write_m3u8(self) -> None:
        lines = [
            "#EXTM3U",
            "#EXT-X-VERSION:3",
            f"#EXT-X-TARGETDURATION:{int(self.segment_duration) + 1}",
            f"#EXT-X-MEDIA-SEQUENCE:{self._seg_index - len(self._segments)}",
        ]
        for seg in self._segments:
            lines.append(f"#EXTINF:{self.segment_duration:.2f},")
            lines.append(seg)
        (self.dir / "playlist.m3u8").write_text("\n".join(lines) + "\n")


# ---------------------------------------------------------------------------
# Main StreamingServer
# ---------------------------------------------------------------------------

class StreamingServer:
    """
    Central hub that:
        1. Maintains named mount points.
        2. Optionally connects to an external Icecast server.
        3. Runs a built-in HTTP streaming server for direct listeners.
        4. Writes HLS segments for CDN/VOD delivery.
        5. Tracks per-listener metrics exposed to the analytics dashboard.
    """

    def __init__(self, config: dict) -> None:
        self.cfg = config
        self._mounts: dict[str, MountPoint] = {}
        self._listeners: dict[str, ListenerInfo] = {}
        self._lock = threading.RLock()

        self._paused = threading.Event()

        # Icecast source client (optional)
        self._icecast: Optional[IcecastSourceClient] = None
        self._icecast_thread: Optional[threading.Thread] = None

        # Built-in HTTP server
        self._http_server: Optional[_SilentHTTPServer] = None
        self._http_thread: Optional[threading.Thread] = None

        # HLS writer
        self._hls: Optional[HLSWriter] = None

        # Bandwidth tracking
        self._bytes_sent_total: int = 0
        self._bw_window: list[tuple[float, int]] = []  # (timestamp, bytes)

        logger.info("StreamingServer created.")

    # ──────────────────────────────────────────────────────────────────────────
    # Lifecycle
    # ──────────────────────────────────────────────────────────────────────────

    def start(self) -> None:
        """Start all enabled streaming transports."""
        self._create_default_mounts()

        # Built-in HTTP server
        host = self.cfg.get("http_host", "0.0.0.0")
        port = self.cfg.get("http_port", 8000)
        try:
            self._http_server = _SilentHTTPServer((host, port), _StreamHandler, self)
            self._http_thread = threading.Thread(
                target=self._http_server.serve_forever,
                name="HTTPStream",
                daemon=True,
            )
            self._http_thread.start()
            logger.info("Built-in HTTP stream server listening on %s:%d", host, port)
        except Exception as exc:
            logger.error("Failed to start HTTP stream server: %s", exc)

        # Icecast source client
        if self.cfg.get("icecast", {}).get("enabled", False):
            self._start_icecast()

        # HLS
        if self.cfg.get("hls", {}).get("enabled", False):
            hls_dir = self.cfg["hls"].get("output_dir", "/tmp/hls")
            self._hls = HLSWriter(hls_dir)
            logger.info("HLS writer active → %s", hls_dir)

    def stop(self) -> None:
        if self._http_server:
            self._http_server.shutdown()
        if self._icecast:
            self._icecast.disconnect()
        logger.info("StreamingServer stopped.")

    def pause(self) -> None:
        self._paused.set()

    def resume(self) -> None:
        self._paused.clear()

    # ──────────────────────────────────────────────────────────────────────────
    # Core push API
    # ──────────────────────────────────────────────────────────────────────────

    def push_frame(self, encoded_bytes: bytes) -> None:
        """
        Accept encoded audio bytes from AudioProcessor and distribute
        to every active output transport (HTTP listeners, Icecast, HLS).
        """
        if self._paused.is_set() or not encoded_bytes:
            return

        # Update bandwidth tracking
        self._bytes_sent_total += len(encoded_bytes)
        self._bw_window.append((time.monotonic(), len(encoded_bytes)))
        # Trim window to last 5 seconds
        cutoff = time.monotonic() - 5
        self._bw_window = [(t, b) for t, b in self._bw_window if t >= cutoff]

        # Fan out to all HTTP mount-point listeners
        with self._lock:
            for mp in self._mounts.values():
                mp.broadcast(encoded_bytes)

        # Push to Icecast
        if self._icecast and self._icecast.connected:
            if not self._icecast.send(encoded_bytes):
                logger.warning("Icecast send failed — attempting reconnect…")
                threading.Thread(target=self._reconnect_icecast, daemon=True).start()

        # Push to HLS writer
        if self._hls:
            self._hls.push(encoded_bytes)

    # ──────────────────────────────────────────────────────────────────────────
    # Mount point management
    # ──────────────────────────────────────────────────────────────────────────

    def add_mount(self, name: str, description: str = "",
                  content_type: str = "audio/mpeg", bitrate: int = 128) -> None:
        with self._lock:
            self._mounts[name] = MountPoint(
                name=name, description=description,
                content_type=content_type, bitrate_kbps=bitrate,
            )
        logger.info("Mount point added: %s", name)

    def remove_mount(self, name: str) -> None:
        with self._lock:
            self._mounts.pop(name, None)

    def _create_default_mounts(self) -> None:
        mounts_cfg = self.cfg.get("mounts", [{"name": "/live", "bitrate": 128}])
        for m in mounts_cfg:
            self.add_mount(
                m.get("name", "/live"),
                m.get("description", ""),
                m.get("content_type", "audio/mpeg"),
                m.get("bitrate", 128),
            )

    # ──────────────────────────────────────────────────────────────────────────
    # Analytics helpers (called by core.get_stats)
    # ──────────────────────────────────────────────────────────────────────────

    def active_stream_count(self) -> int:
        with self._lock:
            return len(self._mounts)

    def total_listener_count(self) -> int:
        with self._lock:
            return sum(m.listener_count for m in self._mounts.values())

    def current_bandwidth_kbps(self) -> float:
        """Rolling 5-second average outbound bandwidth in kbps."""
        if not self._bw_window:
            return 0.0
        total_bytes = sum(b for _, b in self._bw_window)
        elapsed = max(0.001, self._bw_window[-1][0] - self._bw_window[0][0])
        return (total_bytes * 8) / (elapsed * 1000)

    def listener_profiles(self) -> list[ListenerInfo]:
        """Return a snapshot of currently connected listeners."""
        with self._lock:
            return list(self._listeners.values())

    def _add_listener(self, lid: str, info: ListenerInfo) -> None:
        with self._lock:
            self._listeners[lid] = info

    def _remove_listener(self, lid: str) -> None:
        with self._lock:
            self._listeners.pop(lid, None)

    # ──────────────────────────────────────────────────────────────────────────
    # Icecast integration
    # ──────────────────────────────────────────────────────────────────────────

    def _start_icecast(self) -> None:
        ic_cfg = self.cfg.get("icecast", {})
        self._icecast = IcecastSourceClient(
            host=ic_cfg.get("host", "localhost"),
            port=ic_cfg.get("port", 8000),
            mount=ic_cfg.get("mount", "/live"),
            password=ic_cfg.get("password", "hackme"),
            content_type=ic_cfg.get("content_type", "audio/mpeg"),
        )
        if self._icecast.connect():
            logger.info("Icecast source client connected.")
        else:
            logger.warning("Icecast connect failed; will retry on first frame.")

    def _reconnect_icecast(self) -> None:
        """Background reconnect with exponential back-off."""
        delay = 2
        for attempt in range(6):
            time.sleep(delay)
            if self._icecast.connect():
                logger.info("Icecast reconnected (attempt %d).", attempt + 1)
                return
            delay = min(delay * 2, 60)
        logger.error("Icecast reconnect gave up after 6 attempts.")
