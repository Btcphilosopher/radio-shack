"""
Radio-Shack :: audio_input.py
==============================
Handles all audio ingestion paths:
    - Pre-recorded files (WAV, MP3, FLAC, OGG, AAC)
    - Live microphone / line-in capture (via sounddevice / PyAudio)
    - Remote HTTP/HTTPS audio feeds (Icecast, Shoutcast, direct URLs)

Each source is modelled as a Python generator that yields raw PCM frames
(numpy float32 arrays) so AudioProcessor can handle them uniformly.
"""

from __future__ import annotations

import io
import logging
import queue
import threading
import time
import urllib.request
from enum import Enum, auto
from pathlib import Path
from typing import Generator, Iterator, Optional

import numpy as np

from utils import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SAMPLE_RATE: int = 44_100          # Hz — industry standard for FM-quality audio
CHANNELS: int = 2                   # Stereo
FRAME_SIZE: int = 2048              # Samples per frame (≈46 ms at 44.1 kHz)
DTYPE: np.dtype = np.float32


class InputType(Enum):
    """Discriminated union of supported input sources."""
    FILE = auto()
    MICROPHONE = auto()
    REMOTE_FEED = auto()
    SILENCE = auto()   # Used for padding / test mode


# ---------------------------------------------------------------------------
# Track data-class (defined here to avoid circular imports)
# ---------------------------------------------------------------------------

class Track:
    """
    Represents a single broadcastable audio item.

    Attributes:
        title      — Display title, broadcast in metadata.
        artist     — Artist or show host name.
        source     — File path, microphone label, or URL string.
        input_type — Discriminates how to open this track.
        duration_s — Known duration in seconds (0 if unknown/live).
        tags       — Arbitrary key-value metadata (genre, BPM, etc.).
        is_jingle  — Marks short station-ID / ad content.
    """

    def __init__(
        self,
        title: str,
        source: str,
        input_type: InputType = InputType.FILE,
        artist: str = "",
        duration_s: float = 0.0,
        tags: Optional[dict] = None,
        is_jingle: bool = False,
    ) -> None:
        self.title = title
        self.artist = artist
        self.source = source
        self.input_type = input_type
        self.duration_s = duration_s
        self.tags: dict = tags or {}
        self.is_jingle = is_jingle

    def __repr__(self) -> str:
        return f"<Track '{self.title}' [{self.input_type.name}]>"


# ---------------------------------------------------------------------------
# AudioInput
# ---------------------------------------------------------------------------

class AudioInput:
    """
    Unified audio ingestion facade.

    The public contract is simple:
        frames = audio_input.read_track(track)
        for frame in frames:
            ...  # frame is numpy float32 array, shape (FRAME_SIZE, CHANNELS)

    Internally, each InputType delegates to a private reader method.
    """

    def __init__(self, config: dict) -> None:
        self.cfg = config
        self.sample_rate: int = config.get("sample_rate", SAMPLE_RATE)
        self.channels: int = config.get("channels", CHANNELS)
        self.frame_size: int = config.get("frame_size", FRAME_SIZE)

        # Microphone state
        self._mic_stream = None
        self._mic_queue: queue.Queue = queue.Queue(maxsize=64)
        self._mic_thread: Optional[threading.Thread] = None
        self._mic_active = threading.Event()

        logger.info(
            "AudioInput ready | %d Hz | %d ch | frame=%d",
            self.sample_rate, self.channels, self.frame_size,
        )

    # ──────────────────────────────────────────────────────────────────────────
    # Public API
    # ──────────────────────────────────────────────────────────────────────────

    def read_track(self, track: Track) -> Generator[np.ndarray, None, None]:
        """
        Main entry point — yield float32 PCM frames for the given track.
        Automatically dispatches based on track.input_type.
        """
        dispatch = {
            InputType.FILE: self._read_file,
            InputType.MICROPHONE: self._read_microphone,
            InputType.REMOTE_FEED: self._read_remote,
            InputType.SILENCE: self._read_silence,
        }
        reader = dispatch.get(track.input_type)
        if reader is None:
            raise ValueError(f"Unknown InputType: {track.input_type}")

        logger.info("Opening source: %s", track.source)
        yield from reader(track)

    def close(self) -> None:
        """Release any held resources (microphone streams, HTTP connections)."""
        self._stop_microphone()
        logger.info("AudioInput closed.")

    # ──────────────────────────────────────────────────────────────────────────
    # File reader
    # ──────────────────────────────────────────────────────────────────────────

    def _read_file(self, track: Track) -> Generator[np.ndarray, None, None]:
        """
        Read a local audio file and yield frames of float32 PCM.

        Strategy:
            1. Try soundfile (fast, handles WAV/FLAC/OGG/AIFF natively).
            2. Fall back to pydub → numpy for MP3/AAC/M4A via ffmpeg/libav.
            3. Final fallback: raw WAV via wave stdlib.
        """
        path = Path(track.source)
        if not path.exists():
            logger.error("Audio file not found: %s", path)
            yield from self._read_silence(track, duration_s=3)
            return

        try:
            import soundfile as sf
            with sf.SoundFile(str(path)) as f:
                sr = f.samplerate
                ch = f.channels
                yield from self._chunk_soundfile(f, sr, ch)
            return
        except ImportError:
            logger.debug("soundfile not available, trying pydub")
        except Exception as exc:
            logger.warning("soundfile failed (%s), falling back", exc)

        try:
            from pydub import AudioSegment
            seg = AudioSegment.from_file(str(path))
            seg = seg.set_frame_rate(self.sample_rate).set_channels(self.channels)
            samples = np.array(seg.get_array_of_samples(), dtype=np.float32)
            # Normalise integer PCM to float range [-1, 1]
            samples /= float(2 ** (8 * seg.sample_width - 1))
            if self.channels == 2:
                samples = samples.reshape(-1, 2)
            else:
                samples = samples.reshape(-1, 1)
            yield from self._chunk_array(samples)
            return
        except ImportError:
            logger.debug("pydub not available, trying wave stdlib")
        except Exception as exc:
            logger.warning("pydub failed (%s), trying wave stdlib", exc)

        # Raw WAV fallback
        try:
            import wave, struct
            with wave.open(str(path), "rb") as wf:
                n_channels = wf.getnchannels()
                samp_width = wf.getsampwidth()
                n_frames = wf.getnframes()
                raw = wf.readframes(n_frames)
            fmt = {1: "b", 2: "h", 4: "i"}[samp_width]
            data = struct.unpack(f"{len(raw) // samp_width}{fmt}", raw)
            arr = np.array(data, dtype=np.float32)
            arr /= float(2 ** (8 * samp_width - 1))
            if n_channels == 2:
                arr = arr.reshape(-1, 2)
            else:
                arr = arr.reshape(-1, 1)
            yield from self._chunk_array(arr)
        except Exception as exc:
            logger.error("All file readers failed for %s: %s", path, exc)
            yield from self._read_silence(track, duration_s=3)

    # ──────────────────────────────────────────────────────────────────────────
    # Microphone reader
    # ──────────────────────────────────────────────────────────────────────────

    def _read_microphone(self, track: Track) -> Generator[np.ndarray, None, None]:
        """
        Capture live audio from the system microphone using sounddevice.
        Yields frames until the track's duration is exhausted (0 = infinite).
        """
        try:
            import sounddevice as sd
        except ImportError:
            logger.error("sounddevice not installed — falling back to silence")
            yield from self._read_silence(track)
            return

        device_id = self.cfg.get("mic_device_id", None)
        max_duration = track.duration_s or float("inf")
        start = time.monotonic()

        self._mic_active.set()

        def _callback(indata: np.ndarray, frames: int, t, status) -> None:
            if status:
                logger.warning("Mic callback status: %s", status)
            if self._mic_active.is_set():
                try:
                    self._mic_queue.put_nowait(indata.copy())
                except queue.Full:
                    pass  # Drop frames rather than block

        with sd.InputStream(
            samplerate=self.sample_rate,
            channels=self.channels,
            dtype="float32",
            blocksize=self.frame_size,
            device=device_id,
            callback=_callback,
        ):
            logger.info("Microphone stream open (device=%s)", device_id)
            while self._mic_active.is_set():
                if time.monotonic() - start >= max_duration:
                    break
                try:
                    frame = self._mic_queue.get(timeout=1.0)
                    yield frame
                except queue.Empty:
                    continue

        self._mic_active.clear()

    def _stop_microphone(self) -> None:
        self._mic_active.clear()

    # ──────────────────────────────────────────────────────────────────────────
    # Remote feed reader
    # ──────────────────────────────────────────────────────────────────────────

    def _read_remote(self, track: Track) -> Generator[np.ndarray, None, None]:
        """
        Stream audio from an HTTP/HTTPS URL (Icecast / Shoutcast / direct).

        Approach:
            - Open the URL with urllib (handles redirects, ICY metadata headers).
            - Pipe the raw bytes through pydub / ffmpeg for real-time decode.
            - Yield float32 PCM frames.
        """
        url = track.source
        chunk_bytes = self.frame_size * self.channels * 4  # float32 = 4 bytes

        try:
            from pydub import AudioSegment
            import subprocess, io as _io

            # Use ffmpeg to decode the remote stream to raw PCM
            cmd = [
                "ffmpeg", "-hide_banner", "-loglevel", "error",
                "-i", url,
                "-ar", str(self.sample_rate),
                "-ac", str(self.channels),
                "-f", "f32le",  # raw float32 little-endian PCM
                "pipe:1",
            ]
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
            logger.info("Remote feed open via ffmpeg: %s", url)

            max_duration = track.duration_s or float("inf")
            start = time.monotonic()

            while True:
                if time.monotonic() - start >= max_duration:
                    break
                raw = proc.stdout.read(chunk_bytes)
                if not raw:
                    break
                arr = np.frombuffer(raw, dtype=np.float32)
                if len(arr) < self.frame_size * self.channels:
                    break
                arr = arr.reshape(-1, self.channels)
                yield arr

            proc.terminate()

        except FileNotFoundError:
            logger.error("ffmpeg not found — cannot stream remote feed %s", url)
            yield from self._read_silence(track, duration_s=10)
        except Exception as exc:
            logger.error("Remote feed error (%s): %s", url, exc)
            yield from self._read_silence(track, duration_s=3)

    # ──────────────────────────────────────────────────────────────────────────
    # Silence generator (padding / test mode)
    # ──────────────────────────────────────────────────────────────────────────

    def _read_silence(
        self, track: Optional[Track] = None, duration_s: float = 5.0
    ) -> Generator[np.ndarray, None, None]:
        """Yield zero-valued frames for `duration_s` seconds."""
        if track and track.duration_s > 0:
            duration_s = track.duration_s
        total_frames = int(duration_s * self.sample_rate / self.frame_size)
        for _ in range(max(total_frames, 1)):
            yield np.zeros((self.frame_size, self.channels), dtype=DTYPE)

    # ──────────────────────────────────────────────────────────────────────────
    # Utility helpers
    # ──────────────────────────────────────────────────────────────────────────

    def _chunk_soundfile(
        self, f, src_sr: int, src_ch: int
    ) -> Generator[np.ndarray, None, None]:
        """
        Read a soundfile.SoundFile in chunks and resample if necessary.
        Yields float32 numpy arrays of shape (FRAME_SIZE, CHANNELS).
        """
        need_resample = (src_sr != self.sample_rate)
        need_remix = (src_ch != self.channels)

        while True:
            block = f.read(frames=self.frame_size, dtype="float32", always_2d=True)
            if block.shape[0] == 0:
                break

            # --- channel mixing ---
            if need_remix:
                if src_ch == 1 and self.channels == 2:
                    block = np.column_stack([block, block])
                elif src_ch > 1 and self.channels == 1:
                    block = block.mean(axis=1, keepdims=True)

            # --- sample-rate conversion (simple linear interpolation) ---
            if need_resample:
                block = self._resample(block, src_sr, self.sample_rate)

            yield block

    def _chunk_array(self, arr: np.ndarray) -> Generator[np.ndarray, None, None]:
        """Slice a pre-loaded float32 array into frames of self.frame_size."""
        n_samples = arr.shape[0]
        for start in range(0, n_samples, self.frame_size):
            chunk = arr[start : start + self.frame_size]
            if chunk.shape[0] < self.frame_size:
                # Pad the last partial frame with zeros
                pad = np.zeros(
                    (self.frame_size - chunk.shape[0], self.channels), dtype=DTYPE
                )
                chunk = np.vstack([chunk, pad])
            yield chunk

    @staticmethod
    def _resample(block: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
        """
        Lightweight linear interpolation resampler.
        For production use, replace with scipy.signal.resample or soxr.
        """
        ratio = dst_rate / src_rate
        n_in = block.shape[0]
        n_out = max(1, int(n_in * ratio))
        n_ch = block.shape[1]
        result = np.empty((n_out, n_ch), dtype=np.float32)
        for c in range(n_ch):
            x_old = np.linspace(0, 1, n_in)
            x_new = np.linspace(0, 1, n_out)
            result[:, c] = np.interp(x_new, x_old, block[:, c])
        return result
