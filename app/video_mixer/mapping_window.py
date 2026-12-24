"""Projection mapping editor on a unified composition canvas."""

from __future__ import annotations

from typing import TYPE_CHECKING

from PyQt6.QtCore import Qt, QPointF, QRectF, pyqtSignal
from PyQt6.QtGui import (
    QCloseEvent,
    QColor,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPen,
    QPixmap,
    QPolygonF,
    QTransform,
)
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.ui.tokens import get_token
from app.ui.widgets.float_value_stepper import FloatValueStepper
from app.video_mixer.gl_widget import (
    prepare_screen_plate,
    render_program_plate,
    view_params,
)
from app.video_mixer.model import (
    CropRect,
    MAX_OUTPUT_SCREENS,
    OutputMapping,
    OutputScreen,
)

if TYPE_CHECKING:
    from app.video_mixer.media_store import MediaStore
    from app.video_mixer.model import MixerModel


_HANDLE_HIT = 10.0
_CROP_HIT = 8.0
_MAP_HANDLE = 9.0
_MAP_HIT = 12.0

MODE_SCREENS = "screens"
MODE_MAPPING = "mapping"


class MappingCanvas(QWidget):
    """Unified canvas with two modes: screen layout (crop/scale) and corner-pin mapping."""

    mappingEdited = pyqtSignal()

    def __init__(self, model: MixerModel, media_store: MediaStore, parent=None):
        super().__init__(parent)
        self.model = model
        self.media_store = media_store
        self.mode: str = MODE_SCREENS
        self.setMouseTracking(True)
        self.setMinimumSize(320, 180)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)
        self._canvas_plate: QPixmap | None = None
        self._drag_mode: str | None = None
        self._drag_screen_id: str | None = None
        self._drag_edge: str | None = None
        self._drag_start: QPointF | None = None
        self._drag_crop: CropRect | None = None
        self._map_drag_corner: int | None = None
        self._map_drag_corners: list[tuple[float, float]] | None = None
        self._hover_cursor: Qt.CursorShape | None = None
        self._fade_from: QPixmap | None = None
        self._fade_t: float = 1.0
        self._fade_duration_ms: int = 0
        self._fade_elapsed_ms: int = 0
        self._hold_outgoing: bool = False
        self._fade_incoming: QPixmap | None = None

    def _set_hover_cursor(self, shape: Qt.CursorShape | None) -> None:
        if shape == self._hover_cursor:
            return
        self._hover_cursor = shape
        if shape is None:
            self.unsetCursor()
        else:
            self.setCursor(shape)

    def capture_current(self) -> QPixmap:
        dpr = max(1.0, float(self.devicePixelRatioF()))
        width = max(1, round(self.width() * dpr))
        height = max(1, round(self.height() * dpr))
        plate = QPixmap(width, height)
        plate.setDevicePixelRatio(1.0)
        plate.fill(QColor("#000000"))
        painter = QPainter(plate)
        painter.scale(dpr, dpr)
        self._paint_workspace(painter, handles=False)
        painter.end()
        plate.setDevicePixelRatio(dpr)
        return plate

    def start_crossfade(self, duration_ms: int, outgoing: QPixmap | None = None) -> None:
        if self._fade_from is not None and self._fade_t < 1.0:
            return
        if outgoing is not None and not outgoing.isNull():
            self._fade_from = outgoing
        self._hold_outgoing = False
        self._fade_duration_ms = max(0, int(duration_ms))
        self._fade_elapsed_ms = 0
        self._fade_t = 0.0 if self._fade_duration_ms > 0 and self._fade_from is not None else 1.0
        if self._fade_t >= 1.0:
            self._fade_from = None
            self._fade_incoming = None
        self.update()

    def is_crossfading(self) -> bool:
        return self._fade_from is not None and (self._fade_t < 1.0 or self._hold_outgoing)

    def tick_transition(self, dt_ms: int) -> bool:
        if self._hold_outgoing:
            self.update()
            return True
        if self._fade_from is None or self._fade_t >= 1.0:
            return False
        if self._fade_duration_ms <= 0:
            self._fade_t = 1.0
            self._fade_from = None
            self._fade_incoming = None
            self.update()
            return False
        self._fade_elapsed_ms += max(0, int(dt_ms))
        self._fade_t = min(1.0, self._fade_elapsed_ms / float(self._fade_duration_ms))
        if self._fade_t >= 1.0:
            self._fade_from = None
            self._fade_incoming = None
        self.update()
        return self._fade_from is not None

    def release(self) -> None:
        self._canvas_plate = None
        self._fade_from = None
        self._fade_incoming = None

    def _canvas_rect(self) -> QRectF:
        scale, ox, oy = view_params(self.model, max(1, self.width()), max(1, self.height()))
        return QRectF(
            ox,
            oy,
            float(self.model.canvas_width) * scale,
            float(self.model.canvas_height) * scale,
        )

    def _screen_rect(self, screen: OutputScreen) -> QRectF:
        canvas = self._canvas_rect()
        crop = screen.crop
        return QRectF(
            canvas.x() + crop.left * canvas.width(),
            canvas.y() + crop.top * canvas.height(),
            crop.width() * canvas.width(),
            crop.height() * canvas.height(),
        )

    def _widget_to_canvas_norm(self, pos: QPointF) -> tuple[float, float]:
        canvas = self._canvas_rect()
        nx = (pos.x() - canvas.x()) / max(1.0, canvas.width())
        ny = (pos.y() - canvas.y()) / max(1.0, canvas.height())
        return nx, ny

    def _program_plate(self) -> QPixmap:
        plate = render_program_plate(self.model, self.media_store, self._canvas_plate)
        self._canvas_plate = plate
        return plate

    # --- modes -------------------------------------------------------------

    def set_mode(self, mode: str) -> None:
        if mode not in (MODE_SCREENS, MODE_MAPPING) or self.mode == mode:
            return
        self.mode = mode
        self._drag_mode = None
        self._drag_screen_id = None
        self._drag_edge = None
        self._drag_start = None
        self._drag_crop = None
        self._map_drag_corner = None
        self._map_drag_corners = None
        self._set_hover_cursor(None)
        self.update()

    # --- mapping (corner-pin) geometry -------------------------------------

    def _monitor_aspect(self, screen: OutputScreen) -> float | None:
        name = screen.monitor_name
        if not name:
            return None
        app = QApplication.instance()
        if app is None:
            return None
        for qscreen in app.screens():
            if qscreen.name() == name:
                geo = qscreen.geometry()
                if geo.width() > 0 and geo.height() > 0:
                    return geo.width() / float(geo.height())
        return None

    def _output_frame_rect(self, screen: OutputScreen) -> QRectF:
        """Rect of the physical output when previewed as a tile on the canvas."""
        rect = self._screen_rect(screen)
        if rect.width() <= 0 or rect.height() <= 0:
            return rect
        pic_aspect = rect.width() / rect.height()
        aspect = self._monitor_aspect(screen) or pic_aspect
        if abs(aspect - pic_aspect) < 1e-3:
            return rect
        cx, cy = rect.center().x(), rect.center().y()
        if aspect > pic_aspect:
            w, h = rect.height() * aspect, rect.height()
        else:
            w, h = rect.width(), rect.width() / aspect
        return QRectF(cx - w / 2.0, cy - h / 2.0, w, h)

    def _base_mapping_corners(self, screen: OutputScreen) -> list[tuple[float, float]]:
        """Normalized quad of the unwarped (letterboxed) picture inside the output frame."""
        frame = self._output_frame_rect(screen)
        rect = self._screen_rect(screen)
        if frame.width() <= 0 or frame.height() <= 0:
            return [(0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.0, 1.0)]
        fx, fy, fw, fh = frame.x(), frame.y(), frame.width(), frame.height()
        points = (rect.topLeft(), rect.topRight(), rect.bottomRight(), rect.bottomLeft())
        return [((pt.x() - fx) / fw, (pt.y() - fy) / fh) for pt in points]

    def _mapping_corners(self, screen: OutputScreen) -> list[tuple[float, float]]:
        mapping = screen.mapping
        if mapping.enabled and not mapping.is_identity():
            return [(float(x), float(y)) for x, y in mapping.corners()]
        return self._base_mapping_corners(screen)

    def _mapping_points(self, screen: OutputScreen) -> list[QPointF]:
        frame = self._output_frame_rect(screen)
        return [
            QPointF(frame.x() + x * frame.width(), frame.y() + y * frame.height())
            for x, y in self._mapping_corners(screen)
        ]

    def _frame_norm(self, screen: OutputScreen, pos: QPointF) -> tuple[float, float]:
        frame = self._output_frame_rect(screen)
        if frame.width() <= 0 or frame.height() <= 0:
            return 0.0, 0.0
        return (
            (pos.x() - frame.x()) / frame.width(),
            (pos.y() - frame.y()) / frame.height(),
        )

    def _hit_mapping_corner(self, pos: QPointF, screen: OutputScreen) -> int | None:
        for index, pt in enumerate(self._mapping_points(screen)):
            if abs(pos.x() - pt.x()) <= _MAP_HIT and abs(pos.y() - pt.y()) <= _MAP_HIT:
                return index
        return None

    def _inside_mapping_quad(self, pos: QPointF, screen: OutputScreen) -> bool:
        return QPolygonF(self._mapping_points(screen)).containsPoint(
            pos, Qt.FillRule.OddEvenFill
        )

    def _seed_mapping(self, screen: OutputScreen) -> list[tuple[float, float]]:
        """Materialize the displayed (letterboxed) quad into the mapping before dragging."""
        corners = self._mapping_corners(screen)
        mapping = screen.mapping
        if not mapping.enabled or mapping.is_identity():
            mapping.enabled = True
            mapping.tl, mapping.tr, mapping.br, mapping.bl = corners  # type: ignore[misc]
            self.model.set_output_screen_mapping(screen.id, mapping, emit_changed=False)
        return corners

    def _hit_crop_edge(self, pos: QPointF, screen: OutputScreen) -> str | None:
        rect = self._screen_rect(screen)
        if not rect.adjusted(-_CROP_HIT, -_CROP_HIT, _CROP_HIT, _CROP_HIT).contains(pos):
            return None
        left = abs(pos.x() - rect.left()) <= _CROP_HIT
        right = abs(pos.x() - rect.right()) <= _CROP_HIT
        top = abs(pos.y() - rect.top()) <= _CROP_HIT
        bottom = abs(pos.y() - rect.bottom()) <= _CROP_HIT
        if top and left:
            return "tl"
        if top and right:
            return "tr"
        if bottom and right:
            return "br"
        if bottom and left:
            return "bl"
        if left:
            return "left"
        if right:
            return "right"
        if top:
            return "top"
        if bottom:
            return "bottom"
        return None

    def _screen_at(self, pos: QPointF) -> OutputScreen | None:
        for screen in reversed(self.model.output_screens):
            if self._screen_rect(screen).adjusted(-_HANDLE_HIT, -_HANDLE_HIT, _HANDLE_HIT, _HANDLE_HIT).contains(pos):
                return screen
        return None

    def _draw_screen_overlay(self, painter: QPainter, screen: OutputScreen) -> None:
        selected = screen.id == self.model.selected_output_screen_id
        color = QColor(screen.color)
        rect = self._screen_rect(screen)
        painter.setPen(QPen(color, 2 if selected else 1))
        painter.setBrush(QColor(color.red(), color.green(), color.blue(), 28 if selected else 16))
        painter.drawRect(rect)
        painter.setPen(color)
        painter.drawText(rect.adjusted(6, 4, -6, -4), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop, screen.name)
        if not selected:
            return
        handle = 8.0
        painter.setBrush(color)
        painter.setPen(QPen(QColor("#000000")))
        corners = (
            rect.topLeft(),
            rect.topRight(),
            rect.bottomRight(),
            rect.bottomLeft(),
        )
        mids = (
            QPointF(rect.center().x(), rect.top()),
            QPointF(rect.right(), rect.center().y()),
            QPointF(rect.center().x(), rect.bottom()),
            QPointF(rect.left(), rect.center().y()),
        )
        for pt in (*corners, *mids):
            painter.drawRect(QRectF(pt.x() - handle / 2, pt.y() - handle / 2, handle, handle))

    def _draw_screen_frame(self, painter: QPainter, screen: OutputScreen) -> None:
        """Static screen outline used by the mapping (warp) mode."""
        color = QColor(screen.color)
        rect = self._screen_rect(screen)
        pen = QPen(QColor(color.red(), color.green(), color.blue(), 150))
        pen.setStyle(Qt.PenStyle.DashLine)
        pen.setWidth(1)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect)
        painter.setPen(color)
        painter.drawText(
            rect.adjusted(6, 4, -6, -4),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
            screen.name,
        )

    def _warped_plate(self, screen: OutputScreen) -> QPixmap:
        """Cropped (+ edge-blended) program picture that this output shows."""
        return prepare_screen_plate(self._program_plate(), screen, self.model.output_screens)

    def _draw_mapping_editor(self, painter: QPainter, screen: OutputScreen) -> None:
        frame = self._output_frame_rect(screen)
        if frame.width() <= 0 or frame.height() <= 0:
            return
        color = QColor(screen.color)
        quad = self._mapping_points(screen)

        painter.save()
        painter.setClipRect(frame)
        painter.fillRect(frame, QColor("#000000"))
        plate = self._warped_plate(screen)
        if not plate.isNull():
            src = QPolygonF(
                [
                    QPointF(0.0, 0.0),
                    QPointF(float(plate.width()), 0.0),
                    QPointF(float(plate.width()), float(plate.height())),
                    QPointF(0.0, float(plate.height())),
                ]
            )
            xform = QTransform()
            if QTransform.quadToQuad(src, QPolygonF(quad), xform):
                painter.save()
                painter.setTransform(xform, combine=True)
                painter.drawPixmap(0, 0, plate)
                painter.restore()
        painter.restore()

        frame_pen = QPen(QColor(color.red(), color.green(), color.blue(), 130))
        frame_pen.setStyle(Qt.PenStyle.DashLine)
        frame_pen.setWidth(1)
        painter.setPen(frame_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(frame)

        painter.setPen(QPen(color, 2))
        for index in range(4):
            painter.drawLine(quad[index], quad[(index + 1) % 4])
        painter.setBrush(color)
        painter.setPen(QPen(QColor("#000000")))
        for pt in quad:
            painter.drawRect(
                QRectF(pt.x() - _MAP_HANDLE / 2, pt.y() - _MAP_HANDLE / 2, _MAP_HANDLE, _MAP_HANDLE)
            )

    def _paint_workspace(self, painter: QPainter, *, handles: bool = True) -> None:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.fillRect(self.rect(), QColor("#0b0d10"))
        canvas = self._canvas_rect()
        program = self._program_plate()
        painter.fillRect(canvas, QColor("#000000"))
        if not program.isNull():
            painter.drawPixmap(canvas.toRect(), program)
        painter.setPen(QPen(QColor("#404040")))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(canvas)
        if handles:
            if self.mode == MODE_MAPPING:
                selected = self.model.selected_output_screen()
                for screen in self.model.output_screens:
                    if screen.id != selected.id:
                        self._draw_screen_frame(painter, screen)
                self._draw_mapping_editor(painter, selected)
            else:
                for screen in self.model.output_screens:
                    self._draw_screen_overlay(painter, screen)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        fading = self._fade_from is not None and (self._fade_t < 1.0 or self._hold_outgoing)
        if fading and self._fade_from is not None and not self._fade_from.isNull():
            painter.fillRect(self.rect(), QColor("#000000"))
            painter.drawPixmap(self.rect(), self._fade_from)
            if not self._hold_outgoing and self._fade_t > 0.0:
                incoming = self.capture_current()
                painter.setOpacity(self._fade_t)
                painter.drawPixmap(self.rect(), incoming)
                painter.setOpacity(1.0)
            for screen in self.model.output_screens:
                self._draw_screen_overlay(painter, screen)
        else:
            self._paint_workspace(painter, handles=True)
        painter.end()

    def _mapping_mouse_press(self, pos: QPointF) -> None:
        screen = self.model.selected_output_screen()
        corner = self._hit_mapping_corner(pos, screen)
        if corner is not None:
            self._map_drag_corners = self._seed_mapping(screen)
            self._drag_mode = "map_corner"
            self._drag_screen_id = screen.id
            self._drag_start = QPointF(pos)
            self._map_drag_corner = corner
            self._set_hover_cursor(Qt.CursorShape.SizeFDiagCursor)
            return
        if self._inside_mapping_quad(pos, screen):
            self._map_drag_corners = self._seed_mapping(screen)
            self._drag_mode = "map_move"
            self._drag_screen_id = screen.id
            self._drag_start = QPointF(pos)
            self._set_hover_cursor(Qt.CursorShape.ClosedHandCursor)
            return
        other = self._screen_at(pos)
        if other is not None and other.id != screen.id:
            self.model.select_output_screen(other.id)
            self.update()

    def _mapping_mouse_move(self, pos: QPointF) -> None:
        if self._drag_mode == "map_corner" or self._drag_mode == "map_move":
            screen = self.model.output_screen_by_id(self._drag_screen_id)
            if screen is None or self._drag_start is None:
                return
            nx, ny = self._frame_norm(screen, pos)
            sx, sy = self._frame_norm(screen, self._drag_start)
            if self._drag_mode == "map_corner" and self._map_drag_corner is not None:
                self.model.update_output_screen_mapping_corner(
                    screen.id, self._map_drag_corner, nx, ny
                )
            elif self._map_drag_corners is not None:
                dx, dy = nx - sx, ny - sy
                xs = [pt[0] for pt in self._map_drag_corners]
                ys = [pt[1] for pt in self._map_drag_corners]
                dx = max(-min(xs), min(1.0 - max(xs), dx))
                dy = max(-min(ys), min(1.0 - max(ys), dy))
                corners = [(x + dx, y + dy) for x, y in self._map_drag_corners]
                mapping = OutputMapping(
                    tl=corners[0], tr=corners[1], br=corners[2], bl=corners[3], enabled=True
                )
                self.model.set_output_screen_mapping(screen.id, mapping, emit_changed=False)
            self.mappingEdited.emit()
            self.update()
            return
        screen = self.model.selected_output_screen()
        if self._hit_mapping_corner(pos, screen) is not None:
            self._set_hover_cursor(Qt.CursorShape.SizeFDiagCursor)
        elif self._inside_mapping_quad(pos, screen):
            self._set_hover_cursor(Qt.CursorShape.OpenHandCursor)
        elif self._screen_at(pos) is not None:
            self._set_hover_cursor(Qt.CursorShape.PointingHandCursor)
        else:
            self._set_hover_cursor(None)

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        if self.mode == MODE_MAPPING:
            self._mapping_mouse_press(pos)
            return
        screen = self._screen_at(pos)
        if screen is None:
            return
        self.model.select_output_screen(screen.id)
        crop_edge = self._hit_crop_edge(pos, screen)
        self._drag_screen_id = screen.id
        self._drag_start = QPointF(pos)
        self._drag_crop = CropRect(screen.crop.left, screen.crop.top, screen.crop.right, screen.crop.bottom)
        if crop_edge is not None:
            self._drag_mode = "crop"
            self._drag_edge = crop_edge
            self._set_hover_cursor(Qt.CursorShape.SizeHorCursor)
            return
        if self._screen_rect(screen).contains(pos):
            self._drag_mode = "move"
            self._set_hover_cursor(Qt.CursorShape.ClosedHandCursor)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self.mode == MODE_MAPPING:
            self._mapping_mouse_move(pos)
            return
        if self._drag_mode is None:
            screen = self._screen_at(pos)
            if screen is None:
                self._set_hover_cursor(None)
                return
            edge = self._hit_crop_edge(pos, screen)
            if edge in ("left", "right"):
                self._set_hover_cursor(Qt.CursorShape.SizeHorCursor)
            elif edge in ("top", "bottom"):
                self._set_hover_cursor(Qt.CursorShape.SizeVerCursor)
            elif edge is not None:
                self._set_hover_cursor(Qt.CursorShape.SizeFDiagCursor)
            elif self._screen_rect(screen).contains(pos):
                self._set_hover_cursor(Qt.CursorShape.OpenHandCursor)
            else:
                self._set_hover_cursor(None)
            return
        screen = self.model.output_screen_by_id(self._drag_screen_id)
        if screen is None or self._drag_start is None or self._drag_crop is None:
            return
        nx, ny = self._widget_to_canvas_norm(pos)
        sx, sy = self._widget_to_canvas_norm(self._drag_start)
        if self._drag_mode == "move":
            crop = CropRect(
                self._drag_crop.left,
                self._drag_crop.top,
                self._drag_crop.right,
                self._drag_crop.bottom,
            )
            crop.translate(nx - sx, ny - sy)
            self.model.set_output_screen_crop(screen.id, crop)
            self.mappingEdited.emit()
            self.update()
            return
        if self._drag_mode == "crop" and self._drag_edge:
            crop = CropRect(
                self._drag_crop.left,
                self._drag_crop.top,
                self._drag_crop.right,
                self._drag_crop.bottom,
            )
            edge = self._drag_edge
            if edge in ("left", "tl", "bl"):
                crop.left = nx
            if edge in ("right", "tr", "br"):
                crop.right = nx
            if edge in ("top", "tl", "tr"):
                crop.top = ny
            if edge in ("bottom", "bl", "br"):
                crop.bottom = ny
            self.model.set_output_screen_crop(screen.id, crop)
            self.mappingEdited.emit()
            self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_mode = None
            self._drag_screen_id = None
            self._drag_edge = None
            self._drag_start = None
            self._drag_crop = None
            self._map_drag_corner = None
            self._map_drag_corners = None
            self._set_hover_cursor(None)
            self.mappingEdited.emit()

    def wheelEvent(self, event) -> None:
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.05 if delta > 0 else 1.0 / 1.05
        if self.mode == MODE_MAPPING:
            screen = self.model.selected_output_screen()
            if not self._inside_mapping_quad(event.position(), screen):
                return
            self._seed_mapping(screen)
            self.model.scale_output_screen_mapping(screen.id, factor)
        else:
            self.model.scale_output_screen_crop(self.model.selected_output_screen_id, factor)
        self.mappingEdited.emit()
        self.update()
        event.accept()


class MappingWindow(QWidget):
    """Projection mapping editor: screen layout mode + corner-pin warp mode."""

    closed = pyqtSignal()
    modeChanged = pyqtSignal(str)

    def __init__(self, model: MixerModel, media_store: MediaStore, parent=None):
        super().__init__(parent)
        self.model = model
        self.media_store = media_store
        self.setWindowTitle("Projection Mapping")
        self.setObjectName("videoMixerMappingWindow")
        self.setWindowFlags(Qt.WindowType.Window)
        self.resize(1100, 680)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        title = QLabel("CANVAS MAP")
        title.setObjectName("propTitle")
        toolbar.addWidget(title)

        self.btn_mode_screens = QToolButton()
        self.btn_mode_screens.setObjectName("mixerToolBtn")
        self.btn_mode_screens.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.btn_mode_screens.setText("Screens")
        self.btn_mode_screens.setCheckable(True)
        self.btn_mode_screens.setChecked(True)
        self.btn_mode_screens.setToolTip(
            "Screens mode — arrange outputs on the canvas: move, scale, crop"
        )
        self.btn_mode_screens.clicked.connect(lambda: self._on_mode_clicked(MODE_SCREENS))
        toolbar.addWidget(self.btn_mode_screens)

        self.btn_mode_mapping = QToolButton()
        self.btn_mode_mapping.setObjectName("mixerToolBtn")
        self.btn_mode_mapping.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.btn_mode_mapping.setText("Mapping")
        self.btn_mode_mapping.setCheckable(True)
        self.btn_mode_mapping.setToolTip(
            "Mapping mode — drag the four picture vertices to warp the output"
        )
        self.btn_mode_mapping.clicked.connect(lambda: self._on_mode_clicked(MODE_MAPPING))
        toolbar.addWidget(self.btn_mode_mapping)

        canvas_label = QLabel("CANVAS")
        canvas_label.setObjectName("propTitle")
        toolbar.addWidget(canvas_label)
        self.canvas_w = FloatValueStepper(
            self, 16, 16384, float(self.model.canvas_width), step=1, decimals=0, value_width=56
        )
        self.canvas_h = FloatValueStepper(
            self, 16, 16384, float(self.model.canvas_height), step=1, decimals=0, value_width=56
        )
        self.canvas_w.setToolTip("Unified canvas width")
        self.canvas_h.setToolTip("Unified canvas height")
        self.canvas_w.valueChanged.connect(self._on_canvas_size_changed)
        self.canvas_h.valueChanged.connect(self._on_canvas_size_changed)
        toolbar.addWidget(self.canvas_w)
        mul = QLabel("×")
        mul.setObjectName("propAxis")
        toolbar.addWidget(mul)
        toolbar.addWidget(self.canvas_h)

        self.btn_canvas_x3 = QToolButton()
        self.btn_canvas_x3.setObjectName("mixerToolBtn")
        self.btn_canvas_x3.setText("×3")
        self.btn_canvas_x3.setToolTip("Set canvas to 1920×3 × 1080")
        self.btn_canvas_x3.clicked.connect(self._set_canvas_triple)
        toolbar.addWidget(self.btn_canvas_x3)

        self.screen_combo = QComboBox()
        self.screen_combo.setObjectName("mixerScreenCombo")
        self.screen_combo.setMinimumWidth(120)
        self.screen_combo.currentIndexChanged.connect(self._on_screen_chosen)
        toolbar.addWidget(self.screen_combo)

        self.btn_add = QToolButton()
        self.btn_add.setObjectName("mixerToolBtn")
        self.btn_add.setText("Add")
        self.btn_add.setToolTip("Add mapping screen")
        self.btn_add.clicked.connect(self._add_screen)
        toolbar.addWidget(self.btn_add)

        self.btn_delete = QToolButton()
        self.btn_delete.setObjectName("mixerToolBtn")
        self.btn_delete.setText("Delete")
        self.btn_delete.setToolTip("Delete selected mapping screen")
        self.btn_delete.clicked.connect(self._delete_screen)
        toolbar.addWidget(self.btn_delete)

        monitor_label = QLabel("OUT")
        monitor_label.setObjectName("propTitle")
        toolbar.addWidget(monitor_label)
        self.monitor_combo = QComboBox()
        self.monitor_combo.setObjectName("mixerScreenCombo")
        self.monitor_combo.setMinimumWidth(180)
        self.monitor_combo.currentIndexChanged.connect(self._on_monitor_chosen)
        toolbar.addWidget(self.monitor_combo, 1)
        root.addLayout(toolbar)

        self.screens_bar = QWidget()
        transform_bar = QHBoxLayout(self.screens_bar)
        transform_bar.setContentsMargins(0, 0, 0, 0)
        transform_bar.setSpacing(6)
        scale_label = QLabel("Scale")
        scale_label.setObjectName("propTitle")
        transform_bar.addWidget(scale_label)
        self.scale_stepper = FloatValueStepper(
            self, 5.0, 100.0, 100.0, step=1.0, decimals=0, value_width=48
        )
        self.scale_stepper.setToolTip("Uniform scale of the selected screen on the canvas (%)")
        self.scale_stepper.valueChanged.connect(self._on_scale_changed)
        transform_bar.addWidget(self.scale_stepper)

        width_label = QLabel("W")
        width_label.setObjectName("propTitle")
        transform_bar.addWidget(width_label)
        self.width_stepper = FloatValueStepper(
            self, 5.0, 100.0, 100.0, step=1.0, decimals=0, value_width=48
        )
        self.width_stepper.setToolTip("Screen width on the canvas (%)")
        self.width_stepper.valueChanged.connect(self._on_width_changed)
        transform_bar.addWidget(self.width_stepper)

        height_label = QLabel("H")
        height_label.setObjectName("propTitle")
        transform_bar.addWidget(height_label)
        self.height_stepper = FloatValueStepper(
            self, 5.0, 100.0, 100.0, step=1.0, decimals=0, value_width=48
        )
        self.height_stepper.setToolTip("Screen height on the canvas (%)")
        self.height_stepper.valueChanged.connect(self._on_height_changed)
        transform_bar.addWidget(self.height_stepper)

        self.btn_reset = QToolButton()
        self.btn_reset.setObjectName("mixerToolBtn")
        self.btn_reset.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.btn_reset.setText("Reset")
        self.btn_reset.setToolTip("Reset selected screen to the full canvas")
        self.btn_reset.clicked.connect(self._reset)
        transform_bar.addWidget(self.btn_reset)

        self.btn_fit = QToolButton()
        self.btn_fit.setObjectName("mixerToolBtn")
        self.btn_fit.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.btn_fit.setText("Fit")
        self.btn_fit.setToolTip("Fit selected screen to the full canvas")
        self.btn_fit.clicked.connect(self._fit)
        transform_bar.addWidget(self.btn_fit)

        hint = QLabel("Drag screen · crop edges · wheel scale · Esc close")
        hint.setObjectName("mixerTimeLabel")
        hint.setStyleSheet(
            f"color: {get_token('colors.text_muted', '#7d8b9c')}; font-size: 11px;"
        )
        transform_bar.addWidget(hint)
        transform_bar.addStretch(1)
        root.addWidget(self.screens_bar)

        self.mapping_bar = QWidget()
        mapping_bar = QHBoxLayout(self.mapping_bar)
        mapping_bar.setContentsMargins(0, 0, 0, 0)
        mapping_bar.setSpacing(6)
        warp_label = QLabel("WARP")
        warp_label.setObjectName("propTitle")
        mapping_bar.addWidget(warp_label)
        self.btn_reset_warp = QToolButton()
        self.btn_reset_warp.setObjectName("mixerToolBtn")
        self.btn_reset_warp.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self.btn_reset_warp.setText("Reset warp")
        self.btn_reset_warp.setToolTip("Remove corner-pin warp of the selected screen")
        self.btn_reset_warp.clicked.connect(self._reset_warp)
        mapping_bar.addWidget(self.btn_reset_warp)
        mapping_hint = QLabel(
            "Drag corner vertices · drag inside picture to shift (within frame) · "
            "wheel over picture to scale · Esc close"
        )
        mapping_hint.setObjectName("mixerTimeLabel")
        mapping_hint.setStyleSheet(
            f"color: {get_token('colors.text_muted', '#7d8b9c')}; font-size: 11px;"
        )
        mapping_bar.addWidget(mapping_hint)
        mapping_bar.addStretch(1)
        root.addWidget(self.mapping_bar)

        self.canvas = MappingCanvas(model, media_store, self)
        self.canvas.mappingEdited.connect(self._on_canvas_edited)
        root.addWidget(self.canvas, 1)

        self._updating_controls = False
        self.model.outputMappingChanged.connect(self._on_mapping_changed)
        self.model.changed.connect(self._sync_screen_controls)
        self.refresh_monitors()
        self._sync_screen_controls()
        self._sync_transform_readout()
        self._sync_mode_controls()

    @property
    def mode(self) -> str:
        return self.canvas.mode

    def set_mode(self, mode: str) -> None:
        if mode not in (MODE_SCREENS, MODE_MAPPING):
            self._sync_mode_controls()
            return
        changed = self.canvas.mode != mode
        self.canvas.set_mode(mode)
        self._sync_mode_controls()
        if changed:
            self.modeChanged.emit(mode)

    def _on_mode_clicked(self, mode: str) -> None:
        self.set_mode(mode)
        self._sync_mode_controls()

    def _sync_mode_controls(self) -> None:
        mapping = self.canvas.mode == MODE_MAPPING
        self.btn_mode_screens.setChecked(not mapping)
        self.btn_mode_mapping.setChecked(mapping)
        self.screens_bar.setVisible(not mapping)
        self.mapping_bar.setVisible(mapping)

    def _reset_warp(self) -> None:
        self.model.reset_output_screen_mapping(self.model.selected_output_screen_id)
        self.canvas.update()
        self._sync_transform_readout()

    def refresh(self) -> None:
        if self.isVisible():
            self.canvas.update()

    def refresh_monitors(self) -> None:
        app = QApplication.instance()
        screens = app.screens() if app is not None else []
        selected = self.model.selected_output_screen()
        self.monitor_combo.blockSignals(True)
        self.monitor_combo.clear()
        self.monitor_combo.addItem("Not assigned", None)
        select = 0
        for index, screen in enumerate(screens):
            geo = screen.geometry()
            label = f"{screen.name()} ({geo.width()}×{geo.height()})"
            if app is not None and screen is app.primaryScreen():
                label += " · primary"
            self.monitor_combo.addItem(label, screen.name())
            if selected.monitor_name and screen.name() == selected.monitor_name:
                select = index + 1
        self.monitor_combo.setCurrentIndex(select)
        self.monitor_combo.blockSignals(False)

    def _sync_canvas_size(self) -> None:
        self._updating_controls = True
        self.canvas_w.set_value(float(self.model.canvas_width))
        self.canvas_h.set_value(float(self.model.canvas_height))
        self._updating_controls = False

    def _sync_screen_controls(self) -> None:
        ids = [screen.id for screen in self.model.output_screens]
        names = [screen.name for screen in self.model.output_screens]
        current_ids = [self.screen_combo.itemData(i) for i in range(self.screen_combo.count())]
        current_names = [self.screen_combo.itemText(i) for i in range(self.screen_combo.count())]
        self._updating_controls = True
        if ids != current_ids or names != current_names:
            self.screen_combo.blockSignals(True)
            self.screen_combo.clear()
            for screen in self.model.output_screens:
                self.screen_combo.addItem(screen.name, screen.id)
            self.screen_combo.blockSignals(False)
        select = 0
        for index, screen in enumerate(self.model.output_screens):
            if screen.id == self.model.selected_output_screen_id:
                select = index
                break
        self.screen_combo.blockSignals(True)
        if self.screen_combo.count() > 0:
            self.screen_combo.setCurrentIndex(select)
        self.screen_combo.blockSignals(False)
        self.btn_add.setEnabled(len(self.model.output_screens) < MAX_OUTPUT_SCREENS)
        self.btn_delete.setEnabled(len(self.model.output_screens) > 1)
        self._updating_controls = False
        self._sync_canvas_size()
        self.refresh_monitors()
        self._sync_transform_readout()
        self.canvas.update()

    def _on_mapping_changed(self) -> None:
        self._sync_transform_readout()
        self.canvas.update()

    def _on_canvas_edited(self) -> None:
        self._sync_transform_readout()

    def _on_canvas_size_changed(self, _value: float = 0.0) -> None:
        if self._updating_controls:
            return
        self.model.set_canvas_size(int(self.canvas_w.value()), int(self.canvas_h.value()))
        self.canvas.update()

    def _set_canvas_triple(self) -> None:
        self.model.set_canvas_size(1920 * 3, 1080)
        self._sync_canvas_size()
        self.canvas.update()

    def _on_screen_chosen(self, _index: int = 0) -> None:
        if self._updating_controls:
            return
        screen_id = self.screen_combo.currentData()
        if isinstance(screen_id, str):
            self.model.select_output_screen(screen_id)

    def _on_monitor_chosen(self, _index: int = 0) -> None:
        if self._updating_controls:
            return
        name = self.monitor_combo.currentData()
        monitor = name if isinstance(name, str) else None
        self.model.set_output_screen_monitor(self.model.selected_output_screen_id, monitor)

    def _add_screen(self) -> None:
        self.model.add_output_screen()

    def _delete_screen(self) -> None:
        self.model.remove_output_screen()

    def _sync_transform_readout(self) -> None:
        crop = self.model.selected_output_screen().crop
        width_pct = max(5.0, min(100.0, crop.width() * 100.0))
        height_pct = max(5.0, min(100.0, crop.height() * 100.0))
        scale_pct = max(5.0, min(100.0, min(crop.width(), crop.height()) * 100.0))
        self._updating_controls = True
        self.scale_stepper.set_value(scale_pct)
        self.width_stepper.set_value(width_pct)
        self.height_stepper.set_value(height_pct)
        self._updating_controls = False

    def _apply_axis_scale(self, axis: str, pct: float) -> None:
        if self._updating_controls:
            return
        crop = self.model.selected_output_screen().crop
        target = max(0.05, float(pct) / 100.0)
        if axis == "uniform":
            current = max(1e-6, (crop.width() + crop.height()) / 2.0)
            factor = target / current
            self.model.scale_output_screen_crop(self.model.selected_output_screen_id, factor)
        elif axis == "x":
            current = max(1e-6, crop.width())
            self.model.scale_output_screen_crop(
                self.model.selected_output_screen_id, target / current, 1.0
            )
        else:
            current = max(1e-6, crop.height())
            self.model.scale_output_screen_crop(
                self.model.selected_output_screen_id, 1.0, target / current
            )
        self.canvas.update()

    def _on_scale_changed(self, pct: float) -> None:
        self._apply_axis_scale("uniform", pct)

    def _on_width_changed(self, pct: float) -> None:
        self._apply_axis_scale("x", pct)

    def _on_height_changed(self, pct: float) -> None:
        self._apply_axis_scale("y", pct)

    def _reset(self) -> None:
        self.model.reset_output_screen_crop()
        self.canvas.update()
        self._sync_transform_readout()

    def _fit(self) -> None:
        self.model.reset_output_screen_crop()
        self.canvas.update()
        self._sync_transform_readout()

    def keyPressEvent(self, event: QKeyEvent) -> None:
        if event.key() == Qt.Key.Key_Escape:
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def closeEvent(self, event: QCloseEvent) -> None:
        self.closed.emit()
        super().closeEvent(event)

    def release(self) -> None:
        self.canvas.release()
