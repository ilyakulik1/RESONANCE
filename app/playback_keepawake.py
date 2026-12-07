"""Keep macOS from napping the process while audio is playing.

Minimizing a window deactivates the app. App Nap then stalls the CoreAudio
callback until the window is restored, so playback drops out for the whole
time the window is miniaturized.
"""

from __future__ import annotations

import sys


class PlaybackKeepAwake:
    def __init__(self) -> None:
        self._token = None

    def set_playing(self, playing: bool) -> None:
        if sys.platform != "darwin":
            return
        if playing:
            self._begin()
        else:
            self._end()

    def _begin(self) -> None:
        if self._token is not None:
            return
        try:
            from Foundation import (
                NSActivityLatencyCritical,
                NSActivityUserInteractive,
                NSProcessInfo,
            )

            options = int(NSActivityUserInteractive) | int(NSActivityLatencyCritical)
            self._token = NSProcessInfo.processInfo().beginActivityWithOptions_reason_(
                options,
                "Audio playback",
            )
        except Exception:
            self._token = None

    def _end(self) -> None:
        token = self._token
        self._token = None
        if token is None:
            return
        try:
            from Foundation import NSProcessInfo

            NSProcessInfo.processInfo().endActivity_(token)
        except Exception:
            pass
