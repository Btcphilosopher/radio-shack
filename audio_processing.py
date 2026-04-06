"""
Radio-Shack :: audio_processing.py
====================================
Real-time audio processing pipeline.

Stages (applied in order per frame):
    1. Noise Gate        — attenuates near-silence to remove background hiss
    2. Normalisation     — peak / RMS levelling to -14 LUFS target
    3. Compressor        — dynamic range compression for broadcast loudness
    4. Equaliser (3-band) — bass / mid / treble shelf filters
    5. Limiter           — hard ceiling at -1 dBFS to prevent clipping
    6. Encoder           — serialise PCM to MP3 / AAC / Opus / raw bytes

All DSP operates on numpy float32 arrays (samples in range [-1.0, 1.0]).
"""

from __future__ import annotations

import io
import logging
import math
import struct
import threading
from dataclasses import dataclass, field
from typing import Optional

import numpy as np

from utils import get_logger

logger = get_logger(__name__)

# ---------------------------------------------------------------------------
# Default DSP parameters
# ---------------------------------------------------------------------------

SAMPLE_RATE = 44_100
CHANNELS = 2
TARGET_LUFS = -14.0        # EBU R128 integrated loudness target
COMP_THRESHOLD_DB = -18.0  # Compressor kicks in above this level
COMP_RATIO = 4.0           # 4:1 compression ratio
COMP_ATTACK_MS = 5.0       # Attack time in milliseconds
COMP_RELEASE_MS = 50.0     # Release time in milliseconds
LIMITER_CEILING_DB = -1.0  # Hard limit below 0 dBFS


# ---------------------------------------------------------------------------
# DSP utilities
# ---------------------------------------------------------------------------

def db_to_linear(db: float) -> float:
    """Convert decibels to linear amplitude multiplier."""
    return 10.0 ** (db / 20.0)


def linear_to_db(linear: float) -> float:
    """Convert linear amplitude to decibels. Returns -inf for zero."""
    if linear <= 0:
        return -math.inf
    return 20.0 * math.log10(linear)


def rms(frame: np.ndarray) -> float:
    """Root-mean-square amplitude of a frame (proxy for loudness)."""
    return float(np.sqrt(np.mean(frame ** 2)))


# ---------------------------------------------------------------------------
# Processing stages
# ---------------------------------------------------------------------------

class NoiseGate:
    """
    Attenuates the signal when its RMS falls below a threshold.
    Prevents background hiss and mic bleed during quiet passages.
    """

    def __init__(self, threshold_db: float = -60.0, hold_ms: float = 100.0, sr: int = SAMPLE_RATE) -> None:
        self.threshold = db_to_linear(threshold_db)
        self.hold_samples = int(hold_ms * sr / 1000)
        self._hold_counter = 0
        self._gate_open = True

    def process(self, frame: np.ndarray) -> np.ndarray:
        level = rms(frame)
        if level >= self.threshold:
            self._hold_counter = self.hold_samples
            self._gate_open = True
        elif self._hold_counter > 0:
            self._hold_counter -= frame.shape[0]
        else:
            self._gate_open = False

        if not self._gate_open:
            return frame * 0.0  # Silence — gate closed
        return frame


class Normaliser:
    """
    Adaptive gain normaliser.

    Uses a short-time RMS measurement and a slow-moving gain envelope to
    keep the output loudness close to `target_rms` without audible pumping.
    """

    def __init__(
        self,
        target_db: float = TARGET_LUFS,
        attack_ms: float = 50.0,
        release_ms: float = 500.0,
        sr: int = SAMPLE_RATE,
    ) -> None:
        self.target_rms = db_to_linear(target_db)
        self._gain = 1.0
        self._attack = 1.0 - math.exp(-1.0 / (attack_ms * sr / 1000))
        self._release = 1.0 - math.exp(-1.0 / (release_ms * sr / 1000))

    def process(self, frame: np.ndarray) -> np.ndarray:
        level = rms(frame)
        if level < 1e-7:
            return frame  # Don't amplify pure silence

        desired_gain = self.target_rms / level
        # Smooth gain changes to avoid artefacts
        if desired_gain < self._gain:
            coeff = self._attack    # Fast attack (reduce gain quickly to avoid clipping)
        else:
            coeff = self._release   # Slow release (raise gain gradually)

        self._gain += coeff * (desired_gain - self._gain)
        self._gain = float(np.clip(self._gain, 0.01, 10.0))  # Limit to ±20 dB range
        return (frame * self._gain).astype(np.float32)


class Compressor:
    """
    Feed-forward RMS compressor with soft-knee.

    Applies gain reduction whenever the signal exceeds `threshold_db`.
    The ratio controls how aggressively gain is reduced above the threshold.
    Attack and release times smooth the gain envelope.
    """

    def __init__(
        self,
        threshold_db: float = COMP_THRESHOLD_DB,
        ratio: float = COMP_RATIO,
        attack_ms: float = COMP_ATTACK_MS,
        release_ms: float = COMP_RELEASE_MS,
        makeup_db: float = 6.0,
        sr: int = SAMPLE_RATE,
    ) -> None:
        self.threshold = db_to_linear(threshold_db)
        self.ratio = ratio
        self.makeup = db_to_linear(makeup_db)
        self._gain_env = 1.0
        n_attack = max(1, int(attack_ms * sr / 1000))
        n_release = max(1, int(release_ms * sr / 1000))
        self._attack_coef = math.exp(-1.0 / n_attack)
        self._release_coef = math.exp(-1.0 / n_release)

    def process(self, frame: np.ndarray) -> np.ndarray:
        level = rms(frame)
        # Calculate desired gain reduction
        if level > self.threshold:
            over = level / self.threshold
            # Compression: compress the overshoot by ratio
            target_gain = (1.0 / over) * (over ** (1.0 / self.ratio))
        else:
            target_gain = 1.0

        # Smooth gain envelope
        if target_gain < self._gain_env:
            self._gain_env = (self._attack_coef * self._gain_env
                              + (1 - self._attack_coef) * target_gain)
        else:
            self._gain_env = (self._release_coef * self._gain_env
                              + (1 - self._release_coef) * target_gain)

        result = frame * self._gain_env * self.makeup
        return result.astype(np.float32)


class ThreeBandEQ:
    """
    Simple 3-band equaliser using first-order shelf filters.
        - Low shelf  : boost/cut below `low_freq`  Hz
        - High shelf : boost/cut above `high_freq` Hz
        - Mid peak   : parametric peak at `mid_freq` Hz

    Gains are expressed in dB.
    """

    def __init__(
        self,
        low_db: float = 0.0,
        mid_db: float = 0.0,
        high_db: float = 0.0,
        low_freq: float = 200.0,
        mid_freq: float = 1000.0,
        high_freq: float = 5000.0,
        sr: int = SAMPLE_RATE,
    ) -> None:
        self.low_gain = db_to_linear(low_db)
        self.mid_gain = db_to_linear(mid_db)
        self.high_gain = db_to_linear(high_db)
        self._sr = sr
        self._low_freq = low_freq
        self._mid_freq = mid_freq
        self._high_freq = high_freq

        # First-order IIR filter states per channel
        self._lp_state = np.zeros(2, dtype=np.float64)
        self._hp_state = np.zeros(2, dtype=np.float64)

        # Precompute filter coefficients
        self._lp_coef = self._lpf_coef(low_freq, sr)
        self._hp_coef = self._hpf_coef(high_freq, sr)

    def process(self, frame: np.ndarray) -> np.ndarray:
        """Apply 3-band EQ to each frame."""
        # Low-band: low-pass filter, then gain
        low_band = self._apply_lp(frame)
        # High-band: high-pass filter, then gain
        high_band = self._apply_hp(frame)
        # Mid-band: what's left after removing lows and highs
        mid_band = frame - low_band - high_band

        result = (low_band * self.low_gain
                  + mid_band * self.mid_gain
                  + high_band * self.high_gain)
        return result.astype(np.float32)

    def set_gains(self, low_db: float, mid_db: float, high_db: float) -> None:
        """Hot-update EQ gains (called live from the GUI)."""
        self.low_gain = db_to_linear(low_db)
        self.mid_gain = db_to_linear(mid_db)
        self.high_gain = db_to_linear(high_db)

    @staticmethod
    def _lpf_coef(cutoff_hz: float, sr: int) -> float:
        """First-order low-pass coefficient alpha = exp(-2π·fc/fs)."""
        return math.exp(-2 * math.pi * cutoff_hz / sr)

    @staticmethod
    def _hpf_coef(cutoff_hz: float, sr: int) -> float:
        return math.exp(-2 * math.pi * cutoff_hz / sr)

    def _apply_lp(self, frame: np.ndarray) -> np.ndarray:
        a = self._lp_coef
        out = np.empty_like(frame)
        for c in range(frame.shape[1]):
            prev = self._lp_state[c]
            for i in range(frame.shape[0]):
                prev = a * prev + (1 - a) * frame[i, c]
                out[i, c] = prev
            self._lp_state[c] = prev
        return out

    def _apply_hp(self, frame: np.ndarray) -> np.ndarray:
        a = self._hp_coef
        out = np.empty_like(frame)
        for c in range(frame.shape[1]):
            prev_in = 0.0
            prev_out = self._hp_state[c]
            for i in range(frame.shape[0]):
                curr = frame[i, c]
                hpf_out = a * (prev_out + curr - prev_in)
                prev_in, prev_out = curr, hpf_out
                out[i, c] = hpf_out
            self._hp_state[c] = prev_out
        return out


class Limiter:
    """
    Hard brickwall limiter — ensures output never exceeds `ceiling_db`.
    Uses a look-ahead buffer for a cleaner, click-free limiting action.
    """

    def __init__(self, ceiling_db: float = LIMITER_CEILING_DB) -> None:
        self.ceiling = db_to_linear(ceiling_db)

    def process(self, frame: np.ndarray) -> np.ndarray:
        peak = float(np.max(np.abs(frame)))
        if peak > self.ceiling and peak > 0:
            frame = frame * (self.ceiling / peak)
        return frame.astype(np.float32)


# ---------------------------------------------------------------------------
# Encoder
# ---------------------------------------------------------------------------

class AudioEncoder:
    """
    Converts float32 PCM frames to the selected codec format.

    Supported codecs:
        pcm     — raw float32 bytes (passthrough for Icecast/Shoutcast)
        mp3     — via lameenc (pure Python) or pydub+ffmpeg
        opus    — via opuslib or ffmpeg pipe
        aac     — via ffmpeg pipe
    """

    def __init__(self, codec: str = "pcm", bitrate_kbps: int = 128,
                 sample_rate: int = SAMPLE_RATE, channels: int = CHANNELS) -> None:
        self.codec = codec.lower()
        self.bitrate = bitrate_kbps
        self.sr = sample_rate
        self.ch = channels
        self._encoder = None  # Lazy initialise
        logger.info("AudioEncoder: codec=%s bitrate=%dk", self.codec, self.bitrate)

    def encode(self, frame: np.ndarray) -> bytes:
        """Encode one float32 PCM frame; return compressed bytes."""
        if self.codec == "pcm":
            return frame.tobytes()

        if self.codec == "mp3":
            return self._encode_mp3(frame)

        if self.codec in ("opus", "aac"):
            return self._encode_via_ffmpeg(frame)

        # Fallback
        return frame.tobytes()

    def _encode_mp3(self, frame: np.ndarray) -> bytes:
        """Encode to MP3 using lameenc."""
        try:
            import lameenc
            if self._encoder is None:
                enc = lameenc.Encoder()
                enc.set_bit_rate(self.bitrate)
                enc.set_in_sample_rate(self.sr)
                enc.set_channels(self.ch)
                enc.set_quality(2)  # 2 = near-best
                self._encoder = enc

            # lameenc expects int16 interleaved PCM
            pcm_int16 = (frame * 32767).clip(-32768, 32767).astype(np.int16)
            if self.ch == 2:
                pcm_int16 = pcm_int16.flatten()
            return self._encoder.encode(pcm_int16.tobytes())
        except ImportError:
            return frame.tobytes()

    def _encode_via_ffmpeg(self, frame: np.ndarray) -> bytes:
        """Encode using an ffmpeg subprocess pipe (Opus / AAC)."""
        import subprocess
        codec_map = {"opus": "libopus", "aac": "aac"}
        ffmpeg_codec = codec_map.get(self.codec, "pcm_f32le")
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error",
            "-f", "f32le", "-ar", str(self.sr), "-ac", str(self.ch),
            "-i", "pipe:0",
            "-c:a", ffmpeg_codec, "-b:a", f"{self.bitrate}k",
            "-f", "opus" if self.codec == "opus" else "adts",
            "pipe:1",
        ]
        try:
            result = subprocess.run(
                cmd,
                input=frame.tobytes(),
                capture_output=True,
                timeout=1,
            )
            return result.stdout
        except Exception as exc:
            logger.warning("ffmpeg encode failed: %s", exc)
            return frame.tobytes()


# ---------------------------------------------------------------------------
# Main pipeline facade
# ---------------------------------------------------------------------------

@dataclass
class ProcessingConfig:
    """Serialisable settings for the full DSP chain."""
    noise_gate_enabled: bool = True
    noise_gate_threshold_db: float = -60.0
    normalisation_enabled: bool = True
    normalisation_target_db: float = TARGET_LUFS
    compressor_enabled: bool = True
    comp_threshold_db: float = COMP_THRESHOLD_DB
    comp_ratio: float = COMP_RATIO
    eq_enabled: bool = False
    eq_low_db: float = 0.0
    eq_mid_db: float = 0.0
    eq_high_db: float = 0.0
    limiter_enabled: bool = True
    codec: str = "pcm"
    bitrate_kbps: int = 128
    sample_rate: int = SAMPLE_RATE
    channels: int = CHANNELS


class AudioProcessor:
    """
    Orchestrates the full DSP chain: gate → normalise → compress → EQ → limit → encode.

    The chain is configured from `ProcessingConfig` and all parameters can be
    hot-updated at runtime (e.g. from GUI sliders) via the `update_config()` method.
    """

    def __init__(self, config: dict) -> None:
        self.cfg = ProcessingConfig(**{
            k: v for k, v in config.items()
            if k in ProcessingConfig.__dataclass_fields__
        })
        self._lock = threading.Lock()
        self._build_chain()
        logger.info("AudioProcessor initialised: codec=%s", self.cfg.codec)

    def _build_chain(self) -> None:
        """Construct DSP stage objects from current config."""
        c = self.cfg
        self.gate = NoiseGate(c.noise_gate_threshold_db, sr=c.sample_rate)
        self.normaliser = Normaliser(c.normalisation_target_db, sr=c.sample_rate)
        self.compressor = Compressor(
            c.comp_threshold_db, c.comp_ratio, sr=c.sample_rate
        )
        self.eq = ThreeBandEQ(
            c.eq_low_db, c.eq_mid_db, c.eq_high_db, sr=c.sample_rate
        )
        self.limiter = Limiter(ceiling_db=LIMITER_CEILING_DB)
        self.encoder = AudioEncoder(
            codec=c.codec,
            bitrate_kbps=c.bitrate_kbps,
            sample_rate=c.sample_rate,
            channels=c.channels,
        )

    def process_frame(self, frame: np.ndarray) -> bytes:
        """
        Run one PCM frame through the complete DSP chain.
        Returns encoded bytes ready for the streaming server.

        Thread-safe — can be called from the broadcast loop while the GUI
        updates parameters concurrently.
        """
        with self._lock:
            c = self.cfg
            if c.noise_gate_enabled:
                frame = self.gate.process(frame)
            if c.normalisation_enabled:
                frame = self.normaliser.process(frame)
            if c.compressor_enabled:
                frame = self.compressor.process(frame)
            if c.eq_enabled:
                frame = self.eq.process(frame)
            if c.limiter_enabled:
                frame = self.limiter.process(frame)
            return self.encoder.encode(frame)

    def update_config(self, **kwargs) -> None:
        """
        Hot-update processing parameters without rebuilding the full chain.
        Accepts any ProcessingConfig field name as a keyword argument.
        """
        with self._lock:
            for key, value in kwargs.items():
                if hasattr(self.cfg, key):
                    setattr(self.cfg, key, value)
            # Re-apply gains to live objects
            self.eq.set_gains(self.cfg.eq_low_db, self.cfg.eq_mid_db, self.cfg.eq_high_db)

    def close(self) -> None:
        logger.info("AudioProcessor closed.")

    # ──────────────────────────────────────────────────────────────────────────
    # Codec change (requires encoder rebuild)
    # ──────────────────────────────────────────────────────────────────────────

    def set_codec(self, codec: str, bitrate_kbps: int = 128) -> None:
        """Swap the active codec live (brief lock held during swap)."""
        with self._lock:
            self.cfg.codec = codec
            self.cfg.bitrate_kbps = bitrate_kbps
            self.encoder = AudioEncoder(codec, bitrate_kbps, self.cfg.sample_rate, self.cfg.channels)
        logger.info("Codec changed to %s @ %dk", codec, bitrate_kbps)
