"""Per-track delay and reverb. Coefficient changes do not restart playback."""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass

import numpy as np

# Freeverb-style mutually-prime comb/allpass lengths at 44.1 kHz.
_COMB_LEFT = (1116, 1188, 1277, 1356, 1422, 1491, 1557, 1617)
_COMB_RIGHT = (1139, 1211, 1300, 1379, 1445, 1514, 1580, 1640)
_ALLPASS_LEFT = (556, 441, 341, 225)
_ALLPASS_RIGHT = (579, 464, 364, 248)
_MAX_DELAY_SECONDS = 2.0
_TAIL_FLOOR = 1.8e-4
_TAIL_DECAY = 0.9994


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _as_float(value: object, default: float) -> float:
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


@dataclass
class TrackFxState:
    """Saved reverb, delay, and track gain for one track instance."""

    gain_db: float = 0.0
    reverb_on: bool = False
    reverb_mix: float = 0.28
    reverb_time: float = 1.8
    reverb_feedback: float = 0.35
    reverb_tone: float = 0.55
    delay_on: bool = False
    delay_mix: float = 0.22
    delay_time_ms: float = 380.0
    delay_feedback: float = 0.32
    delay_tone: float = 0.62

    def to_dict(self) -> dict:
        gain = float(self.gain_db)
        if gain < -60.5:
            gain = -120.0
        else:
            gain = _clamp(gain, -60.0, 10.0)
        return {
            "gain_db": round(gain, 3),
            "reverb_on": bool(self.reverb_on),
            "reverb_mix": round(_clamp(self.reverb_mix, 0.0, 1.0), 4),
            "reverb_time": round(_clamp(self.reverb_time, 0.2, 8.0), 3),
            "reverb_feedback": round(_clamp(self.reverb_feedback, 0.0, 0.9), 4),
            "reverb_tone": round(_clamp(self.reverb_tone, 0.0, 1.0), 4),
            "delay_on": bool(self.delay_on),
            "delay_mix": round(_clamp(self.delay_mix, 0.0, 1.0), 4),
            "delay_time_ms": round(_clamp(self.delay_time_ms, 1.0, 2000.0), 2),
            "delay_feedback": round(_clamp(self.delay_feedback, 0.0, 0.95), 4),
            "delay_tone": round(_clamp(self.delay_tone, 0.0, 1.0), 4),
        }

    @classmethod
    def from_dict(cls, data: object) -> TrackFxState:
        if not isinstance(data, dict):
            return cls()
        state = cls()
        raw_gain = _as_float(data.get("gain_db"), state.gain_db)
        state.gain_db = -120.0 if raw_gain < -60.5 else _clamp(raw_gain, -60.0, 10.0)
        state.reverb_on = bool(data.get("reverb_on", False))
        state.reverb_mix = _clamp(_as_float(data.get("reverb_mix"), state.reverb_mix), 0.0, 1.0)
        state.reverb_time = _clamp(_as_float(data.get("reverb_time"), state.reverb_time), 0.2, 8.0)
        state.reverb_feedback = _clamp(
            _as_float(data.get("reverb_feedback"), state.reverb_feedback), 0.0, 0.9
        )
        state.reverb_tone = _clamp(_as_float(data.get("reverb_tone"), state.reverb_tone), 0.0, 1.0)
        state.delay_on = bool(data.get("delay_on", False))
        state.delay_mix = _clamp(_as_float(data.get("delay_mix"), state.delay_mix), 0.0, 1.0)
        state.delay_time_ms = _clamp(
            _as_float(data.get("delay_time_ms"), state.delay_time_ms), 1.0, 2000.0
        )
        state.delay_feedback = _clamp(
            _as_float(data.get("delay_feedback"), state.delay_feedback), 0.0, 0.95
        )
        state.delay_tone = _clamp(_as_float(data.get("delay_tone"), state.delay_tone), 0.0, 1.0)
        return state


class _Line:
    __slots__ = ("buf", "idx", "store")

    def __init__(self, length: int):
        self.buf = np.zeros(max(4, int(length)), dtype=np.float64)
        self.idx = 0
        self.store = 0.0

    def clear(self) -> None:
        self.buf.fill(0.0)
        self.idx = 0
        self.store = 0.0


class DelayProcessor:
    """Stereo delay with a one-pole tone filter in the feedback path."""

    def __init__(self, *, channels: int = 2, sample_rate: float = 44100.0):
        self._channels = max(1, int(channels))
        self._sample_rate = float(sample_rate)
        self._lock = threading.Lock()
        self._enabled = False
        self._mix = 0.0
        self._feedback = 0.0
        self._tone = 0.62
        self._time_ms = 380.0
        self._delay_samples = 1
        self._write = 0
        self._lp = [0.0] * self._channels
        self._tail_env = 0.0
        self._buf: list[np.ndarray] = []
        self._alloc_locked()

    def set_sample_rate(self, sample_rate: float) -> None:
        with self._lock:
            rate = float(sample_rate)
            if rate <= 0:
                return
            self._sample_rate = rate
            self._alloc_locked()
            self._apply_locked()

    def set_params(
        self,
        *,
        enabled: bool,
        mix: float,
        time_ms: float,
        feedback: float,
        tone: float,
    ) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            self._mix = _clamp(mix, 0.0, 1.0)
            self._time_ms = _clamp(time_ms, 1.0, 2000.0)
            self._feedback = _clamp(feedback, 0.0, 0.95)
            self._tone = _clamp(tone, 0.0, 1.0)
            self._apply_locked()

    def reset(self) -> None:
        with self._lock:
            self._clear_locked()

    def has_tail(self) -> bool:
        with self._lock:
            return self._enabled and self._mix > 0.0008 and self._tail_env > _TAIL_FLOOR

    def process_interleaved(self, interleaved: np.ndarray) -> np.ndarray:
        if interleaved.size == 0:
            return interleaved
        raw = np.asarray(interleaved, dtype=np.float32).reshape(-1)
        channels = self._channels
        if raw.size % channels != 0:
            raw = raw[: raw.size - (raw.size % channels)]
        with self._lock:
            if not self._enabled or self._mix <= 0.0008:
                self._tail_env *= _TAIL_DECAY
                return raw
            frames = raw.reshape(-1, channels)
            out = np.empty_like(frames)
            delay = self._delay_samples
            size = int(self._buf[0].shape[0])
            write = self._write
            mix = self._mix
            dry = 1.0 - mix
            feedback = self._feedback
            damp = (1.0 - self._tone) * 0.92
            keep = 1.0 - damp
            count = int(frames.shape[0])
            peak = 0.0
            for index in range(count):
                read = write - delay
                if read < 0:
                    read += size
                for channel in range(channels):
                    delayed = float(self._buf[channel][read])
                    lowpass = keep * delayed + damp * self._lp[channel]
                    self._lp[channel] = lowpass
                    sample = float(frames[index, channel])
                    written = sample + lowpass * feedback
                    if written > 2.0:
                        written = 2.0
                    elif written < -2.0:
                        written = -2.0
                    self._buf[channel][write] = written
                    wet = delayed * mix
                    out[index, channel] = sample * dry + wet
                    abs_wet = abs(wet)
                    if abs_wet > peak:
                        peak = abs_wet
                write += 1
                if write >= size:
                    write = 0
            self._write = write
            self._tail_env = max(peak, self._tail_env * _TAIL_DECAY)
            return out.reshape(-1)

    def _alloc_locked(self) -> None:
        length = max(8, int(self._sample_rate * _MAX_DELAY_SECONDS) + 8)
        self._buf = [np.zeros(length, dtype=np.float32) for _ in range(self._channels)]
        self._write = 0
        self._lp = [0.0] * self._channels
        self._tail_env = 0.0

    def _clear_locked(self) -> None:
        for buffer in self._buf:
            buffer.fill(0.0)
        self._write = 0
        self._lp = [0.0] * self._channels
        self._tail_env = 0.0

    def _apply_locked(self) -> None:
        if not self._buf:
            self._alloc_locked()
        samples = int(round(self._sample_rate * self._time_ms / 1000.0))
        limit = int(self._buf[0].shape[0]) - 2
        self._delay_samples = max(1, min(samples, limit))


class ReverbProcessor:
    """Stereo Freeverb-style room: 8 combs + 4 allpasses, HF damping, soft input."""

    def __init__(self, *, channels: int = 2, sample_rate: float = 44100.0):
        self._channels = 2 if int(channels) != 2 else 2
        self._sample_rate = float(sample_rate)
        self._lock = threading.Lock()
        self._enabled = False
        self._mix = 0.0
        self._time = 1.8
        self._feedback = 0.35
        self._tone = 0.55
        self._damp = 0.4
        self._wet_gain = 0.085
        self._input_lp_l = 0.0
        self._input_lp_r = 0.0
        self._tail_env = 0.0
        self._combs: list[list[_Line]] = [[], []]
        self._allpass: list[list[_Line]] = [[], []]
        self._comb_gain: list[list[float]] = [[], []]
        self._build_locked()
        self._apply_locked()

    def set_sample_rate(self, sample_rate: float) -> None:
        with self._lock:
            rate = float(sample_rate)
            if rate <= 0:
                return
            self._sample_rate = rate
            self._build_locked()
            self._apply_locked()

    def set_params(
        self,
        *,
        enabled: bool,
        mix: float,
        time_s: float,
        feedback: float,
        tone: float,
    ) -> None:
        with self._lock:
            self._enabled = bool(enabled)
            self._mix = _clamp(mix, 0.0, 1.0)
            self._time = _clamp(time_s, 0.2, 8.0)
            self._feedback = _clamp(feedback, 0.0, 0.9)
            self._tone = _clamp(tone, 0.0, 1.0)
            self._apply_locked()

    def reset(self) -> None:
        with self._lock:
            self._clear_locked()

    def has_tail(self) -> bool:
        with self._lock:
            return self._enabled and self._mix > 0.0008 and self._tail_env > _TAIL_FLOOR

    def process_interleaved(self, interleaved: np.ndarray) -> np.ndarray:
        if interleaved.size == 0:
            return interleaved
        raw = np.asarray(interleaved, dtype=np.float32).reshape(-1)
        if raw.size % 2 != 0:
            raw = raw[: raw.size - (raw.size % 2)]
        with self._lock:
            if not self._enabled or self._mix <= 0.0008 or not self._combs[0]:
                self._tail_env *= _TAIL_DECAY
                return raw
            frames = raw.reshape(-1, 2)
            out = np.empty_like(frames)
            mix = self._mix
            dry = math.cos(mix * math.pi * 0.5)
            wet_mix = math.sin(mix * math.pi * 0.5) * self._wet_gain
            damp = self._damp
            damp_keep = 1.0 - damp
            # Tone opens the input into the tank (brighter = more HF energy).
            input_a = 0.22 + self._tone * 0.55
            input_b = 1.0 - input_a
            combs = self._combs
            gains = self._comb_gain
            allpasses = self._allpass
            lp_l = self._input_lp_l
            lp_r = self._input_lp_r
            count = int(frames.shape[0])
            peak = 0.0
            inv_combs = 1.0 / max(1, len(combs[0]))
            for index in range(count):
                left = float(frames[index, 0])
                right = float(frames[index, 1])
                lp_l = input_a * left + input_b * lp_l
                lp_r = input_a * right + input_b * lp_r
                wet_l = self._tank_sample(lp_l, combs[0], gains[0], allpasses[0], damp, damp_keep, inv_combs)
                wet_r = self._tank_sample(lp_r, combs[1], gains[1], allpasses[1], damp, damp_keep, inv_combs)
                # Mild crossfeed avoids two independent mono rooms.
                cross_l = wet_l * 0.9 + wet_r * 0.1
                cross_r = wet_r * 0.9 + wet_l * 0.1
                out[index, 0] = left * dry + cross_l * wet_mix
                out[index, 1] = right * dry + cross_r * wet_mix
                abs_wet = max(abs(cross_l), abs(cross_r)) * abs(wet_mix)
                if abs_wet > peak:
                    peak = abs_wet
            self._input_lp_l = lp_l
            self._input_lp_r = lp_r
            self._tail_env = max(peak, self._tail_env * _TAIL_DECAY)
            return out.reshape(-1)

    @staticmethod
    def _tank_sample(
        sample: float,
        combs: list[_Line],
        gains: list[float],
        allpasses: list[_Line],
        damp: float,
        damp_keep: float,
        inv_combs: float,
    ) -> float:
        wet = 0.0
        for comb, gain in zip(combs, gains):
            delayed = float(comb.buf[comb.idx])
            # Freeverb lowpass in the feedback path (air absorption).
            comb.store = damp_keep * delayed + damp * comb.store
            written = sample + comb.store * gain
            if written > 1.5:
                written = 1.5
            elif written < -1.5:
                written = -1.5
            comb.buf[comb.idx] = written
            comb.idx += 1
            if comb.idx >= comb.buf.shape[0]:
                comb.idx = 0
            wet += delayed
        wet *= inv_combs
        for line in allpasses:
            buffered = float(line.buf[line.idx])
            filtered = -wet + buffered
            line.buf[line.idx] = wet + buffered * 0.5
            line.idx += 1
            if line.idx >= line.buf.shape[0]:
                line.idx = 0
            wet = filtered
        return wet

    def _build_locked(self) -> None:
        scale = self._sample_rate / 44100.0 if self._sample_rate > 0 else 1.0

        def lines(lengths: tuple[int, ...]) -> list[_Line]:
            return [_Line(max(8, int(round(length * scale)))) for length in lengths]

        self._combs = [lines(_COMB_LEFT), lines(_COMB_RIGHT)]
        self._allpass = [lines(_ALLPASS_LEFT), lines(_ALLPASS_RIGHT)]
        self._input_lp_l = 0.0
        self._input_lp_r = 0.0
        self._tail_env = 0.0

    def _clear_locked(self) -> None:
        for bank in (self._combs, self._allpass):
            for channel in bank:
                for line in channel:
                    line.clear()
        self._input_lp_l = 0.0
        self._input_lp_r = 0.0
        self._tail_env = 0.0

    def _apply_locked(self) -> None:
        if not self._combs[0]:
            self._build_locked()
        # Higher tone → less damping (brighter). Keep a floor so short rooms
        # do not ring like a ceramic bowl.
        self._damp = 0.22 + (1.0 - self._tone) * 0.68
        user = self._feedback / 0.9 if self._feedback > 0 else 0.0
        user = _clamp(user, 0.0, 1.0)
        rate = max(1.0, self._sample_rate)
        # Time ≈ RT60; Feedback only lengthens a little.
        rt60 = max(0.25, self._time * (0.7 + 0.5 * user))
        gains: list[list[float]] = [[], []]
        for channel, bank in enumerate(self._combs):
            for comb in bank:
                length = max(1, int(comb.buf.shape[0]))
                # g = 10^(-3 * delay / RT60)
                base = math.pow(10.0, -3.0 * length / (rt60 * rate))
                gains[channel].append(_clamp(base, 0.0, 0.9))
        self._comb_gain = gains
        self._wet_gain = 0.12 / (0.7 + 0.1 * self._time)
