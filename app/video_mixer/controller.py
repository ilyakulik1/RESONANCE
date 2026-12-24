from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from PyQt6.QtCore import QObject, QTimer, Qt, QElapsedTimer
from PyQt6.QtGui import QKeySequence, QShortcut
from PyQt6.QtWidgets import (
    QApplication,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QTabWidget,
)

from app.project import import_track_into_project, is_under_project
from app.video_mixer.layer_audio import LayerAudioStore
from app.video_mixer.mapping_window import MappingWindow
from app.video_mixer.media_store import MediaStore
from app.video_mixer.model import MixerModel, Scene, TRANSITION_PRESET_SHORTCUTS
from app.video_mixer.output_window import OutputWindow
from app.video_mixer.panel import VideoMixerPanel
from app.video_mixer.scene_render import render_scene_thumb
from app.video_mixer.decoder_pool import ensure_pool

if TYPE_CHECKING:
    from app.player import AudioPlayer
    from PyQt6.QtWidgets import QWidget


class VideoMixerController(QObject):
    """Owns model, media store, panel wiring, output window, and render clock."""

    def __init__(self, window: AudioPlayer):
        super().__init__(window)
        self.window = window
        self.model = MixerModel(self)
        # Warm decode workers before any Take so video starts without spawn lag.
        ensure_pool()
        self.media_store = MediaStore(self.model)
        self.layer_audio = LayerAudioStore(
            self.model,
            output_device=self._resolve_air_audio_output,
            master_volume=float(getattr(window, "_playback_volume", 1.0)),
        )
        self.panel = VideoMixerPanel(self.model, self.media_store)
        self.output_windows: dict[str, OutputWindow] = {}
        self.output_window = self._ensure_output_window(self.model.primary_output_screen().id)
        self.mapping_window = MappingWindow(self.model, self.media_store)
        self._views_dirty = True
        self.main_splitter: QSplitter | None = None
        self.side_tabs: QTabWidget | None = None
        self._left_column: QWidget | None = None
        self._transitioning = False
        self._visual_fading = False
        self._take_scene_id: str | None = None
        self._take_restart_ids: set[str] = set()
        self._take_queue: list[tuple[str, bool]] = []
        self._hold_take_for_air = False
        self._air_paused_for_video = False
        self._preload_deadline_ms = 0
        self._tick_ms = 33
        self._program_clock = QElapsedTimer()
        self._program_clock_running = False
        self._thumb_timer = QTimer(self)
        self._thumb_timer.setSingleShot(True)
        self._thumb_timer.setInterval(180)
        self._thumb_timer.timeout.connect(self._capture_preview_thumb)
        self._applying_project = False

        self.expand_btn = QPushButton("»")
        self.expand_btn.setObjectName("mixerExpandBtn")
        self.expand_btn.setToolTip("Expand video mixer")
        self.expand_btn.setFixedWidth(18)
        self.expand_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.expand_btn.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self.expand_btn.hide()
        self.expand_btn.clicked.connect(self.expand_panel)

        self.panel.collapseRequested.connect(self.collapse_panel)
        self.panel.openOutputRequested.connect(self.show_output_menu)
        self.panel.fullscreenRequested.connect(self.open_fullscreen_output)
        self.panel.mappingRequested.connect(self.open_mapping_window)
        self.panel.mainSceneRequested.connect(self.take_scene_to_main)
        self.panel.clearPreviewRequested.connect(self.clear_preview)
        self.panel.transition_ms.valueChanged.connect(self._on_transition_setting)
        self.panel.transitionPresetChanged.connect(self._on_transition_preset_changed)
        self.panel.panel_splitter.splitterMoved.connect(self._on_panel_splitter_moved)
        self.panel.bottom_splitter.splitterMoved.connect(self._on_panel_splitter_moved)
        self.model.changed.connect(self._on_model_changed)
        self.model.layerTransformChanged.connect(self._on_transform_changed)
        self.model.playbackChanged.connect(self._on_playback_changed)
        self.model.outputMappingChanged.connect(self._on_output_mapping_changed)
        self.mapping_window.closed.connect(self._on_mapping_window_closed)
        self.mapping_window.modeChanged.connect(self._on_mapping_mode_changed)

        self._clock = QTimer(self)
        self._clock.setInterval(self._tick_ms)
        self._clock.timeout.connect(self._on_tick)
        self._clock.start()

        self._save_timer = QTimer(self)
        self._save_timer.setSingleShot(True)
        self._save_timer.setInterval(900)
        self._save_timer.timeout.connect(self._save_to_project)

        self._screen_refresh_timer = QTimer(self)
        self._screen_refresh_timer.setInterval(3000)
        self._screen_refresh_timer.timeout.connect(self._maybe_refresh_screens)
        self._screen_refresh_timer.start()

        # Project state is applied later via apply_project_state() from AudioPlayer.
        project = getattr(window, "project", None)
        self.bind_project_root(getattr(project, "root", None))
        self.panel._restore_splitters()
        self.media_store.sync()
        self.refresh_output_screens()
        self._schedule_thumb_capture()

        shortcut = QShortcut(QKeySequence("Ctrl+Shift+O"), window)
        shortcut.activated.connect(self.open_output_default)

        self._transition_shortcuts: list[QShortcut] = []
        for sequence, preset_ms in TRANSITION_PRESET_SHORTCUTS:
            sc = QShortcut(QKeySequence(sequence), window)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(lambda ms=preset_ms: self.set_transition_preset(ms))
            self._transition_shortcuts.append(sc)

    def _resolve_air_audio_output(self):
        from app.audio_devices import find_audio_output

        window = self.window
        device_id = getattr(window, "_air_output_device_id", None)
        blocked = bool(getattr(window, "_air_no_output", False))
        return find_audio_output(device_id), blocked

    def _prefetch_air_pcm(self, milliseconds: int = 280) -> None:
        """Fill the air sink before a GUI stall (image decode / Take)."""
        players = getattr(self.window, "_players", None)
        if not players:
            return
        for player in players:
            prefetch = getattr(player, "prefetch_pcm_ms", None)
            if callable(prefetch):
                prefetch(milliseconds)

    def apply_output_device(self) -> None:
        self.layer_audio.apply_output_device()

    def set_master_volume(self, volume: float) -> None:
        self.layer_audio.set_master_volume(volume)

    def set_transition_preset(self, ms: int) -> None:
        self.panel.apply_transition_preset(ms)

    def bind_project_root(self, root: Path | str | None) -> None:
        self.model.project_root = Path(root) if root is not None else None

    def apply_project_state(self, data: dict | None) -> None:
        """Load mixer document from the active project (or reset to empty)."""
        self._applying_project = True
        try:
            self.bind_project_root(self.window.project.root)
            if isinstance(data, dict) and data:
                self.model.load_dict(data)
            else:
                empty = Scene.create("Scene 1")
                self.model.load_dict(
                    {
                        "scenes": [empty.to_dict()],
                        "main_scene_id": empty.id,
                        "preview_scene_id": empty.id,
                        "selected_layer_id": None,
                    }
                )
            self.panel.reload_thumbs()
            self.panel._restore_splitters()
            if self.main_splitter is not None:
                self._restore_splitters_deferred()
            self.media_store.sync()
            self.layer_audio.sync()
            self._apply_collapsed_state(self.model.panel_collapsed)
            self._program_clock_running = False
            self._update_program_clock()
            self._transitioning = False
            self._visual_fading = False
            self._take_scene_id = None
            self._take_restart_ids = set()
            self._take_queue.clear()
            self._hold_take_for_air = False
            self._views_dirty = True
            self.refresh_output_screens()
            self.panel.refresh_all()
        finally:
            self._applying_project = False

    def import_media_into_project(self) -> bool:
        """Copy external layer media into project/media/. Returns True if paths changed."""
        root = self.window.project.root
        changed = False
        for scene in self.model.scenes:
            for layer in scene.layers:
                path = (layer.path or "").strip()
                if not path or not Path(path).is_file():
                    continue
                if is_under_project(path, root):
                    continue
                new_path = import_track_into_project(path, root, move=False)
                if new_path and new_path != path:
                    layer.path = new_path
                    changed = True
        if changed:
            self.media_store.sync()
            self.layer_audio.sync()
            self._views_dirty = True
        return changed

    def export_state(self) -> dict:
        if self.main_splitter is not None and not self.model.panel_collapsed:
            self.model.splitter_main = self.main_splitter.sizes()
        self.panel._persist_splitters()
        side = self._side_widget()
        if side.width() > 0:
            self.model.panel_width = max(280, side.width())
        return self.model.to_dict()

    def _save_to_project(self) -> None:
        if self._applying_project:
            return
        if getattr(self.window, "_saving_project", False):
            return
        # Lightweight mixer-only save — full save_project stalls UI / clicks air.
        if hasattr(self.window, "save_video_mixer_only"):
            self.window.save_video_mixer_only()
        elif hasattr(self.window, "save_project"):
            self.window.save_project()

    def attach_to_layout(self, parent_layout, left_column: QWidget, *, stretch: int = 1) -> None:
        self._left_column = left_column
        self.main_splitter = QSplitter(Qt.Orientation.Horizontal)
        self.main_splitter.setObjectName("mixerMainSplitter")
        self.main_splitter.setChildrenCollapsible(False)
        self.main_splitter.addWidget(left_column)
        self.side_tabs = QTabWidget()
        self.side_tabs.setObjectName("mixerSideTabs")
        self.side_tabs.setDocumentMode(True)
        self.side_tabs.setMinimumWidth(280)
        self.side_tabs.addTab(self.panel, "videomixer")
        script = self.window.ensure_script_panel()
        script.set_collapse_visible(True)
        script.collapseRequested.connect(self.collapse_panel)
        self.side_tabs.addTab(script, "Concert script")
        document = self.window.ensure_document_panel()
        document.set_collapse_visible(True)
        document.collapseRequested.connect(self.collapse_panel)
        self.side_tabs.addTab(document, "Document")
        self.main_splitter.addWidget(self.side_tabs)
        self.main_splitter.setStretchFactor(0, 7)
        self.main_splitter.setStretchFactor(1, 3)
        self.panel.setMinimumWidth(280)
        if self.model.splitter_main and len(self.model.splitter_main) == 2:
            self.main_splitter.setSizes(self.model.splitter_main)
        else:
            total = max(1200, self.window.width() or 1200)
            mixer_w = max(280, min(self.model.panel_width, total // 2))
            self.main_splitter.setSizes([total - mixer_w, mixer_w])

        self.main_splitter.splitterMoved.connect(self._on_main_splitter_moved)
        parent_layout.addWidget(self.main_splitter, stretch)
        parent_layout.addWidget(self.expand_btn, 0)
        self._apply_collapsed_state(self.model.panel_collapsed)
        # After the widget is in a real layout, re-apply sizes (setSizes before
        # show often gets overwritten by the first layout pass).
        self.panel._restore_splitters()
        QTimer.singleShot(0, self._restore_splitters_deferred)

    def _restore_splitters_deferred(self) -> None:
        self.panel._restore_splitters()
        if (
            self.main_splitter is not None
            and self.model.splitter_main
            and len(self.model.splitter_main) == 2
            and not self.model.panel_collapsed
        ):
            self.main_splitter.setSizes(self.model.splitter_main)

    def collapse_panel(self) -> None:
        self.model.panel_collapsed = True
        self._apply_collapsed_state(True)
        self._schedule_save()

    def expand_panel(self) -> None:
        self.model.panel_collapsed = False
        self._apply_collapsed_state(False)
        # setSizes after show often needs a layout pass
        QTimer.singleShot(0, self._restore_panel_width)
        self._schedule_save()

    def clear_preview(self) -> None:
        self.model.clear_preview()

    def _on_transition_setting(self, value: float = 0.0) -> None:
        self.model.set_transition_ms(int(value))
        self.panel.sync_transition_presets()
        self._schedule_save()

    def _on_transition_preset_changed(self, ms: int) -> None:
        self.model.set_transition_ms(int(ms))
        self.panel.sync_transition_presets()
        self._schedule_save()

    def _capture_program_outgoing(self):
        outgoing = self.panel.main_gl.capture_current()
        output_outgoing = None
        mapping_outgoing = None
        output_outgoing = {}
        for screen_id, window in self.output_windows.items():
            if window.isVisible():
                output_outgoing[screen_id] = window.gl_widget.capture_current()
        if self.mapping_window.isVisible():
            mapping_outgoing = self.mapping_window.canvas.capture_current()
        return outgoing, output_outgoing, mapping_outgoing

    def _start_program_crossfade(self, outgoing, output_outgoing, mapping_outgoing=None) -> None:
        self.panel.main_gl.start_crossfade(self.model.transition_ms, outgoing)
        if isinstance(output_outgoing, dict):
            for screen_id, plate in output_outgoing.items():
                window = self.output_windows.get(screen_id)
                if window is not None and plate is not None:
                    window.gl_widget.start_crossfade(self.model.transition_ms, plate)
        if mapping_outgoing is not None:
            self.mapping_window.canvas.start_crossfade(
                self.model.transition_ms, mapping_outgoing
            )

    def take_scene_to_main(self, scene_id: str, *, hold: bool = False) -> None:
        """Preload next scene while Main keeps playing, then crossfade.

        hold=True keeps the current Main on screen (and does not restart the
        program clock) until commit_held_take() — used so a linked scene waits
        for the incoming air track after high-cut / fade-out.
        """
        if not any(s.id == scene_id for s in self.model.scenes):
            return

        busy = self._transitioning or self._visual_fading or self._is_program_crossfading()
        if busy:
            if hold and self._transitioning and not self._visual_fading:
                # Air cue still in preload: retarget pending, don't start a second dissolve.
                self._hold_take_for_air = True
                self._retarget_pending_take(scene_id)
                return
            self._enqueue_take(scene_id, hold=hold)
            return

        self._hold_take_for_air = bool(hold)
        if scene_id == self.model.main_scene_id:
            if hold:
                # Same scene: wait for air before restarting clock / On Main=START.
                self._transitioning = True
                self._take_scene_id = scene_id
                self._take_restart_ids = set()
                self._preload_deadline_ms = 0
                self._views_dirty = True
                return
            # Same scene on Main: fade in the current preview look (transform / vis).
            outgoing, output_outgoing, mapping_outgoing = self._capture_program_outgoing()
            self.model.capture_program_look()
            self._start_program_crossfade(outgoing, output_outgoing, mapping_outgoing)
            self._start_program_clock()
            self._begin_visual_fade()
            self._views_dirty = True
            return

        self._begin_pending_take(scene_id)

    def _enqueue_take(self, scene_id: str, *, hold: bool = False) -> None:
        if scene_id == self._take_scene_id:
            if hold:
                self._hold_take_for_air = True
            return
        if self._visual_fading and scene_id == self.model.main_scene_id and not hold:
            return
        if self._take_queue and self._take_queue[-1][0] == scene_id:
            self._take_queue[-1] = (scene_id, hold)
            return
        self._take_queue.append((scene_id, hold))

    def _retarget_pending_take(self, scene_id: str) -> None:
        scene = self.model.scene_by_id(scene_id)
        restart_ids = self._arm_scene_videos_for_program(scene) if scene is not None else set()
        self._prefetch_air_pcm()
        self._take_scene_id = scene_id
        self._take_restart_ids = restart_ids
        self.model.pending_main_scene_id = scene_id
        self.media_store.sync()
        if scene is not None:
            self._kick_scene_videos(scene, restart_ids)

    def _begin_pending_take(self, scene_id: str) -> None:
        scene = self.model.scene_by_id(scene_id)
        restart_ids = self._arm_scene_videos_for_program(scene) if scene is not None else set()
        self._prefetch_air_pcm()
        self._transitioning = True
        self._take_scene_id = scene_id
        self._take_restart_ids = restart_ids
        self.model.pending_main_scene_id = scene_id
        self.media_store.sync()
        if scene is not None:
            self._kick_scene_videos(scene, restart_ids)
        self._preload_deadline_ms = max(0, int(self.model.preload_ms))
        self._views_dirty = True

    def _is_program_crossfading(self) -> bool:
        if self.panel.main_gl.is_crossfading():
            return True
        if any(
            window.isVisible() and window.gl_widget.is_crossfading()
            for window in self.output_windows.values()
        ):
            return True
        if self.mapping_window.isVisible() and self.mapping_window.canvas.is_crossfading():
            return True
        return False

    def _begin_visual_fade(self) -> None:
        if self._is_program_crossfading():
            self._visual_fading = True
            return
        self._visual_fading = False
        self._start_next_queued_take()

    def _start_next_queued_take(self) -> None:
        while self._take_queue:
            next_id, hold = self._take_queue.pop(0)
            if not any(s.id == next_id for s in self.model.scenes):
                continue
            self.take_scene_to_main(next_id, hold=hold)
            return

    def commit_held_take(self) -> bool:
        """Put a hold-preloaded scene on Main. True if a hold was active."""
        if not self._hold_take_for_air:
            return False
        self._hold_take_for_air = False
        if not self._transitioning or not self._take_scene_id:
            return True
        ready = self.media_store.scene_media_ready(self._take_scene_id)
        if ready and self._preload_deadline_ms <= 0:
            self._finish_take_to_main()
        return True

    def cancel_held_take(self) -> None:
        """Drop a hold without switching Main (air transition aborted)."""
        if not self._hold_take_for_air:
            return
        self._hold_take_for_air = False
        if not self._transitioning:
            return
        self._transitioning = False
        self._take_scene_id = None
        self._take_restart_ids = set()
        self.model.pending_main_scene_id = None
        if not self._visual_fading:
            self._start_next_queued_take()

    def _arm_scene_videos_for_program(self, scene: Scene) -> set[str]:
        """Revive STOP clips and honor On Main = START. Returns layer ids to seek."""
        restart_ids: set[str] = set()
        for layer in scene.layers:
            if layer.kind != "video":
                continue
            finished = not layer.playing
            if layer.main_seek == "start" or finished:
                layer.position_ms = 0
                restart_ids.add(layer.id)
            layer.playing = True
        return restart_ids

    def _kick_scene_videos(self, scene: Scene, restart_ids: set[str]) -> None:
        """Seek/play after sync so STOP+EOF does not keep the decoder parked."""
        for layer in scene.layers:
            if layer.kind != "video":
                continue
            layer.playing = True
            if layer.id in restart_ids:
                self.media_store.seek_layer(layer.id, layer.position_ms)
            media = self.media_store.get(layer.id)
            if media is not None and media.decoder is not None:
                media.decoder.set_playing(True)

    def _finish_take_to_main(self) -> None:
        scene_id = self._take_scene_id
        if scene_id is None:
            self._transitioning = False
            self._visual_fading = False
            self.model.pending_main_scene_id = None
            self._take_restart_ids = set()
            self._hold_take_for_air = False
            self._start_next_queued_take()
            return

        scene = self.model.scene_by_id(scene_id)
        restart_ids = self._take_restart_ids
        if scene is not None:
            armed = self._arm_scene_videos_for_program(scene)
            restart_ids = restart_ids | armed

        # Snapshot live Main, then switch and crossfade.
        self._prefetch_air_pcm()
        outgoing, output_outgoing, mapping_outgoing = self._capture_program_outgoing()
        self.model.pending_main_scene_id = None
        self.model.set_main_scene(scene_id)
        self.media_store.sync()
        if scene is not None:
            self._kick_scene_videos(scene, restart_ids)
        self.media_store.tick(self._tick_ms)
        self._start_program_crossfade(outgoing, output_outgoing, mapping_outgoing)
        self._start_program_clock()
        self._take_scene_id = None
        self._take_restart_ids = set()
        self._hold_take_for_air = False
        self._transitioning = False
        self._begin_visual_fade()
        self._views_dirty = True

    def _ensure_output_window(self, screen_id: str) -> OutputWindow:
        window = self.output_windows.get(screen_id)
        if window is None:
            window = OutputWindow(self.model, self.media_store, screen_id=screen_id)
            self.output_windows[screen_id] = window
        else:
            window.set_screen_id(screen_id)
        return window

    def _visible_output_windows(self) -> list[OutputWindow]:
        return [window for window in self.output_windows.values() if window.isVisible()]

    def _any_output_visible(self) -> bool:
        return any(window.isVisible() for window in self.output_windows.values())

    def _refresh_output_windows(self) -> None:
        for window in self._visible_output_windows():
            window.refresh()

    def _default_monitor_name(self) -> str | None:
        app = QApplication.instance()
        if app is None:
            return None
        screens = app.screens()
        if not screens:
            return None
        primary = app.primaryScreen()
        for screen in screens:
            if screen is not primary:
                return screen.name()
        return screens[0].name()

    def _ensure_default_monitor_assignment(self) -> None:
        assigned = {screen.monitor_name for screen in self.model.output_screens if screen.monitor_name}
        if any(screen.monitor_name for screen in self.model.output_screens):
            return
        default = self._default_monitor_name()
        if default:
            self.model.primary_output_screen().monitor_name = default

    def refresh_output_screens(self) -> None:
        if self.mapping_window.isVisible():
            self.mapping_window.refresh_monitors()
        live_ids = {screen.id for screen in self.model.output_screens}
        for screen_id in list(self.output_windows):
            if screen_id not in live_ids:
                window = self.output_windows.pop(screen_id)
                window.hide()
                window.release()
        for screen in self.model.output_screens:
            self._ensure_output_window(screen.id)
        self.output_window = self._ensure_output_window(self.model.primary_output_screen().id)
        self._sync_mapping_handles()

    def _maybe_refresh_screens(self) -> None:
        if self.mapping_window.isVisible() and self.mapping_window.monitor_combo.view().isVisible():
            return
        self.refresh_output_screens()

    def selected_output_screen_index(self) -> int | None:
        app = QApplication.instance()
        if app is None:
            return None
        name = self.model.primary_output_screen().monitor_name
        if not name:
            return None
        for index, screen in enumerate(app.screens()):
            if screen.name() == name:
                return index
        return None

    def open_fullscreen_output(self) -> None:
        self.refresh_output_screens()
        self._ensure_default_monitor_assignment()
        opened = False
        try:
            for screen in self.model.output_screens:
                window = self._ensure_output_window(screen.id)
                if window.open_on_monitor(screen.monitor_name):
                    opened = True
                    self._sync_mapping_handles()
            if opened:
                self._views_dirty = True
                if not self._clock.isActive():
                    self._clock.start()
        except Exception as exc:
            QMessageBox.warning(self.window, "Video Mixer", f"Cannot open output:\n{exc}")

    def open_output_default(self) -> None:
        self.open_fullscreen_output()

    def open_output_on(self, screen_index: int | None) -> None:
        app = QApplication.instance()
        if app is None:
            return
        screens = app.screens()
        if screen_index is None or screen_index < 0 or screen_index >= len(screens):
            self.open_fullscreen_output()
            return
        monitor_name = screens[screen_index].name()
        target = self.model.primary_output_screen()
        for screen in self.model.output_screens:
            if screen.monitor_name == monitor_name:
                target = screen
                break
        else:
            target.monitor_name = monitor_name
        window = self._ensure_output_window(target.id)
        try:
            if window.open_on_monitor(monitor_name):
                self._sync_mapping_handles()
                self._views_dirty = True
                if not self._clock.isActive():
                    self._clock.start()
        except Exception as exc:
            QMessageBox.warning(self.window, "Video Mixer", f"Cannot open output:\n{exc}")

    def open_mapping_window(self) -> None:
        self.refresh_output_screens()
        self.mapping_window.refresh_monitors()
        self.mapping_window.show()
        self.mapping_window.raise_()
        self.mapping_window.activateWindow()
        self._sync_mapping_handles()
        self._views_dirty = True
        if not self._clock.isActive():
            self._clock.start()

    def _mapping_edit_active(self) -> bool:
        """Corner-pin vertices are editable only in the Mapping mode of the editor."""
        if not self.mapping_window.isVisible():
            return False
        return self.mapping_window.mode == "mapping"

    def _sync_mapping_handles(self) -> None:
        active = self._mapping_edit_active()
        for window in self.output_windows.values():
            window.gl_widget.show_mapping_handles = active
            window.gl_widget.mapping_edit_enabled = active
            if window.isVisible():
                window.refresh()

    def _on_mapping_mode_changed(self, _mode: str) -> None:
        self._sync_mapping_handles()
        self.mapping_window.canvas.update()
        self._views_dirty = True

    def _on_mapping_window_closed(self) -> None:
        self._sync_mapping_handles()
        self._refresh_output_windows()
        self._schedule_save()

    def _on_output_mapping_changed(self) -> None:
        self._views_dirty = True
        self.refresh_output_screens()
        if self.mapping_window.isVisible():
            self.mapping_window.refresh()
        self._refresh_output_windows()
        self._schedule_save()

    def show_output_menu(self) -> None:
        """Legacy: open fullscreen on assigned mapping monitors."""
        self.open_fullscreen_output()

    def _capture_preview_thumb(self) -> None:
        """Freeze a scene thumbnail from Preview (or Main) once media is ready."""
        scene = self.model.preview_scene() or self.model.main_scene()
        if scene is None:
            return
        if not self.media_store.scene_media_ready(scene.id):
            # Retry shortly while decoders warm up
            self._thumb_timer.start(120)
            return
        self._capture_thumb(scene.id)

    def _capture_thumb(self, scene_id: str) -> None:
        scene = self.model.scene_by_id(scene_id)
        if scene is None:
            return
        pix = render_scene_thumb(self.model, self.media_store, scene, 128, 72)
        if pix is not None and not pix.isNull():
            self.panel.store_frozen_thumb(scene_id, pix)

    def _schedule_thumb_capture(self) -> None:
        self._thumb_timer.start()

    def _restore_panel_width(self) -> None:
        """Ensure the mixer side has a usable width after expand/show."""
        if self.main_splitter is None or self.model.panel_collapsed:
            return
        # Prefer absolute PDF / video-mixer width from the last drag or config.
        saved = getattr(self.window, "_mixer_main_saved_splitter", None)
        if isinstance(saved, list) and len(saved) == 2 and int(saved[1]) >= 280:
            right = int(saved[1])
            total = max(0, self.main_splitter.width())
            if total <= 0:
                total = max(800, sum(self.main_splitter.sizes()) or 800)
            left = max(200, total - right)
            applied = [left, right]
            self.main_splitter.setSizes(applied)
            self.model.splitter_main = applied
            self.model.panel_width = right
            return
        sizes = self.main_splitter.sizes()
        total = sum(sizes) if sizes else 0
        if total <= 0:
            total = max(800, self.main_splitter.width())
        mixer_w = max(280, int(self.model.panel_width or 360))
        if self.model.splitter_main and len(self.model.splitter_main) == 2:
            left, right = (int(self.model.splitter_main[0]), int(self.model.splitter_main[1]))
            if right >= 280 and left + right > 0:
                # Keep the right pane width; give remaining space to the left.
                width = max(total, self.main_splitter.width(), left + right)
                self.main_splitter.setSizes([max(200, width - right), right])
                return
        # Panel was hidden with ~0 width — rebuild from saved panel_width.
        if len(sizes) >= 2 and sizes[1] >= 280:
            return
        left = max(200, total - mixer_w)
        self.main_splitter.setSizes([left, mixer_w])

    def _side_widget(self):
        return self.side_tabs if self.side_tabs is not None else self.panel

    def _apply_collapsed_state(self, collapsed: bool) -> None:
        side = self._side_widget()
        if self.main_splitter is None:
            side.setVisible(not collapsed)
            self.expand_btn.setVisible(collapsed)
            return
        if collapsed:
            # Capture width before hide — after hide splitter often reports 0.
            if side.isVisible() and side.width() > 0:
                self.model.panel_width = max(280, side.width())
            sizes = self.main_splitter.sizes()
            if len(sizes) >= 2 and sizes[1] > 0:
                self.model.splitter_main = sizes
                self.model.panel_width = max(280, sizes[1])
        side.setVisible(not collapsed)
        self.expand_btn.setVisible(collapsed)
        if collapsed:
            output_on = self._any_output_visible()
            if output_on:
                self.media_store.set_render_suspended(preview=True, all_media=False)
                if not self._clock.isActive():
                    self._clock.start()
            else:
                self.media_store.set_render_suspended(preview=False, all_media=True)
                self.layer_audio.release_all()
                self._clock.stop()
        else:
            self.media_store.set_render_suspended(preview=False, all_media=False)
            if not self._clock.isActive():
                self._clock.start()
            self._views_dirty = True
            self._restore_panel_width()

    def _on_main_splitter_moved(self, *_args) -> None:
        if self.main_splitter is None:
            return
        sizes = self.main_splitter.sizes()
        self.model.splitter_main = sizes
        if len(sizes) >= 2 and sizes[1] > 0:
            self.model.panel_width = sizes[1]
            if hasattr(self.window, "_mixer_main_saved_splitter"):
                self.window._mixer_main_saved_splitter = [
                    int(sizes[0]),
                    int(sizes[1]),
                ]
        self._schedule_save()
        # UI layout (config.json) — remember PDF / video-mixer width across restarts.
        if hasattr(self.window, "_schedule_mixer_main_splitter_config_save"):
            self.window._schedule_mixer_main_splitter_config_save()

    def _on_panel_splitter_moved(self, *_args) -> None:
        self.panel._persist_splitters()
        self._schedule_save()

    def _on_model_changed(self) -> None:
        self.media_store.sync()
        self._views_dirty = True
        self._schedule_save()
        self._schedule_thumb_capture()

    def _on_transform_changed(self, _layer_id: str) -> None:
        self.panel.preview_gl.update()
        # Debounced light save only — preview edits stay off Main until Take.
        self._schedule_save()

    def _on_playback_changed(self, layer_id: str) -> None:
        layer = self.model.find_layer(layer_id)
        if layer is not None:
            media = self.media_store.get(layer_id)
            pos = int(layer.position_ms)
            # Switching into LOOP at EOF should wrap from the start.
            if (
                layer.playback == "loop"
                and media is not None
                and media.decoder is not None
                and media.decoder.at_eof
            ):
                pos = 0
                layer.position_ms = 0
            self.media_store.seek_layer(layer_id, pos)
        self._views_dirty = True

    def _schedule_save(self) -> None:
        if self._applying_project:
            return
        self._save_timer.start()

    def _sync_layer_audio(self) -> None:
        audible = self.layer_audio.sync()
        try:
            from PyQt6.QtMultimedia import QMediaPlayer

            state = self.window.player.playbackState()
            if audible:
                if state == QMediaPlayer.PlaybackState.PlayingState:
                    self.window.pause_with_volume_fade()
                    self._air_paused_for_video = True
                return
            if not self._air_paused_for_video:
                return
            self._air_paused_for_video = False
            if not getattr(self.window, "_current_file_path", None):
                return
            if state in (
                QMediaPlayer.PlaybackState.PlayingState,
                QMediaPlayer.PlaybackState.PausedState,
            ):
                self.window.resume_with_volume_fade()
        except Exception:
            pass

    def _start_program_clock(self) -> None:
        self._program_clock.start()
        self._program_clock_running = True
        self._update_program_clock()

    def _update_program_clock(self) -> None:
        ms = self._program_clock.elapsed() if self._program_clock_running else 0
        self.panel.set_program_clock_ms(ms)

    def _on_tick(self) -> None:
        self._update_program_clock()
        # Preload next scene while Main keeps playing live
        if self._transitioning and self._take_scene_id:
            if self.media_store.has_unloaded_hot_media():
                self.media_store.sync()
                self._views_dirty = True
            frame_changed = self.media_store.tick(self._tick_ms)
            self._sync_layer_audio()
            ready = self.media_store.scene_media_ready(self._take_scene_id)
            self._preload_deadline_ms -= self._tick_ms
            need_draw = frame_changed or self._views_dirty
            panel_visible = self.panel.isVisible() and not self.model.panel_collapsed
            if panel_visible and need_draw:
                self.panel.refresh_views()
                self._views_dirty = False
            if need_draw:
                self._refresh_output_windows()
            if self.mapping_window.isVisible() and need_draw:
                self.mapping_window.refresh()
            if self._hold_take_for_air:
                return
            if ready and self._preload_deadline_ms <= 0:
                self._finish_take_to_main()
            elif self._preload_deadline_ms <= -2000:
                self._finish_take_to_main()
            return

        transitioning = self.panel.main_gl.tick_transition(self._tick_ms)
        for window in self._visible_output_windows():
            transitioning = window.gl_widget.tick_transition(self._tick_ms) or transitioning
        if self.mapping_window.isVisible():
            transitioning = (
                self.mapping_window.canvas.tick_transition(self._tick_ms) or transitioning
            )
        if self._visual_fading and not transitioning:
            self._visual_fading = False
            self._start_next_queued_take()
            if self._transitioning and self._take_scene_id:
                return
        if self.media_store.has_unloaded_hot_media():
            self.media_store.sync()
            self._views_dirty = True
        frame_changed = self.media_store.tick(self._tick_ms)
        self._sync_layer_audio()
        need_draw = frame_changed or self._views_dirty or transitioning
        if not need_draw and not self.media_store.has_playing_video():
            return

        panel_visible = self.panel.isVisible() and not self.model.panel_collapsed
        if panel_visible and need_draw:
            self.panel.refresh_views()
            self._views_dirty = False
            layer = self.model.selected_layer()
            if (
                layer is not None
                and layer.kind == "video"
                and not self.panel.seek_slider.isSliderDown()
            ):
                self.panel.update_seek_readout()

        if need_draw:
            self._refresh_output_windows()
        if self.mapping_window.isVisible() and need_draw:
            self.mapping_window.refresh()

    def shutdown(self) -> None:
        self._clock.stop()
        self._screen_refresh_timer.stop()
        self._save_timer.stop()
        if self.main_splitter is not None:
            self.model.splitter_main = self.main_splitter.sizes()
        self.panel._persist_splitters()
        side = self._side_widget()
        self.model.panel_width = max(280, side.width()) if side.width() > 0 else self.model.panel_width
        try:
            self.panel.release_gl()
        except Exception:
            pass
        for window in list(self.output_windows.values()):
            try:
                window.release()
            except Exception:
                pass
            window.hide()
        try:
            self.mapping_window.release()
        except Exception:
            pass
        self.layer_audio.release_all()
        self.media_store.release_all()
        self.mapping_window.hide()
