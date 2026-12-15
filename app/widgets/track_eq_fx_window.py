"""Track properties: EQ with spectrum, gain, reverb, and delay."""

from __future__ import annotations

import json

from PyQt6.QtCore import QByteArray, QMimeData, Qt, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QHideEvent, QKeySequence, QShortcut, QShowEvent
from PyQt6.QtWidgets import (
    QApplication,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QPushButton,
    QSizePolicy,
    QSlider,
    QVBoxLayout,
    QWidget,
)

_DSP_CLIPBOARD_MIME = "application/x-simpleaudioplayer-track-dsp"

from app.eq_state import EqState
from app.fx_dsp import TrackFxState
from app.ui.widgets.section_header import SectionHeader
from app.widgets.parametric_eq_view import ParametricEqView
from app.widgets.stem_fader import StemFader, clamp_stem_gain_db


class _KnobRow(QWidget):
    changed = pyqtSignal()

    def __init__(self, caption: str, low: int, high: int, parent=None):
        super().__init__(parent)
        self._low = int(low)
        self._high = int(high)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.caption = QLabel(caption)
        self.caption.setObjectName("pdfFxCaption")
        self.caption.setFixedWidth(62)
        self.slider = QSlider(Qt.Orientation.Horizontal)
        self.slider.setRange(self._low, self._high)
        self.slider.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.value_label = QLabel("")
        self.value_label.setObjectName("pdfFxValue")
        self.value_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        self.value_label.setFixedWidth(48)
        layout.addWidget(self.caption)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.value_label)
        self.slider.valueChanged.connect(self._on_slider)

    def slider_value(self) -> int:
        return int(self.slider.value())

    def set_slider_value(self, value: int) -> None:
        self.slider.blockSignals(True)
        self.slider.setValue(int(value))
        self.slider.blockSignals(False)

    def _on_slider(self, _value: int) -> None:
        self.changed.emit()


class _EffectSection(QWidget):
    """One effect block: enable toggle + Mix / Time / Feedback / Tone."""

    changed = pyqtSignal()

    def __init__(
        self,
        title: str,
        *,
        time_low: int,
        time_high: int,
        feedback_high: int,
        parent=None,
    ):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QHBoxLayout()
        header.setContentsMargins(0, 0, 0, 0)
        header.setSpacing(6)
        self.enable_btn = QPushButton(title)
        self.enable_btn.setObjectName("waveformToolButton")
        self.enable_btn.setCheckable(True)
        self.enable_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.enable_btn.clicked.connect(self._emit)
        header.addWidget(self.enable_btn, 1)
        layout.addLayout(header)

        self.mix_row = _KnobRow("Mix", 0, 100)
        self.time_row = _KnobRow("Time", time_low, time_high)
        self.feedback_row = _KnobRow("Feedback", 0, feedback_high)
        self.tone_row = _KnobRow("Tone", 0, 100)
        for row in (self.mix_row, self.time_row, self.feedback_row, self.tone_row):
            row.changed.connect(self._emit)
            layout.addWidget(row)

        self._time_is_seconds = title.lower().startswith("reverb")
        self._refresh_labels()

    def _emit(self) -> None:
        self._refresh_labels()
        self.changed.emit()

    def _refresh_labels(self) -> None:
        self.mix_row.value_label.setText(f"{self.mix_row.slider_value()}%")
        self.feedback_row.value_label.setText(f"{self.feedback_row.slider_value()}%")
        self.tone_row.value_label.setText(f"{self.tone_row.slider_value()}%")
        if self._time_is_seconds:
            self.time_row.value_label.setText(f"{self.time_row.slider_value() / 10:.1f}s")
        else:
            self.time_row.value_label.setText(f"{self.time_row.slider_value()}ms")

    def set_enabled_fx(self, on: bool) -> None:
        self.enable_btn.setChecked(bool(on))

    def is_enabled_fx(self) -> bool:
        return bool(self.enable_btn.isChecked())

    def set_values(self, mix: float, time_value: float, feedback: float, tone: float) -> None:
        self.mix_row.set_slider_value(int(round(mix * 100)))
        if self._time_is_seconds:
            self.time_row.set_slider_value(int(round(time_value * 10)))
        else:
            self.time_row.set_slider_value(int(round(time_value)))
        self.feedback_row.set_slider_value(int(round(feedback * 100)))
        self.tone_row.set_slider_value(int(round(tone * 100)))
        self._refresh_labels()

    def values(self) -> tuple[float, float, float, float]:
        mix = self.mix_row.slider_value() / 100.0
        tone = self.tone_row.slider_value() / 100.0
        feedback = self.feedback_row.slider_value() / 100.0
        if self._time_is_seconds:
            return mix, self.time_row.slider_value() / 10.0, feedback, tone
        return mix, float(self.time_row.slider_value()), feedback, tone


class TrackEqFxWindow(QMainWindow):
    """Track properties: EQ, gain, reverb, and delay."""

    eqEdited = pyqtSignal()
    fxEdited = pyqtSignal()
    visibilityChanged = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("trackEqFxWindow")
        self.setWindowTitle("Track Properties")
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setMinimumSize(520, 300)
        self.resize(980, 640)
        self._key = ""
        self._loading = False

        body = QWidget()
        body.setObjectName("trackEqFxBody")
        root = QHBoxLayout(body)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(10)

        eq_col = QWidget()
        eq_layout = QVBoxLayout(eq_col)
        eq_layout.setContentsMargins(0, 0, 0, 0)
        eq_layout.setSpacing(6)
        eq_layout.addWidget(SectionHeader("EQUALIZER"))

        eq_row = QWidget()
        eq_row_layout = QHBoxLayout(eq_row)
        eq_row_layout.setContentsMargins(0, 0, 0, 0)
        eq_row_layout.setSpacing(8)

        self.eq_view = ParametricEqView(EqState(), self, compact=False)
        self.eq_view.setMinimumWidth(420)
        self.eq_view.setMinimumHeight(320)
        self.eq_view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.eq_view.bandsChanged.connect(self._emit_eq)
        self.eq_view.bypassChanged.connect(lambda _on: self._emit_eq())
        eq_row_layout.addWidget(self.eq_view, 1)

        self.gain_fader = StemFader(self)
        self.gain_fader.set_caption("GAIN")
        self.gain_fader.slider.setToolTip(
            "Track gain (−60…+10 dB, bottom = −∞) · double-click for 0 dB"
        )
        self.gain_fader.gainChanged.connect(self._on_gain)
        eq_row_layout.addWidget(self.gain_fader, 0)
        eq_layout.addWidget(eq_row, 1)
        root.addWidget(eq_col, 1)

        side = QWidget()
        side.setObjectName("trackEqFxSide")
        side.setFixedWidth(240)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(10)

        side_layout.addWidget(SectionHeader("REVERB"))
        self.reverb = _EffectSection(
            "Reverb", time_low=2, time_high=80, feedback_high=90
        )
        self.reverb.changed.connect(self._emit_fx)
        side_layout.addWidget(self.reverb)

        side_layout.addWidget(SectionHeader("DELAY"))
        self.delay = _EffectSection(
            "Delay", time_low=1, time_high=2000, feedback_high=95
        )
        self.delay.changed.connect(self._emit_fx)
        side_layout.addWidget(self.delay)
        side_layout.addStretch(1)

        actions = QHBoxLayout()
        actions.setContentsMargins(0, 0, 0, 0)
        actions.setSpacing(4)
        self.copy_btn = QPushButton("Copy")
        self.paste_btn = QPushButton("Paste")
        for button, slot in (
            (self.copy_btn, self.copy_settings),
            (self.paste_btn, self.paste_settings),
        ):
            button.setObjectName("waveformToolButton")
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.clicked.connect(slot)
            actions.addWidget(button, 1)
        side_layout.addLayout(actions)
        root.addWidget(side, 0)
        self.setCentralWidget(body)

        QShortcut(QKeySequence.StandardKey.Copy, self, self.copy_settings)
        QShortcut(QKeySequence.StandardKey.Paste, self, self.paste_settings)
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.dataChanged.connect(self._refresh_paste_enabled)
        self._refresh_paste_enabled()

    def track_key(self) -> str:
        return self._key

    def bind_track(self, key: str, title: str, eq: EqState, fx: TrackFxState) -> None:
        self._key = str(key or "")
        name = (title or "").strip() or "Untitled"
        self.setWindowTitle(f"Track — {name}")
        self._loading = True
        try:
            self.eq_view.set_state(EqState.from_dict(eq.to_dict()))
            self._apply_fx(fx)
        finally:
            self._loading = False

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self._refresh_paste_enabled()
        self.visibilityChanged.emit()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self.visibilityChanged.emit()

    def closeEvent(self, event: QCloseEvent) -> None:
        event.accept()
        self.hide()

    def eq_state(self) -> EqState:
        return EqState.from_dict(self.eq_view.state().to_dict())

    def fx_state(self) -> TrackFxState:
        reverb = self.reverb.values()
        delay = self.delay.values()
        return TrackFxState(
            gain_db=clamp_stem_gain_db(self.gain_fader.gain_db()),
            reverb_on=self.reverb.is_enabled_fx(),
            reverb_mix=reverb[0],
            reverb_time=reverb[1],
            reverb_feedback=reverb[2],
            reverb_tone=reverb[3],
            delay_on=self.delay.is_enabled_fx(),
            delay_mix=delay[0],
            delay_time_ms=delay[1],
            delay_feedback=delay[2],
            delay_tone=delay[3],
        )

    def set_spectrum(self, freqs, db) -> None:
        self.eq_view.set_spectrum(freqs, db)

    def copy_settings(self) -> None:
        """Copy this track's EQ, gain, reverb, and delay onto the clipboard."""
        clipboard = QApplication.clipboard()
        if clipboard is None:
            return
        payload = {
            "eq": self.eq_state().to_dict(),
            "fx": self.fx_state().to_dict(),
        }
        data = QMimeData()
        data.setData(_DSP_CLIPBOARD_MIME, QByteArray(json.dumps(payload).encode("utf-8")))
        clipboard.setMimeData(data)
        self._refresh_paste_enabled()

    def paste_settings(self) -> None:
        """Apply copied EQ / FX to the track open in this window."""
        payload = self._clipboard_payload()
        if payload is None:
            return
        eq = EqState.from_dict(payload.get("eq") if isinstance(payload.get("eq"), dict) else None)
        fx = TrackFxState.from_dict(payload.get("fx"))
        self._loading = True
        try:
            self.eq_view.set_state(eq)
            self._apply_fx(fx)
        finally:
            self._loading = False
        self.eqEdited.emit()
        self.fxEdited.emit()

    def _clipboard_payload(self) -> dict | None:
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData() if clipboard is not None else None
        if mime is None or not mime.hasFormat(_DSP_CLIPBOARD_MIME):
            return None
        try:
            raw = bytes(mime.data(_DSP_CLIPBOARD_MIME)).decode("utf-8")
            payload = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError, TypeError, ValueError):
            return None
        if not isinstance(payload, dict):
            return None
        if "eq" not in payload and "fx" not in payload:
            return None
        return payload

    def _refresh_paste_enabled(self) -> None:
        button = getattr(self, "paste_btn", None)
        if button is not None:
            button.setEnabled(self._clipboard_payload() is not None)

    def set_eq_quiet(self, state: EqState) -> None:
        self._loading = True
        try:
            self.eq_view.set_state(EqState.from_dict(state.to_dict()))
        finally:
            self._loading = False

    def _emit_eq(self, *_args) -> None:
        if self._loading:
            return
        self.eqEdited.emit()

    def _emit_fx(self, *_args) -> None:
        if self._loading:
            return
        self.fxEdited.emit()

    def _on_gain(self, _gain_db: float) -> None:
        self._emit_fx()

    def _apply_fx(self, fx: TrackFxState) -> None:
        self.gain_fader.set_gain_db(clamp_stem_gain_db(fx.gain_db))
        self.reverb.set_enabled_fx(bool(fx.reverb_on))
        self.reverb.set_values(
            fx.reverb_mix, fx.reverb_time, fx.reverb_feedback, fx.reverb_tone
        )
        self.delay.set_enabled_fx(bool(fx.delay_on))
        self.delay.set_values(
            fx.delay_mix, fx.delay_time_ms, fx.delay_feedback, fx.delay_tone
        )
