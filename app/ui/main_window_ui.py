"""Разметка главного окна — Figma Music Player WPF."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt
from PyQt6.QtWidgets import (
    QButtonGroup,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.constants import MAX_PLAYLISTS, FADE_PRESETS_MS, FADE_PRESET_SHORTCUTS, fade_preset_label
from app.ui.icon_loader import icon_size, load_icon
from app.ui.tokens import get_token_int
from app.ui.widgets.flow_layout import FlowFrame, FlowLayout
from app.ui.widgets.section_header import SectionHeader
from app.ui.widgets.segment_button import SegmentButtonGroup
from app.ui.widgets.square_checkbox import SquareCheckBox
from app.ui.widgets.value_stepper import ValueStepper
from app.ui.widgets.float_value_stepper import FloatValueStepper
from app.widgets.audio_fx_window import FloatPanelWindow
from app.widgets.audio_waveform import AudioWaveform
from app.widgets.audio_mixer_panel import AudioMixerPanel
from app.widgets.playlist_widget import PlaylistWidget
from app.eq_dsp import HIGH_CUT_Q_DEFAULT, HIGH_CUT_Q_MAX, HIGH_CUT_Q_MIN

if TYPE_CHECKING:
    from app.player import AudioPlayer


class _TrackTitleLabel(QLabel):
    """Single-line track name: elides instead of wrapping and shifting layout."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self._full = text
        self.setObjectName("previewTrackInfo")
        self.setWordWrap(False)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self._pin_height()

    def setText(self, text: str) -> None:
        self._full = text or ""
        self.setToolTip(self._full if self._full else "")
        self._apply_elide()

    def text(self) -> str:
        return self._full

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._apply_elide()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        self._pin_height()
        self._apply_elide()

    def _pin_height(self) -> None:
        self.ensurePolished()
        self.setFixedHeight(self.fontMetrics().height() + 2)

    def _apply_elide(self) -> None:
        width = max(0, self.width() - 2)
        elided = self.fontMetrics().elidedText(
            self._full, Qt.TextElideMode.ElideRight, width
        )
        super().setText(elided)


class MainWindowUi:
    """Создаёт виджеты и layout'ы, привязывает их к окну-плееру."""

    def setup_ui(self, window: AudioPlayer) -> None:
        """Корневой layout: файловый браузер | аудио-UI | Video Mixer."""
        central = QWidget()
        central.setObjectName("centralWidget")
        window.setCentralWidget(central)
        root = QHBoxLayout(central)
        root.setContentsMargins(11, 12, 11, 12)
        root.setSpacing(6)

        from app.widgets.file_browser import FileBrowserPanel

        audio = QWidget()
        audio.setObjectName("audioColumn")
        audio_layout = QVBoxLayout(audio)
        audio_layout.setContentsMargins(0, 0, 0, 0)
        audio_layout.setSpacing(0)
        window.control_panel_section = self._build_control_panel(window)
        window.playlist_section = self._build_playlists(window)

        from app.widgets.file_properties_panel import (
            FilePropertiesPanel,
            PreviewPropertiesPanel,
        )

        window.file_properties_panel = FilePropertiesPanel(window)
        window.file_properties_panel.eqChanged.connect(window._on_eq_changed)
        window.file_properties_panel.stemSelectionChanged.connect(
            window._on_stem_selection_changed
        )
        window.file_properties_panel.stemGainChanged.connect(
            window._on_stem_gain_changed
        )

        window.preview_properties_panel = PreviewPropertiesPanel(window)

        window.timeline_section = self._build_timeline(window)

        # Control → ON AIR → PREVIEW. Equalizer opens in its own window;
        # mixer sits in the playlist row (where the second column used to be).
        left_stack = QWidget()
        left_stack.setObjectName("audioLeftStack")
        left_stack.setMinimumWidth(96)
        left_stack.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred
        )
        left_stack_layout = QVBoxLayout(left_stack)
        left_stack_layout.setContentsMargins(0, 0, 0, 0)
        left_stack_layout.setSpacing(4)
        left_stack_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        left_stack_layout.addWidget(window.control_panel_section, 0)
        left_stack_layout.addWidget(window.timeline_section, 1)

        window.file_properties_panel.setMinimumWidth(260)
        window.file_properties_panel.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )

        window.eq_window = FloatPanelWindow(
            window.file_properties_panel, "Equalizer", window
        )
        window.mixer_window = None

        audio_layout.addWidget(left_stack, 0)
        audio_layout.addWidget(window.playlist_section, 1)

        project_root = getattr(window, "_pending_project_root", None)
        if project_root is None:
            from app.project import default_project_root

            project_root = str(default_project_root())
        window.file_browser = FileBrowserPanel(str(project_root), window)
        # Expose browser preview widgets on the main window (parity with playlist preview)
        fb = window.file_browser
        window.browser_waveform = fb.browser_waveform
        window.browser_track_info = fb.browser_track_info
        window.browser_output_combo = fb.browser_output_combo
        window.btn_browser_play = fb.btn_browser_play
        window.btn_browser_pause = fb.btn_browser_pause
        window.btn_browser_stop = fb.btn_browser_stop
        window.btn_browser_autoplay = fb.btn_browser_autoplay
        window.btn_browser_rewind_start = fb.btn_browser_rewind_start
        window.browser_timeline_start_label = fb.browser_timeline_start_label
        window.browser_timeline_end_label = fb.browser_timeline_end_label

        left_splitter = QSplitter(Qt.Orientation.Horizontal)
        left_splitter.setObjectName("audioBrowserSplitter")
        left_splitter.setChildrenCollapsible(False)
        left_splitter.addWidget(window.file_browser)
        left_splitter.addWidget(audio)
        left_splitter.setStretchFactor(0, 2)
        left_splitter.setStretchFactor(1, 5)
        left_splitter.setSizes([260, 900])
        window.audio_browser_splitter = left_splitter

        browser_expand = QPushButton("»")
        browser_expand.setObjectName("browserExpandBtn")
        browser_expand.setToolTip("Expand side panel")
        browser_expand.setFixedWidth(18)
        browser_expand.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        browser_expand.setSizePolicy(
            QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding
        )
        browser_expand.hide()
        browser_expand.clicked.connect(window.expand_file_browser)
        window.browser_expand_btn = browser_expand
        window.file_browser.collapseRequested.connect(window.collapse_file_browser)

        left_wrap = QWidget()
        left_wrap.setObjectName("audioBrowserColumn")
        left_wrap_layout = QHBoxLayout(left_wrap)
        left_wrap_layout.setContentsMargins(0, 0, 0, 0)
        left_wrap_layout.setSpacing(0)
        left_wrap_layout.addWidget(browser_expand)
        left_wrap_layout.addWidget(left_splitter, 1)

        from app.video_mixer.controller import VideoMixerController

        window.video_mixer = VideoMixerController(window)
        window.video_mixer.attach_to_layout(root, left_wrap, stretch=1)

        window.audio_output.setVolume(window._playback_volume)
        window.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        window.set_playlist_columns(1)

    @staticmethod
    def _hfw_policy(
        horizontal: QSizePolicy.Policy,
        vertical: QSizePolicy.Policy,
    ) -> QSizePolicy:
        policy = QSizePolicy(horizontal, vertical)
        policy.setHeightForWidth(True)
        return policy

    @staticmethod
    def _labeled_control(label_text: str, widget: QWidget) -> QWidget:
        col = QWidget()
        col.setSizePolicy(
            MainWindowUi._hfw_policy(
                QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred
            )
        )
        layout = QVBoxLayout(col)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        lbl = QLabel(label_text)
        lbl.setObjectName("sectionLabel")
        lbl.setWordWrap(True)
        lbl.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignBottom)
        lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(lbl)
        layout.addWidget(widget)
        return col

    def _build_control_panel(self, window: AudioPlayer) -> QWidget:
        """Playback, EQ, mixer, and time. The row wraps instead of overlapping."""
        section = QFrame()
        section.setObjectName("controlPanelSection")
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 2)
        layout.setSpacing(2)

        control_row_height = get_token_int("button_sizes.stepper_value_height", 26)

        window.btn_previous = None
        window.btn_next = None
        window.btn_play = None
        window.btn_pause = None
        window.btn_stop = None

        # Fade length, resonance, and playlist count stay available for MIDI,
        # remote, and config. They are edited from the pie menu.
        hidden = QWidget(section)
        hidden.setObjectName("hiddenControlHost")
        hidden.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        hidden.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
        hidden.hide()
        window._hidden_control_host = hidden

        window.playback_mode_group = SegmentButtonGroup(
            [("loop", "LOOP"), ("next", "NEXT"), ("stop", "STOP")],
            section,
        )
        window.playback_mode_group.setObjectName("playbackModeGroup")
        window.playback_mode_group.set_value("next")
        window.playback_mode_group.setToolTip(
            "What happens when the on-air track ends"
        )
        window.playback_mode_group.valueChanged.connect(window.on_playback_mode_changed)
        for mode, tip in (
            ("loop", "Repeat the current track"),
            ("next", "Play the next track when this one ends"),
            ("stop", "Stop when the track ends"),
        ):
            mode_btn = window.playback_mode_group.button_for(mode)
            if mode_btn is not None:
                mode_btn.setToolTip(tip)
        window.radio_next = None
        window.radio_stop = None
        window.radio_loop = None

        window.fade_mode_group = SegmentButtonGroup(
            [
                ("sequential", "SEQ"),
                ("crossfade", "XFADE"),
                ("high_cut", "HCUT"),
            ],
            section,
        )
        window.fade_mode_group.setObjectName("fadeModeGroup")
        window.fade_mode_group.set_value("sequential")
        window.fade_mode_group.setToolTip("How the next track takes over")
        window.fade_mode_group.valueChanged.connect(window.on_fade_mode_changed)
        for mode, tip in (
            ("sequential", "Sequential: fade out finishes, then the next track starts"),
            ("crossfade", "Crossfade: the next track overlaps the fade"),
            ("high_cut", "High cut: a resonant filter closes, then the next track starts clean"),
        ):
            mode_btn = window.fade_mode_group.button_for(mode)
            if mode_btn is not None:
                mode_btn.setToolTip(tip)
        window.btn_fade_mode = None

        fade_ms_wrap = QWidget(hidden)
        fade_ms_wrap.setFixedHeight(control_row_height)
        fade_ms_layout = QHBoxLayout(fade_ms_wrap)
        fade_ms_layout.setContentsMargins(0, 0, 0, 0)
        fade_ms_layout.setSpacing(4)
        window.fade_duration_stepper = ValueStepper(
            window,
            0,
            5000,
            1500,
            step=100,
            value_width=60,
            editable=True,
            parent=hidden,
        )
        window.fade_duration_spin = window.fade_duration_stepper.spin_box()
        shortcut_hint = ", ".join(seq for seq, _ms in FADE_PRESET_SHORTCUTS)
        window.fade_duration_spin.setToolTip(
            "Air fade for Space/Stop and track changes "
            f"(volume fade or high-cut, depending on FADE MODE) · {shortcut_hint}"
        )
        fade_ms_unit = QLabel("MS")
        fade_ms_unit.setObjectName("fadeMsLabel")
        fade_ms_layout.addWidget(window.fade_duration_stepper)
        fade_ms_layout.addWidget(fade_ms_unit)

        fade_col = QWidget(hidden)
        fade_col.setSizePolicy(
            self._hfw_policy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Preferred)
        )
        fade_col_layout = QVBoxLayout(fade_col)
        fade_col_layout.setContentsMargins(0, 0, 0, 0)
        fade_col_layout.setSpacing(2)
        fade_col_layout.addWidget(fade_ms_wrap)
        preset_row = FlowLayout()
        preset_row.setHorizontalSpacing(2)
        preset_row.setVerticalSpacing(2)
        window._air_fade_preset_group = QButtonGroup(window)
        window._air_fade_preset_group.setExclusive(True)
        window._air_fade_preset_buttons: dict[int, QPushButton] = {}
        for index, ms in enumerate(FADE_PRESETS_MS):
            btn = QPushButton(fade_preset_label(ms))
            btn.setObjectName("segmentButton")
            btn.setCheckable(True)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setFixedHeight(max(16, control_row_height - 8))
            if index < len(FADE_PRESET_SHORTCUTS):
                shortcut, _preset = FADE_PRESET_SHORTCUTS[index]
                btn.setToolTip(f"Air fade {ms} ms · {shortcut}")
            else:
                btn.setToolTip(f"Air fade {ms} ms")
            btn.clicked.connect(lambda _checked=False, value=ms: window.apply_fade_preset(value))
            window._air_fade_preset_group.addButton(btn)
            window._air_fade_preset_buttons[ms] = btn
            preset_row.addWidget(btn)
        fade_col_layout.addLayout(preset_row)

        res_wrap = QWidget(hidden)
        res_wrap.setFixedHeight(control_row_height)
        res_layout = QHBoxLayout(res_wrap)
        res_layout.setContentsMargins(0, 0, 0, 0)
        res_layout.setSpacing(4)
        window.high_cut_q_stepper = FloatValueStepper(
            window,
            HIGH_CUT_Q_MIN,
            HIGH_CUT_Q_MAX,
            HIGH_CUT_Q_DEFAULT,
            step=0.1,
            decimals=2,
            value_width=52,
            parent=hidden,
        )
        window.high_cut_q_spin = window.high_cut_q_stepper.spin_box()
        window.high_cut_q_spin.setToolTip(
            "High-cut resonance (Q). Higher values peak near the cutoff as the filter closes."
        )
        res_unit = QLabel("Q")
        res_unit.setObjectName("fadeMsLabel")
        res_layout.addWidget(window.high_cut_q_stepper)
        res_layout.addWidget(res_unit)

        window.columns_stepper = ValueStepper(
            window, 1, MAX_PLAYLISTS, 1, parent=hidden
        )
        window.columns_spin = window.columns_stepper.spin_box()
        window.columns_value_label = window.columns_stepper._value_label
        window.columns_spin.valueChanged.connect(window.set_playlist_columns)
        window.btn_columns_up = None
        window.btn_columns_down = None

        advance_group = QWidget(hidden)
        advance_group.setFixedHeight(control_row_height)
        advance_group_layout = QHBoxLayout(advance_group)
        advance_group_layout.setContentsMargins(0, 0, 0, 0)
        advance_group_layout.setSpacing(2)
        window.space_advances_checkbox = SquareCheckBox()
        window.space_advances_checkbox.setObjectName("spaceAdvancesCheckbox")
        advance_label = QLabel("ADVANCE")
        advance_label.setObjectName("spaceAdvancesLabel")
        advance_label.setCursor(Qt.CursorShape.PointingHandCursor)
        advance_label.setToolTip("Advance selection on Space")
        self._bind_checkbox_label(window.space_advances_checkbox, advance_label)
        advance_group_layout.addWidget(
            window.space_advances_checkbox,
            alignment=Qt.AlignmentFlag.AlignVCenter,
        )
        advance_group_layout.addWidget(
            advance_label,
            alignment=Qt.AlignmentFlag.AlignVCenter,
        )

        window.time_mode_group = SegmentButtonGroup(
            [("elapsed", "Elapsed"), ("remaining", "Remaining")],
        )
        window.time_mode_group.setObjectName("timeModeGroup")
        window.time_mode_group.set_value("elapsed")
        window.time_mode_group.valueChanged.connect(window.on_time_mode_changed)
        for mode in ("loop", "next", "stop"):
            mode_btn = window.playback_mode_group.button_for(mode)
            if mode_btn is not None:
                self._enlarge_control_button(mode_btn)
        for mode in ("sequential", "crossfade", "high_cut"):
            mode_btn = window.fade_mode_group.button_for(mode)
            if mode_btn is not None:
                self._enlarge_control_button(mode_btn)
        for mode in ("elapsed", "remaining"):
            mode_btn = window.time_mode_group.button_for(mode)
            if mode_btn is not None:
                self._enlarge_control_button(mode_btn)

        # ON AIR — тот же размер, что и соседние сегментные кнопки
        accent_h = get_token_int("button_sizes.segment_height", 20)
        accent_pad_x = get_token_int("button_sizes.segment_padding_x", 6)
        window.btn_space = QPushButton("ON AIR")
        window.btn_space.setObjectName("accentButtonSpace")
        window.btn_space.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        window.btn_space.setAutoDefault(False)
        window.btn_space.setDefault(False)
        window.btn_space.setToolTip("Load preview to air (same as Space key)")
        window.btn_space.setFixedHeight(accent_h)
        window.btn_space.setStyleSheet(f"padding: 0 {accent_pad_x}px;")
        window.btn_space.clicked.connect(window.handle_space)

        window.btn_escape = QPushButton("STOP")
        window.btn_escape.setObjectName("segmentButton")
        window.btn_escape.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        window.btn_escape.setAutoDefault(False)
        window.btn_escape.setDefault(False)
        window.btn_escape.setToolTip("Stop everything (same as Escape)")
        self._enlarge_control_button(window.btn_escape)
        window.btn_escape.clicked.connect(window.stop)

        window.time_large_label = QLabel("--:--")
        window.time_large_label.setObjectName("timeLarge")
        window.time_large_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        window.time_duration_label = QLabel("--:--")
        window.time_duration_label.setObjectName("timeDuration")
        window.time_duration_label.setAlignment(
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter
        )
        # MM:SS only — hour-wide slots were shoving the EQ.
        self._lock_time_label_width(window.time_large_label, "-00:00")
        self._lock_time_label_width(window.time_duration_label, "00:00")

        def make_fx_button(text: str, tip: str, handler) -> QPushButton:
            btn = QPushButton(text)
            btn.setObjectName("segmentButton")
            btn.setCheckable(True)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setAutoDefault(False)
            btn.setDefault(False)
            btn.setToolTip(tip)
            self._enlarge_control_button(btn)
            btn.clicked.connect(handler)
            return btn

        window.btn_open_eq = make_fx_button(
            "PROPS",
            "Track properties — EQ, reverb, delay",
            window.toggle_track_props_window,
        )
        window.btn_open_mixer = make_fx_button(
            "MIXER",
            "Show or hide the audio mixer beside the playlists",
            window.toggle_mixer_window,
        )

        time_pair = QWidget(section)
        time_pair.setObjectName("timeReadout")
        time_layout = QHBoxLayout(time_pair)
        time_layout.setContentsMargins(0, 0, 0, 0)
        time_layout.setSpacing(10)
        time_layout.addWidget(window.time_large_label)
        time_layout.addWidget(window.time_duration_label)
        time_pair.setMinimumHeight(32)
        time_pair.setSizePolicy(
            QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed
        )

        bar = FlowFrame(section)
        bar.setObjectName("controlButtonBar")
        row = FlowLayout(bar)
        row.setHorizontalSpacing(8)
        row.setVerticalSpacing(6)
        row.addWidget(window.playback_mode_group)
        row.addWidget(window.fade_mode_group)
        row.addWidget(window.btn_open_eq)
        row.addWidget(window.btn_open_mixer)
        row.addWidget(window.btn_space)
        row.addWidget(window.btn_escape)
        row.addWidget(window.time_mode_group)
        row.addWidget(time_pair)
        layout.addWidget(bar)

        window.mode_status_label = QLabel("")
        window.mode_status_label.setObjectName("modeStatus")
        window.mode_status_label.setWordWrap(True)
        window.mode_status_label.setMinimumWidth(0)
        window.mode_status_label.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred
        )
        window.mode_status_label.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self._apply_readout_font(window.mode_status_label)
        layout.addWidget(window.mode_status_label)

        panel_policy = section.sizePolicy()
        panel_policy.setHeightForWidth(True)
        section.setSizePolicy(panel_policy)

        window.time_current_label = window.time_large_label
        window.time_total_label = window.time_duration_label
        window.time_small_label = window.time_duration_label
        window.time_sep_label = QLabel("")
        window.radio_time_elapsed = None
        window.radio_time_remaining = None

        return section

    @staticmethod
    def _enlarge_control_button(button: QPushButton, *, minimum_width: int = 64) -> None:
        from PyQt6.QtGui import QFont, QFontMetrics

        font = QFont(button.font())
        font.setBold(True)
        font.setPixelSize(13)
        button.setFont(font)
        text_width = QFontMetrics(font).horizontalAdvance(button.text()) + 28
        button.setMinimumSize(max(minimum_width, text_width), 32)
        button.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Fixed)

    @staticmethod
    def _apply_readout_font(label: QLabel):
        """Mode line: bold 16px."""
        from PyQt6.QtGui import QFont

        font = QFont(label.font())
        font.setBold(True)
        font.setPixelSize(16)
        label.setFont(font)
        return font

    @staticmethod
    def _lock_time_label_width(label: QLabel, sample: str) -> None:
        """Reserve MM:SS width so remaining time does not reflow the panel."""
        from PyQt6.QtGui import QFont, QFontMetrics

        font = QFont(label.font())
        font.setBold(True)
        font.setPixelSize(get_token_int("typography.size_display_sm", 28))
        label.setFont(font)
        label.setSizePolicy(QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Preferred)
        label.setMinimumWidth(max(1, QFontMetrics(font).horizontalAdvance(sample)))

    def _build_timeline(self, window: AudioPlayer) -> QWidget:
        """Стек: ON AIR сверху, PREVIEW снизу (без заголовка TIMELINE)."""
        section = QFrame()
        section.setObjectName("timelineSection")
        section.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Expanding)
        layout = QVBoxLayout(section)
        layout.setContentsMargins(0, 0, 0, 8)
        layout.setSpacing(6)

        # --- Air ---
        air_col = QFrame()
        air_col.setObjectName("airWaveformColumn")
        air_layout = QVBoxLayout(air_col)
        air_layout.setContentsMargins(0, 0, 0, 0)
        air_layout.setSpacing(4)

        air_header = QHBoxLayout()
        air_header.setContentsMargins(0, 0, 0, 0)
        air_header.setSpacing(6)
        air_header.addWidget(SectionHeader("ON AIR"), 1)
        window.btn_refresh_devices = QPushButton("↻")
        window.btn_refresh_devices.setObjectName("deviceRefreshButton")
        window.btn_refresh_devices.setToolTip("Refresh audio output device list")
        refresh_w = get_token_int("button_sizes.refresh_width", 22)
        refresh_h = get_token_int("button_sizes.refresh_height", 18)
        window.btn_refresh_devices.setFixedSize(refresh_w, refresh_h)
        window.btn_refresh_devices.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        window.btn_refresh_devices.setAutoDefault(False)
        window.btn_refresh_devices.setDefault(False)
        window.btn_refresh_devices.clicked.connect(window.refresh_audio_output_devices)
        air_header.addWidget(window.btn_refresh_devices, 0, Qt.AlignmentFlag.AlignRight)
        air_layout.addLayout(air_header)

        air_device_row = QHBoxLayout()
        air_device_row.setSpacing(6)
        air_device_label = QLabel("AIR OUTPUT")
        air_device_label.setObjectName("sectionLabel")
        window.air_output_combo = QComboBox()
        window.air_output_combo.setObjectName("airOutputCombo")
        window.air_output_combo.setToolTip("Audio output device for on-air playback")
        window.air_output_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        window.air_output_combo.setMinimumContentsLength(8)
        window.air_output_combo.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed
        )
        air_device_row.addWidget(air_device_label)
        air_device_row.addWidget(window.air_output_combo, 1)
        air_layout.addLayout(air_device_row)

        window.track_info = _TrackTitleLabel("No track selected")
        air_layout.addWidget(window.track_info)

        air_layout.addLayout(self._build_waveform_row(
            window,
            waveform_attr="waveform",
            zoom_reset_attr="btn_zoom_reset",
            rewind_attr="btn_rewind_start",
            res_attr="btn_waveform_res",
            start_label_attr="timeline_start_label",
            end_label_attr="timeline_end_label",
            zoom_reset_slot=window.reset_waveform_zoom,
            rewind_slot=window.rewind_to_start,
            res_slot=window.on_waveform_res_toggled,
            play_slot=window.toggle_play,
            pause_slot=window.pause,
            stop_slot=window.stop,
        ))
        layout.addWidget(air_col, 1)

        # --- Preview ---
        preview_col = QFrame()
        preview_col.setObjectName("previewWaveformColumn")
        preview_layout = QVBoxLayout(preview_col)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        preview_layout.setSpacing(4)
        preview_layout.addWidget(SectionHeader("PREVIEW"))

        preview_device_row = QHBoxLayout()
        preview_device_row.setSpacing(6)
        preview_device_label = QLabel("PREVIEW OUTPUT")
        preview_device_label.setObjectName("sectionLabel")
        window.preview_output_combo = QComboBox()
        window.preview_output_combo.setObjectName("previewOutputCombo")
        window.preview_output_combo.setToolTip("Audio output device for preview / PFL")
        preview_device_row.addWidget(preview_device_label)
        preview_device_row.addWidget(window.preview_output_combo, 1)
        preview_layout.addLayout(preview_device_row)

        track_meta_row = QHBoxLayout()
        track_meta_row.setContentsMargins(0, 0, 0, 0)
        track_meta_row.setSpacing(8)
        window.preview_track_info = _TrackTitleLabel("No track selected")
        track_meta_row.addWidget(window.preview_track_info, 1)
        track_meta_row.addWidget(
            window.preview_properties_panel, 0, Qt.AlignmentFlag.AlignRight
        )
        preview_layout.addLayout(track_meta_row)

        preview_layout.addLayout(self._build_waveform_row(
            window,
            waveform_attr="preview_waveform",
            zoom_reset_attr="btn_preview_zoom_reset",
            rewind_attr="btn_preview_rewind_start",
            res_attr="btn_preview_waveform_res",
            start_label_attr="preview_timeline_start_label",
            end_label_attr="preview_timeline_end_label",
            zoom_reset_slot=window.reset_preview_waveform_zoom,
            rewind_slot=window.rewind_preview_to_start,
            res_slot=window.on_preview_waveform_res_toggled,
            preview=True,
            play_slot=window.preview_play,
            pause_slot=window.preview_pause,
            stop_slot=window.preview_stop,
            autoplay_slot=window.on_preview_autoplay_toggled,
        ))
        layout.addWidget(preview_col, 1)

        return section

    @staticmethod
    def _transport_button(btn: QPushButton) -> QPushButton:
        """Transport controls must not steal ↑/↓ focus from playlists."""
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setAutoDefault(False)
        btn.setDefault(False)
        return btn

    def _build_waveform_row(
        self,
        window: AudioPlayer,
        *,
        waveform_attr: str,
        zoom_reset_attr: str,
        rewind_attr: str,
        res_attr: str,
        start_label_attr: str,
        end_label_attr: str,
        zoom_reset_slot,
        rewind_slot,
        res_slot,
        preview: bool = False,
        play_slot=None,
        pause_slot=None,
        stop_slot=None,
        autoplay_slot=None,
    ) -> QVBoxLayout:
        block = QVBoxLayout()
        block.setSpacing(2)

        wave_row = QHBoxLayout()
        wave_row.setSpacing(6)
        wave_height = get_token_int("sizes.preview_waveform_height", 72)
        waveform = AudioWaveform(bar_area_height=wave_height)
        waveform.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        waveform.setMinimumWidth(80)
        if preview:
            waveform.setObjectName("previewWaveform")
        setattr(window, waveform_attr, waveform)

        # Transport buttons (play / pause / stop)
        transport_h = get_token_int("button_sizes.transport_height", 32)
        transport_w = get_token_int("button_sizes.transport_width", 64)
        transport_icon = get_token_int("button_sizes.transport_icon", 16)

        # Tool buttons (1:1, rewind, RES, eject)
        tool_h = get_token_int("button_sizes.tool_height", 24)
        tool_w = get_token_int("button_sizes.tool_width", 48)
        tool_icon = get_token_int("button_sizes.tool_icon", 14)

        # Eject button
        eject_h = get_token_int("button_sizes.eject_height", 32)
        eject_w = get_token_int("button_sizes.eject_width", 64)
        eject_icon = get_token_int("button_sizes.eject_icon", 14)

        # Small tool buttons (AUTO, RES toggle)
        small_tool_h = get_token_int("button_sizes.small_tool_height", 18)

        btn_h = transport_h
        btn_w = transport_w

        # Сетка 2 колонки, как раньше
        wave_tools = QGridLayout()
        wave_tools.setSpacing(4)
        wave_tools.setContentsMargins(0, 0, 0, 0)

        def make_icon_btn(name: str, tip: str, slot, *, icon_px: int, btn_width: int, btn_height: int) -> QPushButton:
            """Создать кнопку с иконкой (play/pause/stop/rewind/eject).

            icon_px     — размер иконки (px)
            btn_width   — ширина кнопки (px)
            btn_height  — высота кнопки (px)
            """
            btn = QPushButton()
            btn.setObjectName("waveformToolButton")
            btn.setToolTip(tip)
            btn.setIcon(load_icon(window, name, icon_px))
            btn.setIconSize(icon_size(icon_px))
            btn.setFixedSize(btn_width, btn_height)
            btn.clicked.connect(slot)
            self._transport_button(btn)
            return btn

        def make_text_btn(text: str, tip: str, *, checkable: bool = False, btn_width: int, btn_height: int) -> QPushButton:
            """Создать текстовую кнопку (1:1, RES, AUTO).

            btn_width   — ширина кнопки (px)
            btn_height  — высота кнопки (px)
            """
            btn = QPushButton(text)
            btn.setObjectName(
                "previewTextToolButton" if preview else "waveformToolButton"
            )
            btn.setToolTip(tip)
            btn.setFixedSize(btn_width, btn_height)
            if checkable:
                btn.setCheckable(True)
            self._transport_button(btn)
            return btn

        row_i = 0
        if play_slot and pause_slot and stop_slot:
            btn_play = make_icon_btn("play", "Play" if not preview else "Preview play", play_slot,
                                     icon_px=transport_icon, btn_width=transport_w, btn_height=transport_h)
            btn_pause = make_icon_btn(
                "pause", "Pause" if not preview else "Preview pause", pause_slot,
                icon_px=transport_icon, btn_width=transport_w, btn_height=transport_h
            )
            btn_stop = make_icon_btn(
                "stop", "Stop" if not preview else "Preview stop", stop_slot,
                icon_px=transport_icon, btn_width=transport_w, btn_height=transport_h
            )
            if preview:
                window.btn_preview_play = btn_play
                window.btn_preview_pause = btn_pause
                window.btn_preview_stop = btn_stop
            else:
                window.btn_play = btn_play
                window.btn_pause = btn_pause
                window.btn_stop = btn_stop

            wave_tools.addWidget(btn_play, row_i, 0)
            wave_tools.addWidget(btn_pause, row_i, 1)
            row_i += 1
            wave_tools.addWidget(btn_stop, row_i, 0)
            if preview and autoplay_slot is not None:
                btn_autoplay = make_text_btn(
                    "AUTO", "Auto-play preview when selecting a track", checkable=True,
                    btn_width=tool_w, btn_height=small_tool_h
                )
                btn_autoplay.setObjectName("previewAutoplayButton")
                btn_autoplay.setChecked(False)
                btn_autoplay.toggled.connect(autoplay_slot)
                window.btn_preview_autoplay = btn_autoplay
                wave_tools.addWidget(btn_autoplay, row_i, 1)
            row_i += 1

        btn_zoom_reset = make_text_btn("1:1", "Reset waveform zoom",
                                       btn_width=tool_w, btn_height=tool_h)
        btn_zoom_reset.setEnabled(False)
        btn_zoom_reset.clicked.connect(zoom_reset_slot)
        setattr(window, zoom_reset_attr, btn_zoom_reset)

        btn_rewind_start = make_icon_btn("back_begin", "Rewind to start", rewind_slot,
                                         icon_px=tool_icon, btn_width=tool_w, btn_height=tool_h)
        setattr(window, rewind_attr, btn_rewind_start)

        wave_tools.addWidget(btn_zoom_reset, row_i, 0)
        wave_tools.addWidget(btn_rewind_start, row_i, 1)
        row_i += 1

        btn_waveform_res = make_text_btn(
            "RES", "Higher waveform resolution when zoomed", checkable=True,
            btn_width=tool_w, btn_height=tool_h
        )
        btn_waveform_res.setEnabled(False)
        btn_waveform_res.toggled.connect(res_slot)
        setattr(window, res_attr, btn_waveform_res)
        wave_tools.addWidget(btn_waveform_res, row_i, 0)

        btn_eject = QPushButton()
        btn_eject.setObjectName("waveformToolButton")
        btn_eject.setIcon(load_icon(window, "eject", eject_icon))
        btn_eject.setIconSize(icon_size(eject_icon))
        btn_eject.setFixedSize(eject_w, eject_h)
        self._transport_button(btn_eject)
        if preview:
            btn_eject.setToolTip("Eject / clear preview")
            window.btn_preview_eject = btn_eject
        else:
            btn_eject.setToolTip("Eject / clear on-air")
            window.btn_air_eject = btn_eject
        wave_tools.addWidget(btn_eject, row_i, 1)

        wave_tools_wrap = QWidget()
        wave_tools_wrap.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Maximum)
        wave_tools_wrap.setLayout(wave_tools)
        wave_row.addWidget(waveform, 1)
        wave_row.addWidget(wave_tools_wrap, 0, Qt.AlignmentFlag.AlignTop)
        block.addLayout(wave_row)

        # Сохраняем для player.py, но не показываем
        start_label = QLabel("0:00")
        start_label.setObjectName("timelineStart")
        end_label = QLabel("0:00")
        end_label.setObjectName("timelineEnd")
        start_label.hide()
        end_label.hide()
        setattr(window, start_label_attr, start_label)
        setattr(window, end_label_attr, end_label)

        return block

    def _build_playlists(self, window: AudioPlayer) -> QWidget:
        """Горизонтальный ряд: колонки плейлистов + микшер; ширины — через QSplitter."""
        from app.widgets.playlist_column import PlaylistColumnPanel

        container = QFrame()
        container.setObjectName("playlistSection")
        layout = QHBoxLayout(container)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        splitter.setObjectName("playlistMixerSplitter")
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(5)

        window.playlist_panels = []
        window.playlist_columns = []
        window.playlists = []
        window.font_size_spins = []
        window.playlist_footer_labels = []
        window.playlist_headers = []
        window._playlist_id_counter = 0

        def alloc_playlist_num() -> int:
            window._playlist_id_counter += 1
            return window._playlist_id_counter

        for i in range(MAX_PLAYLISTS):
            panel = PlaylistColumnPanel(
                window,
                i,
                alloc_playlist_num=alloc_playlist_num,
            )
            window.playlist_panels.append(panel)
            window.playlist_columns.append(panel)
            splitter.addWidget(panel)
            panel.playlistsChanged.connect(window._on_playlist_tabs_changed)
            panel.add_empty_tab(title=f"Playlist {i + 1}")

        window.audio_mixer_panel = AudioMixerPanel(window)
        window.audio_mixer_panel.setMinimumWidth(260)
        window.audio_mixer_panel.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        window.audio_mixer_panel.setMinimumHeight(230)
        window.audio_mixer_panel.setMaximumHeight(16777215)
        # Second slot in the row — where playlist column 2 used to sit.
        splitter.insertWidget(1, window.audio_mixer_panel)

        for index in range(splitter.count()):
            splitter.setStretchFactor(index, 1)
            widget = splitter.widget(index)
            if widget is not None:
                widget.setMinimumWidth(160)

        window.playlist_mixer_splitter = splitter
        window.playlists_layout = layout
        layout.addWidget(splitter, 1)
        window._rebuild_playlist_registry()
        return container

    def _create_playlist_panel(self, window: AudioPlayer, playlist_num: int) -> QWidget:
        """Deprecated — columns are built via PlaylistColumnPanel."""
        raise RuntimeError("Use PlaylistColumnPanel tabs instead of _create_playlist_panel")

    @staticmethod
    def _bind_checkbox_label(checkbox: SquareCheckBox, label: QLabel) -> None:
        def on_label_pressed(event):
            if event.button() == Qt.MouseButton.LeftButton:
                checkbox.toggle()

        label.mousePressEvent = on_label_pressed

    @staticmethod
    def _fade_mode_button(window: AudioPlayer, slot, *, tooltip: str = "") -> QToolButton:
        """Кнопка переключения режима fade (SEQ / XFADE / HCUT).

        Использует размеры из button_sizes.segment_*.
        """
        icon_px = get_token_int("button_sizes.segment_height", 20)
        btn_size = get_token_int("button_sizes.stepper_value_height", 26)
        btn = QToolButton()
        btn.setObjectName("fadeModeButton")
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        btn.setIcon(load_icon(window, "fade_mode_1", icon_px))
        btn.setIconSize(icon_size(icon_px))
        btn.setFixedSize(btn_size, btn_size)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.clicked.connect(slot)
        return btn

    @staticmethod
    def _icon_tool_button(window: AudioPlayer, name: str, slot, *, tooltip: str = "") -> QToolButton:
        """Компактная иконка-кнопка (инструменты в панели контроля).

        Использует размеры из button_sizes.tool_*.
        """
        icon_px = get_token_int("button_sizes.tool_icon", 14)
        btn_size = get_token_int("button_sizes.tool_height", 24)
        btn = QToolButton()
        btn.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        btn.setIcon(load_icon(window, name, icon_px))
        btn.setIconSize(icon_size(icon_px))
        btn.setFixedSize(btn_size, btn_size)
        if tooltip:
            btn.setToolTip(tooltip)
        btn.clicked.connect(slot)
        return btn

    @staticmethod
    def _icon_button(window: AudioPlayer, name: str, slot) -> QPushButton:
        """Кнопка транспорта только с иконкой (play, pause, stop, …).

        Использует размеры из button_sizes.transport_*.
        """
        icon_px = get_token_int("button_sizes.transport_icon", 16)
        btn = QPushButton()
        btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        btn.setAutoDefault(False)
        btn.setDefault(False)
        btn.setIcon(load_icon(window, name, icon_px))
        btn.setIconSize(icon_size(icon_px))
        btn.clicked.connect(slot)
        return btn
