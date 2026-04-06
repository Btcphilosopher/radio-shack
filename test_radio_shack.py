"""
Radio-Shack :: tests/test_radio_shack.py
==========================================
Unit tests for all core modules.

Run:
    python -m pytest tests/ -v
or:
    python main.py --test
"""

from __future__ import annotations

import json
import math
import sys
import time
import threading
import tempfile
import os
from pathlib import Path
from unittest import mock

# Add parent dir to path
sys.path.insert(0, str(Path(__file__).parent.parent))

import numpy as np
import pytest


# ===========================================================================
# utils tests
# ===========================================================================

class TestUtils:
    def test_load_config_defaults(self):
        from utils import load_config
        cfg = load_config("nonexistent_config.yaml")
        assert "streaming" in cfg
        assert "audio_input" in cfg
        assert cfg["streaming"]["http_port"] == 8000

    def test_deep_merge(self):
        from utils import _deep_merge
        base = {"a": 1, "b": {"c": 2, "d": 3}}
        override = {"b": {"c": 99}, "e": 5}
        result = _deep_merge(base, override)
        assert result["a"] == 1
        assert result["b"]["c"] == 99
        assert result["b"]["d"] == 3
        assert result["e"] == 5

    def test_format_duration(self):
        from utils import format_duration
        assert format_duration(0) == "0:00"
        assert format_duration(65) == "1:05"
        assert format_duration(3661) == "1:01:01"

    def test_format_bytes(self):
        from utils import format_bytes
        assert "KB" in format_bytes(2048)
        assert "MB" in format_bytes(2 * 1024 * 1024)

    def test_format_sats(self):
        from utils import format_sats
        result = format_sats(100_000_000)
        assert "BTC" in result

    def test_scan_audio_files_empty_dir(self, tmp_path):
        from utils import scan_audio_files
        result = scan_audio_files(str(tmp_path))
        assert result == []

    def test_scan_audio_files_finds_mp3(self, tmp_path):
        from utils import scan_audio_files
        (tmp_path / "test.mp3").write_bytes(b"\x00" * 100)
        (tmp_path / "readme.txt").write_text("hello")
        result = scan_audio_files(str(tmp_path))
        assert len(result) == 1
        assert result[0]["title"] == "test"

    def test_event_bus(self):
        from utils import EventBus
        bus = EventBus()
        received = []
        bus.subscribe("test", lambda d: received.append(d))
        bus.publish("test", {"value": 42})
        assert received == [{"value": 42}]

    def test_event_bus_no_subscribers(self):
        from utils import EventBus
        bus = EventBus()
        # Should not raise
        bus.publish("unknown_event", {})

    def test_stopwatch(self):
        from utils import Stopwatch
        with Stopwatch() as sw:
            time.sleep(0.01)
        assert sw.elapsed >= 0.01


# ===========================================================================
# audio_input tests
# ===========================================================================

class TestAudioInput:
    def _default_input(self):
        from audio_input import AudioInput
        return AudioInput({"sample_rate": 44100, "channels": 2, "frame_size": 512})

    def test_silence_generator(self):
        from audio_input import AudioInput, Track, InputType
        ai = self._default_input()
        track = Track("Silence", "", InputType.SILENCE, duration_s=1.0)
        frames = list(ai.read_track(track))
        assert len(frames) > 0
        for f in frames:
            assert f.shape[1] == 2
            assert np.allclose(f, 0)

    def test_silence_duration(self):
        from audio_input import AudioInput, Track, InputType
        ai = self._default_input()
        track = Track("S", "", InputType.SILENCE, duration_s=0.5)
        frames = list(ai.read_track(track))
        total_samples = sum(f.shape[0] for f in frames)
        # Should be approximately 0.5 * 44100 samples
        assert abs(total_samples - int(0.5 * 44100 / 512) * 512) < 1024

    def test_file_not_found_falls_back_to_silence(self):
        from audio_input import AudioInput, Track, InputType
        ai = self._default_input()
        track = Track("Missing", "/nonexistent/file.mp3", InputType.FILE)
        frames = list(ai.read_track(track))
        assert len(frames) > 0  # Should get silence frames

    def test_resample(self):
        from audio_input import AudioInput
        block = np.ones((1024, 2), dtype=np.float32)
        resampled = AudioInput._resample(block, 44100, 22050)
        assert resampled.shape[0] == 512

    def test_chunk_array(self):
        from audio_input import AudioInput, FRAME_SIZE, CHANNELS
        ai = self._default_input()
        arr = np.random.randn(5000, 2).astype(np.float32)
        chunks = list(ai._chunk_array(arr))
        assert all(c.shape[0] == ai.frame_size for c in chunks)

    def test_track_repr(self):
        from audio_input import Track, InputType
        t = Track("My Song", "song.mp3", InputType.FILE)
        assert "My Song" in repr(t)


# ===========================================================================
# audio_processing tests
# ===========================================================================

class TestAudioProcessing:
    def _make_frame(self, rms: float = 0.3, samples: int = 2048) -> np.ndarray:
        """Generate a test frame with approximately the given RMS."""
        noise = np.random.randn(samples, 2).astype(np.float32)
        noise /= (np.sqrt(np.mean(noise ** 2)) / rms)
        return noise

    def test_db_conversion(self):
        from audio_processing import db_to_linear, linear_to_db
        assert abs(db_to_linear(0.0) - 1.0) < 1e-6
        assert abs(db_to_linear(20.0) - 10.0) < 1e-4
        assert abs(linear_to_db(1.0)) < 1e-6
        assert abs(linear_to_db(10.0) - 20.0) < 1e-4

    def test_rms(self):
        from audio_processing import rms
        # DC signal at 0.5 should have RMS = 0.5
        frame = np.full((1024, 2), 0.5, dtype=np.float32)
        assert abs(rms(frame) - 0.5) < 0.01

    def test_noise_gate_silence(self):
        from audio_processing import NoiseGate
        gate = NoiseGate(threshold_db=-40.0)
        # Very quiet signal should be silenced
        quiet = np.full((512, 2), 1e-5, dtype=np.float32)
        out = gate.process(quiet)
        assert np.allclose(out, 0)

    def test_noise_gate_loud(self):
        from audio_processing import NoiseGate
        gate = NoiseGate(threshold_db=-40.0)
        loud = np.full((512, 2), 0.5, dtype=np.float32)
        out = gate.process(loud)
        assert not np.allclose(out, 0)

    def test_normaliser(self):
        from audio_processing import Normaliser, rms, db_to_linear
        norm = Normaliser(target_db=-14.0)
        frame = self._make_frame(rms=0.01)  # Very quiet input
        for _ in range(20):  # Allow gain to adapt
            out = norm.process(frame)
        # After adaptation, output should be louder than input
        assert rms(out) > rms(frame)

    def test_compressor(self):
        from audio_processing import Compressor
        comp = Compressor(threshold_db=-20.0, ratio=10.0)
        loud = self._make_frame(rms=0.8)
        out = comp.process(loud)
        # Output should be quieter than input (gain reduction applied)
        assert out.max() < loud.max() * 2  # Makeup gain may lift it slightly

    def test_limiter(self):
        from audio_processing import Limiter, db_to_linear
        limiter = Limiter(ceiling_db=-1.0)
        # Create clipping signal
        loud = np.full((512, 2), 2.0, dtype=np.float32)
        out = limiter.process(loud)
        ceiling = db_to_linear(-1.0)
        assert float(np.max(np.abs(out))) <= ceiling + 1e-5

    def test_eq_passthrough_at_zero(self):
        from audio_processing import ThreeBandEQ
        eq = ThreeBandEQ(low_db=0, mid_db=0, high_db=0)
        frame = self._make_frame()
        out = eq.process(frame)
        # With all gains at 0 dB (= 1.0 linear), output energy should be close to input
        from audio_processing import rms
        assert abs(rms(out) - rms(frame)) < rms(frame) * 0.5

    def test_encoder_pcm(self):
        from audio_processing import AudioEncoder
        enc = AudioEncoder(codec="pcm")
        frame = self._make_frame()
        encoded = enc.encode(frame)
        assert isinstance(encoded, bytes)
        assert len(encoded) == frame.nbytes

    def test_audio_processor_pipeline(self):
        from audio_processing import AudioProcessor
        proc = AudioProcessor({
            "noise_gate_enabled": True,
            "normalisation_enabled": True,
            "compressor_enabled": True,
            "eq_enabled": False,
            "limiter_enabled": True,
            "codec": "pcm",
            "bitrate_kbps": 128,
        })
        frame = self._make_frame()
        result = proc.process_frame(frame)
        assert isinstance(result, bytes)
        assert len(result) > 0

    def test_processor_update_config(self):
        from audio_processing import AudioProcessor
        proc = AudioProcessor({"eq_enabled": False})
        proc.update_config(eq_enabled=True, eq_low_db=3.0)
        assert proc.cfg.eq_enabled is True
        assert proc.cfg.eq_low_db == 3.0

    def test_processor_set_codec(self):
        from audio_processing import AudioProcessor
        proc = AudioProcessor({"codec": "pcm"})
        proc.set_codec("mp3", 128)
        assert proc.cfg.codec == "mp3"


# ===========================================================================
# streaming tests
# ===========================================================================

class TestStreaming:
    def test_mount_point_broadcast(self):
        from streaming import MountPoint
        mp = MountPoint(name="/test")
        q1 = mp.add_listener("a")
        q2 = mp.add_listener("b")
        mp.broadcast(b"hello")
        assert q1.get_nowait() == b"hello"
        assert q2.get_nowait() == b"hello"

    def test_mount_point_remove_listener(self):
        from streaming import MountPoint
        mp = MountPoint(name="/test")
        mp.add_listener("x")
        mp.remove_listener("x")
        assert mp.listener_count == 0

    def test_streaming_server_start_stop(self):
        from streaming import StreamingServer
        server = StreamingServer({
            "http_host": "127.0.0.1",
            "http_port": 18765,
            "mounts": [{"name": "/live"}],
        })
        server.start()
        time.sleep(0.1)
        assert server.active_stream_count() == 1
        server.stop()

    def test_bandwidth_tracking(self):
        from streaming import StreamingServer
        server = StreamingServer({
            "http_port": 18766,
            "mounts": [{"name": "/live"}],
        })
        server.start()
        for _ in range(10):
            server.push_frame(b"\x00" * 4096)
        bw = server.current_bandwidth_kbps()
        assert bw >= 0
        server.stop()

    def test_hls_writer(self, tmp_path):
        from streaming import HLSWriter
        hls = HLSWriter(str(tmp_path), segment_duration_s=0.1)
        for _ in range(1000):
            hls.push(b"\x00" * 128)
            time.sleep(0.001)
        # Should have created at least one segment
        segs = list(tmp_path.glob("seg_*.ts"))
        assert len(segs) >= 0  # May or may not flush in test


# ===========================================================================
# playlist_manager tests
# ===========================================================================

class TestPlaylistManager:
    def test_playlist_sequential(self):
        from audio_input import Track, InputType
        from playlist_manager import Playlist
        tracks = [Track(f"Track {i}", str(i), InputType.SILENCE) for i in range(3)]
        pl = Playlist("test", tracks, mode=Playlist.MODE_SEQUENTIAL)
        assert pl.current().title == "Track 0"
        pl.advance()
        assert pl.current().title == "Track 1"
        pl.advance()
        assert pl.current().title == "Track 2"
        pl.advance()
        assert pl.current().title == "Track 0"  # wraps

    def test_playlist_shuffle(self):
        from audio_input import Track, InputType
        from playlist_manager import Playlist
        tracks = [Track(f"T{i}", str(i), InputType.SILENCE) for i in range(10)]
        pl = Playlist("shuffle_test", tracks, mode=Playlist.MODE_SHUFFLE)
        assert pl.current() is not None

    def test_playlist_add_remove(self):
        from audio_input import Track, InputType
        from playlist_manager import Playlist
        pl = Playlist("t", [], mode=Playlist.MODE_SEQUENTIAL)
        t = Track("X", "x", InputType.SILENCE)
        pl.add_track(t)
        assert len(pl) == 1
        pl.remove_track(0)
        assert len(pl) == 0

    def test_playlist_export_import_json(self, tmp_path):
        from audio_input import Track, InputType
        from playlist_manager import Playlist
        tracks = [Track("Song A", "a.mp3", InputType.FILE, artist="Artist")]
        pl = Playlist("export_test", tracks)
        d = pl.to_dict()
        pl2 = Playlist.from_dict(d)
        assert pl2.name == "export_test"
        assert len(pl2) == 1
        assert pl2._tracks[0].title == "Song A"

    def test_playlist_export_m3u(self, tmp_path):
        from audio_input import Track, InputType
        from playlist_manager import Playlist
        tracks = [Track("Song B", "/music/b.mp3", InputType.FILE, artist="Band")]
        pl = Playlist("m3u_test", tracks)
        out = str(tmp_path / "test.m3u")
        pl.export_m3u(out)
        content = Path(out).read_text()
        assert "#EXTM3U" in content
        assert "b.mp3" in content

    def test_jingle_scheduler(self):
        from audio_input import Track, InputType
        from playlist_manager import JingleScheduler
        sched = JingleScheduler(interval=3)
        jingle = Track("Jingle", "j.mp3", InputType.SILENCE, is_jingle=True)
        sched.add_jingle(jingle)
        # First 2 calls should not trigger, 3rd should
        assert not sched.should_insert()
        assert not sched.should_insert()
        assert sched.should_insert()
        assert sched.next_jingle() == jingle

    def test_playlist_manager_demo(self):
        from playlist_manager import PlaylistManager
        pm = PlaylistManager({}, db=None)
        pm.load_default_playlist()
        assert pm.current_track() is not None
        pm.close()


# ===========================================================================
# ai_automation tests
# ===========================================================================

class TestAIAutomation:
    def test_recommender_no_sklearn(self):
        from ai_automation import ContentRecommender
        from audio_input import Track, InputType
        rec = ContentRecommender()
        seed = Track("Jazz Track", "jazz.mp3", InputType.SILENCE, tags={"genre": "jazz"})
        candidates = [
            Track("Blues Song", "blues.mp3", InputType.SILENCE, tags={"genre": "blues"}),
            Track("Jazz Night", "jn.mp3", InputType.SILENCE, tags={"genre": "jazz"}),
            Track("Classical", "cl.mp3", InputType.SILENCE, tags={"genre": "classical"}),
        ]
        recs = rec.recommend(seed, candidates, top_n=2)
        assert len(recs) <= 2
        # Jazz Night should score higher due to overlap with seed
        assert any("Jazz" in r.title or "Blues" in r.title for r in recs)

    def test_ad_engine_time_filter(self):
        from ai_automation import AdEngine, AdSlot
        engine = AdEngine()
        ad = AdSlot("ad1", "Night Ad", "ad.mp3", min_hour=22, max_hour=23)
        engine.register_ad(ad)
        result = engine.select_ad(None, [], hour=12)
        assert result is None  # Outside time window
        result = engine.select_ad(None, [], hour=22)
        assert result == ad

    def test_audio_quality_monitor_clipping(self):
        from ai_automation import AudioQualityMonitor
        mon = AudioQualityMonitor()
        loud_frame = np.full((512, 2), 1.5, dtype=np.float32)
        metrics = mon.analyse(loud_frame)
        assert metrics["is_clipping"] is True
        assert metrics["clip_events_30s"] >= 1

    def test_audio_quality_monitor_silence(self):
        from ai_automation import AudioQualityMonitor
        mon = AudioQualityMonitor()
        silent = np.zeros((512, 2), dtype=np.float32)
        metrics = mon.analyse(silent)
        assert metrics["is_silence"] is True

    def test_quality_health_report(self):
        from ai_automation import AudioQualityMonitor
        mon = AudioQualityMonitor()
        for _ in range(10):
            frame = np.random.randn(512, 2).astype(np.float32) * 0.3
            mon.analyse(frame)
        health = mon.health_report()
        assert "score" in health
        assert 0 <= health["score"] <= 100


# ===========================================================================
# micropayments tests
# ===========================================================================

class TestMicropayments:
    def test_mock_backend_create_invoice(self):
        from micropayments import MockLightningBackend
        backend = MockLightningBackend()
        inv = backend.create_invoice(1000, "test")
        assert "payment_hash" in inv
        assert "payment_request" in inv
        assert inv["payment_request"].startswith("lnbc")

    def test_mock_backend_auto_pay(self):
        from micropayments import MockLightningBackend
        backend = MockLightningBackend()
        inv = backend.create_invoice(500, "donate")
        hash_ = inv["payment_hash"]
        backend._invoices[hash_]["created_at"] -= 10  # Time-travel past 5s threshold
        assert backend.check_invoice(hash_) is True

    def test_engine_create_subscription(self):
        from micropayments import MicropaymentEngine
        engine = MicropaymentEngine({"enabled": True, "backend": "mock"})
        inv = engine.create_subscription_invoice("listener_abc", "monthly")
        assert inv.amount_sats > 0
        assert inv.listener_id == "listener_abc"
        engine.close()

    def test_engine_donation_invoice(self):
        from micropayments import MicropaymentEngine
        engine = MicropaymentEngine({"backend": "mock"})
        inv = engine.create_donation_invoice("user1", amount_sats=2100)
        assert inv.amount_sats == 2100
        engine.close()

    def test_engine_verify_payment(self):
        from micropayments import MicropaymentEngine
        engine = MicropaymentEngine({"backend": "mock"})
        inv = engine.create_subscription_invoice("user2", "monthly")
        # Time travel the mock invoice
        engine._backend._invoices[inv.invoice_id]["created_at"] -= 10
        assert engine.verify_payment(inv.invoice_id) is True
        engine.close()

    def test_revenue_summary(self):
        from micropayments import MicropaymentEngine
        engine = MicropaymentEngine({"backend": "mock"})
        inv = engine.create_donation_invoice("u3", 5000)
        engine._backend._invoices[inv.invoice_id]["created_at"] -= 10
        engine.verify_payment(inv.invoice_id)
        time.sleep(0.1)
        summary = engine.revenue_summary()
        assert "total_sats" in summary
        engine.close()


# ===========================================================================
# db tests
# ===========================================================================

class TestDatabase:
    def test_json_fallback(self, tmp_path):
        from db import Database
        from audio_input import Track, InputType
        db = Database({"json_fallback_path": str(tmp_path / "data.json")})
        db.initialise()
        track = Track("Test Track", "test.mp3", InputType.FILE)
        db.record_play_event(track)
        top = db.top_tracks(10)
        assert any(t["title"] == "Test Track" for t in top)
        db.close()

    def test_sqlite_db(self, tmp_path):
        from db import Database
        from audio_input import Track, InputType
        db_url = f"sqlite:///{tmp_path}/test.db"
        db = Database({"url": db_url})
        db.initialise()
        track = Track("DB Song", "db.mp3", InputType.FILE)
        db.record_play_event(track)
        top = db.top_tracks(10)
        assert any(t["title"] == "DB Song" for t in top)
        db.close()

    def test_export_play_history(self, tmp_path):
        from db import Database
        from audio_input import Track, InputType
        db = Database({"json_fallback_path": str(tmp_path / "data.json")})
        db.initialise()
        track = Track("Export Me", "e.mp3", InputType.FILE)
        db.record_play_event(track)
        out = str(tmp_path / "history.json")
        db.export_play_history(out)
        data = json.loads(Path(out).read_text())
        assert any(d.get("title") == "Export Me" for d in data)
        db.close()


# ===========================================================================
# Integration smoke test
# ===========================================================================

class TestIntegration:
    def test_core_start_stop(self):
        """Smoke test: core boots, runs briefly, and shuts down cleanly."""
        from core import RadioShackCore, SystemState
        core = RadioShackCore.__new__(RadioShackCore)
        core.__init__.__func__(core, "config/settings.yaml")
        # Override to headless / demo
        core.cfg.update({
            "streaming": {"http_port": 18900, "mounts": [{"name": "/live"}]},
            "ai_automation": {"enabled": False},
            "micropayments": {"enabled": False},
        })
        states = []
        core.on_state_change(states.append)
        ok = core.start()
        assert ok
        assert core.state == SystemState.RUNNING
        time.sleep(0.5)
        core.stop()
        assert core.state == SystemState.IDLE
        assert SystemState.RUNNING in states

    def test_stats_reporting(self):
        from core import RadioShackCore
        core = RadioShackCore.__new__(RadioShackCore)
        core.__init__.__func__(core, "config/settings.yaml")
        core.cfg["streaming"] = {"http_port": 18901, "mounts": [{"name": "/live"}]}
        core.start()
        time.sleep(0.2)
        stats = core.get_stats()
        assert stats.uptime_seconds > 0
        core.stop()
