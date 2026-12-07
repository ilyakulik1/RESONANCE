"""Compact Air and Preview transport pinned to the floating PDF window."""

from __future__ import annotations

from PyQt6.QtCore import QPoint, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QColor, QPainter, QPen, QPolygon
from PyQt6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QVBoxLayout,
    QWidget,
)

from app.time_utils import format_time_ms
from app.ui.icon_loader import icon_size, load_icon
from app.ui.tokens import get_token


class _PeakStrip(QWidget):
    """Peaks, playhead, and in/out markers. Drag a marker to edit the range."""

    seekRequested = pyqtSignal(int)
    seekFinished = pyqtSignal(int)
    rangeEdited = pyqtSignal(int, int)
    rangeCommitted = pyqtSignal(int, int)

    _HANDLE_PX = 6
    _MIN_GAP_MS = 100

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedHeight(32)
        self.setMinimumWidth(120)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self._peaks: list | tuple = ()
        self._duration = 0
        self._position = 0
        self._range_start = 0
        self._range_end = 0
        self._drag: str | None = None

    def set_peaks(self, peaks) -> None:
        data = peaks if peaks else ()
        if data is self._peaks:
            return
        self._peaks = data
        self.update()

    def set_transport(self, position_ms: int, duration_ms: int) -> None:
        position = max(0, int(position_ms))
        duration = max(0, int(duration_ms))
        if self._drag == "seek":
            if duration != self._duration:
                self._duration = duration
                self.update()
            return
        if position == self._position and duration == self._duration:
            return
        self._position = position
        self._duration = duration
        self.update()

    def set_range(self, start_ms: int, end_ms: int) -> None:
        if self._drag in ("in", "out"):
            return
        start = max(0, int(start_ms))
        end = max(0, int(end_ms))
        if start == self._range_start and end == self._range_end:
            return
        self._range_start = start
        self._range_end = end
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        rect = self.rect()
        painter.fillRect(rect, QColor(get_token("colors.bg_black", "#121316")))
        mid = rect.center().y()
        peaks = self._peaks
        count = len(peaks) if peaks is not None else 0
        width = max(1, rect.width())
        start_ms, end_ms = self._bounds()
        start_x = self._x_for(start_ms) if self._duration > 0 else 0
        end_x = self._x_for(end_ms) if self._duration > 0 else width - 1
        inside = QColor("#d5d7dc")
        outside = QColor(213, 215, 220, 70)
        if count > 0:
            half = max(1.0, (rect.height() - 6) / 2.0)
            for x in range(width):
                sample = peaks[min(count - 1, int(x * count / width))]
                try:
                    amp = abs(float(sample))
                except (TypeError, ValueError):
                    amp = 0.0
                if amp > 1.0:
                    amp = 1.0
                height = amp * half
                painter.setPen(QPen(inside if start_x <= x <= end_x else outside, 1))
                painter.drawLine(x, int(mid - height), x, int(mid + height))
        else:
            painter.setPen(QPen(QColor(get_token("colors.border", "#2c2e33")), 1))
            painter.drawLine(0, mid, width, mid)
        if self._duration > 0:
            play_x = self._x_for(self._position)
            painter.setPen(QPen(QColor(get_token("colors.accent", "#3ec4d0")), 1))
            painter.drawLine(play_x, 1, play_x, rect.height() - 2)
            marker = QColor(get_token("colors.marker_white", "#d9d9d9"))
            self._draw_handle(painter, start_x, marker)
            self._draw_handle(painter, end_x, marker)
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._duration > 0:
            handle = self._handle_at(event.position().x())
            if handle is not None:
                self._drag = handle
            else:
                start_ms, end_ms = self._bounds()
                ms = self._ms_for(event.position().x())
                if start_ms <= ms <= end_ms:
                    self._drag = "seek"
                    self._place_playhead(event.position().x())
            if self._drag:
                self.grabMouse()
            self._update_cursor(event.position().x())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag and event.buttons() & Qt.MouseButton.LeftButton:
            if self._drag == "seek":
                self._place_playhead(event.position().x())
            else:
                self._drag_handle(event.position().x())
            event.accept()
            return
        self._update_cursor(event.position().x())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag:
            if self.mouseGrabber() is self:
                self.releaseMouse()
            kind = self._drag
            if kind == "seek":
                released = self._place_playhead(event.position().x())
                self._drag = None
                if released is not None:
                    self.seekFinished.emit(released)
            else:
                self._drag_handle(event.position().x())
                self._drag = None
                start_ms, end_ms = self._bounds()
                self.rangeCommitted.emit(start_ms, end_ms)
            self._update_cursor(event.position().x())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _bounds(self) -> tuple[int, int]:
        duration = self._duration
        if duration <= 0:
            return 0, 0
        start = max(0, min(self._range_start, duration))
        end = self._range_end if self._range_end > 0 else duration
        end = max(start, min(end, duration))
        return start, end

    def _x_for(self, ms: int) -> int:
        width = max(1, self.width() - 1)
        fraction = max(0.0, min(1.0, float(ms) / float(self._duration)))
        return int(fraction * width)

    def _ms_for(self, x: float) -> int:
        width = max(1, self.width() - 1)
        fraction = max(0.0, min(1.0, float(x) / width))
        return int(fraction * self._duration)

    def _handle_at(self, x: float) -> str | None:
        if self._duration <= 0:
            return None
        start_ms, end_ms = self._bounds()
        start_x = self._x_for(start_ms)
        end_x = self._x_for(end_ms)
        start_dist = abs(float(x) - start_x)
        end_dist = abs(float(x) - end_x)
        if start_dist <= self._HANDLE_PX and start_dist <= end_dist:
            return "in"
        if end_dist <= self._HANDLE_PX:
            return "out"
        return None

    def _draw_handle(self, painter: QPainter, x: int, color: QColor) -> None:
        painter.setPen(QPen(color, 2))
        painter.drawLine(x, 1, x, self.height() - 2)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawPolygon(
            QPolygon(
                [
                    QPoint(x - 4, 1),
                    QPoint(x + 4, 1),
                    QPoint(x, 8),
                ]
            )
        )

    def _drag_handle(self, x: float) -> None:
        if self._duration <= self._MIN_GAP_MS:
            return
        ms = self._ms_for(x)
        start_ms, end_ms = self._bounds()
        if self._drag == "in":
            start_ms = max(0, min(ms, end_ms - self._MIN_GAP_MS))
        elif self._drag == "out":
            end_ms = max(start_ms + self._MIN_GAP_MS, min(ms, self._duration))
        else:
            return
        self._range_start = start_ms
        self._range_end = end_ms
        self.update()
        self.rangeEdited.emit(start_ms, end_ms)

    def _place_playhead(self, x: float) -> int | None:
        if self._duration <= 0:
            return None
        start_ms, end_ms = self._bounds()
        ms = max(start_ms, min(self._ms_for(x), end_ms))
        if ms != self._position:
            self._position = ms
            self.update()
        return ms

    def _update_cursor(self, x: float) -> None:
        if self._drag in ("in", "out") or self._handle_at(x) is not None:
            self.setCursor(Qt.CursorShape.SizeHorCursor)
        elif self._duration > 0:
            self.setCursor(Qt.CursorShape.PointingHandCursor)
        else:
            self.setCursor(Qt.CursorShape.ArrowCursor)


class _DeckRow(QWidget):
    def __init__(self, role: str, play, pause, stop, parent=None):
        super().__init__(parent)
        self.role = role
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(3)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.role_label = QLabel(role)
        self.role_label.setObjectName("pdfDeckRole")
        self.title = QLabel("—")
        self.title.setObjectName("pdfDeckTitle")
        self.title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.time = QLabel("--:-- / --:--")
        self.time.setObjectName("pdfDeckTime")
        header.addWidget(self.role_label, 0)
        header.addWidget(self.title, 1)
        header.addWidget(self.time, 0)
        root.addLayout(header)

        controls = QHBoxLayout()
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(4)
        self.play_btn = self._icon_button("play", f"{role} play", play)
        self.pause_btn = self._icon_button("pause", f"{role} pause", pause)
        self.stop_btn = self._icon_button("stop", f"{role} stop", stop)
        controls.addWidget(self.play_btn)
        controls.addWidget(self.pause_btn)
        controls.addWidget(self.stop_btn)
        controls.addStretch(1)
        root.addLayout(controls)

        self.strip = _PeakStrip(self)
        root.addWidget(self.strip)

    def _icon_button(self, name: str, tip: str, slot) -> QPushButton:
        button = QPushButton()
        button.setObjectName("waveformToolButton")
        button.setToolTip(tip)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setIcon(load_icon(self, name, 14))
        button.setIconSize(icon_size(14))
        button.setFixedSize(28, 22)
        button.clicked.connect(slot)
        return button

    def set_title(self, text: str) -> None:
        shown = (text or "").strip() or "—"
        if self.title.text() != shown:
            self.title.setText(shown)
            self.title.setToolTip(shown)

    def set_times(self, position_ms: int, duration_ms: int) -> None:
        label = f"{format_time_ms(position_ms)} / {format_time_ms(duration_ms)}"
        if self.time.text() != label:
            self.time.setText(label)


class PdfDeckOverlay(QFrame):
    """Air and Preview monitors. They drive the existing players."""

    def __init__(self, player, parent=None):
        super().__init__(parent)
        self._player = player
        self.setObjectName("pdfDeckOverlay")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFixedWidth(300)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        self.air = _DeckRow("AIR", self._air_play, self._air_pause, self._air_stop, self)
        self.preview = _DeckRow(
            "PREVIEW",
            self._preview_play,
            self._preview_pause,
            self._preview_stop,
            self,
        )
        self.air.strip.seekFinished.connect(self._air_play_after_seek)
        self.preview.strip.seekFinished.connect(self._preview_play_after_seek)
        self.air.strip.rangeEdited.connect(lambda start, end: self._apply_range("air", start, end, False))
        self.air.strip.rangeCommitted.connect(
            lambda start, end: self._apply_range("air", start, end, True)
        )
        self.preview.strip.rangeEdited.connect(
            lambda start, end: self._apply_range("preview", start, end, False)
        )
        self.preview.strip.rangeCommitted.connect(
            lambda start, end: self._apply_range("preview", start, end, True)
        )
        root.addWidget(self.air)
        root.addWidget(self.preview)

        self._timer = QTimer(self)
        self._timer.setInterval(80)
        self._timer.timeout.connect(self.sync)
        self._air_peaks = None
        self._preview_peaks = None

    def set_active(self, active: bool) -> None:
        if active:
            self.sync()
            self._timer.start()
        else:
            self._timer.stop()

    def sync(self) -> None:
        player = self._player
        if player is None:
            return
        self._sync_air(player)
        self._sync_preview(player)

    def _sync_air(self, player) -> None:
        media = getattr(player, "player", None)
        waveform = getattr(player, "waveform", None)
        title = ""
        label = getattr(player, "track_info", None)
        if label is not None:
            title = label.text()
        position = int(media.position()) if media is not None else 0
        duration = int(media.duration()) if media is not None else 0
        if duration <= 0 and waveform is not None:
            duration = int(getattr(waveform, "duration", 0) or 0)
        self.air.set_title(title)
        self.air.set_times(position, duration)
        peaks = getattr(waveform, "waveform_data", None) if waveform is not None else None
        if peaks is not self._air_peaks:
            self._air_peaks = peaks
            self.air.strip.set_peaks(peaks)
        self.air.strip.set_transport(position, duration)
        if waveform is not None:
            self.air.strip.set_range(
                int(getattr(waveform, "range_start_ms", 0) or 0),
                int(getattr(waveform, "range_end_ms", 0) or 0),
            )

    def _sync_preview(self, player) -> None:
        media = getattr(player, "_preview_player", None)
        waveform = getattr(player, "preview_waveform", None)
        title = ""
        label = getattr(player, "preview_track_info", None)
        if label is not None:
            title = label.text()
        position = int(media.position()) if media is not None else 0
        duration = int(media.duration()) if media is not None else 0
        if duration <= 0 and waveform is not None:
            duration = int(getattr(waveform, "duration", 0) or 0)
        self.preview.set_title(title)
        self.preview.set_times(position, duration)
        peaks = getattr(waveform, "waveform_data", None) if waveform is not None else None
        if peaks is not self._preview_peaks:
            self._preview_peaks = peaks
            self.preview.strip.set_peaks(peaks)
        self.preview.strip.set_transport(position, duration)
        if waveform is not None:
            self.preview.strip.set_range(
                int(getattr(waveform, "range_start_ms", 0) or 0),
                int(getattr(waveform, "range_end_ms", 0) or 0),
            )

    def _air_play(self) -> None:
        toggle = getattr(self._player, "toggle_play", None)
        if callable(toggle):
            toggle()

    def _air_pause(self) -> None:
        pause = getattr(self._player, "pause", None)
        if callable(pause):
            pause()

    def _air_stop(self) -> None:
        stop = getattr(self._player, "stop", None)
        if callable(stop):
            stop()

    def _preview_play(self) -> None:
        play = getattr(self._player, "preview_play", None)
        if callable(play):
            play()

    def _preview_pause(self) -> None:
        pause = getattr(self._player, "preview_pause", None)
        if callable(pause):
            pause()

    def _preview_stop(self) -> None:
        stop = getattr(self._player, "preview_stop", None)
        if callable(stop):
            stop()

    def _air_play_after_seek(self, position_ms: int) -> None:
        play = getattr(self._player, "scrub_release_air", None)
        if callable(play):
            play(int(position_ms))

    def _preview_play_after_seek(self, position_ms: int) -> None:
        play = getattr(self._player, "scrub_release_preview", None)
        if callable(play):
            play(int(position_ms))

    def _apply_range(self, deck: str, start_ms: int, end_ms: int, commit: bool) -> None:
        player = self._player
        if player is None:
            return
        waveform = getattr(player, "waveform" if deck == "air" else "preview_waveform", None)
        if waveform is None:
            return
        duration = int(getattr(waveform, "duration", 0) or 0)
        if duration <= 0:
            return
        gap = int(getattr(waveform, "MIN_GAP_MS", 100) or 100)
        start = max(0, min(int(start_ms), max(0, duration - gap)))
        end = max(start + gap, min(int(end_ms), duration))
        waveform.range_start_ms = start
        waveform.range_end_ms = end
        clamp = getattr(waveform, "_clamp_fades", None)
        if callable(clamp):
            clamp()
        waveform.update()
        if commit:
            waveform.rangeChanged.emit(int(waveform.range_start_ms), int(waveform.range_end_ms))
