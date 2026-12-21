"""MIDI input hub: listen on all ports and bind CCs / notes (MIDI Learn)."""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Literal

from PyQt6.QtCore import QObject, QTimer, pyqtSignal

try:
    import rtmidi
except ImportError:
    rtmidi = None  # type: ignore[assignment]

VIRTUAL_PORT_NAME = "RESONANCE"
TARGET_MASTER_VOLUME = "master_volume"
TARGET_ON_AIR = "on_air"
TARGET_STOP = "stop"
TARGET_FADE_SEQ = "fade_seq"
TARGET_FADE_XFADE = "fade_xfade"
TARGET_FADE_HCUT = "fade_hcut"
TARGET_FADE_PRESET_PREV = "fade_preset_prev"
TARGET_FADE_PRESET_NEXT = "fade_preset_next"
TARGET_PDF_CUE_PREV = "pdf_cue_prev"
TARGET_PDF_CUE_NEXT = "pdf_cue_next"
TARGET_MIXER_FADER_MASTER = "mixer_fader_master"
TARGET_MIXER_FADER_PREFIX = "mixer_fader_"


def mixer_fader_target(channel_id: str) -> str:
    return f"{TARGET_MIXER_FADER_PREFIX}{channel_id}"


def is_mixer_fader_target(target: str) -> bool:
    return (
        target == TARGET_MIXER_FADER_MASTER
        or target == TARGET_MASTER_VOLUME
        or (
            target.startswith(TARGET_MIXER_FADER_PREFIX)
            and len(target) > len(TARGET_MIXER_FADER_PREFIX)
        )
    )
FADE_MODE_TAKE_TARGETS = {
    TARGET_FADE_SEQ: "sequential",
    TARGET_FADE_XFADE: "crossfade",
    TARGET_FADE_HCUT: "high_cut",
}
BUTTON_TARGETS = frozenset(
    {
        TARGET_ON_AIR,
        TARGET_STOP,
        TARGET_FADE_SEQ,
        TARGET_FADE_XFADE,
        TARGET_FADE_HCUT,
        TARGET_FADE_PRESET_PREV,
        TARGET_FADE_PRESET_NEXT,
        TARGET_PDF_CUE_PREV,
        TARGET_PDF_CUE_NEXT,
    }
)
_LEARN_TIMEOUT_MS = 12000
_SCAN_MS = 2000

MidiKind = Literal["cc", "note"]


def _clamp_midi(value: int) -> int:
    return max(0, min(127, int(value)))


def map_midi_to_fader_db(binding: MidiBinding, value: int) -> float:
    """Map a MIDI value to mixer fader gain in dB."""
    from app.widgets.stem_fader import (
        STEM_FADER_DB_FLOOR,
        STEM_FADER_DB_MAX,
        STEM_FADER_DB_MUTE,
    )

    v = _clamp_midi(value)
    if binding.out_min is None or binding.out_max is None:
        if v <= 0:
            return STEM_FADER_DB_MUTE
        ratio = v / 127.0
        return STEM_FADER_DB_FLOOR + ratio * (STEM_FADER_DB_MAX - STEM_FADER_DB_FLOOR)

    lo_m = _clamp_midi(binding.midi_min)
    hi_m = _clamp_midi(binding.midi_max)
    if hi_m <= lo_m:
        hi_m = min(127, lo_m + 1)
    t = (max(lo_m, min(hi_m, v)) - lo_m) / float(hi_m - lo_m)
    out = float(binding.out_min) + t * (float(binding.out_max) - float(binding.out_min))
    return max(STEM_FADER_DB_MUTE, min(STEM_FADER_DB_MAX, out))


def map_midi_to_master_linear(binding: MidiBinding, value: int) -> float:
    """Map a MIDI value to master gain (0…1 linear)."""
    v = _clamp_midi(value)
    if binding.out_min is None or binding.out_max is None:
        return max(0.0, min(1.0, v / 127.0))

    lo_m = _clamp_midi(binding.midi_min)
    hi_m = _clamp_midi(binding.midi_max)
    if hi_m <= lo_m:
        hi_m = min(127, lo_m + 1)
    t = (max(lo_m, min(hi_m, v)) - lo_m) / float(hi_m - lo_m)
    out = float(binding.out_min) + t * (float(binding.out_max) - float(binding.out_min))
    return max(0.0, min(1.0, out))


@dataclass(frozen=True)
class MidiBinding:
    channel: int  # 0–15
    number: int  # CC 0–127 or note 0–127
    kind: MidiKind = "cc"
    midi_min: int = 0
    midi_max: int = 127
    out_min: float | None = None
    out_max: float | None = None

    def has_value_map(self) -> bool:
        return self.out_min is not None and self.out_max is not None

    def to_dict(self) -> dict:
        data: dict = {"channel": int(self.channel), "kind": self.kind}
        if self.kind == "note":
            data["note"] = int(self.number)
        else:
            data["cc"] = int(self.number)
        if self.has_value_map():
            data["midi_min"] = int(self.midi_min)
            data["midi_max"] = int(self.midi_max)
            data["out_min"] = float(self.out_min)  # type: ignore[arg-type]
            data["out_max"] = float(self.out_max)  # type: ignore[arg-type]
        return data

    @classmethod
    def from_dict(cls, data: object) -> MidiBinding | None:
        if not isinstance(data, dict):
            return None
        try:
            channel = int(data.get("channel"))
        except (TypeError, ValueError):
            return None
        if not (0 <= channel <= 15):
            return None
        kind_raw = data.get("kind", "cc")
        kind: MidiKind = "note" if kind_raw == "note" else "cc"
        key = "note" if kind == "note" else "cc"
        try:
            number = int(data.get(key))
        except (TypeError, ValueError):
            return None
        if not (0 <= number <= 127):
            return None
        out_min: float | None = None
        out_max: float | None = None
        if "out_min" in data and "out_max" in data:
            try:
                out_min = float(data.get("out_min"))
                out_max = float(data.get("out_max"))
            except (TypeError, ValueError):
                out_min = out_max = None
        midi_min = 0
        midi_max = 127
        if out_min is not None and out_max is not None:
            try:
                midi_min = int(data.get("midi_min", 0))
                midi_max = int(data.get("midi_max", 127))
            except (TypeError, ValueError):
                midi_min, midi_max = 0, 127
            midi_min = _clamp_midi(midi_min)
            midi_max = _clamp_midi(midi_max)
            if midi_max <= midi_min:
                midi_max = min(127, midi_min + 1)
        return cls(
            channel=channel,
            number=number,
            kind=kind,
            midi_min=midi_min,
            midi_max=midi_max,
            out_min=out_min,
            out_max=out_max,
        )

    @property
    def cc(self) -> int:
        """Backward-compatible alias used by master volume handler."""
        return self.number

    def label(
        self,
        *,
        value_kind: Literal["fader_db", "master_linear", "plain"] = "plain",
    ) -> str:
        if self.kind == "note":
            base = f"Note {self.number} · ch {self.channel + 1}"
        else:
            base = f"CC {self.number} · ch {self.channel + 1}"
        if not self.has_value_map():
            return base
        lo = float(self.out_min)  # type: ignore[arg-type]
        hi = float(self.out_max)  # type: ignore[arg-type]
        if value_kind == "master_linear":
            lo *= 100.0
            hi *= 100.0
            span = f"{lo:g}…{hi:g} %"
        elif value_kind == "fader_db":
            span = f"{lo:g}…{hi:g} dB"
        else:
            span = f"{lo:g}…{hi:g}"
        return f"{base} · MIDI {self.midi_min}–{self.midi_max} → {span}"


# Backward-compatible alias
MidiCcBinding = MidiBinding


def midi_available() -> bool:
    return rtmidi is not None


_coremidi_ok: bool | None = None


def coremidi_client_available() -> bool:
    """True when CoreMIDI accepts a client.

    ``rtmidi`` throws ``RtMidiError`` out of a non-throwing C++ frame when
    ``MIDIClientCreate`` fails (status -304), which aborts the process. Probe
    with CoreMIDI directly and skip MIDI instead of calling into rtmidi.
    """
    global _coremidi_ok
    if _coremidi_ok is not None:
        return _coremidi_ok
    if not midi_available():
        _coremidi_ok = False
        return False
    try:
        import ctypes

        cf = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
        )
        midi = ctypes.cdll.LoadLibrary(
            "/System/Library/Frameworks/CoreMIDI.framework/CoreMIDI"
        )
        cf.CFStringCreateWithCString.restype = ctypes.c_void_p
        cf.CFStringCreateWithCString.argtypes = [
            ctypes.c_void_p,
            ctypes.c_char_p,
            ctypes.c_uint32,
        ]
        cf.CFRelease.argtypes = [ctypes.c_void_p]
        midi.MIDIClientCreate.restype = ctypes.c_int32
        midi.MIDIClientCreate.argtypes = [
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_uint32),
        ]
        midi.MIDIClientDispose.restype = ctypes.c_int32
        midi.MIDIClientDispose.argtypes = [ctypes.c_uint32]
        # Same default name RtMidi uses, so a refusal matches what MidiIn() would hit.
        name = cf.CFStringCreateWithCString(None, b"RtMidi Input Client", 0x0600)
        client = ctypes.c_uint32(0)
        status = int(midi.MIDIClientCreate(name, None, None, ctypes.byref(client)))
        if name:
            cf.CFRelease(name)
        if status == 0 and client.value:
            midi.MIDIClientDispose(client)
            _coremidi_ok = True
        else:
            print(f"MIDI input unavailable (CoreMIDI status {status}).")
            _coremidi_ok = False
    except Exception as exc:
        print(f"MIDI input unavailable ({exc}).")
        _coremidi_ok = False
    return _coremidi_ok


class MidiHub(QObject):
    """Opens every MIDI input (plus a virtual port) and routes MIDI controls."""

    ccReceived = pyqtSignal(int, int, int)  # channel, cc, value 0–127
    noteReceived = pyqtSignal(int, int, int)  # channel, note, velocity 0–127
    learnChanged = pyqtSignal(str)  # target id, or "" when idle
    bindingChanged = pyqtSignal(str)  # target id
    buttonTriggered = pyqtSignal(str)  # on_air / stop / fade takes / fade presets

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._bindings: dict[str, MidiBinding] = {}
        self._button_down: dict[str, bool] = {}
        self._learn_target: str = ""
        self._ports: dict[str, object] = {}
        self._virtual = None
        self._alive = False
        self._scan_timer = QTimer(self)
        self._scan_timer.setInterval(_SCAN_MS)
        self._scan_timer.timeout.connect(self._scan_ports)
        self._learn_timer = QTimer(self)
        self._learn_timer.setSingleShot(True)
        self._learn_timer.timeout.connect(self.cancel_learn)
        self.ccReceived.connect(self.handle_cc)
        self.noteReceived.connect(self.handle_note)

    def start(self) -> None:
        if self._alive:
            return
        if not coremidi_client_available():
            return
        self._alive = True
        self._open_virtual()
        self._scan_ports()
        self._scan_timer.start()

    def shutdown(self) -> None:
        self._alive = False
        self._scan_timer.stop()
        self._learn_timer.stop()
        self._learn_target = ""
        for port in list(self._ports.values()):
            self._close_port(port)
        self._ports.clear()
        if self._virtual is not None:
            self._close_port(self._virtual)
            self._virtual = None

    def binding_for(self, target: str) -> MidiBinding | None:
        return self._bindings.get(target)

    @property
    def learn_target(self) -> str:
        return self._learn_target

    def refresh(self) -> None:
        self._scan_ports()

    def bindings_to_dict(self) -> dict[str, dict]:
        return {key: binding.to_dict() for key, binding in self._bindings.items()}

    def set_bindings(self, data: object) -> None:
        self._bindings.clear()
        if not isinstance(data, dict):
            return
        for key, raw in data.items():
            binding = MidiBinding.from_dict(raw)
            if binding is not None:
                self._bindings[str(key)] = binding

    def start_learn(self, target: str) -> bool:
        if not midi_available():
            return False
        if not self._alive:
            self.start()
        self._learn_target = target
        self._learn_timer.start(_LEARN_TIMEOUT_MS)
        self.learnChanged.emit(target)
        return True

    def cancel_learn(self) -> None:
        if not self._learn_target:
            return
        self._learn_target = ""
        self._learn_timer.stop()
        self.learnChanged.emit("")

    def clear_binding(self, target: str) -> None:
        self.cancel_learn()
        if target in self._bindings:
            del self._bindings[target]
            self.bindingChanged.emit(target)

    def set_binding_value_map(
        self,
        target: str,
        *,
        midi_min: int,
        midi_max: int,
        out_min: float,
        out_max: float,
    ) -> bool:
        binding = self._bindings.get(target)
        if binding is None:
            return False
        lo_m = _clamp_midi(midi_min)
        hi_m = _clamp_midi(midi_max)
        if hi_m <= lo_m:
            hi_m = min(127, lo_m + 1)
        self._bindings[target] = replace(
            binding,
            midi_min=lo_m,
            midi_max=hi_m,
            out_min=float(out_min),
            out_max=float(out_max),
        )
        self.bindingChanged.emit(target)
        return True

    def clear_binding_value_map(self, target: str) -> bool:
        binding = self._bindings.get(target)
        if binding is None or not binding.has_value_map():
            return False
        self._bindings[target] = replace(
            binding,
            midi_min=0,
            midi_max=127,
            out_min=None,
            out_max=None,
        )
        self.bindingChanged.emit(target)
        return True

    def _finish_learn(self, binding: MidiBinding) -> None:
        target = self._learn_target
        if not target:
            return
        self._bindings[target] = binding
        self._learn_target = ""
        self._learn_timer.stop()
        self.learnChanged.emit("")
        self.bindingChanged.emit(target)

    def _dispatch_button(self, target: str, pressed: bool) -> None:
        was_pressed = self._button_down.get(target, False)
        if pressed and not was_pressed:
            self.buttonTriggered.emit(target)
        self._button_down[target] = pressed

    def handle_cc(self, channel: int, cc: int, value: int) -> None:
        """Main-thread CC handler."""
        if self._learn_target:
            target = self._learn_target
            if target in BUTTON_TARGETS or is_mixer_fader_target(target):
                self._finish_learn(MidiBinding(channel=channel, number=cc, kind="cc"))
            return

        for target in BUTTON_TARGETS:
            binding = self._bindings.get(target)
            if (
                binding is None
                or binding.kind != "cc"
                or binding.channel != channel
                or binding.number != cc
            ):
                continue
            self._dispatch_button(target, int(value) > 0)

    def handle_note(self, channel: int, note: int, velocity: int) -> None:
        """Main-thread note handler."""
        if self._learn_target in BUTTON_TARGETS:
            self._finish_learn(MidiBinding(channel=channel, number=note, kind="note"))
            return

        for target in BUTTON_TARGETS:
            binding = self._bindings.get(target)
            if (
                binding is None
                or binding.kind != "note"
                or binding.channel != channel
                or binding.number != note
            ):
                continue
            self._dispatch_button(target, int(velocity) > 0)

    def _open_virtual(self) -> None:
        if not midi_available() or not self._alive or self._virtual is not None:
            return
        try:
            port = rtmidi.MidiIn()
            port.ignore_types(sysex=True, timing=True, active_sense=True)
            port.open_virtual_port(VIRTUAL_PORT_NAME)
            port.set_callback(self._on_rtmidi)
            self._virtual = port
        except Exception:
            self._virtual = None

    def _scan_ports(self) -> None:
        if not midi_available() or not self._alive:
            return
        names = self._list_port_names()
        wanted = {name for name in names if name and VIRTUAL_PORT_NAME not in name}
        for name in list(self._ports):
            if name not in wanted:
                self._close_port(self._ports.pop(name))
        for name in wanted:
            if name not in self._ports:
                opened = self._open_named_port(name)
                if opened is not None:
                    self._ports[name] = opened

    def _list_port_names(self) -> list[str]:
        if not self._alive:
            return []
        probe = None
        try:
            probe = rtmidi.MidiIn()
            return [probe.get_port_name(i) for i in range(probe.get_port_count())]
        except Exception:
            return []
        finally:
            if probe is not None:
                self._close_port(probe)

    def _open_named_port(self, name: str):
        if not self._alive:
            return None
        probe = None
        try:
            probe = rtmidi.MidiIn()
            index = None
            for i in range(probe.get_port_count()):
                if probe.get_port_name(i) == name:
                    index = i
                    break
            if index is None:
                return None
            probe.ignore_types(sysex=True, timing=True, active_sense=True)
            probe.open_port(index)
            probe.set_callback(self._on_rtmidi)
            opened, probe = probe, None
            return opened
        except Exception:
            return None
        finally:
            if probe is not None:
                self._close_port(probe)

    def _on_rtmidi(self, event, _data=None) -> None:
        if not self._alive:
            return
        try:
            message, _delta = event
        except (TypeError, ValueError):
            return
        if not message or len(message) < 2:
            return
        status = int(message[0])
        data1 = int(message[1]) & 0x7F
        data2 = int(message[2]) & 0x7F if len(message) > 2 else 0
        status_hi = status & 0xF0
        channel = status & 0x0F

        if status_hi == 0xB0:
            self.ccReceived.emit(channel, data1, data2)
        elif status_hi == 0x90:
            # Note On; velocity 0 is a common Note Off alias.
            if data2 > 0:
                self.noteReceived.emit(channel, data1, data2)
            else:
                self.noteReceived.emit(channel, data1, 0)
        elif status_hi == 0x80:
            self.noteReceived.emit(channel, data1, 0)

    @staticmethod
    def _close_port(port) -> None:
        try:
            port.cancel_callback()
        except Exception:
            pass
        try:
            port.close_port()
        except Exception:
            pass
        try:
            del port
        except Exception:
            pass
