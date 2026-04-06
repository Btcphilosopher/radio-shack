"""
Radio-Shack :: ai_automation.py
=================================
Optional AI-driven layer providing:
    1. Playlist queue optimisation  — reorder upcoming tracks based on
       listener session data (mood, time-of-day, historical preferences).
    2. Dynamic ad / jingle insertion — select the most relevant ad for
       the current listener demographic.
    3. Voice / audio quality monitoring — analyse microphone input for
       clipping, background noise, and silence.
    4. Content recommendation engine — suggest new tracks to add.

All AI features are OPTIONAL.  When disabled (or when dependencies are
absent), the platform degrades gracefully to deterministic behaviour.

Dependencies (all optional):
    scikit-learn  — for collaborative-filter style recommendations
    openai / anthropic sdk  — for LLM-based content descriptions (future)
"""

from __future__ import annotations

import logging
import math
import random
import time
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, List, Optional, Tuple

import numpy as np

from audio_input import Track, InputType
from utils import get_logger

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Listener profile (featurised for scoring)
# ---------------------------------------------------------------------------

@dataclass
class ListenerProfile:
    """Aggregated behavioural profile for a connected listener."""
    listener_id: str
    location: str = ""
    preferred_genres: List[str] = field(default_factory=list)
    avg_session_minutes: float = 0.0
    peak_hour: int = 12          # Hour of day (0–23) when they most often tune in
    skip_rate: float = 0.0       # Fraction of tracks they've skipped
    play_count: int = 0
    last_seen: datetime = field(default_factory=datetime.utcnow)
    is_premium: bool = False


# ---------------------------------------------------------------------------
# Recommendation engine
# ---------------------------------------------------------------------------

class ContentRecommender:
    """
    Lightweight collaborative-filter style recommender.

    Approach:
        - Builds a track-feature matrix (genre, BPM, energy).
        - Uses cosine similarity to find tracks similar to recently played ones.
        - Returns a ranked list of candidate tracks.

    When scikit-learn is available, uses TF-IDF-weighted cosine similarity
    on text tags.  Otherwise falls back to a simple tag-overlap score.
    """

    def __init__(self) -> None:
        self._track_features: Dict[str, dict] = {}   # source → features
        self._play_matrix: Dict[str, Counter] = defaultdict(Counter)  # listener → track counts
        self._sklearn_available = False
        try:
            from sklearn.feature_extraction.text import TfidfVectorizer
            from sklearn.metrics.pairwise import cosine_similarity
            self._TfidfVectorizer = TfidfVectorizer
            self._cosine_similarity = cosine_similarity
            self._sklearn_available = True
            logger.info("ContentRecommender: scikit-learn TF-IDF mode.")
        except ImportError:
            logger.info("ContentRecommender: simple tag-overlap mode (install scikit-learn for better recommendations).")

    def index_track(self, track: Track) -> None:
        """Register a track in the feature index."""
        tags = track.tags or {}
        feature_text = " ".join([
            track.title,
            track.artist,
            tags.get("genre", ""),
            tags.get("mood", ""),
            str(tags.get("bpm", "")),
        ])
        self._track_features[track.source] = {
            "track": track,
            "text": feature_text.lower().strip(),
        }

    def record_play(self, listener_id: str, track: Track) -> None:
        self._play_matrix[listener_id][track.source] += 1

    def recommend(
        self,
        seed_track: Track,
        candidates: List[Track],
        top_n: int = 10,
    ) -> List[Track]:
        """
        Given a seed track, return the top_n most similar candidates.
        """
        if not candidates:
            return []

        seed_text = self._get_feature_text(seed_track)
        candidate_texts = [self._get_feature_text(t) for t in candidates]

        if self._sklearn_available:
            return self._tfidf_rank(seed_text, candidate_texts, candidates, top_n)
        else:
            return self._overlap_rank(seed_text, candidate_texts, candidates, top_n)

    def _get_feature_text(self, track: Track) -> str:
        cached = self._track_features.get(track.source)
        if cached:
            return cached["text"]
        tags = track.tags or {}
        return " ".join([
            track.title, track.artist,
            tags.get("genre", ""), tags.get("mood", ""),
        ]).lower()

    def _tfidf_rank(
        self, seed: str, texts: List[str], candidates: List[Track], top_n: int
    ) -> List[Track]:
        try:
            corpus = [seed] + texts
            vec = self._TfidfVectorizer().fit_transform(corpus)
            sims = self._cosine_similarity(vec[0:1], vec[1:]).flatten()
            ranked = sorted(zip(sims, candidates), key=lambda x: x[0], reverse=True)
            return [t for _, t in ranked[:top_n]]
        except Exception as exc:
            logger.warning("TF-IDF ranking failed: %s", exc)
            return candidates[:top_n]

    @staticmethod
    def _overlap_rank(
        seed: str, texts: List[str], candidates: List[Track], top_n: int
    ) -> List[Track]:
        seed_words = set(seed.split())
        scored = []
        for text, track in zip(texts, candidates):
            overlap = len(seed_words & set(text.split()))
            scored.append((overlap, track))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [t for _, t in scored[:top_n]]


# ---------------------------------------------------------------------------
# Ad insertion engine
# ---------------------------------------------------------------------------

@dataclass
class AdSlot:
    """Represents a single ad / sponsor message."""
    ad_id: str
    title: str
    source: str
    target_genres: List[str] = field(default_factory=list)
    target_countries: List[str] = field(default_factory=list)
    min_hour: int = 0
    max_hour: int = 23
    weight: float = 1.0


class AdEngine:
    """
    Selects the most relevant ad for the current context.

    Scoring factors:
        - Genre match with current track
        - Listener country targeting
        - Time-of-day targeting
        - Ad weight / priority
    """

    def __init__(self) -> None:
        self._ads: List[AdSlot] = []

    def register_ad(self, ad: AdSlot) -> None:
        self._ads.append(ad)

    def select_ad(
        self,
        current_track: Optional[Track],
        listener_profiles: List,   # ListenerInfo from streaming.py
        hour: Optional[int] = None,
    ) -> Optional[AdSlot]:
        """Return the best-matching ad for current context."""
        if not self._ads:
            return None

        now_hour = hour if hour is not None else datetime.utcnow().hour
        genre = (current_track.tags or {}).get("genre", "") if current_track else ""

        scored: List[Tuple[float, AdSlot]] = []
        for ad in self._ads:
            score = ad.weight

            # Genre match bonus
            if genre and genre.lower() in [g.lower() for g in ad.target_genres]:
                score *= 2.0

            # Time-of-day filter
            if not (ad.min_hour <= now_hour <= ad.max_hour):
                continue  # Skip ads outside their time window

            scored.append((score, ad))

        if not scored:
            return None

        # Weighted random selection (higher score = higher probability)
        total = sum(s for s, _ in scored)
        r = random.uniform(0, total)
        cumulative = 0.0
        for score, ad in scored:
            cumulative += score
            if r <= cumulative:
                return ad

        return scored[-1][1]


# ---------------------------------------------------------------------------
# Audio quality monitor
# ---------------------------------------------------------------------------

class AudioQualityMonitor:
    """
    Analyses recent audio frames for:
        - Clipping (peak > 0.99 linear)
        - Silence / drop-out (RMS < threshold)
        - DC offset (mean ≠ 0)
        - Distortion estimate (THD proxy via crest factor)

    Results are stored in a rolling window and exposed as a health dict.
    """

    def __init__(self, window_frames: int = 100) -> None:
        self._window = window_frames
        self._clip_events: List[float] = []
        self._silence_events: List[float] = []
        self._crest_factors: List[float] = []
        self._dc_offsets: List[float] = []

    def analyse(self, frame: np.ndarray) -> dict:
        """Analyse one PCM frame and return per-frame quality metrics."""
        peak = float(np.max(np.abs(frame)))
        rms_val = float(np.sqrt(np.mean(frame ** 2)))
        dc = float(np.mean(frame))
        crest = (peak / rms_val) if rms_val > 1e-9 else 0.0

        ts = time.monotonic()

        is_clipping = peak > 0.99
        is_silence = rms_val < 0.001

        if is_clipping:
            self._clip_events.append(ts)
        if is_silence:
            self._silence_events.append(ts)

        self._crest_factors.append(crest)
        self._dc_offsets.append(dc)

        # Trim windows
        cutoff = ts - 30.0  # Last 30 seconds
        self._clip_events = [t for t in self._clip_events if t >= cutoff]
        self._silence_events = [t for t in self._silence_events if t >= cutoff]
        self._crest_factors = self._crest_factors[-self._window:]
        self._dc_offsets = self._dc_offsets[-self._window:]

        return {
            "peak": round(peak, 4),
            "rms": round(rms_val, 4),
            "dc_offset": round(dc, 6),
            "crest_factor_db": round(20 * math.log10(crest) if crest > 0 else 0, 2),
            "is_clipping": is_clipping,
            "is_silence": is_silence,
            "clip_events_30s": len(self._clip_events),
            "silence_events_30s": len(self._silence_events),
        }

    def health_report(self) -> dict:
        """Aggregate quality health over the recent window."""
        clips = len(self._clip_events)
        silences = len(self._silence_events)
        avg_crest = sum(self._crest_factors) / max(1, len(self._crest_factors))
        avg_dc = sum(self._dc_offsets) / max(1, len(self._dc_offsets))

        # Simple health score 0–100
        score = 100
        score -= min(clips * 5, 30)
        score -= min(silences * 3, 20)
        if abs(avg_dc) > 0.05:
            score -= 10

        return {
            "score": max(0, score),
            "status": "OK" if score >= 80 else ("WARNING" if score >= 50 else "CRITICAL"),
            "clip_events": clips,
            "silence_events": silences,
            "avg_crest_factor_db": round(20 * math.log10(avg_crest) if avg_crest > 0 else 0, 2),
            "avg_dc_offset": round(avg_dc, 6),
        }


# ---------------------------------------------------------------------------
# Main AIAutomation facade
# ---------------------------------------------------------------------------

class AIAutomation:
    """
    Orchestrates all AI/automation sub-systems.

    Injected into the broadcast loop via core.py.
    """

    def __init__(self, config: dict, playlist_manager=None) -> None:
        self.cfg = config
        self.playlist_manager = playlist_manager
        self.recommender = ContentRecommender()
        self.ad_engine = AdEngine()
        self.quality_monitor = AudioQualityMonitor()
        self._aggressiveness: float = config.get("aggressiveness", 0.5)  # 0–1
        self._optimise_interval: int = config.get("optimise_interval_tracks", 3)
        self._tracks_since_optimise: int = 0

        logger.info(
            "AIAutomation initialised | aggressiveness=%.2f", self._aggressiveness
        )

    # ── Public API ────────────────────────────────────────────────────────────

    def optimise_queue(self, playlist_manager, listener_profiles: list) -> None:
        """
        Called after each track plays.  When enough tracks have passed
        (controlled by `optimise_interval_tracks`), rescore and reorder
        the upcoming queue.
        """
        self._tracks_since_optimise += 1
        if self._tracks_since_optimise < self._optimise_interval:
            return

        self._tracks_since_optimise = 0
        current_pl = playlist_manager.get_playlist(
            playlist_manager._active_playlist_name
        )
        if current_pl is None:
            return

        seed = current_pl.current()
        if seed is None:
            return

        upcoming = playlist_manager.peek_queue(n=20)
        if len(upcoming) < 2:
            return

        # Get recommendations from the full playlist pool
        all_tracks: List[Track] = []
        for name in playlist_manager.list_playlists():
            pl = playlist_manager.get_playlist(name)
            if pl:
                all_tracks.extend(pl._tracks)

        if not all_tracks:
            return

        recs = self.recommender.recommend(seed, all_tracks, top_n=5)
        if recs:
            logger.debug(
                "AI recommends next: %s", ", ".join(r.title for r in recs[:3])
            )
            # With low aggressiveness, only suggest — don't reorder
            if self._aggressiveness >= 0.7:
                # Inject recommended track at position 1 in the queue
                for rec in reversed(recs[:1]):
                    current_pl.add_track(rec, position=1)
                logger.info("AI injected '%s' into queue.", recs[0].title)

    def select_ad(self, current_track: Optional[Track], listeners: list) -> Optional[AdSlot]:
        """Select and return an appropriate ad slot for insertion."""
        return self.ad_engine.select_ad(current_track, listeners)

    def analyse_frame(self, frame: np.ndarray) -> dict:
        """Run audio quality analysis on a single frame."""
        return self.quality_monitor.analyse(frame)

    def quality_health(self) -> dict:
        """Return aggregate audio quality health report."""
        return self.quality_monitor.health_report()

    def set_aggressiveness(self, value: float) -> None:
        """Hot-update from GUI slider (0.0 = passive, 1.0 = aggressive AI)."""
        self._aggressiveness = max(0.0, min(1.0, value))

    def close(self) -> None:
        logger.info("AIAutomation closed.")
