import copy
import json
import os
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

from PyQt6.QtCore import Qt, QTimer, QUrl, QEvent, QPoint, QMimeData, pyqtSignal
from PyQt6.QtGui import (
    QAction,
    QCursor,
    QDragEnterEvent,
    QDropEvent,
    QFont,
    QContextMenuEvent,
    QKeyEvent,
    QMouseEvent,
    QKeySequence,
    QShortcut,
)
from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput
from PyQt6.QtWidgets import (
    QApplication, QMainWindow,
    QFileDialog, QInputDialog, QMessageBox, QAbstractItemView, QWidget,
    QProgressBar, QLabel, QMenu,
)

from app.air_mix_bus import AirMixBus, MixBusChannel
from app.playback_keepawake import PlaybackKeepAwake
from app.audio_devices import (
    NO_OUTPUT_DEVICE_ID,
    combo_selected_device_id,
    device_id_to_config,
    find_audio_output,
    is_no_output_device,
    populate_audio_output_combo,
    refresh_audio_output_combos,
)
from app.audio_utils import is_audio_file
from app.config import get_config_path
from app.constants import (
    APP_NAME,
    CHANNEL_KIND_PROGRAM,
    CHANNEL_KIND_SAMPLE,
    FADE_PRESETS_MS,
    FADE_PRESET_SHORTCUTS,
    MAIN_CHANNEL_ID,
    MAX_AUX_CHANNELS,
    MAX_PLAYLISTS,
    fade_preset_label,
    normalize_channel_kind,
)
from app.eq_dsp import (
    HIGH_CUT_Q_MAX,
    HIGH_CUT_Q_MIN,
    HIGH_CUT_Q_PRESETS,
    high_cut_q_preset_label,
)
from app.eq_state import EqState
from app.fx_dsp import TrackFxState
from app.midi import (
    map_midi_to_fader_db,
    map_midi_to_master_linear,
    FADE_MODE_TAKE_TARGETS,
    MidiHub,
    TARGET_FADE_HCUT,
    TARGET_FADE_PRESET_NEXT,
    TARGET_FADE_PRESET_PREV,
    TARGET_FADE_SEQ,
    TARGET_FADE_XFADE,
    TARGET_MASTER_VOLUME,
    TARGET_MIXER_FADER_MASTER,
    TARGET_ON_AIR,
    TARGET_PDF_CUE_NEXT,
    TARGET_PDF_CUE_PREV,
    TARGET_STOP,
    is_mixer_fader_target,
    midi_available,
    mixer_fader_target,
)
from app.pcm_air_player import PcmAirPlayer

from app.ui.about_dialog import show_about_dialog
from app.ui.file_dialog import pick_existing_directory
from app.ui.main_window_ui import MainWindowUi
from app.ui.settings_dialog import (
    SettingsDialog,
    normalize_fade_presets,
    normalize_q_presets,
)
from app.ui.widgets.pie_menu import PieItem, PieMenu, PiePage
from app.ui.tokens import get_token, get_token_int
from app.ui.icon_loader import icon_size, load_icon
from app.duration_prober import DurationProber
from app.volume_fader import VolumeFader
from app.playlist_history import EditHistory
from app.playlist_io import (
    BUILTIN_TRACK_NOTES,
    TRACK_COLOR_PRESETS,
    TRACKS_CLIPBOARD_MIME,
    ensure_item_track_id,
    get_item_audio_channel_id,
    get_item_color,
    get_item_duration,
    get_item_file_path,
    get_item_lufs,
    get_item_mixer_scene_id,
    get_item_notes,
    get_item_track_id,
    is_item_document,
    is_pdf_file,
    is_track_instance_id,
    item_has_stems,
    item_to_snapshot,
    is_item_placeholder,
    load_playlist_from_entries,
    merge_note_catalog,
    normalize_note_label,
    notes_contain,
    set_item_audio_channel_id,
    set_item_bpm,
    set_item_color,
    set_item_duration,
    set_item_has_stems,
    set_item_lufs,
    set_item_mixer_scene_id,
    set_item_notes,
)
from app.project import (
    ProjectColumnState,
    ProjectManager,
    ProjectPlaylistState,
    ProjectState,
    copy_project_trees,
    default_project_root,
    empty_project_columns,
)
from app.stem_separator import StemSeparator
from app.stems import (
    STEM_INSTRUMENTAL,
    STEM_VOCALS,
    StemChannelState,
    TrackStemState,
    load_cached_stems,
)
from app.time_utils import format_time_ms, get_audio_duration_ms
from app.waveform_cache import WaveformCache, WaveformCacheEntry, WaveformCacheKey
from app.waveform_loader import WaveformLoader
from app.file_analyzer import FileAnalyzer
from app.analysis_cache import load_peaks
from app.widgets.audio_waveform import AudioWaveform, TimelineState


from app.widgets.master_eq_window import MasterEqWindow
from app.widgets.pdf_script_window import PdfScriptView, PdfScriptWindow
from app.widgets.track_eq_fx_window import TrackEqFxWindow
from app.widgets.playlist_item_delegate import PlaylistItemDelegate
from app.widgets.playlist_widget import PlaylistWidget
from app.widgets.stem_fader import clamp_stem_gain_db
from app.remote.controller import DEFAULT_REMOTE_PORT, RemoteControl


def _peek_saved_project_root() -> Path:
    config_path = get_config_path("config.json")
    if config_path.exists():
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                config = json.load(f)
            root = config.get("project_path")
            if isinstance(root, str) and os.path.isdir(root):
                return Path(root)
        except Exception:
            pass
    return default_project_root()


class AudioPlayer(QMainWindow):
    _save_as_copied = pyqtSignal(str, str)
    _PIE_HOLD_MS = 400
    _PIE_HOLD_SLOP = 12

    @property
    def player(self):
        return self._players[self._active_player_idx]

    @property
    def audio_output(self):
        return self._outputs[self._active_player_idx]

    def __init__(self):
        super().__init__()
        self._pie_hold_origin: QPoint | None = None
        self._pie_release_armed = False
        self._held_context_menu: tuple[QWidget, QPoint] | None = None
        self._pie_hold_timer = QTimer(self)
        self._pie_hold_timer.setSingleShot(True)
        self._pie_hold_timer.timeout.connect(self._on_pie_hold_timeout)
        self.playback_mode = "next"
        self.current_playing_playlist = None
        self.current_playing_item = None
        self._current_file_path = None
        self._playback_volume = 0.7
        self._output_volume = 0.7
        self._players = [PcmAirPlayer(self), PcmAirPlayer(self)]
        self._outputs = [p.audioOutput() for p in self._players]
        self._active_player_idx = 0
        self._outputs[1].setVolume(0.0)

        self._mix_bus = AirMixBus(self)
        self._master_eq = self._mix_bus.master_eq
        self._master_eq_state: dict = {}
        self._master_eq_presets: dict[str, dict] = {}
        self._master_eq_preset_name: str | None = None
        self._master_eq_window: MasterEqWindow | None = None
        self._script_window: PdfScriptWindow | None = None
        self._script_panel: PdfScriptView | None = None
        self._document_panel: PdfScriptView | None = None
        self._script_sheet: dict | None = None
        self._script_ids_minted = False
        self._script_follow_selection = True
        self._script_space_step = False
        self._script_reveal_suppressed = False
        self._mixer_channels: list[dict] = [
            {
                "id": MAIN_CHANNEL_ID,
                "name": "Main",
                "is_main": True,
                "kind": CHANNEL_KIND_PROGRAM,
                "fader_db": 0.0,
                "mute": False,
            }
        ]
        self._aux_players: dict[str, PcmAirPlayer] = {}
        self._aux_channel_meta: dict[str, dict] = {}
        # Dying one-shots: keep playing while volume fades after a retrigger.
        self._aux_fade_tails: list[dict] = []
        self._mixer_channel_counter = 1
        # Which program strip each crossfade deck is currently feeding.
        self._deck_channel_id = [MAIN_CHANNEL_ID, MAIN_CHANNEL_ID]
        self._pending_program_channel_id = MAIN_CHANNEL_ID
        self._program_item = None
        self._program_playlist = None
        for air_player in self._players:
            air_player.set_external_mix(True)
        self._mix_bus.sampleRateChanged.connect(self._on_mix_bus_sample_rate)
        self._mix_bus.peaksUpdated.connect(
            self._on_mixer_peaks, Qt.ConnectionType.QueuedConnection
        )
        self._rebuild_mix_bus_channels()
        # Master gain stays 1.0 on the bus — program level uses deck volumes
        # (same as pre-mixer) so timeline/crossfade math stays unchanged.
        self._mix_bus.set_master_gain(1.0)
        self._keep_awake = PlaybackKeepAwake()
        self._audio_hold: dict | None = None
        self._audio_keep_timer = QTimer(self)
        self._audio_keep_timer.setInterval(400)
        self._audio_keep_timer.timeout.connect(self._keep_audio_alive)
        self.config_path = get_config_path("config.json")
        self._recent_projects: list[str] = []
        self.project = ProjectManager(_peek_saved_project_root())
        self.project.save_signals.failed.connect(self._on_project_save_failed)
        self._save_as_copied.connect(self._on_save_as_copied)
        self._save_as_busy = False
        self._pending_project_root = str(self.project.root)
        self._project_video_mixer: dict | None = None
        self._playlist_id_counter = 0

        self.last_selected_playlist = None
        self._playlist_context_menu_open = False
        self._is_window_resizing = False
        self._stable_window_size = None
        self._track_timeline_state: dict[str, TimelineState] = {}
        self._track_eq_state: dict[str, dict] = {}
        self._track_fx_state: dict[str, dict] = {}
        self._track_eq_fx_window: TrackEqFxWindow | None = None
        self._track_lufs: dict[str, float] = {}
        self._track_stem_state: dict[str, TrackStemState] = {}
        self._track_note_labels: list[str] = merge_note_catalog(None)
        self._edit_history = EditHistory()
        self._project_dirty = False
        self._eq_bound_path: str | None = None
        self._eq_bound_item = None
        self._displayed_track_key: str | None = None
        self._preview_displayed_track_key: str | None = None
        self._stem_eq_loading = False
        self._eq_loading = False
        self._fade_out_started = False
        self._handling_range_end = False
        self._range_end_latched = False
        # Ignore EOF/range-end while Space (or other) takeover is in progress.
        self._suppress_range_end = False
        self._pending_space_restart: dict | None = None
        self._stop_fade_active = False
        self._video_duck_fade_active = False
        self._stop_fade_path: str | None = None
        self._stop_fade_item = None
        self._stop_fade_playlist_num: int | None = None
        self._queued_after_stop_fade: dict | None = None
        self._time_display_mode = "elapsed"
        self._pending_playback_start = False
        self._pending_start_ms: int | None = None
        self._seek_target_ms: int | None = None
        self._playback_token = 0
        self._pending_playback_token = 0
        self._displayed_track_path: str | None = None
        self._waveform_request_id = 0
        self._waveform_cache = WaveformCache()
        self._last_playlist_dialog_dir = ""
        self._playlist_titles: dict[int, str] = {}
        self._fade_mode = "sequential"
        self._fade_presets_ms = list(FADE_PRESETS_MS)
        self._q_presets = [float(value) for value in HIGH_CUT_Q_PRESETS]
        self._fade_preset_shortcuts: list[QShortcut] = []
        self._waveform_res_enabled = False
        self._waveform_was_zoomed = False
        self._pending_transition_fade_ms = 0
        self._crossfade_incoming_path: str | None = None
        self._crossfade_outgoing_idx: int | None = None
        self._crossfade_incoming_idx: int | None = None
        self._pending_playback_player_idx: int | None = None
        self._crossfade_active = False
        self._high_cut_active = False
        self._crossfade_fade_in_ms = 0
        self._crossfade_incoming_ready_to_play = False

        self._preview_player = QMediaPlayer(self)
        self._preview_output = QAudioOutput(self)
        self._preview_player.setAudioOutput(self._preview_output)
        self._preview_playback_volume = 0.7
        self._preview_file_path: str | None = None
        self._preview_displayed_track_path: str | None = None
        self._preview_playlist_num: int | None = None
        self._preview_item = None
        self._preview_waveform_request_id = 0
        self._preview_waveform_res_enabled = False
        self._preview_waveform_was_zoomed = False
        self._preview_pending_playback_start = False
        self._preview_pending_start_ms: int | None = None
        self._preview_seek_target_ms: int | None = None
        self._preview_playback_token = 0
        self._preview_pending_playback_token = 0
        self._preview_fade_out_started = False
        self._preview_handling_range_end = False
        self._preview_range_end_latched = False
        self._preview_autoplay = False
        self._air_output_device_id: bytes | None = NO_OUTPUT_DEVICE_ID
        self._preview_output_device_id: bytes | None = NO_OUTPUT_DEVICE_ID
        self._air_no_output = True
        self._preview_no_output = True
        self._browser_no_output = True

        self._browser_player = QMediaPlayer(self)
        self._browser_output = QAudioOutput(self)
        self._browser_player.setAudioOutput(self._browser_output)
        self._browser_playback_volume = 0.7
        self._browser_file_path: str | None = None
        self._browser_displayed_track_path: str | None = None
        self._browser_autoplay = False
        self._browser_output_device_id: bytes | None = NO_OUTPUT_DEVICE_ID
        self._browser_waveform_request_id = 0
        self._browser_pending_playback_start = False
        self._browser_pending_start_ms: int | None = None
        self._browser_seek_target_ms: int | None = None
        self._browser_playback_token = 0
        self._browser_pending_playback_token = 0
        self._browser_collapsed = False
        self._browser_saved_splitter: list[int] | None = None
        self._playlist_mixer_saved_splitter: list[int] | None = None
        self._mixer_main_saved_splitter: list[int] | None = None
        self._properties_collapsed = False
        self._config_ready = False
        self._restoring_config = False
        self._shutting_down = False
        self._retain_playlist_focus_num: int | None = None
        self._routing_playlist_nav_key = False
        self._spectrum_enabled = True
        self._spectrum_smooth = None
        self._spectrum_timer: QTimer | None = None

        self.setup_ui()
        self._pie_menu = PieMenu(self._pie_pages, self)
        self._pie_menu.closed.connect(self._on_pie_menu_closed)
        self.space_advances_checkbox.toggled.connect(lambda _checked: self._sync_mode_readout())
        self.fade_duration_spin.valueChanged.connect(lambda _value: self._sync_mode_readout())
        self.high_cut_q_spin.valueChanged.connect(lambda _value: self._sync_mode_readout())
        self._setup_air_spectrum()
        self._setup_audio_output_devices()
        self._update_fade_mode_ui()
        self.duration_prober = DurationProber(self)
        self.duration_prober.itemProbed.connect(self._on_playlist_item_probed)
        self.file_analyzer = FileAnalyzer(self)
        self.file_analyzer.item_analyzed.connect(self._on_item_analyzed)
        self.file_analyzer.file_analyzed.connect(self._on_file_analyzed)
        self.file_analyzer.progress.connect(self._on_analysis_progress)
        self.file_analyzer.busyChanged.connect(self._on_analysis_busy)
        self.file_analyzer.statusChanged.connect(self._on_analysis_status)

        self.stem_separator = StemSeparator(self)
        self.stem_separator.finished.connect(self._on_stems_separated)
        self.stem_separator.progress.connect(self._on_stem_progress)
        self.stem_separator.statusChanged.connect(self._on_analysis_status)
        self.stem_separator.busyChanged.connect(self._on_stem_busy)
        self._setup_analysis_status_ui()
        self.waveform_loader = WaveformLoader(self)
        self.waveform_loader.waveform_ready.connect(self._on_waveform_ready)
        self.preview_waveform_loader = WaveformLoader(self)
        self.preview_waveform_loader.waveform_ready.connect(self._on_preview_waveform_ready)
        self.browser_waveform_loader = WaveformLoader(self)
        self.browser_waveform_loader.waveform_ready.connect(self._on_browser_waveform_ready)
        self.volume_fader = VolumeFader(self._apply_output_volume, self)
        self._preview_volume_fader = VolumeFader(self._apply_preview_output_volume, self)
        self._outgoing_fader = VolumeFader(self._apply_outgoing_volume, self)
        self._incoming_fader = VolumeFader(self._apply_incoming_volume, self)
        self._crossfade_timer = QTimer(self)
        self._crossfade_timer.setSingleShot(True)
        self._crossfade_timer.timeout.connect(self._on_crossfade_switch_timeout)
        self._res_waveform_timer = QTimer(self)
        self._res_waveform_timer.setSingleShot(True)
        self._res_waveform_timer.timeout.connect(self._refresh_res_waveform)
        self._preview_res_waveform_timer = QTimer(self)
        self._preview_res_waveform_timer.setSingleShot(True)
        self._preview_res_waveform_timer.timeout.connect(self._refresh_preview_res_waveform)
        self._preview_player.positionChanged.connect(self._on_preview_position_changed)
        self._preview_player.durationChanged.connect(self._on_preview_duration_changed)
        self._preview_player.mediaStatusChanged.connect(self._on_preview_media_status_changed)
        self._preview_player.playbackStateChanged.connect(self._on_preview_playback_state_changed)
        self._browser_player.positionChanged.connect(self._on_browser_position_changed)
        self._browser_player.durationChanged.connect(self._on_browser_duration_changed)
        self._browser_player.mediaStatusChanged.connect(self._on_browser_media_status_changed)
        self._browser_player.playbackStateChanged.connect(self._on_browser_playback_state_changed)
        for playlist in self.playlists:
            playlist.duration_prober = self.duration_prober
            playlist.set_playlist_registry(self.playlists)
            playlist.itemDropped.connect(self._on_playlist_item_dropped)
        self.setup_connections()
        self.setup_shortcuts()
        self._remote = RemoteControl(self)
        self._remote.statusChanged.connect(self._sync_remote_menu)
        self._setup_menus()
        self._setup_midi()
        self.setWindowTitle(self._window_title())
        self.setMinimumSize(1100, 900)
        self.resize(1280, 1150)
        self.load_project()
        self.load_config()
        self._config_ready = True
        if hasattr(self, "file_browser"):
            self.file_browser.project_manager.libraryPathChanged.connect(
                lambda _path: self.save_config()
            )
        self._rebuild_playlist_registry()
        self._apply_startup_output_defaults()
        self._setup_fade_preset_shortcuts()
        self._sync_air_fade_presets()
        self._set_output_volume(self._playback_volume)
        mixer = getattr(self, "video_mixer", None)
        if mixer is not None:
            mixer.set_master_volume(self._playback_volume)
        self._set_preview_output_volume(self._preview_playback_volume)
        self._apply_browser_output_volume(self._browser_playback_volume)
        self.refresh_playlist_display()
        self._update_window_title()
        if self._remote.enabled:
            self._remote.start()
        self._sync_remote_menu()

        self.timer = QTimer()
        self.timer.timeout.connect(self.update_position)
        self.timer.start(16)

        self._resize_finish_timer = QTimer(self)
        self._resize_finish_timer.setSingleShot(True)
        self._resize_finish_timer.timeout.connect(self._finish_window_resize)

        self.setAcceptDrops(True)
        self.update_time_display()

    def _apply_player_volume(self, idx: int, volume: float) -> None:
        volume = max(0.0, min(1.0, volume))
        self._outputs[idx].setVolume(volume)
        self._outputs[idx].setMuted(self._air_no_output)

    def _mixer_config_dict(self) -> dict:
        return {
            "channels": [
                {
                    "id": c["id"],
                    "name": c["name"],
                    "is_main": bool(c.get("is_main")),
                    "kind": normalize_channel_kind(c),
                    "fader_db": float(c.get("fader_db", 0.0)),
                    "mute": bool(c.get("mute", False)),
                }
                for c in self._mixer_channels
            ],
            "channel_counter": int(self._mixer_channel_counter),
            "limiter": self._mix_bus.limiter.to_dict(),
        }

    def _load_mixer_config(self, data: dict) -> None:
        # Tear down existing aux
        self._clear_aux_fade_tails()
        for cid, player in list(self._aux_players.items()):
            try:
                player.stop()
            except Exception:
                pass
            player.deleteLater()
        self._aux_players.clear()
        self._aux_channel_meta.clear()

        channels_raw = data.get("channels")
        loaded: list[dict] = []
        if isinstance(channels_raw, list):
            for entry in channels_raw:
                if not isinstance(entry, dict):
                    continue
                cid = str(entry.get("id") or "").strip()
                if not cid:
                    continue
                is_main = bool(entry.get("is_main")) or cid == MAIN_CHANNEL_ID
                if is_main:
                    loaded.append(
                        {
                            "id": MAIN_CHANNEL_ID,
                            "name": str(entry.get("name") or "Main"),
                            "is_main": True,
                            "kind": CHANNEL_KIND_PROGRAM,
                            "fader_db": float(entry.get("fader_db", 0.0)),
                            "mute": bool(entry.get("mute", False)),
                        }
                    )
                    continue
                if len([c for c in loaded if not c.get("is_main")]) >= MAX_AUX_CHANNELS:
                    continue
                kind = normalize_channel_kind(entry)
                if kind == CHANNEL_KIND_SAMPLE:
                    self._aux_players[cid] = self._make_aux_player()
                loaded.append(
                    {
                        "id": cid,
                        "name": str(entry.get("name") or cid),
                        "is_main": False,
                        "kind": kind,
                        "fader_db": float(entry.get("fader_db", 0.0)),
                        "mute": bool(entry.get("mute", False)),
                    }
                )
        if not any(c.get("is_main") for c in loaded):
            loaded.insert(
                0,
                {
                    "id": MAIN_CHANNEL_ID,
                    "name": "Main",
                    "is_main": True,
                    "kind": CHANNEL_KIND_PROGRAM,
                    "fader_db": 0.0,
                    "mute": False,
                },
            )
        self._mixer_channels = loaded
        try:
            self._mixer_channel_counter = max(
                1, int(data.get("channel_counter", self._mixer_channel_counter))
            )
        except (TypeError, ValueError):
            pass
        lim = data.get("limiter")
        if isinstance(lim, dict):
            self._mix_bus.limiter.load_dict(lim)
        self._rebuild_mix_bus_channels()
        self._refresh_mixer_panel()

    def _on_mix_bus_sample_rate(self, rate: int) -> None:
        rate = int(rate)
        for player in self._players:
            player.set_mix_sample_rate(rate)
        for player in self._aux_players.values():
            player.set_mix_sample_rate(rate)
        for player in self._aux_tail_players():
            player.set_mix_sample_rate(rate)

    def _on_mixer_peaks(self, peaks: dict) -> None:
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is not None:
            panel.set_peaks(peaks)

    def _make_aux_player(self) -> PcmAirPlayer:
        player = PcmAirPlayer(self)
        player.set_external_mix(True)
        player.set_mix_sample_rate(self._mix_bus.sample_rate())
        player.audioOutput().setVolume(1.0)
        player.set_spectrum_enabled(True)
        return player

    def _aux_tail_players(self) -> list[PcmAirPlayer]:
        players: list[PcmAirPlayer] = []
        for entry in getattr(self, "_aux_fade_tails", ()):
            player = entry.get("player")
            if player is not None:
                players.append(player)
        return players

    def _dispose_aux_player(self, player: PcmAirPlayer | None) -> None:
        if player is None:
            return
        try:
            player.playbackStateChanged.disconnect()
        except TypeError:
            pass
        try:
            player.mediaStatusChanged.disconnect()
        except TypeError:
            pass
        try:
            player.stop()
        except Exception:
            pass
        player.deleteLater()

    def _finish_aux_fade_tail(self, entry: dict) -> None:
        tails = getattr(self, "_aux_fade_tails", None)
        if not isinstance(tails, list):
            return
        if entry in tails:
            tails.remove(entry)
        fader = entry.get("fader")
        if fader is not None:
            fader.cancel()
        self._dispose_aux_player(entry.get("player"))
        self._rebuild_mix_bus_channels()
        self._update_playback_keep_awake()

    def _clear_aux_fade_tails(self, *, channel_id: str | None = None) -> None:
        tails = getattr(self, "_aux_fade_tails", None)
        if not isinstance(tails, list) or not tails:
            return
        cid = str(channel_id or "").strip() if channel_id is not None else None
        keep: list[dict] = []
        changed = False
        for entry in list(tails):
            if cid is not None and str(entry.get("channel_id") or "") != cid:
                keep.append(entry)
                continue
            fader = entry.get("fader")
            if fader is not None:
                fader.cancel()
            self._dispose_aux_player(entry.get("player"))
            changed = True
        self._aux_fade_tails = keep
        if changed:
            self._rebuild_mix_bus_channels()
            self._update_playback_keep_awake()

    def _release_aux_player_for_retrigger(self, channel_id: str) -> PcmAirPlayer | None:
        """Hand the live aux player to a fade-out tail; return a fresh one for play."""
        cid = str(channel_id or "").strip()
        old = self._aux_players.get(cid)
        if old is None:
            return None
        fade_ms = int(self._space_fade_duration_ms()) if hasattr(self, "fade_duration_spin") else 0
        playing = (
            old.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            and old.source().isValid()
        )
        if not playing or fade_ms <= 0:
            return old

        # Detach overlay callbacks so stopping the tail cannot clear the new take.
        try:
            old.playbackStateChanged.disconnect()
        except TypeError:
            pass
        try:
            old.mediaStatusChanged.disconnect()
        except TypeError:
            pass

        out = old.audioOutput()
        start_vol = float(out.volume())

        def _apply_tail_volume(volume: float, *, player=old) -> None:
            player.audioOutput().setVolume(max(0.0, min(1.0, float(volume))))

        fader = VolumeFader(_apply_tail_volume, self)
        fader.sync_volume(start_vol)
        entry = {"channel_id": cid, "player": old, "fader": fader}
        if not hasattr(self, "_aux_fade_tails") or self._aux_fade_tails is None:
            self._aux_fade_tails = []
        self._aux_fade_tails.append(entry)

        replacement = self._make_aux_player()
        replacement.audioOutput().setMuted(bool(self._air_no_output))
        self._aux_players[cid] = replacement
        self._rebuild_mix_bus_channels()
        fader.fade_to(0.0, fade_ms, on_complete=lambda e=entry: self._finish_aux_fade_tail(e))
        return replacement

    def _channel_info(self, channel_id: str) -> dict | None:
        cid = str(channel_id or "")
        return next((c for c in self._mixer_channels if c["id"] == cid), None)

    def _is_sample_channel(self, channel_id: str) -> bool:
        return normalize_channel_kind(self._channel_info(channel_id)) == CHANNEL_KIND_SAMPLE

    def _is_program_channel(self, channel_id: str) -> bool:
        info = self._channel_info(channel_id)
        return info is not None and normalize_channel_kind(info) == CHANNEL_KIND_PROGRAM

    def _rebuild_mix_bus_channels(self) -> None:
        channels: list[MixBusChannel] = []
        deck_owner = list(getattr(self, "_deck_channel_id", None) or [MAIN_CHANNEL_ID, MAIN_CHANNEL_ID])
        for info in self._mixer_channels:
            cid = str(info["id"])
            kind = normalize_channel_kind(info)
            sources = []
            if kind == CHANNEL_KIND_PROGRAM:
                for idx, player in enumerate(self._players):
                    if idx < len(deck_owner) and deck_owner[idx] == cid:
                        sources.append(
                            (
                                player.read_float_interleaved,
                                self._outputs[idx].effective_volume,
                            )
                        )
            else:
                player = self._aux_players.get(cid)
                if player is not None:
                    out = player.audioOutput()
                    sources.append((player.read_float_interleaved, out.effective_volume))
                for tail in getattr(self, "_aux_fade_tails", ()):
                    if str(tail.get("channel_id") or "") != cid:
                        continue
                    tail_player = tail.get("player")
                    if tail_player is None:
                        continue
                    tail_out = tail_player.audioOutput()
                    sources.append(
                        (tail_player.read_float_interleaved, tail_out.effective_volume)
                    )
                if not sources:
                    continue
            channels.append(
                MixBusChannel(
                    channel_id=cid,
                    name=str(info.get("name") or cid),
                    is_main=bool(info.get("is_main")),
                    mute=bool(info.get("mute", False)),
                    fader_db=float(info.get("fader_db", 0.0)),
                    sources=sources,
                )
            )
        self._mix_bus.set_channels(channels)

    def _mixer_channel_infos_for_ui(self) -> list[dict]:
        return [dict(info) for info in self._mixer_channels]

    def _known_mixer_channel_ids(self) -> set[str]:
        return {str(c["id"]) for c in self._mixer_channels}

    def _resolve_target_channel_id(self, item) -> str:
        cid = get_item_audio_channel_id(item) if item is not None else None
        if not cid or cid == MAIN_CHANNEL_ID:
            return MAIN_CHANNEL_ID
        if cid in self._known_mixer_channel_ids():
            return cid
        return MAIN_CHANNEL_ID

    def add_mixer_channel(self, kind: str = CHANNEL_KIND_SAMPLE) -> str | None:
        kind = (
            CHANNEL_KIND_PROGRAM
            if str(kind) == CHANNEL_KIND_PROGRAM
            else CHANNEL_KIND_SAMPLE
        )
        aux_count = sum(1 for c in self._mixer_channels if not c.get("is_main"))
        if aux_count >= MAX_AUX_CHANNELS:
            return None
        self._mixer_channel_counter += 1
        cid = f"ch{self._mixer_channel_counter}"
        while cid in self._known_mixer_channel_ids():
            self._mixer_channel_counter += 1
            cid = f"ch{self._mixer_channel_counter}"
        if kind == CHANNEL_KIND_PROGRAM:
            name = f"PGM {self._mixer_channel_counter}"
        else:
            name = f"SMP {self._mixer_channel_counter}"
            self._aux_players[cid] = self._make_aux_player()
        self._mixer_channels.append(
            {
                "id": cid,
                "name": name,
                "is_main": False,
                "kind": kind,
                "fader_db": 0.0,
                "mute": False,
            }
        )
        self._rebuild_mix_bus_channels()
        self._mix_bus.ensure_running()
        self._refresh_mixer_panel()
        self.save_config()
        return cid

    def set_mixer_channel_kind(self, channel_id: str, kind: str) -> None:
        cid = str(channel_id or "").strip()
        info = self._channel_info(cid)
        if info is None or info.get("is_main"):
            return
        kind = (
            CHANNEL_KIND_PROGRAM
            if str(kind) == CHANNEL_KIND_PROGRAM
            else CHANNEL_KIND_SAMPLE
        )
        if normalize_channel_kind(info) == kind:
            return
        info["kind"] = kind
        if kind == CHANNEL_KIND_SAMPLE:
            for idx, assigned in enumerate(self._deck_channel_id):
                if assigned == cid:
                    self._deck_channel_id[idx] = MAIN_CHANNEL_ID
            if cid not in self._aux_players:
                self._aux_players[cid] = self._make_aux_player()
        else:
            self._stop_sample_channel(cid)
            player = self._aux_players.pop(cid, None)
            if player is not None:
                try:
                    player.stop()
                except Exception:
                    pass
                player.deleteLater()
        self._rebuild_mix_bus_channels()
        self._refresh_mixer_panel()
        self.save_config()

    def remove_mixer_channel(self, channel_id: str) -> None:
        cid = str(channel_id or "").strip()
        if not cid or cid == MAIN_CHANNEL_ID:
            return
        info = next((c for c in self._mixer_channels if c["id"] == cid), None)
        if info is None or info.get("is_main"):
            return
        self._stop_sample_channel(cid)
        player = self._aux_players.pop(cid, None)
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass
            player.deleteLater()
        for idx, assigned in enumerate(self._deck_channel_id):
            if assigned == cid:
                self._deck_channel_id[idx] = MAIN_CHANNEL_ID
        self._aux_channel_meta.pop(cid, None)
        self._mixer_channels = [c for c in self._mixer_channels if c["id"] != cid]
        self._rebuild_mix_bus_channels()
        self._refresh_mixer_panel()
        # Reassign tracks that pointed at removed channel → Main
        self._reassign_playlist_channels(cid, MAIN_CHANNEL_ID)
        self.save_config()

    def _reassign_playlist_channels(self, old_id: str, new_id: str) -> None:
        for col in range(1, MAX_PLAYLISTS + 1):
            playlist = self.get_playlist(col)
            if playlist is None:
                continue
            for i in range(playlist.count()):
                item = playlist.item(i)
                if get_item_audio_channel_id(item) == old_id:
                    set_item_audio_channel_id(
                        item, None if new_id == MAIN_CHANNEL_ID else new_id
                    )

    def rename_mixer_channel(self, channel_id: str, name: str) -> None:
        info = self._channel_info(channel_id)
        if info is None:
            return
        cleaned = " ".join(str(name or "").split())[:32]
        if not cleaned or cleaned == str(info.get("name") or ""):
            return
        info["name"] = cleaned
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is not None:
            panel.set_channel_name(channel_id, cleaned)
        self._refresh_aux_playlist_overlays(relayout=False)
        self._refresh_script_marks()
        self.save_config()

    def _set_mixer_channel_fader(self, channel_id: str, fader_db: float) -> None:
        for info in self._mixer_channels:
            if info["id"] == channel_id:
                info["fader_db"] = float(fader_db)
                break
        self._mix_bus.update_channel_fader(channel_id, float(fader_db))
        if not hasattr(self, "_mixer_fader_save_timer"):
            self._mixer_fader_save_timer = QTimer(self)
            self._mixer_fader_save_timer.setSingleShot(True)
            self._mixer_fader_save_timer.timeout.connect(self.save_config)
        self._mixer_fader_save_timer.start(400)

    def _set_mixer_channel_mute(self, channel_id: str, muted: bool) -> None:
        for info in self._mixer_channels:
            if info["id"] == channel_id:
                info["mute"] = bool(muted)
                self._mix_bus.update_channel_fader(
                    channel_id, float(info.get("fader_db", 0.0)), mute=bool(muted)
                )
                break
        self.save_config()

    def _refresh_mixer_panel(self) -> None:
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is None:
            return
        panel.rebuild_channels(self._mixer_channel_infos_for_ui())
        panel.master_strip.set_master_volume(self._playback_volume)
        panel.master_strip.set_limiter(
            bypass=self._mix_bus.limiter.is_bypass(),
            threshold=self._mix_bus.limiter.threshold,
        )
        self._sync_mixer_midi_labels()
        self._sync_mixer_transport()

    def _stop_all_aux_channels(self) -> None:
        for player in self._aux_players.values():
            try:
                player.stop()
            except Exception:
                pass
        self._clear_aux_fade_tails()
        self._aux_channel_meta.clear()
        self._refresh_aux_playlist_overlays(relayout=True)
        self._sync_mixer_transport()

    def _apply_item_dsp_to_player(self, player: PcmAirPlayer, item, file_path: str) -> None:
        if item is not None:
            self._adopt_item_settings(item)
        key = self._settings_key(item=item, file_path=file_path)
        eq_dict = self._track_eq_state.get(key) if key else None
        if isinstance(eq_dict, dict) and eq_dict.get("bands"):
            player.set_eq_state(EqState.from_dict(eq_dict))
        else:
            player.set_eq_state(EqState())
        player.set_fx_state(self._fx_state_for_key(key))
        stem_state = self._track_stem_state.get(key) if key else None
        if stem_state is None or not stem_state.files_ok():
            player.clear_stem_mix()
            return
        player.set_stem_mix(
            vocals_path=stem_state.vocals_path,
            instrumental_path=stem_state.instrumental_path,
            vocals_eq=EqState.from_dict(stem_state.vocals.eq),
            instrumental_eq=EqState.from_dict(stem_state.instrumental.eq),
            vocals_gain_db=stem_state.vocals.gain_db,
            instrumental_gain_db=stem_state.instrumental.gain_db,
        )

    def _aux_playback_overlay_for_item(self, item) -> dict | None:
        if item is None:
            return None
        from PyQt6.QtMultimedia import QMediaPlayer as _QMP

        for cid, meta in self._aux_channel_meta.items():
            if meta.get("item") is not item:
                continue
            player = self._aux_players.get(cid)
            if player is None:
                return None
            if player.playbackState() != _QMP.PlaybackState.PlayingState:
                return None
            try:
                if player.mediaStatus() == _QMP.MediaStatus.EndOfMedia:
                    return None
            except Exception:
                pass
            path = meta.get("path") or get_item_file_path(item)
            info = next((c for c in self._mixer_channels if c["id"] == cid), None)
            duration = int(player.duration() or 0)
            if duration <= 0:
                duration = int(get_item_duration(item) or 0)
            position = int(player.position())
            timeline = meta.get("timeline")
            if isinstance(timeline, TimelineState):
                range_start = int(timeline.range_start_ms or 0)
                range_end = int(timeline.range_end_ms or 0)
                if range_end > range_start:
                    # Progress within the trimmed region (like preview take).
                    position = max(0, position - range_start)
                    duration = range_end - range_start
            if duration > 0 and position >= max(0, duration - 40):
                return None
            return {
                "channel_id": cid,
                "channel_name": str((info or {}).get("name") or cid),
                "path": path,
                "position_ms": position,
                "duration_ms": duration,
            }
        return None

    def _refresh_aux_playlist_overlays(self, *, relayout: bool = False) -> None:
        playlists = getattr(self, "playlists", []) or []
        if not playlists:
            return
        touched: set[int] = set()
        for meta in self._aux_channel_meta.values():
            num = meta.get("playlist")
            if isinstance(num, int):
                touched.add(num)
            item = meta.get("item")
            if item is not None:
                widget = item.listWidget()
                if isinstance(widget, PlaylistWidget):
                    touched.add(widget.playlist_num)
        targets = (
            [p for p in playlists if p.playlist_num in touched]
            if touched and not relayout
            else list(playlists)
        )
        if not touched and not relayout:
            return
        for playlist in targets:
            if relayout:
                model = playlist.model()
                if model is not None and playlist.count() > 0:
                    top = model.index(0, 0)
                    bottom = model.index(playlist.count() - 1, 0)
                    model.dataChanged.emit(top, bottom)
                playlist.doItemsLayout()
            playlist.viewport().update()

    def _wire_playlist_aux_overlays(self) -> None:
        for playlist in getattr(self, "playlists", []) or []:
            delegate = playlist.itemDelegate()
            if isinstance(delegate, PlaylistItemDelegate):
                delegate.set_aux_playback_provider(self._aux_playback_overlay_for_item)

    def _set_aux_players_volume(self, volume: float) -> None:
        vol = max(0.0, min(1.0, float(volume)))
        for cid, player in self._aux_players.items():
            if cid in self._aux_channel_meta:
                self._apply_aux_timeline_volume(cid, base_volume=vol)
                continue
            out = player.audioOutput()
            out.setVolume(vol)
            out.setMuted(bool(self._air_no_output))

    def _resolve_timeline_for_play(self, item, file_path: str) -> TimelineState:
        """Trim/fade markers for an item (preview/air edits), else full file."""
        duration = 0
        if item is not None:
            duration = int(get_item_duration(item) or 0)
        key = self._timeline_lookup_key(file_path, item)
        state = self._track_timeline_state.get(key) if key else None
        if state is None:
            return self._default_timeline_state(duration)
        range_end_ms = int(state.range_end_ms or 0)
        if range_end_ms <= 0 and duration > 0:
            range_end_ms = duration
        return TimelineState(
            range_start_ms=int(state.range_start_ms or 0),
            range_end_ms=range_end_ms,
            fade_in_ms=int(state.fade_in_ms or 0),
            fade_out_ms=int(state.fade_out_ms or 0),
        )

    def _aux_volume_for_position(
        self, position: int, timeline: TimelineState, base_volume: float
    ) -> float:
        if not self._timeline_fades_enabled():
            return base_volume
        start = int(timeline.range_start_ms or 0)
        end = int(timeline.range_end_ms or 0)
        fade_in = int(timeline.fade_in_ms or 0)
        fade_out = int(timeline.fade_out_ms or 0)
        if fade_in > 0 and position < start + fade_in:
            progress = (position - start) / fade_in
            return base_volume * max(0.0, min(1.0, progress))
        if fade_out > 0 and end > 0 and position > end - fade_out:
            progress = (end - position) / fade_out
            return base_volume * max(0.0, min(1.0, progress))
        return base_volume

    def _apply_aux_timeline_volume(
        self, channel_id: str, *, base_volume: float | None = None
    ) -> None:
        player = self._aux_players.get(channel_id)
        meta = self._aux_channel_meta.get(channel_id)
        if player is None or meta is None:
            return
        base = (
            self._playback_volume if base_volume is None else float(base_volume)
        )
        # During FX ring-out the playhead sits at range end (timeline fade
        # would mute to 0 and kill the reverb/delay tail).
        if getattr(player, "is_fx_ringout", lambda: False)():
            vol = base
        else:
            timeline = meta.get("timeline")
            if isinstance(timeline, TimelineState):
                vol = self._aux_volume_for_position(
                    int(player.position()), timeline, base
                )
            else:
                vol = base
        out = player.audioOutput()
        out.setVolume(max(0.0, min(1.0, vol)))
        out.setMuted(bool(self._air_no_output))

    def _tick_aux_timelines(self) -> None:
        """Enforce range end + fade envelopes on aux (sample) channels."""
        if not self._aux_channel_meta:
            return
        finished: list[str] = []
        for cid, meta in list(self._aux_channel_meta.items()):
            player = self._aux_players.get(cid)
            if player is None:
                finished.append(cid)
                continue
            if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                finished.append(cid)
                continue
            try:
                if player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia:
                    finished.append(cid)
                    continue
            except Exception:
                pass
            # Reverb/delay still ringing after dry end — keep the strip alive.
            if getattr(player, "is_fx_ringout", lambda: False)():
                continue
            position = int(player.position())
            player_dur = int(player.duration() or 0)
            timeline = meta.get("timeline")
            range_end = 0
            if isinstance(timeline, TimelineState):
                range_end = int(timeline.range_end_ms or 0)
                self._apply_aux_timeline_volume(cid)
            if meta.get("_scrubbing"):
                continue
            effective_end = range_end if range_end > 0 else player_dur
            # MP3 container duration can exceed decoded PCM — allow a small slack.
            if effective_end > 0 and position >= max(0, effective_end - 40):
                begin = getattr(player, "begin_fx_ringout", None)
                if callable(begin):
                    begin()
                else:
                    try:
                        player.stop()
                    except Exception:
                        pass
                    finished.append(cid)
                continue
            # Decoded audio ended but probe duration is longer: position stalls.
            if meta.get("_stall_pos") == position:
                meta["_stall_ticks"] = int(meta.get("_stall_ticks") or 0) + 1
            else:
                meta["_stall_pos"] = position
                meta["_stall_ticks"] = 0
            if (
                int(meta.get("_stall_ticks") or 0) >= 20
                and position > 0
                and (effective_end <= 0 or position >= max(0, int(effective_end * 0.85)))
            ):
                begin = getattr(player, "begin_fx_ringout", None)
                if callable(begin):
                    begin()
                else:
                    try:
                        player.stop()
                    except Exception:
                        pass
                    finished.append(cid)
                continue
        for cid in finished:
            self._clear_aux_channel_overlay(cid)

    def _clear_aux_channel_overlay(self, channel_id: str) -> None:
        """Drop aux play meta and collapse the playlist mini-wave row."""
        cid = str(channel_id or "").strip()
        if not cid:
            return
        if cid not in self._aux_channel_meta:
            return
        self._aux_channel_meta.pop(cid, None)
        self._refresh_aux_playlist_overlays(relayout=True)
        self._sync_mixer_transport()

    def _sample_span(self, channel_id: str) -> tuple[int, int]:
        """Absolute start and end (ms) of the sample's trimmed region."""
        player = self._aux_players.get(channel_id)
        meta = self._aux_channel_meta.get(channel_id)
        if player is None or meta is None:
            return 0, 0
        start = 0
        end = int(player.duration() or 0)
        timeline = meta.get("timeline")
        if isinstance(timeline, TimelineState):
            start = max(0, int(timeline.range_start_ms or 0))
            range_end = int(timeline.range_end_ms or 0)
            if range_end > start:
                end = range_end
        if end <= start:
            item = meta.get("item")
            probed = int(get_item_duration(item) or 0) if item is not None else 0
            if probed > start:
                end = probed
        return start, max(start, end)

    def _sample_title(self, meta: dict) -> str:
        item = meta.get("item")
        if item is not None:
            text = str(item.text() or "").strip()
            if text:
                return text
        path = str(meta.get("path") or "")
        return os.path.basename(path) if path else ""

    def stop_sample_channel(self, channel_id: str) -> None:
        self._stop_sample_channel(channel_id)

    def _stop_sample_channel(self, channel_id: str) -> None:
        cid = str(channel_id or "").strip()
        player = self._aux_players.get(cid)
        if player is not None:
            try:
                player.stop()
            except Exception:
                pass
        self._clear_aux_fade_tails(channel_id=cid)
        self._clear_aux_channel_overlay(cid)

    def rewind_sample_channel(self, channel_id: str) -> None:
        start, _end = self._sample_span(channel_id)
        self.seek_sample_channel(channel_id, start, scrubbing=False)

    def _seek_sample_relative(self, channel_id: str, relative_ms: int) -> None:
        start, _end = self._sample_span(channel_id)
        scrubbing = False
        panel = getattr(self, "audio_mixer_panel", None)
        strips = getattr(panel, "_strips", None) if panel is not None else None
        strip = strips.get(channel_id) if isinstance(strips, dict) else None
        if strip is not None:
            scrubbing = bool(getattr(strip, "_scrubbing", False))
        self.seek_sample_channel(
            channel_id, start + int(relative_ms), scrubbing=scrubbing
        )

    def seek_sample_channel(
        self, channel_id: str, position_ms: int, *, scrubbing: bool = False
    ) -> None:
        cid = str(channel_id or "").strip()
        player = self._aux_players.get(cid)
        meta = self._aux_channel_meta.get(cid)
        if player is None or meta is None:
            return
        if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return
        start, end = self._sample_span(cid)
        if end <= start:
            return
        pos = max(start, min(int(position_ms), max(start, end - 1)))
        meta["_scrubbing"] = bool(scrubbing)
        meta["_stall_ticks"] = 0
        meta["_stall_pos"] = None
        player.setPosition(pos)
        self._apply_aux_timeline_volume(cid)
        self._sync_mixer_transport()
        self._refresh_aux_playlist_overlays(relayout=False)

    def _seek_sample_item(self, item, ratio: float, scrubbing: bool = False) -> None:
        if item is None:
            return
        ratio = max(0.0, min(1.0, float(ratio)))
        for cid, meta in self._aux_channel_meta.items():
            if meta.get("item") is not item:
                continue
            start, end = self._sample_span(cid)
            span = max(0, end - start)
            self.seek_sample_channel(cid, int(start + ratio * span), scrubbing=scrubbing)
            return

    def _sync_mixer_transport(self) -> None:
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is None:
            return
        live = set(self._aux_channel_meta)
        for cid in panel.strip_ids():
            meta = self._aux_channel_meta.get(cid)
            if meta is None:
                if cid in getattr(self, "_mixer_transport_live", set()) or cid in live:
                    panel.set_channel_transport(
                        cid, playing=False, position_ms=0, duration_ms=0, title=""
                    )
                continue
            player = self._aux_players.get(cid)
            if player is None:
                continue
            start, end = self._sample_span(cid)
            rel_dur = max(0, end - start)
            rel_pos = max(0, min(rel_dur, int(player.position()) - start))
            panel.set_channel_transport(
                cid,
                playing=True,
                position_ms=rel_pos,
                duration_ms=rel_dur,
                title=self._sample_title(meta),
            )
        self._mixer_transport_live = set(live)
        on_air: set[str] = set()
        for idx, assigned in enumerate(self._deck_channel_id):
            if (
                self._players[idx].playbackState()
                == QMediaPlayer.PlaybackState.PlayingState
            ):
                on_air.add(assigned)
        if on_air != getattr(self, "_mixer_on_air_ids", None):
            self._mixer_on_air_ids = set(on_air)
            panel.set_program_on_air(on_air)

    def _stop_aux_playback_for_item(self, item) -> bool:
        """Stop any aux one-shot for this playlist item and hide its mini-wave."""
        if item is None:
            return False
        stopped = False
        for cid, meta in list(self._aux_channel_meta.items()):
            if meta.get("item") is not item:
                continue
            player = self._aux_players.get(cid)
            if player is not None:
                try:
                    player.stop()
                except Exception:
                    pass
            self._clear_aux_channel_overlay(cid)
            stopped = True
        return stopped

    def _retarget_playback_after_channel_change(self, item) -> None:
        """After Audio channel reassignment, drop live wave for that item."""
        if item is None:
            return
        self._stop_aux_playback_for_item(item)
        # Item was on the Main air deck — eject so ON AIR wave does not linger.
        if item is self.current_playing_item:
            self._clear_air_deck()

    def _sweep_finished_aux_overlays(self) -> None:
        """Hide mini-waves for aux channels that are no longer playing."""
        if not self._aux_channel_meta:
            return
        finished: list[str] = []
        for cid, meta in list(self._aux_channel_meta.items()):
            player = self._aux_players.get(cid)
            if player is None:
                finished.append(cid)
                continue
            state = player.playbackState()
            if state != QMediaPlayer.PlaybackState.PlayingState:
                finished.append(cid)
                continue
            try:
                status = player.mediaStatus()
            except Exception:
                status = None
            if status == QMediaPlayer.MediaStatus.EndOfMedia:
                finished.append(cid)
                continue
            timeline = meta.get("timeline")
            duration = int(player.duration() or 0)
            if isinstance(timeline, TimelineState) and int(timeline.range_end_ms or 0) > 0:
                duration = int(timeline.range_end_ms)
            elif duration <= 0:
                item = meta.get("item")
                if item is not None:
                    duration = int(get_item_duration(item) or 0)
            if meta.get("_scrubbing"):
                continue
            position = int(player.position())
            if duration > 0 and position >= max(0, duration - 40):
                finished.append(cid)
        if not finished:
            return
        for cid in finished:
            player = self._aux_players.get(cid)
            if player is not None and getattr(player, "is_fx_ringout", lambda: False)():
                continue
            if (
                player is not None
                and player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            ):
                begin = getattr(player, "begin_fx_ringout", None)
                if callable(begin):
                    begin()
                    continue
                try:
                    player.stop()
                except Exception:
                    pass
            self._clear_aux_channel_overlay(cid)

    def _play_file_on_aux(
        self,
        channel_id: str,
        file_path: str,
        *,
        item=None,
        playlist_num: int | None = None,
        start_ms: int | None = None,
    ) -> bool:
        if not file_path or not os.path.isfile(file_path):
            return False
        player = self._release_aux_player_for_retrigger(channel_id)
        if player is None:
            player = self._aux_players.get(channel_id)
        if player is None:
            return False
        self._mix_bus.ensure_running()
        try:
            player.playbackStateChanged.disconnect()
        except TypeError:
            pass
        try:
            player.mediaStatusChanged.disconnect()
        except TypeError:
            pass
        # Fresh replacement already has no source; reused player needs a hard stop.
        if player.source().isValid():
            try:
                player.stop()
            except Exception:
                pass

        # Persist latest preview/air markers for this instance before take.
        if item is not None:
            preview_item = getattr(self, "_preview_item", None)
            if preview_item is item and getattr(self, "_preview_file_path", None):
                self._save_timeline_for_path(
                    self._preview_displayed_track_path or self._preview_file_path,
                    self.preview_waveform,
                )
            elif (
                self.current_playing_item is item
                and getattr(self, "_current_file_path", None)
            ):
                self._save_timeline_for_path(self._current_file_path, self.waveform)

        timeline = self._resolve_timeline_for_play(item, file_path)
        range_start = int(timeline.range_start_ms or 0)
        range_end = int(timeline.range_end_ms or 0)
        if start_ms is None:
            play_start = range_start
        else:
            play_start = int(start_ms)
            if range_end > 0:
                play_start = max(range_start, min(play_start, max(range_start, range_end - 1)))
            else:
                play_start = max(range_start, play_start)

        self._apply_item_dsp_to_player(player, item, file_path)
        player.setSource(QUrl.fromLocalFile(file_path))
        player.audioOutput().setMuted(bool(self._air_no_output))
        if play_start > 0:
            player.setPosition(play_start)
        player.play()
        self._aux_channel_meta[channel_id] = {
            "path": os.path.abspath(file_path),
            "item": item,
            "playlist": playlist_num,
            "timeline": timeline,
        }
        self._apply_aux_timeline_volume(channel_id)

        def _on_aux_state(state, *, cid=channel_id):
            self._update_playback_keep_awake()
            if state == QMediaPlayer.PlaybackState.StoppedState:
                self._clear_aux_channel_overlay(cid)

        def _on_aux_media_status(status, *, cid=channel_id):
            if status == QMediaPlayer.MediaStatus.EndOfMedia:
                player = self._aux_players.get(cid)
                if (
                    player is not None
                    and player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
                ):
                    try:
                        player.stop()
                    except Exception:
                        pass
                self._clear_aux_channel_overlay(cid)

        player.playbackStateChanged.connect(_on_aux_state)
        player.mediaStatusChanged.connect(_on_aux_media_status)
        # Fill missing trim end from probed duration so range-end tick can finish.
        timeline = self._aux_channel_meta[channel_id].get("timeline")
        probed = int(player.duration() or 0)
        if (
            isinstance(timeline, TimelineState)
            and int(timeline.range_end_ms or 0) <= 0
            and probed > 0
        ):
            self._aux_channel_meta[channel_id]["timeline"] = TimelineState(
                range_start_ms=int(timeline.range_start_ms or 0),
                range_end_ms=probed,
                fade_in_ms=int(timeline.fade_in_ms or 0),
                fade_out_ms=int(timeline.fade_out_ms or 0),
            )
        self._refresh_aux_playlist_overlays(relayout=True)
        self._sync_mixer_transport()
        return True

    def _apply_preview_output_volume(self, volume: float) -> None:
        volume = max(0.0, min(1.0, volume))
        self._preview_output.setVolume(volume)
        self._preview_output.setMuted(self._preview_no_output)

    def _set_preview_output_volume(self, volume: float) -> None:
        self._preview_volume_fader.sync_volume(volume)
        self._apply_preview_output_volume(volume)

    def _apply_browser_output_volume(self, volume: float) -> None:
        volume = max(0.0, min(1.0, volume))
        self._browser_output.setVolume(volume)
        self._browser_output.setMuted(self._browser_no_output)

    def _setup_audio_output_devices(self) -> None:
        populate_audio_output_combo(
            self.air_output_combo,
            saved_device_id=self._air_output_device_id,
        )
        populate_audio_output_combo(
            self.preview_output_combo,
            saved_device_id=self._preview_output_device_id,
        )
        populate_audio_output_combo(
            self.browser_output_combo,
            saved_device_id=self._browser_output_device_id,
        )
        self.air_output_combo.currentIndexChanged.connect(self._on_air_output_device_changed)
        self.preview_output_combo.currentIndexChanged.connect(
            self._on_preview_output_device_changed
        )
        self.browser_output_combo.currentIndexChanged.connect(
            self._on_browser_output_device_changed
        )
        self._apply_air_output_from_id(combo_selected_device_id(self.air_output_combo))
        self._apply_preview_output_from_id(combo_selected_device_id(self.preview_output_combo))
        self._apply_browser_output_from_id(combo_selected_device_id(self.browser_output_combo))

    def _apply_startup_output_defaults(self) -> None:
        """Every launch starts silent, with AUTO playback off."""
        self._preview_autoplay = False
        self._browser_autoplay = False
        for name in ("btn_preview_autoplay", "btn_browser_autoplay"):
            button = getattr(self, name, None)
            if button is None:
                continue
            button.blockSignals(True)
            button.setChecked(False)
            button.blockSignals(False)
        for name in ("air_output_combo", "preview_output_combo", "browser_output_combo"):
            combo = getattr(self, name, None)
            if combo is None:
                continue
            populate_audio_output_combo(combo, saved_device_id=NO_OUTPUT_DEVICE_ID)
        self._air_output_device_id = NO_OUTPUT_DEVICE_ID
        self._preview_output_device_id = NO_OUTPUT_DEVICE_ID
        self._browser_output_device_id = NO_OUTPUT_DEVICE_ID
        self._apply_air_output_from_id(NO_OUTPUT_DEVICE_ID)
        self._apply_preview_output_from_id(NO_OUTPUT_DEVICE_ID)
        self._apply_browser_output_from_id(NO_OUTPUT_DEVICE_ID)

    def refresh_audio_output_devices(self) -> None:
        """Re-scan system audio outputs and refresh all device combos."""
        combos = []
        for name in ("air_output_combo", "preview_output_combo", "browser_output_combo"):
            combo = getattr(self, name, None)
            if combo is not None:
                combos.append(combo)
        if not combos:
            return
        refresh_audio_output_combos(*combos)
        self._air_output_device_id = combo_selected_device_id(self.air_output_combo)
        self._preview_output_device_id = combo_selected_device_id(self.preview_output_combo)
        self._browser_output_device_id = combo_selected_device_id(self.browser_output_combo)
        self._apply_air_output_from_id(self._air_output_device_id)
        self._apply_preview_output_from_id(self._preview_output_device_id)
        self._apply_browser_output_from_id(self._browser_output_device_id)

    def _apply_air_output_from_id(self, device_id: bytes | None) -> None:
        self._air_no_output = is_no_output_device(device_id)
        if self._air_no_output:
            for output in self._outputs:
                output.setMuted(True)
            for player in self._aux_players.values():
                player.audioOutput().setMuted(True)
            for player in self._aux_tail_players():
                player.audioOutput().setMuted(True)
            self._mix_bus.set_muted(True)
            mixer = getattr(self, "video_mixer", None)
            if mixer is not None:
                mixer.apply_output_device()
            return
        device = find_audio_output(device_id)
        self._mix_bus.set_device(device)
        self._mix_bus.set_muted(False)
        self._on_mix_bus_sample_rate(self._mix_bus.sample_rate())
        self._mix_bus.ensure_running()
        for output in self._outputs:
            output.setMuted(False)
        for player in self._aux_players.values():
            player.audioOutput().setMuted(False)
        for player in self._aux_tail_players():
            player.audioOutput().setMuted(False)
        if hasattr(self, "volume_fader"):
            self._reapply_output_volume()
        else:
            for output in self._outputs:
                output.setVolume(self._playback_volume)
        mixer = getattr(self, "video_mixer", None)
        if mixer is not None:
            mixer.apply_output_device()

    def _apply_preview_output_from_id(self, device_id: bytes | None) -> None:
        self._preview_no_output = is_no_output_device(device_id)
        if self._preview_no_output:
            self._preview_output.setMuted(True)
            return
        self._preview_output.setDevice(find_audio_output(device_id))
        self._preview_output.setMuted(False)
        if hasattr(self, "_preview_volume_fader"):
            volume = (
                self._preview_volume_fader.current_volume
                if self._preview_volume_fader.is_active
                else self._preview_playback_volume
            )
        else:
            volume = self._preview_playback_volume
        self._apply_preview_output_volume(volume)

    def _apply_browser_output_from_id(self, device_id: bytes | None) -> None:
        self._browser_no_output = is_no_output_device(device_id)
        if self._browser_no_output:
            self._browser_output.setMuted(True)
            return
        self._browser_output.setDevice(find_audio_output(device_id))
        self._browser_output.setMuted(False)
        self._apply_browser_output_volume(self._browser_playback_volume)

    def _on_air_output_device_changed(self, _index: int) -> None:
        device_id = combo_selected_device_id(self.air_output_combo)
        self._air_output_device_id = device_id
        self._apply_air_output_from_id(device_id)

    def _on_preview_output_device_changed(self, _index: int) -> None:
        device_id = combo_selected_device_id(self.preview_output_combo)
        self._preview_output_device_id = device_id
        self._apply_preview_output_from_id(device_id)

    def _on_browser_output_device_changed(self, _index: int) -> None:
        device_id = combo_selected_device_id(self.browser_output_combo)
        self._browser_output_device_id = device_id
        self._apply_browser_output_from_id(device_id)

    def _apply_outgoing_volume(self, volume: float) -> None:
        idx = self._crossfade_outgoing_idx
        if idx is not None:
            self._apply_player_volume(idx, volume)

    def _apply_incoming_volume(self, volume: float) -> None:
        idx = self._crossfade_incoming_idx
        if idx is None:
            return
        # Transition fader ramps 0 → master; multiply by track envelope so
        # waveform fadein/fadeout still shape the incoming deck during XFADE.
        if self._timeline_fades_enabled() and self._playback_volume > 1e-9:
            pos = self._players[idx].position()
            envelope = self._volume_for_position(pos)
            volume = (volume / self._playback_volume) * envelope
        self._apply_player_volume(idx, volume)

    def _apply_output_volume(self, volume: float) -> None:
        volume = max(0.0, min(1.0, volume))
        self._output_volume = volume
        if self._crossfade_active or self._high_cut_active:
            return
        self._apply_player_volume(self._active_player_idx, volume)

    def _set_output_volume(self, volume: float) -> None:
        self.volume_fader.sync_volume(volume)
        self._apply_output_volume(volume)

    def _reapply_output_volume(self) -> None:
        if self._crossfade_active or self._high_cut_active:
            return
        if self.volume_fader.is_active:
            self._apply_output_volume(self.volume_fader.current_volume)
        else:
            self._apply_output_volume(self._output_volume)

    def setup_shortcuts(self):
        QApplication.instance().installEventFilter(self)

    def _setup_fade_preset_shortcuts(self) -> None:
        for shortcut in self._fade_preset_shortcuts:
            shortcut.setEnabled(False)
            shortcut.deleteLater()
        self._fade_preset_shortcuts = []
        for index, (sequence, _default_ms) in enumerate(FADE_PRESET_SHORTCUTS):
            if index >= len(self._fade_presets_ms):
                break
            preset_ms = int(self._fade_presets_ms[index])
            shortcut = QShortcut(QKeySequence(sequence), self)
            shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
            shortcut.activated.connect(lambda ms=preset_ms: self.apply_fade_preset(ms))
            self._fade_preset_shortcuts.append(shortcut)

    def apply_fade_preset(self, ms: int) -> None:
        ms = max(0, min(5000, int(ms)))
        self.fade_duration_spin.blockSignals(True)
        self.fade_duration_spin.setValue(ms)
        self.fade_duration_spin.blockSignals(False)
        self._sync_air_fade_presets()
        self._sync_mode_readout()
        self.save_config()

    def step_fade_preset(self, direction: int) -> None:
        """Move to the next (+) or previous (−) air fade preset, wrapping."""
        presets = self._fade_presets_ms
        if not presets:
            return
        current = int(self.fade_duration_spin.value())
        count = len(presets)
        if current in presets:
            idx = (presets.index(current) + int(direction)) % count
        elif int(direction) > 0:
            idx = next((i for i, ms in enumerate(presets) if ms > current), 0)
        else:
            idx = next(
                (i for i in range(count - 1, -1, -1) if presets[i] < current),
                count - 1,
            )
        self.apply_fade_preset(presets[idx])

    def _sync_air_fade_presets(self) -> None:
        buttons = getattr(self, "_air_fade_preset_buttons", None)
        if not buttons:
            return
        current = int(self.fade_duration_spin.value())
        for preset_ms, btn in buttons.items():
            active = preset_ms == current
            btn.blockSignals(True)
            btn.setChecked(active)
            btn.blockSignals(False)
            btn.setProperty("segmentActive", active)
            style = btn.style()
            style.unpolish(btn)
            style.polish(btn)

    def _transport_keys_active(self) -> bool:
        """Space and Esc follow the main window and the floating PDF window."""
        if self.isActiveWindow():
            return True
        script = getattr(self, "_script_window", None)
        return script is not None and script.isActiveWindow()

    def _is_editing_playlist(self) -> bool:
        for playlist in self.playlists:
            if playlist.state() == QAbstractItemView.State.EditingState:
                return True
        return False

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange:
            self._on_playback_occlusion()

    def eventFilter(self, watched, event):
        if getattr(self, "_routing_playlist_nav_key", False):
            return super().eventFilter(watched, event)

        if self._handle_pie_pointer(watched, event):
            return True

        if (
            event.type() == QEvent.Type.MouseButtonPress
            and isinstance(watched, QWidget)
            and hasattr(self, "file_browser")
            and self._widget_belongs_to(watched, self.file_browser)
        ):
            clicked = watched
            QTimer.singleShot(0, lambda widget=clicked: self.file_browser.focus_after_click(widget))

        pie = getattr(self, "_pie_menu", None)
        pie_open = pie is not None and pie.isVisible()
        if (
            pie_open
            and isinstance(event, QKeyEvent)
            and event.type() == QEvent.Type.KeyPress
            and event.key() == Qt.Key.Key_Escape
            and not event.isAutoRepeat()
        ):
            pie.cancel()
            return True

        if (
            event.type() == QEvent.Type.KeyPress
            and isinstance(event, QKeyEvent)
            and not self._is_editing_playlist()
        ):
            if self.isActiveWindow() and pie_open:
                return True
            if self._transport_keys_active():
                if event.key() == Qt.Key.Key_Space and not event.isAutoRepeat():
                    if event.modifiers() & (
                        Qt.KeyboardModifier.ControlModifier
                        | Qt.KeyboardModifier.AltModifier
                        | Qt.KeyboardModifier.MetaModifier
                        | Qt.KeyboardModifier.ShiftModifier
                    ):
                        return False
                    if self._text_input_focused():
                        return False
                    self.handle_space()
                    return True
                if event.key() == Qt.Key.Key_Escape and not event.isAutoRepeat():
                    self.stop()
                    return True
            if not self.isActiveWindow():
                return super().eventFilter(watched, event)

            if (
                event.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right)
                and not self._text_input_focused()
                and QApplication.activePopupWidget() is None
                and QApplication.activeModalWidget() is None
                and self._handle_transition_arrow(event)
            ):
                return True

            playlist = None
            if self._retain_playlist_focus_num is not None:
                playlist = self.get_playlist(self._retain_playlist_focus_num)
            if playlist is None:
                focused = QApplication.focusWidget()
                if isinstance(focused, PlaylistWidget):
                    playlist = focused
            if (
                playlist is not None
                and playlist.isVisible()
                and self._focus_allows_playlist_steal(QApplication.focusWidget())
            ):
                if playlist._is_copy_shortcut(event):
                    self.copy_selected_playlist_tracks(playlist)
                    return True
                if playlist._is_paste_shortcut(event):
                    self.paste_playlist_tracks(playlist)
                    return True

            # Even if Qt focus was stolen during preview load, keep ↑/↓ on the
            # playlist that the user is navigating.
            if (
                self._retain_playlist_focus_num is not None
                and self._is_playlist_nav_key(event.key())
            ):
                playlist = self.get_playlist(self._retain_playlist_focus_num)
                focused = QApplication.focusWidget()
                if (
                    playlist is not None
                    and playlist.isVisible()
                    and self._focus_allows_playlist_steal(focused)
                    and not self._widget_belongs_to(watched, playlist)
                    and not self._widget_belongs_to(focused, playlist)
                ):
                    # Call keyPressEvent directly — sendEvent re-enters this
                    # filter and can recurse (esp. when watched is QWindow).
                    self._routing_playlist_nav_key = True
                    try:
                        playlist.setFocus(Qt.FocusReason.OtherFocusReason)
                        playlist.keyPressEvent(event)
                    finally:
                        self._routing_playlist_nav_key = False
                    return True

        return super().eventFilter(watched, event)

    def _handle_pie_pointer(self, watched, event) -> bool:
        if not isinstance(watched, QWidget):
            return False
        etype = event.type()
        pie = getattr(self, "_pie_menu", None)
        pie_open = pie is not None and pie.isVisible()

        if etype == QEvent.Type.ContextMenu and isinstance(event, QContextMenuEvent):
            if pie_open:
                return True
            if self._pie_hold_origin is not None:
                self._held_context_menu = (watched, QPoint(event.globalPos()))
                return True
            return False

        if not isinstance(event, QMouseEvent):
            return False
        right = Qt.MouseButton.RightButton

        if etype == QEvent.Type.MouseButtonPress and event.button() == right:
            if pie_open:
                return True
            self._begin_pie_hold(watched, event.globalPosition().toPoint())
            return False

        if etype == QEvent.Type.MouseMove and self._pie_hold_origin is not None and not pie_open:
            delta = event.globalPosition().toPoint() - self._pie_hold_origin
            if delta.manhattanLength() > self._PIE_HOLD_SLOP:
                self._cancel_pie_hold()
            return False

        if etype == QEvent.Type.MouseButtonRelease and event.button() == right:
            if pie_open:
                self._held_context_menu = None
                if self._pie_release_armed:
                    self._pie_release_armed = False
                    pie.confirm()
                return True
            self._cancel_pie_hold()
            self._replay_held_context_menu()
            return False
        return False

    def _begin_pie_hold(self, watched: QWidget, global_pos: QPoint) -> None:
        self._cancel_pie_hold()
        self._held_context_menu = None
        if watched.window() is not self or not self._pie_menu_allowed():
            return
        if QApplication.activePopupWidget() is not None:
            return
        self._pie_hold_origin = QPoint(global_pos)
        self._pie_hold_timer.start(self._PIE_HOLD_MS)

    def _cancel_pie_hold(self) -> None:
        self._pie_hold_origin = None
        self._pie_hold_timer.stop()

    def _on_pie_hold_timeout(self) -> None:
        origin = self._pie_hold_origin
        self._pie_hold_origin = None
        if origin is None:
            return
        if not (QApplication.mouseButtons() & Qt.MouseButton.RightButton):
            self._replay_held_context_menu()
            return
        if QApplication.activePopupWidget() is not None or not self._pie_menu_allowed():
            self._held_context_menu = None
            return
        if (QCursor.pos() - origin).manhattanLength() > self._PIE_HOLD_SLOP:
            return
        self._held_context_menu = None
        self._release_press_captures(origin)
        self._open_pie_menu()

    def _replay_held_context_menu(self) -> None:
        held = self._held_context_menu
        self._held_context_menu = None
        if held is None:
            return
        widget, global_pos = held
        if self._handles_own_context_menu(widget):
            return
        local = widget.mapFromGlobal(global_pos)
        QApplication.sendEvent(
            widget,
            QContextMenuEvent(QContextMenuEvent.Reason.Mouse, local, global_pos),
        )

    def _handles_own_context_menu(self, widget: QWidget) -> bool:
        current: QWidget | None = widget
        while isinstance(current, QWidget):
            if callable(getattr(current, "disarm_context_menu", None)):
                return True
            current = current.parentWidget()
        return False

    def _finish_pie_open(self) -> None:
        menu = getattr(self, "_pie_menu", None)
        if menu is None or not menu.isVisible():
            return
        if QApplication.mouseButtons() & Qt.MouseButton.RightButton:
            self._pie_release_armed = True
            return
        menu.confirm()

    def _release_press_captures(self, global_pos: QPoint) -> None:
        widget = QApplication.widgetAt(global_pos)
        while isinstance(widget, QWidget):
            disarm = getattr(widget, "disarm_context_menu", None)
            if callable(disarm):
                disarm()
            cancel_drag = getattr(widget, "cancel_drag", None)
            if callable(cancel_drag):
                cancel_drag()
            widget = widget.parentWidget()

    def _pie_menu_allowed(self) -> bool:
        if not self.isActiveWindow():
            return False
        if QApplication.activeModalWidget() is not None:
            return False
        if self._is_editing_playlist() or self._text_input_focused():
            return False
        return True

    def _text_input_focused(self) -> bool:
        focused = QApplication.focusWidget()
        if not isinstance(focused, QWidget):
            return False
        from PyQt6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QPlainTextEdit, QTextEdit

        return isinstance(
            focused, (QLineEdit, QTextEdit, QPlainTextEdit, QAbstractSpinBox, QComboBox)
        )

    def _open_pie_menu(self) -> None:
        menu = getattr(self, "_pie_menu", None)
        if menu is None or menu.isVisible():
            return
        self._pie_release_armed = False
        menu.open_at(QCursor.pos())
        QTimer.singleShot(0, self._finish_pie_open)

    def _on_pie_menu_closed(self) -> None:
        QTimer.singleShot(0, self._restore_playlist_keyboard_focus)

    def _pie_set_playback(self, mode: str) -> None:
        self.set_playback_mode(mode)
        self.save_config()

    def _pie_set_columns(self, count: int) -> None:
        self.columns_spin.setValue(int(count))
        self.save_config()

    def _pie_toggle_advance(self) -> None:
        box = self.space_advances_checkbox
        box.setChecked(not box.isChecked())
        self.save_config()

    def _pie_set_q(self, q: float) -> None:
        if not self._is_high_cut_mode():
            return
        q = max(HIGH_CUT_Q_MIN, min(HIGH_CUT_Q_MAX, round(float(q), 2)))
        self.high_cut_q_stepper.set_value(q)
        self._sync_mode_readout()
        self.save_config()

    def _pie_pages(self) -> dict[str, PiePage]:
        playback_labels = {"loop": "LOOP", "next": "NEXT", "stop": "STOP"}
        fade_labels = {"sequential": "SEQ", "crossfade": "XFADE", "high_cut": "HCUT"}
        mode = self.playback_mode if self.playback_mode in playback_labels else "next"
        fade = self._fade_mode if self._fade_mode in fade_labels else "sequential"
        ms = int(self.fade_duration_spin.value())
        q = self._high_cut_q()
        columns = int(self.columns_spin.value())
        advance_on = self.space_advances_checkbox.isChecked()
        res_on = self._is_high_cut_mode()

        def playback_item(key: str) -> PieItem:
            return PieItem(
                playback_labels[key],
                current=mode == key,
                on_click=lambda k=key: self._pie_set_playback(k),
            )

        def fade_mode_item(key: str) -> PieItem:
            return PieItem(
                fade_labels[key],
                current=fade == key,
                on_click=lambda k=key: self.on_fade_mode_changed(k),
            )

        fade_items = [
            PieItem(
                fade_preset_label(preset),
                current=ms == preset,
                on_click=lambda value=preset: self.apply_fade_preset(value),
            )
            for preset in self._fade_presets_ms
        ]

        return {
            "root": PiePage(
                items=[
                    PieItem("PLAYBACK", playback_labels[mode], submenu="playback"),
                    PieItem("FADE MODE", fade_labels[fade], submenu="fade_mode"),
                    PieItem("FADE", f"{ms} ms", submenu="fade"),
                    PieItem("RES", f"Q {q:.2f}", enabled=res_on, submenu="res"),
                    PieItem("PLAYLISTS", str(columns), submenu="playlists"),
                    PieItem(
                        "ADVANCE",
                        "ON" if advance_on else "OFF",
                        current=advance_on,
                        on_click=self._pie_toggle_advance,
                    ),
                ],
            ),
            "playback": PiePage(
                playback_labels[mode],
                [playback_item(key) for key in ("next", "stop", "loop")],
                back=True,
            ),
            "fade_mode": PiePage(
                fade_labels[fade],
                [fade_mode_item(key) for key in ("sequential", "crossfade", "high_cut")],
                back=True,
            ),
            "fade": PiePage(f"{ms} ms", fade_items, back=True),
            "res": PiePage(
                f"{q:.2f}",
                [
                    PieItem(
                        high_cut_q_preset_label(preset),
                        current=abs(q - preset) < 0.02,
                        enabled=res_on,
                        on_click=lambda value=preset: self._pie_set_q(value),
                    )
                    for preset in self._q_presets
                ],
                back=True,
            ),
            "playlists": PiePage(
                str(columns),
                [
                    PieItem(
                        str(count),
                        current=columns == count,
                        on_click=lambda value=count: self._pie_set_columns(value),
                    )
                    for count in range(1, MAX_PLAYLISTS + 1)
                ],
                back=True,
            ),
        }

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()

    def dropEvent(self, event: QDropEvent):
        pos = event.position().toPoint()
        widget_at_pos = self.childAt(pos)

        target_playlist = None
        while widget_at_pos:
            if isinstance(widget_at_pos, PlaylistWidget):
                target_playlist = widget_at_pos
                break
            widget_at_pos = widget_at_pos.parentWidget()

        if not target_playlist:
            target_playlist = self.playlists[0]

        from PyQt6.QtGui import QCursor

        vp_pos = target_playlist.viewport().mapFromGlobal(QCursor.pos())
        target_item = target_playlist.itemAt(vp_pos)
        with self.playlist_edit():
            self._drop_audio_on_playlist(event, target_playlist, target_item)
        return

    def _drop_audio_on_playlist(self, event: QDropEvent, target_playlist, target_item) -> None:
        if target_item is not None and is_item_placeholder(target_item):
            assigned = False
            for url in event.mimeData().urls():
                file_path = url.toLocalFile()
                if is_audio_file(file_path) or is_pdf_file(file_path):
                    if target_playlist.assign_file_to_item(target_item, file_path):
                        assigned = True
                    break
            target_playlist._clear_drop_indicator()
            if assigned:
                target_playlist.tracksChanged.emit()
            self.refresh_playlist_footer(target_playlist)
            if assigned:
                self.save_project()
            event.acceptProposedAction()
            return

        insert_row = target_playlist.drop_insert_row()
        target_playlist._clear_drop_indicator()
        for url in event.mimeData().urls():
            file_path = url.toLocalFile()
            if is_audio_file(file_path) or is_pdf_file(file_path):
                target_playlist.add_file(file_path, row=insert_row)
                insert_row += 1
        self.refresh_playlist_footer(target_playlist)
        event.acceptProposedAction()

    def setup_ui(self):
        MainWindowUi().setup_ui(self)
        self._setup_audio_mixer_panel()
        self._setup_audio_fx_window()
        self._setup_playlist_mixer_splitter()

    def _setup_playlist_mixer_splitter(self) -> None:
        splitter = getattr(self, "playlist_mixer_splitter", None)
        if splitter is None:
            return
        splitter.splitterMoved.connect(self._on_playlist_mixer_splitter_moved)
        if not hasattr(self, "_playlist_mixer_splitter_save_timer"):
            self._playlist_mixer_splitter_save_timer = QTimer(self)
            self._playlist_mixer_splitter_save_timer.setSingleShot(True)
            self._playlist_mixer_splitter_save_timer.timeout.connect(
                self._save_playlist_mixer_splitter_sizes
            )

    def _on_playlist_mixer_splitter_moved(self, *_args) -> None:
        if self._restoring_config or self._shutting_down:
            return
        self._capture_playlist_mixer_splitter_sizes()
        timer = getattr(self, "_playlist_mixer_splitter_save_timer", None)
        if timer is not None:
            timer.start(300)

    def _playlist_mixer_splitter_widget_count(self) -> int:
        # playlist0, audio mixer, playlist1, playlist2, …
        return MAX_PLAYLISTS + 1

    def _capture_playlist_mixer_splitter_sizes(self) -> None:
        splitter = getattr(self, "playlist_mixer_splitter", None)
        if splitter is None:
            return
        sizes = [int(value) for value in splitter.sizes()]
        expected = self._playlist_mixer_splitter_widget_count()
        if len(sizes) != expected or sum(sizes) <= 0:
            return
        # Keep last known widths for currently hidden panes so restore stays stable.
        previous = self._playlist_mixer_saved_splitter
        if isinstance(previous, list) and len(previous) == expected:
            merged: list[int] = []
            for index, size in enumerate(sizes):
                widget = splitter.widget(index)
                if widget is not None and not widget.isVisibleTo(splitter):
                    merged.append(max(160, int(previous[index])))
                else:
                    merged.append(
                        max(160, size)
                        if size > 0
                        else max(160, int(previous[index]))
                    )
            sizes = merged
        self._playlist_mixer_saved_splitter = sizes

    def _save_playlist_mixer_splitter_sizes(self) -> None:
        self._capture_playlist_mixer_splitter_sizes()
        if self._config_ready and not self._restoring_config and not self._shutting_down:
            self.save_config()

    def _restore_playlist_mixer_splitter_sizes(self, sizes: list[int] | None = None) -> None:
        splitter = getattr(self, "playlist_mixer_splitter", None)
        if splitter is None:
            return
        expected = self._playlist_mixer_splitter_widget_count()
        raw = sizes if sizes is not None else self._playlist_mixer_saved_splitter
        if not (isinstance(raw, list) and len(raw) == expected):
            return
        applied = [max(160, int(value)) for value in raw]
        self._playlist_mixer_saved_splitter = applied
        splitter.setSizes(applied)

    def _capture_mixer_main_splitter_sizes(self) -> None:
        mixer = getattr(self, "video_mixer", None)
        if mixer is None or mixer.main_splitter is None:
            return
        if mixer.model.panel_collapsed:
            if mixer.model.splitter_main and len(mixer.model.splitter_main) == 2:
                self._mixer_main_saved_splitter = [
                    int(mixer.model.splitter_main[0]),
                    int(mixer.model.splitter_main[1]),
                ]
            return
        sizes = mixer.main_splitter.sizes()
        if len(sizes) == 2 and sizes[1] > 0:
            self._mixer_main_saved_splitter = [int(sizes[0]), int(sizes[1])]
            mixer.model.splitter_main = list(self._mixer_main_saved_splitter)
            mixer.model.panel_width = int(sizes[1])

    def _schedule_mixer_main_splitter_config_save(self) -> None:
        if self._restoring_config or self._shutting_down or not self._config_ready:
            return
        if not hasattr(self, "_mixer_main_splitter_save_timer"):
            self._mixer_main_splitter_save_timer = QTimer(self)
            self._mixer_main_splitter_save_timer.setSingleShot(True)
            self._mixer_main_splitter_save_timer.timeout.connect(self.save_config)
        self._mixer_main_splitter_save_timer.start(400)

    def _restore_mixer_main_splitter_sizes(self, sizes: list[int] | None = None) -> None:
        """Re-apply PDF / video-mixer side width after window geometry settles."""
        mixer = getattr(self, "video_mixer", None)
        if mixer is None or mixer.main_splitter is None or mixer.model.panel_collapsed:
            return
        raw = sizes if sizes is not None else self._mixer_main_saved_splitter
        if not (isinstance(raw, list) and len(raw) == 2):
            if mixer.model.splitter_main and len(mixer.model.splitter_main) == 2:
                raw = list(mixer.model.splitter_main)
            else:
                return
        right = max(280, int(raw[1]))
        total = max(0, mixer.main_splitter.width())
        if total <= 0:
            QTimer.singleShot(0, lambda: self._restore_mixer_main_splitter_sizes(raw))
            return
        left = max(200, total - right)
        applied = [left, right]
        mixer.main_splitter.setSizes(applied)
        mixer.model.splitter_main = applied
        mixer.model.panel_width = right
        self._mixer_main_saved_splitter = applied

    def _setup_audio_mixer_panel(self) -> None:
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is None:
            return
        panel.addProgramRequested.connect(
            lambda: self.add_mixer_channel(CHANNEL_KIND_PROGRAM)
        )
        panel.addSampleRequested.connect(
            lambda: self.add_mixer_channel(CHANNEL_KIND_SAMPLE)
        )
        panel.removeChannelRequested.connect(self.remove_mixer_channel)
        panel.channelRenameRequested.connect(self.rename_mixer_channel)
        panel.channelKindRequested.connect(self.set_mixer_channel_kind)
        panel.channelFaderChanged.connect(self._set_mixer_channel_fader)
        panel.channelMuteChanged.connect(self._set_mixer_channel_mute)
        panel.sampleStopRequested.connect(self.stop_sample_channel)
        panel.sampleRewindRequested.connect(self.rewind_sample_channel)
        panel.sampleSeekRequested.connect(
            lambda cid, rel_ms: self._seek_sample_relative(cid, rel_ms)
        )
        panel.masterVolumeChanged.connect(self._on_mixer_master_volume)
        panel.limiterBypassChanged.connect(self._on_limiter_bypass)
        panel.limiterThresholdChanged.connect(self._on_limiter_threshold)
        panel.masterEqRequested.connect(self.toggle_master_eq_window)
        panel.channelMidiLearnRequested.connect(self._midi_learn_mixer_fader)
        panel.channelMidiClearRequested.connect(self._midi_clear_mixer_fader)
        panel.channelMidiLearnCancelRequested.connect(
            lambda _cid: self._midi.cancel_learn() if hasattr(self, "_midi") else None
        )
        panel.channelMidiRangeRequested.connect(self._midi_edit_mixer_fader_range)
        panel.masterMidiLearnRequested.connect(self._midi_learn_master)
        panel.masterMidiClearRequested.connect(self._midi_clear_master)
        panel.masterMidiLearnCancelRequested.connect(
            lambda: self._midi.cancel_learn() if hasattr(self, "_midi") else None
        )
        panel.masterMidiRangeRequested.connect(self._midi_edit_master_range)
        self._refresh_mixer_panel()

    def _setup_audio_fx_window(self) -> None:
        win = getattr(self, "eq_window", None)
        if win is None:
            return
        win.visibilityChanged.connect(self._sync_audio_fx_chrome)
        win.closedByUser.connect(self._on_audio_fx_closed)

    def toggle_eq_window(self, _checked: bool = False) -> None:
        win = getattr(self, "eq_window", None)
        self._set_panel_visible(win, not (win.isVisible() if win is not None else False))

    def toggle_track_props_window(self, _checked: bool = False) -> None:
        """Show or hide track properties (EQ / reverb / delay) for the active item."""
        window = getattr(self, "_track_eq_fx_window", None)
        if window is not None and window.isVisible():
            window.hide()
            self._sync_audio_fx_buttons()
            return
        item = self._track_props_target_item()
        if item is None:
            self._sync_audio_fx_buttons()
            return
        track_id = ensure_item_track_id(item)
        if not track_id:
            self._sync_audio_fx_buttons()
            return
        self.open_track_eq_fx(track_id)
        self._sync_audio_fx_buttons()

    def _track_props_target_item(self):
        """Prefer air/sample on-air item, then preview, then playlist selection."""
        if self.current_playing_item is not None:
            return self.current_playing_item
        for meta in getattr(self, "_aux_channel_meta", {}).values():
            item = meta.get("item")
            if item is not None:
                return item
        preview = getattr(self, "_preview_item", None)
        if preview is not None:
            return preview
        focused = self._focused_playlist() if hasattr(self, "_focused_playlist") else None
        if focused is not None:
            current = focused.currentItem()
            if current is not None:
                return current
        for playlist in getattr(self, "playlists", []) or []:
            current = playlist.currentItem()
            if current is not None:
                return current
        return None

    def toggle_mixer_window(self, _checked: bool = False) -> None:
        panel = getattr(self, "audio_mixer_panel", None)
        self._set_mixer_window_visible(
            not (panel.isVisible() if panel is not None else False)
        )

    def _set_eq_window_visible(self, visible: bool) -> None:
        self._set_panel_visible(getattr(self, "eq_window", None), visible)

    def _set_mixer_window_visible(self, visible: bool) -> None:
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is None:
            return
        panel.setVisible(bool(visible))
        if visible:
            QTimer.singleShot(0, self._restore_playlist_mixer_splitter_sizes)
        else:
            self._capture_playlist_mixer_splitter_sizes()
        self._sync_audio_fx_chrome()
        self._save_audio_fx_config()

    def _set_panel_visible(self, win, visible: bool) -> None:
        if win is None:
            return
        if visible:
            win.present()
        else:
            win.hide()
        self._sync_audio_fx_chrome()
        self._save_audio_fx_config()

    def _on_audio_fx_closed(self) -> None:
        self._sync_audio_fx_chrome()
        self._save_audio_fx_config()

    def _save_audio_fx_config(self) -> None:
        if not self._config_ready or self._restoring_config or self._shutting_down:
            return
        self.save_config()

    def _sync_audio_fx_chrome(self) -> None:
        self._sync_audio_fx_buttons()
        self._sync_view_menu_actions()

    def _sync_audio_fx_buttons(self) -> None:
        for target, button in (
            (
                getattr(self, "_track_eq_fx_window", None),
                getattr(self, "btn_open_eq", None),
            ),
            (
                getattr(self, "audio_mixer_panel", None),
                getattr(self, "btn_open_mixer", None),
            ),
        ):
            if button is None:
                continue
            active = bool(target is not None and target.isVisible())
            button.blockSignals(True)
            button.setChecked(active)
            button.blockSignals(False)
            button.setProperty("segmentActive", active)
            style = button.style()
            style.unpolish(button)
            style.polish(button)

    def _apply_saved_panel_geometry(self, win, raw) -> None:
        if win is None or not (
            isinstance(raw, list)
            and len(raw) == 4
            and all(
                isinstance(value, (int, float)) and not isinstance(value, bool)
                for value in raw
            )
        ):
            return
        x, y, width, height = (int(value) for value in raw)
        if width >= win.minimumWidth() and height >= win.minimumHeight():
            win.setGeometry(x, y, width, height)

    def _restore_audio_fx_window(self, config: dict) -> None:
        eq = getattr(self, "eq_window", None)
        mixer = getattr(self, "audio_mixer_panel", None)
        self._apply_saved_panel_geometry(eq, config.get("eq_window_geometry"))
        has_new = "eq_window_visible" in config or "mixer_window_visible" in config
        if not has_new:
            if config.get("audio_fx_visible") is True:
                tab = config.get("audio_fx_tab", 0)
                if tab == 1:
                    if mixer is not None:
                        mixer.show()
                else:
                    self._apply_saved_panel_geometry(
                        eq, config.get("audio_fx_geometry")
                    )
                    if eq is not None:
                        eq.show()
            elif mixer is not None:
                # Docked mixer is part of the main layout by default.
                mixer.show()
            return
        if config.get("eq_window_visible") is True and eq is not None:
            eq.show()
        if mixer is not None:
            # Default on: only hide when the saved flag is explicitly false.
            mixer.setVisible(config.get("mixer_window_visible") is not False)

    def _on_mixer_master_volume(self, volume: float) -> None:
        self._on_master_volume_changed(volume)

    def _on_limiter_bypass(self, bypass: bool) -> None:
        self._mix_bus.limiter.set_bypass(bool(bypass))
        self.save_config()

    def _on_limiter_threshold(self, threshold: float) -> None:
        self._mix_bus.limiter.set_threshold(float(threshold))
        if not hasattr(self, "_limiter_save_timer"):
            self._limiter_save_timer = QTimer(self)
            self._limiter_save_timer.setSingleShot(True)
            self._limiter_save_timer.timeout.connect(self.save_config)
        self._limiter_save_timer.start(400)

    def _sync_mixer_midi_labels(self) -> None:
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is None or not hasattr(self, "_midi"):
            return
        for info in self._mixer_channels:
            cid = str(info["id"])
            binding = self._midi.binding_for(mixer_fader_target(cid))
            panel.set_channel_midi_label(
                cid,
                None if binding is None else binding.label(value_kind="fader_db"),
            )
        master_binding = self._midi_binding_for_master()
        panel.master_strip.set_midi_binding_label(
            None
            if master_binding is None
            else master_binding.label(value_kind="master_linear"),
        )

    def _setup_analysis_status_ui(self) -> None:
        bar = self.statusBar()
        bar.setObjectName("analysisStatusBar")
        self._analysis_status_label = QLabel("")
        self._analysis_status_label.setObjectName("analysisStatusLabel")
        self._analysis_progress = QProgressBar()
        self._analysis_progress.setObjectName("analysisProgressBar")
        self._analysis_progress.setMinimumWidth(140)
        self._analysis_progress.setMaximumWidth(220)
        self._analysis_progress.setFixedHeight(14)
        self._analysis_progress.setTextVisible(True)
        self._analysis_progress.setFormat("%v / %m")
        self._analysis_progress.hide()
        self._analysis_status_label.hide()
        bar.addWidget(self._analysis_status_label, 1)
        bar.addPermanentWidget(self._analysis_progress)

    def _on_analysis_progress(self, done: int, total: int) -> None:
        total = max(1, int(total))
        done = max(0, min(int(done), total))
        self._analysis_progress.setMaximum(total)
        self._analysis_progress.setValue(done)
        if not self._analysis_progress.isVisible():
            self._analysis_progress.show()

    def _on_analysis_busy(self, busy: bool) -> None:
        if busy:
            self._analysis_progress.show()
            self._analysis_status_label.show()
        else:
            # Keep final message briefly, then clear
            QTimer.singleShot(2500, self._clear_analysis_status_if_idle)

    def _on_analysis_status(self, message: str) -> None:
        self._analysis_status_label.setText(message)
        self._analysis_status_label.show()
        self.statusBar().showMessage(message, 0)

    def _clear_analysis_status_if_idle(self) -> None:
        if self.file_analyzer.is_busy:
            return
        self._analysis_progress.hide()
        self._analysis_progress.setValue(0)
        self._analysis_status_label.hide()
        self._analysis_status_label.clear()
        self.statusBar().clearMessage()

    def _setup_air_spectrum(self) -> None:
        """Poll post-EQ spectrum bins from the PCM air player (no second PyAV reader)."""
        for player in self._players:
            player.set_spectrum_enabled(True)
        for player in getattr(self, "_aux_players", {}).values():
            player.set_spectrum_enabled(True)
        self._spectrum_timer = QTimer(self)
        self._spectrum_timer.setInterval(80)
        self._spectrum_timer.timeout.connect(self._poll_air_spectrum)
        self._spectrum_timer.start()

    def _clear_air_spectrum(self) -> None:
        self._spectrum_smooth = None
        if hasattr(self, "file_properties_panel"):
            self.file_properties_panel.set_spectrum(None, None)
        props = getattr(self, "_track_eq_fx_window", None)
        if props is not None:
            props.set_spectrum(None, None)

    def _spectrum_snapshot_for_props_key(self, key: str):
        """Best live spectrum for the track open in Track Properties."""
        if not key:
            return None
        for player, path, item in self._iter_live_dsp_targets():
            if not self._player_matches_settings_key(key, path, item):
                continue
            if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                continue
            snap = player.spectrum_bins_snapshot()
            if snap is not None:
                return snap
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return self.player.spectrum_bins_snapshot()
        return None

    def _poll_air_spectrum(self) -> None:
        props = getattr(self, "_track_eq_fx_window", None)
        props_visible = bool(props is not None and props.isVisible())
        panel_visible = bool(
            hasattr(self, "file_properties_panel")
            and self.file_properties_panel.isVisible()
            and not self.file_properties_panel.is_bypassed()
        )
        if not props_visible and not panel_visible:
            return

        try:
            import numpy as np
        except Exception:
            return

        panel_snap = None
        if panel_visible:
            if self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState:
                if self._spectrum_smooth is not None:
                    self._clear_air_spectrum()
            else:
                panel_snap = self.player.spectrum_bins_snapshot()

        props_snap = None
        if props_visible:
            props_snap = self._spectrum_snapshot_for_props_key(props.track_key())
            if props_snap is None and panel_snap is not None:
                props_snap = panel_snap
            if props_snap is None:
                props.set_spectrum(None, None)

        snap = props_snap or panel_snap
        if snap is None:
            return
        freqs, db = snap
        try:
            if self._spectrum_smooth is None or self._spectrum_smooth.shape != db.shape:
                self._spectrum_smooth = db
            else:
                rising = db > self._spectrum_smooth
                alpha = np.where(rising, 0.45, 0.2)
                self._spectrum_smooth = self._spectrum_smooth + alpha * (db - self._spectrum_smooth)
            if panel_visible:
                self.file_properties_panel.set_spectrum(freqs, self._spectrum_smooth)
            if props_visible and props_snap is not None:
                props.set_spectrum(freqs, self._spectrum_smooth)
            if self._master_eq_window is not None:
                self._master_eq_window.set_spectrum(freqs, self._spectrum_smooth)
        except Exception:
            pass

    def toggle_master_eq_window(self) -> None:
        """Show/hide the master EQ floating window."""
        if self._master_eq_window is None:
            self._master_eq_window = MasterEqWindow(self)
            self._master_eq_window.eqChanged.connect(self._on_master_eq_changed)
            self._master_eq_window.presetsChanged.connect(self._on_master_eq_presets_changed)
            self._master_eq_window.set_presets(
                self._master_eq_presets,
                current=self._master_eq_preset_name,
            )
            # Load saved state if available
            if self._master_eq_state:
                from app.eq_state import EqState as _EqState
                saved = _EqState.from_dict(self._master_eq_state)
                self._master_eq_window.set_state(saved)
                self._master_eq.set_state(saved)
        if self._master_eq_window.isVisible():
            self._master_eq_window.hide()
        else:
            self._master_eq_window.show()
            self._master_eq_window.raise_()
            self._master_eq_window.activateWindow()

    def _wire_script_view(self, view: PdfScriptView) -> None:
        view.set_services(
            track_info=self._script_track_info,
            resolve_drop=self._script_drop_tracks,
            import_pdf=self._import_script_pdf,
            describe_drop=self._script_drop_labels,
        )
        view.sheetChanged.connect(self._on_script_sheet_changed)
        view.trackFocusRequested.connect(self._focus_script_track)
        view.cueInspectRequested.connect(self.open_track_eq_fx)
        view.cueStepRequested.connect(self.step_pdf_cue)
        view.followSelectionChanged.connect(self._on_script_follow_toggled)
        view.spaceStepChanged.connect(self._on_script_space_step_toggled)
        self._bind_script_midi_buttons(view)
        view.set_follow_selection(self._script_follow_selection)
        view.set_space_step(self._script_space_step)
        view.set_state(self._script_sheet)

    def ensure_script_panel(self) -> PdfScriptView:
        """Docked concert-script PDF (scenario for the whole show)."""
        if self._script_panel is None:
            self._script_panel = PdfScriptView(self, mode="script")
            self._wire_script_view(self._script_panel)
        return self._script_panel

    def ensure_document_panel(self) -> PdfScriptView:
        """Docked playlist-document preview tab."""
        if self._document_panel is None:
            self._document_panel = PdfScriptView(self, mode="document")
            self._document_panel.set_services(
                track_info=None,
                resolve_drop=None,
                import_pdf=None,
            )
        return self._document_panel

    def _ensure_script_window(self) -> PdfScriptWindow:
        if self._script_window is None:
            self._script_window = PdfScriptWindow(self)
            self._script_window.attach_decks(self)
            self._wire_script_view(self._script_window.view)
        return self._script_window

    def _script_views(self) -> list[PdfScriptView]:
        """Concert-script views (docked panel + optional floating window)."""
        views: list[PdfScriptView] = []
        if self._script_panel is not None:
            views.append(self._script_panel)
        if self._script_window is not None:
            views.append(self._script_window.view)
        return views

    def _show_playlist_document(self, item) -> None:
        """Open a playlist PDF in the Document side tab."""
        if item is None or not is_item_document(item):
            return
        path = get_item_file_path(item)
        if not path or not os.path.isfile(path):
            return
        panel = self.ensure_document_panel()
        panel.open_pdf_path(path, quiet=True)
        mixer = getattr(self, "video_mixer", None)
        if mixer is None:
            return
        if getattr(mixer.model, "panel_collapsed", False):
            expand = getattr(mixer, "expand_panel", None)
            if callable(expand):
                expand()
        tabs = getattr(mixer, "side_tabs", None)
        if tabs is not None:
            index = tabs.indexOf(panel)
            if index >= 0:
                tabs.setCurrentIndex(index)

    def _sync_script_views(self, source) -> None:
        for view in self._script_views():
            if view is source:
                continue
            view.set_state(self._script_sheet)

    def _set_script_window_visible(self, visible: bool) -> None:
        window = self._ensure_script_window()
        if visible:
            window.show()
            window.raise_()
            window.activateWindow()
        else:
            window.hide()

    def _on_script_sheet_changed(self, state) -> None:
        source = self.sender()
        if isinstance(state, dict):
            self._script_sheet = copy.deepcopy(state)
        else:
            self._script_sheet = None
        self._sync_script_views(source)
        try:
            if self._script_ids_minted:
                self._script_ids_minted = False
                self.project.save_raw(self._build_project_state())
                return
            self.project.save_script_patch(self._script_sheet)
            self._project_dirty = True
        except Exception as exc:
            print(f"Error saving PDF script: {exc}")

    def _script_track_info(self, track_id: str) -> dict | None:
        wanted = str(track_id or "").strip()
        if not wanted:
            return None
        for playlist in getattr(self, "playlists", []) or []:
            for row in range(playlist.count()):
                item = playlist.item(row)
                if get_item_track_id(item) != wanted:
                    continue
                channel_id = get_item_audio_channel_id(item)
                resolved = self._resolve_target_channel_id(item)
                channel_info = self._channel_info(resolved)
                return {
                    "label": item.text().strip() or "Untitled",
                    "color": get_item_color(item) or "",
                    "playlist": int(playlist.playlist_num),
                    "empty": is_item_placeholder(item),
                    "sample": bool(channel_id) and self._is_sample_channel(channel_id),
                    "channel": str((channel_info or {}).get("name") or "Main"),
                }
        return None

    def _script_drop_tracks(self, playlist_num: int, rows: list[int]) -> list[dict]:
        playlist = next(
            (
                widget
                for widget in (getattr(self, "playlists", []) or [])
                if widget.playlist_num == int(playlist_num)
            ),
            None,
        )
        if playlist is None:
            return []
        found: list[dict] = []
        for row in rows:
            item = playlist.item(int(row))
            if item is None:
                continue
            existing = get_item_track_id(item)
            track_id = ensure_item_track_id(item)
            if not track_id:
                continue
            if not existing:
                self._script_ids_minted = True
            found.append(
                {
                    "track_id": track_id,
                    "playlist": int(playlist.playlist_num),
                    "label": item.text().strip() or "Untitled",
                    "color": get_item_color(item) or "",
                }
            )
        return found

    def _script_drop_labels(self, playlist_num: int, rows: list[int]) -> list[str]:
        playlist = next(
            (
                widget
                for widget in (getattr(self, "playlists", []) or [])
                if widget.playlist_num == int(playlist_num)
            ),
            None,
        )
        if playlist is None:
            return []
        labels: list[str] = []
        for row in rows:
            item = playlist.item(int(row))
            if item is None:
                continue
            labels.append(item.text().strip() or "Untitled")
        return labels

    def _import_script_pdf(self, path: str) -> str | None:
        if not path or not os.path.isfile(path):
            return None
        if self.project.is_path_in_project(path):
            return os.path.abspath(path)
        name = os.path.basename(path)
        candidate = self.project.root / "media" / name
        try:
            if candidate.is_file():
                src_stat = os.stat(path)
                dst_stat = candidate.stat()
                # Same bytes already in the project — keep the existing path.
                if (
                    dst_stat.st_size == src_stat.st_size
                    and dst_stat.st_mtime >= src_stat.st_mtime - 1.0
                ):
                    return str(candidate.resolve())
                # Source was edited: overwrite the project copy in place so the
                # open PDF path (and file watcher) stay pointed at the same file.
                import shutil

                shutil.copy2(path, candidate)
                return str(candidate.resolve())
        except OSError:
            pass
        return self.project.import_track(path, move=False)

    def _on_script_follow_toggled(self, checked: bool) -> None:
        enabled = bool(checked)
        if enabled == self._script_follow_selection:
            return
        self._script_follow_selection = enabled
        for view in self._script_views():
            view.set_follow_selection(enabled)
        self.save_config()

    def _on_script_space_step_toggled(self, checked: bool) -> None:
        enabled = bool(checked)
        if enabled == self._script_space_step:
            return
        self._script_space_step = enabled
        for view in self._script_views():
            view.set_space_step(enabled)
        self.save_config()

    def _pdf_nav_view(self) -> PdfScriptView | None:
        window = getattr(self, "_script_window", None)
        panel = getattr(self, "_script_panel", None)
        if window is not None and window.isVisible() and window.isActiveWindow():
            return window.view
        if panel is not None and panel.isVisible():
            return panel
        if window is not None and window.isVisible():
            return window.view
        return panel

    def step_pdf_cue(self, direction: int) -> None:
        """Select the next or previous PDF mark and load it in Preview."""
        view = self._pdf_nav_view()
        if view is None:
            return
        cues = view.ordered_cues()
        if not cues:
            return
        current = view.current_cue()
        if current is None:
            target = cues[0] if int(direction) >= 0 else cues[-1]
        else:
            index = next((i for i, cue in enumerate(cues) if cue.id == current.id), None)
            if index is None:
                target = cues[0] if int(direction) >= 0 else cues[-1]
            else:
                step = 1 if int(direction) >= 0 else -1
                index = max(0, min(len(cues) - 1, index + step))
                target = cues[index]
        self._script_reveal_suppressed = True
        try:
            self._focus_script_track(target.track_id)
        finally:
            self._script_reveal_suppressed = False
        for script in self._script_views():
            script.reveal_cue(target.id)

    def _script_step_view(self) -> PdfScriptView | None:
        window = getattr(self, "_script_window", None)
        panel = getattr(self, "_script_panel", None)
        if window is not None and window.isActiveWindow():
            return window.view if window.view.step_mark() is not None else None
        if panel is not None and panel.step_mark() is not None:
            return panel
        return None

    def _step_script_on_space(self) -> bool:
        view = self._script_step_view()
        if view is None:
            return False
        current = view.step_mark()
        if current is None:
            return False
        cues = view.ordered_cues()
        index = next((i for i, cue in enumerate(cues) if cue.id == current.id), None)
        if index is None:
            return False
        following = cues[index + 1] if index + 1 < len(cues) else None
        self._script_reveal_suppressed = True
        try:
            self._focus_script_track(current.track_id)
            self.take_preview_to_air(space_triggered=True)
            if following is not None:
                self._focus_script_track(following.track_id)
        finally:
            self._script_reveal_suppressed = False
        target = following or current
        for script in self._script_views():
            script.reveal_cue(target.id)
        return True

    def _reveal_script_note(self, item) -> None:
        if self._script_reveal_suppressed:
            return
        track_id = get_item_track_id(item) if item is not None else ""
        for view in self._script_views():
            if self._script_follow_selection and track_id and view.reveal_track(track_id):
                continue
            view.select_track(track_id or "")

    def _focus_script_track(self, track_id: str) -> None:
        wanted = str(track_id or "").strip()
        if not wanted:
            return
        if hasattr(self, "playlist_section"):
            self.playlist_section.setVisible(True)
        for playlist in getattr(self, "playlists", []) or []:
            for row in range(playlist.count()):
                item = playlist.item(row)
                if get_item_track_id(item) != wanted:
                    continue
                self._reveal_playlist_widget(playlist)
                playlist.setCurrentItem(item)
                playlist.scrollToItem(item)
                self.on_playlist_item_clicked(playlist.playlist_num, item)
                return

    def _reveal_playlist_widget(self, playlist) -> None:
        for column in getattr(self, "playlist_columns", []) or []:
            tabs = getattr(column, "tabs", None)
            if tabs is None:
                continue
            for index in range(tabs.count()):
                page = tabs.widget(index)
                if getattr(page, "playlist_widget", None) is playlist:
                    tabs.setCurrentIndex(index)
                    return

    def _refresh_script_marks(self, *_args) -> None:
        for view in self._script_views():
            if view.isVisible():
                view.refresh_marks()

    def _on_master_eq_changed(self) -> None:
        """Handle master EQ changes from the window."""
        if not hasattr(self, "_master_eq_window"):
            return
        if self._master_eq_window is None:
            return
        state = self._master_eq_window.state()
        self._master_eq_state = state.to_dict()
        self._master_eq.set_state(state)
        self._mix_bus.set_master_eq_state(state)
        # Selecting a named preset keeps the name; free edits stay on that preset
        # until the user picks “Custom” or saves under another name.
        self._master_eq_preset_name = self._master_eq_window.current_preset_name()
        if not hasattr(self, "_master_eq_save_timer"):
            self._master_eq_save_timer = QTimer(self)
            self._master_eq_save_timer.setSingleShot(True)
            self._master_eq_save_timer.timeout.connect(self.save_config)
        self._master_eq_save_timer.start(400)

    def _on_master_eq_presets_changed(self) -> None:
        if self._master_eq_window is None:
            return
        self._master_eq_presets = self._master_eq_window.presets()
        self._master_eq_preset_name = self._master_eq_window.current_preset_name()
        self.save_config()

    def _update_file_properties(self, file_path: str | None = None) -> None:
        """Bind air EQ to the current on-air track."""
        path = file_path or self._current_file_path
        self._eq_bound_item = self.current_playing_item
        self._bind_eq_to_path(path)
        self._bind_stems_to_path(path)

    def _update_preview_properties(self, file_path: str | None = None) -> None:
        if not hasattr(self, "preview_properties_panel"):
            return
        path = self._preview_file_path if file_path is None else file_path
        path_key = os.path.abspath(path) if path else None
        lufs = self._track_lufs.get(path_key) if path_key else None
        if lufs is None and self._preview_item is not None:
            lufs = get_item_lufs(self._preview_item)
        self.preview_properties_panel.set_file(path, lufs=lufs)

    def _clone_timeline_state(self, state: TimelineState | None) -> TimelineState | None:
        if state is None:
            return None
        return TimelineState(
            range_start_ms=state.range_start_ms,
            range_end_ms=state.range_end_ms,
            fade_in_ms=state.fade_in_ms,
            fade_out_ms=state.fade_out_ms,
        )

    def _clone_stem_state(self, state: TrackStemState | None) -> TrackStemState | None:
        if state is None:
            return None
        cloned = TrackStemState.from_dict(state.to_dict())
        if cloned is not None:
            return cloned
        return TrackStemState(
            vocals_path=state.vocals_path,
            instrumental_path=state.instrumental_path,
            vocals=StemChannelState(
                gain_db=state.vocals.gain_db,
                eq=copy.deepcopy(state.vocals.eq) if isinstance(state.vocals.eq, dict) else None,
            ),
            instrumental=StemChannelState(
                gain_db=state.instrumental.gain_db,
                eq=(
                    copy.deepcopy(state.instrumental.eq)
                    if isinstance(state.instrumental.eq, dict)
                    else None
                ),
            ),
            selected=state.selected,
        )

    def _adopt_item_settings(self, item) -> str | None:
        """Assign a unique instance id and copy path-keyed settings onto it once."""
        if item is None:
            return None
        track_id = ensure_item_track_id(item)
        if not track_id:
            return None
        path = get_item_file_path(item)
        abs_path = os.path.abspath(path) if path else None

        if track_id not in self._track_timeline_state and abs_path:
            cloned = self._clone_timeline_state(self._track_timeline_state.get(abs_path))
            if cloned is not None:
                self._track_timeline_state[track_id] = cloned

        if track_id not in self._track_eq_state and abs_path and abs_path in self._track_eq_state:
            self._track_eq_state[track_id] = copy.deepcopy(self._track_eq_state[abs_path])

        if track_id not in self._track_fx_state and abs_path and abs_path in self._track_fx_state:
            self._track_fx_state[track_id] = copy.deepcopy(self._track_fx_state[abs_path])

        if track_id not in self._track_stem_state and abs_path:
            cloned_stem = self._clone_stem_state(self._track_stem_state.get(abs_path))
            if cloned_stem is None:
                cloned_stem = self._clone_stem_template_for_path(
                    abs_path, exclude_key=track_id
                )
            if cloned_stem is not None:
                self._track_stem_state[track_id] = cloned_stem

        return track_id

    def _clone_instance_settings(self, src_item, dst_item) -> None:
        src_key = self._adopt_item_settings(src_item)
        dst_key = ensure_item_track_id(dst_item)
        if not src_key or not dst_key or src_key == dst_key:
            return

        if src_key in self._track_timeline_state:
            cloned = self._clone_timeline_state(self._track_timeline_state[src_key])
            if cloned is not None:
                self._track_timeline_state[dst_key] = cloned
        if src_key in self._track_eq_state:
            self._track_eq_state[dst_key] = copy.deepcopy(self._track_eq_state[src_key])
        if src_key in self._track_fx_state:
            self._track_fx_state[dst_key] = copy.deepcopy(self._track_fx_state[src_key])
        cloned_stem = self._clone_stem_state(self._track_stem_state.get(src_key))
        if cloned_stem is None:
            path = get_item_file_path(src_item)
            cloned_stem = self._clone_stem_template_for_path(
                os.path.abspath(path) if path else None, exclude_key=dst_key
            )
        if cloned_stem is not None:
            self._track_stem_state[dst_key] = cloned_stem
            set_item_has_stems(dst_item, True)

    def _clone_stem_template_for_path(
        self,
        abs_path: str | None,
        *,
        exclude_key: str | None = None,
    ) -> TrackStemState | None:
        """Independent mix for a new instance of the same file (never share objects)."""
        if not abs_path:
            return None
        if abs_path != exclude_key:
            cloned = self._clone_stem_state(self._track_stem_state.get(abs_path))
            if cloned is not None:
                return cloned
        for playlist in getattr(self, "playlists", []) or []:
            for row in range(playlist.count()):
                item = playlist.item(row)
                path = get_item_file_path(item)
                if not path or os.path.abspath(path) != abs_path:
                    continue
                track_id = get_item_track_id(item)
                if not track_id or track_id == exclude_key:
                    continue
                cloned = self._clone_stem_state(self._track_stem_state.get(track_id))
                if cloned is not None:
                    return cloned
        cached = load_cached_stems(abs_path)
        if cached is not None:
            return TrackStemState.from_paths(cached)
        return None

    def _settings_key(self, item=None, file_path: str | None = None) -> str | None:
        if item is not None:
            return self._adopt_item_settings(item)
        if file_path:
            abs_path = os.path.abspath(file_path)
            for candidate in (
                getattr(self, "_eq_bound_item", None),
                self.current_playing_item,
                getattr(self, "_preview_item", None),
            ):
                if candidate is None:
                    continue
                path = get_item_file_path(candidate)
                if path and os.path.abspath(path) == abs_path:
                    return self._adopt_item_settings(candidate)
            return abs_path
        return None

    def _snapshot_item_settings(self, item) -> dict | None:
        snapshot = item_to_snapshot(item)
        if snapshot is None:
            return None
        key = self._adopt_item_settings(item)
        if key and key in self._track_timeline_state:
            snapshot["timeline"] = self._timeline_state_to_dict(self._track_timeline_state[key])
        if key and key in self._track_eq_state:
            snapshot["eq"] = copy.deepcopy(self._track_eq_state[key])
        if key and key in self._track_fx_state:
            snapshot["fx"] = copy.deepcopy(self._track_fx_state[key])
        if key and key in self._track_stem_state:
            snapshot["stem_state"] = copy.deepcopy(self._track_stem_state[key].to_dict())
        path = get_item_file_path(item)
        if path:
            lufs = self._track_lufs.get(os.path.abspath(path))
            if lufs is not None:
                snapshot["lufs"] = float(lufs)
        return snapshot

    def _apply_snapshot_settings(self, item, snapshot: dict) -> None:
        if item is None or not isinstance(snapshot, dict):
            return
        key = ensure_item_track_id(item)
        if snapshot.get("color"):
            set_item_color(item, snapshot.get("color"))
        if snapshot.get("lufs") is not None:
            try:
                set_item_lufs(item, float(snapshot["lufs"]))
            except (TypeError, ValueError):
                pass
        if snapshot.get("bpm") is not None:
            set_item_bpm(item, snapshot.get("bpm"))
        timeline = snapshot.get("timeline")
        if key and isinstance(timeline, dict):
            self._track_timeline_state[key] = self._timeline_state_from_dict(timeline)
        eq = snapshot.get("eq")
        if key and isinstance(eq, dict):
            self._track_eq_state[key] = copy.deepcopy(eq)
        fx = snapshot.get("fx")
        if key and isinstance(fx, dict):
            self._track_fx_state[key] = copy.deepcopy(fx)
        stem_data = snapshot.get("stem_state")
        if key and isinstance(stem_data, dict):
            stem_state = TrackStemState.from_dict(stem_data)
            if stem_state is not None:
                self._track_stem_state[key] = stem_state
                set_item_has_stems(item, True)
        elif snapshot.get("stems"):
            set_item_has_stems(item, True)
        if snapshot.get("notes"):
            set_item_notes(item, snapshot.get("notes"))
        if snapshot.get("mixer_scene_id"):
            set_item_mixer_scene_id(item, str(snapshot.get("mixer_scene_id")))

    def _adopt_all_playlist_settings(self) -> None:
        for playlist in getattr(self, "playlists", []) or []:
            for row in range(playlist.count()):
                self._adopt_item_settings(playlist.item(row))

    def _eq_path_key(self, file_path: str | None = None) -> str | None:
        item = getattr(self, "_eq_bound_item", None)
        if item is None:
            item = self.current_playing_item
        if item is not None:
            item_path = get_item_file_path(item)
            if not file_path or (
                item_path and os.path.abspath(item_path) == os.path.abspath(file_path)
            ):
                return self._adopt_item_settings(item)
        path = file_path or self._current_file_path or self._displayed_track_path
        if not path:
            return None
        return os.path.abspath(path)

    def _committed_stem_id(self, stem_state: TrackStemState) -> str:
        selected = stem_state.selected
        if selected in (STEM_VOCALS, STEM_INSTRUMENTAL):
            return selected
        return STEM_VOCALS

    def _save_eq_for_bound_path(self, stem_id: str | None = None) -> None:
        if not hasattr(self, "file_properties_panel") or self._eq_loading:
            return
        key = self._eq_bound_path
        if not key:
            return
        data = self.file_properties_panel.eq_state().to_dict()
        stem_state = self._track_stem_state.get(key)
        if stem_state is not None and self.file_properties_panel.stems_enabled():
            # UI stem selection is updated before this save runs. Always write
            # the visible EQ onto the committed (previous) stem unless a stem
            # is passed explicitly — otherwise Vocal bands leak onto Inst.
            selected = (
                stem_id
                if stem_id in (STEM_VOCALS, STEM_INSTRUMENTAL)
                else self._committed_stem_id(stem_state)
            )
            channel = stem_state.channel(selected)
            if not data.get("bands") and not data.get("bypass"):
                channel.eq = None
            else:
                channel.eq = copy.deepcopy(data)
            return
        if not data.get("bands") and not data.get("bypass"):
            self._track_eq_state.pop(key, None)
        else:
            self._track_eq_state[key] = data
        self._project_dirty = True

    def _bind_eq_to_path(self, file_path: str | None) -> None:
        if not hasattr(self, "file_properties_panel"):
            return
        new_key = self._eq_path_key(file_path) if file_path else None
        if new_key == self._eq_bound_path and file_path:
            return
        self._save_eq_for_bound_path()
        self._eq_bound_path = new_key
        self._eq_loading = True
        try:
            state = self._eq_state_for_bound_ui(new_key)
            self.file_properties_panel.set_eq_state(state)
        finally:
            self._eq_loading = False
        self._apply_live_eq_to_air()

    def _eq_state_for_bound_ui(self, key: str | None) -> EqState:
        if not key:
            return EqState()
        stem_state = self._track_stem_state.get(key)
        if stem_state is not None:
            channel = stem_state.channel(self._committed_stem_id(stem_state))
            return EqState.from_dict(channel.eq) if isinstance(channel.eq, dict) else EqState()
        data = self._track_eq_state.get(key)
        return EqState.from_dict(data) if isinstance(data, dict) else EqState()

    def _sync_spectrum_playback(self) -> None:
        # Spectrum follows PCM air playback automatically; nothing to push.
        return

    def _eq_state_for_path(self, file_path: str | None) -> EqState:
        key = self._settings_key(item=self.current_playing_item, file_path=file_path)
        if not key:
            return EqState()
        data = self._track_eq_state.get(key)
        return EqState.from_dict(data) if isinstance(data, dict) else EqState()

    def _fx_state_for_key(self, key: str | None) -> TrackFxState:
        data = self._track_fx_state.get(key) if key else None
        return TrackFxState.from_dict(data)

    def _fx_state_for_path(self, file_path: str | None) -> TrackFxState:
        key = self._settings_key(item=self.current_playing_item, file_path=file_path)
        return self._fx_state_for_key(key)

    def _eq_state_for_settings_key(self, key: str | None) -> EqState:
        data = self._track_eq_state.get(key) if key else None
        return EqState.from_dict(data) if isinstance(data, dict) else EqState()

    def _store_fx_state(self, key: str, state: TrackFxState) -> None:
        if not key:
            return
        default = TrackFxState()
        if state == default:
            self._track_fx_state.pop(key, None)
        else:
            self._track_fx_state[key] = state.to_dict()
        self._project_dirty = True

    def _iter_live_dsp_targets(self):
        for idx, player in enumerate(getattr(self, "_players", []) or []):
            try:
                path = player.source().toLocalFile()
            except Exception:
                continue
            if not path:
                continue
            item = None
            if idx == self._active_player_idx or (
                self._crossfade_active and idx == getattr(self, "_crossfade_incoming_idx", None)
            ):
                item = self.current_playing_item
            yield player, path, item
        for channel_id, meta in getattr(self, "_aux_channel_meta", {}).items():
            player = self._aux_players.get(channel_id)
            if player is None:
                continue
            yield player, str(meta.get("path") or ""), meta.get("item")

    def _player_matches_settings_key(self, key: str, path: str, item) -> bool:
        if not key:
            return False
        src_key = self._settings_key(item=item, file_path=path or None)
        if src_key == key:
            return True
        if path and not is_track_instance_id(key):
            try:
                return os.path.abspath(path) == os.path.abspath(key)
            except OSError:
                return path == key
        return False

    def _push_eq_to_key(self, key: str, state: EqState) -> None:
        for player, path, item in self._iter_live_dsp_targets():
            if self._player_matches_settings_key(key, path, item):
                player.set_eq_state(state)

    def _push_fx_to_key(self, key: str, state: TrackFxState) -> None:
        for player, path, item in self._iter_live_dsp_targets():
            if self._player_matches_settings_key(key, path, item):
                player.set_fx_state(state)

    def _ensure_track_eq_fx_window(self) -> TrackEqFxWindow:
        window = getattr(self, "_track_eq_fx_window", None)
        if window is None:
            window = TrackEqFxWindow(self)
            window.eqEdited.connect(self._on_track_eq_fx_eq_edited)
            window.fxEdited.connect(self._on_track_eq_fx_fx_edited)
            window.visibilityChanged.connect(self._sync_audio_fx_buttons)
            self._track_eq_fx_window = window
        return window

    def open_track_eq_fx(self, track_id: str, anchor: QPoint | None = None) -> None:
        _playlist, item = self._find_track_item(track_id)
        if item is None:
            return
        key = self._adopt_item_settings(item)
        if not key:
            return
        window = self._ensure_track_eq_fx_window()
        window.bind_track(
            key,
            item.text(),
            self._eq_state_for_settings_key(key),
            self._fx_state_for_key(key),
        )
        self._present_track_eq_fx_window(window, anchor)

    def _present_track_eq_fx_window(
        self, window: TrackEqFxWindow, anchor: QPoint | None = None
    ) -> None:
        # PDF cue click stays compact beside the mark; PROPS opens full size.
        if anchor is not None:
            window.resize(560, 340)
        elif not window.isVisible():
            window.resize(980, 640)
        width = window.width()
        height = window.height()
        screen = QApplication.screenAt(anchor) if anchor is not None else None
        if screen is None:
            screen = window.screen() or self.screen()
        avail = screen.availableGeometry() if screen is not None else self.geometry()
        gap = 10
        if anchor is not None:
            x = anchor.x() + gap
            y = anchor.y() - 8
            if x + width > avail.right() - 8:
                x = anchor.x() - width - gap
        else:
            host = self
            script = getattr(self, "_script_window", None)
            if script is not None and script.isVisible():
                host = script
            frame = host.frameGeometry()
            x = frame.left() + 24
            y = frame.top() + 48
        x = max(avail.left() + 8, min(int(x), avail.right() - width - 8))
        y = max(avail.top() + 8, min(int(y), avail.bottom() - height - 8))
        window.move(x, y)
        window.show()
        window.raise_()
        window.activateWindow()

    def _on_track_eq_fx_eq_edited(self) -> None:
        window = getattr(self, "_track_eq_fx_window", None)
        if window is None:
            return
        key = window.track_key()
        if not key:
            return
        state = window.eq_state()
        data = state.to_dict()
        if not data.get("bands") and not data.get("bypass"):
            self._track_eq_state.pop(key, None)
        else:
            self._track_eq_state[key] = data
        same = key == self._eq_bound_path
        stems = bool(
            same
            and hasattr(self, "file_properties_panel")
            and self.file_properties_panel.stems_enabled()
        )
        if same and not stems and hasattr(self, "file_properties_panel"):
            self._eq_loading = True
            try:
                self.file_properties_panel.set_eq_state(EqState.from_dict(data))
            finally:
                self._eq_loading = False
            self._apply_live_eq_to_air()
        else:
            self._push_eq_to_key(key, state)
        self._project_dirty = True
        self._schedule_eq_save()

    def _on_track_eq_fx_fx_edited(self) -> None:
        window = getattr(self, "_track_eq_fx_window", None)
        if window is None:
            return
        key = window.track_key()
        if not key:
            return
        state = window.fx_state()
        self._store_fx_state(key, state)
        self._push_fx_to_key(key, state)
        self._schedule_eq_save()

    def _schedule_eq_save(self) -> None:
        if not hasattr(self, "_eq_save_timer"):
            self._eq_save_timer = QTimer(self)
            self._eq_save_timer.setSingleShot(True)
            self._eq_save_timer.timeout.connect(self._persist_eq_changes)
        self._eq_save_timer.start(400)

    def _sync_open_eq_fx_window(self) -> None:
        window = getattr(self, "_track_eq_fx_window", None)
        if window is None or not window.isVisible():
            return
        if window.track_key() != self._eq_bound_path:
            return
        if not hasattr(self, "file_properties_panel"):
            return
        if self.file_properties_panel.stems_enabled():
            return
        window.set_eq_quiet(self.file_properties_panel.eq_state())

    def _reload_open_track_eq_fx(self) -> None:
        window = getattr(self, "_track_eq_fx_window", None)
        if window is None or not window.isVisible():
            return
        key = window.track_key()
        if not key:
            return
        _playlist, item = self._find_track_item(key)
        title = item.text() if item is not None else window.windowTitle()
        window.bind_track(
            key,
            title,
            self._eq_state_for_settings_key(key),
            self._fx_state_for_key(key),
        )

    def _stem_state_for_path(self, file_path: str | None) -> TrackStemState | None:
        key = self._settings_key(item=self.current_playing_item, file_path=file_path)
        if not key:
            return None
        return self._track_stem_state.get(key)

    def _apply_stems_to_player(self, player, file_path: str | None) -> None:
        if self._crossfade_active and self._crossfade_outgoing_idx is not None:
            if player is self._players[self._crossfade_outgoing_idx]:
                return
        stem_state = self._stem_state_for_path(file_path)
        if stem_state is None or not stem_state.files_ok():
            player.clear_stem_mix()
            return
        player.set_stem_mix(
            vocals_path=stem_state.vocals_path,
            instrumental_path=stem_state.instrumental_path,
            vocals_eq=EqState.from_dict(stem_state.vocals.eq),
            instrumental_eq=EqState.from_dict(stem_state.instrumental.eq),
            vocals_gain_db=stem_state.vocals.gain_db,
            instrumental_gain_db=stem_state.instrumental.gain_db,
        )

    def _set_air_source(self, player_idx: int, file_path: str | None) -> None:
        player = self._players[player_idx]
        if player.playbackState() != QMediaPlayer.PlaybackState.StoppedState:
            player.stop()
        if not file_path:
            player.clear_stem_mix()
            player.setSource(QUrl())
            return
        player.set_eq_state(self._eq_state_for_path(file_path))
        player.set_fx_state(self._fx_state_for_path(file_path))
        # Stem mix must be configured before setSource. LoadedMedia starts
        # playback synchronously; leftover stem paths would play the previous
        # track for a buffer or two.
        self._apply_stems_to_player(player, file_path)
        player.setSource(QUrl.fromLocalFile(file_path))

    def _apply_live_eq_to_air(self) -> None:
        """Push current EQ coefficients to air player(s) that play the bound track.

        Never stomp the still-fading outgoing deck when the UI has already
        switched to the incoming track's EQ during a Space/crossfade takeover.
        """
        if not hasattr(self, "file_properties_panel"):
            return
        state = EqState.from_dict(self.file_properties_panel.eq_state().to_dict())
        key = self._eq_bound_path
        stem_state = self._track_stem_state.get(key) if key else None
        selected_stem = (
            self._committed_stem_id(stem_state)
            if stem_state is not None and self.file_properties_panel.stems_enabled()
            else None
        )
        bound_path = None
        bound_item = getattr(self, "_eq_bound_item", None)
        if bound_item is not None:
            item_path = get_item_file_path(bound_item)
            if item_path:
                bound_path = os.path.abspath(item_path)
            playing_key = (
                get_item_track_id(self.current_playing_item)
                if self.current_playing_item is not None
                else None
            )
            if (
                self.current_playing_item is not None
                and bound_item is not self.current_playing_item
                and playing_key != key
            ):
                return
        elif key and os.path.isabs(key):
            bound_path = key

        applied = False
        for idx, player in enumerate(self._players):
            try:
                src = player.source().toLocalFile()
            except Exception:
                continue
            if not src:
                continue
            src_abs = os.path.abspath(src)
            if bound_path is not None:
                if src_abs == bound_path:
                    if (
                        self._crossfade_active
                        and idx == self._crossfade_outgoing_idx
                        and bound_item is self.current_playing_item
                    ):
                        continue
                    if stem_state is not None and selected_stem:
                        player.set_stem_eq_state(selected_stem, state)
                    else:
                        player.set_eq_state(state)
                    applied = True
            elif idx == self._active_player_idx:
                if stem_state is not None and selected_stem:
                    player.set_stem_eq_state(selected_stem, state)
                else:
                    player.set_eq_state(state)
                applied = True
        if applied:
            return
        # Bound path not loaded yet. During takeover the active deck may still
        # be the previous track — leave its EQ alone; incoming gets EQ via
        # _set_air_source when the source is set.
        if (
            self._crossfade_active
            or self._high_cut_active
            or self._suppress_range_end
            or self._pending_playback_start
        ):
            return
        try:
            if stem_state is not None and selected_stem:
                self.player.set_stem_eq_state(selected_stem, state)
            else:
                self.player.set_eq_state(state)
        except Exception:
            pass

    def _apply_stored_stem_eq_to_air(self, key: str | None) -> None:
        """Push Vocal and Inst EQ from stored stem state, not the shared UI."""
        if not key:
            return
        stem_state = self._track_stem_state.get(key)
        if stem_state is None:
            return
        bound_item = getattr(self, "_eq_bound_item", None)
        if (
            bound_item is not None
            and self.current_playing_item is not None
            and bound_item is not self.current_playing_item
            and get_item_track_id(self.current_playing_item) != key
        ):
            return
        bound_path = self._bound_file_path()
        if not bound_path:
            return
        vocals_eq = EqState.from_dict(stem_state.vocals.eq)
        instrumental_eq = EqState.from_dict(stem_state.instrumental.eq)
        for idx, player in enumerate(self._players):
            if self._crossfade_active and idx == self._crossfade_outgoing_idx:
                continue
            try:
                src = player.source().toLocalFile()
            except Exception:
                continue
            if src and os.path.abspath(src) == bound_path:
                player.set_stem_eq_state(STEM_VOCALS, vocals_eq)
                player.set_stem_eq_state(STEM_INSTRUMENTAL, instrumental_eq)

    def _lufs_for_path(self, file_path: str | None) -> float | None:
        if not file_path:
            return None
        return self._track_lufs.get(os.path.abspath(file_path))

    def _bound_file_path(self) -> str | None:
        item = getattr(self, "_eq_bound_item", None)
        if item is not None:
            path = get_item_file_path(item)
            if path:
                return os.path.abspath(path)
        key = self._eq_bound_path
        if key and ("/" in key or "\\" in key):
            return os.path.abspath(key)
        return None

    def _on_master_volume_changed(self, volume: float) -> None:
        volume = max(0.0, min(1.0, float(volume)))
        self._playback_volume = volume
        if self._crossfade_active:
            incoming = self._crossfade_incoming_idx
            if incoming is not None:
                if self._incoming_fader.is_active:
                    self._incoming_fader.retarget(volume, max(1, self._crossfade_fade_in_ms))
                else:
                    self._apply_player_volume(incoming, volume)
        elif self.volume_fader.is_active:
            self.volume_fader.retarget(volume, 1)
        elif (
            self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            and self._timeline_fades_enabled()
        ):
            self._apply_timeline_volume(self.player.position())
        else:
            self._set_output_volume(volume)
        mixer = getattr(self, "video_mixer", None)
        if mixer is not None:
            mixer.set_master_volume(volume)
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is not None:
            panel.master_strip.set_master_volume(volume)
        self._set_aux_players_volume(volume)
        if not hasattr(self, "_master_volume_save_timer"):
            self._master_volume_save_timer = QTimer(self)
            self._master_volume_save_timer.setSingleShot(True)
            self._master_volume_save_timer.timeout.connect(self.save_config)
        self._master_volume_save_timer.start(400)

    def _apply_analyzed_loudness(
        self,
        file_path: str,
        lufs: float,
        *,
        item=None,
        force_gain: bool = False,
    ) -> None:
        """Store measured LUFS. Level is set in the mixer."""
        del force_gain  # kept for analyzer callback signature
        path_key = os.path.abspath(file_path)
        self._track_lufs[path_key] = float(lufs)
        if item is not None:
            set_item_lufs(item, float(lufs))
        preview = getattr(self, "_preview_file_path", None)
        if preview and os.path.abspath(preview) == path_key and hasattr(
            self, "preview_properties_panel"
        ):
            self.preview_properties_panel.set_loudness(float(lufs))

    def _on_eq_changed(self) -> None:
        if self._eq_loading or self._stem_eq_loading:
            return
        self._save_eq_for_bound_path()
        # Live DSP first — must be immediate, not debounced.
        self._apply_live_eq_to_air()
        self._sync_open_eq_fx_window()
        if not hasattr(self, "_eq_save_timer"):
            self._eq_save_timer = QTimer(self)
            self._eq_save_timer.setSingleShot(True)
            self._eq_save_timer.timeout.connect(self._persist_eq_changes)
        self._eq_save_timer.start(400)

    def _persist_eq_changes(self) -> None:
        self._save_eq_for_bound_path()
        self.save_config()

    def _clamp_stem_gain_db(self, gain_db: float) -> float:
        return clamp_stem_gain_db(gain_db)

    def _bind_stems_to_path(self, file_path: str | None) -> None:
        if not hasattr(self, "file_properties_panel"):
            return
        key = self._eq_path_key(file_path) if file_path else None
        stem_state = self._track_stem_state.get(key) if key else None
        if stem_state is not None and not stem_state.files_ok():
            self._track_stem_state.pop(key, None)
            stem_state = None
        if stem_state is None and file_path:
            stem_state = self._clone_stem_template_for_path(
                os.path.abspath(file_path), exclude_key=key
            )
            if stem_state is not None and key:
                self._track_stem_state[key] = stem_state
        enabled = stem_state is not None and stem_state.files_ok()
        self.file_properties_panel.set_stems_enabled(enabled)
        if not enabled or stem_state is None:
            return
        selected = stem_state.selected if stem_state.selected in (STEM_VOCALS, STEM_INSTRUMENTAL) else STEM_VOCALS
        channel = stem_state.channel(selected)
        self.file_properties_panel.set_stem_ui(selected=selected, gain_db=channel.gain_db)
        # Refresh EQ view for the selected stem channel.
        self._eq_loading = True
        try:
            self.file_properties_panel.set_eq_state(
                EqState.from_dict(channel.eq) if isinstance(channel.eq, dict) else EqState()
            )
        finally:
            self._eq_loading = False
        self._apply_stored_stem_eq_to_air(key)
        self._apply_live_stem_gains_to_air(key)

    def _on_stem_selection_changed(self, stem_id: str) -> None:
        if self._eq_loading or self._stem_eq_loading:
            return
        key = self._eq_bound_path
        if not key:
            return
        stem_state = self._track_stem_state.get(key)
        if stem_state is None:
            return
        if stem_id not in (STEM_VOCALS, STEM_INSTRUMENTAL):
            return
        previous = self._committed_stem_id(stem_state)
        self._save_eq_for_bound_path(stem_id=previous)
        if stem_id == previous:
            return
        stem_state.selected = stem_id
        channel = stem_state.channel(stem_id)
        self._stem_eq_loading = True
        try:
            self.file_properties_panel.set_stem_ui(selected=stem_id, gain_db=channel.gain_db)
            self._eq_loading = True
            try:
                self.file_properties_panel.set_eq_state(
                    EqState.from_dict(channel.eq) if isinstance(channel.eq, dict) else EqState()
                )
            finally:
                self._eq_loading = False
        finally:
            self._stem_eq_loading = False
        self._apply_stored_stem_eq_to_air(key)
        self._schedule_stem_persist()

    def _on_stem_gain_changed(self, stem_id: str, gain_db: float) -> None:
        if self._stem_eq_loading or self._eq_loading:
            return
        key = self._eq_bound_path
        if not key:
            return
        stem_state = self._track_stem_state.get(key)
        if stem_state is None:
            return
        if stem_id not in (STEM_VOCALS, STEM_INSTRUMENTAL):
            return
        stem_state.channel(stem_id).gain_db = self._clamp_stem_gain_db(gain_db)
        self._apply_live_stem_gains_to_air(key)
        self._schedule_stem_persist()

    def _apply_live_stem_gains_to_air(self, key: str | None) -> None:
        if not key:
            return
        stem_state = self._track_stem_state.get(key)
        if stem_state is None:
            return
        bound_item = getattr(self, "_eq_bound_item", None)
        if (
            bound_item is not None
            and self.current_playing_item is not None
            and bound_item is not self.current_playing_item
            and get_item_track_id(self.current_playing_item) != key
        ):
            return
        bound_path = self._bound_file_path()
        if not bound_path:
            return
        for idx, player in enumerate(self._players):
            if self._crossfade_active and idx == self._crossfade_outgoing_idx:
                continue
            try:
                src = player.source().toLocalFile()
            except Exception:
                continue
            if src and os.path.abspath(src) == bound_path:
                player.set_stem_gain_db(STEM_VOCALS, stem_state.vocals.gain_db)
                player.set_stem_gain_db(STEM_INSTRUMENTAL, stem_state.instrumental.gain_db)

    def _schedule_stem_persist(self) -> None:
        if not hasattr(self, "_stem_save_timer"):
            self._stem_save_timer = QTimer(self)
            self._stem_save_timer.setSingleShot(True)
            self._stem_save_timer.timeout.connect(self._persist_stem_changes)
        self._stem_save_timer.start(400)

    def _persist_stem_changes(self) -> None:
        self.save_config()
        try:
            self.project.save_raw(self._build_project_state())
        except Exception as exc:
            print(f"Project stem auto-save error: {exc}")

    def separate_selected_stems(self, playlist: PlaylistWidget) -> None:
        items = playlist.selected_track_items()
        if not items:
            current = playlist.currentItem()
            items = [current] if current is not None else []
        jobs: list[tuple[object, str]] = []
        for item in items:
            file_path = get_item_file_path(item)
            if not file_path or not os.path.isfile(file_path):
                continue
            jobs.append((item, file_path))
        if not jobs:
            QMessageBox.information(
                self,
                "Stems",
                "Select a track with a readable file to split into stems.",
            )
            return
        already = [(item, path) for item, path in jobs if item_has_stems(item)]
        force_existing = False
        if already:
            if len(jobs) == 1:
                prompt = "This track already has stems. Re-separate?"
            else:
                prompt = (
                    f"{len(already)} of {len(jobs)} selected tracks already have stems. "
                    "Re-separate those?"
                )
            reply = QMessageBox.question(
                self,
                "Stems",
                prompt,
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            force_existing = reply == QMessageBox.StandardButton.Yes
        queued = 0
        for item, file_path in jobs:
            if item_has_stems(item) and not force_existing:
                continue
            self.stem_separator.separate_item(
                item,
                file_path,
                force=item_has_stems(item),
            )
            queued += 1
        if queued == 0:
            return
        label = "track" if queued == 1 else "tracks"
        self.statusBar().showMessage(f"Separating stems for {queued} {label}…", 0)

    def _on_stem_progress(self, _path: str, value: float) -> None:
        pct = max(0, min(100, int(round(float(value) * 100))))
        self.statusBar().showMessage(f"Separating stems… {pct}%", 0)

    def _on_stem_busy(self, busy: bool) -> None:
        if not busy and not self.file_analyzer.is_busy:
            self.statusBar().clearMessage()

    def _on_stems_separated(self, item, file_path: str, paths, error) -> None:
        if error:
            QMessageBox.warning(
                self,
                "Stems",
                f"Could not separate stems:\n{error}",
            )
            return
        if paths is None:
            return
        from app.stems import is_readable_stem_wav

        with self.playlist_edit():
            self._store_separated_stems(item, file_path, paths)

    def _store_separated_stems(self, item, file_path: str, paths) -> None:
        from app.stems import is_readable_stem_wav

        if not (
            is_readable_stem_wav(paths.vocals) and is_readable_stem_wav(paths.instrumental)
        ):
            QMessageBox.warning(
                self,
                "Stems",
                "Stem files were written but could not be read. Try again.",
            )
            return
        instance_key = self._adopt_item_settings(item) if item is not None else os.path.abspath(file_path)
        existing = self._track_stem_state.get(instance_key)
        if existing is not None:
            stem_state = existing
            stem_state.vocals_path = paths.vocals
            stem_state.instrumental_path = paths.instrumental
        else:
            stem_state = TrackStemState.from_paths(paths)
        self._track_stem_state[instance_key] = stem_state
        self._project_dirty = True
        if item is not None:
            set_item_has_stems(item, True)
            widget = item.listWidget()
            if widget is not None:
                widget.viewport().update()
            self._save_playlist_for_item(item)
        abs_path = os.path.abspath(file_path)
        if self._eq_bound_path == instance_key or (
            self._current_file_path and os.path.abspath(self._current_file_path) == abs_path
            and (item is None or item is self.current_playing_item)
        ):
            self._bind_stems_to_path(file_path)
            for idx, player in enumerate(self._players):
                if self._crossfade_active and idx == self._crossfade_outgoing_idx:
                    continue
                try:
                    src = player.source().toLocalFile()
                except Exception:
                    continue
                if src and os.path.abspath(src) == abs_path:
                    self._apply_stems_to_player(player, file_path)
        self.statusBar().showMessage("Stems ready", 3000)
        self.save_project()

    def collapse_file_properties(self) -> None:
        if self._properties_collapsed:
            return
        self._properties_collapsed = True
        self._apply_properties_collapsed_state(True)
        self.save_config()

    def expand_file_properties(self) -> None:
        if not self._properties_collapsed:
            return
        self._properties_collapsed = False
        self._apply_properties_collapsed_state(False)
        self.save_config()

    def _apply_properties_collapsed_state(self, collapsed: bool) -> None:
        if not hasattr(self, "preview_properties_panel"):
            return
        self.preview_properties_panel.setVisible(not collapsed)
        self._sync_view_menu_actions()

    def _save_playlist_for_item(self, item) -> None:
        widget = item.listWidget()
        if not isinstance(widget, PlaylistWidget):
            return
        try:
            self.project.save_raw(self._build_project_state())
        except Exception as exc:
            print(f"Project auto-save error: {exc}")

    def _alloc_playlist_num(self) -> int:
        self._playlist_id_counter += 1
        return self._playlist_id_counter

    def _rebuild_playlist_registry(self) -> None:
        playlists: list[PlaylistWidget] = []
        columns = getattr(self, "playlist_columns", None) or []
        for column in columns:
            playlists.extend(column.all_playlists())
        self.playlists = playlists
        for playlist in self.playlists:
            if hasattr(self, "duration_prober"):
                playlist.duration_prober = self.duration_prober
            playlist.set_playlist_registry(self.playlists)
            # Ensure drop / import signals are connected once
            try:
                playlist.itemDropped.disconnect(self._on_playlist_item_dropped)
            except TypeError:
                pass
            playlist.itemDropped.connect(self._on_playlist_item_dropped)
            try:
                playlist.fileImported.disconnect(self._on_playlist_file_imported)
            except TypeError:
                pass
            playlist.fileImported.connect(self._on_playlist_file_imported)
            try:
                playlist.itemDuplicated.disconnect(self._clone_instance_settings)
            except TypeError:
                pass
            playlist.itemDuplicated.connect(self._clone_instance_settings)
            try:
                playlist.copyRequested.disconnect(self.copy_selected_playlist_tracks)
            except TypeError:
                pass
            playlist.copyRequested.connect(self.copy_selected_playlist_tracks)
            try:
                playlist.pasteRequested.disconnect(self.paste_playlist_tracks)
            except TypeError:
                pass
            playlist.pasteRequested.connect(self.paste_playlist_tracks)
            for signal in (playlist.itemChanged, playlist.tracksChanged):
                try:
                    signal.disconnect(self._refresh_script_marks)
                except TypeError:
                    pass
                signal.connect(self._refresh_script_marks)
            try:
                playlist.trackContextMenuRequested.disconnect(
                    self._on_playlist_track_context_menu
                )
            except TypeError:
                pass
            playlist.trackContextMenuRequested.connect(
                self._on_playlist_track_context_menu
            )
            try:
                playlist.auxSeekRequested.disconnect(self._seek_sample_item)
            except TypeError:
                pass
            playlist.auxSeekRequested.connect(self._seek_sample_item)
            try:
                playlist.auxStopRequested.disconnect(self._stop_aux_playback_for_item)
            except TypeError:
                pass
            playlist.auxStopRequested.connect(self._stop_aux_playback_for_item)
        self._wire_playlist_aux_overlays()

    def _on_playlist_file_imported(self, item, file_path: str) -> None:
        """Queue waveform and loudness analysis when a track is added."""
        if item is None or not file_path or not os.path.isfile(file_path):
            return
        if is_pdf_file(file_path) or not is_audio_file(file_path):
            return
        if not hasattr(self, "file_analyzer"):
            return
        self.file_analyzer.analyze_item(item, file_path, force=False)

    def _on_playlist_tabs_changed(self) -> None:
        self._rebuild_playlist_registry()
        if hasattr(self, "duration_prober"):
            for playlist in self.get_visible_playlists():
                self.duration_prober.probe_playlist(playlist)
        self._update_playlist_focus_highlight()

    def analyze_playlist_files(self, playlist: PlaylistWidget) -> None:
        """Queue missing analysis for all tracks in the current playlist."""
        if playlist.count() == 0:
            self._on_analysis_status("Playlist is empty.")
            return
        queued = self.file_analyzer.analyze_playlist(playlist, only_missing=True)
        if queued == 0:
            self._on_analysis_status("All tracks already analyzed.")

    def analyze_selected_file(self, playlist: PlaylistWidget) -> None:
        item = playlist.currentItem()
        if item is None:
            QMessageBox.information(self, "Analyze", "Select a track to re-analyze.")
            return
        file_path = playlist.file_path_at(playlist.currentRow())
        if not file_path or is_item_placeholder(item):
            QMessageBox.warning(self, "Analyze", "Selected track has no file yet.")
            return
        if is_item_document(item) or is_pdf_file(file_path):
            QMessageBox.information(self, "Analyze", "PDF documents are not analyzed.")
            return
        self.file_analyzer.analyze_item(item, file_path, force=True)

    def analyze_playlist_bpm(self, playlist: PlaylistWidget) -> None:
        """Backward-compatible alias."""
        self.analyze_playlist_files(playlist)

    def reanalyze_track_bpm(self, playlist: PlaylistWidget) -> None:
        """Backward-compatible alias."""
        self.analyze_selected_file(playlist)

    def _on_item_analyzed(
        self,
        item,
        file_path: str,
        bpm: object,
        peaks: object,
        lufs: object = None,
        force: bool = False,
    ) -> None:
        widget = item.listWidget() if item is not None else None
        if isinstance(peaks, list) and peaks:
            self._store_waveform_cache(file_path, peaks, 0, 0)
            self._apply_analysis_peaks_if_current(file_path, peaks)
        if isinstance(lufs, (int, float)):
            self._apply_analyzed_loudness(
                file_path, float(lufs), item=item, force_gain=bool(force)
            )
            if widget is not None:
                widget.viewport().update()
            self._save_playlist_for_item(item)

    def _on_file_analyzed(
        self,
        file_path: str,
        bpm: object,
        peaks: object,
        lufs: object = None,
        force: bool = False,
    ) -> None:
        if isinstance(peaks, list) and peaks:
            self._store_waveform_cache(file_path, peaks, 0, 0)
            self._apply_analysis_peaks_if_current(file_path, peaks)
        if isinstance(lufs, (int, float)):
            self._apply_analyzed_loudness(
                file_path, float(lufs), force_gain=bool(force)
            )

    def _apply_analysis_peaks_if_current(self, file_path: str, peaks: list) -> None:
        abs_path = os.path.abspath(file_path)
        current = self._current_file_path or self._displayed_track_path
        if current and os.path.abspath(current) == abs_path:
            width = self.waveform.width()
            if width > 0:
                from app.analysis_cache import resample_peaks

                num_bars = self._waveform_num_bars(width)
                data = resample_peaks(peaks, num_bars) if len(peaks) != num_bars else peaks
                self._store_waveform_cache(file_path, data, 0, 0)
                self.waveform.set_waveform(data)
        preview_path = getattr(self, "_preview_file_path", None)
        if preview_path and os.path.abspath(preview_path) == abs_path:
            width = self.preview_waveform.width()
            if width > 0:
                from app.analysis_cache import resample_peaks

                num_bars = self._waveform_num_bars(width)
                data = resample_peaks(peaks, num_bars) if len(peaks) != num_bars else peaks
                self.preview_waveform.set_waveform(data)

    def _on_playlist_item_probed(self, item) -> None:
        widget = item.listWidget()
        if widget is not None:
            self.refresh_playlist_footer(widget)

    def on_time_mode_changed(self, mode: str) -> None:
        self._time_display_mode = mode
        self.update_time_display()

    def on_playback_mode_changed(self, mode: str) -> None:
        self.playback_mode = mode
        self._sync_mode_readout()

    def adjust_playlist_columns(self, delta: int) -> None:
        value = self.columns_spin.value() + delta
        value = max(self.columns_spin.minimum(), min(self.columns_spin.maximum(), value))
        self.columns_spin.setValue(value)

    def _on_playlist_item_dropped(
        self,
        from_playlist_num: int,
        _from_row: int,
        to_playlist_num: int,
        _to_row: int,
    ) -> None:
        self.refresh_playlist_footer(self.get_playlist(from_playlist_num))
        if to_playlist_num != from_playlist_num:
            self.refresh_playlist_footer(self.get_playlist(to_playlist_num))

    def _focused_playlist(self) -> PlaylistWidget | None:
        if self.last_selected_playlist is not None:
            playlist = self.get_playlist(self.last_selected_playlist)
            if playlist is not None and playlist.isVisible():
                return playlist
        focused = QApplication.focusWidget()
        if isinstance(focused, PlaylistWidget):
            return focused
        for playlist in self.get_visible_playlists():
            if playlist.hasFocus():
                return playlist
        return None

    def copy_selected_playlist_tracks(self, playlist: PlaylistWidget | None = None) -> None:
        if not isinstance(playlist, PlaylistWidget):
            playlist = self._focused_playlist()
        if playlist is None:
            return
        items = playlist.selected_track_items()
        if not items:
            item = playlist.currentItem()
            items = [item] if item is not None else []
        snapshots = []
        for item in items:
            snapshot = self._snapshot_item_settings(item)
            if snapshot is not None:
                snapshots.append(snapshot)
        if not snapshots:
            return
        payload = json.dumps({"tracks": snapshots}, ensure_ascii=False)
        mime = QMimeData()
        mime.setData(TRACKS_CLIPBOARD_MIME, payload.encode("utf-8"))
        mime.setText("\n".join(str(entry.get("name") or "") for entry in snapshots))
        QApplication.clipboard().setMimeData(mime)

    def paste_playlist_tracks(self, playlist: PlaylistWidget | None = None) -> None:
        if not isinstance(playlist, PlaylistWidget):
            playlist = self._focused_playlist()
        if playlist is None:
            return
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData() if clipboard is not None else None
        if mime is None or not mime.hasFormat(TRACKS_CLIPBOARD_MIME):
            return
        try:
            payload = json.loads(bytes(mime.data(TRACKS_CLIPBOARD_MIME)).decode("utf-8"))
        except (TypeError, ValueError, json.JSONDecodeError):
            return
        tracks = payload.get("tracks") if isinstance(payload, dict) else None
        if not isinstance(tracks, list) or not tracks:
            return

        insert_at = playlist.currentRow() + 1 if playlist.currentRow() >= 0 else playlist.count()
        insert_at = max(0, min(insert_at, playlist.count()))
        inserted = []
        with self.playlist_edit():
            for snapshot in tracks:
                if not isinstance(snapshot, dict):
                    continue
                file_path = str(snapshot.get("path") or "").strip()
                if not file_path:
                    item = playlist.add_placeholder_item(
                        display_name=str(snapshot.get("name") or "").strip() or None,
                        row=insert_at,
                    )
                    insert_at += 1
                    self._apply_snapshot_settings(item, snapshot)
                    inserted.append(item)
                    continue
                item = playlist.add_item_with_path(
                    file_path,
                    display_name=str(snapshot.get("name") or "").strip() or None,
                    load_duration=snapshot.get("duration_ms") is None,
                    file_exists=os.path.isfile(file_path),
                    row=insert_at,
                )
                insert_at += 1
                if snapshot.get("duration_ms") is not None:
                    try:
                        set_item_duration(item, int(snapshot["duration_ms"]))
                    except (TypeError, ValueError):
                        pass
                self._apply_snapshot_settings(item, snapshot)
                inserted.append(item)
                playlist.fileImported.emit(item, os.path.abspath(file_path))
            if not inserted:
                return
            playlist._select_items(inserted)
            self.last_selected_playlist = playlist.playlist_num
            self.load_preview_track(playlist.playlist_num, inserted[-1])
            self.refresh_playlist_footer(playlist)
            self.save_project()

    def show_project_manager(self) -> None:
        if self._browser_collapsed:
            self.expand_file_browser()
        if hasattr(self, "file_browser"):
            self.file_browser.show_projects_page()

    def import_library_drop(self, payload: dict, playlist, insert_row: int) -> None:
        """Add dragged library tracks to the open project without copying their files."""
        if not isinstance(playlist, PlaylistWidget) or not isinstance(payload, dict):
            return
        tracks = payload.get("tracks")
        if not isinstance(tracks, list):
            tracks = []

        target = playlist
        row = max(0, min(int(insert_row), playlist.count()))
        created_tab = False
        if payload.get("kind") == "playlist":
            column = self._column_for_playlist(playlist)
            title = str(payload.get("title") or "")
            created = column.add_empty_tab(title=title) if column is not None else None
            if created is not None:
                target = created
                row = 0
                created_tab = True
                self._apply_imported_playlist_font(column, created, payload.get("font_size"))

        if not tracks and not created_tab:
            return

        with self.playlist_edit():
            if created_tab:
                target = created
            inserted, skipped = self._insert_library_tracks(target, tracks, row)
            self._finish_library_import(target, inserted, skipped, created_tab)
        return

    def _finish_library_import(self, target, inserted, skipped, created_tab) -> None:
        if not inserted and not created_tab:
            self.statusBar().showMessage("Nothing added — source files are missing.", 4000)
            return
        if inserted:
            target._select_items(inserted)
            self.last_selected_playlist = target.playlist_num
            self.load_preview_track(target.playlist_num, inserted[-1])
        self.refresh_playlist_footer(target)
        self.save_project()
        message = f"Added {len(inserted)} track(s)."
        if skipped:
            message += f" Skipped {skipped} missing file(s)."
        self.statusBar().showMessage(message, 4000)

    def _apply_imported_playlist_font(self, column, playlist, font_size) -> None:
        try:
            size = int(font_size)
        except (TypeError, ValueError):
            return
        size = max(8, min(30, size))
        playlist._font_size = size
        family = get_token("typography.font_family_ui", "Arial")
        playlist.set_playlist_font(QFont(family, size))
        if column is not None and column.current_playlist() is playlist:
            column.font_spin.blockSignals(True)
            column.font_spin.setValue(size)
            column.font_spin.blockSignals(False)

    def _insert_library_tracks(self, playlist, tracks: list, insert_at: int):
        inserted = []
        skipped = 0
        row = max(0, min(int(insert_at), playlist.count()))
        for raw in tracks:
            if not isinstance(raw, dict):
                continue
            snapshot = copy.deepcopy(raw)
            snapshot.pop("source_root", None)
            file_path = str(snapshot.get("path") or "").strip()
            if not file_path:
                item = playlist.add_placeholder_item(
                    display_name=str(snapshot.get("name") or "").strip() or None,
                    row=row,
                )
                row += 1
                self._apply_snapshot_settings(item, snapshot)
                inserted.append(item)
                continue
            if not os.path.isfile(file_path):
                skipped += 1
                continue
            file_path = os.path.abspath(file_path)
            snapshot["path"] = file_path
            item = playlist.add_item_with_path(
                file_path,
                display_name=str(snapshot.get("name") or "").strip() or None,
                load_duration=snapshot.get("duration_ms") is None,
                file_exists=True,
                row=row,
            )
            row += 1
            if snapshot.get("duration_ms") is not None:
                try:
                    set_item_duration(item, int(snapshot["duration_ms"]))
                except (TypeError, ValueError):
                    pass
            lufs = snapshot.get("lufs")
            if isinstance(lufs, (int, float)):
                self._track_lufs[file_path] = float(lufs)
            self._apply_snapshot_settings(item, snapshot)
            channel = snapshot.get("audio_channel_id")
            if channel and str(channel) in self._known_mixer_channel_ids():
                set_item_audio_channel_id(item, str(channel))
            playlist.fileImported.emit(item, file_path)
            inserted.append(item)
        return inserted, skipped

    def refresh_playlist_footer(self, playlist: PlaylistWidget | None = None) -> None:
        columns = getattr(self, "playlist_columns", None) or []
        targets: list[PlaylistWidget] = []
        if playlist is not None:
            targets = [playlist]
        else:
            for column in columns:
                current = column.current_playlist()
                if current is not None:
                    targets.append(current)

        for pl in targets:
            count, total_ms = pl.get_stats()
            hours = total_ms // 3_600_000
            minutes = (total_ms % 3_600_000) // 60_000
            seconds = (total_ms % 60_000) // 1000
            if hours:
                total_text = f"{hours}:{minutes:02d}:{seconds:02d}"
            else:
                total_text = f"{minutes}:{seconds:02d}"
            column = self._column_for_playlist(pl)
            if column is None:
                continue
            # Only update footer when this playlist is the active tab
            if column.current_playlist() is pl:
                column.footer_label.setText(
                    f"Total Tracks: {count}   Total Time: {total_text}"
                )

    def _column_for_playlist(self, playlist: PlaylistWidget):
        columns = getattr(self, "playlist_columns", None) or []
        col_idx = getattr(playlist, "_column_index", None)
        if isinstance(col_idx, int) and 0 <= col_idx < len(columns):
            return columns[col_idx]
        for column in columns:
            if playlist in column.all_playlists():
                return column
        return None

    def get_visible_playlists(self) -> list[PlaylistWidget]:
        """Active tab of each visible column (playback / selection order)."""
        count = self.columns_spin.value() if hasattr(self, "columns_spin") else MAX_PLAYLISTS
        columns = getattr(self, "playlist_columns", None) or []
        result: list[PlaylistWidget] = []
        for column in columns[:count]:
            current = column.current_playlist()
            if current is not None:
                result.append(current)
        return result

    def get_playlist(self, playlist_num: int) -> PlaylistWidget | None:
        for playlist in self.playlists:
            if playlist.playlist_num == playlist_num:
                return playlist
        return None

    def default_playlist_title(self, playlist_num: int) -> str:
        return f"Playlist {playlist_num}"

    def get_playlist_title(self, playlist_num: int) -> str:
        custom = self._playlist_titles.get(playlist_num, "").strip()
        if custom:
            return custom
        playlist = self.get_playlist(playlist_num)
        column = self._column_for_playlist(playlist) if playlist else None
        if column is not None and playlist is not None:
            for i in range(column.tabs.count()):
                page = column.tabs.widget(i)
                pl = getattr(page, "playlist_widget", None) if page else None
                if pl is playlist:
                    text = column.tabs.tabText(i).strip()
                    if text:
                        return text
        return self.default_playlist_title(playlist_num)

    def on_playlist_title_changed(self, playlist_num: int, title: str) -> None:
        title = title.strip()
        default = self.default_playlist_title(playlist_num)
        if not title or title == default:
            self._playlist_titles.pop(playlist_num, None)
            canonical = default
        else:
            self._playlist_titles[playlist_num] = title
            canonical = title
        playlist = self.get_playlist(playlist_num)
        column = self._column_for_playlist(playlist) if playlist else None
        if column is None or playlist is None:
            return
        for i in range(column.tabs.count()):
            page = column.tabs.widget(i)
            pl = getattr(page, "playlist_widget", None) if page else None
            if pl is playlist:
                column.tabs.setTabText(i, canonical)
                break

    def _apply_playlist_header_titles(self) -> None:
        return

    def set_playlist_columns(self, count: int):
        # Apply after the stepper mouse-up so layout reflow does not eat the click.
        self._pending_playlist_columns = int(count)
        QTimer.singleShot(0, self._apply_playlist_columns)

    def _apply_playlist_columns(self) -> None:
        count = getattr(self, "_pending_playlist_columns", None)
        if count is None:
            return
        self._pending_playlist_columns = None
        self._capture_playlist_mixer_splitter_sizes()
        for i, panel in enumerate(self.playlist_panels):
            panel.setVisible(i < count)
        QTimer.singleShot(0, self._restore_playlist_mixer_splitter_sizes)
        if not hasattr(self, "duration_prober"):
            return
        for playlist in self.get_visible_playlists():
            self.duration_prober.probe_playlist(playlist)
            playlist.viewport().update()

    def on_playlist_item_clicked(self, playlist_num, item):
        if item is None:
            return
        self.last_selected_playlist = playlist_num
        for playlist in self.get_visible_playlists():
            if playlist.playlist_num != playlist_num and playlist.currentItem() is not None:
                playlist.blockSignals(True)
                playlist.clearSelection()
                playlist.blockSignals(False)
        self._retain_playlist_keyboard_focus(playlist_num)
        if is_item_document(item):
            self._clear_preview_deck()
            self._preview_playlist_num = playlist_num
            self._preview_item = item
            self._preview_file_path = get_item_file_path(item)
            self._show_playlist_document(item)
        else:
            self.load_preview_track(playlist_num, item)
            self._reveal_script_note(item)
        self._retain_playlist_keyboard_focus(playlist_num)

    def _cue_mixer_scene_for_item(self, item, *, hold: bool = False) -> None:
        scene_id = get_item_mixer_scene_id(item)
        if not scene_id or not hasattr(self, "video_mixer") or self.video_mixer is None:
            return
        self.video_mixer.take_scene_to_main(scene_id, hold=hold)

    def _commit_cued_mixer_scene(self) -> None:
        mixer = getattr(self, "video_mixer", None)
        if mixer is not None and mixer.commit_held_take():
            return
        self._cue_mixer_scene_for_item(self.current_playing_item)

    def _cancel_held_mixer_take(self) -> None:
        mixer = getattr(self, "video_mixer", None)
        if mixer is not None:
            mixer.cancel_held_take()

    def _retain_playlist_keyboard_focus(self, playlist_num: int) -> None:
        """Keep ↑/↓ on the playlist even if preview loading moves focus."""
        self._retain_playlist_focus_num = playlist_num
        for playlist in self.playlists:
            playlist.set_reclaim_focus(playlist.playlist_num == playlist_num)
        self._restore_playlist_keyboard_focus()
        self._update_playlist_focus_highlight()
        QTimer.singleShot(0, self._restore_playlist_keyboard_focus)
        QTimer.singleShot(50, self._restore_playlist_keyboard_focus)
        QTimer.singleShot(200, self._restore_playlist_keyboard_focus)

    def _clear_playlist_focus_retain(self) -> None:
        self._retain_playlist_focus_num = None
        for playlist in self.playlists:
            playlist.set_reclaim_focus(False)
        self._update_playlist_focus_highlight()

    def _restore_playlist_keyboard_focus(self) -> None:
        playlist_num = self._retain_playlist_focus_num
        if playlist_num is None:
            return
        if getattr(self, "_playlist_context_menu_open", False):
            return
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            QTimer.singleShot(50, self._restore_playlist_keyboard_focus)
            return
        playlist = self.get_playlist(playlist_num)
        if playlist is None or not playlist.isVisible():
            return
        focused = QApplication.focusWidget()
        if focused is not None and focused == playlist:
            return
        if QApplication.activePopupWidget() is not None:
            return
        if focused is not None:
            from PyQt6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QMenu

            if isinstance(focused, (QLineEdit, QComboBox, QMenu, QAbstractSpinBox)):
                return
            if self._widget_belongs_to(focused, playlist):
                return
        playlist.setFocus(Qt.FocusReason.OtherFocusReason)

    def on_playlist_focused(self, playlist_num: int) -> None:
        self.last_selected_playlist = playlist_num
        self._retain_playlist_keyboard_focus(playlist_num)

    @staticmethod
    def _widget_belongs_to(widget: QWidget | None, ancestor: QWidget) -> bool:
        # App eventFilter also sees QWindow / QObject — not every target is a QWidget.
        # Use == (C++ identity), not `is` — PyQt may wrap the same object twice.
        if not isinstance(widget, QWidget) or not isinstance(ancestor, QWidget):
            return False
        current: QWidget | None = widget
        while current is not None:
            if current == ancestor:
                return True
            current = current.parentWidget()
        return False

    def _is_playlist_nav_key(self, key: int) -> bool:
        return key in (
            Qt.Key.Key_Up,
            Qt.Key.Key_Down,
            Qt.Key.Key_PageUp,
            Qt.Key.Key_PageDown,
            Qt.Key.Key_Home,
            Qt.Key.Key_End,
        )

    def _focus_allows_playlist_steal(self, widget: QWidget | None) -> bool:
        """False when the user is intentionally typing / picking in a control."""
        if widget is None:
            return True
        from PyQt6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QMenu

        if isinstance(widget, (QLineEdit, QComboBox, QMenu, QAbstractSpinBox)):
            return False
        if hasattr(self, "file_browser") and self._widget_belongs_to(widget, self.file_browser):
            return False
        return True

    def _on_app_focus_changed(self, _old: QWidget | None, new: QWidget | None) -> None:
        if getattr(self, "_playlist_context_menu_open", False):
            return
        if self._retain_playlist_focus_num is not None and new is not None:
            from PyQt6.QtWidgets import QAbstractSpinBox, QComboBox, QLineEdit, QMenu

            playlist = self.get_playlist(self._retain_playlist_focus_num)
            if isinstance(new, (QLineEdit, QComboBox, QMenu, QAbstractSpinBox)):
                self._clear_playlist_focus_retain()
            elif hasattr(self, "file_browser") and self._widget_belongs_to(new, self.file_browser):
                self._clear_playlist_focus_retain()
            elif playlist is not None and new != playlist:
                for other in self.playlists:
                    if other == new and other.playlist_num != self._retain_playlist_focus_num:
                        self._retain_playlist_keyboard_focus(other.playlist_num)
                        break

        self._update_playlist_focus_highlight()
        if hasattr(self, "file_browser") and self.file_browser is not None:
            self.file_browser.update_focus_highlight()

        if self._retain_playlist_focus_num is None:
            return
        playlist = self.get_playlist(self._retain_playlist_focus_num)
        if playlist is None:
            return
        if new == playlist or self._widget_belongs_to(new, playlist):
            return
        if not self._focus_allows_playlist_steal(new):
            return
        QTimer.singleShot(0, self._restore_playlist_keyboard_focus)

    def _update_playlist_focus_highlight(self) -> None:
        focused = QApplication.focusWidget()
        for playlist in self.playlists:
            column = self._column_for_playlist(playlist)
            num = playlist.playlist_num
            in_panel = column is not None and self._widget_belongs_to(focused, column)
            retained = self._retain_playlist_focus_num == num
            is_active = retained or (
                in_panel and column is not None and column.current_playlist() is playlist
            ) or (
                focused is None and self.last_selected_playlist == num
            )
            list_frame = None
            if column is not None:
                list_frame = column.list_frame_for(playlist)
            if list_frame is None:
                list_frame = playlist.parentWidget()
            if list_frame is None:
                continue
            previous = list_frame.property("playlistActive")
            if bool(previous) == bool(is_active):
                continue
            list_frame.setProperty("playlistActive", is_active)
            style = list_frame.style()
            style.unpolish(list_frame)
            style.polish(list_frame)
            list_frame.update()

    def get_selected_track(self) -> tuple[int | None, object | None]:
        if self.last_selected_playlist is not None:
            playlist = self.get_playlist(self.last_selected_playlist)
            if playlist is not None and playlist.isVisible():
                item = playlist.currentItem()
                if item:
                    return self.last_selected_playlist, item

        for playlist in self.get_visible_playlists():
            item = playlist.currentItem()
            if item:
                return playlist.playlist_num, item
        return None, None

    @staticmethod
    def get_track_display_name(item, file_path: str | None) -> str:
        if item and item.text():
            return item.text()
        if file_path:
            return os.path.basename(file_path)
        return "Unknown"

    def on_playlist_item_renamed(self, playlist_num, item):
        playlist = self.get_playlist(playlist_num)
        if playlist is None:
            return
        playlist.viewport().update()
        if self.current_playing_item is not item:
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.update_track_info_playing()
        else:
            self.update_track_info_ready()

    def set_playback_mode(self, mode):
        self.playback_mode = mode
        if hasattr(self, "playback_mode_group"):
            self.playback_mode_group.set_value(mode)
        self._sync_mode_readout()

    def change_playlist_font(self, playlist_num, size):
        playlist = self.get_playlist(playlist_num)
        if playlist is None:
            return
        family = get_token("typography.font_family_ui", "Arial")
        playlist._font_size = int(size)
        playlist.set_playlist_font(QFont(family, size))

    def refresh_playlist_display(self):
        for playlist in self.playlists:
            size = int(getattr(playlist, "_font_size", 13) or 13)
            self.change_playlist_font(playlist.playlist_num, size)
            playlist.viewport().update()
        for playlist in self.get_visible_playlists():
            if hasattr(self, "duration_prober"):
                self.duration_prober.probe_playlist(playlist)
        for playlist in self.playlists:
            self.refresh_playlist_footer(playlist)

    def setup_connections(self):
        app = QApplication.instance()
        if app is not None:
            app.focusChanged.connect(self._on_app_focus_changed)
            app.applicationStateChanged.connect(self._on_playback_occlusion)
        for idx, media_player in enumerate(self._players):
            media_player.positionChanged.connect(
                lambda position, player_idx=idx: self._on_player_position_changed(player_idx, position)
            )
            media_player.durationChanged.connect(
                lambda duration, player_idx=idx: self._on_player_duration_changed(player_idx, duration)
            )
            media_player.mediaStatusChanged.connect(
                lambda status, player_idx=idx: self._on_player_media_status_changed(player_idx, status)
            )
            media_player.playbackStateChanged.connect(
                lambda state, player_idx=idx: self._on_player_playback_state_changed(player_idx, state)
            )
        self.waveform.positionChanged.connect(self.seek)
        self.waveform.rangeChanged.connect(self._on_waveform_range_changed)
        self.waveform.fadeChanged.connect(self._on_waveform_fade_changed)
        self.waveform.widthChanged.connect(self.regenerate_waveform)
        self.waveform.viewChanged.connect(self._on_waveform_view_changed)
        self.preview_waveform.positionChanged.connect(self.seek_preview)
        self.preview_waveform.rangeChanged.connect(self._on_preview_waveform_range_changed)
        self.preview_waveform.fadeChanged.connect(self._on_preview_waveform_fade_changed)
        self.preview_waveform.widthChanged.connect(self.regenerate_preview_waveform)
        self.preview_waveform.viewChanged.connect(self._on_preview_waveform_view_changed)
        self.browser_waveform.positionChanged.connect(self.seek_browser)
        self.browser_waveform.widthChanged.connect(self.regenerate_browser_waveform)
        self.btn_browser_play.clicked.connect(self.browser_play)
        self.btn_browser_pause.clicked.connect(self.browser_pause)
        self.btn_browser_stop.clicked.connect(self.browser_stop)
        self.btn_browser_autoplay.toggled.connect(self.on_browser_autoplay_toggled)
        self.btn_browser_rewind_start.clicked.connect(self.rewind_browser_to_start)
        self.file_browser.audioSelected.connect(self.load_browser_preview)
        self.file_browser.ejectRequested.connect(self.clear_browser_preview)
        if hasattr(self, "btn_preview_eject"):
            self.btn_preview_eject.clicked.connect(self.clear_preview_deck)
        if hasattr(self, "btn_air_eject"):
            self.btn_air_eject.clicked.connect(self.clear_air_deck)

    def _cancel_crossfade(self) -> None:
        self._crossfade_timer.stop()
        self._outgoing_fader.cancel()
        self._incoming_fader.cancel()
        for idx in {self._crossfade_outgoing_idx, self._crossfade_incoming_idx}:
            if idx is not None:
                self._players[idx].clear_high_cut_sweep()
                self._players[idx].stop()
                if idx == self._active_player_idx:
                    self._apply_player_volume(idx, self._playback_volume)
                else:
                    self._apply_player_volume(idx, 0.0)
        self._cancel_pending_playback()
        self._playback_token += 1
        self._crossfade_incoming_path = None
        self._crossfade_outgoing_idx = None
        self._crossfade_incoming_idx = None
        self._crossfade_active = False
        self._high_cut_active = False
        self._crossfade_fade_in_ms = 0
        self._crossfade_incoming_ready_to_play = False
        self._suppress_range_end = False
        self._pending_transition_fade_ms = 0
        self._cancel_held_mixer_take()

    def _start_crossfade_transition(
        self,
        file_path: str,
        abs_path: str,
        fade_ms: int,
        *,
        start_ms: int | None = None,
    ) -> None:
        incoming_idx = 1 - self._active_player_idx
        target = self._pending_program_channel_id or self._deck_channel_id[self._active_player_idx]
        if not self._is_program_channel(target):
            target = MAIN_CHANNEL_ID
        self._deck_channel_id[incoming_idx] = target
        self._rebuild_mix_bus_channels()
        self._crossfade_active = True
        self._high_cut_active = False
        self._crossfade_fade_in_ms = max(1, fade_ms)
        self._crossfade_incoming_path = file_path
        self._crossfade_outgoing_idx = self._active_player_idx
        self._crossfade_incoming_idx = incoming_idx
        self._crossfade_incoming_ready_to_play = False

        self._playback_token += 1
        self._pending_playback_token = self._playback_token
        self._pending_playback_start = True
        self._pending_playback_player_idx = incoming_idx
        self._pending_start_ms = start_ms

        self._prepare_incoming_track(file_path, abs_path)
        start_pos = start_ms if start_ms is not None else self._range_start_ms()
        self.waveform.set_position(start_pos)
        self._apply_player_volume(incoming_idx, 0.0)
        self._incoming_fader.sync_volume(0.0)
        if not self._air_player_has_loaded_source(incoming_idx, abs_path):
            self._set_air_source(incoming_idx, file_path)
        else:
            # Reused deck: still refresh EQ/stems for the incoming path.
            incoming = self._players[incoming_idx]
            incoming.set_eq_state(self._eq_state_for_path(file_path))
            incoming.set_fx_state(self._fx_state_for_path(file_path))
            self._apply_stems_to_player(incoming, file_path)

        # Fade from the level already on air (may be mid track-fade).
        self._outgoing_fader.sync_volume(self._output_volume)
        self._outgoing_fader.fade_to(
            0.0,
            fade_ms,
            on_complete=self._stop_outgoing_player,
        )
        # Incoming starts immediately (same moment as outgoing fade-out).
        self._begin_incoming_crossfade()

    def _stop_outgoing_player(self) -> None:
        idx = self._crossfade_outgoing_idx
        if idx is None:
            return
        self._players[idx].clear_high_cut_sweep()
        self._players[idx].stop()
        self._apply_player_volume(idx, self._playback_volume)

    def _finish_crossfade(self) -> None:
        self._stop_outgoing_player()
        self._crossfade_active = False
        self._high_cut_active = False
        self._crossfade_fade_in_ms = 0
        self._crossfade_incoming_path = None
        self._crossfade_outgoing_idx = None
        self._crossfade_incoming_idx = None
        self._crossfade_incoming_ready_to_play = False
        self._pending_playback_player_idx = None
        # Hand volume back to track envelope (fadein/fadeout markers).
        if (
            self._timeline_fades_enabled()
            and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            and (self._fade_in_ms() > 0 or self._fade_out_ms() > 0)
        ):
            self._apply_timeline_volume(self.player.position())
        else:
            self._set_output_volume(self._playback_volume)

    def _prepare_incoming_crossfade_media(self, duration: int) -> None:
        if not self._current_file_path:
            return
        self.waveform.set_duration(duration)
        self._restore_timeline_state(self._current_file_path, duration)
        if self._pending_start_ms is None:
            self._pending_start_ms = self._range_start_ms()
            self.waveform.set_position(self._pending_start_ms)

    def _on_crossfade_switch_timeout(self) -> None:
        self._begin_incoming_crossfade()

    def _begin_incoming_crossfade(self) -> None:
        if not self._crossfade_active or not self._crossfade_incoming_path:
            return
        self._crossfade_incoming_ready_to_play = True
        if self._pending_start_ms is None:
            self._pending_start_ms = self._range_start_ms()
            self.waveform.set_position(self._pending_start_ms)
        self._try_begin_pending_playback()

    def _remember_program_identity(self) -> None:
        self._program_item = self.current_playing_item
        self._program_playlist = self.current_playing_playlist

    def _assign_active_program_deck(self) -> None:
        target = self._pending_program_channel_id or MAIN_CHANNEL_ID
        if not self._is_program_channel(target):
            target = MAIN_CHANNEL_ID
        self._deck_channel_id[self._active_player_idx] = target
        self._rebuild_mix_bus_channels()

    def _prepare_incoming_track(self, file_path: str, abs_path: str) -> None:
        self._remember_program_identity()
        next_key = self._adopt_item_settings(self.current_playing_item)
        is_new_track = (
            self._displayed_track_key != next_key
            if self._displayed_track_key
            else self._displayed_track_path != abs_path
        )
        if self._displayed_track_key and next_key and self._displayed_track_key != next_key:
            self._save_timeline_for_path(self._displayed_track_path or abs_path)
        elif self._displayed_track_path and self._displayed_track_path != abs_path:
            self._save_timeline_for_path(self._displayed_track_path)
        if self._current_file_path and os.path.abspath(self._current_file_path) != abs_path:
            self._save_timeline_for_path(self._current_file_path)

        self._current_file_path = file_path
        self._fade_out_started = False
        needs_waveform = is_new_track or not self.waveform.waveform_data
        self.waveform.reset_view()
        if is_new_track:
            self.waveform.set_waveform([])
        elif needs_waveform:
            self.waveform.set_waveform([])
        self._displayed_track_path = abs_path
        self._displayed_track_key = next_key
        self._prepare_timeline_for_path(file_path)
        self.update_track_info_playing()
        self._update_file_properties(file_path)
        if needs_waveform:
            QTimer.singleShot(0, lambda path=file_path: self._request_waveform(path))
        self.update_time_display()
        self._update_timeline_labels()

    def _is_incoming_crossfade_loading(self) -> bool:
        return (
            self._crossfade_active
            and self._crossfade_incoming_idx is not None
            and self._pending_playback_start
            and self._pending_playback_player_idx == self._crossfade_incoming_idx
        )

    def on_fade_mode_changed(self, mode: str) -> None:
        if mode not in ("sequential", "crossfade", "high_cut"):
            return
        self._fade_mode = mode
        self._update_fade_mode_ui()
        self.save_config()

    def trigger_fade_mode_take(self, mode: str) -> None:
        """Switch fade mode, then take to air like Space."""
        if mode not in ("sequential", "crossfade", "high_cut"):
            return
        self.on_fade_mode_changed(mode)
        self.handle_space()

    def step_fade_mode(self, direction: int) -> None:
        """Move to the next (+) or previous (−) fade mode, wrapping."""
        order = ("sequential", "crossfade", "high_cut")
        try:
            idx = order.index(self._fade_mode)
        except ValueError:
            idx = 0
        self.on_fade_mode_changed(order[(idx + int(direction)) % len(order)])

    def _handle_transition_arrow(self, event: QKeyEvent) -> bool:
        mods = event.modifiers() & ~(
            Qt.KeyboardModifier.KeypadModifier | Qt.KeyboardModifier.GroupSwitchModifier
        )
        blocked = (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.AltModifier
            | Qt.KeyboardModifier.MetaModifier
        )
        if mods & blocked:
            return False
        shift = Qt.KeyboardModifier.ShiftModifier
        if mods not in (Qt.KeyboardModifier.NoModifier, shift):
            return False
        direction = 1 if event.key() == Qt.Key.Key_Right else -1
        if mods == shift:
            self.step_fade_mode(direction)
        else:
            self.step_fade_preset(direction)
        return True

    def toggle_fade_mode(self) -> None:
        """Cycle SEQ → XFADE → HCUT (kept for compatibility)."""
        self.step_fade_mode(1)

    def _sync_mode_readout(self) -> None:
        label = getattr(self, "mode_status_label", None)
        if label is None:
            return
        playback = {"loop": "LOOP", "next": "NEXT", "stop": "STOP"}.get(
            self.playback_mode, "NEXT"
        )
        fade = {"sequential": "SEQ", "crossfade": "XFADE", "high_cut": "HCUT"}.get(
            self._fade_mode, "SEQ"
        )
        fade_ms = int(self.fade_duration_spin.value()) if hasattr(self, "fade_duration_spin") else 0
        advance = (
            self.space_advances_checkbox.isChecked()
            if hasattr(self, "space_advances_checkbox")
            else False
        )
        parts = [playback, fade, f"{fade_ms} ms"]
        tip_parts = [
            f"Playback {playback}",
            f"Fade {fade}",
            f"Transition {fade_ms} ms",
        ]
        if self._fade_mode == "high_cut":
            q = self._high_cut_q() if hasattr(self, "high_cut_q_spin") else 0.0
            parts.append(f"Q {q:.2f}")
            tip_parts.append(f"Resonance Q {q:.2f}")
        parts.append("ADV" if advance else "ADV OFF")
        tip_parts.append(f"Advance on Space {'on' if advance else 'off'}")
        label.setText(" · ".join(parts))
        label.setToolTip(" · ".join(tip_parts))

    def _update_fade_mode_ui(self) -> None:
        if hasattr(self, "fade_mode_group") and self.fade_mode_group is not None:
            self.fade_mode_group.blockSignals(True)
            self.fade_mode_group.set_value(self._fade_mode)
            self.fade_mode_group.blockSignals(False)
        self._update_fade_mode_button()
        if hasattr(self, "high_cut_q_stepper") and self.high_cut_q_stepper is not None:
            self.high_cut_q_stepper.set_enabled(self._is_high_cut_mode())
        self._sync_mode_readout()

    def _update_fade_mode_button(self) -> None:
        if not hasattr(self, "btn_fade_mode") or self.btn_fade_mode is None:
            return
        icon_name = {
            "crossfade": "fade_mode_2",
            "high_cut": "fade_mode_2",
            "sequential": "fade_mode_1",
        }.get(self._fade_mode, "fade_mode_1")
        icon_px = get_token_int("sizes.icon_button", 18)
        self.btn_fade_mode.setIcon(load_icon(self, icon_name, icon_px))
        self.btn_fade_mode.setIconSize(icon_size(icon_px))
        tips = {
            "crossfade": (
                "Crossfade: panel FADE overlaps decks; "
                "track fadein/fadeout still apply on the waveform"
            ),
            "high_cut": "High cut: resonant filter closes with fadeout, then next track starts clean",
            "sequential": "Sequential: fade out completes before the next track fades in",
        }
        self.btn_fade_mode.setToolTip(tips.get(self._fade_mode, tips["sequential"]))

    def _is_crossfade_mode(self) -> bool:
        return self._fade_mode == "crossfade"

    def _is_high_cut_mode(self) -> bool:
        return self._fade_mode == "high_cut"

    def _timeline_fades_enabled(self) -> bool:
        # Track fadein/fadeout (waveform + preview) apply in SEQ and XFADE.
        # HCUT keeps the next take clean (no track envelope).
        return self._fade_mode != "high_cut"

    def reset_waveform_zoom(self) -> None:
        self.waveform.reset_view()

    def rewind_to_start(self) -> None:
        if self.player.duration() <= 0 and not self._current_file_path:
            return
        start_ms = self._range_start_ms()
        was_playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        self._range_end_latched = False
        self._fade_out_started = False
        if self.player.duration() > 0:
            self.player.setPosition(start_ms)
            self._seek_target_ms = start_ms if start_ms > 0 else None
        self.waveform.set_position(start_ms)
        self.volume_fader.cancel()
        if was_playing:
            self._apply_timeline_volume(start_ms)
        elif self._timeline_fades_enabled():
            self._set_output_volume(self._volume_for_position(start_ms))
        else:
            self._set_output_volume(self._playback_volume)
        self.update_time_display()

    def on_waveform_res_toggled(self, checked: bool) -> None:
        self._waveform_res_enabled = checked
        if self._current_file_path and (self.waveform.is_zoomed or not checked):
            self._request_waveform(self._current_file_path, self.waveform.width())

    def _refresh_res_waveform(self) -> None:
        if self._current_file_path and self.waveform.is_zoomed and self._waveform_res_enabled:
            self._request_waveform(self._current_file_path, self.waveform.width())

    def _on_waveform_view_changed(self) -> None:
        zoomed = self.waveform.is_zoomed
        zoom_changed = zoomed != self._waveform_was_zoomed
        self._waveform_was_zoomed = zoomed

        if hasattr(self, "btn_zoom_reset"):
            self.btn_zoom_reset.setEnabled(zoomed)
        if hasattr(self, "btn_waveform_res"):
            self.btn_waveform_res.setEnabled(zoomed)
            if not zoomed and self.btn_waveform_res.isChecked():
                self.btn_waveform_res.blockSignals(True)
                self.btn_waveform_res.setChecked(False)
                self.btn_waveform_res.blockSignals(False)
                self._waveform_res_enabled = False

        if not self._current_file_path:
            return
        if zoomed and self._waveform_res_enabled:
            self._res_waveform_timer.start(120)
        elif zoom_changed and not zoomed:
            self._request_waveform(self._current_file_path, self.waveform.width())

    def _update_zoom_reset_button(self) -> None:
        self._on_waveform_view_changed()

    def regenerate_waveform(self, width: int):
        if self._is_window_resizing or not self._current_file_path or width <= 0:
            return
        self._request_waveform(self._current_file_path, width)

    def _waveform_num_bars(self, width: int) -> int:
        return max(1000, width * 4)

    def _waveform_load_params(
        self,
        waveform: AudioWaveform,
        file_path: str,
        width: int,
        res_enabled: bool,
    ) -> tuple[int, int, int]:
        num_bars = self._waveform_num_bars(width)
        start_ms = 0
        end_ms = 0
        if res_enabled and waveform.is_zoomed:
            start_ms = waveform.view_start_ms
            end_ms = waveform.visible_end_ms
        return num_bars, start_ms, end_ms

    def _apply_waveform_entry(
        self,
        waveform: AudioWaveform,
        entry: WaveformCacheEntry,
        start_ms: int,
        end_ms: int,
    ) -> None:
        if start_ms > 0 or end_ms > start_ms:
            map_start = entry.map_start_ms if entry.map_start_ms > 0 else start_ms
            map_end = entry.map_end_ms if entry.map_end_ms > 0 else end_ms
            waveform.set_waveform(entry.data, map_start_ms=map_start, map_end_ms=map_end)
        else:
            waveform.set_waveform(entry.data)

    def _try_apply_cached_waveform(
        self,
        waveform: AudioWaveform,
        file_path: str,
        width: int,
        res_enabled: bool,
        *,
        store: bool = True,
    ) -> bool:
        if width <= 0 or not file_path:
            return False
        num_bars, start_ms, end_ms = self._waveform_load_params(
            waveform,
            file_path,
            width,
            res_enabled,
        )
        key = WaveformCacheKey.create(
            file_path,
            num_bars,
            start_ms=start_ms,
            end_ms=end_ms,
        )
        entry = self._waveform_cache.get(key)
        if entry is not None and entry.data:
            self._apply_waveform_entry(waveform, entry, start_ms, end_ms)
            return True

        # Disk cache: full-track only (not zoomed RES windows)
        if start_ms == 0 and end_ms == 0:
            peaks = load_peaks(file_path, num_bars)
            if peaks:
                if store:
                    self._store_waveform_cache(file_path, peaks, 0, 0)
                self._apply_waveform_entry(
                    waveform,
                    WaveformCacheEntry(data=peaks),
                    0,
                    0,
                )
                return True
        return False

    def _store_waveform_cache(
        self,
        file_path: str,
        data: list,
        start_ms: int,
        end_ms: int,
    ) -> None:
        if not data:
            return
        key = WaveformCacheKey.create(
            file_path,
            len(data),
            start_ms=start_ms,
            end_ms=end_ms,
        )
        map_start = start_ms if start_ms > 0 else 0
        map_end = end_ms if end_ms > start_ms else 0
        self._waveform_cache.put(
            key,
            WaveformCacheEntry(
                data=list(data),
                map_start_ms=map_start,
                map_end_ms=map_end,
            ),
        )

    def _request_waveform(self, file_path: str, width: int | None = None) -> None:
        if not file_path:
            return
        if width is None:
            width = self.waveform.width()
        if width <= 0:
            return
        if self._try_apply_cached_waveform(
            self.waveform,
            file_path,
            width,
            self._waveform_res_enabled,
        ):
            return
        num_bars, start_ms, end_ms = self._waveform_load_params(
            self.waveform,
            file_path,
            width,
            self._waveform_res_enabled,
        )
        self._waveform_request_id = self.waveform_loader.request(
            file_path,
            num_bars,
            start_ms=start_ms,
            end_ms=end_ms,
        )

    def _on_waveform_ready(
        self,
        file_path: str,
        data: list,
        request_id: int,
        start_ms: int,
        end_ms: int,
    ) -> None:
        if request_id != self._waveform_request_id:
            return
        current_path = self._current_file_path or self._displayed_track_path
        if not current_path:
            return
        if os.path.abspath(file_path) != os.path.abspath(current_path):
            return
        self._store_waveform_cache(file_path, data, start_ms, end_ms)
        # Persist full-track peaks so waveform survives restart
        if (start_ms == 0 and end_ms == 0) and data:
            from app.analysis_cache import (
                CANONICAL_WAVEFORM_BARS,
                has_waveform_cache,
                load_bpm,
                resample_peaks,
                save_analysis,
            )

            if not has_waveform_cache(file_path):
                peaks = (
                    data
                    if len(data) >= CANONICAL_WAVEFORM_BARS
                    else resample_peaks(data, CANONICAL_WAVEFORM_BARS)
                )
                save_analysis(
                    file_path,
                    bpm=load_bpm(file_path),
                    peaks=peaks,
                    num_bars=len(peaks),
                )
        if start_ms > 0 or end_ms > start_ms:
            self.waveform.set_waveform(data, map_start_ms=start_ms, map_end_ms=end_ms)
        else:
            self.waveform.set_waveform(data)

    def resizeEvent(self, event):
        new_size = event.size()
        if self._stable_window_size is None:
            self._stable_window_size = new_size
            super().resizeEvent(event)
            return

        if new_size == self._stable_window_size:
            super().resizeEvent(event)
            return

        if not self._is_window_resizing:
            self._is_window_resizing = True
            self.waveform.set_deferred_render(True)
            self.preview_waveform.set_deferred_render(True)
        self._resize_finish_timer.start(200)
        super().resizeEvent(event)

    def _finish_window_resize(self):
        if not self._is_window_resizing:
            return
        self._is_window_resizing = False
        self._stable_window_size = self.size()
        self.waveform.set_deferred_render(False)
        self.preview_waveform.set_deferred_render(False)
        self.regenerate_waveform(self.waveform.width())
        self.regenerate_preview_waveform(self.preview_waveform.width())
        self.waveform.set_position(self.player.position())
        self.preview_waveform.set_position(self._preview_player.position())

    @staticmethod
    def _timeline_state_to_dict(state: TimelineState) -> dict:
        return {
            "range_start_ms": state.range_start_ms,
            "range_end_ms": state.range_end_ms,
            "fade_in_ms": state.fade_in_ms,
            "fade_out_ms": state.fade_out_ms,
        }

    @staticmethod
    def _timeline_state_from_dict(data: dict) -> TimelineState:
        return TimelineState(
            range_start_ms=int(data.get("range_start_ms", 0)),
            range_end_ms=int(data.get("range_end_ms", 0)),
            fade_in_ms=int(data.get("fade_in_ms", 0)),
            fade_out_ms=int(data.get("fade_out_ms", 0)),
        )

    def _window_title(self) -> str:
        name = getattr(self.project, "name", None) or "Untitled"
        if getattr(self.project, "is_untitled", lambda: False)():
            return f"{APP_NAME} — Untitled"
        return f"{APP_NAME} — {name}"

    def _update_window_title(self) -> None:
        self.setWindowTitle(self._window_title())

    def _setup_menus(self) -> None:
        self._setup_project_menu()
        self._setup_edit_menu()
        self._setup_view_menu()
        self._setup_midi_menu()
        self._setup_remote_menu()
        self._setup_settings_menu()
        self._setup_about_menu()

    def _setup_project_menu(self) -> None:
        menu = self.menuBar().addMenu("Project")
        act_new = QAction("New Project", self)
        act_new.triggered.connect(self.new_project)
        menu.addAction(act_new)
        act_open = QAction("Open Project…", self)
        act_open.triggered.connect(self.open_project)
        menu.addAction(act_open)
        self._recent_projects_menu = menu.addMenu("Recent Projects")
        self._recent_projects_menu.aboutToShow.connect(self._sync_recent_projects_menu)
        menu.addSeparator()
        act_save = QAction("Save Project", self)
        act_save.setShortcut("Ctrl+S")
        act_save.triggered.connect(self.save_project)
        menu.addAction(act_save)
        act_save_as = QAction("Save Project As…", self)
        act_save_as.triggered.connect(self.save_project_as)
        menu.addAction(act_save_as)
        menu.addSeparator()
        act_library = QAction("Project Manager", self)
        act_library.triggered.connect(self.show_project_manager)
        menu.addAction(act_library)

    def _setup_edit_menu(self) -> None:
        menu = self.menuBar().addMenu("Edit")
        menu.aboutToShow.connect(self._sync_edit_menu_actions)
        self._act_undo = QAction("Undo", self)
        self._act_undo.setShortcuts(
            [QKeySequence(QKeySequence.StandardKey.Undo), QKeySequence("Ctrl+Z")]
        )
        self._act_undo.triggered.connect(self.undo_playlist_edit)
        menu.addAction(self._act_undo)
        self._act_redo = QAction("Redo", self)
        self._act_redo.setShortcuts(
            [
                QKeySequence(QKeySequence.StandardKey.Redo),
                QKeySequence("Ctrl+Shift+Z"),
            ]
        )
        self._act_redo.triggered.connect(self.redo_playlist_edit)
        menu.addAction(self._act_redo)

    def _sync_edit_menu_actions(self) -> None:
        history = getattr(self, "_edit_history", None)
        can_undo = bool(history and history.can_undo())
        can_redo = bool(history and history.can_redo())
        if self._text_input_focused() or self._is_editing_playlist():
            can_undo = True
            can_redo = True
        self._act_undo.setEnabled(can_undo)
        self._act_redo.setEnabled(can_redo)

    def _sync_recent_projects_menu(self) -> None:
        self._recent_projects_menu.clear()
        if not self._recent_projects:
            act = QAction("No recent projects", self)
            act.setEnabled(False)
            self._recent_projects_menu.addAction(act)
            return
        for path in self._recent_projects:
            name = Path(path).name
            act = QAction(name, self)
            act.triggered.connect(lambda checked, p=path: self.open_project_at(p))
            self._recent_projects_menu.addAction(act)
        self._recent_projects_menu.addSeparator()
        act_clear = QAction("Clear Recent Projects", self)
        act_clear.triggered.connect(self._clear_recent_projects)
        self._recent_projects_menu.addAction(act_clear)

    def _setup_view_menu(self) -> None:
        menu = self.menuBar().addMenu("View")
        menu.aboutToShow.connect(self._sync_view_menu_actions)

        self._view_file_browser_act = QAction("File Browser", self)
        self._view_file_browser_act.setCheckable(True)
        self._view_file_browser_act.toggled.connect(self._on_view_file_browser_toggled)
        menu.addAction(self._view_file_browser_act)

        self._view_control_panel_act = QAction("Control Panel", self)
        self._view_control_panel_act.setCheckable(True)
        self._view_control_panel_act.toggled.connect(self._on_view_control_panel_toggled)
        menu.addAction(self._view_control_panel_act)

        self._view_file_properties_act = QAction("Preview Properties", self)
        self._view_file_properties_act.setCheckable(True)
        self._view_file_properties_act.toggled.connect(self._on_view_file_properties_toggled)
        menu.addAction(self._view_file_properties_act)

        self._view_timeline_act = QAction("Timeline", self)
        self._view_timeline_act.setCheckable(True)
        self._view_timeline_act.toggled.connect(self._on_view_timeline_toggled)
        menu.addAction(self._view_timeline_act)

        self._view_playlists_act = QAction("Playlists", self)
        self._view_playlists_act.setCheckable(True)
        self._view_playlists_act.toggled.connect(self._on_view_playlists_toggled)
        menu.addAction(self._view_playlists_act)

        self._view_video_mixer_act = QAction("Video Mixer", self)
        self._view_video_mixer_act.setCheckable(True)
        self._view_video_mixer_act.toggled.connect(self._on_view_video_mixer_toggled)
        menu.addAction(self._view_video_mixer_act)

        self._view_eq_act = QAction("Equalizer", self)
        self._view_eq_act.setCheckable(True)
        self._view_eq_act.toggled.connect(self._on_view_eq_toggled)
        menu.addAction(self._view_eq_act)

        self._view_mixer_act = QAction("Audio Mixer", self)
        self._view_mixer_act.setCheckable(True)
        self._view_mixer_act.toggled.connect(self._on_view_mixer_toggled)
        menu.addAction(self._view_mixer_act)

        self._view_master_eq_act = QAction("Master EQ", self)
        self._view_master_eq_act.setCheckable(True)
        self._view_master_eq_act.toggled.connect(self._on_view_master_eq_toggled)
        menu.addAction(self._view_master_eq_act)

        self._view_script_act = QAction("PDF Window", self)
        self._view_script_act.setCheckable(True)
        self._view_script_act.setToolTip(
            "Optional floating copy of the concert script. "
            "Docked tabs: Concert script and Document."
        )
        self._view_script_act.toggled.connect(self._on_view_script_toggled)
        menu.addAction(self._view_script_act)

        self._sync_view_menu_actions()

    def _setup_midi(self) -> None:
        self._midi = MidiHub(self)
        self._midi.ccReceived.connect(self._on_midi_cc)
        self._midi.learnChanged.connect(self._on_midi_learn_changed)
        self._midi.bindingChanged.connect(self._on_midi_binding_changed)
        self._midi.buttonTriggered.connect(self._on_midi_button_triggered)
        if not hasattr(self, "_midi_extra_buttons"):
            self._midi_extra_buttons = {}
            self._midi_button_tips = {}
        self._midi_button_meta = {
            TARGET_ON_AIR: (
                self.btn_space,
                "Load preview to air (same as Space key)",
            ),
            TARGET_STOP: (
                self.btn_escape,
                "Stop everything (same as Escape)",
            ),
            TARGET_FADE_SEQ: (
                self.fade_mode_group.button_for("sequential"),
                "SEQ take · Space with sequential fade",
            ),
            TARGET_FADE_XFADE: (
                self.fade_mode_group.button_for("crossfade"),
                "XFADE take · Space with crossfade",
            ),
            TARGET_FADE_HCUT: (
                self.fade_mode_group.button_for("high_cut"),
                "HCUT take · Space with high-cut",
            ),
            TARGET_FADE_PRESET_PREV: (
                self.fade_duration_stepper.down_button(),
                "Previous air fade preset",
            ),
            TARGET_FADE_PRESET_NEXT: (
                self.fade_duration_stepper.up_button(),
                "Next air fade preset",
            ),
        }
        for target, (button, base_tip) in self._midi_button_meta.items():
            if button is None:
                continue
            button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            button.customContextMenuRequested.connect(
                lambda pos, t=target, b=button: self._show_midi_button_menu(b, t, pos)
            )
            self._refresh_midi_button_ui(target, base_tip)
        for target, tip in list(getattr(self, "_midi_button_tips", {}).items()):
            self._refresh_midi_button_ui(target, tip)
        self._midi.start()

    def _setup_midi_menu(self) -> None:
        menu = self.menuBar().addMenu("MIDI")
        menu.aboutToShow.connect(self._sync_midi_menu)
        self._midi_learn_act = QAction("Learn Master Volume", self)
        self._midi_learn_act.triggered.connect(self._midi_learn_master)
        menu.addAction(self._midi_learn_act)
        self._midi_clear_act = QAction("Clear Master Volume mapping", self)
        self._midi_clear_act.triggered.connect(self._midi_clear_master)
        menu.addAction(self._midi_clear_act)
        self._midi_master_range_act = QAction("Master Volume MIDI range…", self)
        self._midi_master_range_act.triggered.connect(self._midi_edit_master_range)
        menu.addAction(self._midi_master_range_act)
        menu.addSeparator()
        self._midi_learn_on_air_act = QAction("Learn ON AIR", self)
        self._midi_learn_on_air_act.triggered.connect(
            lambda: self._midi_learn_button(TARGET_ON_AIR)
        )
        menu.addAction(self._midi_learn_on_air_act)
        self._midi_clear_on_air_act = QAction("Clear ON AIR mapping", self)
        self._midi_clear_on_air_act.triggered.connect(
            lambda: self._midi_clear_button(TARGET_ON_AIR)
        )
        menu.addAction(self._midi_clear_on_air_act)
        self._midi_learn_stop_act = QAction("Learn Stop", self)
        self._midi_learn_stop_act.triggered.connect(
            lambda: self._midi_learn_button(TARGET_STOP)
        )
        menu.addAction(self._midi_learn_stop_act)
        self._midi_clear_stop_act = QAction("Clear Stop mapping", self)
        self._midi_clear_stop_act.triggered.connect(
            lambda: self._midi_clear_button(TARGET_STOP)
        )
        menu.addAction(self._midi_clear_stop_act)
        menu.addSeparator()
        takes = menu.addMenu("Fade Takes")
        self._midi_button_menu_items: list[tuple[str, QAction, QAction, str]] = [
            (TARGET_ON_AIR, self._midi_clear_on_air_act, self._midi_learn_on_air_act, "ON AIR"),
            (TARGET_STOP, self._midi_clear_stop_act, self._midi_learn_stop_act, "Stop"),
        ]
        for target, label in (
            (TARGET_FADE_SEQ, "SEQ"),
            (TARGET_FADE_XFADE, "XFADE"),
            (TARGET_FADE_HCUT, "HCUT"),
        ):
            learn = QAction(f"Learn {label}", self)
            learn.triggered.connect(lambda _checked=False, t=target: self._midi_learn_button(t))
            takes.addAction(learn)
            clear = QAction(f"Clear {label} mapping", self)
            clear.triggered.connect(lambda _checked=False, t=target: self._midi_clear_button(t))
            takes.addAction(clear)
            self._midi_button_menu_items.append((target, clear, learn, f"{label} take"))
        presets = menu.addMenu("Fade Presets")
        for target, label in (
            (TARGET_FADE_PRESET_PREV, "Previous"),
            (TARGET_FADE_PRESET_NEXT, "Next"),
        ):
            learn = QAction(f"Learn {label}", self)
            learn.triggered.connect(lambda _checked=False, t=target: self._midi_learn_button(t))
            presets.addAction(learn)
            clear = QAction(f"Clear {label} mapping", self)
            clear.triggered.connect(lambda _checked=False, t=target: self._midi_clear_button(t))
            presets.addAction(clear)
            self._midi_button_menu_items.append((target, clear, learn, f"Fade {label}"))
        marks = menu.addMenu("PDF Marks")
        for target, label in (
            (TARGET_PDF_CUE_PREV, "Previous mark"),
            (TARGET_PDF_CUE_NEXT, "Next mark"),
        ):
            learn = QAction(f"Learn {label}", self)
            learn.triggered.connect(lambda _checked=False, t=target: self._midi_learn_button(t))
            marks.addAction(learn)
            clear = QAction(f"Clear {label} mapping", self)
            clear.triggered.connect(lambda _checked=False, t=target: self._midi_clear_button(t))
            marks.addAction(clear)
            self._midi_button_menu_items.append((target, clear, learn, label))
        menu.addSeparator()
        refresh = QAction("Refresh MIDI inputs", self)
        refresh.triggered.connect(self._midi_refresh_inputs)
        menu.addAction(refresh)
        self._midi_menu = menu

    def _sync_midi_menu(self) -> None:
        binding = self._midi.binding_for(TARGET_MASTER_VOLUME) if hasattr(self, "_midi") else None
        if binding is None:
            binding = (
                self._midi.binding_for(TARGET_MIXER_FADER_MASTER)
                if hasattr(self, "_midi")
                else None
            )
        if binding is None:
            self._midi_clear_act.setText("Clear Master Volume mapping")
            self._midi_clear_act.setEnabled(False)
            self._midi_master_range_act.setEnabled(False)
        else:
            self._midi_clear_act.setText(f"Clear Master Volume ({binding.label()})")
            self._midi_clear_act.setEnabled(True)
            self._midi_master_range_act.setEnabled(True)
        learning = bool(getattr(self, "_midi", None) and self._midi.learn_target)
        self._midi_learn_act.setText(
            "Cancel MIDI Learn" if learning else "Learn Master Volume"
        )
        for target, clear_act, learn_act, label in self._midi_button_menu_items:
            binding = self._midi.binding_for(target) if hasattr(self, "_midi") else None
            if binding is None:
                clear_act.setText(f"Clear {label} mapping")
                clear_act.setEnabled(False)
            else:
                clear_act.setText(f"Clear {label} ({binding.label()})")
                clear_act.setEnabled(True)
            learn_act.setText(
                "Cancel MIDI Learn"
                if learning and self._midi.learn_target == target
                else f"Learn {label}"
            )

    def _midi_learn_master(self) -> None:
        if not self._ensure_midi_available():
            return
        if not hasattr(self, "_midi"):
            return
        if self._midi.learn_target:
            self._midi.cancel_learn()
            return
        self._midi.start_learn(TARGET_MASTER_VOLUME)

    def _midi_learn_button(self, target: str) -> None:
        if not self._ensure_midi_available():
            return
        if not hasattr(self, "_midi"):
            return
        if self._midi.learn_target == target:
            self._midi.cancel_learn()
            return
        if self._midi.learn_target:
            self._midi.cancel_learn()
        self._midi.start_learn(target)

    def _midi_clear_master(self) -> None:
        if hasattr(self, "_midi"):
            self._midi.clear_binding(TARGET_MASTER_VOLUME)
            self._midi.clear_binding(TARGET_MIXER_FADER_MASTER)
            self._sync_mixer_midi_labels()

    def _midi_clear_button(self, target: str) -> None:
        if hasattr(self, "_midi"):
            self._midi.clear_binding(target)

    def _ensure_midi_available(self) -> bool:
        if midi_available():
            return True
        QMessageBox.warning(
            self,
            "MIDI",
            "MIDI support needs python-rtmidi.\nInstall with: pip install python-rtmidi",
        )
        return False

    def _show_midi_button_menu(self, button, target: str, pos) -> None:
        menu = QMenu(button)
        learning = hasattr(self, "_midi") and self._midi.learn_target == target
        if learning:
            menu.addAction("Cancel MIDI Learn", self._midi.cancel_learn)
        else:
            menu.addAction(
                "MIDI Learn…",
                lambda: self._midi_learn_button(target),
            )
            binding = self._midi.binding_for(target) if hasattr(self, "_midi") else None
            clear = menu.addAction("Clear MIDI mapping")
            clear.setEnabled(binding is not None)
            clear.triggered.connect(lambda: self._midi_clear_button(target))
        menu.exec(button.mapToGlobal(pos))

    def _refresh_midi_button_ui(self, target: str, base_tooltip: str) -> None:
        buttons: list = []
        meta = getattr(self, "_midi_button_meta", {}).get(target)
        if meta is not None and meta[0] is not None:
            buttons.append(meta[0])
        for button in getattr(self, "_midi_extra_buttons", {}).get(target, []):
            if button is not None and button not in buttons:
                buttons.append(button)
        if not buttons:
            return
        binding = self._midi.binding_for(target) if hasattr(self, "_midi") else None
        learning = hasattr(self, "_midi") and self._midi.learn_target == target
        if learning:
            tip = f"{base_tooltip} · нажмите MIDI-кнопку (Note) или CC"
        elif binding is not None:
            tip = f"{base_tooltip} · MIDI {binding.label()} · right-click to reassign"
        else:
            tip = f"{base_tooltip} · right-click for MIDI Learn"
        for button in buttons:
            button.setProperty("midiLearn", learning)
            style = button.style()
            style.unpolish(button)
            style.polish(button)
            button.setToolTip(tip)

    def _refresh_all_midi_button_ui(self) -> None:
        seen: set[str] = set()
        for target, (_, base_tip) in getattr(self, "_midi_button_meta", {}).items():
            seen.add(target)
            self._refresh_midi_button_ui(target, base_tip)
        for target, tip in getattr(self, "_midi_button_tips", {}).items():
            if target not in seen:
                self._refresh_midi_button_ui(target, tip)

    def _bind_script_midi_buttons(self, view: PdfScriptView) -> None:
        if not hasattr(self, "_midi_extra_buttons"):
            self._midi_extra_buttons = {}
            self._midi_button_tips = {}
        prev_btn, next_btn = view.cue_step_buttons()
        self._bind_midi_target_button(
            prev_btn,
            TARGET_PDF_CUE_PREV,
            "Previous PDF mark. Loads that track in Preview.",
        )
        self._bind_midi_target_button(
            next_btn,
            TARGET_PDF_CUE_NEXT,
            "Next PDF mark. Loads that track in Preview.",
        )

    def _bind_midi_target_button(self, button, target: str, tip: str) -> None:
        if button is None:
            return
        extras = self._midi_extra_buttons.setdefault(target, [])
        if button in extras:
            return
        extras.append(button)
        self._midi_button_tips[target] = tip
        button.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        button.customContextMenuRequested.connect(
            lambda pos, t=target, b=button: self._show_midi_button_menu(b, t, pos)
        )
        if hasattr(self, "_midi"):
            self._refresh_midi_button_ui(target, tip)

    def _midi_refresh_inputs(self) -> None:
        if hasattr(self, "_midi"):
            self._midi.refresh()

    def _on_midi_learn_changed(self, target: str) -> None:
        self._refresh_all_midi_button_ui()
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is not None:
            panel.master_strip.set_learning(
                target in (TARGET_MASTER_VOLUME, TARGET_MIXER_FADER_MASTER)
            )
            for info in self._mixer_channels:
                cid = str(info["id"])
                panel.set_channel_learning(cid, target == mixer_fader_target(cid))

    def _on_midi_binding_changed(self, target: str) -> None:
        if target in (TARGET_MASTER_VOLUME, TARGET_MIXER_FADER_MASTER):
            self._sync_mixer_midi_labels()
        elif is_mixer_fader_target(target):
            self._sync_mixer_midi_labels()
        if target in getattr(self, "_midi_button_meta", {}):
            _, base_tip = self._midi_button_meta[target]
            self._refresh_midi_button_ui(target, base_tip)
        elif target in getattr(self, "_midi_button_tips", {}):
            self._refresh_midi_button_ui(target, self._midi_button_tips[target])
        self.save_config()

    def _on_midi_button_triggered(self, target: str) -> None:
        if target == TARGET_ON_AIR:
            self.handle_space()
        elif target == TARGET_STOP:
            self.stop()
        elif target in FADE_MODE_TAKE_TARGETS:
            self.trigger_fade_mode_take(FADE_MODE_TAKE_TARGETS[target])
        elif target == TARGET_FADE_PRESET_PREV:
            self.step_fade_preset(-1)
        elif target == TARGET_FADE_PRESET_NEXT:
            self.step_fade_preset(1)
        elif target == TARGET_PDF_CUE_PREV:
            self.step_pdf_cue(-1)
        elif target == TARGET_PDF_CUE_NEXT:
            self.step_pdf_cue(1)

    def _midi_binding_for_master(self):
        if not hasattr(self, "_midi"):
            return None
        binding = self._midi.binding_for(TARGET_MASTER_VOLUME)
        if binding is None:
            binding = self._midi.binding_for(TARGET_MIXER_FADER_MASTER)
        return binding

    def _midi_edit_value_map(
        self,
        target: str,
        *,
        title: str,
        mode: str,
    ) -> None:
        if not hasattr(self, "_midi"):
            return
        binding = self._midi.binding_for(target)
        if binding is None:
            return
        from PyQt6.QtWidgets import QDialog

        from app.ui.midi_range_dialog import MidiRangeDialog

        dialog = MidiRangeDialog(self, title=title, binding=binding, mode=mode)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        if dialog.wants_default_mapping():
            self._midi.clear_binding_value_map(target)
        else:
            midi_min, midi_max, out_min, out_max = dialog.result_map()
            self._midi.set_binding_value_map(
                target,
                midi_min=midi_min,
                midi_max=midi_max,
                out_min=out_min,
                out_max=out_max,
            )
        if is_mixer_fader_target(target):
            self._sync_mixer_midi_labels()

    def _midi_edit_master_range(self) -> None:
        for target in (TARGET_MASTER_VOLUME, TARGET_MIXER_FADER_MASTER):
            if hasattr(self, "_midi") and self._midi.binding_for(target) is not None:
                self._midi_edit_value_map(
                    target,
                    title="Master volume MIDI range",
                    mode="master_linear",
                )
                return
        if hasattr(self, "_midi") and self._midi_binding_for_master() is None:
            from PyQt6.QtWidgets import QMessageBox

            QMessageBox.information(
                self,
                "MIDI",
                "Assign Master volume with MIDI Learn first.",
            )

    def _midi_edit_mixer_fader_range(self, channel_id: str) -> None:
        target = mixer_fader_target(str(channel_id))
        self._midi_edit_value_map(
            target,
            title="Channel fader MIDI range",
            mode="fader_db",
        )

    def _on_midi_cc(self, channel: int, cc: int, value: int) -> None:
        if not hasattr(self, "_midi"):
            return

        # Master volume (legacy + mixer master alias)
        for target in (TARGET_MASTER_VOLUME, TARGET_MIXER_FADER_MASTER):
            binding = self._midi.binding_for(target)
            if (
                binding is not None
                and binding.kind == "cc"
                and binding.number == cc
                and binding.channel == channel
            ):
                vol = map_midi_to_master_linear(binding, value)
                self._on_master_volume_changed(vol)
                panel = getattr(self, "audio_mixer_panel", None)
                if panel is not None:
                    panel.master_strip.set_master_volume(vol)
                return

        for info in self._mixer_channels:
            cid = str(info["id"])
            target = mixer_fader_target(cid)
            binding = self._midi.binding_for(target)
            if (
                binding is None
                or binding.kind != "cc"
                or binding.number != cc
                or binding.channel != channel
            ):
                continue
            db = map_midi_to_fader_db(binding, value)
            self._set_mixer_channel_fader(cid, db)
            panel = getattr(self, "audio_mixer_panel", None)
            if panel is not None:
                panel.set_channel_fader_db(cid, db)
            return

    def _midi_learn_mixer_fader(self, channel_id: str) -> None:
        if not self._ensure_midi_available():
            return
        if not hasattr(self, "_midi"):
            return
        target = mixer_fader_target(str(channel_id))
        self._midi.start_learn(target)
        panel = getattr(self, "audio_mixer_panel", None)
        if panel is not None:
            panel.set_channel_learning(str(channel_id), True)

    def _midi_clear_mixer_fader(self, channel_id: str) -> None:
        if not hasattr(self, "_midi"):
            return
        self._midi.clear_binding(mixer_fader_target(str(channel_id)))
        self._sync_mixer_midi_labels()
        self.save_config()

    def _setup_remote_menu(self) -> None:
        menu = self.menuBar().addMenu("Remote")
        menu.aboutToShow.connect(self._sync_remote_menu)
        self._remote_enable_act = QAction("Enable Remote Control", self)
        self._remote_enable_act.setCheckable(True)
        self._remote_enable_act.setChecked(True)
        self._remote_enable_act.toggled.connect(self._on_remote_enabled_toggled)
        menu.addAction(self._remote_enable_act)
        menu.addSeparator()
        self._remote_address_act = QAction("Address: —", self)
        self._remote_address_act.triggered.connect(self._show_remote_address)
        menu.addAction(self._remote_address_act)
        self._remote_copy_act = QAction("Copy Address", self)
        self._remote_copy_act.triggered.connect(self._copy_remote_url)
        menu.addAction(self._remote_copy_act)
        self._sync_remote_menu()

    def _sync_remote_menu(self) -> None:
        if not hasattr(self, "_remote_enable_act") or not hasattr(self, "_remote"):
            return
        running = self._remote.is_running
        self._remote_enable_act.blockSignals(True)
        self._remote_enable_act.setChecked(bool(self._remote.enabled and running))
        self._remote_enable_act.blockSignals(False)
        url = self._remote.primary_url() if running else None
        if url:
            self._remote_address_act.setText(f"Address: {url}")
            self._remote_address_act.setEnabled(True)
            self._remote_copy_act.setEnabled(True)
        else:
            self._remote_address_act.setText("Address: —")
            self._remote_address_act.setEnabled(False)
            self._remote_copy_act.setEnabled(False)

    def _on_remote_enabled_toggled(self, checked: bool) -> None:
        ok = self._remote.set_enabled(checked)
        if checked and not ok:
            QMessageBox.warning(
                self,
                "Remote Control",
                "Could not start the remote server. The port may already be in use.",
            )
            self._remote_enable_act.blockSignals(True)
            self._remote_enable_act.setChecked(False)
            self._remote_enable_act.blockSignals(False)
        self._sync_remote_menu()
        self.save_config()

    def _show_remote_address(self) -> None:
        if not self._remote.is_running:
            QMessageBox.information(
                self,
                "Remote Control",
                "Remote control is off. Enable it from the Remote menu.",
            )
            return
        urls = self._remote.urls()
        lines = "\n".join(urls) if urls else "—"
        QMessageBox.information(
            self,
            "Remote Control",
            "Open this address on your phone (same Wi-Fi):\n\n" + lines,
        )

    def _copy_remote_url(self) -> None:
        url = self._remote.primary_url() if self._remote.is_running else None
        if not url:
            return
        clipboard = QApplication.clipboard()
        if clipboard is not None:
            clipboard.setText(url)

    def _setup_settings_menu(self) -> None:
        # A bare menu-bar action is not shown on macOS. "Settings" in the
        # title is also pulled into the app menu unless the role is NoRole.
        menu = self.menuBar().addMenu("Settings")
        menu.menuAction().setMenuRole(QAction.MenuRole.NoRole)
        act = QAction("Presets…", self)
        act.setMenuRole(QAction.MenuRole.NoRole)
        act.triggered.connect(self._show_settings_dialog)
        menu.addAction(act)

    def _show_settings_dialog(self) -> None:
        dialog = SettingsDialog(self._fade_presets_ms, self._q_presets, self)
        if dialog.exec() != dialog.DialogCode.Accepted:
            return
        self._fade_presets_ms = dialog.fade_presets()
        self._q_presets = dialog.q_presets()
        self._setup_fade_preset_shortcuts()
        self._sync_air_fade_presets()
        self.save_config()

    def _setup_about_menu(self) -> None:
        menu = self.menuBar().addMenu("About")
        act_about = QAction(f"About {APP_NAME}…", self)
        act_about.triggered.connect(self._show_about_dialog)
        menu.addAction(act_about)

    def _sync_view_menu_actions(self) -> None:
        actions = (
            getattr(self, "_view_file_browser_act", None),
            getattr(self, "_view_control_panel_act", None),
            getattr(self, "_view_file_properties_act", None),
            getattr(self, "_view_timeline_act", None),
            getattr(self, "_view_playlists_act", None),
            getattr(self, "_view_video_mixer_act", None),
            getattr(self, "_view_eq_act", None),
            getattr(self, "_view_mixer_act", None),
            getattr(self, "_view_master_eq_act", None),
            getattr(self, "_view_script_act", None),
        )
        if not all(actions):
            return

        def set_checked(action: QAction, checked: bool) -> None:
            action.blockSignals(True)
            action.setChecked(checked)
            action.blockSignals(False)

        set_checked(self._view_file_browser_act, not self._browser_collapsed)
        if hasattr(self, "control_panel_section"):
            set_checked(
                self._view_control_panel_act,
                not self.control_panel_section.isHidden(),
            )
        set_checked(self._view_file_properties_act, not self._properties_collapsed)
        if hasattr(self, "timeline_section"):
            set_checked(
                self._view_timeline_act,
                not self.timeline_section.isHidden(),
            )
        if hasattr(self, "playlist_section"):
            set_checked(
                self._view_playlists_act,
                not self.playlist_section.isHidden(),
            )
        mixer_visible = True
        if hasattr(self, "video_mixer"):
            mixer_visible = not self.video_mixer.model.panel_collapsed
        set_checked(self._view_video_mixer_act, mixer_visible)
        eq = getattr(self, "eq_window", None)
        mixer = getattr(self, "audio_mixer_panel", None)
        set_checked(self._view_eq_act, bool(eq is not None and eq.isVisible()))
        set_checked(self._view_mixer_act, bool(mixer is not None and mixer.isVisible()))
        set_checked(
            self._view_master_eq_act,
            self._master_eq_window.isVisible() if self._master_eq_window else False,
        )
        set_checked(
            self._view_script_act,
            self._script_window.isVisible() if self._script_window else False,
        )

    def _on_view_file_browser_toggled(self, checked: bool) -> None:
        if checked:
            self.expand_file_browser()
        else:
            self.collapse_file_browser()

    def _on_view_control_panel_toggled(self, checked: bool) -> None:
        if hasattr(self, "control_panel_section"):
            self.control_panel_section.setVisible(checked)
            self.save_config()

    def _on_view_file_properties_toggled(self, checked: bool) -> None:
        if checked:
            self.expand_file_properties()
        else:
            self.collapse_file_properties()

    def _on_view_timeline_toggled(self, checked: bool) -> None:
        if hasattr(self, "timeline_section"):
            self.timeline_section.setVisible(checked)
            self.save_config()

    def _on_view_playlists_toggled(self, checked: bool) -> None:
        if hasattr(self, "playlist_section"):
            self.playlist_section.setVisible(checked)
            self.save_config()

    def _on_view_video_mixer_toggled(self, checked: bool) -> None:
        if not hasattr(self, "video_mixer"):
            return
        if checked:
            self.video_mixer.expand_panel()
        else:
            self.video_mixer.collapse_panel()

    def _on_view_eq_toggled(self, checked: bool) -> None:
        self._set_eq_window_visible(checked)

    def _on_view_mixer_toggled(self, checked: bool) -> None:
        self._set_mixer_window_visible(checked)

    def _on_view_master_eq_toggled(self, checked: bool) -> None:
        self.toggle_master_eq_window()

    def _on_view_script_toggled(self, checked: bool) -> None:
        self._set_script_window_visible(checked)

    def _show_about_dialog(self) -> None:
        show_about_dialog(self)

    @contextmanager
    def playlist_edit(self):
        """Record one playlist edit so Ctrl+Z can restore the previous state."""
        history = getattr(self, "_edit_history", None)
        if history is None or history.locked:
            yield
            return
        history.begin(self._capture_edit_snapshot)
        try:
            yield
        finally:
            history.end(self._capture_edit_snapshot)

    def _begin_playlist_edit(self) -> None:
        history = getattr(self, "_edit_history", None)
        if history is not None:
            history.begin(self._capture_edit_snapshot)

    def _end_playlist_edit(self) -> None:
        history = getattr(self, "_edit_history", None)
        if history is not None:
            history.end(self._capture_edit_snapshot)

    def _capture_edit_snapshot(self) -> dict:
        if hasattr(self, "_save_current_timeline_state"):
            self._save_current_timeline_state()
        columns = []
        for column in getattr(self, "playlist_columns", []) or []:
            state = column.collect_column_state()
            columns.append(
                {
                    "active_tab": int(state.active_tab),
                    "tabs": [
                        {
                            "title": tab.title,
                            "font_size": int(tab.font_size or 13),
                            "tracks": copy.deepcopy(tab.tracks),
                        }
                        for tab in state.tabs
                    ],
                }
            )
        selected: list[str] = []
        current_id = None
        focused = self._focused_playlist() if hasattr(self, "playlists") else None
        if focused is not None and focused.currentItem() is not None:
            current_id = get_item_track_id(focused.currentItem())
        for playlist in getattr(self, "playlists", []) or []:
            for item in playlist.selected_track_items():
                track_id = get_item_track_id(item)
                if track_id:
                    selected.append(track_id)
        aux_ids = {}
        for channel_id, meta in getattr(self, "_aux_channel_meta", {}).items():
            track_id = get_item_track_id(meta.get("item"))
            if track_id:
                aux_ids[str(channel_id)] = track_id
        return {
            "columns": columns,
            "track_timelines": {
                key: self._timeline_state_to_dict(value)
                for key, value in self._track_timeline_state.items()
            },
            "track_eq": copy.deepcopy(self._track_eq_state),
            "track_fx": copy.deepcopy(self._track_fx_state),
            "track_lufs": {
                key: float(value) for key, value in self._track_lufs.items()
            },
            "track_stems": {
                key: state.to_dict() for key, state in self._track_stem_state.items()
            },
            "note_labels": list(self._track_note_labels),
            "selected_ids": selected,
            "current_id": current_id,
            "playing_id": get_item_track_id(self.current_playing_item),
            "preview_id": get_item_track_id(getattr(self, "_preview_item", None)),
            "aux_ids": aux_ids,
        }

    def _find_track_item(self, track_id: str | None):
        if not track_id:
            return None, None
        for playlist in getattr(self, "playlists", []) or []:
            for row in range(playlist.count()):
                item = playlist.item(row)
                if get_item_track_id(item) == track_id:
                    return playlist, item
        return None, None

    def _restore_edit_snapshot(self, snap: dict) -> None:
        history = self._edit_history
        history.locked = True
        try:
            from PyQt6.QtMultimedia import QMediaPlayer as _QMP

            playing_state = (
                self.player.playbackState() if hasattr(self, "player") else None
            )
            live_playing_id = get_item_track_id(self.current_playing_item)
            live_path = self._current_file_path
            displayed_preview_key = getattr(self, "_preview_displayed_track_key", None)
            live_aux = {
                str(channel_id): get_item_track_id(meta.get("item"))
                for channel_id, meta in getattr(self, "_aux_channel_meta", {}).items()
            }

            self._track_timeline_state = {
                key: self._timeline_state_from_dict(data)
                for key, data in (snap.get("track_timelines") or {}).items()
                if isinstance(data, dict)
            }
            self._track_eq_state = copy.deepcopy(snap.get("track_eq") or {})
            self._track_fx_state = {
                str(key): dict(value)
                for key, value in (snap.get("track_fx") or {}).items()
                if isinstance(value, dict)
            }
            self._track_lufs = {
                key: float(value)
                for key, value in (snap.get("track_lufs") or {}).items()
                if isinstance(value, (int, float))
            }
            self._track_stem_state = {}
            for key, data in (snap.get("track_stems") or {}).items():
                stem = TrackStemState.from_dict(data if isinstance(data, dict) else None)
                if stem is not None:
                    self._track_stem_state[key] = stem
            self._track_note_labels = merge_note_catalog(snap.get("note_labels"))

            columns = getattr(self, "playlist_columns", []) or []
            plain_columns = snap.get("columns") or []
            for index, column in enumerate(columns):
                plain = plain_columns[index] if index < len(plain_columns) else {}
                tabs = [
                    ProjectPlaylistState(
                        title=str(tab.get("title") or ""),
                        font_size=int(tab.get("font_size") or 13),
                        tracks=copy.deepcopy(tab.get("tracks") or []),
                    )
                    for tab in (plain.get("tabs") or [])
                    if isinstance(tab, dict)
                ]
                column.load_column_state(
                    ProjectColumnState(
                        tabs=tabs or [ProjectPlaylistState()],
                        active_tab=int(plain.get("active_tab") or 0),
                    )
                )

            self._rebuild_playlist_registry()
            self._adopt_all_playlist_settings()
            self._mark_playlist_stems_badges()
            self._apply_restored_selection(snap)
            self._rebind_after_playlist_restore(
                live_playing_id,
                live_path,
                playing_state == _QMP.PlaybackState.PlayingState,
                displayed_preview_key,
                live_aux,
                snap,
            )
            for playlist in self.playlists:
                self.refresh_playlist_footer(playlist)
            if not self.project.is_untitled():
                self.save_project()
            self.save_config()
            self._reload_open_track_eq_fx()
        finally:
            history.locked = False

    def _apply_restored_selection(self, snap: dict) -> None:
        selected = set(snap.get("selected_ids") or [])
        current_id = snap.get("current_id")
        for playlist in self.playlists:
            playlist.blockSignals(True)
            playlist.clearSelection()
            current = None
            for row in range(playlist.count()):
                item = playlist.item(row)
                track_id = get_item_track_id(item)
                if track_id in selected:
                    item.setSelected(True)
                if current_id and track_id == current_id:
                    current = item
            if current is not None:
                playlist.setCurrentItem(current)
                self.last_selected_playlist = playlist.playlist_num
            playlist.blockSignals(False)
            playlist.viewport().update()

    def _rebind_after_playlist_restore(
        self,
        live_playing_id,
        live_path,
        was_playing: bool,
        displayed_preview_key,
        live_aux: dict,
        snap: dict,
    ) -> None:
        self.current_playing_item = None
        if was_playing and live_playing_id and live_path:
            playlist, item = self._find_track_item(live_playing_id)
            path = get_item_file_path(item)
            if (
                item is not None
                and playlist is not None
                and path
                and os.path.abspath(path) == os.path.abspath(live_path)
            ):
                self.current_playing_item = item
                self.current_playing_playlist = playlist.playlist_num

        for channel_id, track_id in live_aux.items():
            meta = self._aux_channel_meta.get(channel_id)
            if meta is None:
                continue
            _playlist, item = self._find_track_item(track_id)
            if item is not None:
                meta["item"] = item
            else:
                self._clear_aux_channel_overlay(channel_id)

        preview_id = snap.get("preview_id")
        playlist, item = self._find_track_item(preview_id)
        if item is None:
            if getattr(self, "_preview_item", None) is not None or getattr(
                self, "_preview_file_path", None
            ):
                self._clear_preview_deck()
            return
        self._preview_item = item
        self._preview_playlist_num = playlist.playlist_num
        if get_item_track_id(item) != displayed_preview_key:
            self.load_preview_track(playlist.playlist_num, item)

    def _text_history_shortcut(self, method: str) -> bool:
        if not (self._text_input_focused() or self._is_editing_playlist()):
            return False
        focused = QApplication.focusWidget()
        action = getattr(focused, method, None)
        if callable(action):
            action()
        return True

    def undo_playlist_edit(self) -> None:
        if self._text_history_shortcut("undo"):
            return
        history = self._edit_history
        if history.depth or history.locked:
            return
        previous = history.pop_undo(self._capture_edit_snapshot())
        if previous is None:
            self.statusBar().showMessage("Nothing to undo", 2000)
            return
        self._restore_edit_snapshot(previous)
        self._project_dirty = True
        self.statusBar().showMessage("Undone", 2000)

    def redo_playlist_edit(self) -> None:
        if self._text_history_shortcut("redo"):
            return
        history = self._edit_history
        if history.depth or history.locked:
            return
        nxt = history.pop_redo(self._capture_edit_snapshot())
        if nxt is None:
            self.statusBar().showMessage("Nothing to redo", 2000)
            return
        self._restore_edit_snapshot(nxt)
        self._project_dirty = True
        self.statusBar().showMessage("Redone", 2000)

    def _drop_track_instance_settings(self, item) -> None:
        track_id = get_item_track_id(item)
        if not track_id:
            return
        self._track_timeline_state.pop(track_id, None)
        self._track_eq_state.pop(track_id, None)
        self._track_fx_state.pop(track_id, None)
        self._track_stem_state.pop(track_id, None)

    def remove_audio_from_tracks(self, playlist: PlaylistWidget, targets) -> None:
        actionable = [
            item
            for item in targets
            if item is not None and not is_item_placeholder(item)
        ]
        if not actionable:
            return
        with self.playlist_edit():
            preview_cleared = False
            for item in actionable:
                if item is self.current_playing_item:
                    self._clear_air_deck()
                self._stop_aux_playback_for_item(item)
                if item is getattr(self, "_preview_item", None):
                    preview_cleared = True
                playlist.clear_item_audio(item)
                self._drop_track_instance_settings(item)
            if preview_cleared:
                current = playlist.currentItem()
                if current is not None:
                    self.load_preview_track(playlist.playlist_num, current)
                else:
                    self._clear_preview_deck()
            playlist.viewport().update()
            self.refresh_playlist_footer(playlist)
            self.save_project()

    def assign_audio_to_track(self, playlist: PlaylistWidget, item) -> None:
        if item is None:
            return
        file_path, _selected = QFileDialog.getOpenFileName(
            self,
            "Assign Audio",
            self._playlist_dialog_dir(),
            "Audio Files (*.mp3 *.wav *.m4a *.flac *.aac)",
        )
        if not file_path:
            return
        self._remember_playlist_dialog_path(file_path)
        with self.playlist_edit():
            if not playlist.assign_file_to_item(item, file_path):
                return
            self.load_preview_track(playlist.playlist_num, item)
            self.refresh_playlist_footer(playlist)
            self.save_project()

    def _absorb_playlist_notes_into_catalog(self) -> None:
        found = list(self._track_note_labels)
        for playlist in getattr(self, "playlists", []) or []:
            for row in range(playlist.count()):
                found.extend(get_item_notes(playlist.item(row)))
        self._track_note_labels = merge_note_catalog(found)

    def _note_catalog(self) -> list[str]:
        self._absorb_playlist_notes_into_catalog()
        return list(self._track_note_labels)

    def _set_track_notes(self, playlist: PlaylistWidget, targets, notes) -> None:
        with self.playlist_edit():
            for target in targets:
                set_item_notes(target, notes)
            playlist.viewport().update()
            self.save_project()

    def _add_note_to_targets(self, playlist: PlaylistWidget, targets, label: str) -> None:
        canonical = normalize_note_label(label)
        if canonical is None:
            return
        for existing in self._track_note_labels:
            if existing.casefold() == canonical.casefold():
                canonical = existing
                break
        else:
            self._track_note_labels = merge_note_catalog([*self._track_note_labels, canonical])
            self.save_config()
        with self.playlist_edit():
            for target in targets:
                current = get_item_notes(target)
                if notes_contain(current, canonical):
                    continue
                set_item_notes(target, [*current, canonical])
            playlist.viewport().update()
            self.save_project()

    def _toggle_track_note(self, playlist: PlaylistWidget, targets, label: str) -> None:
        if all(notes_contain(get_item_notes(target), label) for target in targets):
            with self.playlist_edit():
                for target in targets:
                    set_item_notes(
                        target,
                        [
                            note
                            for note in get_item_notes(target)
                            if note.casefold() != label.casefold()
                        ],
                    )
                playlist.viewport().update()
                self.save_project()
            return
        self._add_note_to_targets(playlist, targets, label)

    def _prompt_add_track_note(self, playlist: PlaylistWidget, targets) -> None:
        text, ok = QInputDialog.getText(self, "Add note", "Note:")
        if not ok:
            return
        label = normalize_note_label(text)
        if label is None:
            return
        self._add_note_to_targets(playlist, targets, label)

    def _remove_track_note_label(self, label: str) -> None:
        key = label.casefold()
        if key in {builtin.casefold() for builtin in BUILTIN_TRACK_NOTES}:
            return
        with self.playlist_edit():
            self._track_note_labels = [
                note for note in self._track_note_labels if note.casefold() != key
            ]
            self._strip_note_label(key)
            self._track_note_labels = merge_note_catalog(self._track_note_labels)
            self.save_project()
            self.save_config()

    def _strip_note_label(self, key: str) -> None:
        for playlist in getattr(self, "playlists", []) or []:
            dirty = False
            for row in range(playlist.count()):
                item = playlist.item(row)
                current = get_item_notes(item)
                kept = [note for note in current if note.casefold() != key]
                if kept != current:
                    set_item_notes(item, kept)
                    dirty = True
            if dirty:
                playlist.viewport().update()

    def _on_playlist_track_context_menu(self, global_pos: QPoint) -> None:
        playlist = self.sender()
        if not isinstance(playlist, PlaylistWidget):
            return
        self._show_playlist_context_menu(playlist, global_pos)

    def _show_playlist_context_menu(self, playlist: PlaylistWidget, global_pos: QPoint) -> None:
        item = playlist.currentItem()
        targets = playlist.selected_track_items() or ([item] if item is not None else [])
        if not targets:
            return
        if item is None:
            item = targets[0]
        if item not in playlist.selectedItems():
            playlist.clearSelection()
            item.setSelected(True)
            playlist.setCurrentItem(item)
            targets = [item]
        menu = QMenu(playlist)
        add_empty_act = menu.addAction("Add empty track")
        menu.addSeparator()
        copy_act = menu.addAction("Copy")
        paste_act = menu.addAction("Paste")
        clipboard = QApplication.clipboard()
        mime = clipboard.mimeData() if clipboard is not None else None
        paste_act.setEnabled(bool(mime and mime.hasFormat(TRACKS_CLIPBOARD_MIME)))
        menu.addSeparator()
        move_act = menu.addAction("Move to project folder")
        path = get_item_file_path(item)
        if not path or is_item_placeholder(item):
            move_act.setEnabled(False)
            move_act.setText("No file assigned")
        elif path and self.project.is_path_in_project(path):
            move_act.setEnabled(False)
            move_act.setText("Already in project")

        reveal_act = menu.addAction("Show in Finder")
        reveal_paths = self._existing_track_paths(targets)
        reveal_act.setEnabled(bool(reveal_paths))

        remove_audio_act = menu.addAction("Remove audio")
        remove_audio_act.setEnabled(
            any(not is_item_placeholder(target) for target in targets)
        )
        remove_audio_act.setStatusTip("Turn the track into an empty slot")
        assign_audio_act = menu.addAction("Assign audio…")
        assign_audio_act.setEnabled(item is not None)

        note_menu = menu.addMenu("Note")
        note_sets = [get_item_notes(target) for target in targets]
        clear_notes_act = note_menu.addAction("None")
        clear_notes_act.setCheckable(True)
        clear_notes_act.setChecked(all(not notes for notes in note_sets))
        catalog = self._note_catalog()
        builtin_keys = {label.casefold() for label in BUILTIN_TRACK_NOTES}
        note_actions: list[tuple[object, str]] = []
        for label in catalog:
            act = note_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(all(notes_contain(notes, label) for notes in note_sets))
            note_actions.append((act, label))
        note_menu.addSeparator()
        add_note_act = note_menu.addAction("Add note…")
        remove_note_menu = note_menu.addMenu("Delete note")
        remove_note_actions: list[tuple[object, str]] = []
        for label in catalog:
            if label.casefold() in builtin_keys:
                continue
            act = remove_note_menu.addAction(label)
            remove_note_actions.append((act, label))
        remove_note_menu.setEnabled(bool(remove_note_actions))

        color_menu = menu.addMenu("Mark color")
        current_colors = {get_item_color(target) for target in targets}
        current_color = next(iter(current_colors)) if len(current_colors) == 1 else object()
        clear_act = color_menu.addAction("None")
        clear_act.setCheckable(True)
        clear_act.setChecked(current_color is None)
        color_actions: list[tuple[object, str | None]] = [(clear_act, None)]
        for label, hex_color in TRACK_COLOR_PRESETS:
            act = color_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(current_color == hex_color)
            color_actions.append((act, hex_color))

        scene_actions: list[tuple[object, str | None]] = []
        mixer = getattr(self, "video_mixer", None)
        if mixer is not None and mixer.model.scenes:
            scene_menu = menu.addMenu("Video scene")
            current_scenes = {get_item_mixer_scene_id(target) for target in targets}
            current_scene = next(iter(current_scenes)) if len(current_scenes) == 1 else object()
            none_act = scene_menu.addAction("None")
            none_act.setCheckable(True)
            none_act.setChecked(current_scene is None)
            scene_actions.append((none_act, None))
            for scene in mixer.model.scenes:
                act = scene_menu.addAction(scene.name)
                act.setCheckable(True)
                act.setChecked(current_scene == scene.id)
                scene_actions.append((act, scene.id))

        channel_actions: list[tuple[object, str | None]] = []
        channel_menu = menu.addMenu("Audio channel")
        current_channels = {get_item_audio_channel_id(target) for target in targets}
        # None / missing means Main
        normalized = {
            (cid if cid else MAIN_CHANNEL_ID) for cid in current_channels
        }
        current_channel = next(iter(normalized)) if len(normalized) == 1 else object()
        for info in self._mixer_channels:
            cid = str(info["id"])
            label = str(info.get("name") or cid)
            if not info.get("is_main"):
                kind_label = (
                    "program"
                    if normalize_channel_kind(info) == CHANNEL_KIND_PROGRAM
                    else "sample"
                )
                label = f"{label} ({kind_label})"
            act = channel_menu.addAction(label)
            act.setCheckable(True)
            act.setChecked(current_channel == cid)
            # Store None for Main so playlist omits the field (migration default)
            store_id = None if cid == MAIN_CHANNEL_ID else cid
            channel_actions.append((act, store_id))

        reclaim = playlist._reclaim_focus
        playlist.set_reclaim_focus(False)
        self._playlist_context_menu_open = True
        try:
            chosen = menu.exec(global_pos)
        finally:
            self._playlist_context_menu_open = False
            if reclaim and self._retain_playlist_focus_num == playlist.playlist_num:
                playlist.set_reclaim_focus(True)

        if chosen is add_empty_act:
            self.add_placeholder_to_playlist_widget(playlist)
            return
        if chosen is copy_act:
            self.copy_selected_playlist_tracks(playlist)
            return
        if chosen is paste_act and paste_act.isEnabled():
            self.paste_playlist_tracks(playlist)
            return
        if chosen is move_act and move_act.isEnabled():
            self.move_selected_track_to_project(playlist)
            return
        if chosen is reveal_act and reveal_act.isEnabled():
            self._reveal_tracks_in_finder(reveal_paths)
            return
        if chosen is remove_audio_act and remove_audio_act.isEnabled():
            self.remove_audio_from_tracks(playlist, targets)
            return
        if chosen is assign_audio_act and assign_audio_act.isEnabled():
            self.assign_audio_to_track(playlist, item)
            return
        if chosen is clear_notes_act:
            self._set_track_notes(playlist, targets, [])
            return
        if chosen is add_note_act:
            self._prompt_add_track_note(playlist, targets)
            return
        for act, label in note_actions:
            if chosen is act:
                self._toggle_track_note(playlist, targets, label)
                return
        for act, label in remove_note_actions:
            if chosen is act:
                self._remove_track_note_label(label)
                return
        for act, hex_color in color_actions:
            if chosen is act:
                with self.playlist_edit():
                    for target in targets:
                        set_item_color(target, hex_color)
                    playlist.viewport().update()
                    self.save_project()
                return
        for act, scene_id in scene_actions:
            if chosen is act:
                with self.playlist_edit():
                    for target in targets:
                        set_item_mixer_scene_id(target, scene_id)
                    playlist.viewport().update()
                    self.save_project()
                return
        for act, channel_id in channel_actions:
            if chosen is act:
                with self.playlist_edit():
                    for target in targets:
                        set_item_audio_channel_id(target, channel_id)
                        self._retarget_playback_after_channel_change(target)
                    playlist.viewport().update()
                    self.save_project()
                    self.save_config()
                return

    def _existing_track_paths(self, items) -> list[str]:
        paths: list[str] = []
        seen: set[str] = set()
        for item in items:
            if is_item_placeholder(item):
                continue
            path = get_item_file_path(item)
            if not path:
                continue
            abs_path = os.path.abspath(path)
            if abs_path in seen or not os.path.exists(abs_path):
                continue
            seen.add(abs_path)
            paths.append(abs_path)
        return paths

    def _reveal_tracks_in_finder(self, paths: list[str]) -> None:
        if not paths:
            return
        if sys.platform == "darwin":
            subprocess.run(["open", "-R", *paths], check=False)
            return
        if sys.platform == "win32":
            subprocess.run(["explorer", f"/select,{paths[0]}"], check=False)
            return
        subprocess.run(["xdg-open", os.path.dirname(paths[0]) or "."], check=False)

    def _retarget_path_references(self, old_path: str, new_path: str) -> None:
        old_abs = os.path.abspath(old_path)
        new_abs = os.path.abspath(new_path)
        if old_abs == new_abs:
            return

        if old_abs in self._track_timeline_state:
            self._track_timeline_state[new_abs] = self._track_timeline_state.pop(old_abs)
        if old_abs in self._track_eq_state:
            self._track_eq_state[new_abs] = self._track_eq_state.pop(old_abs)
        if old_abs in self._track_fx_state:
            self._track_fx_state[new_abs] = self._track_fx_state.pop(old_abs)
        if old_abs in self._track_lufs:
            self._track_lufs[new_abs] = self._track_lufs.pop(old_abs)
        if old_abs in self._track_stem_state:
            self._track_stem_state[new_abs] = self._track_stem_state.pop(old_abs)
        if self._eq_bound_path == old_abs:
            self._eq_bound_path = new_abs

        if self._current_file_path and os.path.abspath(self._current_file_path) == old_abs:
            self._current_file_path = new_abs
        if self._displayed_track_path and os.path.abspath(self._displayed_track_path) == old_abs:
            self._displayed_track_path = new_abs
        if self._preview_file_path and os.path.abspath(self._preview_file_path) == old_abs:
            self._preview_file_path = new_abs
        if self._preview_displayed_track_path and os.path.abspath(
            self._preview_displayed_track_path
        ) == old_abs:
            self._preview_displayed_track_path = new_abs

    def _clone_path_metadata(self, old_path: str, new_path: str) -> None:
        """Copy timeline/EQ for a duplicated file without touching the live deck."""
        old_abs = os.path.abspath(old_path)
        new_abs = os.path.abspath(new_path)
        if old_abs == new_abs:
            return
        if old_abs in self._track_timeline_state and new_abs not in self._track_timeline_state:
            self._track_timeline_state[new_abs] = self._track_timeline_state[old_abs]
        if old_abs in self._track_eq_state and new_abs not in self._track_eq_state:
            self._track_eq_state[new_abs] = dict(self._track_eq_state[old_abs])
        if old_abs in self._track_fx_state and new_abs not in self._track_fx_state:
            self._track_fx_state[new_abs] = dict(self._track_fx_state[old_abs])
        if old_abs in self._track_lufs and new_abs not in self._track_lufs:
            self._track_lufs[new_abs] = float(self._track_lufs[old_abs])
        if old_abs in self._track_stem_state and new_abs not in self._track_stem_state:
            data = self._track_stem_state[old_abs].to_dict()
            cloned = TrackStemState.from_dict(data)
            if cloned is not None:
                self._track_stem_state[new_abs] = cloned

    def move_selected_track_to_project(self, playlist: PlaylistWidget) -> None:
        item = playlist.currentItem()
        if item is None:
            QMessageBox.information(self, "Project", "Select a track first.")
            return
        src = get_item_file_path(item)
        if not src or is_item_placeholder(item):
            QMessageBox.warning(self, "Project", "Empty track has no file yet.")
            return
        if self.project.is_path_in_project(src):
            QMessageBox.information(self, "Project", "Track is already inside the project.")
            return
        if not os.path.isfile(src):
            QMessageBox.warning(self, "Project", "Source file is missing.")
            return

        new_path = self.project.import_track(src, move=True)
        if not new_path:
            QMessageBox.warning(self, "Project", "Could not move the file into the project.")
            return

        playlist.update_item_path(item, new_path)
        self._retarget_path_references(src, new_path)
        if hasattr(self, "file_browser"):
            self.file_browser.refresh_project_tab()
        self.save_project()
        self.refresh_playlist_footer(playlist)

    def copy_playlist_tracks_to_project(self, playlist: PlaylistWidget) -> None:
        if playlist.count() == 0:
            QMessageBox.information(self, "Project", "Playlist is empty.")
            return

        pending: list[tuple[object, str]] = []
        already = 0
        missing = 0
        for row in range(playlist.count()):
            item = playlist.item(row)
            src = get_item_file_path(item)
            if not src:
                missing += 1
                continue
            if self.project.is_path_in_project(src):
                already += 1
                continue
            if not os.path.isfile(src):
                missing += 1
                continue
            pending.append((item, src))

        if not pending:
            QMessageBox.information(
                self,
                "Project",
                "Nothing to copy — tracks are already in the project, or files are missing.",
            )
            return

        title = self.get_playlist_title(playlist.playlist_num)
        answer = QMessageBox.question(
            self,
            "Copy to Project",
            f"Copy {len(pending)} track(s) from {title} into the project folder?\n"
            "Original files will be kept.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        copied_by_src: dict[str, str] = {}
        copied = 0
        failed = 0
        for item, src in pending:
            src_abs = os.path.abspath(src)
            new_path = copied_by_src.get(src_abs)
            if new_path is None:
                new_path = self.project.import_track(src, move=False)
                if not new_path:
                    failed += 1
                    continue
                copied_by_src[src_abs] = new_path
                self._clone_path_metadata(src, new_path)
            playlist.update_item_path(item, new_path)
            copied += 1

        if hasattr(self, "file_browser"):
            self.file_browser.refresh_project_tab()
        if copied:
            self.save_project()
        self.refresh_playlist_footer(playlist)

        details = [f"Copied {copied} track(s) into the project."]
        if already:
            details.append(f"{already} already in the project.")
        if missing:
            details.append(f"{missing} missing on disk.")
        if failed:
            details.append(f"{failed} failed to copy.")
        if failed:
            QMessageBox.warning(self, "Project", "\n".join(details))
        else:
            QMessageBox.information(self, "Project", "\n".join(details))

    def _build_project_state(self) -> ProjectState:
        self._save_current_timeline_state()
        columns = []
        for column in getattr(self, "playlist_columns", []) or []:
            columns.append(column.collect_column_state())
            time.sleep(0)
        while len(columns) < MAX_PLAYLISTS:
            columns.append(ProjectColumnState(tabs=[ProjectPlaylistState()], active_tab=0))

        return ProjectState(
            name=self.project.name,
            columns=columns[:MAX_PLAYLISTS],
            playlist_columns=self.columns_spin.value() if hasattr(self, "columns_spin") else 1,
            track_timelines={
                path: self._timeline_state_to_dict(state)
                for path, state in self._track_timeline_state.items()
            },
            track_eq=dict(self._track_eq_state),
            track_fx=dict(self._track_fx_state),
            track_lufs=dict(self._track_lufs),
            track_stems={
                path: state.to_dict()
                for path, state in self._track_stem_state.items()
            },
            video_mixer=self._export_video_mixer_state(),
            note_labels=self._note_catalog(),
            script=copy.deepcopy(self._script_sheet)
            if isinstance(self._script_sheet, dict)
            else None,
        )

    def _import_mixer_media_for_save(self) -> bool:
        mixer = getattr(self, "video_mixer", None)
        if mixer is None:
            return False
        return bool(mixer.import_media_into_project())

    def _on_project_save_failed(self, message: str) -> None:
        print(f"Error saving project: {message}")
        if hasattr(self, "statusBar"):
            self.statusBar().showMessage(f"Project save failed: {message}", 5000)

    def save_project(self, *, wait: bool = False) -> None:
        if getattr(self, "_saving_project", False):
            return
        if self.project.is_untitled():
            self.save_project_as(wait=wait)
            return
        self._saving_project = True
        try:
            media_changed = self._import_mixer_media_for_save()
            state = self._build_project_state()
            self.project.save_raw(state, wait=wait)
            if media_changed and hasattr(self, "file_browser"):
                self.file_browser.refresh_project_tab()
            self._update_window_title()
            self._project_dirty = False
        except Exception as exc:
            print(f"Error saving project: {exc}")
            QMessageBox.warning(self, "Project", f"Could not save project:\n{exc}")
        finally:
            self._saving_project = False

    def save_video_mixer_only(self) -> None:
        """Persist mixer state without playlist walk (keeps air smooth)."""
        if getattr(self, "_saving_project", False):
            return
        if not hasattr(self, "video_mixer") or self.video_mixer is None:
            return
        self._saving_project = True
        try:
            mixer = self.video_mixer.export_state()
            self._project_video_mixer = mixer
            self.project.save_mixer_patch(mixer)
        except Exception as exc:
            print(f"Error saving video mixer: {exc}")
        finally:
            self._saving_project = False

    def save_project_as(self, *, wait: bool = False) -> None:
        start = str(
            Path.home()
            if self.project.is_untitled()
            else self.project.root.parent
        )
        chosen = pick_existing_directory(
            self, "Save Project As — choose folder", start
        )
        if not chosen:
            return
        target = Path(chosen)
        try:
            non_empty = any(target.iterdir())
        except OSError:
            non_empty = False
        if non_empty and not (target / "project.json").exists():
            reply = QMessageBox.question(
                self,
                "Save Project As",
                f"Folder “{target.name}” is not empty. Save the project here anyway?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            )
            if reply != QMessageBox.StandardButton.Yes:
                return
        if wait:
            self._run_save_as(target, wait=True)
            return
        # Let the audio thread refill the sink after the native dialog closes.
        QTimer.singleShot(0, lambda t=target: self._run_save_as(t, wait=False))

    def _run_save_as(self, target: Path, *, wait: bool) -> None:
        was_untitled = self.project.is_untitled()
        if was_untitled:
            if getattr(self, "_save_as_busy", False):
                return
            if wait:
                error_holder: list[str] = []

                def _copy_now() -> None:
                    error_holder.append(self._copy_project_trees_to(target))

                copier = threading.Thread(
                    target=_copy_now, daemon=True, name="project-save-as"
                )
                copier.start()
                copier.join()
                error = error_holder[0] if error_holder else "Save As copy failed"
                if error:
                    QMessageBox.warning(
                        self, "Project", f"Could not save project:\n{error}"
                    )
                    return
                self._complete_save_as(target, wait=True, adopt=True)
                return
            self._save_as_busy = True
            src = Path(self.project.root)
            threading.Thread(
                target=self._save_as_copy_worker,
                args=(src, target),
                daemon=True,
                name="project-save-as",
            ).start()
            if hasattr(self, "statusBar"):
                self.statusBar().showMessage("Saving project…")
            return
        try:
            self.project.open(target)
            self._complete_save_as(target, wait=wait, adopt=False)
        except Exception as exc:
            print(f"Error saving project as: {exc}")
            QMessageBox.warning(self, "Project", f"Could not save project:\n{exc}")

    def _copy_project_trees_to(self, target: Path) -> str:
        try:
            self.project.flush_save()
            copy_project_trees(self.project.root, target)
            return ""
        except Exception as exc:
            return str(exc)

    def _save_as_copy_worker(self, src: Path, target: Path) -> None:
        error = ""
        try:
            self.project.flush_save()
            copy_project_trees(src, target)
        except Exception as exc:
            error = str(exc)
        self._save_as_copied.emit(str(target), error)

    def _on_save_as_copied(self, target: str, error: str) -> None:
        self._save_as_busy = False
        if error:
            QMessageBox.warning(self, "Project", f"Could not save project:\n{error}")
            return
        QTimer.singleShot(
            0, lambda t=target: self._complete_save_as(Path(t), wait=False, adopt=True)
        )

    def _complete_save_as(self, target: Path, *, wait: bool, adopt: bool) -> None:
        try:
            if adopt:
                self.project.adopt_root(target, name=target.name)
            if hasattr(self, "video_mixer") and self.video_mixer is not None:
                self.video_mixer.bind_project_root(self.project.root)
            self._saving_project = True
            try:
                state = self._build_project_state()
                state.name = self.project.name
                paths: list[str] = []
                for playlist in self.playlists:
                    paths.extend(playlist.all_file_paths())
                self.project.save_raw(state, analysis_paths=paths, wait=wait)
            finally:
                self._saving_project = False
            self._update_window_title()
            if wait:
                self._apply_save_as_ui()
            else:
                QTimer.singleShot(0, self._apply_save_as_ui)
        except Exception as exc:
            print(f"Error saving project as: {exc}")
            QMessageBox.warning(self, "Project", f"Could not save project:\n{exc}")

    def _apply_save_as_ui(self) -> None:
        if hasattr(self, "file_browser"):
            self.file_browser.set_project_root(
                str(self.project.root), self.project.name, reload=False
            )
        if hasattr(self, "statusBar"):
            self.statusBar().showMessage("Project saved", 3000)
        self._remember_project_path()

    def _remember_project_path(self) -> None:
        """Write only project_path so Save As does not dump the full config on GUI."""
        config_path = str(self.config_path)
        project_path = str(self.project.root)

        def _write() -> None:
            try:
                path = Path(config_path)
                data: dict = {}
                if path.is_file():
                    with open(path, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        data = loaded
                    time.sleep(0)
                data["project_path"] = project_path
                tmp = path.with_name(path.name + ".tmp")
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(data, f, indent=2)
                os.replace(tmp, path)
            except Exception as exc:
                print(f"Error updating project path: {exc}")

        threading.Thread(target=_write, daemon=True, name="config-path").start()

    def new_project(self) -> None:
        reply = QMessageBox.question(
            self,
            "New Project",
            "Save the current project before creating a new one?",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
        )
        if reply == QMessageBox.StandardButton.Cancel:
            return
        if reply == QMessageBox.StandardButton.Yes:
            self.save_project(wait=True)
        else:
            self.project.cancel_pending_saves()

        self.project.create_untitled()
        self._project_video_mixer = None
        self._apply_project_state(
            ProjectState(
                name=self.project.name,
                columns=empty_project_columns(),
                video_mixer=None,
            )
        )
        if hasattr(self, "file_browser"):
            self.file_browser.set_project_root(str(self.project.root), self.project.name)
        self.save_config()
        self._update_window_title()

    def _add_recent_project(self, path: str) -> None:
        if path in self._recent_projects:
            self._recent_projects.remove(path)
        self._recent_projects.insert(0, path)
        self._recent_projects = self._recent_projects[:10]

    def _clear_recent_projects(self) -> None:
        self._recent_projects = []
        self.save_config()

    def open_project_at(self, path: str) -> None:
        target = Path(path)
        project_file = target / "project.json"
        if not project_file.is_file():
            QMessageBox.warning(self, "Open Project", "Selected folder has no project.json.")
            return
        self._add_recent_project(str(target))
        self.project.open(target)
        state = self.project.load_raw()
        if state is None:
            QMessageBox.warning(self, "Open Project", "Could not read project.json.")
            return
        self._apply_project_state(state)
        if hasattr(self, "file_browser"):
            self.file_browser.set_project_root(str(self.project.root), self.project.name)
        self.save_config()
        self._update_window_title()
        self.refresh_playlist_display()
        self._project_dirty = False

    def open_project(self) -> None:
        if self._project_dirty:
            reply = QMessageBox.question(
                self,
                "Open Project",
                "Save the current project before opening another?",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
            )
            if reply == QMessageBox.StandardButton.Cancel:
                return
            if reply == QMessageBox.StandardButton.Yes:
                self.save_project(wait=True)
            else:
                self.project.cancel_pending_saves()
        else:
            self.project.cancel_pending_saves()

        chosen = pick_existing_directory(
            self,
            "Open Project — select project folder",
            str(self.project.root.parent),
        )
        if not chosen:
            return
        self.open_project_at(chosen)

    def _apply_project_state(self, state: ProjectState) -> None:
        if getattr(self, "_edit_history", None) is not None:
            self._edit_history.clear()
        self.project.name = state.name
        self._track_timeline_state = {
            path: self._timeline_state_from_dict(data)
            for path, data in state.track_timelines.items()
            if isinstance(data, dict)
        }
        self._track_eq_state = {
            path: dict(data)
            for path, data in state.track_eq.items()
            if isinstance(data, dict)
        }
        self._track_fx_state = {
            path: dict(data)
            for path, data in getattr(state, "track_fx", {}).items()
            if isinstance(data, dict)
        }
        self._track_lufs = {
            path: float(value)
            for path, value in getattr(state, "track_lufs", {}).items()
            if isinstance(value, (int, float))
        }
        self._track_stem_state = {}
        for path, data in getattr(state, "track_stems", {}).items():
            stem = TrackStemState.from_dict(data if isinstance(data, dict) else None)
            store_key = path if is_track_instance_id(path) else os.path.abspath(path)
            if stem is not None:
                self._track_stem_state[store_key] = stem
            else:
                file_path = None if is_track_instance_id(path) else path
                cached = load_cached_stems(file_path) if file_path else None
                if cached is not None:
                    self._track_stem_state[store_key] = TrackStemState.from_paths(cached)
        self._eq_bound_path = None
        self._eq_bound_item = None
        self._bind_eq_to_path(self._current_file_path)
        self._bind_stems_to_path(self._current_file_path)

        self._playlist_titles.clear()
        self._playlist_id_counter = 0
        columns = getattr(self, "playlist_columns", None) or []
        column_states = list(state.columns) if state.columns else empty_project_columns()
        while len(column_states) < MAX_PLAYLISTS:
            column_states.append(ProjectColumnState(tabs=[ProjectPlaylistState()], active_tab=0))

        for i, column in enumerate(columns[:MAX_PLAYLISTS]):
            column.load_column_state(column_states[i])

        self._rebuild_playlist_registry()
        # The note menu is app-wide. A new or opened project adds its labels
        # without dropping ones created elsewhere.
        self._track_note_labels = merge_note_catalog(
            [
                *self._track_note_labels,
                *(getattr(state, "note_labels", None) or []),
            ]
        )
        self._absorb_playlist_notes_into_catalog()
        self._adopt_all_playlist_settings()
        self._mark_playlist_stems_badges()

        if hasattr(self, "columns_spin"):
            self.columns_spin.setValue(state.playlist_columns)
            if hasattr(self, "columns_stepper"):
                self.columns_stepper.set_value(state.playlist_columns)

        self._project_video_mixer = state.video_mixer
        if hasattr(self, "video_mixer") and self.video_mixer is not None:
            self.video_mixer.apply_project_state(state.video_mixer)

        self._script_sheet = copy.deepcopy(state.script) if isinstance(state.script, dict) else None
        for view in self._script_views():
            view.set_state(self._script_sheet)
        self._reload_open_track_eq_fx()

    def _mark_playlist_stems_badges(self) -> None:
        """Ensure playlist items show the stems badge when stem files exist."""
        for playlist in getattr(self, "playlists", []) or []:
            dirty = False
            for row in range(playlist.count()):
                item = playlist.item(row)
                path = get_item_file_path(item)
                if not path:
                    continue
                track_id = get_item_track_id(item)
                key = os.path.abspath(path)
                has = (
                    (track_id and track_id in self._track_stem_state)
                    or key in self._track_stem_state
                    or load_cached_stems(key) is not None
                )
                if has and not item_has_stems(item):
                    set_item_has_stems(item, True)
                    dirty = True
                elif has and track_id and track_id not in self._track_stem_state:
                    cloned = self._clone_stem_template_for_path(
                        key, exclude_key=track_id
                    )
                    if cloned is not None:
                        self._track_stem_state[track_id] = cloned
            if dirty:
                playlist.viewport().update()

    def load_project(self) -> None:
        state = self.project.load_raw()
        if state is None:
            if hasattr(self, "file_browser"):
                self.file_browser.set_project_root(str(self.project.root), self.project.name)
            self._migrate_legacy_video_mixer_if_needed()
            return

        migrated_mixer = False
        if state.video_mixer is None:
            legacy = self._legacy_video_mixer_dict()
            if legacy is not None:
                state.video_mixer = legacy
                migrated_mixer = True

        self._apply_project_state(state)
        if hasattr(self, "file_browser"):
            self.file_browser.set_project_root(str(self.project.root), self.project.name)
        if migrated_mixer:
            self.save_project()

    def _export_video_mixer_state(self) -> dict | None:
        if hasattr(self, "video_mixer") and self.video_mixer is not None:
            self._project_video_mixer = self.video_mixer.export_state()
        return self._project_video_mixer

    def _legacy_video_mixer_dict(self) -> dict | None:
        path = get_config_path("video_mixer.json")
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def _migrate_legacy_video_mixer_if_needed(self) -> None:
        if not hasattr(self, "video_mixer") or self.video_mixer is None:
            return
        legacy = self._legacy_video_mixer_dict()
        self.video_mixer.apply_project_state(legacy)
        if legacy is not None:
            self.save_project()

    def load_playlists(self):
        """Legacy no-op — playlists live in the project."""
        return

    def save_all_playlists(self):
        """Legacy no-op — use save_project()."""
        return

    def load_config(self):
        if not self.config_path.exists():
            return

        self._restoring_config = True
        try:
            with open(self.config_path, 'r', encoding='utf-8') as f:
                config = json.load(f)

            # Restore recent projects
            recent = config.get("recent_projects")
            if isinstance(recent, list):
                self._recent_projects = [p for p in recent if isinstance(p, str) and os.path.isdir(p)]
            else:
                self._recent_projects = []

            # Timelines from project take precedence; config is a fallback for legacy
            if not self._track_timeline_state:
                track_timelines = config.get("track_timelines")
                if isinstance(track_timelines, dict):
                    self._track_timeline_state = {
                        path: self._timeline_state_from_dict(data)
                        for path, data in track_timelines.items()
                        if isinstance(data, dict)
                    }

            if "playback_mode" in config:
                mode = config["playback_mode"]
                self.playback_mode = mode
                if hasattr(self, "playback_mode_group"):
                    self.playback_mode_group.set_value(mode)

            if "playlist_columns" in config and not self.project.project_file.is_file():
                self.columns_spin.setValue(config["playlist_columns"])
                if hasattr(self, "columns_stepper"):
                    self.columns_stepper.set_value(config["playlist_columns"])

            if "space_advances_selection" in config:
                self.space_advances_checkbox.setChecked(config["space_advances_selection"])

            if "script_follow_selection" in config:
                self._script_follow_selection = bool(config["script_follow_selection"])
                for view in self._script_views():
                    view.set_follow_selection(self._script_follow_selection)
            if "script_space_step" in config:
                self._script_space_step = bool(config["script_space_step"])
                for view in self._script_views():
                    view.set_space_step(self._script_space_step)

            if config.get("time_display_mode") == "remaining":
                self._time_display_mode = "remaining"
                if hasattr(self, "time_mode_group"):
                    self.time_mode_group.set_value("remaining")
            else:
                self._time_display_mode = "elapsed"
                if hasattr(self, "time_mode_group"):
                    self.time_mode_group.set_value("elapsed")

            if isinstance(config.get("fade_presets_ms"), list):
                self._fade_presets_ms = normalize_fade_presets(config["fade_presets_ms"])
            if isinstance(config.get("high_cut_q_presets"), list):
                self._q_presets = normalize_q_presets(config["high_cut_q_presets"])

            if "fade_duration_ms" in config:
                self.fade_duration_spin.setValue(config["fade_duration_ms"])
                self._sync_air_fade_presets()

            if "high_cut_q" in config and hasattr(self, "high_cut_q_stepper"):
                try:
                    self.high_cut_q_stepper.set_value(float(config["high_cut_q"]))
                except (TypeError, ValueError):
                    pass

            fade_mode = config.get("fade_mode")
            if fade_mode in ("crossfade", "sequential", "high_cut"):
                self._fade_mode = fade_mode
                self._update_fade_mode_ui()

            if "master_volume" in config:
                try:
                    self._playback_volume = max(
                        0.0, min(1.0, float(config["master_volume"]))
                    )
                except (TypeError, ValueError):
                    pass
            if hasattr(self, "audio_mixer_panel"):
                self.audio_mixer_panel.master_strip.set_master_volume(
                    self._playback_volume
                )

            raw_mixer = config.get("audio_mixer")
            if isinstance(raw_mixer, dict):
                self._load_mixer_config(raw_mixer)

            last_plugin_dir = config.get("last_plugin_dir")
            if isinstance(last_plugin_dir, str) and os.path.isdir(last_plugin_dir):
                self._last_plugin_dir = last_plugin_dir

            # Load master EQ state
            raw_master_eq = config.get("master_eq")
            if isinstance(raw_master_eq, dict) and raw_master_eq.get("bands"):
                from app.eq_state import EqState as _EqState
                self._master_eq_state = raw_master_eq
                state = _EqState.from_dict(raw_master_eq)
                self._master_eq.set_state(state)
                self._mix_bus.set_master_eq_state(state)

            raw_presets = config.get("master_eq_presets")
            if isinstance(raw_presets, dict):
                cleaned: dict[str, dict] = {}
                for raw_name, raw_state in raw_presets.items():
                    name = str(raw_name or "").strip()
                    if not name or not isinstance(raw_state, dict):
                        continue
                    cleaned[name] = dict(raw_state)
                self._master_eq_presets = cleaned
            preset_name = config.get("master_eq_preset")
            if isinstance(preset_name, str) and preset_name.strip():
                self._master_eq_preset_name = preset_name.strip()
            else:
                self._master_eq_preset_name = None
            if self._master_eq_window is not None:
                self._master_eq_window.set_presets(
                    self._master_eq_presets,
                    current=self._master_eq_preset_name,
                )

            if hasattr(self, "_remote"):
                if "remote_enabled" in config:
                    self._remote.enabled = bool(config["remote_enabled"])
                if "remote_port" in config:
                    try:
                        port = int(config["remote_port"])
                    except (TypeError, ValueError):
                        port = DEFAULT_REMOTE_PORT
                    if 1024 <= port <= 65535:
                        self._remote.port = port

            if "midi_bindings" in config and hasattr(self, "_midi"):
                self._midi.set_bindings(config.get("midi_bindings"))
                self._sync_mixer_midi_labels()
                self._refresh_all_midi_button_ui()

            if "waveform_res_enabled" in config:
                self._waveform_res_enabled = bool(config["waveform_res_enabled"])
                if hasattr(self, "btn_waveform_res"):
                    self.btn_waveform_res.setChecked(self._waveform_res_enabled)

            if isinstance(config.get("note_labels"), list):
                self._track_note_labels = merge_note_catalog(
                    [*self._track_note_labels, *config["note_labels"]]
                )

            raw_tabs = config.get("browser_tabs")
            if not isinstance(raw_tabs, list) and self.project.project_file.is_file():
                # One-time migrate tabs previously stored in project.json
                try:
                    with open(self.project.project_file, "r", encoding="utf-8") as pf:
                        proj_data = json.load(pf)
                    if isinstance(proj_data, dict):
                        raw_tabs = proj_data.get("browser_tabs")
                except (OSError, json.JSONDecodeError):
                    raw_tabs = None
            library_path = config.get("project_library_path")
            if (
                isinstance(library_path, str)
                and library_path
                and os.path.isdir(library_path)
                and hasattr(self, "file_browser")
            ):
                self.file_browser.project_manager.set_library_path(library_path, notify=False)
            if config.get("side_panel_page") == "projects" and hasattr(self, "file_browser"):
                self.file_browser.set_side_page("projects")

            if isinstance(raw_tabs, list) and hasattr(self, "file_browser"):
                tabs: list[tuple[str, str]] = []
                for entry in raw_tabs:
                    if not isinstance(entry, dict):
                        continue
                    tab_path = str(entry.get("path") or "").strip()
                    if not tab_path or not os.path.isdir(tab_path):
                        continue
                    title = str(entry.get("title") or Path(tab_path).name).strip() or "Folder"
                    tabs.append((title, tab_path))
                self.file_browser.restore_user_tabs(tabs)

            dialog_dir = config.get("last_playlist_dialog_dir")
            if isinstance(dialog_dir, str) and os.path.isdir(dialog_dir):
                self._last_playlist_dialog_dir = dialog_dir

            geometry = config.get("window_geometry")
            if isinstance(geometry, list) and len(geometry) == 4:
                x, y, width, height = geometry
                if width >= self.minimumWidth() and height >= self.minimumHeight():
                    self.setGeometry(int(x), int(y), int(width), int(height))
                    self._stable_window_size = self.size()

            splitter = config.get("audio_browser_splitter")
            if (
                isinstance(splitter, list)
                and len(splitter) == 2
                and hasattr(self, "audio_browser_splitter")
            ):
                sizes = [int(splitter[0]), int(splitter[1])]
                self._browser_saved_splitter = sizes
                self.audio_browser_splitter.setSizes(sizes)

            playlist_splitter = config.get("playlist_mixer_splitter")
            if isinstance(playlist_splitter, list) and playlist_splitter:
                try:
                    self._playlist_mixer_saved_splitter = [
                        int(value) for value in playlist_splitter
                    ]
                except (TypeError, ValueError):
                    self._playlist_mixer_saved_splitter = None
                self._restore_playlist_mixer_splitter_sizes()

            main_splitter = config.get("mixer_main_splitter")
            if isinstance(main_splitter, list) and len(main_splitter) == 2:
                try:
                    self._mixer_main_saved_splitter = [
                        int(main_splitter[0]),
                        int(main_splitter[1]),
                    ]
                except (TypeError, ValueError):
                    self._mixer_main_saved_splitter = None
            elif hasattr(self, "video_mixer") and self.video_mixer is not None:
                saved = self.video_mixer.model.splitter_main
                if isinstance(saved, list) and len(saved) == 2:
                    self._mixer_main_saved_splitter = [int(saved[0]), int(saved[1])]

            self._browser_collapsed = bool(config.get("browser_collapsed", False))
            self._apply_browser_collapsed_state(self._browser_collapsed)

            self._properties_collapsed = bool(config.get("properties_collapsed", False))
            self._apply_properties_collapsed_state(self._properties_collapsed)
            if hasattr(self, "file_properties_panel"):
                track_eq = config.get("track_eq")
                if isinstance(track_eq, dict):
                    for key, value in track_eq.items():
                        if isinstance(value, dict) and key:
                            self._track_eq_state[os.path.abspath(str(key))] = dict(value)
                track_fx = config.get("track_fx")
                if isinstance(track_fx, dict):
                    for key, value in track_fx.items():
                        if not isinstance(value, dict) or not key:
                            continue
                        store_key = (
                            str(key)
                            if is_track_instance_id(str(key))
                            else os.path.abspath(str(key))
                        )
                        self._track_fx_state[store_key] = dict(value)
                track_lufs = config.get("track_lufs")
                if isinstance(track_lufs, dict):
                    for key, value in track_lufs.items():
                        if key and isinstance(value, (int, float)):
                            self._track_lufs[os.path.abspath(str(key))] = float(value)
                # Legacy global EQ → apply only if no per-track data yet
                legacy_eq = config.get("eq")
                if (
                    isinstance(legacy_eq, dict)
                    and legacy_eq.get("bands")
                    and not self._track_eq_state
                    and self._current_file_path
                ):
                    self._track_eq_state[os.path.abspath(self._current_file_path)] = (
                        dict(legacy_eq)
                    )
                self._eq_bound_path = None
                self._bind_eq_to_path(self._current_file_path)

            if hasattr(self, "control_panel_section"):
                self.control_panel_section.setVisible(
                    bool(config.get("view_control_panel", True))
                )
            if hasattr(self, "timeline_section"):
                self.timeline_section.setVisible(
                    bool(config.get("view_timeline", True))
                )
            if hasattr(self, "playlist_section"):
                self.playlist_section.setVisible(
                    bool(config.get("view_playlists", True))
                )
            self._restore_audio_fx_window(config)
            self._sync_audio_fx_chrome()
            self._sync_mode_readout()
            # Window geometry changes stretch factors — re-apply absolute widths.
            QTimer.singleShot(0, self._restore_playlist_mixer_splitter_sizes)
            QTimer.singleShot(0, self._restore_mixer_main_splitter_sizes)
            QTimer.singleShot(50, self._restore_mixer_main_splitter_sizes)
        except Exception as e:
            print(f"Error loading config: {e}")
        finally:
            self._restoring_config = False

    def save_config(self, *, wait: bool = False):
        self._save_current_timeline_state()
        self._save_eq_for_bound_path()
        geometry = self.geometry()
        config = {
            "project_path": str(self.project.root),
            "recent_projects": list(self._recent_projects),
            "playlist_columns": self.columns_spin.value(),
            "playback_mode": self.playback_mode,
            "space_advances_selection": self.space_advances_checkbox.isChecked(),
            "script_follow_selection": self._script_follow_selection,
            "script_space_step": self._script_space_step,
            "time_display_mode": self._time_display_mode,
            "fade_duration_ms": self.fade_duration_spin.value(),
            "fade_presets_ms": list(self._fade_presets_ms),
            "high_cut_q_presets": list(self._q_presets),
            "fade_mode": self._fade_mode,
            "master_volume": self._playback_volume,
            "master_eq": self._master_eq_state if self._master_eq_state else {},
            "master_eq_presets": dict(self._master_eq_presets),
            "master_eq_preset": self._master_eq_preset_name or "",
            "audio_mixer": self._mixer_config_dict(),
            "last_plugin_dir": self._last_plugin_dir,
            "midi_bindings": (
                self._midi.bindings_to_dict() if hasattr(self, "_midi") else {}
            ),
            "remote_enabled": bool(
                self._remote.enabled if hasattr(self, "_remote") else True
            ),
            "remote_port": int(
                self._remote.port if hasattr(self, "_remote") else DEFAULT_REMOTE_PORT
            ),
            "high_cut_q": self._high_cut_q(),
            "waveform_res_enabled": self._waveform_res_enabled,
            "preview_autoplay": self._preview_autoplay,
            "browser_autoplay": self._browser_autoplay,
            "browser_collapsed": self._browser_collapsed,
            "project_library_path": (
                self.file_browser.project_library_path()
                if hasattr(self, "file_browser")
                else ""
            ),
            "side_panel_page": (
                self.file_browser.side_page()
                if hasattr(self, "file_browser")
                else "files"
            ),
            "note_labels": list(self._track_note_labels),
            "properties_collapsed": self._properties_collapsed,
            "track_eq": dict(self._track_eq_state),
            "track_fx": dict(self._track_fx_state),
            "track_lufs": dict(self._track_lufs),
            "track_stems": {
                path: state.to_dict()
                for path, state in self._track_stem_state.items()
            },
            "view_control_panel": (
                not self.control_panel_section.isHidden()
                if hasattr(self, "control_panel_section")
                else True
            ),
            "view_timeline": (
                not self.timeline_section.isHidden()
                if hasattr(self, "timeline_section")
                else True
            ),
            "view_playlists": (
                not self.playlist_section.isHidden()
                if hasattr(self, "playlist_section")
                else True
            ),
            "window_geometry": [
                geometry.x(),
                geometry.y(),
                geometry.width(),
                geometry.height(),
            ],
            "track_timelines": {
                path: self._timeline_state_to_dict(state)
                for path, state in self._track_timeline_state.items()
            },
            "last_playlist_dialog_dir": self._last_playlist_dialog_dir,
            "air_output_device_id": device_id_to_config(
                combo_selected_device_id(self.air_output_combo) or b""
            ),
            "preview_output_device_id": device_id_to_config(
                combo_selected_device_id(self.preview_output_combo) or b""
            ),
            "browser_output_device_id": device_id_to_config(
                combo_selected_device_id(self.browser_output_combo) or b""
            ),
        }
        if hasattr(self, "audio_browser_splitter"):
            if self._browser_collapsed and self._browser_saved_splitter:
                config["audio_browser_splitter"] = self._browser_saved_splitter
            else:
                config["audio_browser_splitter"] = self.audio_browser_splitter.sizes()

        self._capture_playlist_mixer_splitter_sizes()
        if self._playlist_mixer_saved_splitter:
            config["playlist_mixer_splitter"] = list(self._playlist_mixer_saved_splitter)

        self._capture_mixer_main_splitter_sizes()
        if self._mixer_main_saved_splitter:
            config["mixer_main_splitter"] = list(self._mixer_main_saved_splitter)

        eq = getattr(self, "eq_window", None)
        if eq is not None:
            geo = eq.geometry()
            config["eq_window_visible"] = eq.isVisible()
            config["eq_window_geometry"] = [
                geo.x(),
                geo.y(),
                geo.width(),
                geo.height(),
            ]
        mixer = getattr(self, "audio_mixer_panel", None)
        if mixer is not None:
            config["mixer_window_visible"] = mixer.isVisible()

        if hasattr(self, "file_browser"):
            config["browser_tabs"] = [
                {"title": title, "path": path}
                for title, path in self.file_browser.user_tab_states()
            ]

        if wait:
            self._write_config_file(config)
        else:
            threading.Thread(
                target=self._write_config_file,
                args=(config,),
                daemon=True,
                name="config-save",
            ).start()

    def _write_config_file(self, config: dict) -> None:
        try:
            path = Path(self.config_path)
            tmp = path.with_name(path.name + ".tmp")
            encoder = json.JSONEncoder(indent=2)
            with open(tmp, "w", encoding="utf-8") as f:
                for index, chunk in enumerate(encoder.iterencode(config)):
                    f.write(chunk)
                    if index % 16 == 0:
                        time.sleep(0)
            os.replace(tmp, path)
        except Exception as e:
            print(f"Error saving config: {e}")

    def collapse_file_browser(self) -> None:
        if self._browser_collapsed:
            return
        self._browser_collapsed = True
        self._apply_browser_collapsed_state(True)
        self.save_config()

    def expand_file_browser(self) -> None:
        if not self._browser_collapsed:
            return
        self._browser_collapsed = False
        self._apply_browser_collapsed_state(False)
        self.save_config()

    def _apply_browser_collapsed_state(self, collapsed: bool) -> None:
        if not hasattr(self, "file_browser") or not hasattr(self, "browser_expand_btn"):
            return
        if collapsed and hasattr(self, "audio_browser_splitter"):
            sizes = self.audio_browser_splitter.sizes()
            if len(sizes) == 2 and sizes[0] > 0:
                self._browser_saved_splitter = sizes
        self.file_browser.setVisible(not collapsed)
        self.browser_expand_btn.setVisible(collapsed)
        if (
            not collapsed
            and self._browser_saved_splitter
            and hasattr(self, "audio_browser_splitter")
        ):
            self.audio_browser_splitter.setSizes(self._browser_saved_splitter)

    def _playlist_dialog_dir(self) -> str:
        if self._last_playlist_dialog_dir and os.path.isdir(self._last_playlist_dialog_dir):
            return self._last_playlist_dialog_dir
        return str(Path.home())

    def _remember_playlist_dialog_path(self, file_path: str) -> None:
        parent = str(Path(file_path).resolve().parent)
        if os.path.isdir(parent):
            self._last_playlist_dialog_dir = parent

    def add_to_playlist_widget(self, playlist: PlaylistWidget):
        files, _ = QFileDialog.getOpenFileNames(
            self,
            "Add Audio Files",
            self._playlist_dialog_dir(),
            "Audio Files (*.mp3 *.wav *.m4a *.flac *.aac)",
        )
        if not files:
            return

        self._remember_playlist_dialog_path(files[0])
        with self.playlist_edit():
            for file_path in files:
                playlist.add_file(file_path)
            self.refresh_playlist_footer(playlist)
            self.save_project()

    def add_placeholder_to_playlist_widget(self, playlist: PlaylistWidget) -> None:
        insert_at = playlist.currentRow() + 1 if playlist.currentRow() >= 0 else playlist.count()
        insert_at = max(0, min(insert_at, playlist.count()))
        with self.playlist_edit():
            item = playlist.add_placeholder_item(row=insert_at)
            playlist._select_items([item])
            playlist.tracksChanged.emit()
            self.last_selected_playlist = playlist.playlist_num
            self.load_preview_track(playlist.playlist_num, item)
            self.refresh_playlist_footer(playlist)
            self.save_project()
        playlist.editItem(item)

    def remove_from_playlist_widget(self, playlist: PlaylistWidget):
        rows = playlist.selected_rows()
        if not rows:
            current_row = playlist.currentRow()
            if current_row >= 0:
                rows = [current_row]
        if not rows:
            return
        with self.playlist_edit():
            for row in reversed(rows):
                item = playlist.item(row)
                if item is self.current_playing_item:
                    self._clear_air_deck()
                self._stop_aux_playback_for_item(item)
                playlist.takeItem(row)
            self.refresh_playlist_footer(playlist)
            self.save_project()

    def clear_playlist_widget(self, playlist: PlaylistWidget):
        if playlist.count() == 0:
            return

        answer = QMessageBox.question(
            self,
            "Clear Playlist",
            f"Remove all tracks from {self.get_playlist_title(playlist.playlist_num)}?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        with self.playlist_edit():
            self._clear_playlist_contents(playlist)
            self.save_project()

    def _clear_playlist_contents(self, playlist: PlaylistWidget) -> None:
        playlist.clear()
        if self.current_playing_playlist == playlist.playlist_num:
            for media_player in self._players:
                media_player.stop()
            self._cancel_crossfade()
            self.current_playing_playlist = None
            self.current_playing_item = None
            self._program_item = None
            self._program_playlist = None
            self._current_file_path = None
            self.waveform.set_waveform([])
            self.track_info.setText("No track selected")
            self._update_file_properties(None)
            self.update_time_display()
        self.refresh_playlist_footer(playlist)

    def update_track_info_playing(self, file_path: str | None = None):
        file_path = file_path or self._current_file_path
        name = self.get_track_display_name(self.current_playing_item, file_path)
        self.track_info.setText(name)

    def update_track_info_ready(self):
        if self.current_playing_item:
            file_path = get_item_file_path(self.current_playing_item)
            name = self.get_track_display_name(self.current_playing_item, file_path)
            self.track_info.setText(name)
            return
        self.track_info.setText("No track selected")

    def play_selected(
        self,
        playlist_num,
        *,
        space_triggered: bool = False,
        preserve_range_latch: bool = False,
    ) -> bool:
        playlist = self.get_playlist(playlist_num)
        if playlist is None:
            return False
        current_item = playlist.currentItem()
        if not current_item:
            return False
        file_path = get_item_file_path(current_item)
        channel_id = self._resolve_target_channel_id(current_item)
        if self._is_sample_channel(channel_id):
            return self._play_file_on_aux(
                channel_id,
                file_path,
                item=current_item,
                playlist_num=playlist_num,
            )
        self.current_playing_playlist = playlist_num
        self.current_playing_item = current_item
        return self.play_file(
            file_path,
            space_triggered=space_triggered,
            preserve_range_latch=preserve_range_latch,
        )

    @staticmethod
    def _item_is_playable(item) -> bool:
        if item is None:
            return False
        file_path = get_item_file_path(item)
        return bool(file_path) and os.path.isfile(file_path)

    def _save_timeline_for_path(
        self,
        file_path: str,
        waveform: AudioWaveform | None = None,
    ) -> None:
        wf = waveform or self.waveform
        # In/out and fades belong to the preview track. The air waveform
        # only displays them for playback and must not overwrite that memory.
        if wf is self.waveform:
            return
        if wf is self.preview_waveform:
            key = self._preview_displayed_track_key or self._settings_key(
                item=self._preview_item, file_path=file_path
            )
            if self._preview_displayed_track_key and key != self._preview_displayed_track_key:
                return
            if (
                not self._preview_displayed_track_key
                and self._preview_displayed_track_path
                and os.path.abspath(self._preview_displayed_track_path)
                != os.path.abspath(file_path)
            ):
                return
        else:
            key = os.path.abspath(file_path)
        if not key:
            return
        state = wf.get_timeline_state()
        self._track_timeline_state[key] = TimelineState(
            range_start_ms=state.range_start_ms,
            range_end_ms=state.range_end_ms,
            fade_in_ms=state.fade_in_ms,
            fade_out_ms=state.fade_out_ms,
        )
        self._project_dirty = True

    def _save_current_timeline_state(self) -> None:
        if self._preview_displayed_track_path or self._preview_displayed_track_key:
            path = self._preview_displayed_track_path or self._preview_file_path
            if path:
                self._save_timeline_for_path(path, self.preview_waveform)

    def _air_item_is_preview(self) -> bool:
        return (
            self._preview_item is not None
            and self.current_playing_item is self._preview_item
        )

    def _mirror_air_timeline_to_preview(self) -> None:
        """Keep a same-track air edit on the preview track that stores markers."""
        if not self._air_item_is_preview():
            return
        self.preview_waveform.set_timeline_state(self.waveform.get_timeline_state())
        path = self._preview_displayed_track_path or self._preview_file_path
        if path:
            self._save_timeline_for_path(path, self.preview_waveform)

    def _timeline_lookup_key(self, file_path: str, item=None) -> str | None:
        key = self._settings_key(item=item, file_path=file_path)
        if key and key in self._track_timeline_state:
            return key
        abs_path = os.path.abspath(file_path) if file_path else None
        if abs_path and abs_path in self._track_timeline_state:
            return abs_path
        return key

    def _default_timeline_state(self, duration: int) -> TimelineState:
        return TimelineState(
            range_start_ms=0,
            range_end_ms=duration if duration > 0 else 0,
            fade_in_ms=0,
            fade_out_ms=0,
        )

    def _restore_timeline_state(self, file_path: str, duration: int) -> None:
        key = self._displayed_track_key or self._timeline_lookup_key(
            file_path, self.current_playing_item
        )
        state = self._track_timeline_state.get(key) if key else None
        if state is None:
            self.waveform.set_timeline_state(self._default_timeline_state(duration))
            return
        range_end_ms = state.range_end_ms
        if range_end_ms <= 0 and duration > 0:
            range_end_ms = duration
        self.waveform.set_timeline_state(
            TimelineState(
                range_start_ms=state.range_start_ms,
                range_end_ms=range_end_ms,
                fade_in_ms=state.fade_in_ms,
                fade_out_ms=state.fade_out_ms,
            )
        )

    def _prepare_timeline_for_path(self, file_path: str) -> None:
        """Apply saved trim/fade for the next track before media is loaded."""
        abs_path = os.path.abspath(file_path)
        duration = 0
        if self.current_playing_item is not None:
            duration = get_item_duration(self.current_playing_item) or 0
        if duration > 0:
            self.waveform.set_duration(duration)
            self._restore_timeline_state(abs_path, duration)
            self.waveform.set_position(self._range_start_ms())
            return

        self.waveform.set_duration(0)
        self.waveform.set_timeline_state(TimelineState())
        self.waveform.set_position(0)

    def _load_track_waveform_and_timeline(self, file_path: str) -> None:
        abs_path = os.path.abspath(file_path)
        next_key = self._adopt_item_settings(self.current_playing_item)
        if self._displayed_track_key and next_key and self._displayed_track_key != next_key:
            self._save_timeline_for_path(self._displayed_track_path or abs_path)
        elif self._displayed_track_path and self._displayed_track_path != abs_path:
            self._save_timeline_for_path(self._displayed_track_path)
        self._displayed_track_path = abs_path
        self._displayed_track_key = next_key
        self.waveform.set_waveform([])
        self._request_waveform(file_path)
        duration = get_audio_duration_ms(file_path) or 0
        self.waveform.set_duration(duration)
        self._restore_timeline_state(file_path, duration)
        end_ms = self.waveform.range_end_ms or duration
        pos = self.waveform.position
        if pos < self.waveform.range_start_ms or pos > end_ms:
            self.waveform.set_position(self.waveform.range_start_ms)
        self._update_timeline_labels()

    def _on_waveform_range_changed(self, start_ms: int, end_ms: int) -> None:
        self._mirror_air_timeline_to_preview()
        pos = self.waveform.position
        if pos < start_ms or pos > end_ms:
            clamped = max(start_ms, min(pos, end_ms))
            self.waveform.set_position(clamped)
            if self.player.source().isValid():
                self.seek(clamped)
        self._update_timeline_labels()

    def _on_waveform_fade_changed(self, fade_in_ms: int, fade_out_ms: int) -> None:
        self._mirror_air_timeline_to_preview()
        self._fade_out_started = False

    # --- Preview deck ---

    def _update_preview_track_info(self, file_path: str | None = None) -> None:
        file_path = file_path or self._preview_file_path
        name = self.get_track_display_name(self._preview_item, file_path)
        self.preview_track_info.setText(name)

    def load_preview_track(self, playlist_num: int, item) -> None:
        if item is None:
            self._clear_preview_deck()
            return

        file_path = get_item_file_path(item)
        if is_item_document(item) or is_pdf_file(file_path):
            self._clear_preview_deck()
            self._preview_playlist_num = playlist_num
            self._preview_item = item
            self._preview_file_path = file_path
            self.preview_track_info.setText(self.get_track_display_name(item, file_path))
            self._show_playlist_document(item)
            return

        if not file_path or not os.path.isfile(file_path):
            self._preview_playlist_num = playlist_num
            self._preview_item = item
            self._preview_file_path = file_path
            self.preview_track_info.setText(self.get_track_display_name(item, file_path))
            self._update_preview_properties(file_path)
            self._clear_preview_playback()
            self.preview_waveform.set_waveform([])
            self.preview_waveform.set_duration(0)
            self.preview_waveform.set_position(0)
            return

        abs_path = os.path.abspath(file_path)
        preview_key = self._adopt_item_settings(item)
        same_track = self._preview_displayed_track_key == preview_key
        if (
            self._preview_displayed_track_key
            and preview_key
            and self._preview_displayed_track_key != preview_key
        ):
            self._save_timeline_for_path(
                self._preview_displayed_track_path or abs_path,
                self.preview_waveform,
            )
        elif (
            self._preview_displayed_track_path
            and self._preview_displayed_track_path != abs_path
        ):
            self._save_timeline_for_path(
                self._preview_displayed_track_path,
                self.preview_waveform,
            )

        self._preview_playlist_num = playlist_num
        self._preview_item = item
        self._preview_file_path = file_path
        self._preview_displayed_track_path = abs_path
        self._preview_displayed_track_key = preview_key
        self._preview_range_end_latched = False
        self._preview_fade_out_started = False

        if not same_track:
            self.preview_waveform.reset_view()
            self.preview_waveform.set_waveform([])
        self._prepare_preview_timeline_for_path(file_path)
        self._update_preview_track_info(file_path)
        self._update_preview_properties(file_path)
        width = self.preview_waveform.width()
        if width > 0 and self._try_apply_cached_waveform(
            self.preview_waveform,
            file_path,
            width,
            self._preview_waveform_res_enabled,
        ):
            pass
        elif width <= 0 or not self.preview_waveform.waveform_data:
            QTimer.singleShot(0, lambda path=file_path: self._request_preview_waveform(path))
        if self._preview_autoplay:
            self._start_preview_playback(file_path)
        else:
            self._prepare_preview_source(file_path)
        self._update_preview_timeline_labels()
        self._update_preview_time_display()

    def on_preview_autoplay_toggled(self, checked: bool) -> None:
        self._preview_autoplay = checked

    def _prepare_preview_source(self, file_path: str) -> None:
        abs_path = os.path.abspath(file_path)
        current_source = self._preview_player.source().toLocalFile()
        if current_source and os.path.abspath(current_source) == abs_path:
            if self._preview_player.duration() > 0:
                start_ms = self._preview_playback_start_ms()
                self.preview_waveform.set_position(start_ms)
            return
        self._preview_volume_fader.cancel()
        self._preview_pending_playback_start = False
        self._preview_pending_start_ms = None
        self._preview_seek_target_ms = None
        self._preview_playback_token += 1
        self._preview_player.setSource(QUrl.fromLocalFile(file_path))

    def preview_play(self) -> None:
        if not self._preview_file_path or not os.path.isfile(self._preview_file_path):
            return
        if self._preview_player.source().isEmpty():
            self._start_preview_playback(self._preview_file_path)
            return
        if self._preview_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        if self._preview_player.duration() > 0:
            start_ms = self._preview_playback_start_ms()
            pos = self._preview_player.position()
            range_end = self._preview_range_end_ms()
            if pos < start_ms or (range_end > 0 and pos >= range_end):
                self.preview_waveform.set_position(start_ms)
                self._preview_seek_target_ms = start_ms if start_ms > 0 else None
                self._preview_player.setPosition(start_ms)
            else:
                self._preview_seek_target_ms = None
        self._set_preview_output_volume(self._preview_playback_volume)
        self._preview_player.play()
        self._preview_fade_out_started = False
        self._apply_preview_fade_in()
        self._update_preview_time_display()

    def preview_pause(self) -> None:
        self._disarm_preview_hold()
        self._preview_volume_fader.cancel()
        self._set_preview_output_volume(self._preview_playback_volume)
        self._preview_player.pause()
        self._update_preview_time_display()

    def preview_stop(self) -> None:
        self._disarm_preview_hold()
        self._preview_volume_fader.cancel()
        self._preview_range_end_latched = False
        self._preview_fade_out_started = False
        self._preview_player.stop()
        if self._preview_player.duration() > 0:
            start_ms = self._preview_range_start_ms()
            self.preview_waveform.set_position(start_ms)
        self._set_preview_output_volume(self._preview_playback_volume)
        self._update_preview_time_display()

    def clear_preview_deck(self) -> None:
        """Eject the playlist PREVIEW deck (public alias)."""
        self._clear_preview_deck()

    def clear_air_deck(self) -> None:
        """Eject / clear the ON AIR deck."""
        self._clear_air_deck()

    def _clear_air_deck(self) -> None:
        if self._current_file_path:
            self._save_timeline_for_path(self._current_file_path)
        self._cancel_crossfade()
        self.volume_fader.cancel()
        self._stop_fade_active = False
        self._stop_fade_path = None
        self._stop_fade_item = None
        self._stop_fade_playlist_num = None
        self._queued_after_stop_fade = None
        self._range_end_latched = False
        self._suppress_range_end = False
        self._pending_transition_fade_ms = 0
        self._fade_out_started = False
        self._cancel_pending_playback()
        self._playback_token += 1
        for media_player in self._players:
            media_player.clear_high_cut_sweep()
            media_player.stop()
        self._set_output_volume(self._playback_volume)
        self.current_playing_playlist = None
        self.current_playing_item = None
        self._program_item = None
        self._program_playlist = None
        self._deck_channel_id = [MAIN_CHANNEL_ID, MAIN_CHANNEL_ID]
        self._pending_program_channel_id = MAIN_CHANNEL_ID
        self._rebuild_mix_bus_channels()
        self._current_file_path = None
        self._displayed_track_path = None
        self._displayed_track_key = None
        self.waveform.set_waveform([])
        self.waveform.set_duration(0)
        self.waveform.set_position(0)
        self.track_info.setText("No track selected")
        self._update_file_properties(None)
        self._clear_air_spectrum()
        self.update_time_display()

    def _clear_preview_deck(self) -> None:
        if self._preview_displayed_track_path:
            self._save_timeline_for_path(
                self._preview_displayed_track_path,
                self.preview_waveform,
            )
        self._preview_playlist_num = None
        self._preview_item = None
        self._preview_file_path = None
        self._preview_displayed_track_path = None
        self._preview_displayed_track_key = None
        self._clear_preview_playback()
        self.preview_waveform.set_waveform([])
        self.preview_waveform.set_duration(0)
        self.preview_waveform.set_position(0)
        self.preview_track_info.setText("No track selected")
        self._update_preview_properties(None)
        self._update_preview_time_display()

    def clear_browser_preview(self) -> None:
        """Eject / clear the browser preview deck."""
        self._browser_file_path = None
        self._browser_displayed_track_path = None
        self._browser_pending_playback_start = False
        self._browser_pending_start_ms = None
        self._browser_seek_target_ms = None
        self._browser_playback_token += 1
        self._disarm_browser_hold()
        self._browser_player.stop()
        self._browser_player.setSource(QUrl())
        self.browser_waveform.set_waveform([])
        self.browser_waveform.set_duration(0)
        self.browser_waveform.set_position(0)
        self.browser_track_info.setText("No track selected")
        self._update_browser_time_display()

    def _clear_preview_playback(self) -> None:
        self._disarm_preview_hold()
        self._preview_volume_fader.cancel()
        self._preview_pending_playback_start = False
        self._preview_pending_start_ms = None
        self._preview_seek_target_ms = None
        self._preview_pending_playback_token = 0
        self._preview_player.stop()

    def _prepare_preview_timeline_for_path(self, file_path: str) -> None:
        abs_path = os.path.abspath(file_path)
        duration = 0
        if self._preview_item is not None:
            duration = get_item_duration(self._preview_item) or 0
        if duration > 0:
            self.preview_waveform.set_duration(duration)
            self._restore_timeline_state_for_waveform(
                abs_path,
                duration,
                self.preview_waveform,
            )
            self.preview_waveform.set_position(self._preview_range_start_ms())
            return

        self.preview_waveform.set_duration(0)
        self.preview_waveform.set_timeline_state(TimelineState())
        self.preview_waveform.set_position(0)

    def _restore_timeline_state_for_waveform(
        self,
        file_path: str,
        duration: int,
        waveform: AudioWaveform,
    ) -> None:
        item = self._preview_item if waveform is self.preview_waveform else self.current_playing_item
        displayed_key = (
            self._preview_displayed_track_key
            if waveform is self.preview_waveform
            else self._displayed_track_key
        )
        key = displayed_key or self._timeline_lookup_key(file_path, item)
        state = self._track_timeline_state.get(key) if key else None
        if state is None:
            waveform.set_timeline_state(self._default_timeline_state(duration))
            return
        range_end_ms = state.range_end_ms
        if range_end_ms <= 0 and duration > 0:
            range_end_ms = duration
        waveform.set_timeline_state(
            TimelineState(
                range_start_ms=state.range_start_ms,
                range_end_ms=range_end_ms,
                fade_in_ms=state.fade_in_ms,
                fade_out_ms=state.fade_out_ms,
            )
        )

    def _preview_range_start_ms(self) -> int:
        return self.preview_waveform.range_start_ms

    def _preview_range_end_ms(self) -> int:
        end = self.preview_waveform.range_end_ms
        duration = self._preview_player.duration()
        if end <= 0 and duration > 0:
            return duration
        return end

    def _preview_fade_in_ms(self) -> int:
        return self.preview_waveform.fade_in_ms

    def _preview_fade_out_ms(self) -> int:
        return self.preview_waveform.fade_out_ms

    def _preview_playback_start_ms(self) -> int:
        start_ms = self._preview_range_start_ms()
        playhead_ms = self.preview_waveform.position
        range_end = self._preview_range_end_ms()
        if range_end > 0 and start_ms <= playhead_ms < range_end:
            return playhead_ms
        return start_ms

    def _preview_volume_for_position(self, position: int) -> float:
        if not self._timeline_fades_enabled():
            return self._preview_playback_volume
        start = self._preview_range_start_ms()
        end = self._preview_range_end_ms()
        fade_in = self._preview_fade_in_ms()
        fade_out = self._preview_fade_out_ms()

        if fade_in > 0 and position < start + fade_in:
            progress = (position - start) / fade_in
            return self._preview_playback_volume * max(0.0, min(1.0, progress))
        if fade_out > 0 and position > end - fade_out:
            progress = (end - position) / fade_out
            return self._preview_playback_volume * max(0.0, min(1.0, progress))
        return self._preview_playback_volume

    def _apply_preview_timeline_volume(self, position: int) -> None:
        if not self._timeline_fades_enabled():
            if (
                not self._preview_volume_fader.is_active
                and self._preview_player.playbackState()
                == QMediaPlayer.PlaybackState.PlayingState
            ):
                self._set_preview_output_volume(self._preview_playback_volume)
            self._preview_fade_out_started = False
            return
        if self._preview_volume_fader.is_active:
            return
        if self._preview_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return

        fade_in = self._preview_fade_in_ms()
        fade_out = self._preview_fade_out_ms()
        if fade_in <= 0 and fade_out <= 0:
            self._set_preview_output_volume(self._preview_playback_volume)
            self._preview_fade_out_started = False
            return

        self._preview_volume_fader.cancel()
        self._set_preview_output_volume(self._preview_volume_for_position(position))
        end = self._preview_range_end_ms()
        self._preview_fade_out_started = fade_out > 0 and position >= end - fade_out

    def _apply_preview_fade_in(self) -> None:
        position = self._preview_player.position()
        self._preview_fade_out_started = False
        if (
            self._timeline_fades_enabled()
            and (self._preview_fade_in_ms() > 0 or self._preview_fade_out_ms() > 0)
        ):
            self._apply_preview_timeline_volume(position)
        else:
            self._preview_volume_fader.cancel()
            self._set_preview_output_volume(self._preview_playback_volume)

    def _start_preview_playback(self, file_path: str) -> None:
        abs_path = os.path.abspath(file_path)
        current_source = self._preview_player.source().toLocalFile()
        switching = (
            current_source
            and os.path.abspath(current_source) != abs_path
            and self._preview_player.playbackState()
            == QMediaPlayer.PlaybackState.PlayingState
        )

        def begin_preview():
            self._preview_volume_fader.cancel()
            self._preview_pending_playback_start = True
            self._preview_playback_token += 1
            self._preview_pending_playback_token = self._preview_playback_token
            self._preview_pending_start_ms = self._preview_playback_start_ms()
            self.preview_waveform.set_position(self._preview_pending_start_ms)
            self._preview_player.setSource(QUrl.fromLocalFile(file_path))
            self._set_preview_output_volume(self._preview_playback_volume)

        if switching:
            self._disarm_preview_hold()
            self._preview_player.stop()
        begin_preview()

    def _try_begin_preview_playback(self) -> None:
        if not self._preview_pending_playback_start or self._preview_pending_start_ms is None:
            return
        if self._preview_pending_playback_token != self._preview_playback_token:
            return
        if not self._preview_file_path:
            return
        source_path = self._preview_player.source().toLocalFile()
        if not source_path:
            return
        if os.path.abspath(source_path) != os.path.abspath(self._preview_file_path):
            return
        if self._preview_player.mediaStatus() not in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            return

        start_ms = self._preview_pending_start_ms
        self._preview_pending_playback_start = False
        self._preview_pending_start_ms = None
        self._preview_range_end_latched = False
        self.preview_waveform.set_position(start_ms)
        self._preview_seek_target_ms = start_ms if start_ms > 0 else None
        self._preview_player.setPosition(start_ms)
        self._set_preview_output_volume(self._preview_playback_volume)
        self._preview_player.play()
        self._preview_fade_out_started = False
        self._apply_preview_fade_in()
        self._update_preview_time_display()

    def _stop_preview_for_air(self) -> None:
        self._disarm_preview_hold()
        self._preview_volume_fader.cancel()
        self._preview_range_end_latched = False
        self._preview_fade_out_started = False
        self._preview_pending_playback_start = False
        self._preview_pending_start_ms = None
        self._preview_seek_target_ms = None
        self._preview_player.stop()
        start_ms = self._preview_range_start_ms()
        self.preview_waveform.set_position(start_ms)
        self._set_preview_output_volume(self._preview_playback_volume)
        self._update_preview_time_display()

    def take_preview_to_air(self, *, space_triggered: bool = False) -> bool:
        self._pending_space_restart = None
        if not self._preview_file_path or not self._preview_item:
            return False
        if not os.path.isfile(self._preview_file_path):
            return False
        if is_item_document(self._preview_item) or is_pdf_file(self._preview_file_path):
            self._show_playlist_document(self._preview_item)
            return False

        self._save_timeline_for_path(
            self._preview_displayed_track_path or self._preview_file_path,
            self.preview_waveform,
        )

        air_start_ms = self._preview_range_start_ms()
        self._stop_preview_for_air()

        channel_id = self._resolve_target_channel_id(self._preview_item)
        if self._is_sample_channel(channel_id):
            return self._play_file_on_aux(
                channel_id,
                self._preview_file_path,
                item=self._preview_item,
                playlist_num=self._preview_playlist_num,
                start_ms=air_start_ms,
            )

        self.current_playing_playlist = self._preview_playlist_num
        self.current_playing_item = self._preview_item

        return self.play_file(
            self._preview_file_path,
            space_triggered=space_triggered,
            start_ms=air_start_ms,
            force_restart=True,
        )

    def seek_preview(self, position: int) -> None:
        self._preview_range_end_latched = False
        duration = self._preview_player.duration()
        if duration <= 0:
            return
        start_ms = self._preview_range_start_ms()
        end_ms = self._preview_range_end_ms()
        position = max(start_ms, min(position, end_ms))
        if position >= 0 and position <= duration:
            self._preview_player.setPosition(position)
            self.preview_waveform.set_position(position)
            self._preview_fade_out_started = False
            if self._preview_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._apply_preview_timeline_volume(position)
            else:
                self._preview_volume_fader.cancel()
                if self._timeline_fades_enabled() and (
                    self._preview_fade_in_ms() > 0 or self._preview_fade_out_ms() > 0
                ):
                    self._set_preview_output_volume(self._preview_volume_for_position(position))
                else:
                    self._set_preview_output_volume(self._preview_playback_volume)
            self._update_preview_time_display()

    def scrub_release_preview(self, position: int) -> None:
        """Seek preview to the compact-deck playhead and start playback."""
        position = max(0, int(position))
        self.preview_waveform.set_position(position)
        duration = self._preview_player.duration()
        if duration <= 0 or self._preview_player.source().isEmpty():
            self.preview_play()
            if self._preview_pending_playback_start:
                self._preview_pending_start_ms = position
                self.preview_waveform.set_position(position)
            return
        start_ms = self._preview_range_start_ms()
        end_ms = self._preview_range_end_ms()
        position = max(start_ms, min(position, end_ms if end_ms > 0 else duration))
        self._preview_range_end_latched = False
        self._preview_fade_out_started = False
        self._preview_seek_target_ms = position if position > 0 else None
        self._preview_player.setPosition(position)
        self.preview_waveform.set_position(position)
        if self._preview_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self._preview_player.play()
        self._apply_preview_fade_in()
        self._update_preview_time_display()

    def reset_preview_waveform_zoom(self) -> None:
        self.preview_waveform.reset_view()

    def rewind_preview_to_start(self) -> None:
        if self._preview_player.duration() <= 0 and not self._preview_file_path:
            return
        start_ms = self._preview_range_start_ms()
        was_playing = (
            self._preview_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )
        self._preview_range_end_latched = False
        self._preview_fade_out_started = False
        if self._preview_player.duration() > 0:
            self._preview_player.setPosition(start_ms)
            self._preview_seek_target_ms = start_ms if start_ms > 0 else None
        self.preview_waveform.set_position(start_ms)
        self._preview_volume_fader.cancel()
        if was_playing:
            self._apply_preview_timeline_volume(start_ms)
        elif self._timeline_fades_enabled():
            self._set_preview_output_volume(self._preview_volume_for_position(start_ms))
        else:
            self._set_preview_output_volume(self._preview_playback_volume)
        self._update_preview_time_display()

    def on_preview_waveform_res_toggled(self, checked: bool) -> None:
        self._preview_waveform_res_enabled = checked
        if self._preview_file_path and (
            self.preview_waveform.is_zoomed or not checked
        ):
            self._request_preview_waveform(
                self._preview_file_path,
                self.preview_waveform.width(),
            )

    def _refresh_preview_res_waveform(self) -> None:
        if (
            self._preview_file_path
            and self.preview_waveform.is_zoomed
            and self._preview_waveform_res_enabled
        ):
            self._request_preview_waveform(
                self._preview_file_path,
                self.preview_waveform.width(),
            )

    def _on_preview_waveform_view_changed(self) -> None:
        zoomed = self.preview_waveform.is_zoomed
        zoom_changed = zoomed != self._preview_waveform_was_zoomed
        self._preview_waveform_was_zoomed = zoomed

        if hasattr(self, "btn_preview_zoom_reset"):
            self.btn_preview_zoom_reset.setEnabled(zoomed)
        if hasattr(self, "btn_preview_waveform_res"):
            self.btn_preview_waveform_res.setEnabled(zoomed)
            if not zoomed and self.btn_preview_waveform_res.isChecked():
                self.btn_preview_waveform_res.blockSignals(True)
                self.btn_preview_waveform_res.setChecked(False)
                self.btn_preview_waveform_res.blockSignals(False)
                self._preview_waveform_res_enabled = False

        if not self._preview_file_path:
            return
        if zoomed and self._preview_waveform_res_enabled:
            self._preview_res_waveform_timer.start(120)
        elif zoom_changed and not zoomed:
            self._request_preview_waveform(
                self._preview_file_path,
                self.preview_waveform.width(),
            )

    def regenerate_preview_waveform(self, width: int) -> None:
        if self._is_window_resizing or not self._preview_file_path or width <= 0:
            return
        self._request_preview_waveform(self._preview_file_path, width)

    def _request_preview_waveform(self, file_path: str, width: int | None = None) -> None:
        if not file_path:
            return
        if width is None:
            width = self.preview_waveform.width()
        if width <= 0:
            return
        if self._try_apply_cached_waveform(
            self.preview_waveform,
            file_path,
            width,
            self._preview_waveform_res_enabled,
        ):
            return
        num_bars, start_ms, end_ms = self._waveform_load_params(
            self.preview_waveform,
            file_path,
            width,
            self._preview_waveform_res_enabled,
        )
        self._preview_waveform_request_id = self.preview_waveform_loader.request(
            file_path,
            num_bars,
            start_ms=start_ms,
            end_ms=end_ms,
        )

    def _on_preview_waveform_ready(
        self,
        file_path: str,
        data: list,
        request_id: int,
        start_ms: int,
        end_ms: int,
    ) -> None:
        if request_id != self._preview_waveform_request_id:
            return
        if not self._preview_file_path:
            return
        if os.path.abspath(file_path) != os.path.abspath(self._preview_file_path):
            return
        self._store_waveform_cache(file_path, data, start_ms, end_ms)
        if (start_ms == 0 and end_ms == 0) and data:
            from app.analysis_cache import (
                CANONICAL_WAVEFORM_BARS,
                has_waveform_cache,
                load_bpm,
                resample_peaks,
                save_analysis,
            )

            if not has_waveform_cache(file_path):
                peaks = (
                    data
                    if len(data) >= CANONICAL_WAVEFORM_BARS
                    else resample_peaks(data, CANONICAL_WAVEFORM_BARS)
                )
                save_analysis(file_path, bpm=load_bpm(file_path), peaks=peaks, num_bars=len(peaks))
        if start_ms > 0 or end_ms > start_ms:
            self.preview_waveform.set_waveform(
                data,
                map_start_ms=start_ms,
                map_end_ms=end_ms,
            )
        else:
            self.preview_waveform.set_waveform(data)

    def _on_preview_waveform_range_changed(self, start_ms: int, end_ms: int) -> None:
        if self._preview_displayed_track_path:
            self._save_timeline_for_path(
                self._preview_displayed_track_path,
                self.preview_waveform,
            )
        pos = self.preview_waveform.position
        if pos < start_ms or pos > end_ms:
            clamped = max(start_ms, min(pos, end_ms))
            self.preview_waveform.set_position(clamped)
            if self._preview_player.source().isValid():
                self.seek_preview(clamped)
        self._update_preview_timeline_labels()

    def _on_preview_waveform_fade_changed(self, fade_in_ms: int, fade_out_ms: int) -> None:
        if self._preview_displayed_track_path:
            self._save_timeline_for_path(
                self._preview_displayed_track_path,
                self.preview_waveform,
            )
        self._preview_fade_out_started = False

    def _update_preview_timeline_labels(self) -> None:
        duration = self._preview_player.duration()
        if duration > 0:
            self.preview_timeline_end_label.setText(format_time_ms(duration))
        self.preview_timeline_start_label.setText(
            format_time_ms(self._preview_range_start_ms())
        )

    def _update_preview_time_display(self) -> None:
        duration = self._preview_player.duration()
        position = self._preview_player.position()
        if duration <= 0:
            self.preview_timeline_start_label.setText("0:00")
            self.preview_timeline_end_label.setText("0:00")
            return
        self.preview_timeline_start_label.setText(
            format_time_ms(self._preview_range_start_ms())
        )
        self.preview_timeline_end_label.setText(format_time_ms(duration))

    def _handle_preview_range_end(self) -> None:
        if self._preview_handling_range_end:
            return
        self._preview_handling_range_end = True
        try:
            self._disarm_preview_hold()
            self._preview_volume_fader.cancel()
            self._preview_player.pause()
            self._preview_player.setPosition(self._preview_range_end_ms())
            self._preview_range_end_latched = True
        finally:
            self._preview_handling_range_end = False

    def _check_preview_fade_out_and_range(self, position: int) -> None:
        if self._preview_range_end_latched:
            return
        if self._preview_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._apply_preview_timeline_volume(position)
        range_end = self._preview_range_end_ms()
        if position >= range_end and range_end > 0:
            if self._preview_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                return
            self._handle_preview_range_end()

    def _on_preview_position_changed(self, position: int) -> None:
        if (
            self._preview_seek_target_ms is not None
            and self._preview_player.playbackState()
            == QMediaPlayer.PlaybackState.PlayingState
        ):
            if abs(position - self._preview_seek_target_ms) > 50:
                self._preview_player.setPosition(self._preview_seek_target_ms)
            else:
                self._preview_seek_target_ms = None

        if not self._is_window_resizing and not self.preview_waveform.is_scrubbing:
            self.preview_waveform.set_position(position)
        self._check_preview_fade_out_and_range(position)
        self._update_preview_time_display()

    def _on_preview_duration_changed(self, duration: int) -> None:
        if duration <= 0 and self._preview_pending_playback_start:
            return
        self.preview_waveform.set_duration(duration)
        if self._preview_file_path and duration > 0 and not self._preview_pending_playback_start:
            self._restore_timeline_state_for_waveform(
                self._preview_file_path,
                duration,
                self.preview_waveform,
            )
        if self._preview_item and duration > 0:
            set_item_duration(self._preview_item, duration)
        self._update_preview_time_display()
        self._update_preview_timeline_labels()

    def _on_preview_media_status_changed(self, status) -> None:
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        ):
            duration = self._preview_player.duration()
            if duration > 0 and self._preview_pending_playback_start:
                self.preview_waveform.set_duration(duration)
                self._restore_timeline_state_for_waveform(
                    self._preview_file_path or "",
                    duration,
                    self.preview_waveform,
                )
                self._preview_pending_start_ms = self._preview_playback_start_ms()
                self.preview_waveform.set_position(self._preview_pending_start_ms)
            self._try_begin_preview_playback()
            return
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._preview_player.setPosition(self._preview_range_start_ms())
            self._preview_fade_out_started = False

    def _on_preview_playback_state_changed(self, state) -> None:
        self._update_playback_keep_awake()
        if state == QMediaPlayer.PlaybackState.PlayingState:
            if self._preview_volume_fader.is_active:
                self._apply_preview_output_volume(self._preview_volume_fader.current_volume)
            else:
                self._apply_preview_output_volume(self._preview_playback_volume)

    # --- Browser file preview (no range/fade markers) ---

    def load_browser_preview(self, file_path: str) -> None:
        if not file_path or not is_audio_file(file_path) or not os.path.isfile(file_path):
            return

        abs_path = os.path.abspath(file_path)
        same_track = self._browser_displayed_track_path == abs_path
        self._browser_file_path = file_path
        self._browser_displayed_track_path = abs_path
        self.browser_track_info.setText(os.path.basename(file_path))

        if not same_track:
            self.browser_waveform.reset_view()
            self.browser_waveform.set_waveform([])
            self.browser_waveform.set_duration(0)
            self.browser_waveform.set_position(0)
            self.browser_waveform.reset_timeline()

        duration = get_audio_duration_ms(file_path) or 0
        if duration > 0:
            self.browser_waveform.set_duration(duration)
            self.browser_waveform.reset_timeline()

        width = self.browser_waveform.width()
        if width > 0 and self._try_apply_cached_waveform(
            self.browser_waveform,
            file_path,
            width,
            False,
            store=False,
        ):
            pass
        elif width <= 0 or not self.browser_waveform.waveform_data:
            QTimer.singleShot(0, lambda path=file_path: self._request_browser_waveform(path))

        if self._browser_autoplay:
            self._start_browser_playback(file_path)
        else:
            self._prepare_browser_source(file_path)
        self._update_browser_time_display()

    def on_browser_autoplay_toggled(self, checked: bool) -> None:
        self._browser_autoplay = checked

    def _prepare_browser_source(self, file_path: str) -> None:
        abs_path = os.path.abspath(file_path)
        current_source = self._browser_player.source().toLocalFile()
        if current_source and os.path.abspath(current_source) == abs_path:
            return
        self._browser_pending_playback_start = False
        self._browser_pending_start_ms = None
        self._browser_seek_target_ms = None
        self._browser_playback_token += 1
        self._browser_player.setSource(QUrl.fromLocalFile(file_path))

    def browser_play(self) -> None:
        if not self._browser_file_path or not os.path.isfile(self._browser_file_path):
            return
        if self._browser_player.source().isEmpty():
            self._start_browser_playback(self._browser_file_path)
            return
        if self._browser_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            return
        if self._browser_player.duration() > 0:
            pos = self._browser_player.position()
            duration = self._browser_player.duration()
            start_ms = self.browser_waveform.position
            if pos <= 0 or pos >= duration:
                start_ms = 0
                self.browser_waveform.set_position(0)
                self._browser_seek_target_ms = None
                self._browser_player.setPosition(0)
            elif start_ms > 0 and abs(pos - start_ms) > 50:
                self._browser_seek_target_ms = start_ms
                self._browser_player.setPosition(start_ms)
            else:
                self._browser_seek_target_ms = None
        self._apply_browser_output_volume(self._browser_playback_volume)
        self._browser_player.play()
        self._update_browser_time_display()

    def browser_pause(self) -> None:
        self._disarm_browser_hold()
        self._browser_player.pause()
        self._update_browser_time_display()

    def browser_stop(self) -> None:
        self._disarm_browser_hold()
        self._browser_player.stop()
        self.browser_waveform.set_position(0)
        self._apply_browser_output_volume(self._browser_playback_volume)
        self._update_browser_time_display()

    def seek_browser(self, position: int) -> None:
        if self._browser_player.source().isEmpty():
            return
        duration = self._browser_player.duration()
        if duration > 0:
            position = max(0, min(position, duration))
        self._browser_seek_target_ms = position if position > 0 else None
        self._browser_player.setPosition(position)
        self.browser_waveform.set_position(position)

    def rewind_browser_to_start(self) -> None:
        self.seek_browser(0)
        if self._browser_player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self._update_browser_time_display()

    def regenerate_browser_waveform(self, width: int) -> None:
        if self._browser_file_path and width > 0:
            self._request_browser_waveform(self._browser_file_path, width)

    def _request_browser_waveform(self, file_path: str, width: int | None = None) -> None:
        if not file_path:
            return
        if width is None:
            width = self.browser_waveform.width()
        if width <= 0:
            return
        if self._try_apply_cached_waveform(
            self.browser_waveform,
            file_path,
            width,
            False,
            store=False,
        ):
            return
        num_bars, start_ms, end_ms = self._waveform_load_params(
            self.browser_waveform,
            file_path,
            width,
            False,
        )
        self._browser_waveform_request_id = self.browser_waveform_loader.request(
            file_path,
            num_bars,
            start_ms=start_ms,
            end_ms=end_ms,
        )

    def _on_browser_waveform_ready(
        self,
        file_path: str,
        data: list,
        request_id: int,
        start_ms: int,
        end_ms: int,
    ) -> None:
        if request_id != self._browser_waveform_request_id:
            return
        if not self._browser_file_path:
            return
        if os.path.abspath(file_path) != os.path.abspath(self._browser_file_path):
            return
        # Browser preview is ephemeral — do not write waveform caches
        if start_ms > 0 or end_ms > start_ms:
            self.browser_waveform.set_waveform(
                data,
                map_start_ms=start_ms,
                map_end_ms=end_ms,
            )
        else:
            self.browser_waveform.set_waveform(data)

    def _start_browser_playback(self, file_path: str) -> None:
        self._browser_pending_playback_start = True
        self._browser_playback_token += 1
        self._browser_pending_playback_token = self._browser_playback_token
        start_ms = self.browser_waveform.position if self.browser_waveform.position > 0 else 0
        self._browser_pending_start_ms = start_ms
        self.browser_waveform.set_position(start_ms)
        self._apply_browser_output_volume(self._browser_playback_volume)
        current_source = self._browser_player.source().toLocalFile()
        if current_source and os.path.abspath(current_source) == os.path.abspath(file_path):
            self._try_begin_browser_playback()
            return
        self._browser_player.setSource(QUrl.fromLocalFile(file_path))

    def _try_begin_browser_playback(self) -> None:
        if not self._browser_pending_playback_start:
            return
        if self._browser_pending_playback_token != self._browser_playback_token:
            return
        if not self._browser_file_path:
            return
        source_path = self._browser_player.source().toLocalFile()
        if not source_path:
            return
        if os.path.abspath(source_path) != os.path.abspath(self._browser_file_path):
            return
        # Don't require duration > 0 here — some formats report duration later.
        # Media must be at least loaded/buffered so play() actually starts.
        if self._browser_player.mediaStatus() not in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.BufferingMedia,
        ):
            return

        duration = self._browser_player.duration()
        self._browser_pending_playback_start = False
        start_ms = self._browser_pending_start_ms or 0
        if duration > 0:
            start_ms = max(0, min(start_ms, duration))
            self.browser_waveform.set_duration(duration)
            self.browser_waveform.reset_timeline()
        self._browser_pending_start_ms = None
        self.browser_waveform.set_position(start_ms)
        if start_ms > 0:
            self._browser_seek_target_ms = start_ms
            self._browser_player.setPosition(start_ms)
        self._apply_browser_output_volume(self._browser_playback_volume)
        self._browser_player.play()
        self._update_browser_time_display()

    def _update_browser_time_display(self) -> None:
        duration = self._browser_player.duration()
        if duration <= 0:
            duration = self.browser_waveform.duration
        position = self.browser_waveform.position
        self.browser_timeline_start_label.setText(format_time_ms(position))
        self.browser_timeline_end_label.setText(format_time_ms(duration if duration > 0 else 0))

    def _on_browser_position_changed(self, position: int) -> None:
        if (
            self._browser_seek_target_ms is not None
            and self._browser_player.playbackState()
            == QMediaPlayer.PlaybackState.PlayingState
        ):
            if abs(position - self._browser_seek_target_ms) > 50:
                self._browser_player.setPosition(self._browser_seek_target_ms)
            else:
                self._browser_seek_target_ms = None

        if not self._is_window_resizing and not self.browser_waveform.is_scrubbing:
            self.browser_waveform.set_position(position)
        self._update_browser_time_display()

    def _on_browser_duration_changed(self, duration: int) -> None:
        if duration > 0:
            self.browser_waveform.set_duration(duration)
            self.browser_waveform.reset_timeline()
            # LoadedMedia can arrive before duration — retry pending autoplay here.
            self._try_begin_browser_playback()
        self._update_browser_time_display()

    def _on_browser_media_status_changed(self, status) -> None:
        if status in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.BufferingMedia,
        ):
            duration = self._browser_player.duration()
            if duration > 0:
                self.browser_waveform.set_duration(duration)
                self.browser_waveform.reset_timeline()
            self._try_begin_browser_playback()
            return
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._browser_player.setPosition(0)
            self.browser_waveform.set_position(0)
            self._update_browser_time_display()

    def _on_browser_playback_state_changed(self, state) -> None:
        self._update_playback_keep_awake()
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._apply_browser_output_volume(self._browser_playback_volume)

    def _fade_in_ms(self) -> int:
        return self.waveform.fade_in_ms

    def _fade_out_ms(self) -> int:
        return self.waveform.fade_out_ms

    def _range_start_ms(self) -> int:
        return self.waveform.range_start_ms

    def _range_end_ms(self) -> int:
        end = self.waveform.range_end_ms
        duration = self.player.duration()
        if end <= 0 and duration > 0:
            return duration
        return end

    def _space_fade_duration_ms(self) -> int:
        return self.fade_duration_spin.value()

    def _high_cut_q(self) -> float:
        if hasattr(self, "high_cut_q_spin") and self.high_cut_q_spin is not None:
            return float(self.high_cut_q_spin.value())
        return 0.707

    def _apply_fade_in(self) -> None:
        position = self.player.position()
        self._fade_out_started = False
        if (
            self._timeline_fades_enabled()
            and (self._fade_in_ms() > 0 or self._fade_out_ms() > 0)
        ):
            self._apply_timeline_volume(position)
        else:
            self.volume_fader.cancel()
            self._set_output_volume(self._playback_volume)

    def _volume_for_position(self, position: int) -> float:
        if not self._timeline_fades_enabled():
            return self._playback_volume
        start = self._range_start_ms()
        end = self._range_end_ms()
        fade_in = self._fade_in_ms()
        fade_out = self._fade_out_ms()

        if fade_in > 0 and position < start + fade_in:
            progress = (position - start) / fade_in
            return self._playback_volume * max(0.0, min(1.0, progress))
        if fade_out > 0 and position > end - fade_out:
            progress = (end - position) / fade_out
            return self._playback_volume * max(0.0, min(1.0, progress))
        return self._playback_volume

    def _apply_timeline_volume(self, position: int) -> None:
        if not self._timeline_fades_enabled():
            if (
                not self._crossfade_active
                and not self._high_cut_active
                and not self.volume_fader.is_active
                and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            ):
                self._set_output_volume(self._playback_volume)
            self._fade_out_started = False
            return
        if self._crossfade_active or self.volume_fader.is_active or self._high_cut_active:
            return
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return

        fade_in = self._fade_in_ms()
        fade_out = self._fade_out_ms()
        if fade_in <= 0 and fade_out <= 0:
            self._set_output_volume(self._playback_volume)
            self._fade_out_started = False
            return

        self.volume_fader.cancel()
        self._set_output_volume(self._volume_for_position(position))

        end = self._range_end_ms()
        self._fade_out_started = fade_out > 0 and position >= end - fade_out

    def _apply_fade_out(
        self,
        on_complete=None,
        *,
        use_spinbox: bool = False,
        duration_ms: int | None = None,
    ) -> None:
        fade_ms = duration_ms
        if fade_ms is None:
            fade_ms = self._space_fade_duration_ms() if use_spinbox else self._fade_out_ms()
        if fade_ms > 0 and (duration_ms is not None or use_spinbox or self._crossfade_active):
            self._set_output_volume(self._playback_volume)
        self.volume_fader.cancel()
        if fade_ms > 0:
            self.volume_fader.fade_to(0.0, fade_ms, on_complete)
        elif on_complete:
            on_complete()
        elif not self._is_crossfade_mode() and not self._is_high_cut_mode():
            self._set_output_volume(0.0)

    def _apply_high_cut_out(
        self,
        on_complete=None,
        *,
        duration_ms: int | None = None,
    ) -> None:
        """Close the active deck with a high-cut sweep, then run on_complete."""
        fade_ms = self._space_fade_duration_ms() if duration_ms is None else duration_ms
        self.volume_fader.cancel()
        self._set_output_volume(self._playback_volume)

        def after_cut():
            self.player.clear_high_cut_sweep()
            if on_complete:
                on_complete()

        if fade_ms > 0:
            self.player.start_high_cut_sweep(
                fade_ms,
                on_complete=after_cut,
                q=self._high_cut_q(),
            )
        else:
            after_cut()

    def _transition_fade_ms(self, space_triggered: bool, *, overlap: bool = False) -> int:
        if (
            space_triggered
            or overlap
            or self._is_crossfade_mode()
            or self._is_high_cut_mode()
        ):
            return self._space_fade_duration_ms()
        return self._fade_out_ms()

    def _fade_duration_ms(self) -> int:
        return self._fade_out_ms()

    def _is_playback_active(self) -> bool:
        return (
            self.player.playbackState() in (
                QMediaPlayer.PlaybackState.PlayingState,
                QMediaPlayer.PlaybackState.PausedState,
            )
            and self.player.source().isValid()
        )

    def _playback_start_ms(self) -> int:
        start_ms = self._range_start_ms()
        playhead_ms = self.waveform.position
        range_end = self._range_end_ms()
        if range_end > 0 and start_ms <= playhead_ms < range_end:
            return playhead_ms
        return start_ms

    def _media_ready_for_seek(self, player_idx: int | None = None) -> bool:
        idx = self._active_player_idx if player_idx is None else player_idx
        return self._players[idx].mediaStatus() in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
        )

    def _air_player_has_loaded_source(self, player_idx: int, abs_path: str) -> bool:
        source_path = self._players[player_idx].source().toLocalFile()
        if not source_path:
            return False
        if os.path.abspath(source_path) != abs_path:
            return False
        return self._players[player_idx].mediaStatus() in (
            QMediaPlayer.MediaStatus.LoadedMedia,
            QMediaPlayer.MediaStatus.BufferedMedia,
            QMediaPlayer.MediaStatus.LoadingMedia,
        )

    def _pending_source_matches(self, player_idx: int | None = None) -> bool:
        if not self._current_file_path:
            return False
        idx = self._active_player_idx if player_idx is None else player_idx
        source_path = self._players[idx].source().toLocalFile()
        if not source_path:
            return False
        return os.path.abspath(source_path) == os.path.abspath(self._current_file_path)

    def _cancel_pending_playback(self) -> None:
        self._pending_playback_start = False
        self._pending_start_ms = None
        self._seek_target_ms = None
        self._pending_playback_token = 0
        self._pending_playback_player_idx = None

    def _crossfade_fade_ms(self) -> int:
        return self._pending_transition_fade_ms or self._space_fade_duration_ms()

    def _start_playback_at(self, start_ms: int, player_idx: int | None = None) -> None:
        idx = self._active_player_idx if player_idx is None else player_idx
        media_player = self._players[idx]

        if self._crossfade_active and idx == self._crossfade_incoming_idx:
            self._active_player_idx = idx
            self._range_end_latched = False
            self.waveform.set_position(start_ms)
            self._seek_target_ms = start_ms if start_ms > 0 else None
            media_player.setPosition(start_ms)
            self._apply_player_volume(idx, 0.0)
            self._incoming_fader.sync_volume(0.0)
            media_player.play()
            self._commit_cued_mixer_scene()
            fade_ms = self._crossfade_fade_in_ms
            if fade_ms > 0:
                self._incoming_fader.fade_to(
                    self._playback_volume,
                    fade_ms,
                    on_complete=self._finish_crossfade,
                )
            else:
                self._apply_player_volume(idx, self._playback_volume)
                self._finish_crossfade()
            self._fade_out_started = False
            self._pending_transition_fade_ms = 0
            self._pending_playback_player_idx = None
            self._suppress_range_end = False
            self.update_time_display()
            return

        self._range_end_latched = False
        self.waveform.set_position(start_ms)
        self._seek_target_ms = start_ms if start_ms > 0 else None
        media_player.clear_high_cut_sweep()
        media_player.setPosition(start_ms)
        self._set_output_volume(self._playback_volume)
        media_player.play()
        self._commit_cued_mixer_scene()
        QTimer.singleShot(0, self._reapply_output_volume)
        self._fade_out_started = False
        self._apply_fade_in()
        self._pending_transition_fade_ms = 0
        self._pending_playback_player_idx = None
        self._suppress_range_end = False
        self.update_time_display()

    def _try_begin_pending_playback(self) -> None:
        pending_idx = self._pending_playback_player_idx
        if pending_idx is None:
            pending_idx = self._active_player_idx
        if not self._pending_playback_start or self._pending_start_ms is None:
            return
        if self._pending_playback_token != self._playback_token:
            return
        if (
            self._players[pending_idx].source().isEmpty()
            or not self._media_ready_for_seek(pending_idx)
            or not self._pending_source_matches(pending_idx)
        ):
            return

        start_ms = self._pending_start_ms
        self._pending_playback_start = False
        self._pending_start_ms = None
        self._start_playback_at(start_ms, player_idx=pending_idx)

    def _start_pending_playback(self, duration: int, player_idx: int) -> None:
        if not self._pending_playback_start or not self._current_file_path:
            return
        self.waveform.set_duration(duration)
        self._restore_timeline_state(self._current_file_path, duration)
        if self._pending_start_ms is None:
            self._pending_start_ms = self._range_start_ms()
        self.waveform.set_position(self._pending_start_ms)
        self._try_begin_pending_playback()

    def _resume_with_fade(self):
        self._video_duck_fade_active = False
        self._suppress_range_end = False
        if self._current_file_path and self.player.duration() > 0:
            self._restore_timeline_state(self._current_file_path, self.player.duration())
        start_ms = self._playback_start_ms()
        pos = self.player.position()
        range_end = self._range_end_ms()
        if pos < start_ms or (range_end > 0 and pos >= range_end):
            self.waveform.set_position(start_ms)
            self._seek_target_ms = start_ms if start_ms > 0 else None
            self.player.setPosition(start_ms)
        else:
            self._seek_target_ms = None
        self.player.play()
        self.update_track_info_playing()
        self._fade_out_started = False
        self._apply_fade_in()

    def pause_with_volume_fade(self) -> None:
        """Fade air to silence, then pause (video bed taking over)."""
        if self._video_duck_fade_active:
            return
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            self.pause()
            return

        fade_ms = self._space_fade_duration_ms()
        if fade_ms <= 0:
            self.pause()
            return

        if self._crossfade_active or self._high_cut_active:
            self._cancel_crossfade()
        if self._stop_fade_active:
            self._stop_fade_active = False
            self._queued_after_stop_fade = None
            self._stop_fade_path = None
            self._stop_fade_item = None
            self._stop_fade_playlist_num = None

        self._video_duck_fade_active = True
        self._suppress_range_end = True

        def finish_pause():
            if not self._video_duck_fade_active:
                return
            self._video_duck_fade_active = False
            self._suppress_range_end = False
            self.volume_fader.cancel()
            self.player.clear_high_cut_sweep()
            self.player.pause()
            self._set_output_volume(self._playback_volume)
            self.update_track_info_ready()

        self._apply_fade_out(finish_pause, duration_ms=fade_ms)

    def resume_with_volume_fade(self) -> None:
        """Unpause air by ramping volume from silence (video bed released the device)."""
        reversing = self._video_duck_fade_active and (
            self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )
        self._video_duck_fade_active = False
        self._suppress_range_end = False
        if self._current_file_path and self.player.duration() > 0:
            self._restore_timeline_state(self._current_file_path, self.player.duration())
        start_ms = self._playback_start_ms()
        pos = self.player.position()
        range_end = self._range_end_ms()
        if pos < start_ms or (range_end > 0 and pos >= range_end):
            self.waveform.set_position(start_ms)
            self._seek_target_ms = start_ms if start_ms > 0 else None
            self.player.setPosition(start_ms)
            pos = start_ms
        else:
            self._seek_target_ms = None
        target = self._volume_for_position(pos)
        fade_ms = self._space_fade_duration_ms()
        self._fade_out_started = False
        if reversing:
            self.update_track_info_playing()
            if fade_ms > 0:
                self.volume_fader.fade_to(target, fade_ms)
            else:
                self._set_output_volume(target)
            return
        self.volume_fader.cancel()
        self._set_output_volume(0.0)
        self.player.play()
        self.update_track_info_playing()
        if fade_ms > 0:
            self.volume_fader.fade_to(target, fade_ms)
        else:
            self._set_output_volume(target)

    def play_file(
        self,
        file_path,
        *,
        space_triggered: bool = False,
        preserve_range_latch: bool = False,
        start_ms: int | None = None,
        force_restart: bool = False,
        overlap: bool = False,
    ) -> bool:
        if not file_path or not os.path.isfile(file_path) or is_pdf_file(file_path):
            return False

        channel_id = self._resolve_target_channel_id(self.current_playing_item)
        if self._is_sample_channel(channel_id):
            item = self.current_playing_item
            playlist_num = self.current_playing_playlist
            started = self._play_file_on_aux(
                channel_id,
                file_path,
                item=item,
                playlist_num=playlist_num,
                start_ms=start_ms,
            )
            # A sample rides on top of the program. Put the on-air identity back
            # if this call temporarily pointed it at the sample.
            if item is not self._program_item:
                self.current_playing_item = self._program_item
                self.current_playing_playlist = self._program_playlist
            return started

        self._pending_program_channel_id = (
            channel_id if self._is_program_channel(channel_id) else MAIN_CHANNEL_ID
        )

        if self._queue_play_after_stop_fade(
            file_path,
            space_triggered=space_triggered,
            preserve_range_latch=preserve_range_latch,
            start_ms=start_ms,
            force_restart=force_restart,
            overlap=overlap,
        ):
            return True

        self._mix_bus.ensure_running()
        self._video_duck_fade_active = False
        self._pending_space_restart = None
        abs_path = os.path.abspath(file_path)
        if not preserve_range_latch:
            self._range_end_latched = False
        if self._displayed_track_path and self._displayed_track_path != abs_path:
            self._save_timeline_for_path(self._displayed_track_path)
        if self._current_file_path and os.path.abspath(self._current_file_path) != abs_path:
            self._save_timeline_for_path(self._current_file_path)

        current_abs = os.path.abspath(self._current_file_path) if self._current_file_path else None
        incoming_key = (
            self._adopt_item_settings(self.current_playing_item)
            if self.current_playing_item is not None
            else None
        )
        different_instance = bool(
            incoming_key
            and self._displayed_track_key
            and incoming_key != self._displayed_track_key
        )
        air_playing = (
            self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )
        if (
            not force_restart
            and current_abs == abs_path
            and air_playing
            and not different_instance
        ):
            return True
        switching_track = (
            air_playing
            and current_abs is not None
            and (current_abs != abs_path or force_restart or different_instance)
        )

        fade_ms = self._transition_fade_ms(space_triggered, overlap=overlap)
        self._pending_transition_fade_ms = fade_ms if switching_track else 0
        # Block EOF/range-end of the dying track from cancelling this takeover
        # (common when Space is pressed in the last ~0.5s).
        if switching_track:
            self._suppress_range_end = True
        self._cancel_crossfade()
        if switching_track:
            # _cancel_crossfade clears suppress; restore for this takeover.
            self._suppress_range_end = True
            self._pending_transition_fade_ms = fade_ms

        def begin_playback():
            self._remember_program_identity()
            self._assign_active_program_deck()
            self.volume_fader.cancel()
            self._cancel_pending_playback()
            other_idx = 1 - self._active_player_idx
            self._players[other_idx].stop()
            self._apply_player_volume(other_idx, 0.0)
            self._current_file_path = file_path
            self._fade_out_started = False
            self._playback_token += 1
            self._pending_playback_token = self._playback_token
            self._pending_playback_start = True
            self._pending_playback_player_idx = self._active_player_idx
            next_key = self._adopt_item_settings(self.current_playing_item)
            is_new_track = (
                self._displayed_track_key != next_key
                if self._displayed_track_key
                else self._displayed_track_path != abs_path
            )
            needs_waveform = is_new_track or not self.waveform.waveform_data
            self.waveform.reset_view()
            if is_new_track:
                self.waveform.set_waveform([])
            elif needs_waveform:
                self.waveform.set_waveform([])
            self._displayed_track_path = abs_path
            self._displayed_track_key = next_key
            self._prepare_timeline_for_path(file_path)
            self._update_file_properties(file_path)
            self._pending_start_ms = (
                start_ms if start_ms is not None else self._range_start_ms()
            )
            self.waveform.set_position(self._pending_start_ms)

            active = self._players[self._active_player_idx]
            current_src = active.source().toLocalFile()
            same_source = bool(
                current_src and os.path.abspath(current_src) == abs_path
            )
            # QMediaPlayer often ignores setSource(same URL); after Stop that
            # leaves _pending_playback_start stuck and silence until another Space.
            if force_restart and same_source and self._media_ready_for_seek(
                self._active_player_idx
            ):
                play_at = self._pending_start_ms
                self._pending_playback_start = False
                self._pending_start_ms = None
                self._apply_stems_to_player(active, file_path)
                self._start_playback_at(play_at, player_idx=self._active_player_idx)
                self.update_track_info_playing()
                if needs_waveform:
                    QTimer.singleShot(0, lambda path=file_path: self._request_waveform(path))
                self.update_time_display()
                self._update_timeline_labels()
                return

            if active.source().isValid():
                active.stop()
            if same_source:
                self._set_air_source(self._active_player_idx, None)
            self._set_air_source(self._active_player_idx, file_path)
            self.update_track_info_playing()
            if needs_waveform:
                QTimer.singleShot(0, lambda path=file_path: self._request_waveform(path))
            self.update_time_display()
            self._update_timeline_labels()

        if fade_ms > 0 and switching_track and not preserve_range_latch:
            if self._is_high_cut_mode():
                # High cut finishes first; next track starts clean (no fade-in).
                # Preload linked video now, but put it on Main when audio starts.
                self._cue_mixer_scene_for_item(self.current_playing_item, hold=True)
                self._apply_high_cut_out(begin_playback, duration_ms=fade_ms)
            elif self._is_crossfade_mode() or overlap:
                self._start_crossfade_transition(
                    file_path,
                    abs_path,
                    fade_ms,
                    start_ms=start_ms,
                )
            else:
                self._cue_mixer_scene_for_item(self.current_playing_item, hold=True)
                self._apply_fade_out(begin_playback, duration_ms=fade_ms)
        else:
            if switching_track or preserve_range_latch:
                if not self._crossfade_active and not self._high_cut_active:
                    self.volume_fader.cancel()
                    self._set_output_volume(self._playback_volume)
            begin_playback()
        return True

    def _step_selection_forward(self) -> bool:
        visible = self.get_visible_playlists()
        if not visible:
            return False

        if self.current_playing_playlist is None or self.current_playing_item is None:
            for playlist in visible:
                if playlist.count() > 0:
                    playlist.setCurrentRow(0)
                    self.current_playing_playlist = playlist.playlist_num
                    self.current_playing_item = playlist.item(0)
                    return True
            return False

        current_playlist = None
        current_visible_idx = -1
        for idx, playlist in enumerate(visible):
            if playlist.playlist_num == self.current_playing_playlist:
                current_playlist = playlist
                current_visible_idx = idx
                break
        if current_playlist is None:
            current_playlist = visible[0]
            current_visible_idx = 0

        # Advance from the playing item, not from the UI selection cursor.
        current_row = -1
        for row in range(current_playlist.count()):
            if current_playlist.item(row) is self.current_playing_item:
                current_row = row
                break
        if current_row < 0:
            current_row = max(0, current_playlist.currentRow())

        if current_row < current_playlist.count() - 1:
            new_row = current_row + 1
            current_playlist.setCurrentRow(new_row)
            self.current_playing_playlist = current_playlist.playlist_num
            self.current_playing_item = current_playlist.item(new_row)
            return True

        for idx in range(current_visible_idx + 1, len(visible)):
            next_playlist = visible[idx]
            if next_playlist.count() <= 0:
                continue
            next_playlist.setCurrentRow(0)
            self.current_playing_playlist = next_playlist.playlist_num
            self.current_playing_item = next_playlist.item(0)
            return True

        if self.playback_mode == "next" and current_playlist.count() > 0:
            current_playlist.setCurrentRow(0)
            self.current_playing_playlist = current_playlist.playlist_num
            self.current_playing_item = current_playlist.item(0)
            return True
        return False

    def _auto_advance_to_next_track(self) -> None:
        if not self._play_next_playable_track():
            self._range_end_latched = False
            self.stop(stop_samples=False)

    def _play_next_playable_track(self) -> bool:
        visible = self.get_visible_playlists()
        total_tracks = sum(playlist.count() for playlist in visible)
        if total_tracks == 0:
            return False

        for _ in range(total_tracks):
            if not self._step_selection_forward():
                return False
            if self.current_playing_playlist is None or self.current_playing_item is None:
                continue
            path = get_item_file_path(self.current_playing_item)
            if not path or not os.path.isfile(path):
                continue
            if self._is_sample_channel(
                self._resolve_target_channel_id(self.current_playing_item)
            ):
                continue
            # Fresh start: do not keep end-latch; force reload after EOF/pause.
            self._range_end_latched = False
            if self.play_file(path, force_restart=True, overlap=True):
                return True
        return False

    def advance_selection(self, *, from_playlist_num: int | None = None, from_item=None) -> bool:
        """Move the cue to the next row in the same playlist.

        On the last row, clear that playlist's selection instead of wrapping
        or jumping to another playlist. Returns True when selection was cleared.
        """
        visible = self.get_visible_playlists()
        if not visible:
            return False

        playlist = None
        row = -1
        if from_item is not None:
            widget = from_item.listWidget()
            if isinstance(widget, PlaylistWidget):
                playlist = widget
                for index in range(playlist.count()):
                    if playlist.item(index) is from_item:
                        row = index
                        break
        if playlist is None or row < 0:
            playlist_num, _item = self.get_selected_track()
            if from_playlist_num is not None and playlist is None:
                playlist_num = from_playlist_num
            if playlist_num is None:
                if visible[0].count() > 0:
                    visible[0].setCurrentRow(0)
                    self.last_selected_playlist = visible[0].playlist_num
                return False
            current_idx = self._visible_playlist_index(playlist_num)
            if current_idx < 0:
                current_idx = 0
            playlist = visible[current_idx]
            row = playlist.currentRow()

        if row < playlist.count() - 1:
            playlist.setCurrentRow(row + 1)
            self.last_selected_playlist = playlist.playlist_num
            return False

        if playlist.count() > 0 and row >= playlist.count() - 1:
            playlist.clearSelection()
            playlist.setCurrentRow(-1)
            self.last_selected_playlist = playlist.playlist_num
            return True
        return False

    def update_ready_for_selection(self):
        playlist_num, item = self.get_selected_track()
        if item:
            file_path = get_item_file_path(item)
            name = self.get_track_display_name(item, file_path)
            self.track_info.setText(name)
        else:
            self.track_info.setText("No track selected")

    def _arm_space_restart_from_air(self) -> None:
        """Remember the air track so the next Space can restart it after Stop/Escape."""
        path = self._current_file_path
        item = self.current_playing_item
        playlist_num = self.current_playing_playlist
        if (
            not path
            or not item
            or playlist_num is None
            or not os.path.isfile(path)
        ):
            return
        if not self._is_playback_active() and not self.player.source().isValid():
            return
        self._pending_space_restart = {
            "path": path,
            "item": item,
            "playlist_num": playlist_num,
        }

    def _restart_pending_air_track(self) -> bool:
        target = self._pending_space_restart
        self._pending_space_restart = None
        if not target:
            return False
        path = target.get("path")
        item = target.get("item")
        playlist_num = target.get("playlist_num")
        if not path or not item or playlist_num is None or not os.path.isfile(path):
            return False

        # Abort an in-progress stop fade so Space can restart the same track.
        self._stop_fade_active = False
        self._queued_after_stop_fade = None
        self._stop_fade_path = None
        self._stop_fade_item = None
        self._stop_fade_playlist_num = None
        if self._crossfade_active or self._high_cut_active:
            self._cancel_crossfade()
        self.volume_fader.cancel()
        self.player.clear_high_cut_sweep()
        self._range_end_latched = False
        self._suppress_range_end = False
        self._pending_transition_fade_ms = 0
        self._fade_out_started = False
        self.player.stop()
        self._set_output_volume(self._playback_volume)

        self.current_playing_playlist = playlist_num
        self.current_playing_item = item
        return self.play_file(path, force_restart=True)

    def _preview_differs_from_track(self, path: str | None, item=None) -> bool:
        """True if preview/selection is a different playable track than path/item."""
        if self._preview_file_path and self._preview_item and os.path.isfile(
            self._preview_file_path
        ):
            preview_path = os.path.abspath(self._preview_file_path)
            if path and preview_path != os.path.abspath(path):
                return True
            if item is not None and self._preview_item is not item:
                return True
            return False

        _playlist_num, selected = self.get_selected_track()
        if selected is None:
            return False
        selected_path = get_item_file_path(selected)
        if not selected_path or not os.path.isfile(selected_path):
            return False
        if path and os.path.abspath(selected_path) != os.path.abspath(path):
            return True
        if item is not None and selected is not item:
            return True
        return False

    def _should_consume_space_restart(self) -> bool:
        """Restart the stopped air track only if that same track is still selected."""
        pending = self._pending_space_restart
        if not pending or not pending.get("path"):
            return False
        # Another selected/preview track must go to air, even if it was
        # already chosen before Escape/Stop (e.g. advance-on-space).
        if self._preview_differs_from_track(pending.get("path"), pending.get("item")):
            return False
        return True

    def handle_space(self):
        if self._script_space_step and self._step_script_on_space():
            return
        advance_on = self.space_advances_checkbox.isChecked()
        # With ADVANCE, Space must move to the next cue. Restarting the
        # stopped air track here skipped that step whenever the cue had not
        # moved yet.
        if not advance_on and self._should_consume_space_restart():
            if self._restart_pending_air_track():
                return
        else:
            self._pending_space_restart = None

        playlist_num, item = self.get_selected_track()
        if (
            advance_on
            and self._preview_item is not None
            and self._preview_item is self.current_playing_item
        ):
            cleared = self.advance_selection(
                from_playlist_num=self._preview_playlist_num,
                from_item=self._preview_item,
            )
            if cleared:
                return
            playlist_num, item = self.get_selected_track()
            if item is not None:
                self.load_preview_track(playlist_num, item)

        preview_ready = (
            self._preview_file_path
            and self._preview_item
            and os.path.isfile(self._preview_file_path)
        )
        preview_is_document = preview_ready and (
            is_item_document(self._preview_item)
            or is_pdf_file(self._preview_file_path)
        )

        if preview_ready:
            cue_item = self._preview_item
            cue_playlist_num = self._preview_playlist_num
            if preview_is_document:
                self._show_playlist_document(cue_item)
            else:
                self.take_preview_to_air(space_triggered=True)
            if advance_on:
                cleared = self.advance_selection(
                    from_playlist_num=cue_playlist_num,
                    from_item=cue_item,
                )
                if not cleared:
                    playlist_num, item = self.get_selected_track()
                    if item:
                        self.load_preview_track(playlist_num, item)
            return

        is_playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        is_same_track = (
            item is not None
            and self.current_playing_item is item
            and self.current_playing_playlist == playlist_num
        )

        if is_playing and is_same_track and not advance_on:
            return

        if advance_on:
            if item is not None and item is self.current_playing_item:
                cleared = self.advance_selection(
                    from_playlist_num=playlist_num,
                    from_item=item,
                )
                if cleared:
                    return
                playlist_num, item = self.get_selected_track()
            if playlist_num is None:
                visible = self.get_visible_playlists()
                if visible and visible[0].count() > 0:
                    visible[0].setCurrentRow(0)
                    self.last_selected_playlist = visible[0].playlist_num
                    playlist_num = visible[0].playlist_num
                    item = visible[0].currentItem()
                else:
                    return
            taken_item = item
            taken_playlist_num = playlist_num
            if item:
                self.load_preview_track(playlist_num, item)
            self.take_preview_to_air(space_triggered=True)
            cleared = self.advance_selection(
                from_playlist_num=taken_playlist_num,
                from_item=taken_item,
            )
            if not cleared:
                playlist_num, item = self.get_selected_track()
                if item:
                    self.load_preview_track(playlist_num, item)
            return

        if playlist_num and item and not is_same_track:
            self.load_preview_track(playlist_num, item)
            self.take_preview_to_air(space_triggered=True)
            return

        if self.player.source().isValid():
            self._resume_with_fade()
        elif playlist_num and item:
            self.load_preview_track(playlist_num, item)
            self.take_preview_to_air(space_triggered=True)
        else:
            for playlist in self.get_visible_playlists():
                if playlist.count() > 0:
                    playlist.setCurrentRow(0)
                    item = playlist.currentItem()
                    self.load_preview_track(playlist.playlist_num, item)
                    self.take_preview_to_air(space_triggered=True)
                    return

    def toggle_play(self):
        if self._crossfade_active or self._high_cut_active:
            self._cancel_crossfade()
        if self._stop_fade_active:
            if self._preview_differs_from_track(
                self._stop_fade_path or self._current_file_path,
                self._stop_fade_item or self.current_playing_item,
            ):
                self._pending_space_restart = None
                if self._preview_file_path and self._preview_item:
                    self.take_preview_to_air()
                    return
                playlist_num, item = self.get_selected_track()
                if playlist_num and item:
                    self.load_preview_track(playlist_num, item)
                    self.take_preview_to_air()
            return
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._video_duck_fade_active = False
            self._suppress_range_end = False
            self.volume_fader.cancel()
            self._set_output_volume(self._playback_volume)
            self.player.pause()
            self.update_track_info_ready()
            return
        if (
            self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState
            and self._preview_differs_from_track(
                self._current_file_path,
                self.current_playing_item,
            )
        ):
            self._pending_space_restart = None
            if self._preview_file_path and self._preview_item:
                self.take_preview_to_air()
                return
            playlist_num, item = self.get_selected_track()
            if playlist_num and item:
                self.load_preview_track(playlist_num, item)
                self.take_preview_to_air()
                return
        if self.player.source().isValid():
            self._resume_with_fade()

    def _disarm_preview_hold(self) -> None:
        hold = getattr(self, "_audio_hold", None)
        if hold is not None:
            hold["preview"] = False

    def _disarm_browser_hold(self) -> None:
        hold = getattr(self, "_audio_hold", None)
        if hold is not None:
            hold["browser"] = False

    def _ui_audio_blocked(self) -> bool:
        app = QApplication.instance()
        if app is not None and app.applicationState() != Qt.ApplicationState.ApplicationActive:
            return True
        if self.windowState() & Qt.WindowState.WindowMinimized:
            return True
        script = getattr(self, "_script_window", None)
        if script is not None and (script.windowState() & Qt.WindowState.WindowMinimized):
            return True
        return False

    def _is_media_playing(self, player) -> bool:
        if player is None:
            return False
        try:
            return player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        except Exception:
            return False

    def _any_pcm_playing(self) -> bool:
        for player in getattr(self, "_players", ()):
            if self._is_media_playing(player):
                return True
        for player in getattr(self, "_aux_players", {}).values():
            if self._is_media_playing(player):
                return True
        for player in self._aux_tail_players():
            if self._is_media_playing(player):
                return True
        return False

    def _update_playback_keep_awake(self) -> None:
        keep = getattr(self, "_keep_awake", None)
        if keep is None:
            return
        playing = (
            self._any_pcm_playing()
            or self._is_media_playing(getattr(self, "_preview_player", None))
            or self._is_media_playing(getattr(self, "_browser_player", None))
        )
        keep.set_playing(playing)

    def _nudge_live_audio(self) -> None:
        if not self._any_pcm_playing():
            return
        nudge = getattr(getattr(self, "_mix_bus", None), "nudge", None)
        if callable(nudge):
            nudge()

    def _on_playback_occlusion(self, *_args) -> None:
        if getattr(self, "_shutting_down", False):
            return
        if not hasattr(self, "_audio_keep_timer"):
            return
        self._update_playback_keep_awake()
        if not self._ui_audio_blocked():
            timer = getattr(self, "_audio_keep_timer", None)
            if timer is not None:
                timer.stop()
            self._audio_hold = None
            self._nudge_live_audio()
            return
        if self._audio_hold is None:
            self._audio_hold = {
                "preview": self._is_media_playing(getattr(self, "_preview_player", None)),
                "browser": self._is_media_playing(getattr(self, "_browser_player", None)),
            }
        timer = getattr(self, "_audio_keep_timer", None)
        if timer is not None and not timer.isActive():
            timer.start()
        self._keep_audio_alive()

    def _keep_audio_alive(self) -> None:
        if getattr(self, "_shutting_down", False):
            self._audio_keep_timer.stop()
            return
        self._update_playback_keep_awake()
        if not self._ui_audio_blocked():
            self._audio_keep_timer.stop()
            self._audio_hold = None
            self._nudge_live_audio()
            return
        self._nudge_live_audio()
        hold = self._audio_hold
        if not hold:
            return
        preview = getattr(self, "_preview_player", None)
        browser = getattr(self, "_browser_player", None)
        if hold.get("preview") and preview is not None and not self._is_media_playing(preview):
            preview.play()
        if hold.get("browser") and browser is not None and not self._is_media_playing(browser):
            browser.play()

    def pause(self):
        if self._crossfade_active or self._high_cut_active:
            self._cancel_crossfade()
        self._video_duck_fade_active = False
        if self._stop_fade_active:
            self._stop_fade_active = False
            self._queued_after_stop_fade = None
            self._stop_fade_path = None
            self._stop_fade_item = None
            self._stop_fade_playlist_num = None
        self.volume_fader.cancel()
        self.player.clear_high_cut_sweep()
        self._set_output_volume(self._playback_volume)
        self.player.pause()
        self.update_track_info_ready()

    def stop(self, *, stop_samples: bool = True):
        if self._stop_fade_active:
            # Second Stop cancels a queued next track but keeps the fade-out.
            self._clear_queued_after_stop_fade(restore_air_identity=True)
            return

        self._arm_space_restart_from_air()
        self._video_duck_fade_active = False
        if self._crossfade_active or self._high_cut_active:
            self._cancel_crossfade()
        fade_ms = self._space_fade_duration_ms()
        is_active = self._is_playback_active()

        def finish_stop():
            queued = self._queued_after_stop_fade
            self._stop_fade_active = False
            self._stop_fade_path = None
            self._stop_fade_item = None
            self._stop_fade_playlist_num = None
            self._queued_after_stop_fade = None
            self.volume_fader.cancel()
            self.player.clear_high_cut_sweep()
            self._range_end_latched = False
            self._suppress_range_end = False
            self._pending_transition_fade_ms = 0
            self.player.stop()
            if stop_samples:
                self._stop_all_aux_channels()
            self._set_output_volume(self._playback_volume)
            self._fade_out_started = False
            self._clear_air_spectrum()
            if queued:
                self._start_queued_after_stop_fade(queued)
                return
            self.update_track_info_ready()
            self.update_time_display()

        if fade_ms > 0 and is_active:
            self._stop_fade_active = True
            self._stop_fade_path = (
                os.path.abspath(self._current_file_path)
                if self._current_file_path
                else None
            )
            self._stop_fade_item = self.current_playing_item
            self._stop_fade_playlist_num = self.current_playing_playlist
            self._suppress_range_end = True
            if self._is_high_cut_mode():
                self._apply_high_cut_out(finish_stop, duration_ms=fade_ms)
            else:
                self._apply_fade_out(finish_stop, use_spinbox=True)
        else:
            finish_stop()

    def _queue_play_after_stop_fade(
        self,
        file_path: str,
        *,
        space_triggered: bool = False,
        preserve_range_latch: bool = False,
        start_ms: int | None = None,
        force_restart: bool = False,
        overlap: bool = False,
    ) -> bool:
        """Hold a next-track start until Stop fade-out / high-cut finishes."""
        if not self._stop_fade_active:
            return False
        transition_running = self.volume_fader.is_active or self.player.is_high_cut_active()
        if not transition_running:
            self._stop_fade_active = False
            return False
        fading = self._stop_fade_path
        if fading and os.path.abspath(file_path) == fading:
            return False
        self._queued_after_stop_fade = {
            "file_path": file_path,
            "space_triggered": space_triggered,
            "preserve_range_latch": preserve_range_latch,
            "start_ms": start_ms,
            "force_restart": force_restart,
            "overlap": overlap,
            "playlist_num": self.current_playing_playlist,
            "item": self.current_playing_item,
        }
        return True

    def _clear_queued_after_stop_fade(self, *, restore_air_identity: bool = False) -> None:
        queued = self._queued_after_stop_fade
        self._queued_after_stop_fade = None
        if not restore_air_identity or not queued:
            return
        if self._stop_fade_playlist_num is not None:
            self.current_playing_playlist = self._stop_fade_playlist_num
        if self._stop_fade_item is not None:
            self.current_playing_item = self._stop_fade_item

    def _start_queued_after_stop_fade(self, queued: dict) -> None:
        playlist_num = queued.get("playlist_num")
        item = queued.get("item")
        if playlist_num is not None:
            self.current_playing_playlist = playlist_num
        if item is not None:
            self.current_playing_item = item
        self.play_file(
            queued["file_path"],
            space_triggered=bool(queued.get("space_triggered")),
            preserve_range_latch=bool(queued.get("preserve_range_latch")),
            start_ms=queued.get("start_ms"),
            force_restart=bool(queued.get("force_restart", True)),
            overlap=bool(queued.get("overlap")),
        )

    def _visible_playlist_index(self, playlist_num: int) -> int:
        for i, playlist in enumerate(self.get_visible_playlists()):
            if playlist.playlist_num == playlist_num:
                return i
        return -1

    def _playlist_index(self, playlist_num: int) -> int:
        return self._visible_playlist_index(playlist_num)

    def next_track(self):
        visible = self.get_visible_playlists()
        total_tracks = sum(playlist.count() for playlist in visible)
        for _ in range(max(1, total_tracks)):
            if not self._step_selection_forward():
                return
            path = get_item_file_path(self.current_playing_item)
            if not path or not os.path.isfile(path):
                continue
            if self.play_file(path, force_restart=True):
                return

    def previous_track(self):
        visible = self.get_visible_playlists()
        if not visible:
            return

        if self.current_playing_playlist is None:
            if visible[0].count() > 0:
                visible[0].setCurrentRow(0)
                self.play_selected(visible[0].playlist_num)
            return

        current_idx = self._visible_playlist_index(self.current_playing_playlist)
        if current_idx < 0:
            current_idx = 0

        current_playlist = visible[current_idx]
        current_row = current_playlist.currentRow()

        if current_row > 0:
            current_playlist.setCurrentRow(current_row - 1)
            self.play_selected(current_playlist.playlist_num)
        elif current_idx > 0 and visible[current_idx - 1].count() > 0:
            prev_playlist = visible[current_idx - 1]
            prev_playlist.setCurrentRow(prev_playlist.count() - 1)
            self.play_selected(prev_playlist.playlist_num)

    def seek(self, position):
        if self._crossfade_active:
            self._cancel_crossfade()
        self._range_end_latched = False
        duration = self.player.duration()
        if duration <= 0:
            return
        start_ms = self._range_start_ms()
        end_ms = self._range_end_ms()
        position = max(start_ms, min(position, end_ms))
        if position >= 0 and position <= duration:
            self.player.setPosition(position)
            self.waveform.set_position(position)
            self._fade_out_started = False
            if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._apply_timeline_volume(position)
            else:
                self.volume_fader.cancel()
                if self._timeline_fades_enabled() and (
                    self._fade_in_ms() > 0 or self._fade_out_ms() > 0
                ):
                    self._set_output_volume(self._volume_for_position(position))
                else:
                    self._set_output_volume(self._playback_volume)
            self.update_time_display()

    def scrub_release_air(self, position: int) -> None:
        """Seek air to the compact-deck playhead and start playback."""
        if not self.player.source().isValid():
            return
        duration = self.player.duration()
        if duration <= 0:
            return
        start_ms = self._range_start_ms()
        end_ms = self._range_end_ms()
        position = max(start_ms, min(int(position), end_ms if end_ms > 0 else duration))
        self._video_duck_fade_active = False
        self._suppress_range_end = False
        self._range_end_latched = False
        self._fade_out_started = False
        play_at = getattr(self.player, "play_at", None)
        if callable(play_at):
            play_at(position)
        else:
            self.player.setPosition(position)
            if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                self.player.play()
        self.waveform.set_position(position)
        self.update_track_info_playing()
        self._apply_fade_in()
        self.update_time_display()

    def _should_ignore_range_end(self) -> bool:
        """True while a track takeover / crossfade must not be interrupted by EOF."""
        return bool(
            self._suppress_range_end
            or self._stop_fade_active
            or self._crossfade_active
            or self._high_cut_active
            or self._pending_playback_start
            or self._handling_range_end
            or self._range_end_latched
        )

    def _handle_range_end(self) -> None:
        if self._should_ignore_range_end():
            return
        self._handling_range_end = True
        try:
            self.volume_fader.cancel()

            if self.playback_mode == "loop":
                self._range_end_latched = False
                self._fade_out_started = False
                start_ms = self._range_start_ms()
                self.waveform.set_position(start_ms)
                self.player.setPosition(start_ms)
                self.player.play()
                self._apply_fade_in()
            elif self.playback_mode == "next":
                if self._current_file_path:
                    self._save_timeline_for_path(self._current_file_path)
                self._range_end_latched = True
                QTimer.singleShot(0, self._auto_advance_to_next_track)
            else:
                self._range_end_latched = True
                self.stop(stop_samples=False)
        finally:
            self._handling_range_end = False

    def _check_fade_out_and_range(self, position: int) -> None:
        if self._should_ignore_range_end():
            return

        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._apply_timeline_volume(position)

        range_end = self._range_end_ms()
        if range_end <= 0:
            return
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return

        # NEXT: fade out inside the last FADE ms, start the next track at
        # range_end. An early start cuts files whose OUT is the file EOF.
        if self.playback_mode == "next":
            fade_ms = self._space_fade_duration_ms()
            start_ms = self._range_start_ms()
            span = max(0, range_end - start_ms)
            lead = min(fade_ms, max(0, span - 50)) if fade_ms > 0 else 0
            if lead > 0 and position >= range_end - lead:
                if (
                    not self._fade_out_started
                    and not self.volume_fader.is_active
                    and not self._crossfade_active
                    and not self._high_cut_active
                    and not self._stop_fade_active
                    and not self._video_duck_fade_active
                ):
                    self._apply_fade_out(use_spinbox=True, duration_ms=lead)
                    self._fade_out_started = True
            if position >= range_end:
                self._handle_range_end()
            return

        if position >= range_end:
            self._handle_range_end()

    def update_time_display(self, *_args):
        duration = self.player.duration()
        position = self.player.position()

        if duration <= 0:
            self.time_duration_label.setText("--:--")
            self.time_large_label.setText("--:--")
            self.timeline_start_label.setText("0:00")
            self.timeline_end_label.setText("0:00")
            return

        self.time_duration_label.setText(format_time_ms(duration))

        if self._time_display_mode == "remaining":
            current_ms = max(0, duration - position)
            self.time_large_label.setText(f"-{format_time_ms(current_ms)}")
        else:
            self.time_large_label.setText(format_time_ms(position))

        self.timeline_start_label.setText(format_time_ms(self._range_start_ms()))
        self.timeline_end_label.setText(format_time_ms(duration))

    def _update_timeline_labels(self) -> None:
        duration = self.player.duration()
        if duration > 0:
            self.timeline_end_label.setText(format_time_ms(duration))

    def position_changed(self, position):
        if (
            self._seek_target_ms is not None
            and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        ):
            if abs(position - self._seek_target_ms) > 50:
                self.player.setPosition(self._seek_target_ms)
            else:
                self._seek_target_ms = None

        if not self._is_window_resizing and not self.waveform.is_scrubbing:
            self.waveform.set_position(position)
        self._check_fade_out_and_range(position)
        self.update_time_display()
        self._sync_spectrum_playback()

    def duration_changed(self, duration):
        if duration <= 0 and self._pending_playback_start:
            return
        self.waveform.set_duration(duration)
        if self._current_file_path and duration > 0 and not self._pending_playback_start:
            self._restore_timeline_state(self._current_file_path, duration)
        if self.current_playing_item and duration > 0:
            set_item_duration(self.current_playing_item, duration)
            for playlist in self.playlists:
                playlist.viewport().update()
                self.refresh_playlist_footer(playlist)
        self.update_time_display()

    def update_position(self):
        for media_player in self._players:
            media_player.advance_high_cut_sweep()
        if self._crossfade_active:
            self._outgoing_fader.advance()
            self._incoming_fader.advance()
            if (
                self._crossfade_incoming_ready_to_play
                and self._pending_playback_start
                and self._crossfade_incoming_idx is not None
                and self._players[self._crossfade_incoming_idx].playbackState()
                != QMediaPlayer.PlaybackState.PlayingState
            ):
                self._try_begin_pending_playback()
        else:
            self.volume_fader.advance()
        self._preview_volume_fader.advance()
        for entry in list(getattr(self, "_aux_fade_tails", ())):
            fader = entry.get("fader")
            if fader is not None:
                fader.advance()
        if self._preview_player.duration() > 0 and not self._is_window_resizing:
            preview_position = self._preview_player.position()
            if (
                self._preview_seek_target_ms is not None
                and self._preview_player.playbackState()
                == QMediaPlayer.PlaybackState.PlayingState
            ):
                if abs(preview_position - self._preview_seek_target_ms) > 50:
                    self._preview_player.setPosition(self._preview_seek_target_ms)
                else:
                    self._preview_seek_target_ms = None
            if not self.preview_waveform.is_scrubbing:
                self.preview_waveform.set_position(preview_position)
            self._check_preview_fade_out_and_range(preview_position)
            self._update_preview_time_display()
        if self._is_incoming_crossfade_loading():
            return
        if self.player.duration() > 0 and not self._is_window_resizing:
            position = self.player.position()
            if (
                self._seek_target_ms is not None
                and self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            ):
                if abs(position - self._seek_target_ms) > 50:
                    self.player.setPosition(self._seek_target_ms)
                else:
                    self._seek_target_ms = None
            if not self.waveform.is_scrubbing:
                self.waveform.set_position(position)
            self._check_fade_out_and_range(position)
            self.update_time_display()
        if self._aux_channel_meta and not self._is_window_resizing:
            self._tick_aux_timelines()
            self._sweep_finished_aux_overlays()
            if self._aux_channel_meta:
                self._refresh_aux_playlist_overlays(relayout=False)
        if not self._is_window_resizing:
            self._sync_mixer_transport()

    def _on_player_playback_state_changed(self, player_idx: int, state) -> None:
        self._update_playback_keep_awake()
        if player_idx != self._active_player_idx:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._reapply_output_volume()
        self._sync_spectrum_playback()

    def _on_player_position_changed(self, player_idx: int, position: int) -> None:
        if self._is_incoming_crossfade_loading() and player_idx == self._crossfade_outgoing_idx:
            return
        if player_idx != self._active_player_idx:
            return
        self.position_changed(position)

    def _on_player_duration_changed(self, player_idx: int, duration: int) -> None:
        if player_idx != self._active_player_idx:
            pending_idx = self._pending_playback_player_idx
            if not (self._pending_playback_start and pending_idx == player_idx):
                return
        self.duration_changed(duration)

    def _on_player_media_status_changed(self, player_idx: int, status) -> None:
        if (
            self._crossfade_active
            and player_idx == self._crossfade_incoming_idx
            and self._pending_playback_start
            and status in (
                QMediaPlayer.MediaStatus.LoadedMedia,
                QMediaPlayer.MediaStatus.BufferedMedia,
            )
        ):
            duration = self._players[player_idx].duration()
            if duration > 0:
                self._prepare_incoming_crossfade_media(duration)
            if self._crossfade_incoming_ready_to_play:
                self._try_begin_pending_playback()
            return

        pending_idx = self._pending_playback_player_idx
        if pending_idx is None:
            pending_idx = self._active_player_idx

        if (
            status in (
                QMediaPlayer.MediaStatus.LoadedMedia,
                QMediaPlayer.MediaStatus.BufferedMedia,
            )
            and self._pending_playback_start
            and player_idx == pending_idx
        ):
            duration = self._players[player_idx].duration()
            if duration > 0:
                self._start_pending_playback(duration, player_idx)
                if player_idx == self._active_player_idx:
                    self._reapply_output_volume()
            else:
                self._try_begin_pending_playback()
            return

        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            if self._crossfade_active and player_idx == self._crossfade_outgoing_idx:
                return
            if player_idx != self._active_player_idx:
                return
            # Range-end handler already advanced / looped — avoid double NEXT skip.
            # Also ignore EOF while Space takeover fade/crossfade is in flight.
            if self._should_ignore_range_end():
                return
            if self.playback_mode == "next":
                if self._current_file_path:
                    self._save_timeline_for_path(self._current_file_path)
                self._range_end_latched = True
                QTimer.singleShot(0, self._auto_advance_to_next_track)
            elif self.playback_mode == "loop":
                self._fade_out_started = False
                start_ms = self._range_start_ms()
                self.waveform.set_position(start_ms)
                self.player.setPosition(start_ms)
                self.player.play()
                self._apply_fade_in()

    def closeEvent(self, event):
        self._shutting_down = True
        self._audio_keep_timer.stop()
        self._keep_awake.set_playing(False)
        self._save_eq_for_bound_path()
        self._cancel_crossfade()
        self._res_waveform_timer.stop()
        self.timer.stop()
        self._resize_finish_timer.stop()
        self.volume_fader.cancel()
        self._outgoing_fader.cancel()
        self._incoming_fader.cancel()
        self._preview_volume_fader.cancel()
        for media_player in self._players:
            media_player.stop()
        self._preview_player.stop()
        self._browser_player.stop()
        self._save_current_timeline_state()
        # Capture splitter widths before widgets tear down / hide.
        self._capture_playlist_mixer_splitter_sizes()
        self._capture_mixer_main_splitter_sizes()
        if hasattr(self, "_remote"):
            self._remote.shutdown()
        if hasattr(self, "_midi"):
            self._midi.shutdown()
        self.waveform_loader.shutdown()
        self.preview_waveform_loader.shutdown()
        self.browser_waveform_loader.shutdown()
        if self._spectrum_timer is not None:
            self._spectrum_timer.stop()
        if hasattr(self, "video_mixer") and self.video_mixer is not None:
            self.video_mixer.shutdown()
        if hasattr(self, "file_browser"):
            self.file_browser.project_manager.shutdown()
        self.save_project(wait=True)
        self.project.shutdown_writer()
        self.save_config(wait=True)
        event.accept()
        super().closeEvent(event)
