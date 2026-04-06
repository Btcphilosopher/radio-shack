"""
Radio-Shack :: gui.py
======================
PyQt6 / PySide6 dashboard — dark hypermodern broadcast control centre.

Layout (tabbed):
    [▶ ON AIR]   — Broadcast controls, waveform VU meter, now playing
    [PLAYLIST]   — Track list, drag-and-drop ordering, jingle bank
    [STREAMS]    — Mount points, listener table, bandwidth graph
    [PROCESSING] — DSP chain controls (EQ, compressor, codec)
    [ANALYTICS]  — Play history charts, listener heatmap, revenue
    [AI / ADS]   — Aggressiveness slider, ad bank, quality monitor
    [SETTINGS]   — Config editor, Icecast credentials, LN payments

Design language:
    - Palette: charcoal #0e1117 bg, gold #c9a84c accent, cyan #00d4aa secondary
    - Fonts: Bebas Neue display, Space Mono monospace
    - Animated waveform VU meter
    - Frosted-glass-style panels with subtle borders
"""

from __future__ import annotations

import math
import os
import sys
import time
import threading
from pathlib import Path
from typing import Optional, List

# ---------------------------------------------------------------------------
# Qt import — try PyQt6, fall back to PySide6, then to stub
# ---------------------------------------------------------------------------

try:
    from PyQt6.QtWidgets import (
        QApplication, QMainWindow, QWidget, QTabWidget, QVBoxLayout,
        QHBoxLayout, QLabel, QPushButton, QSlider, QListWidget,
        QListWidgetItem, QProgressBar, QTextEdit, QLineEdit, QComboBox,
        QGroupBox, QSplitter, QTableWidget, QTableWidgetItem, QHeaderView,
        QFileDialog, QMessageBox, QSpinBox, QDoubleSpinBox, QCheckBox,
        QScrollArea, QFrame, QSizePolicy,
    )
    from PyQt6.QtCore import (
        Qt, QTimer, QThread, pyqtSignal, QSize, QPropertyAnimation,
        QEasingCurve,
    )
    from PyQt6.QtGui import (
        QFont, QPalette, QColor, QPainter, QPen, QBrush, QLinearGradient,
        QIcon, QPixmap, QPainterPath, QFontDatabase,
    )
    SIGNAL = pyqtSignal
    QT_AVAILABLE = True
    QT_BACKEND = "PyQt6"
except ImportError:
    try:
        from PySide6.QtWidgets import (
            QApplication, QMainWindow, QWidget, QTabWidget, QVBoxLayout,
            QHBoxLayout, QLabel, QPushButton, QSlider, QListWidget,
            QListWidgetItem, QProgressBar, QTextEdit, QLineEdit, QComboBox,
            QGroupBox, QSplitter, QTableWidget, QTableWidgetItem, QHeaderView,
            QFileDialog, QMessageBox, QSpinBox, QDoubleSpinBox, QCheckBox,
            QScrollArea, QFrame, QSizePolicy,
        )
        from PySide6.QtCore import (
            Qt, QTimer, QThread, Signal as pyqtSignal, QSize,
            QPropertyAnimation, QEasingCurve,
        )
        from PySide6.QtGui import (
            QFont, QPalette, QColor, QPainter, QPen, QBrush, QLinearGradient,
            QIcon, QPixmap, QPainterPath, QFontDatabase,
        )
        SIGNAL = pyqtSignal
        QT_AVAILABLE = True
        QT_BACKEND = "PySide6"
    except ImportError:
        QT_AVAILABLE = False
        QT_BACKEND = "none"

from utils import get_logger, format_duration, format_sats, format_bytes

logger = get_logger(__name__)


# ---------------------------------------------------------------------------
# Colour palette
# ---------------------------------------------------------------------------

PALETTE = {
    "bg":        "#0e1117",
    "panel":     "#161b22",
    "border":    "#2a2f3a",
    "text":      "#e2e8f0",
    "muted":     "#8b95a1",
    "accent":    "#c9a84c",   # Gold
    "secondary": "#00d4aa",   # Cyan
    "danger":    "#e05252",
    "success":   "#4caf50",
    "warning":   "#f0a030",
}


def _hex(name: str) -> QColor:
    return QColor(PALETTE[name])


# ---------------------------------------------------------------------------
# Stylesheet
# ---------------------------------------------------------------------------

STYLESHEET = f"""
QMainWindow, QWidget {{
    background-color: {PALETTE['bg']};
    color: {PALETTE['text']};
    font-family: 'Space Mono', 'Courier New', monospace;
    font-size: 12px;
}}

QTabWidget::pane {{
    border: 1px solid {PALETTE['border']};
    background: {PALETTE['panel']};
}}

QTabBar::tab {{
    background: {PALETTE['bg']};
    color: {PALETTE['muted']};
    padding: 8px 20px;
    border: none;
    font-family: 'Bebas Neue', 'Arial Black', sans-serif;
    font-size: 14px;
    letter-spacing: 2px;
}}

QTabBar::tab:selected {{
    color: {PALETTE['accent']};
    border-bottom: 2px solid {PALETTE['accent']};
    background: {PALETTE['panel']};
}}

QPushButton {{
    background: transparent;
    border: 1px solid {PALETTE['border']};
    color: {PALETTE['text']};
    padding: 6px 16px;
    border-radius: 2px;
    font-family: 'Space Mono', monospace;
    letter-spacing: 1px;
}}

QPushButton:hover {{
    border-color: {PALETTE['accent']};
    color: {PALETTE['accent']};
}}

QPushButton#btn_primary {{
    background: {PALETTE['accent']};
    color: {PALETTE['bg']};
    border: none;
    font-weight: bold;
}}

QPushButton#btn_primary:hover {{
    background: #e6c060;
    color: {PALETTE['bg']};
}}

QPushButton#btn_danger {{
    border-color: {PALETTE['danger']};
    color: {PALETTE['danger']};
}}

QSlider::groove:horizontal {{
    height: 3px;
    background: {PALETTE['border']};
    border-radius: 1px;
}}

QSlider::handle:horizontal {{
    background: {PALETTE['accent']};
    width: 14px;
    height: 14px;
    margin: -6px 0;
    border-radius: 7px;
}}

QSlider::sub-page:horizontal {{
    background: {PALETTE['accent']};
    border-radius: 1px;
}}

QListWidget, QTableWidget {{
    background: {PALETTE['bg']};
    border: 1px solid {PALETTE['border']};
    outline: none;
    alternate-background-color: {PALETTE['panel']};
    gridline-color: {PALETTE['border']};
}}

QListWidget::item:selected, QTableWidget::item:selected {{
    background: #1e2535;
    color: {PALETTE['accent']};
}}

QListWidget::item:hover, QTableWidget::item:hover {{
    background: {PALETTE['panel']};
}}

QHeaderView::section {{
    background: {PALETTE['panel']};
    color: {PALETTE['muted']};
    border: none;
    border-bottom: 1px solid {PALETTE['border']};
    padding: 4px 8px;
    font-family: 'Space Mono', monospace;
    font-size: 10px;
    letter-spacing: 1px;
    text-transform: uppercase;
}}

QGroupBox {{
    border: 1px solid {PALETTE['border']};
    border-radius: 2px;
    margin-top: 10px;
    padding-top: 10px;
    color: {PALETTE['muted']};
    font-size: 10px;
    letter-spacing: 2px;
    text-transform: uppercase;
}}

QGroupBox::title {{
    subcontrol-origin: margin;
    left: 8px;
    top: 4px;
}}

QTextEdit, QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox {{
    background: {PALETTE['panel']};
    border: 1px solid {PALETTE['border']};
    color: {PALETTE['text']};
    padding: 4px 8px;
    border-radius: 2px;
    selection-background-color: {PALETTE['accent']};
    selection-color: {PALETTE['bg']};
}}

QComboBox::drop-down {{
    border: none;
    padding-right: 8px;
}}

QProgressBar {{
    background: {PALETTE['panel']};
    border: 1px solid {PALETTE['border']};
    border-radius: 2px;
    text-align: center;
    color: {PALETTE['text']};
    height: 12px;
}}

QProgressBar::chunk {{
    background: {PALETTE['accent']};
    border-radius: 1px;
}}

QScrollBar:vertical {{
    background: {PALETTE['bg']};
    width: 6px;
    border: none;
}}

QScrollBar::handle:vertical {{
    background: {PALETTE['border']};
    border-radius: 3px;
    min-height: 20px;
}}

QFrame[frameShape="4"], QFrame[frameShape="5"] {{
    color: {PALETTE['border']};
}}
"""


# ---------------------------------------------------------------------------
# VU Meter widget
# ---------------------------------------------------------------------------

if QT_AVAILABLE:
    class VUMeter(QWidget):
        """
        Animated dual-channel VU meter.
        Accepts RMS levels (0.0–1.0) and renders a bar graph with peak hold.
        """

        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.setMinimumSize(40, 120)
            self._left = 0.0
            self._right = 0.0
            self._peak_l = 0.0
            self._peak_r = 0.0
            self._peak_hold_frames = 30
            self._peak_l_hold = 0
            self._peak_r_hold = 0
            self._decay = 0.85

        def set_levels(self, left: float, right: float) -> None:
            # Smooth decay
            self._left = max(left, self._left * self._decay)
            self._right = max(right, self._right * self._decay)

            # Peak hold
            if left > self._peak_l:
                self._peak_l = left
                self._peak_l_hold = self._peak_hold_frames
            else:
                if self._peak_l_hold > 0:
                    self._peak_l_hold -= 1
                else:
                    self._peak_l *= 0.95

            if right > self._peak_r:
                self._peak_r = right
                self._peak_r_hold = self._peak_hold_frames
            else:
                if self._peak_r_hold > 0:
                    self._peak_r_hold -= 1
                else:
                    self._peak_r *= 0.95

            self.update()

        def paintEvent(self, event) -> None:
            painter = QPainter(self)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)

            w, h = self.width(), self.height()
            bar_w = (w - 6) // 2
            gap = 2

            self._draw_bar(painter, 2, h, bar_w, self._left, self._peak_l, "L")
            self._draw_bar(painter, bar_w + 4, h, bar_w, self._right, self._peak_r, "R")

        def _draw_bar(self, p: "QPainter", x: int, h: int, w: int,
                      level: float, peak: float, label: str) -> None:
            margin = 16
            bar_h = h - margin
            filled = int(bar_h * min(level, 1.0))

            # Background
            p.fillRect(x, margin, w, bar_h, _hex("panel"))

            # Gradient bar (green → yellow → red)
            for i in range(filled):
                y = h - margin - i
                ratio = i / max(bar_h, 1)
                if ratio < 0.6:
                    color = QColor(76, 175, 80)      # green
                elif ratio < 0.85:
                    color = QColor(240, 160, 48)     # yellow
                else:
                    color = QColor(224, 82, 82)      # red
                p.fillRect(x, y, w, 1, color)

            # Peak indicator
            peak_y = h - margin - int(bar_h * min(peak, 1.0))
            p.fillRect(x, peak_y, w, 2, _hex("accent"))

            # Label
            p.setPen(_hex("muted"))
            p.setFont(QFont("Space Mono", 7))
            p.drawText(x, h - 2, label)

    # -------------------------------------------------------------------------
    # Waveform scope widget
    # -------------------------------------------------------------------------

    class WaveformScope(QWidget):
        """Oscilloscope-style waveform display (rolling buffer)."""

        BUFFER_SIZE = 512

        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.setMinimumHeight(60)
            self._buffer = [0.0] * self.BUFFER_SIZE
            self._pointer = 0

        def push_samples(self, samples: list) -> None:
            for s in samples:
                self._buffer[self._pointer % self.BUFFER_SIZE] = float(s)
                self._pointer += 1
            self.update()

        def paintEvent(self, event) -> None:
            p = QPainter(self)
            p.setRenderHint(QPainter.RenderHint.Antialiasing)
            p.fillRect(self.rect(), _hex("bg"))

            w, h = self.width(), self.height()
            mid = h // 2
            step = w / self.BUFFER_SIZE

            # Draw centre line
            p.setPen(QPen(_hex("border"), 1))
            p.drawLine(0, mid, w, mid)

            # Draw waveform
            pen = QPen(_hex("secondary"), 1)
            p.setPen(pen)

            path = QPainterPath()
            for i in range(self.BUFFER_SIZE):
                idx = (self._pointer + i) % self.BUFFER_SIZE
                sample = self._buffer[idx]
                x = i * step
                y = mid - sample * (mid * 0.9)
                if i == 0:
                    path.moveTo(x, y)
                else:
                    path.lineTo(x, y)

            p.drawPath(path)

    # -------------------------------------------------------------------------
    # Stats panel
    # -------------------------------------------------------------------------

    class StatsPanel(QWidget):
        """Compact real-time stats bar shown at the top of the window."""

        def __init__(self, parent=None) -> None:
            super().__init__(parent)
            self.setFixedHeight(50)
            layout = QHBoxLayout(self)
            layout.setContentsMargins(12, 4, 12, 4)

            def _stat_widget(label: str) -> tuple[QLabel, QLabel]:
                col = QVBoxLayout()
                lbl = QLabel(label)
                lbl.setStyleSheet(f"color: {PALETTE['muted']}; font-size: 9px; letter-spacing: 2px;")
                val = QLabel("—")
                val.setStyleSheet(
                    f"color: {PALETTE['accent']}; font-family: 'Bebas Neue', 'Arial Black'; font-size: 18px; letter-spacing: 1px;"
                )
                col.addWidget(lbl)
                col.addWidget(val)
                col.setSpacing(0)
                inner = QWidget()
                inner.setLayout(col)
                return inner, val

            w_state, self.lbl_state = _stat_widget("STATUS")
            w_listeners, self.lbl_listeners = _stat_widget("LISTENERS")
            w_bw, self.lbl_bw = _stat_widget("BANDWIDTH")
            w_uptime, self.lbl_uptime = _stat_widget("UPTIME")
            w_track, self.lbl_track = _stat_widget("NOW PLAYING")

            sep = QFrame()
            sep.setFrameShape(QFrame.Shape.VLine)
            sep.setStyleSheet(f"color: {PALETTE['border']};")

            for w in (w_state, sep, w_listeners, w_bw, w_uptime, w_track):
                layout.addWidget(w)

            layout.addStretch()
            self.setStyleSheet(f"background: {PALETTE['panel']}; border-bottom: 1px solid {PALETTE['border']};")

        def update_stats(self, stats) -> None:
            self.lbl_state.setText(stats.state.name)
            self.lbl_listeners.setText(str(stats.listener_count))
            self.lbl_bw.setText(f"{stats.bandwidth_kbps:.0f} kbps")
            self.lbl_uptime.setText(format_duration(stats.uptime_seconds))
            self.lbl_track.setText(stats.current_track[:30] or "—")


    # -------------------------------------------------------------------------
    # ON AIR tab
    # -------------------------------------------------------------------------

    class OnAirTab(QWidget):
        def __init__(self, core=None, parent=None) -> None:
            super().__init__(parent)
            self.core = core
            self._build()

        def _build(self) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(20, 20, 20, 20)
            layout.setSpacing(16)

            # — Title ——————————————————————————————————————
            title = QLabel("BROADCAST CONTROL")
            title.setStyleSheet(
                f"font-family: 'Bebas Neue', 'Arial Black'; font-size: 28px; "
                f"letter-spacing: 6px; color: {PALETTE['accent']};"
            )
            layout.addWidget(title)

            # — Top row: VU + waveform + controls —————————————
            top_row = QHBoxLayout()

            # VU meter
            vu_group = QGroupBox("VU METER")
            vu_layout = QHBoxLayout(vu_group)
            self.vu = VUMeter()
            vu_layout.addWidget(self.vu)
            top_row.addWidget(vu_group)

            # Waveform
            wf_group = QGroupBox("WAVEFORM")
            wf_layout = QVBoxLayout(wf_group)
            self.waveform = WaveformScope()
            wf_layout.addWidget(self.waveform)
            top_row.addWidget(wf_group, stretch=3)

            layout.addLayout(top_row)

            # — Controls row ———————————————————————————————
            ctrl_group = QGroupBox("CONTROLS")
            ctrl_layout = QHBoxLayout(ctrl_group)

            self.btn_start = QPushButton("▶  GO LIVE")
            self.btn_start.setObjectName("btn_primary")
            self.btn_start.setFixedHeight(40)
            self.btn_start.clicked.connect(self._on_start)

            self.btn_stop = QPushButton("■  STOP")
            self.btn_stop.setObjectName("btn_danger")
            self.btn_stop.setFixedHeight(40)
            self.btn_stop.clicked.connect(self._on_stop)

            self.btn_pause = QPushButton("⏸  PAUSE")
            self.btn_pause.setFixedHeight(40)
            self.btn_pause.clicked.connect(self._on_pause)

            self.btn_skip = QPushButton("⏭  SKIP TRACK")
            self.btn_skip.setFixedHeight(40)
            self.btn_skip.clicked.connect(self._on_skip)

            for btn in (self.btn_start, self.btn_stop, self.btn_pause, self.btn_skip):
                ctrl_layout.addWidget(btn)

            layout.addWidget(ctrl_group)

            # — Volume slider ——————————————————————————————
            vol_group = QGroupBox("MASTER VOLUME")
            vol_layout = QHBoxLayout(vol_group)
            self.volume_slider = QSlider(Qt.Orientation.Horizontal)
            self.volume_slider.setRange(0, 100)
            self.volume_slider.setValue(80)
            self.lbl_volume = QLabel("80%")
            self.lbl_volume.setFixedWidth(40)
            self.volume_slider.valueChanged.connect(
                lambda v: self.lbl_volume.setText(f"{v}%")
            )
            vol_layout.addWidget(self.volume_slider)
            vol_layout.addWidget(self.lbl_volume)
            layout.addWidget(vol_group)

            # — Status log ————————————————————————————————
            log_group = QGroupBox("BROADCAST LOG")
            log_layout = QVBoxLayout(log_group)
            self.log_view = QTextEdit()
            self.log_view.setReadOnly(True)
            self.log_view.setFixedHeight(120)
            self.log_view.setStyleSheet(
                f"font-family: 'Space Mono', monospace; font-size: 11px; color: {PALETTE['secondary']};"
            )
            log_layout.addWidget(self.log_view)
            layout.addWidget(log_group)

            layout.addStretch()

        def append_log(self, message: str) -> None:
            ts = time.strftime("%H:%M:%S")
            self.log_view.append(f"[{ts}]  {message}")

        def _on_start(self):
            if self.core:
                ok = self.core.start()
                self.append_log("Broadcast started." if ok else "Failed to start.")

        def _on_stop(self):
            if self.core:
                self.core.stop()
                self.append_log("Broadcast stopped.")

        def _on_pause(self):
            if self.core:
                from core import SystemState
                if self.core.state == SystemState.PAUSED:
                    self.core.resume()
                    self.btn_pause.setText("⏸  PAUSE")
                    self.append_log("Resumed.")
                else:
                    self.core.pause()
                    self.btn_pause.setText("▶  RESUME")
                    self.append_log("Paused.")

        def _on_skip(self):
            if self.core:
                self.core.skip_track()
                self.append_log("Skipped to next track.")

    # -------------------------------------------------------------------------
    # Playlist tab
    # -------------------------------------------------------------------------

    class PlaylistTab(QWidget):
        def __init__(self, core=None, parent=None) -> None:
            super().__init__(parent)
            self.core = core
            self._build()

        def _build(self) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(20, 20, 20, 20)
            layout.setSpacing(12)

            title = QLabel("PLAYLIST MANAGER")
            title.setStyleSheet(
                f"font-family: 'Bebas Neue', 'Arial Black'; font-size: 28px; "
                f"letter-spacing: 6px; color: {PALETTE['accent']};"
            )
            layout.addWidget(title)

            # Toolbar
            toolbar = QHBoxLayout()
            self.combo_playlist = QComboBox()
            self.combo_playlist.setMinimumWidth(160)
            self.combo_playlist.currentTextChanged.connect(self._on_playlist_change)

            btn_add = QPushButton("+ ADD FILES")
            btn_add.clicked.connect(self._add_files)
            btn_remove = QPushButton("− REMOVE")
            btn_remove.clicked.connect(self._remove_selected)
            btn_save = QPushButton("⬇ SAVE")
            btn_save.clicked.connect(self._save_playlist)

            for w in (QLabel("PLAYLIST:"), self.combo_playlist, btn_add, btn_remove, btn_save):
                toolbar.addWidget(w)
            toolbar.addStretch()
            layout.addLayout(toolbar)

            # Track list
            self.track_list = QTableWidget()
            self.track_list.setColumnCount(4)
            self.track_list.setHorizontalHeaderLabels(["TITLE", "ARTIST", "DURATION", "SOURCE"])
            self.track_list.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            self.track_list.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
            self.track_list.setAlternatingRowColors(True)
            self.track_list.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
            layout.addWidget(self.track_list)

            # Play history
            hist_group = QGroupBox("RECENT PLAYS")
            hist_layout = QVBoxLayout(hist_group)
            self.history_list = QListWidget()
            self.history_list.setFixedHeight(100)
            hist_layout.addWidget(self.history_list)
            layout.addWidget(hist_group)

        def refresh(self) -> None:
            """Reload track list from PlaylistManager."""
            if not self.core or not self.core.playlist_manager:
                return
            pm = self.core.playlist_manager
            names = pm.list_playlists()
            self.combo_playlist.clear()
            self.combo_playlist.addItems(names)

            pl_name = pm._active_playlist_name
            pl = pm.get_playlist(pl_name)
            if pl is None:
                return

            self.track_list.setRowCount(len(pl._tracks))
            for row, track in enumerate(pl._tracks):
                self.track_list.setItem(row, 0, QTableWidgetItem(track.title))
                self.track_list.setItem(row, 1, QTableWidgetItem(track.artist))
                self.track_list.setItem(row, 2, QTableWidgetItem(format_duration(track.duration_s)))
                self.track_list.setItem(row, 3, QTableWidgetItem(track.source))

            # History
            self.history_list.clear()
            for event in reversed(pm.play_history(limit=20)):
                self.history_list.addItem(f"{event.started_at.strftime('%H:%M')}  {event.track_title}")

        def _on_playlist_change(self, name: str) -> None:
            if self.core and self.core.playlist_manager and name:
                self.core.playlist_manager.switch_playlist(name)
                self.refresh()

        def _add_files(self) -> None:
            paths, _ = QFileDialog.getOpenFileNames(
                self, "Add Audio Files", "",
                "Audio Files (*.mp3 *.wav *.flac *.ogg *.aac *.opus)"
            )
            if not paths or not self.core or not self.core.playlist_manager:
                return
            from audio_input import Track, InputType
            from utils import duration_from_file
            pm = self.core.playlist_manager
            pl = pm.get_playlist(pm._active_playlist_name)
            if pl:
                for path in paths:
                    name = Path(path).stem
                    dur = duration_from_file(path)
                    pl.add_track(Track(title=name, source=path, duration_s=dur))
            self.refresh()

        def _remove_selected(self) -> None:
            rows = sorted(set(i.row() for i in self.track_list.selectedItems()), reverse=True)
            if not self.core or not self.core.playlist_manager:
                return
            pm = self.core.playlist_manager
            pl = pm.get_playlist(pm._active_playlist_name)
            if pl:
                for row in rows:
                    pl.remove_track(row)
            self.refresh()

        def _save_playlist(self) -> None:
            if not self.core or not self.core.playlist_manager:
                return
            name = self.combo_playlist.currentText()
            self.core.playlist_manager.save_playlist(name)


    # -------------------------------------------------------------------------
    # Processing (DSP) tab
    # -------------------------------------------------------------------------

    class ProcessingTab(QWidget):
        def __init__(self, core=None, parent=None) -> None:
            super().__init__(parent)
            self.core = core
            self._build()

        def _build(self) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(20, 20, 20, 20)
            layout.setSpacing(16)

            title = QLabel("AUDIO PROCESSING")
            title.setStyleSheet(
                f"font-family: 'Bebas Neue', 'Arial Black'; font-size: 28px; "
                f"letter-spacing: 6px; color: {PALETTE['accent']};"
            )
            layout.addWidget(title)

            # EQ group
            eq_group = QGroupBox("3-BAND EQUALISER")
            eq_layout = QHBoxLayout(eq_group)

            self.eq_enabled = QCheckBox("ENABLED")
            self.eq_low = self._labelled_slider("LOW", -12, 12, 0)
            self.eq_mid = self._labelled_slider("MID", -12, 12, 0)
            self.eq_high = self._labelled_slider("HIGH", -12, 12, 0)

            eq_layout.addWidget(self.eq_enabled)
            for w in (self.eq_low, self.eq_mid, self.eq_high):
                eq_layout.addWidget(w)
            layout.addWidget(eq_group)

            # Compressor
            comp_group = QGroupBox("COMPRESSOR")
            comp_layout = QHBoxLayout(comp_group)
            self.comp_enabled = QCheckBox("ENABLED")
            self.comp_enabled.setChecked(True)
            self.comp_threshold = self._labelled_slider("THRESHOLD (dB)", -40, 0, -18)
            self.comp_ratio = self._labelled_slider("RATIO", 1, 20, 4)
            comp_layout.addWidget(self.comp_enabled)
            comp_layout.addWidget(self.comp_threshold)
            comp_layout.addWidget(self.comp_ratio)
            layout.addWidget(comp_group)

            # Codec / bitrate
            codec_group = QGroupBox("OUTPUT CODEC")
            codec_layout = QHBoxLayout(codec_group)
            lbl = QLabel("CODEC:")
            self.combo_codec = QComboBox()
            self.combo_codec.addItems(["pcm", "mp3", "opus", "aac"])
            lbl_br = QLabel("BITRATE:")
            self.spin_bitrate = QSpinBox()
            self.spin_bitrate.setRange(32, 320)
            self.spin_bitrate.setValue(128)
            self.spin_bitrate.setSuffix(" kbps")
            btn_apply = QPushButton("APPLY CODEC")
            btn_apply.clicked.connect(self._apply_codec)

            for w in (lbl, self.combo_codec, lbl_br, self.spin_bitrate, btn_apply):
                codec_layout.addWidget(w)
            codec_layout.addStretch()
            layout.addWidget(codec_group)

            # Apply DSP button
            btn_dsp = QPushButton("APPLY DSP SETTINGS")
            btn_dsp.setObjectName("btn_primary")
            btn_dsp.setFixedHeight(36)
            btn_dsp.clicked.connect(self._apply_dsp)
            layout.addWidget(btn_dsp)

            layout.addStretch()

        def _labelled_slider(self, label: str, lo: int, hi: int, val: int) -> QWidget:
            w = QWidget()
            v = QVBoxLayout(w)
            v.setContentsMargins(0, 0, 0, 0)
            lbl = QLabel(label)
            lbl.setStyleSheet(f"color: {PALETTE['muted']}; font-size: 9px; letter-spacing: 1px;")
            sl = QSlider(Qt.Orientation.Vertical)
            sl.setRange(lo, hi)
            sl.setValue(val)
            sl.setFixedHeight(80)
            value_lbl = QLabel(str(val))
            value_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            value_lbl.setStyleSheet(f"color: {PALETTE['accent']};")
            sl.valueChanged.connect(lambda v: value_lbl.setText(str(v)))
            v.addWidget(lbl)
            v.addWidget(sl, alignment=Qt.AlignmentFlag.AlignHCenter)
            v.addWidget(value_lbl)
            # Store slider reference
            w._slider = sl
            return w

        def _apply_codec(self) -> None:
            if self.core and self.core.audio_processor:
                self.core.audio_processor.set_codec(
                    self.combo_codec.currentText(),
                    self.spin_bitrate.value(),
                )

        def _apply_dsp(self) -> None:
            if not self.core or not self.core.audio_processor:
                return
            self.core.audio_processor.update_config(
                eq_enabled=self.eq_enabled.isChecked(),
                eq_low_db=float(self.eq_low._slider.value()),
                eq_mid_db=float(self.eq_mid._slider.value()),
                eq_high_db=float(self.eq_high._slider.value()),
                compressor_enabled=self.comp_enabled.isChecked(),
                comp_threshold_db=float(self.comp_threshold._slider.value()),
                comp_ratio=float(self.comp_ratio._slider.value()),
            )


    # -------------------------------------------------------------------------
    # Streams / Listeners tab
    # -------------------------------------------------------------------------

    class StreamsTab(QWidget):
        def __init__(self, core=None, parent=None) -> None:
            super().__init__(parent)
            self.core = core
            self._build()

        def _build(self) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(20, 20, 20, 20)
            layout.setSpacing(12)

            title = QLabel("STREAMS & LISTENERS")
            title.setStyleSheet(
                f"font-family: 'Bebas Neue', 'Arial Black'; font-size: 28px; "
                f"letter-spacing: 6px; color: {PALETTE['accent']};"
            )
            layout.addWidget(title)

            # Bandwidth bar
            bw_group = QGroupBox("OUTBOUND BANDWIDTH")
            bw_layout = QVBoxLayout(bw_group)
            self.bw_bar = QProgressBar()
            self.bw_bar.setRange(0, 10_000)
            self.bw_bar.setFormat("%v kbps")
            bw_layout.addWidget(self.bw_bar)
            layout.addWidget(bw_group)

            # Active listeners table
            tbl_group = QGroupBox("CONNECTED LISTENERS")
            tbl_layout = QVBoxLayout(tbl_group)
            self.listener_table = QTableWidget()
            self.listener_table.setColumnCount(5)
            self.listener_table.setHorizontalHeaderLabels(
                ["LISTENER ID", "IP", "MOUNT", "CONNECTED", "BYTES SENT"]
            )
            self.listener_table.horizontalHeader().setSectionResizeMode(
                QHeaderView.ResizeMode.Stretch
            )
            self.listener_table.setAlternatingRowColors(True)
            tbl_layout.addWidget(self.listener_table)
            layout.addWidget(tbl_group)

        def refresh(self) -> None:
            if not self.core or not self.core.streaming_server:
                return
            server = self.core.streaming_server
            self.bw_bar.setValue(int(server.current_bandwidth_kbps()))

            profiles = server.listener_profiles()
            self.listener_table.setRowCount(len(profiles))
            for row, p in enumerate(profiles):
                self.listener_table.setItem(row, 0, QTableWidgetItem(p.listener_id[:20]))
                self.listener_table.setItem(row, 1, QTableWidgetItem(p.ip_address))
                self.listener_table.setItem(row, 2, QTableWidgetItem(p.mount_point))
                elapsed = time.monotonic() - p.connected_at
                self.listener_table.setItem(row, 3, QTableWidgetItem(format_duration(elapsed)))
                self.listener_table.setItem(row, 4, QTableWidgetItem(format_bytes(p.bytes_sent)))


    # -------------------------------------------------------------------------
    # Analytics tab
    # -------------------------------------------------------------------------

    class AnalyticsTab(QWidget):
        def __init__(self, core=None, parent=None) -> None:
            super().__init__(parent)
            self.core = core
            self._build()

        def _build(self) -> None:
            layout = QVBoxLayout(self)
            layout.setContentsMargins(20, 20, 20, 20)
            layout.setSpacing(12)

            title = QLabel("ANALYTICS")
            title.setStyleSheet(
                f"font-family: 'Bebas Neue', 'Arial Black'; font-size: 28px; "
                f"letter-spacing: 6px; color: {PALETTE['accent']};"
            )
            layout.addWidget(title)

            # Summary cards row
            cards_row = QHBoxLayout()
            self.card_plays = self._card("TOTAL PLAYS", "0")
            self.card_listeners = self._card("PEAK LISTENERS", "0")
            self.card_revenue = self._card("REVENUE (SATS)", "0")
            self.card_uptime = self._card("TOTAL UPTIME", "0:00")
            for card in (self.card_plays, self.card_listeners, self.card_revenue, self.card_uptime):
                cards_row.addWidget(card)
            layout.addLayout(cards_row)

            # Top tracks list
            top_group = QGroupBox("TOP TRACKS")
            top_layout = QVBoxLayout(top_group)
            self.top_tracks_list = QListWidget()
            top_layout.addWidget(self.top_tracks_list)
            layout.addWidget(top_group, stretch=2)

            btn_export = QPushButton("⬇ EXPORT HISTORY")
            btn_export.clicked.connect(self._export_history)
            layout.addWidget(btn_export)

        def _card(self, label: str, value: str) -> QWidget:
            w = QFrame()
            w.setStyleSheet(
                f"background: {PALETTE['panel']}; border: 1px solid {PALETTE['border']}; border-radius: 2px;"
            )
            v = QVBoxLayout(w)
            lbl = QLabel(label)
            lbl.setStyleSheet(f"color: {PALETTE['muted']}; font-size: 9px; letter-spacing: 2px;")
            val = QLabel(value)
            val.setStyleSheet(
                f"color: {PALETTE['accent']}; font-family: 'Bebas Neue', 'Arial Black'; font-size: 24px;"
            )
            val.setObjectName(f"card_val_{label.replace(' ','_')}")
            v.addWidget(lbl)
            v.addWidget(val)
            v.setSpacing(2)
            return w

        def refresh(self) -> None:
            if not self.core or not self.core.db:
                return
            top = self.core.db.top_tracks(20)
            self.top_tracks_list.clear()
            for t in top:
                self.top_tracks_list.addItem(
                    f"  {t.get('play_count',0):>4}×   {t.get('title','Unknown')}"
                )
            rev = self.core.db.revenue_total()
            # Update revenue card
            for child in self.findChildren(QLabel):
                if child.objectName() == "card_val_REVENUE_(SATS)":
                    child.setText(f"{rev:,}")

        def _export_history(self) -> None:
            if not self.core or not self.core.db:
                return
            path, _ = QFileDialog.getSaveFileName(
                self, "Export Play History", "play_history.json", "JSON (*.json)"
            )
            if path:
                self.core.db.export_play_history(path)
                QMessageBox.information(self, "Export", f"Saved to {path}")


    # -------------------------------------------------------------------------
    # Main window
    # -------------------------------------------------------------------------

    class RadioShackWindow(QMainWindow):
        """
        Main application window — wires together all tab panels and connects
        to the RadioShackCore instance.
        """

        def __init__(self, core=None) -> None:
            super().__init__()
            self.core = core
            self.setWindowTitle("Radio-Shack  ·  Broadcast Control Centre")
            self.setMinimumSize(1100, 700)
            self.resize(1280, 800)
            self.setStyleSheet(STYLESHEET)

            self._build_ui()
            self._connect_core()
            self._start_timers()

        def _build_ui(self) -> None:
            central = QWidget()
            self.setCentralWidget(central)
            root = QVBoxLayout(central)
            root.setContentsMargins(0, 0, 0, 0)
            root.setSpacing(0)

            # Stats bar at top
            self.stats_panel = StatsPanel()
            root.addWidget(self.stats_panel)

            # Tabs
            self.tabs = QTabWidget()
            self.tabs.setTabPosition(QTabWidget.TabPosition.North)

            self.tab_onair = OnAirTab(self.core)
            self.tab_playlist = PlaylistTab(self.core)
            self.tab_streams = StreamsTab(self.core)
            self.tab_processing = ProcessingTab(self.core)
            self.tab_analytics = AnalyticsTab(self.core)

            self.tabs.addTab(self.tab_onair,      "  ON AIR  ")
            self.tabs.addTab(self.tab_playlist,   " PLAYLIST ")
            self.tabs.addTab(self.tab_streams,    "  STREAMS ")
            self.tabs.addTab(self.tab_processing, " PROCESSING ")
            self.tabs.addTab(self.tab_analytics,  " ANALYTICS ")

            root.addWidget(self.tabs)

            # Status bar
            self.statusBar().setStyleSheet(
                f"background: {PALETTE['panel']}; color: {PALETTE['muted']}; font-size: 10px;"
            )
            self.statusBar().showMessage("Radio-Shack ready.  Connect audio sources to begin.")

        def _connect_core(self) -> None:
            if not self.core:
                return
            from core import SystemState

            def _on_state(state: SystemState) -> None:
                self.statusBar().showMessage(f"System state: {state.name}")

            def _on_track(title: str) -> None:
                self.statusBar().showMessage(f"Now playing: {title}")
                self.tab_onair.append_log(f"▶  {title}")

            def _on_stats(stats) -> None:
                self.stats_panel.update_stats(stats)
                # Simulate VU meter with noise when running
                import random
                if stats.state.name == "RUNNING":
                    l = random.uniform(0.3, 0.9)
                    r = random.uniform(0.25, 0.85)
                    self.tab_onair.vu.set_levels(l, r)
                    self.tab_onair.waveform.push_samples(
                        [random.gauss(0, l * 0.3) for _ in range(32)]
                    )

            self.core.on_state_change(_on_state)
            self.core.on_track_change(_on_track)
            self.core.on_stats_update(_on_stats)

        def _start_timers(self) -> None:
            # Refresh tabs every 3 seconds
            self._refresh_timer = QTimer(self)
            self._refresh_timer.timeout.connect(self._periodic_refresh)
            self._refresh_timer.start(3000)

            # Stats push every 500ms
            self._stats_timer = QTimer(self)
            self._stats_timer.timeout.connect(self._push_stats)
            self._stats_timer.start(500)

        def _periodic_refresh(self) -> None:
            tab = self.tabs.currentIndex()
            if tab == 1:
                self.tab_playlist.refresh()
            elif tab == 2:
                self.tab_streams.refresh()
            elif tab == 4:
                self.tab_analytics.refresh()

        def _push_stats(self) -> None:
            if self.core:
                stats = self.core.get_stats()
                self.stats_panel.update_stats(stats)


# ---------------------------------------------------------------------------
# Launch function
# ---------------------------------------------------------------------------

def launch_gui(core=None) -> None:
    """
    Create the Qt application and show the main window.
    Call from main.py with an optional RadioShackCore instance.
    """
    if not QT_AVAILABLE:
        logger.error(
            "No Qt backend found.  Install PyQt6 or PySide6:\n"
            "    pip install PyQt6\n"
            "or\n"
            "    pip install PySide6"
        )
        return

    app = QApplication.instance() or QApplication(sys.argv)
    app.setApplicationName("Radio-Shack")
    app.setOrganizationName("RadioShack")

    window = RadioShackWindow(core=core)
    window.show()

    logger.info("GUI launched (%s).", QT_BACKEND)
    sys.exit(app.exec())
