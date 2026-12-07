"""Compact EQ plus reverb and delay for the track behind a PDF mark."""

from __future__ import annotations

import json

from PyQt6.QtCore import QByteArray, QMimeData, Qt, pyqtSignal
from PyQt6.QtGui import QKeySequence, QShortcut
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
from app.widgets.parametric_eq_view import ParametricEqView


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
        self.value_label.setFixedWidth(44)
        layout.addWidget(self.caption)
        layout.addWidget(self.slider, 1)
        layout.addWidget(self.value_label)
        self.slider.valueChanged.connect(self._on_slider)

    def slider_value(self) -> int:
        return int(self.slider.value())

    def _on_slider(self, _value: int) -> None:
        self.changed.emit()


class TrackEqFxWindow(QMainWindow):
    """Small editor opened beside a PDF mark."""

    eqEdited = pyqtSignal()
    fxEdited = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("trackEqFxWindow")
        self.setWindowTitle("Track EQ")
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setMinimumSize(520, 300)
        self.resize(560, 340)
        self._key = ""
        self._loading = False
        self._fx_page = "reverb"
        self._stored = {
            "reverb": (0.28, 1.8, 0.35, 0.55),
            "delay": (0.22, 380.0, 0.32, 0.62),
        }

        body = QWidget()
        body.setObjectName("trackEqFxBody")
        root = QHBoxLayout(body)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(8)

        self.eq_view = ParametricEqView(EqState(), self, compact=True)
        self.eq_view.setMinimumWidth(280)
        self.eq_view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.eq_view.bandsChanged.connect(self._emit_eq)
        self.eq_view.bypassChanged.connect(lambda _on: self._emit_eq())
        root.addWidget(self.eq_view, 1)

        side = QWidget()
        side.setObjectName("trackEqFxSide")
        side.setFixedWidth(188)
        side_layout = QVBoxLayout(side)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(6)

        self.reverb_btn = self._effect_button("Reverb", self._on_reverb_clicked)
        self.delay_btn = self._effect_button("Delay", self._on_delay_clicked)
        side_layout.addWidget(self.reverb_btn)
        side_layout.addWidget(self.delay_btn)

        self._settings = QWidget()
        settings_layout = QVBoxLayout(self._settings)
        settings_layout.setContentsMargins(0, 4, 0, 0)
        settings_layout.setSpacing(4)
        self.mix_row = _KnobRow("Mix", 0, 100)
        self.time_row = _KnobRow("Time", 2, 80)
        self.feedback_row = _KnobRow("Feedback", 0, 90)
        self.tone_row = _KnobRow("Tone", 0, 100)
        for row in (self.mix_row, self.time_row, self.feedback_row, self.tone_row):
            row.changed.connect(self._on_knob)
            settings_layout.addWidget(row)
        side_layout.addWidget(self._settings)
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
        self._show_page("reverb", commit=False)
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
        self.setWindowTitle(f"EQ — {name}")
        self._loading = True
        try:
            self.eq_view.set_state(EqState.from_dict(eq.to_dict()))
            self._apply_fx(fx)
            self._show_page(self._fx_page, commit=False)
        finally:
            self._loading = False

    def eq_state(self) -> EqState:
        return EqState.from_dict(self.eq_view.state().to_dict())

    def fx_state(self) -> TrackFxState:
        self._stored[self._fx_page] = self._read_visible(self._fx_page)
        reverb = self._stored["reverb"]
        delay = self._stored["delay"]
        return TrackFxState(
            reverb_on=self.reverb_btn.isChecked(),
            reverb_mix=reverb[0],
            reverb_time=reverb[1],
            reverb_feedback=reverb[2],
            reverb_tone=reverb[3],
            delay_on=self.delay_btn.isChecked(),
            delay_mix=delay[0],
            delay_time_ms=delay[1],
            delay_feedback=delay[2],
            delay_tone=delay[3],
        )

    def copy_settings(self) -> None:
        """Copy this track's EQ, reverb, and delay onto the clipboard."""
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
        """Apply copied EQ, reverb, and delay to the track open in this window."""
        payload = self._clipboard_payload()
        if payload is None:
            return
        eq = EqState.from_dict(payload.get("eq") if isinstance(payload.get("eq"), dict) else None)
        fx = TrackFxState.from_dict(payload.get("fx"))
        self._loading = True
        try:
            self.eq_view.set_state(eq)
            self._apply_fx(fx)
            self._show_page(self._fx_page, commit=False)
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

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._refresh_paste_enabled()

    def set_eq_quiet(self, state: EqState) -> None:
        self._loading = True
        try:
            self.eq_view.set_state(EqState.from_dict(state.to_dict()))
        finally:
            self._loading = False

    def _effect_button(self, text: str, slot) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("waveformToolButton")
        button.setCheckable(True)
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.clicked.connect(slot)
        return button

    def _emit_eq(self, *_args) -> None:
        if self._loading:
            return
        self.eqEdited.emit()

    def _emit_fx(self, *_args) -> None:
        if self._loading:
            return
        self.fxEdited.emit()

    def _on_knob(self) -> None:
        self._refresh_unit_labels()
        self._emit_fx()

    def _on_reverb_clicked(self) -> None:
        self._select_effect("reverb", self.reverb_btn)
        self._emit_fx()

    def _on_delay_clicked(self) -> None:
        self._select_effect("delay", self.delay_btn)
        self._emit_fx()

    def _select_effect(self, page: str, button: QPushButton) -> None:
        """Show this effect. A click from the other page keeps it on; a second click bypasses it."""
        if self._fx_page != page:
            if not button.isChecked():
                button.setChecked(True)
            self._show_page(page)

    def _apply_fx(self, fx: TrackFxState) -> None:
        self.reverb_btn.setChecked(bool(fx.reverb_on))
        self.delay_btn.setChecked(bool(fx.delay_on))
        self._stored = {
            "reverb": (
                fx.reverb_mix,
                fx.reverb_time,
                fx.reverb_feedback,
                fx.reverb_tone,
            ),
            "delay": (
                fx.delay_mix,
                fx.delay_time_ms,
                fx.delay_feedback,
                fx.delay_tone,
            ),
        }

    def _show_page(self, page: str, *, commit: bool = True) -> None:
        if page not in ("reverb", "delay"):
            page = "reverb"
        if commit and page != self._fx_page:
            self._stored[self._fx_page] = self._read_visible(self._fx_page)
        self._fx_page = page
        mix, time_value, feedback, tone = self._stored[page]
        rows = (self.mix_row, self.time_row, self.feedback_row, self.tone_row)
        for row in rows:
            row.slider.blockSignals(True)
        if page == "reverb":
            self.time_row.slider.setRange(2, 80)
            self.feedback_row.slider.setRange(0, 90)
            self.mix_row.slider.setValue(int(round(mix * 100)))
            self.time_row.slider.setValue(int(round(time_value * 10)))
            self.feedback_row.slider.setValue(int(round(feedback * 100)))
            self.tone_row.slider.setValue(int(round(tone * 100)))
        else:
            self.time_row.slider.setRange(1, 2000)
            self.feedback_row.slider.setRange(0, 95)
            self.mix_row.slider.setValue(int(round(mix * 100)))
            self.time_row.slider.setValue(int(round(time_value)))
            self.feedback_row.slider.setValue(int(round(feedback * 100)))
            self.tone_row.slider.setValue(int(round(tone * 100)))
        for row in rows:
            row.slider.blockSignals(False)
        self._refresh_unit_labels()

    def _refresh_unit_labels(self) -> None:
        self.mix_row.value_label.setText(f"{self.mix_row.slider_value()}%")
        self.feedback_row.value_label.setText(f"{self.feedback_row.slider_value()}%")
        self.tone_row.value_label.setText(f"{self.tone_row.slider_value()}%")
        if self._fx_page == "reverb":
            self.time_row.value_label.setText(f"{self.time_row.slider_value() / 10:.1f}s")
        else:
            self.time_row.value_label.setText(f"{self.time_row.slider_value()}ms")

    def _read_visible(self, page: str) -> tuple[float, float, float, float]:
        mix = self.mix_row.slider_value() / 100.0
        tone = self.tone_row.slider_value() / 100.0
        if page == "reverb":
            return (
                mix,
                self.time_row.slider_value() / 10.0,
                self.feedback_row.slider_value() / 100.0,
                tone,
            )
        return (
            mix,
            float(self.time_row.slider_value()),
            self.feedback_row.slider_value() / 100.0,
            tone,
        )
