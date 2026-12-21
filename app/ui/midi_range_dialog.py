"""Dialog to configure MIDI input / control value range for continuous mappings."""

from __future__ import annotations

from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QFormLayout,
    QLabel,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from app.midi import MidiBinding
from app.widgets.stem_fader import STEM_FADER_DB_FLOOR, STEM_FADER_DB_MAX


class MidiRangeDialog(QDialog):
    """Map a MIDI CC span to a fader (dB) or master gain span."""

    def __init__(
        self,
        parent,
        *,
        title: str,
        binding: MidiBinding,
        mode: str,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self._mode = mode

        if binding.has_value_map():
            midi_lo = binding.midi_min
            midi_hi = binding.midi_max
            out_lo = binding.out_min
            out_hi = binding.out_max
        elif mode == "fader_db":
            midi_lo, midi_hi = 0, 127
            out_lo, out_hi = STEM_FADER_DB_FLOOR, STEM_FADER_DB_MAX
        else:
            midi_lo, midi_hi = 0, 127
            out_lo, out_hi = 0.0, 1.0

        hint = QLabel(
            "MIDI values between the input minimum and maximum are mapped linearly "
            "to the control range."
        )
        hint.setWordWrap(True)

        form = QFormLayout()
        self._midi_min = QSpinBox()
        self._midi_min.setRange(0, 126)
        self._midi_min.setValue(int(midi_lo))
        self._midi_max = QSpinBox()
        self._midi_max.setRange(1, 127)
        self._midi_max.setValue(int(midi_hi))
        self._midi_min.valueChanged.connect(self._sync_midi_bounds)
        self._midi_max.valueChanged.connect(self._sync_midi_bounds)

        form.addRow("MIDI from", self._midi_min)
        form.addRow("MIDI to", self._midi_max)

        if mode == "fader_db":
            self._out_min = QDoubleSpinBox()
            self._out_min.setRange(-120.0, 24.0)
            self._out_min.setDecimals(1)
            self._out_min.setSuffix(" dB")
            self._out_min.setValue(float(out_lo))
            self._out_max = QDoubleSpinBox()
            self._out_max.setRange(-120.0, 24.0)
            self._out_max.setDecimals(1)
            self._out_max.setSuffix(" dB")
            self._out_max.setValue(float(out_hi))
            form.addRow("Fader from", self._out_min)
            form.addRow("Fader to", self._out_max)
        else:
            self._out_min = QDoubleSpinBox()
            self._out_min.setRange(0.0, 100.0)
            self._out_min.setDecimals(1)
            self._out_min.setSuffix(" %")
            self._out_min.setValue(float(out_lo) * 100.0)
            self._out_max = QDoubleSpinBox()
            self._out_max.setRange(0.0, 100.0)
            self._out_max.setDecimals(1)
            self._out_max.setSuffix(" %")
            self._out_max.setValue(float(out_hi) * 100.0)
            form.addRow("Volume from", self._out_min)
            form.addRow("Volume to", self._out_max)

        reset = QPushButton("Reset to default mapping")
        reset.clicked.connect(self._reset_defaults)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)

        layout = QVBoxLayout(self)
        layout.addWidget(hint)
        layout.addLayout(form)
        layout.addWidget(reset)
        layout.addWidget(buttons)

    def _sync_midi_bounds(self) -> None:
        if self._midi_min.value() >= self._midi_max.value():
            sender = self.sender()
            if sender is self._midi_min:
                self._midi_max.setValue(min(127, self._midi_min.value() + 1))
            else:
                self._midi_min.setValue(max(0, self._midi_max.value() - 1))

    def _reset_defaults(self) -> None:
        self._midi_min.setValue(0)
        self._midi_max.setValue(127)
        if self._mode == "fader_db":
            self._out_min.setValue(STEM_FADER_DB_FLOOR)
            self._out_max.setValue(STEM_FADER_DB_MAX)
        else:
            self._out_min.setValue(0.0)
            self._out_max.setValue(100.0)

    def wants_default_mapping(self) -> bool:
        if self._mode == "fader_db":
            return (
                self._midi_min.value() == 0
                and self._midi_max.value() == 127
                and abs(self._out_min.value() - STEM_FADER_DB_FLOOR) < 1e-6
                and abs(self._out_max.value() - STEM_FADER_DB_MAX) < 1e-6
            )
        return (
            self._midi_min.value() == 0
            and self._midi_max.value() == 127
            and abs(self._out_min.value()) < 1e-6
            and abs(self._out_max.value() - 100.0) < 1e-6
        )

    def result_map(self) -> tuple[int, int, float, float]:
        if self._mode == "fader_db":
            out_lo = float(self._out_min.value())
            out_hi = float(self._out_max.value())
        else:
            out_lo = float(self._out_min.value()) / 100.0
            out_hi = float(self._out_max.value()) / 100.0
        return (
            int(self._midi_min.value()),
            int(self._midi_max.value()),
            out_lo,
            out_hi,
        )