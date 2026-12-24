from __future__ import annotations

from typing import TYPE_CHECKING

import numpy as np
from PyQt6.QtCore import Qt, QPointF, QRectF, pyqtSignal
from PyQt6.QtGui import (
    QColor,
    QImage,
    QLinearGradient,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
    QPixmap,
)
from PyQt6.QtWidgets import QWidget

from app.video_mixer.compositor import layer_aabb, layer_corners
from app.video_mixer.model import OutputMapping

if TYPE_CHECKING:
    from app.video_mixer.media_store import MediaStore
    from app.video_mixer.model import MixerModel, OutputScreen

_HANDLE = 8.0


def frame_to_qimage(frame: np.ndarray) -> QImage | None:
    if frame is None or frame.ndim != 3:
        return None
    h, w, c = frame.shape
    if w <= 0 or h <= 0:
        return None
    arr = np.ascontiguousarray(frame)
    if c >= 4:
        img = QImage(arr.data, w, h, w * 4, QImage.Format.Format_RGBA8888)
    else:
        img = QImage(arr.data, w, h, w * 3, QImage.Format.Format_RGB888)
    if img.isNull():
        return None
    return img.copy()


def view_params(model: MixerModel, vw: int, vh: int) -> tuple[float, float, float]:
    cw = float(max(1, model.canvas_width))
    ch = float(max(1, model.canvas_height))
    scale = min(vw / cw, vh / ch)
    offset_x = (vw - cw * scale) / 2.0
    offset_y = (vh - ch * scale) / 2.0
    return scale, offset_x, offset_y


class MixerCanvasWidget(QWidget):
    """Software compositor: paints scene layers with QPainter (reliable on all platforms)."""

    def __init__(
        self,
        model: MixerModel,
        media_store: MediaStore,
        parent=None,
        *,
        scene_role: str = "preview",
        show_adorner: bool = False,
    ):
        super().__init__(parent)
        self.model = model
        self.media_store = media_store
        self.scene_role = scene_role
        self.show_adorner = show_adorner
        self.setMinimumHeight(80)
        self.setAutoFillBackground(False)
        self.setAttribute(Qt.WidgetAttribute.WA_OpaquePaintEvent, True)

    def _scene_id(self) -> str | None:
        if self.scene_role == "main":
            return self.model.main_scene_id
        return self.model.preview_scene_id

    def _paint_scene(self):
        if self.scene_role == "main":
            return self.model.program_scene()
        return self.model.preview_scene()

    def canvas_to_widget(self, canvas_x: float, canvas_y: float) -> tuple[float, float]:
        scale, ox, oy = view_params(self.model, self.width(), self.height())
        return ox + canvas_x * scale, oy + canvas_y * scale

    def widget_to_canvas(self, widget_x: float, widget_y: float) -> tuple[float, float]:
        scale, ox, oy = view_params(self.model, self.width(), self.height())
        if scale <= 0:
            return 0.0, 0.0
        return (widget_x - ox) / scale, (widget_y - oy) / scale

    def _paint_canvas(self, painter: QPainter) -> None:
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QColor("#000000"))

        scale, ox, oy = view_params(self.model, self.width(), self.height())
        cw = self.model.canvas_width
        ch = self.model.canvas_height

        # Letterbox canvas bounds
        canvas_rect = QRectF(ox, oy, cw * scale, ch * scale)
        painter.fillRect(canvas_rect, QColor("#101010"))
        painter.setClipRect(canvas_rect)

        scene = self._paint_scene()
        if scene is not None:
            painter.save()
            painter.translate(ox, oy)
            painter.scale(scale, scale)
            for layer in scene.layers:
                if not layer.visible or layer.file_missing:
                    continue
                media = self.media_store.get(layer.id)
                if media is None or media.width <= 0:
                    continue
                t = layer.transform
                painter.save()
                painter.translate(t.x, t.y)
                painter.rotate(t.rotation)
                painter.scale(t.scale_x, t.scale_y)
                painter.translate(-t.anchor_x * media.width, -t.anchor_y * media.height)
                if media.pixmap is not None and not media.pixmap.isNull():
                    painter.drawPixmap(0, 0, media.pixmap)
                elif media.frame is not None:
                    image = frame_to_qimage(media.frame)
                    if image is not None and not image.isNull():
                        painter.drawImage(0, 0, image)
                painter.restore()
            painter.restore()

        painter.setClipping(False)
        # Canvas border
        painter.setPen(QPen(QColor("#404040")))
        painter.drawRect(canvas_rect)

        if self.show_adorner:
            self._draw_adorner(painter)

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        self._paint_canvas(painter)
        painter.end()

    def _draw_adorner(self, painter: QPainter) -> None:
        layer = self.model.selected_layer()
        if layer is None or not layer.visible or layer.file_missing:
            return
        media = self.media_store.get(layer.id)
        if media is None or media.width <= 0 or media.height <= 0:
            return
        corners = layer_corners(layer.transform, media.width, media.height)
        widget_pts = [QPointF(*self.canvas_to_widget(x, y)) for x, y in corners]
        pen = QPen(QColor("#ffffff"))
        pen.setStyle(Qt.PenStyle.DashLine)
        pen.setWidth(1)
        painter.setPen(pen)
        for i in range(4):
            painter.drawLine(widget_pts[i], widget_pts[(i + 1) % 4])
        handles = _handle_points(widget_pts)
        painter.setBrush(QColor("#ffffff"))
        painter.setPen(QPen(QColor("#000000")))
        for pt in handles.values():
            painter.drawRect(QRectF(pt.x() - _HANDLE / 2, pt.y() - _HANDLE / 2, _HANDLE, _HANDLE))

    def release(self) -> None:
        pass


def _handle_points(widget_pts: list[QPointF]) -> dict[str, QPointF]:
    tl, tr, br, bl = widget_pts
    return {
        "tl": tl,
        "tr": tr,
        "br": br,
        "bl": bl,
        "tm": QPointF((tl.x() + tr.x()) / 2, (tl.y() + tr.y()) / 2),
        "bm": QPointF((bl.x() + br.x()) / 2, (bl.y() + br.y()) / 2),
        "lm": QPointF((tl.x() + bl.x()) / 2, (tl.y() + bl.y()) / 2),
        "rm": QPointF((tr.x() + br.x()) / 2, (tr.y() + br.y()) / 2),
    }


class MainGLWidget(MixerCanvasWidget):
    """MAIN SCREEN view with optional crossfade between scenes."""

    def __init__(self, model: MixerModel, media_store: MediaStore, parent=None):
        super().__init__(model, media_store, parent, scene_role="main", show_adorner=False)
        self._fade_from: QPixmap | None = None
        self._fade_t: float = 1.0
        self._fade_duration_ms: int = 0
        self._fade_elapsed_ms: int = 0
        self._hold_outgoing: bool = False
        self._fade_incoming: QPixmap | None = None

    def capture_current(self) -> QPixmap:
        """Opaque widget-sized snapshot of the current program look."""
        return self._render_plate()

    def begin_transition_hold(self, outgoing: QPixmap) -> None:
        """Deprecated hold path — prefer live main during preload."""
        self._fade_from = outgoing
        self._fade_t = 0.0
        self._fade_elapsed_ms = 0
        self._fade_duration_ms = 0
        self._hold_outgoing = True
        self.update()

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
        """Advance crossfade; return True if still animating."""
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

    def _render_plate(self, target: QPixmap | None = None) -> QPixmap:
        """Paint the current look at native DPI so the dissolve stays sharp."""
        dpr = max(1.0, float(self.devicePixelRatioF()))
        width = max(1, round(self.width() * dpr))
        height = max(1, round(self.height() * dpr))
        plate = target
        if plate is None or plate.isNull() or plate.width() != width or plate.height() != height:
            plate = QPixmap(width, height)
        plate.setDevicePixelRatio(1.0)
        plate.fill(QColor("#000000"))
        painter = QPainter(plate)
        painter.scale(dpr, dpr)
        self._paint_canvas(painter)
        painter.end()
        plate.setDevicePixelRatio(dpr)
        return plate

    def _incoming_plate(self) -> QPixmap:
        plate = self._render_plate(self._fade_incoming)
        self._fade_incoming = plate
        return plate

    def paintEvent(self, event: QPaintEvent) -> None:
        if self._fade_from is None or (self._fade_t >= 1.0 and not self._hold_outgoing):
            super().paintEvent(event)
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, False)
        painter.fillRect(self.rect(), QColor("#000000"))

        # Dissolve: keep the outgoing plate fully opaque and fade the new look
        # on top. Dual-opacity over black dipped to grey on similar scenes.
        if not self._fade_from.isNull():
            painter.setOpacity(1.0)
            painter.drawPixmap(self.rect(), self._fade_from)

        if not self._hold_outgoing and self._fade_t > 0.0:
            incoming = self._incoming_plate()
            if not incoming.isNull():
                painter.setOpacity(self._fade_t)
                painter.drawPixmap(self.rect(), incoming)

        painter.setOpacity(1.0)
        painter.end()


def mapping_dest_polygon(mapping, width: int, height: int) -> "QPolygonF":
    from PyQt6.QtGui import QPolygonF

    w = float(max(1, width))
    h = float(max(1, height))
    pts = []
    for x, y in mapping.corners():
        pts.append(QPointF(x * w, y * h))
    return QPolygonF(pts)


def letterbox_norm_corners(model: MixerModel, width: int, height: int) -> list[tuple[float, float]]:
    """Normalized corners of the letterboxed canvas rect inside a viewport."""
    vw = max(1, width)
    vh = max(1, height)
    scale, ox, oy = view_params(model, vw, vh)
    cw = float(model.canvas_width) * scale
    ch = float(model.canvas_height) * scale
    return [
        (ox / vw, oy / vh),
        ((ox + cw) / vw, oy / vh),
        ((ox + cw) / vw, (oy + ch) / vh),
        (ox / vw, (oy + ch) / vh),
    ]


def letterbox_plate_rect(plate: QPixmap, width: int, height: int) -> QRectF:
    vw = float(max(1, width))
    vh = float(max(1, height))
    pw = float(max(1, plate.width()))
    ph = float(max(1, plate.height()))
    scale = min(vw / pw, vh / ph)
    dw = pw * scale
    dh = ph * scale
    return QRectF((vw - dw) / 2.0, (vh - dh) / 2.0, dw, dh)


def letterbox_plate_norm_corners(plate: QPixmap, width: int, height: int) -> list[tuple[float, float]]:
    rect = letterbox_plate_rect(plate, width, height)
    vw = float(max(1, width))
    vh = float(max(1, height))
    return [
        (rect.left() / vw, rect.top() / vh),
        (rect.right() / vw, rect.top() / vh),
        (rect.right() / vw, rect.bottom() / vh),
        (rect.left() / vw, rect.bottom() / vh),
    ]


def letterbox_aspect_norm_corners(aspect: float, width: int, height: int) -> list[tuple[float, float]]:
    """Normalized corners of a picture of the given aspect letterboxed in a viewport."""
    vw = float(max(1, width))
    vh = float(max(1, height))
    aspect = max(1e-6, float(aspect))
    scale = min(vw / aspect, vh)
    dw = aspect * scale
    dh = scale
    left = (vw - dw) / 2.0
    top = (vh - dh) / 2.0
    return [
        (left / vw, top / vh),
        ((left + dw) / vw, top / vh),
        ((left + dw) / vw, (top + dh) / vh),
        (left / vw, (top + dh) / vh),
    ]


def crop_plate(plate: QPixmap, crop) -> QPixmap:
    if plate.isNull() or crop is None or crop.is_full():
        return plate
    pw = max(1, plate.width())
    ph = max(1, plate.height())
    x = int(round(crop.left * pw))
    y = int(round(crop.top * ph))
    r = int(round(crop.right * pw))
    b = int(round(crop.bottom * ph))
    x = max(0, min(pw - 1, x))
    y = max(0, min(ph - 1, y))
    r = max(x + 1, min(pw, r))
    b = max(y + 1, min(ph, b))
    return plate.copy(x, y, r - x, b - y)


def apply_edge_blend(plate: QPixmap, fades: dict[str, float]) -> QPixmap:
    if plate.isNull():
        return plate
    left = float(fades.get("left", 0.0))
    right = float(fades.get("right", 0.0))
    top = float(fades.get("top", 0.0))
    bottom = float(fades.get("bottom", 0.0))
    if left <= 1e-4 and right <= 1e-4 and top <= 1e-4 and bottom <= 1e-4:
        return plate
    w = max(1, plate.width())
    h = max(1, plate.height())
    image = plate.toImage().convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    mask = QImage(w, h, QImage.Format.Format_ARGB32_Premultiplied)
    mask.fill(QColor(255, 255, 255, 255))
    mp = QPainter(mask)
    mp.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)

    def _fade_x(start: float, end: float, from_alpha: int, to_alpha: int) -> None:
        gradient = QLinearGradient(start, 0.0, end, 0.0)
        gradient.setColorAt(0.0, QColor(255, 255, 255, from_alpha))
        gradient.setColorAt(1.0, QColor(255, 255, 255, to_alpha))
        mp.fillRect(QRectF(min(start, end), 0.0, abs(end - start), float(h)), gradient)

    def _fade_y(start: float, end: float, from_alpha: int, to_alpha: int) -> None:
        gradient = QLinearGradient(0.0, start, 0.0, end)
        gradient.setColorAt(0.0, QColor(255, 255, 255, from_alpha))
        gradient.setColorAt(1.0, QColor(255, 255, 255, to_alpha))
        mp.fillRect(QRectF(0.0, min(start, end), float(w), abs(end - start)), gradient)

    if left > 1e-4:
        _fade_x(0.0, left * w, 0, 255)
    if right > 1e-4:
        _fade_x(w * (1.0 - right), float(w), 255, 0)
    if top > 1e-4:
        _fade_y(0.0, top * h, 0, 255)
    if bottom > 1e-4:
        _fade_y(h * (1.0 - bottom), float(h), 255, 0)
    mp.end()
    painter = QPainter(image)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    painter.drawImage(0, 0, mask)
    painter.end()
    return QPixmap.fromImage(image)


def prepare_screen_plate(canvas_plate: QPixmap, screen: OutputScreen, screens: list[OutputScreen]) -> QPixmap:
    from app.video_mixer.model import blend_fades_for_screen

    cropped = crop_plate(canvas_plate, screen.crop)
    return apply_edge_blend(cropped, blend_fades_for_screen(screen, screens))


def render_program_plate(model: MixerModel, media_store: MediaStore, target: QPixmap | None = None) -> QPixmap:
    """Program look at canvas resolution (fills the pixmap, no letterbox)."""
    cw = max(1, int(model.canvas_width))
    ch = max(1, int(model.canvas_height))
    plate = target
    if plate is None or plate.isNull() or plate.width() != cw or plate.height() != ch:
        plate = QPixmap(cw, ch)
    plate.fill(QColor("#000000"))
    painter = QPainter(plate)
    painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    scene = model.program_scene()
    if scene is not None:
        for layer in scene.layers:
            if not layer.visible or layer.file_missing:
                continue
            media = media_store.get(layer.id)
            if media is None or media.width <= 0:
                continue
            t = layer.transform
            painter.save()
            painter.translate(t.x, t.y)
            painter.rotate(t.rotation)
            painter.scale(t.scale_x, t.scale_y)
            painter.translate(-t.anchor_x * media.width, -t.anchor_y * media.height)
            if media.pixmap is not None and not media.pixmap.isNull():
                painter.drawPixmap(0, 0, media.pixmap)
            elif media.frame is not None:
                image = frame_to_qimage(media.frame)
                if image is not None and not image.isNull():
                    painter.drawImage(0, 0, image)
            painter.restore()
    painter.end()
    return plate


class OutputGLWidget(MainGLWidget):
    """Physical output with Main crossfade and optional projection mapping warp."""

    def __init__(
        self,
        model: MixerModel,
        media_store: MediaStore,
        parent=None,
        *,
        screen_id: str | None = None,
    ):
        super().__init__(model, media_store, parent)
        self.show_mapping_handles = False
        self.mapping_edit_enabled = False
        self.screen_id = screen_id
        self._canvas_plate: QPixmap | None = None
        self._screen_plate: QPixmap | None = None
        self._map_drag_mode: str | None = None
        self._map_drag_corner: int | None = None
        self._map_drag_start: QPointF | None = None
        self._map_drag_corners: list[tuple[float, float]] | None = None
        self._map_hover_cursor: Qt.CursorShape | None = None
        self.setMouseTracking(True)

    def output_screen(self) -> OutputScreen:
        screen = self.model.output_screen_by_id(self.screen_id)
        return screen or self.model.primary_output_screen()

    def _render_canvas_content(self, target: QPixmap | None = None) -> QPixmap:
        """Program look at canvas resolution (fills the pixmap, no letterbox)."""
        return render_program_plate(self.model, self.media_store, target)

    def _screen_content(self, canvas_plate: QPixmap) -> QPixmap:
        return prepare_screen_plate(canvas_plate, self.output_screen(), self.model.output_screens)

    def _draw_mapped(self, painter: QPainter, plate: QPixmap) -> None:
        from PyQt6.QtGui import QPolygonF, QTransform

        screen = self.output_screen()
        mapping = screen.mapping
        vw = max(1, self.width())
        vh = max(1, self.height())
        if plate.isNull():
            return
        if not mapping.enabled or mapping.is_identity():
            dest = letterbox_plate_rect(plate, vw, vh)
            painter.drawPixmap(dest.toRect(), plate)
            return

        src = QPolygonF(
            [
                QPointF(0.0, 0.0),
                QPointF(float(plate.width()), 0.0),
                QPointF(float(plate.width()), float(plate.height())),
                QPointF(0.0, float(plate.height())),
            ]
        )
        dst = mapping_dest_polygon(mapping, vw, vh)
        xform = QTransform()
        if not QTransform.quadToQuad(src, dst, xform):
            painter.drawPixmap(self.rect(), plate)
            return
        painter.save()
        painter.setTransform(xform, combine=True)
        painter.drawPixmap(0, 0, plate)
        painter.restore()

    def _base_mapping_corners(self) -> list[tuple[float, float]]:
        """Normalized quad of the unwarped (letterboxed) picture inside the output."""
        vw = max(1, self.width())
        vh = max(1, self.height())
        plate = self._screen_plate
        if plate is not None and not plate.isNull() and plate.width() > 0 and plate.height() > 0:
            return letterbox_plate_norm_corners(plate, vw, vh)
        screen = self.output_screen()
        cw = float(max(1, self.model.canvas_width))
        ch = float(max(1, self.model.canvas_height))
        aspect = (cw * screen.crop.width()) / max(1e-6, ch * screen.crop.height())
        return letterbox_aspect_norm_corners(aspect, vw, vh)

    def _mapping_corners(self) -> list[tuple[float, float]]:
        """Editable quad corners (normalized to the output widget)."""
        mapping = self.output_screen().mapping
        if mapping.enabled and not mapping.is_identity():
            corners = mapping.corners()
        else:
            corners = self._base_mapping_corners()
        return [(float(x), float(y)) for x, y in corners]

    def _mapping_points(self) -> list[QPointF]:
        vw = max(1, self.width())
        vh = max(1, self.height())
        return [QPointF(x * vw, y * vh) for x, y in self._mapping_corners()]

    def _norm_from_widget(self, pos: QPointF) -> tuple[float, float]:
        return pos.x() / max(1, self.width()), pos.y() / max(1, self.height())

    def _hit_mapping_corner(self, pos: QPointF) -> int | None:
        radius = _HANDLE + 4.0
        for index, pt in enumerate(self._mapping_points()):
            if abs(pos.x() - pt.x()) <= radius and abs(pos.y() - pt.y()) <= radius:
                return index
        return None

    def _inside_mapping_quad(self, pos: QPointF) -> bool:
        from PyQt6.QtGui import QPolygonF

        return QPolygonF(self._mapping_points()).containsPoint(pos, Qt.FillRule.OddEvenFill)

    def _seed_mapping(self) -> list[tuple[float, float]]:
        """Materialize the displayed (letterboxed) quad into the mapping before dragging."""
        screen = self.output_screen()
        corners = self._mapping_corners()
        mapping = screen.mapping
        if not mapping.enabled or mapping.is_identity():
            mapping.enabled = True
            mapping.tl, mapping.tr, mapping.br, mapping.bl = corners  # type: ignore[misc]
            self.model.set_output_screen_mapping(screen.id, mapping, emit_changed=False)
        return corners

    def _clear_mapping_drag(self) -> None:
        self._map_drag_mode = None
        self._map_drag_corner = None
        self._map_drag_start = None
        self._map_drag_corners = None

    def _set_mapping_cursor(self, shape: Qt.CursorShape | None) -> None:
        # Avoid SizeAllCursor: macOS Qt bitmap can SIGTRAP during mouseMove.
        if shape == self._map_hover_cursor:
            return
        self._map_hover_cursor = shape
        if shape is None:
            self.unsetCursor()
        else:
            self.setCursor(shape)

    def _draw_mapping_overlay(self, painter: QPainter) -> None:
        screen = self.output_screen()
        pts = self._mapping_points()
        color = QColor(screen.color)
        pen = QPen(color)
        pen.setWidth(2)
        painter.setPen(pen)
        for i in range(4):
            painter.drawLine(pts[i], pts[(i + 1) % 4])
        painter.setBrush(color)
        painter.setPen(QPen(QColor("#000000")))
        for pt in pts:
            painter.drawRect(QRectF(pt.x() - _HANDLE / 2, pt.y() - _HANDLE / 2, _HANDLE, _HANDLE))

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if not self.mapping_edit_enabled or event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        pos = event.position()
        index = self._hit_mapping_corner(pos)
        if index is not None:
            self._map_drag_corners = self._seed_mapping()
            self._map_drag_mode = "corner"
            self._map_drag_corner = index
            self._map_drag_start = QPointF(pos)
            self._set_mapping_cursor(Qt.CursorShape.SizeFDiagCursor)
            event.accept()
            return
        if self._inside_mapping_quad(pos):
            self._map_drag_corners = self._seed_mapping()
            self._map_drag_mode = "move"
            self._map_drag_start = QPointF(pos)
            self._set_mapping_cursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        if self._map_drag_mode is None:
            if not self.mapping_edit_enabled:
                super().mouseMoveEvent(event)
                return
            if self._hit_mapping_corner(pos) is not None:
                self._set_mapping_cursor(Qt.CursorShape.SizeFDiagCursor)
            elif self._inside_mapping_quad(pos):
                self._set_mapping_cursor(Qt.CursorShape.OpenHandCursor)
            else:
                self._set_mapping_cursor(None)
            return
        screen = self.output_screen()
        if self._map_drag_start is None:
            return
        nx, ny = self._norm_from_widget(pos)
        sx, sy = self._norm_from_widget(self._map_drag_start)
        if self._map_drag_mode == "corner" and self._map_drag_corner is not None:
            self.model.update_output_screen_mapping_corner(
                screen.id, self._map_drag_corner, nx, ny
            )
        elif self._map_drag_mode == "move" and self._map_drag_corners is not None:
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
        self.update()
        event.accept()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton and self._map_drag_mode is not None:
            self._clear_mapping_drag()
            self._set_mapping_cursor(None)
            self.update()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def wheelEvent(self, event) -> None:
        if not self.mapping_edit_enabled or not self._inside_mapping_quad(event.position()):
            super().wheelEvent(event)
            return
        delta = event.angleDelta().y()
        if delta == 0:
            return
        factor = 1.03 if delta > 0 else 1.0 / 1.03
        screen = self.output_screen()
        self._seed_mapping()
        self.model.scale_output_screen_mapping(screen.id, factor)
        self.update()
        event.accept()

    def capture_current(self) -> QPixmap:
        """Snapshot of what is currently shown (for crossfade)."""
        dpr = max(1.0, float(self.devicePixelRatioF()))
        width = max(1, round(self.width() * dpr))
        height = max(1, round(self.height() * dpr))
        plate = QPixmap(width, height)
        plate.setDevicePixelRatio(1.0)
        plate.fill(QColor("#000000"))
        painter = QPainter(plate)
        painter.scale(dpr, dpr)
        content = self._render_canvas_content(self._canvas_plate)
        self._canvas_plate = content
        screen_plate = self._screen_content(content)
        self._screen_plate = screen_plate
        self._draw_mapped(painter, screen_plate)
        painter.end()
        plate.setDevicePixelRatio(dpr)
        return plate

    def paintEvent(self, event: QPaintEvent) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.fillRect(self.rect(), QColor("#000000"))

        fading = self._fade_from is not None and (self._fade_t < 1.0 or self._hold_outgoing)
        if fading and not self._fade_from.isNull():
            # Outgoing was captured already mapped into widget space.
            painter.setOpacity(1.0)
            painter.drawPixmap(self.rect(), self._fade_from)
            if not self._hold_outgoing and self._fade_t > 0.0:
                content = self._render_canvas_content(self._canvas_plate)
                self._canvas_plate = content
                screen_plate = self._screen_content(content)
                self._screen_plate = screen_plate
                painter.setOpacity(self._fade_t)
                # Draw incoming into an intermediate mapped plate for correct dissolve.
                dpr = max(1.0, float(self.devicePixelRatioF()))
                iw = max(1, round(self.width() * dpr))
                ih = max(1, round(self.height() * dpr))
                incoming = self._fade_incoming
                if incoming is None or incoming.isNull() or incoming.width() != iw or incoming.height() != ih:
                    incoming = QPixmap(iw, ih)
                incoming.setDevicePixelRatio(1.0)
                incoming.fill(QColor("#000000"))
                ip = QPainter(incoming)
                ip.scale(dpr, dpr)
                self._draw_mapped(ip, screen_plate)
                ip.end()
                incoming.setDevicePixelRatio(dpr)
                self._fade_incoming = incoming
                painter.drawPixmap(self.rect(), incoming)
            painter.setOpacity(1.0)
        else:
            content = self._render_canvas_content(self._canvas_plate)
            self._canvas_plate = content
            screen_plate = self._screen_content(content)
            self._screen_plate = screen_plate
            self._draw_mapped(painter, screen_plate)

        if self.show_mapping_handles:
            self._draw_mapping_overlay(painter)
        painter.end()


class PreviewGLWidget(MixerCanvasWidget):
    """Interactive PREVIEW with selection handles."""

    transformEdited = pyqtSignal()

    def __init__(self, model: MixerModel, media_store: MediaStore, parent=None):
        super().__init__(model, media_store, parent, scene_role="preview", show_adorner=True)
        self.setMouseTracking(True)
        self._drag_mode: str | None = None
        self._drag_start_canvas: QPointF | None = None
        self._drag_start_transform = None
        self._hover_cursor: Qt.CursorShape | None = None

    def _set_hover_cursor(self, shape: Qt.CursorShape | None) -> None:
        if shape == self._hover_cursor:
            return
        self._hover_cursor = shape
        if shape is None:
            self.unsetCursor()
        else:
            self.setCursor(shape)

    def _hit_handle(self, pos: QPointF) -> str | None:
        layer = self.model.selected_layer()
        if layer is None:
            return None
        media = self.media_store.get(layer.id)
        if media is None or media.width <= 0:
            return None
        corners = layer_corners(layer.transform, media.width, media.height)
        widget_pts = [QPointF(*self.canvas_to_widget(x, y)) for x, y in corners]
        for name, pt in _handle_points(widget_pts).items():
            if abs(pos.x() - pt.x()) <= _HANDLE and abs(pos.y() - pt.y()) <= _HANDLE:
                return name
        return None

    def _hit_layer(self, canvas_x: float, canvas_y: float) -> str | None:
        scene = self.model.preview_scene()
        if scene is None:
            return None
        for layer in reversed(scene.layers):
            if not layer.visible or layer.file_missing:
                continue
            media = self.media_store.get(layer.id)
            if media is None or media.width <= 0:
                continue
            x0, y0, x1, y1 = layer_aabb(layer.transform, media.width, media.height)
            if x0 <= canvas_x <= x1 and y0 <= canvas_y <= y1:
                return layer.id
        return None

    def mousePressEvent(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position()
        handle = self._hit_handle(pos)
        cx, cy = self.widget_to_canvas(pos.x(), pos.y())

        if handle:
            layer = self.model.selected_layer()
            if layer is None:
                return
            self._drag_mode = f"scale_{handle}"
            self._drag_start_canvas = QPointF(cx, cy)
            t = layer.transform
            self._drag_start_transform = (t.x, t.y, t.scale_x, t.scale_y)
            return

        hit = self._hit_layer(cx, cy)
        if hit:
            self.model.select_layer(hit)
            layer = self.model.selected_layer()
            if layer is None:
                return
            self._drag_mode = "move"
            self._drag_start_canvas = QPointF(cx, cy)
            self._drag_start_transform = (
                layer.transform.x,
                layer.transform.y,
                layer.transform.scale_x,
                layer.transform.scale_y,
            )
            self.update()
        else:
            self.model.select_layer(None)
            self.update()

    def mouseMoveEvent(self, event: QMouseEvent) -> None:
        pos = event.position()
        cx, cy = self.widget_to_canvas(pos.x(), pos.y())

        if self._drag_mode is None:
            # Avoid SizeAllCursor: macOS Qt builds it as a bitmap and can SIGTRAP
            # in QImage::toCGImage (invalid colorspace) during mouseMove.
            if self._hit_handle(pos):
                self._set_hover_cursor(Qt.CursorShape.SizeFDiagCursor)
            elif self._hit_layer(cx, cy):
                self._set_hover_cursor(Qt.CursorShape.OpenHandCursor)
            else:
                self._set_hover_cursor(None)
            return

        layer = self.model.selected_layer()
        if layer is None or self._drag_start_canvas is None or self._drag_start_transform is None:
            return

        if self._drag_mode == "move":
            self._set_hover_cursor(Qt.CursorShape.ClosedHandCursor)
        elif self._drag_mode.startswith("scale_"):
            self._set_hover_cursor(Qt.CursorShape.SizeFDiagCursor)

        dx = cx - self._drag_start_canvas.x()
        dy = cy - self._drag_start_canvas.y()
        ox, oy, osx, osy = self._drag_start_transform

        if self._drag_mode == "move":
            self.model.update_transform(layer.id, x=ox + dx, y=oy + dy)
        elif self._drag_mode.startswith("scale_"):
            media = self.media_store.get(layer.id)
            if media is None or media.width <= 0:
                return
            ref = max(media.width, media.height) * 0.5
            factor = max(0.05, 1.0 + (dx + dy) / max(ref, 1.0))
            self.model.update_transform(layer.id, scale_x=osx * factor, scale_y=osy * factor)

        self.transformEdited.emit()
        self.update()

    def mouseReleaseEvent(self, event: QMouseEvent) -> None:
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_mode = None
            self._drag_start_canvas = None
            self._drag_start_transform = None
            self._set_hover_cursor(None)
