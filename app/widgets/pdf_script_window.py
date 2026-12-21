"""Continuous PDF pages with playlist notes. A dropped track becomes a full-width line."""

from __future__ import annotations

import json
import os
from pathlib import Path

from PyQt6.QtCore import (
    QBuffer,
    QByteArray,
    QEvent,
    QFileSystemWatcher,
    QIODevice,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QTimer,
    pyqtSignal,
)
from PyQt6.QtGui import (
    QColor,
    QFont,
    QFontMetrics,
    QHideEvent,
    QImage,
    QKeyEvent,
    QPainter,
    QPainterPath,
    QPalette,
    QPen,
    QShowEvent,
)
from PyQt6.QtPdf import QPdfDocument
from PyQt6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from app.script_sheet import (
    ScriptCue,
    ScriptStroke,
    clamp_unit,
    clamp01,
    cue_from_track,
    cues_from_state,
    new_cue_id,
    normalize_script,
    strokes_from_state,
)
from app.ui.file_dialog import pick_open_file
from app.ui.tokens import get_token
from app.widgets.pdf_deck_overlay import PdfDeckOverlay
from app.widgets.playlist_widget import TRACK_MIME

_MARGIN = 16
_PAGE_GAP = 20
_RENDER_CAP = 4096
_INK_TOOLS = ("pointer", "marquee", "pen", "highlight", "eraser")
_INK_COLORS = (
    ("#c62828", "Red"),
    ("#212121", "Black"),
    ("#757575", "Gray"),
    ("#1565c0", "Blue"),
    ("#2e7d32", "Green"),
    ("#6a1b9a", "Purple"),
    ("#ef6c00", "Orange"),
)

def _parse_track_mime(mime) -> tuple[int, list[int]] | None:
    if not mime.hasFormat(TRACK_MIME):
        return None
    try:
        data = json.loads(bytes(mime.data(TRACK_MIME)).decode("utf-8"))
        playlist_num = int(data["playlist"])
        rows = [int(row) for row in (data.get("rows") or []) if int(row) >= 0]
    except (TypeError, ValueError, KeyError, json.JSONDecodeError, UnicodeError):
        return None
    if not rows:
        return None
    return playlist_num, rows


def _pdf_path_from_mime(mime) -> str | None:
    if not mime.hasUrls():
        return None
    for url in mime.urls():
        path = url.toLocalFile()
        if path.lower().endswith(".pdf") and os.path.isfile(path):
            return path
    return None


def _same_path(left: str, right: str) -> bool:
    if not left and not right:
        return True
    if not left or not right:
        return False
    try:
        return os.path.abspath(left) == os.path.abspath(right)
    except OSError:
        return left == right


def _ui_font(size: int = 10) -> QFont:
    family = get_token("typography.font_family_ui", "Arial").split(",")[0].strip()
    return QFont(family or "Arial", size)


class _ElidingLabel(QLabel):
    """Single-line label that keeps the toolbar from growing with the file name."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.setMinimumWidth(48)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QColor(get_token("colors.text_primary", "#e2e2e4")))
        painter.setFont(self.font())
        metrics = QFontMetrics(self.font())
        text = metrics.elidedText(self.text(), Qt.TextElideMode.ElideMiddle, max(0, self.width() - 2))
        painter.drawText(
            self.rect(),
            int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft),
            text,
        )


class PdfPageCanvas(QWidget):
    """Every PDF page in one column, plus cue marks. Drops create hints."""

    edited = pyqtSignal()
    trackFocusRequested = pyqtSignal(str)
    cueInspectRequested = pyqtSignal(str, QPoint)
    pdfDropped = pyqtSignal(str)
    zoomRequested = pyqtSignal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("scriptPageCanvas")
        self.setAcceptDrops(True)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._cues: list[ScriptCue] = []
        self._pages: list[QRectF] = []
        self._images: dict[int, QImage] = {}
        self._message = ""
        self._drop_page: int | None = None
        self._selected_id: str | None = None
        self._selected_ids: set[str] = set()
        self._marquee_origin: QPointF | None = None
        self._marquee_rect: QRectF | None = None
        self._drag_targets: set[str] = set()
        self._drag_origin_anchors: dict[str, QPointF] = {}
        self._track_info = None
        self._resolve_drop = None
        self._font = _ui_font(10)
        self._press_cue: ScriptCue | None = None
        self._press_pos = QPointF()
        self._drag_offset = QPointF()
        self._dragging = False
        self._reorder_dirty = False
        self._drop_norm: tuple[float, float] | None = None
        self._drop_count = 0
        self._drag_pdf: str | None = None
        self._drag_mime: tuple[int, list[int]] | None = None
        self._drop_label = ""
        self._describe_drop = None
        self._has_document = False
        self._document_preview = False
        self._strokes: list[ScriptStroke] = []
        self._tool = "pointer"
        self._ink_color = _INK_COLORS[0][0]
        self._ink_width = 2.8
        self._active_stroke: ScriptStroke | None = None
        self._erase_dirty = False

    def set_document_preview(self, enabled: bool) -> None:
        self._document_preview = bool(enabled)
        self.update()

    def bind(self, cues: list[ScriptCue], strokes: list[ScriptStroke] | None = None) -> None:
        self._cues = cues
        if strokes is not None:
            self._strokes = strokes
        self._clear_selection()
        self._press_cue = None
        self._dragging = False
        self._active_stroke = None
        self._marquee_origin = None
        self._marquee_rect = None
        self.update()

    def _clear_selection(self) -> None:
        self._selected_id = None
        self._selected_ids.clear()

    def _apply_selection(self, cue_ids: set[str]) -> None:
        cleaned = {str(cid) for cid in cue_ids if any(c.id == cid for c in self._cues)}
        self._selected_ids = cleaned
        if not cleaned:
            self._selected_id = None
            return
        if self._selected_id in cleaned:
            return
        self._selected_id = next(iter(cleaned))

    def _select_single(self, cue: ScriptCue | None) -> None:
        if cue is None:
            self._clear_selection()
        else:
            self._selected_ids = {cue.id}
            self._selected_id = cue.id

    def set_tool(self, tool: str) -> None:
        value = str(tool or "pointer")
        if value not in _INK_TOOLS:
            value = "pointer"
        if value == self._tool:
            return
        self._tool = value
        self._active_stroke = None
        self._press_cue = None
        self._dragging = False
        self._marquee_origin = None
        self._marquee_rect = None
        self._drag_targets.clear()
        self._drag_origin_anchors.clear()
        self.setCursor(self._tool_cursor())
        self.update()

    def tool(self) -> str:
        return self._tool

    def set_ink_color(self, color: str) -> None:
        text = str(color or "").strip()
        if text.startswith("#"):
            self._ink_color = text

    def set_ink_width(self, width: float) -> None:
        self._ink_width = max(1.0, min(18.0, float(width)))

    def strokes(self) -> list[ScriptStroke]:
        return self._strokes

    def _tool_cursor(self) -> Qt.CursorShape:
        if self._tool == "eraser":
            return Qt.CursorShape.PointingHandCursor
        if self._tool in ("pen", "highlight", "marquee"):
            return Qt.CursorShape.CrossCursor
        return Qt.CursorShape.ArrowCursor

    def set_services(self, track_info, resolve_drop, describe_drop=None) -> None:
        self._track_info = track_info
        self._resolve_drop = resolve_drop
        self._describe_drop = describe_drop

    def page_rects(self) -> list[QRectF]:
        return self._pages

    def page_rect(self, page: int) -> QRectF:
        if 0 <= page < len(self._pages):
            return self._pages[page]
        return QRectF()

    def set_document_layout(self, rects: list[QRectF], width: int, height: int) -> None:
        self._pages = list(rects)
        self.setFixedSize(max(1, int(width)), max(1, int(height)))
        self.update()

    def set_page_image(self, page: int, image: QImage) -> None:
        if image.isNull():
            self._images.pop(int(page), None)
        else:
            self._images[int(page)] = image
        self.update()

    def drop_image(self, page: int) -> None:
        if self._images.pop(int(page), None) is not None:
            self.update()

    def clear_images(self) -> None:
        if not self._images:
            return
        self._images.clear()
        self.update()

    def set_message(self, text: str) -> None:
        self._message = text
        if text:
            self._images.clear()
        self.update()

    def set_has_document(self, has_document: bool) -> None:
        self._has_document = bool(has_document)
        self.update()

    def remove_selected(self) -> None:
        if not self._selected_ids:
            return
        drop = set(self._selected_ids)
        before = len(self._cues)
        self._cues[:] = [cue for cue in self._cues if cue.id not in drop]
        if len(self._cues) == before:
            return
        self._clear_selection()
        self._press_cue = None
        self.update()
        self.edited.emit()

    def remove_page(self, page: int) -> None:
        before_cues = len(self._cues)
        before_strokes = len(self._strokes)
        self._cues[:] = [cue for cue in self._cues if cue.page != page]
        self._strokes[:] = [stroke for stroke in self._strokes if stroke.page != page]
        self._clear_selection()
        self._press_cue = None
        self._active_stroke = None
        if len(self._cues) == before_cues and len(self._strokes) == before_strokes:
            return
        self.update()
        self.edited.emit()

    def place_tracks(self, page: int, x: float, y: float, tracks: list[dict]) -> None:
        rect = self.page_rect(page)
        if not tracks or rect.height() <= 1:
            return
        step = 26.0 / rect.height()
        placed: list[ScriptCue] = []
        for index, track in enumerate(tracks):
            cue = cue_from_track(track, page, x, y + index * step)
            if cue is None:
                continue
            self._cues.append(cue)
            placed.append(cue)
        if not placed:
            return
        self._select_single(placed[-1])
        self.update()
        self.edited.emit()

    def refresh(self) -> None:
        self.update()

    def _cues_on(self, page: int) -> list[ScriptCue]:
        return [cue for cue in self._cues if cue.page == page]

    def _strokes_on(self, page: int) -> list[ScriptStroke]:
        return [stroke for stroke in self._strokes if stroke.page == page]

    def _paint_stroke(self, painter: QPainter, stroke: ScriptStroke, rect: QRectF) -> None:
        if len(stroke.points) < 1 or rect.width() <= 1 or rect.height() <= 1:
            return
        color = QColor(stroke.color)
        if not color.isValid():
            color = QColor("#c62828")
        if stroke.kind == "highlight":
            color.setAlpha(120)
            width = max(8.0, float(stroke.width))
        else:
            width = max(1.0, float(stroke.width))
        pen = QPen(color, width)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        points = [
            QPointF(
                rect.left() + clamp01(x) * rect.width(),
                rect.top() + clamp01(y) * rect.height(),
            )
            for x, y in stroke.points
        ]
        if len(points) == 1:
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(color)
            painter.drawEllipse(points[0], width * 0.5, width * 0.5)
            return
        # One path keeps alpha joins continuous (segment drawLine + RoundCap looks like dots).
        path = QPainterPath(points[0])
        for point in points[1:]:
            path.lineTo(point)
        painter.drawPath(path)

    def _page_point(self, pos: QPointF) -> tuple[int, float, float] | None:
        page = self._page_at(pos)
        if page is None:
            return None
        rect = self._pages[page]
        if rect.width() <= 1 or rect.height() <= 1:
            return None
        return (
            page,
            clamp01((pos.x() - rect.left()) / rect.width()),
            clamp01((pos.y() - rect.top()) / rect.height()),
        )

    def _erase_near(self, pos: QPointF) -> bool:
        page_point = self._page_point(pos)
        if page_point is None:
            return False
        page, x, y = page_point
        rect = self._pages[page]
        # ~12 px hit radius in page-normalized units.
        radius = 12.0 / max(rect.width(), rect.height())
        radius_sq = radius * radius
        removed = False
        keep: list[ScriptStroke] = []
        for stroke in self._strokes:
            if stroke.page != page:
                keep.append(stroke)
                continue
            hit = False
            for px, py in stroke.points:
                dx = px - x
                dy = py - y
                if dx * dx + dy * dy <= radius_sq:
                    hit = True
                    break
            if hit:
                removed = True
            else:
                keep.append(stroke)
        if removed:
            self._strokes[:] = keep
        return removed

    def _page_at(self, pos: QPointF, *, sloppy: bool = False) -> int | None:
        for index, rect in enumerate(self._pages):
            if rect.contains(pos):
                return index
        if not sloppy or not self._pages:
            return None
        for index, rect in enumerate(self._pages):
            if rect.top() <= pos.y() <= rect.bottom():
                return index
        best = 0
        best_dy = abs(pos.y() - self._pages[0].center().y())
        for index, rect in enumerate(self._pages[1:], start=1):
            dy = abs(pos.y() - rect.center().y())
            if dy < best_dy:
                best = index
                best_dy = dy
        return best

    def _cue_by_id(self, cue_id: str) -> ScriptCue | None:
        for cue in self._cues:
            if cue.id == cue_id:
                return cue
        return None

    def _appearance(self, cue: ScriptCue) -> tuple[str, str, bool, bool, bool, str]:
        info = self._track_info(cue.track_id) if self._track_info else None
        if isinstance(info, dict):
            label = str(info.get("label") or cue.label or "Untitled").strip() or "Untitled"
            color = str(info.get("color") or cue.color or "")
            channel = str(info.get("channel") or "").strip()
            return (
                label,
                color,
                False,
                bool(info.get("empty")),
                bool(info.get("sample")),
                channel,
            )
        return cue.label or "Untitled", cue.color, True, False, False, ""

    def _layout(
        self, cue: ScriptCue, rect: QRectF
    ) -> tuple[QPointF, QRectF, str, QRectF, str]:
        anchor = QPointF(
            rect.left() + cue.x * rect.width(),
            rect.top() + cue.y * rect.height(),
        )
        label, _color, missing, _empty, _sample, channel = self._appearance(cue)
        if missing:
            label = f"{label} · not in playlist"
        metrics = QFontMetrics(self._font)
        shown = metrics.elidedText(label, Qt.TextElideMode.ElideRight, 220)
        text_w = metrics.horizontalAdvance(shown)
        width = text_w + 16
        channel_shown = ""
        channel_w = 0.0
        if channel:
            channel_shown = metrics.elidedText(channel, Qt.TextElideMode.ElideRight, 84)
            channel_w = metrics.horizontalAdvance(channel_shown) + 12
        gap = 4.0 if channel_w else 0.0
        total = width + gap + channel_w
        height = 20.0
        x = anchor.x()
        if x + total > rect.right() - 6:
            x = rect.right() - 6 - total
        x = max(rect.left() + 4, x)
        top = anchor.y() - height / 2
        top = max(rect.top() + 2, min(top, rect.bottom() - height - 2))
        chip = QRectF(x, top, width, height)
        channel_chip = (
            QRectF(chip.right() + gap, top, channel_w, height)
            if channel_w
            else QRectF()
        )
        return anchor, chip, shown, channel_chip, channel_shown

    def _hit(self, pos: QPointF) -> ScriptCue | None:
        page = self._page_at(pos)
        if page is None:
            return None
        rect = self._pages[page]
        if rect.width() <= 1 or rect.height() <= 1:
            return None
        best: ScriptCue | None = None
        best_dy = 10.0
        for cue in reversed(self._cues_on(page)):
            anchor, chip, _shown, channel_chip, _channel = self._layout(cue, rect)
            if chip.adjusted(-3, -3, 3, 3).contains(pos):
                return cue
            if channel_chip.width() > 0 and channel_chip.adjusted(-3, -3, 3, 3).contains(pos):
                return cue
            _label, _color, _missing, _empty, sample, _channel_name = self._appearance(cue)
            if sample:
                continue
            if pos.x() < rect.left() or pos.x() > rect.right():
                continue
            dy = abs(pos.y() - anchor.y())
            if dy < best_dy:
                best = cue
                best_dy = dy
        return best

    def _cue_bounds(self, cue: ScriptCue, page_rect: QRectF) -> QRectF:
        anchor, chip, _shown, channel_chip, _channel = self._layout(cue, page_rect)
        bounds = chip
        if channel_chip.width() > 1:
            bounds = bounds.united(channel_chip)
        line = QRectF(
            page_rect.left(),
            anchor.y() - 10.0,
            page_rect.width(),
            20.0,
        )
        return bounds.united(line)

    def _cues_in_rect(self, area: QRectF) -> set[str]:
        if area.width() < 1.0 and area.height() < 1.0:
            return set()
        norm = area.normalized()
        hits: set[str] = set()
        for cue in self._cues:
            page_rect = self.page_rect(cue.page)
            if page_rect.width() <= 1 or page_rect.height() <= 1:
                continue
            if not norm.intersects(self._cue_bounds(cue, page_rect)):
                continue
            hits.add(cue.id)
        return hits

    def _norm_at(self, pos: QPointF) -> tuple[int, float, float] | None:
        page = self._page_at(pos)
        if page is None:
            return None
        rect = self._pages[page]
        if rect.width() <= 1 or rect.height() <= 1:
            return None
        return (
            page,
            clamp_unit((pos.x() - rect.left()) / rect.width()),
            clamp_unit((pos.y() - rect.top()) / rect.height()),
        )

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        painter.fillRect(self.rect(), QColor(get_token("colors.bg_black", "#121316")))
        if not self._pages:
            self._paint_message(painter, QRectF())
            painter.end()
            return
        for index, rect in enumerate(self._pages):
            self._paint_sheet(painter, index, rect)
        if self._marquee_rect is not None and self._tool == "marquee":
            box = self._marquee_rect.normalized()
            accent = QColor(get_token("colors.accent", "#3d7cff"))
            fill = QColor(accent)
            fill.setAlpha(48)
            painter.setPen(QPen(accent, 1, Qt.PenStyle.DashLine))
            painter.setBrush(fill)
            painter.drawRect(box)
        if self._message:
            self._paint_message(painter, self._pages[0])
        painter.end()

    def _paint_sheet(self, painter: QPainter, page: int, rect: QRectF) -> None:
        if rect.width() <= 1 or rect.height() <= 1:
            return
        shadow = rect.translated(0, 3)
        painter.fillRect(shadow.adjusted(2, 2, 2, 4), QColor(0, 0, 0, 70))
        painter.fillRect(rect, QColor("#f7f6f3"))
        image = self._images.get(page)
        if image is not None and not image.isNull():
            painter.drawImage(rect, image)
        painter.setPen(QPen(QColor(0, 0, 0, 40), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(rect.adjusted(0, 0, -1, -1))
        if self._drop_norm is not None and self._drop_page == page:
            self._paint_drop_guide(painter, rect)
        for stroke in self._strokes_on(page):
            self._paint_stroke(painter, stroke, rect)
        if (
            self._active_stroke is not None
            and self._active_stroke.page == page
            and self._active_stroke.points
        ):
            self._paint_stroke(painter, self._active_stroke, rect)
        cues = self._cues_on(page)
        ordered = [cue for cue in cues if cue.id not in self._selected_ids]
        ordered.extend(cue for cue in cues if cue.id in self._selected_ids)
        for cue in ordered:
            self._paint_cue(painter, cue, rect)

    def _paint_message(self, painter: QPainter, rect: QRectF) -> None:
        if self._message:
            text = self._message
        elif self._document_preview:
            text = "Select a PDF from the playlist,\nor drop one here."
        else:
            text = (
                "Open a PDF.\n"
                "Drop a playlist track on the page to leave a note."
            )
        painter.setFont(_ui_font(12))
        on_page = rect.width() > 1
        painter.setPen(
            QColor("#3c3e44")
            if on_page
            else QColor(get_token("colors.text_secondary", "#b6b6ba"))
        )
        bounds = rect if on_page else QRectF(self.rect().adjusted(32, 32, -32, -32))
        painter.drawText(
            bounds,
            int(Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap),
            text,
        )

    def _paint_drop_guide(self, painter: QPainter, rect: QRectF) -> None:
        if self._drop_norm is None:
            return
        y = rect.top() + self._drop_norm[1] * rect.height()
        color = QColor(get_token("colors.accent", "#3ec4d0"))
        painter.setPen(QPen(color, 2))
        painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
        label = self._drop_label or "Track"
        painter.setFont(self._font)
        metrics = QFontMetrics(self._font)
        shown = metrics.elidedText(label, Qt.TextElideMode.ElideRight, 220)
        width = metrics.horizontalAdvance(shown) + 16
        chip = QRectF(rect.left() + 12, y - 10, width, 20)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(20, 20, 22, 230))
        painter.drawRoundedRect(chip, 4, 4)
        painter.setPen(color)
        painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), shown)

    def _paint_cue(self, painter: QPainter, cue: ScriptCue, rect: QRectF) -> None:
        if rect.width() <= 1:
            return
        anchor, chip, shown, channel_chip, channel_shown = self._layout(cue, rect)
        _label, color_hex, missing, empty, sample, _channel = self._appearance(cue)
        accent = QColor(color_hex) if color_hex.startswith("#") else QColor(
            get_token("colors.accent", "#3ec4d0")
        )
        if not accent.isValid():
            accent = QColor(get_token("colors.accent", "#3ec4d0"))
        if missing:
            accent = QColor(get_token("colors.text_muted", "#8c8c92"))
        elif empty:
            accent = QColor(get_token("colors.accent_red", "#c45c5c"))
        elif sample:
            accent = QColor("#e0a15a")
        selected = cue.id in self._selected_ids
        if selected:
            accent = QColor("#ff3b3b")
        if sample and not missing:
            painter.setPen(Qt.PenStyle.NoPen)
            if selected:
                glow = QColor(accent)
                glow.setAlpha(90)
                painter.setBrush(glow)
                painter.drawRoundedRect(chip.adjusted(-6, -5, 6, 5), 6, 6)
            painter.setBrush(accent)
            painter.drawRoundedRect(chip, 4, 4)
            painter.setFont(self._font)
            painter.setPen(QColor("#ffffff") if selected else QColor("#1c140c"))
            painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), shown)
            self._paint_channel_chip(painter, channel_chip, channel_shown)
            return
        if empty and not missing:
            wash = QColor(accent)
            wash.setAlpha(150 if selected else 48)
            painter.fillRect(QRectF(rect.left(), anchor.y() - 12, rect.width(), 24), wash)
        elif selected:
            wash = QColor(accent)
            wash.setAlpha(70)
            painter.fillRect(QRectF(rect.left(), anchor.y() - 10, rect.width(), 20), wash)
        painter.setOpacity(0.55 if missing else 1.0)
        line = QPen(accent, 4 if selected else 1.6)
        if missing:
            line.setStyle(Qt.PenStyle.DashLine)
        painter.setPen(line)
        painter.drawLine(QPointF(rect.left(), anchor.y()), QPointF(rect.right(), anchor.y()))

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(accent if selected else QColor(20, 22, 26, 235))
        painter.drawRoundedRect(chip, 4, 4)
        painter.setPen(QPen(QColor("#ffffff") if selected else accent, 2 if selected else 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(chip.adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
        painter.setFont(self._font)
        if selected:
            painter.setPen(QColor("#ffffff"))
        elif missing:
            painter.setPen(QColor(get_token("colors.text_muted", "#8c8c92")))
        else:
            painter.setPen(QColor("#f4f4f5"))
        painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), shown)
        painter.setOpacity(1.0)
        self._paint_channel_chip(painter, channel_chip, channel_shown)

    def _paint_channel_chip(self, painter: QPainter, chip: QRectF, shown: str) -> None:
        if chip.width() <= 1 or not shown:
            return
        painter.save()
        painter.setOpacity(1.0)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(32, 36, 42))
        painter.drawRoundedRect(chip, 4, 4)
        painter.setPen(QPen(QColor("#6e747e"), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(chip.adjusted(0.5, 0.5, -0.5, -0.5), 4, 4)
        painter.setFont(self._font)
        painter.setPen(QColor("#8d939c"))
        painter.drawText(chip, int(Qt.AlignmentFlag.AlignCenter), shown)
        painter.restore()

    def _anchor_point(self, cue: ScriptCue) -> QPointF:
        rect = self.page_rect(cue.page)
        return QPointF(
            rect.left() + cue.x * rect.width(),
            rect.top() + cue.y * rect.height(),
        )

    def _place_anchor_point(self, cue: ScriptCue, anchor: QPointF) -> None:
        page = self._page_at(anchor, sloppy=True)
        if page is None:
            page = cue.page
        rect = self.page_rect(page)
        if rect.width() <= 1 or rect.height() <= 1:
            return
        cue.page = page
        cue.x = clamp_unit((anchor.x() - rect.left()) / rect.width())
        cue.y = clamp_unit((anchor.y() - rect.top()) / rect.height())

    def _move_anchor(self, cue: ScriptCue, pos: QPointF) -> None:
        self._place_anchor_point(cue, pos - self._drag_offset)

    def _prepare_drag_targets(self, cue: ScriptCue) -> None:
        if cue.id in self._selected_ids and len(self._selected_ids) > 1:
            self._drag_targets = set(self._selected_ids)
            self._selected_id = cue.id
        else:
            self._drag_targets = {cue.id}

    def _raise_cues_for_drag(self, ids: set[str]) -> bool:
        if not ids:
            return False
        picked = [cue for cue in self._cues if cue.id in ids]
        if not picked:
            return False
        rest = [cue for cue in self._cues if cue.id not in ids]
        ordered = rest + picked
        if ordered == self._cues:
            return False
        self._cues[:] = ordered
        return True

    def _begin_cue_drag(self, cue: ScriptCue, pos: QPointF) -> None:
        self._prepare_drag_targets(cue)
        self._press_cue = cue
        self._press_pos = pos
        anchor = self._anchor_point(cue)
        self._drag_offset = pos - anchor
        self._dragging = False
        self._drag_origin_anchors.clear()
        self._reorder_dirty = self._raise_cues_for_drag(self._drag_targets)
        self._marquee_origin = None
        self._marquee_rect = None

    def _move_drag_group(self, pos: QPointF) -> None:
        if not self._drag_targets:
            return
        if not self._drag_origin_anchors:
            self._drag_origin_anchors = {
                cue.id: self._anchor_point(cue)
                for cue in self._cues
                if cue.id in self._drag_targets
            }
        delta = pos - self._press_pos
        for cue in self._cues:
            origin = self._drag_origin_anchors.get(cue.id)
            if origin is None:
                continue
            self._place_anchor_point(cue, origin + delta)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            if self._tool in ("pen", "highlight", "eraser", "marquee"):
                if self._tool == "marquee":
                    self._marquee_origin = None
                    self._marquee_rect = None
                    self.update()
                event.accept()
                return
            self._delete_at(event.position())
            event.accept()
            return
        if event.button() != Qt.MouseButton.LeftButton:
            return
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        pos = event.position()
        if self._tool == "marquee":
            cue = self._hit(pos)
            if cue is not None and cue.id in self._selected_ids:
                if len(self._selected_ids) == 1:
                    self._select_single(cue)
                self._begin_cue_drag(cue, pos)
                self.update()
                event.accept()
                return
            self._marquee_origin = pos
            self._marquee_rect = QRectF(pos, pos)
            self._press_cue = None
            self._dragging = False
            self._drag_targets.clear()
            self.update()
            event.accept()
            return
        if self._tool in ("pen", "highlight"):
            page_point = self._page_point(pos)
            if page_point is None:
                return
            page, x, y = page_point
            kind = "highlight" if self._tool == "highlight" else "pen"
            color = self._ink_color
            width = 12.0 if kind == "highlight" else self._ink_width
            self._active_stroke = ScriptStroke(
                id=new_cue_id(),
                page=page,
                color=color,
                width=width,
                points=[(x, y)],
                kind=kind,
            )
            self._select_single(None)
            self.update()
            event.accept()
            return
        if self._tool == "eraser":
            self._erase_dirty = self._erase_near(pos)
            if self._erase_dirty:
                self.update()
            event.accept()
            return
        cue = self._hit(pos)
        if cue is None:
            if self._selected_ids:
                self._clear_selection()
                self.update()
            return
        if cue.id not in self._selected_ids:
            self._select_single(cue)
        self._begin_cue_drag(cue, pos)
        self.update()

    def mouseMoveEvent(self, event):
        pos = event.position()
        if (
            self._tool == "marquee"
            and self._marquee_origin is not None
            and event.buttons() & Qt.MouseButton.LeftButton
        ):
            self._marquee_rect = QRectF(self._marquee_origin, pos).normalized()
            self.update()
            event.accept()
            return
        if self._tool in ("pen", "highlight") and self._active_stroke is not None:
            if event.buttons() & Qt.MouseButton.LeftButton:
                page_point = self._page_point(pos)
                if page_point is not None and page_point[0] == self._active_stroke.page:
                    _page, x, y = page_point
                    last = self._active_stroke.points[-1]
                    if abs(last[0] - x) + abs(last[1] - y) >= 0.0015:
                        self._active_stroke.points.append((x, y))
                        self.update()
            event.accept()
            return
        if self._tool == "eraser" and event.buttons() & Qt.MouseButton.LeftButton:
            if self._erase_near(pos):
                self._erase_dirty = True
                self.update()
            event.accept()
            return
        if self._press_cue is not None and event.buttons() & Qt.MouseButton.LeftButton:
            if not self._dragging:
                delta = pos - self._press_pos
                if abs(delta.x()) + abs(delta.y()) < 4:
                    return
                self._dragging = True
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            if len(self._drag_targets) > 1:
                self._move_drag_group(pos)
            else:
                self._move_anchor(self._press_cue, pos)
            self.update()
            return
        if self._tool == "pointer":
            hit = self._hit(pos)
            self.setCursor(
                Qt.CursorShape.OpenHandCursor
                if hit is not None
                else Qt.CursorShape.ArrowCursor
            )
        elif self._tool == "marquee":
            hit = self._hit(pos)
            self.setCursor(
                Qt.CursorShape.OpenHandCursor
                if hit is not None and hit.id in self._selected_ids
                else Qt.CursorShape.CrossCursor
            )
        else:
            self.setCursor(self._tool_cursor())

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._press_cue is not None:
            cue = self._press_cue
            dragged = self._dragging
            dirty = dragged or self._reorder_dirty
            self._press_cue = None
            self._dragging = False
            self._drag_targets.clear()
            self._drag_origin_anchors.clear()
            self._reorder_dirty = False
            self.setCursor(self._tool_cursor())
            if dirty:
                self.edited.emit()
            if (
                not dragged
                and self._tool == "pointer"
                and cue.id in self._selected_ids
                and len(self._selected_ids) == 1
            ):
                self.trackFocusRequested.emit(cue.track_id)
            self.update()
            event.accept()
            return
        if self._tool == "marquee":
            rect = self._marquee_rect
            self._marquee_origin = None
            self._marquee_rect = None
            if rect is not None:
                mods = event.modifiers()
                hits = self._cues_in_rect(rect)
                if mods & Qt.KeyboardModifier.ShiftModifier:
                    merged = set(self._selected_ids)
                    merged.update(hits)
                    self._apply_selection(merged)
                else:
                    self._apply_selection(hits)
            self.update()
            event.accept()
            return
        if self._tool in ("pen", "highlight"):
            stroke = self._active_stroke
            self._active_stroke = None
            if stroke is not None and stroke.points:
                self._strokes.append(stroke)
                self.edited.emit()
            self.update()
            event.accept()
            return
        if self._tool == "eraser":
            if self._erase_dirty:
                self._erase_dirty = False
                self.edited.emit()
            event.accept()
            return
    def mouseDoubleClickEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._tool not in ("pointer",):
            event.accept()
            return
        cue = self._hit(event.position())
        self._press_cue = None
        self._dragging = False
        self._reorder_dirty = False
        if cue is None:
            return
        self._select_single(cue)
        _anchor, chip, _shown, channel_chip, _channel = self._layout(
            cue, self.page_rect(cue.page)
        )
        edge = channel_chip if channel_chip.width() > 1 else chip
        anchor = self.mapToGlobal(QPoint(int(edge.right()), int(edge.top())))
        self.cueInspectRequested.emit(cue.track_id, anchor)
        self.update()
        event.accept()

    def keyPressEvent(self, event: QKeyEvent):
        if event.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            if self._tool in ("pointer", "marquee"):
                self.remove_selected()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape and self._tool != "pointer":
            if self._tool == "marquee":
                self._marquee_origin = None
                self._marquee_rect = None
            self.set_tool("pointer")
            event.accept()
            return
        super().keyPressEvent(event)

    def contextMenuEvent(self, event):
        if self._tool not in ("pointer",):
            event.accept()
            return
        self._delete_at(QPointF(event.pos()))
        event.accept()

    def _delete_at(self, pos: QPointF) -> None:
        cue = self._hit(pos)
        if cue is None:
            return
        self._select_single(cue)
        self.remove_selected()

    def wheelEvent(self, event):
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            delta = event.angleDelta().y() or int(event.pixelDelta().y())
            if delta:
                self.zoomRequested.emit(1 if delta > 0 else -1)
            event.accept()
            return
        area = self.parentWidget()
        while area is not None and not isinstance(area, QScrollArea):
            area = area.parentWidget()
        if area is None:
            event.ignore()
            return
        area.wheelEvent(event)
        event.accept()

    def dragEnterEvent(self, event):
        mime = event.mimeData()
        self._drag_pdf = _pdf_path_from_mime(mime)
        allow_cues = self._has_document and self._resolve_drop is not None
        self._drag_mime = _parse_track_mime(mime) if allow_cues else None
        self._drop_label = self._preview_label()
        if self._drag_pdf or self._drag_mime:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            return
        event.ignore()

    def dragMoveEvent(self, event):
        if self._drag_pdf and not self._drag_mime:
            self._drop_norm = None
            self._drop_page = None
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.update()
            return
        if self._drag_mime:
            norm = self._norm_at(event.position())
            if norm is not None:
                self._drop_page = norm[0]
                self._drop_norm = (norm[1], norm[2])
                self._drop_count = len(self._drag_mime[1])
                event.setDropAction(Qt.DropAction.CopyAction)
                event.accept()
                self.update()
                return
        self._drop_norm = None
        self._drop_page = None
        event.ignore()
        self.update()

    def dragLeaveEvent(self, event):
        self._clear_drag()
        super().dragLeaveEvent(event)

    def dropEvent(self, event):
        pdf_path = self._drag_pdf
        parsed = self._drag_mime
        norm = self._norm_at(event.position())
        self._clear_drag()
        if pdf_path and not parsed:
            event.setDropAction(Qt.DropAction.CopyAction)
            event.accept()
            self.pdfDropped.emit(pdf_path)
            return
        if not self._has_document or parsed is None or norm is None or self._resolve_drop is None:
            event.ignore()
            return
        playlist_num, rows = parsed
        tracks = self._resolve_drop(playlist_num, rows)
        if not isinstance(tracks, list) or not tracks:
            event.ignore()
            return
        event.setDropAction(Qt.DropAction.CopyAction)
        event.accept()
        self.place_tracks(norm[0], norm[1], norm[2], tracks)

    def _clear_drag(self) -> None:
        self._drag_pdf = None
        self._drag_mime = None
        self._drop_norm = None
        self._drop_page = None
        self._drop_count = 0
        self._drop_label = ""
        self.update()

    def _preview_label(self) -> str:
        parsed = self._drag_mime
        if parsed is None or self._describe_drop is None:
            return "Track" if parsed else ""
        try:
            names = self._describe_drop(parsed[0], parsed[1]) or []
        except Exception:
            names = []
        labels = [str(name).strip() for name in names if str(name).strip()]
        if len(labels) == 1:
            return labels[0]
        if len(labels) > 1:
            return f"{len(labels)} tracks"
        return "Track"


class PdfScriptView(QWidget):
    """PDF pages for the concert script window, or a document preview panel."""

    sheetChanged = pyqtSignal(object)
    trackFocusRequested = pyqtSignal(str)
    cueInspectRequested = pyqtSignal(str, QPoint)
    cueStepRequested = pyqtSignal(int)
    chromeChanged = pyqtSignal(str)
    collapseRequested = pyqtSignal()
    followSelectionChanged = pyqtSignal(bool)
    spaceStepChanged = pyqtSignal(bool)

    def __init__(self, parent=None, *, mode: str = "script"):
        super().__init__(parent)
        self._document_mode = str(mode or "script").strip().lower() == "document"
        self.setObjectName("documentView" if self._document_mode else "scriptView")
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setMinimumWidth(0)
        self._loading = False
        self._scroll_keep = 0
        self._lock_scroll = 0
        self._pdf_path = ""
        self._page = 0
        self._page_count = 0
        self._page_sizes: list[tuple[float, float]] = []
        self._fit = True
        self._zoom = 1.0
        self._cues: list[ScriptCue] = []
        self._strokes: list[ScriptStroke] = []
        self._mark_armed = False
        self._keep_mark_armed = False
        self._rendered: dict[int, tuple[int, int]] = {}
        self._layout_sig: tuple | None = None
        self._in_relayout = False
        self._import_pdf = None
        self._track_info = None
        self._mark_armed = False
        self._keep_mark_armed = False
        self._deck_overlay: PdfDeckOverlay | None = None
        self._pdf_mtime = 0.0
        self._pdf_size = -1
        self._pdf_digest = ""
        self._pdf_buffer: QBuffer | None = None
        self._pdf_bytes = QByteArray()
        self._reloading_pdf = False
        self._reload_retries = 0
        self._reload_force = False
        self._ink_tool_buttons: dict[str, QPushButton] = {}
        self._ink_color_buttons: dict[str, QPushButton] = {}

        self._doc = QPdfDocument(self)
        self._doc.statusChanged.connect(self._on_pdf_status)
        self._file_watcher = QFileSystemWatcher(self)
        self._file_watcher.fileChanged.connect(self._on_pdf_file_changed)
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.timeout.connect(self._reload_pdf_from_disk)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 8, 8, 8)
        root.setSpacing(6)

        toolbar = QHBoxLayout()
        toolbar.setSpacing(6)
        self._open_btn = self._tool_button("Open", self._browse)
        if self._document_mode:
            self._open_btn.setToolTip("Open a PDF for preview.")
        else:
            self._open_btn.setToolTip("Open a PDF. A copy is stored in the project.")
        self._file_label = _ElidingLabel("No PDF")
        self._file_label.setObjectName("scriptFileLabel")
        self._page_label = QLabel("0 / 0")
        self._page_label.setObjectName("sectionLabel")
        self._page_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._page_label.setMinimumWidth(44)
        self._zoom_out_btn = self._tool_button("−", lambda: self._bump_zoom(1 / 1.15))
        self._zoom_out_btn.setToolTip("Zoom out")
        self._zoom_label = QLabel("100%")
        self._zoom_label.setObjectName("sectionLabel")
        self._zoom_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._zoom_label.setMinimumWidth(40)
        self._zoom_in_btn = self._tool_button("+", lambda: self._bump_zoom(1.15))
        self._zoom_in_btn.setToolTip("Zoom in")
        self._fit_btn = self._tool_button("Fit", self._fit_width)
        self._fit_btn.setToolTip("Fit page width")
        if self._document_mode:
            self._clear_btn = self._tool_button("Clear", self.clear_document)
            self._clear_btn.setToolTip("Clear document preview")
            self._clear_btn.setEnabled(False)
        else:
            self._clear_btn = self._tool_button("Clear", self._clear_page)
            self._clear_btn.setToolTip("Remove notes on the page in view")
            self._clear_btn.setEnabled(False)
        self._collapse_btn = QToolButton()
        self._collapse_btn.setObjectName("mixerToolBtn")
        self._collapse_btn.setText("»")
        self._collapse_btn.setToolTip("Collapse panel")
        self._collapse_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._collapse_btn.clicked.connect(self.collapseRequested.emit)
        self._collapse_btn.setVisible(False)
        self._follow_box = QCheckBox("Follow")
        self._follow_box.setObjectName("scriptFollowSelection")
        self._follow_box.setToolTip(
            "When a playlist track is selected, scroll to its note."
        )
        self._follow_box.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self._follow_box.setChecked(True)
        self._follow_box.toggled.connect(self.followSelectionChanged.emit)
        self._step_btn = self._tool_button("Step", self._toggle_space_step)
        self._step_btn.setCheckable(True)
        self._step_btn.setChecked(False)
        self._step_btn.setToolTip(
            "Space plays the selected mark, then jumps to the next. "
            "With no mark selected, Space plays the playlist track."
        )
        self._cue_prev_btn = self._tool_button("Prev", lambda: self.cueStepRequested.emit(-1))
        self._cue_prev_btn.setToolTip("Previous mark. Loads that track in Preview.")
        self._cue_next_btn = self._tool_button("Next", lambda: self.cueStepRequested.emit(1))
        self._cue_next_btn.setToolTip("Next mark. Loads that track in Preview.")
        self._pointer_btn = self._tool_button("Select", lambda: self._set_ink_tool("pointer"))
        self._pointer_btn.setCheckable(True)
        self._pointer_btn.setChecked(True)
        self._pointer_btn.setToolTip("Select and move track marks")
        self._marquee_btn = self._tool_button("Area", lambda: self._set_ink_tool("marquee"))
        self._marquee_btn.setCheckable(True)
        self._marquee_btn.setToolTip(
            "Drag a rectangle to select several marks. Shift adds to the selection."
        )
        self._pen_btn = self._tool_button("Pen", lambda: self._set_ink_tool("pen"))
        self._pen_btn.setCheckable(True)
        self._pen_btn.setToolTip("Draw freehand notes or strike-throughs")
        self._highlight_btn = self._tool_button("Hi", lambda: self._set_ink_tool("highlight"))
        self._highlight_btn.setCheckable(True)
        self._highlight_btn.setToolTip("Highlighter")
        self._eraser_btn = self._tool_button("Eraser", lambda: self._set_ink_tool("eraser"))
        self._eraser_btn.setCheckable(True)
        self._eraser_btn.setToolTip("Erase drawings")
        self._ink_tool_buttons = {
            "pointer": self._pointer_btn,
            "marquee": self._marquee_btn,
            "pen": self._pen_btn,
            "highlight": self._highlight_btn,
            "eraser": self._eraser_btn,
        }
        for color, label in _INK_COLORS:
            btn = QPushButton()
            btn.setObjectName("scriptInkSwatch")
            btn.setFixedSize(18, 18)
            btn.setCheckable(True)
            btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            btn.setToolTip(f"Pen color · {label}")
            btn.setStyleSheet(
                f"QPushButton {{ background:{color}; border:1px solid #00000055; border-radius:3px; }}"
                f"QPushButton:checked {{ border:2px solid #ffffff; }}"
            )
            btn.clicked.connect(lambda _checked=False, value=color: self._set_ink_color(value))
            self._ink_color_buttons[color] = btn
        self._ink_color_buttons[_INK_COLORS[0][0]].setChecked(True)

        toolbar.addWidget(self._open_btn)
        toolbar.addWidget(self._file_label, 1)
        toolbar.addWidget(self._page_label)
        toolbar.addWidget(self._zoom_out_btn)
        toolbar.addWidget(self._zoom_label)
        toolbar.addWidget(self._zoom_in_btn)
        toolbar.addWidget(self._fit_btn)
        if self._document_mode:
            toolbar.addWidget(self._clear_btn)
        else:
            toolbar.addWidget(self._follow_box)
            toolbar.addWidget(self._step_btn)
            toolbar.addWidget(self._cue_prev_btn)
            toolbar.addWidget(self._cue_next_btn)
        toolbar.addWidget(self._collapse_btn)
        root.addLayout(toolbar)

        if self._document_mode:
            self._follow_box.hide()
            self._step_btn.hide()
            self._cue_prev_btn.hide()
            self._cue_next_btn.hide()
            self._pointer_btn.hide()
            self._marquee_btn.hide()
            self._pen_btn.hide()
            self._highlight_btn.hide()
            self._eraser_btn.hide()
            for btn in self._ink_color_buttons.values():
                btn.hide()
        else:
            ink_bar = QHBoxLayout()
            ink_bar.setContentsMargins(0, 0, 0, 0)
            ink_bar.setSpacing(6)
            ink_bar.addWidget(self._pointer_btn)
            ink_bar.addWidget(self._marquee_btn)
            ink_bar.addWidget(self._pen_btn)
            ink_bar.addWidget(self._highlight_btn)
            ink_bar.addWidget(self._eraser_btn)
            for btn in self._ink_color_buttons.values():
                ink_bar.addWidget(btn)
            ink_bar.addWidget(self._clear_btn)
            ink_bar.addStretch(1)
            root.addLayout(ink_bar)

        self._scroll = QScrollArea()
        self._scroll.setObjectName("scriptScroll")
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setWidgetResizable(False)
        self._scroll.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll.viewport().setAutoFillBackground(True)
        viewport_palette = self._scroll.viewport().palette()
        viewport_palette.setColor(
            QPalette.ColorRole.Window,
            QColor(get_token("colors.bg_black", "#121316")),
        )
        self._scroll.viewport().setPalette(viewport_palette)
        self._canvas = PdfPageCanvas()
        if self._document_mode:
            self._canvas.set_document_preview(True)
        self._canvas.edited.connect(self._on_canvas_edited)
        self._canvas.trackFocusRequested.connect(self._on_canvas_track_focus)
        self._canvas.cueInspectRequested.connect(self.cueInspectRequested.emit)
        self._canvas.pdfDropped.connect(self.open_pdf_path)
        self._canvas.zoomRequested.connect(self._on_zoom_steps)
        self._canvas.bind(self._cues, self._strokes)
        self._canvas.installEventFilter(self)
        self._scroll.setWidget(self._canvas)
        self._scroll.viewport().installEventFilter(self)
        self._scroll.verticalScrollBar().valueChanged.connect(self._on_view_scrolled)
        root.addWidget(self._scroll, 1)

        if self._document_mode:
            self._hint = QLabel(
                "Select a PDF from the playlist, or drop one here for preview."
            )
        else:
            self._hint = QLabel(
                "Click a line to load that track. Double-click it for EQ, reverb, and delay. "
                "Pen / Hi draw notes on the page."
            )
        self._hint.setObjectName("sectionLabel")
        self._hint.setWordWrap(True)
        root.addWidget(self._hint)

        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.timeout.connect(self._render_visible)
        self._page_save = QTimer(self)
        self._page_save.setSingleShot(True)
        self._page_save.timeout.connect(self._emit)
        self._sync_nav()

    def is_document_mode(self) -> bool:
        return self._document_mode

    def cue_step_buttons(self) -> tuple[QPushButton, QPushButton]:
        return self._cue_prev_btn, self._cue_next_btn

    def attach_deck_overlay(self, overlay: PdfDeckOverlay) -> None:
        self._deck_overlay = overlay
        overlay.setParent(self)
        self._place_deck_overlay()
        overlay.show()
        overlay.raise_()

    def _place_deck_overlay(self) -> None:
        overlay = self._deck_overlay
        if overlay is None:
            return
        overlay.adjustSize()
        geo = self._scroll.geometry()
        x = geo.right() - overlay.width() - 8
        y = geo.top() + 8
        overlay.move(max(geo.left() + 8, x), y)
        overlay.raise_()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_deck_overlay()

    def set_follow_selection(self, enabled: bool) -> None:
        checked = bool(enabled)
        if self._follow_box.isChecked() == checked:
            return
        self._follow_box.blockSignals(True)
        self._follow_box.setChecked(checked)
        self._follow_box.blockSignals(False)

    def follow_selection(self) -> bool:
        return self._follow_box.isChecked()

    def _toggle_space_step(self, _checked: bool = False) -> None:
        self.spaceStepChanged.emit(self._step_btn.isChecked())

    def set_space_step(self, enabled: bool) -> None:
        checked = bool(enabled)
        if self._step_btn.isChecked() == checked:
            return
        self._step_btn.blockSignals(True)
        self._step_btn.setChecked(checked)
        self._step_btn.blockSignals(False)

    def space_step(self) -> bool:
        return self._step_btn.isChecked()

    def _set_ink_tool(self, tool: str) -> None:
        value = str(tool or "pointer")
        if value not in _INK_TOOLS:
            value = "pointer"
        self._canvas.set_tool(value)
        for name, btn in self._ink_tool_buttons.items():
            checked = name == value
            if btn.isChecked() != checked:
                btn.blockSignals(True)
                btn.setChecked(checked)
                btn.blockSignals(False)
        if value == "pointer":
            self._hint.setText(
                "Click a line to load that track. Area selects several marks — drag one to move "
                "the group. Double-click for EQ. Pen / Hi draw on the page."
            )
        elif value == "marquee":
            self._hint.setText(
                "Drag a box to select marks (Shift adds). Then drag any selected mark to move "
                "the group. Delete removes the selection."
            )
        elif value == "pen":
            self._hint.setText("Draw freehand notes or strike-throughs. Right-click cancels.")
        elif value == "highlight":
            self._hint.setText("Highlight text or passages. Switch to Select to move marks.")
        else:
            self._hint.setText("Drag over drawings to erase them.")

    def _set_ink_color(self, color: str) -> None:
        text = str(color or "").strip()
        if not text.startswith("#"):
            return
        self._canvas.set_ink_color(text)
        for value, btn in self._ink_color_buttons.items():
            checked = value == text
            if btn.isChecked() != checked:
                btn.blockSignals(True)
                btn.setChecked(checked)
                btn.blockSignals(False)
        if self._canvas.tool() == "pointer":
            self._set_ink_tool("pen")

    def current_cue(self) -> ScriptCue | None:
        selected = self._canvas._selected_id
        if not selected:
            return None
        for cue in self._cues:
            if cue.id == selected:
                return cue
        return None

    def step_mark(self) -> ScriptCue | None:
        """Mark chosen in the document. A playlist click does not arm Step."""
        if not self._mark_armed:
            return None
        return self.current_cue()

    def _on_canvas_track_focus(self, track_id: str) -> None:
        self._mark_armed = True
        self._keep_mark_armed = True
        try:
            self.trackFocusRequested.emit(track_id)
        finally:
            self._keep_mark_armed = False

    def ordered_cues(self) -> list[ScriptCue]:
        return sorted(self._cues, key=lambda cue: (cue.page, cue.y, cue.x, cue.id))

    def reveal_cue(self, cue_id: str) -> bool:
        cue = next((item for item in self._cues if item.id == cue_id), None)
        if cue is None:
            return False
        self._mark_armed = True
        point = self._cue_point(cue)
        if point is None:
            self._canvas._select_single(cue)
            self._canvas.update()
            return False
        self._canvas._select_single(cue)
        self._canvas.update()
        self._scroll_to_point(point, cue.page)
        return True

    def set_collapse_visible(self, visible: bool) -> None:
        self._collapse_btn.setVisible(bool(visible))

    def set_services(self, *, track_info, resolve_drop, import_pdf, describe_drop=None) -> None:
        self._track_info = track_info
        self._import_pdf = import_pdf
        if self._document_mode:
            # Preview only — no playlist cue marks on the page.
            self._canvas.set_services(None, None, None)
        else:
            self._canvas.set_services(track_info, resolve_drop, describe_drop)

    def set_state(self, state: dict | None) -> None:
        self._loading = True
        try:
            normalized = normalize_script(state if isinstance(state, dict) else None)
            page = int(normalized["page"]) if normalized else 0
            path = str(normalized["pdf"]) if normalized else ""
            same_path = _same_path(self._pdf_path, path)
            page_changed = page != self._page or not same_path
            self._cues = cues_from_state(normalized)
            self._strokes = strokes_from_state(normalized)
            self._canvas.bind(self._cues, self._strokes)
            if same_path and path and self._page_count > 0:
                if self._pdf_file_changed_on_disk(path):
                    self._page = page
                    self._load_pdf_file(path)
                    self._sync_nav()
                    return
                if page_changed:
                    self._scroll_to_page(page)
                else:
                    self._page = page
                    self._canvas.update()
                self._sync_nav()
                return
            self._page = page
            self._pdf_path = path
            self._update_file_label()
            if path and os.path.isfile(path):
                self._load_pdf_file(path)
            elif path:
                self._close_pdf_document()
                self._watch_pdf_path("")
                self._reset_pages()
                self._canvas.set_has_document(False)
                self._canvas.set_message("PDF file was not found. Notes on it are kept.")
                self._sync_nav()
            else:
                self._close_pdf_document()
                self._watch_pdf_path("")
                self._reset_pages()
                self._canvas.set_has_document(False)
                self._canvas.set_message("")
                self._sync_nav()
        finally:
            self._loading = False

    def state(self) -> dict | None:
        self._refresh_cue_labels()
        return normalize_script(
            {
                "pdf": self._pdf_path,
                "page": self._page,
                "cues": [cue.to_dict() for cue in self._cues],
                "strokes": [stroke.to_dict() for stroke in self._strokes],
            }
        )

    def refresh_marks(self) -> None:
        self._canvas.refresh()

    def open_pdf_path(self, path: str, *, quiet: bool = False) -> None:
        title = "PDF Preview" if self._document_mode else "PDF Script"
        if not path or not os.path.isfile(path) or not path.lower().endswith(".pdf"):
            if not quiet:
                QMessageBox.warning(self, title, "Choose a PDF file.")
            return
        same = self._same_file(path)
        imported = path
        if self._import_pdf is not None and not self._document_mode:
            imported = self._import_pdf(path) or ""
            if not imported:
                if not quiet:
                    QMessageBox.warning(
                        self, title, "Could not copy the PDF into the project."
                    )
                return
        previous = self._pdf_path
        previous_page = self._page
        self._pdf_path = os.path.abspath(imported)
        if not self._load_pdf_file(self._pdf_path):
            self._pdf_path = previous
            self._page = previous_page
            self._update_file_label()
            if previous and os.path.isfile(previous):
                self._load_pdf_file(previous)
            if not quiet:
                QMessageBox.warning(self, title, "Could not open that PDF.")
            return
        if not same:
            self._page = 0
        self._update_file_label()
        self._show_page()
        self._emit()

    def clear_document(self) -> None:
        """Unload the preview PDF without touching the concert script sheet."""
        if not self._document_mode:
            return
        self._loading = True
        try:
            self._pdf_path = ""
            self._page = 0
            self._close_pdf_document()
            self._watch_pdf_path("")
            self._reset_pages()
            self._canvas.set_has_document(False)
            self._canvas.set_message("")
            self._sync_nav()
        finally:
            self._loading = False
        self._update_file_label()

    def showEvent(self, event):
        super().showEvent(event)
        if self._pdf_path and self._pdf_file_changed_on_disk(self._pdf_path):
            self._reload_timer.start(0)
        QTimer.singleShot(0, self._relayout)
        self._canvas.setFocus(Qt.FocusReason.OtherFocusReason)

    def eventFilter(self, obj, event):
        if obj is self._canvas and event.type() == QEvent.Type.KeyPress:
            if self._handle_nav_key(event):
                return True
        if obj is self._scroll.viewport():
            if event.type() == QEvent.Type.Wheel:
                if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
                    delta = event.angleDelta().y() or int(event.pixelDelta().y())
                    if delta:
                        self._bump_zoom(1.15 if delta > 0 else 1 / 1.15)
                    return True
                return False
            if event.type() == QEvent.Type.Resize:
                self._relayout()
        return super().eventFilter(obj, event)

    def _on_view_scrolled(self, *_args) -> None:
        self._schedule_render()
        if self._lock_scroll or self._in_relayout:
            return
        page = self._page_in_view()
        if page is None or page == self._page:
            return
        self._page = page
        self._sync_nav()
        if not self._loading:
            self._page_save.start(350)

    def _page_in_view(self) -> int | None:
        rects = self._canvas.page_rects()
        if not rects:
            return None
        probe = self._scroll.verticalScrollBar().value() + 24
        for index, rect in enumerate(rects):
            if rect.bottom() >= probe:
                return index
        return len(rects) - 1

    def keyPressEvent(self, event: QKeyEvent):
        if self._handle_nav_key(event):
            return
        super().keyPressEvent(event)

    def _handle_nav_key(self, event) -> bool:
        focused = QApplication.focusWidget()
        if isinstance(focused, (QLineEdit, QSpinBox)):
            return False
        key = event.key()
        bar = self._scroll.verticalScrollBar()
        step = max(40, int(self._scroll.viewport().height() * 0.85))
        if key in (Qt.Key.Key_Up, Qt.Key.Key_PageUp):
            bar.setValue(bar.value() - step)
        elif key in (Qt.Key.Key_Down, Qt.Key.Key_PageDown):
            bar.setValue(bar.value() + step)
        elif key == Qt.Key.Key_Left:
            self._scroll_to_page(self._page - 1)
            self._emit()
        elif key == Qt.Key.Key_Right:
            self._scroll_to_page(self._page + 1)
            self._emit()
        elif key == Qt.Key.Key_Home:
            bar.setValue(bar.minimum())
        elif key == Qt.Key.Key_End:
            bar.setValue(bar.maximum())
        else:
            return False
        event.accept()
        return True

    def _tool_button(self, text: str, slot) -> QPushButton:
        button = QPushButton(text)
        button.setObjectName("waveformToolButton")
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(slot)
        return button

    def _browse(self) -> None:
        start = self._start_dir()
        path = pick_open_file(self, "Open PDF", start, "PDF files (*.pdf)")
        if path:
            self.open_pdf_path(path)

    def _start_dir(self) -> str:
        if self._pdf_path and os.path.isfile(self._pdf_path):
            return str(Path(self._pdf_path).parent)
        widget = self.parent()
        while widget is not None:
            project = getattr(widget, "project", None)
            root = getattr(project, "root", None)
            if root is not None:
                media = Path(root) / "media"
                if media.is_dir():
                    return str(media)
                return str(root)
            widget = widget.parent()
        return str(Path.home())

    def _same_file(self, path: str) -> bool:
        current = self._pdf_path
        if not current:
            return False
        try:
            if os.path.abspath(path) == os.path.abspath(current):
                return True
            return (
                Path(path).name == Path(current).name
                and os.path.getsize(path) == os.path.getsize(current)
            )
        except OSError:
            return False

    def _reset_pages(self) -> None:
        self._page_count = 0
        self._page_sizes = []
        self._rendered.clear()
        self._layout_sig = None
        self._canvas.clear_images()
        width = max(1, self._scroll.viewport().width())
        height = max(1, self._scroll.viewport().height())
        self._canvas.set_document_layout([], width, height)

    @staticmethod
    def _pdf_fingerprint(path: str) -> tuple[float, int] | None:
        try:
            st = os.stat(path)
            return float(st.st_mtime), int(st.st_size)
        except OSError:
            return None

    def _pdf_file_changed_on_disk(self, path: str) -> bool:
        fp = self._pdf_fingerprint(path)
        if fp is None:
            return False
        mtime, size = fp
        return size != self._pdf_size or abs(mtime - self._pdf_mtime) > 1e-6

    def _remember_pdf_fingerprint(self, path: str) -> None:
        fp = self._pdf_fingerprint(path)
        if fp is None:
            self._pdf_mtime = 0.0
            self._pdf_size = -1
            return
        self._pdf_mtime, self._pdf_size = fp

    def _watch_pdf_path(self, path: str) -> None:
        for old in list(self._file_watcher.files()):
            self._file_watcher.removePath(old)
        if path and os.path.isfile(path):
            self._file_watcher.addPath(path)

    def _on_pdf_file_changed(self, path: str) -> None:
        # Some platforms drop the watch after a replace — put it back.
        if path and os.path.isfile(path) and path not in self._file_watcher.files():
            self._file_watcher.addPath(path)
        if not _same_path(path, self._pdf_path):
            return
        self._reload_timer.start(300)

    def _reload_pdf_from_disk(self) -> None:
        path = self._pdf_path
        if not path or not os.path.isfile(path):
            return
        if not self._pdf_file_changed_on_disk(path) and self._page_count > 0:
            self._watch_pdf_path(path)
            return
        if self._reloading_pdf:
            self._reload_timer.start(300)
            return
        keep_page = self._page
        bar = self._scroll.verticalScrollBar()
        keep_scroll = int(bar.value()) if bar is not None else 0
        self._reloading_pdf = True
        try:
            if not self._load_pdf_file(path):
                return
            if self._page_count > 0:
                self._page = max(0, min(keep_page, self._page_count - 1))
            if bar is not None:
                bar.setValue(keep_scroll)
            self._schedule_render()
        finally:
            self._reloading_pdf = False

    def _close_pdf_document(self) -> None:
        try:
            self._doc.close()
        except Exception:
            pass
        if self._pdf_buffer is not None:
            try:
                self._pdf_buffer.close()
            except Exception:
                pass
            self._pdf_buffer.deleteLater()
            self._pdf_buffer = None
        self._pdf_bytes = QByteArray()

    def _open_pdf_device(self, path: str) -> QPdfDocument.Error:
        """Load PDF bytes from disk so edits are not masked by path/mmap cache."""
        self._close_pdf_document()
        try:
            with open(path, "rb") as handle:
                raw = handle.read()
        except OSError:
            return QPdfDocument.Error.FileNotFound
        if not raw:
            return QPdfDocument.Error.InvalidFileFormat
        self._pdf_bytes = QByteArray(raw)
        buffer = QBuffer(self)
        buffer.setData(self._pdf_bytes)
        if not buffer.open(QIODevice.OpenModeFlag.ReadOnly):
            buffer.deleteLater()
            return QPdfDocument.Error.FileNotFound
        self._pdf_buffer = buffer
        return self._doc.load(buffer)

    def _load_pdf_file(self, path: str) -> bool:
        self._reset_pages()
        error = self._open_pdf_device(path)
        if error == QPdfDocument.Error.IncorrectPassword and not self._prompt_password(path):
            self._page_count = 0
            self._canvas.set_has_document(False)
            self._canvas.set_message("This PDF needs a password.")
            self._sync_nav()
            self._watch_pdf_path("")
            return False
        if error not in (
            QPdfDocument.Error.None_,
            QPdfDocument.Error.DataNotYetAvailable,
        ):
            # Fall back to path load if the buffer path failed oddly.
            self._close_pdf_document()
            error = self._doc.load(path)
            if error == QPdfDocument.Error.IncorrectPassword and not self._prompt_password(path):
                self._page_count = 0
                self._canvas.set_has_document(False)
                self._canvas.set_message("This PDF needs a password.")
                self._sync_nav()
                self._watch_pdf_path("")
                return False
        if error not in (
            QPdfDocument.Error.None_,
            QPdfDocument.Error.DataNotYetAvailable,
        ):
            self._page_count = 0
            self._canvas.set_has_document(False)
            self._canvas.set_message(self._error_text(error))
            self._sync_nav()
            self._watch_pdf_path("")
            return False
        self._remember_pdf_fingerprint(path)
        self._watch_pdf_path(path)
        if self._doc.status() == QPdfDocument.Status.Ready:
            self._apply_ready()
        else:
            self._canvas.set_message("Opening PDF…")
        return True

    def _prompt_password(self, path: str) -> bool:
        for _attempt in range(3):
            text, ok = QInputDialog.getText(
                self,
                "PDF Password",
                "This PDF is protected. Enter the password:",
                QLineEdit.EchoMode.Password,
            )
            if not ok:
                return False
            self._doc.setPassword(text)
            error = self._open_pdf_device(path)
            if error in (
                QPdfDocument.Error.None_,
                QPdfDocument.Error.DataNotYetAvailable,
            ):
                return True
            if error != QPdfDocument.Error.IncorrectPassword:
                return False
        return False

    def _on_pdf_status(self, status) -> None:
        if status == QPdfDocument.Status.Ready:
            self._apply_ready()
        elif status == QPdfDocument.Status.Error:
            self._reset_pages()
            self._canvas.set_has_document(False)
            self._canvas.set_message(self._error_text(self._doc.error()))
            self._sync_nav()

    def _apply_ready(self) -> None:
        count = max(0, int(self._doc.pageCount()))
        self._page_count = count
        if count <= 0:
            self._reset_pages()
            self._canvas.set_has_document(False)
            self._canvas.set_message("This PDF has no pages.")
            self._sync_nav()
            return
        if self._page >= count:
            self._page = 0
        self._canvas.set_has_document(True)
        self._canvas.set_message("")
        self._read_page_sizes()
        self._rendered.clear()
        self._layout_sig = None
        self._relayout(keep_scroll=False)
        self._scroll_to_page(self._page)
        self._sync_nav()

    def _read_page_sizes(self) -> None:
        sizes: list[tuple[float, float]] = []
        if self._doc.status() == QPdfDocument.Status.Ready and self._page_count > 0:
            for index in range(self._page_count):
                point = self._doc.pagePointSize(index)
                width = float(point.width()) if point.width() > 0 else 612.0
                height = float(point.height()) if point.height() > 0 else 792.0
                sizes.append((width, height))
        self._page_sizes = sizes

    def _error_text(self, error) -> str:
        if error == QPdfDocument.Error.IncorrectPassword:
            return "This PDF is password protected."
        if error == QPdfDocument.Error.FileNotFound:
            return "PDF file was not found."
        if error == QPdfDocument.Error.InvalidFileFormat:
            return "This file is not a valid PDF."
        return "Could not open this PDF."

    def _show_page(self) -> None:
        self._read_page_sizes()
        self._relayout(keep_scroll=False)
        self._scroll_to_page(self._page)
        self._sync_nav()

    def _scroll_to_page(self, page: int) -> None:
        if self._page_count <= 0:
            return
        self._page = min(self._page_count - 1, max(0, int(page)))
        self._lock_scroll += 1
        token = self._lock_scroll

        def apply(final: bool = False, token: int = token) -> None:
            rect = self._canvas.page_rect(self._page)
            if rect.isValid() and rect.height() > 1:
                bar = self._scroll.verticalScrollBar()
                bar.setValue(max(bar.minimum(), int(rect.top()) - _MARGIN))
            if final and token == self._lock_scroll:
                self._lock_scroll = 0
                self._schedule_render()

        apply()
        QTimer.singleShot(0, lambda: apply(True))

    def select_track(self, track_id: str) -> None:
        """Highlight this playlist track's note. Clears the highlight when it has none."""
        if not self._keep_mark_armed:
            self._mark_armed = False
        wanted = str(track_id or "").strip()
        current = self.current_cue()
        if wanted and current is not None and current.track_id == wanted:
            return
        chosen = self._cue_for_track(wanted) if wanted else None
        if chosen is None:
            if not self._canvas._selected_ids:
                return
            self._canvas._clear_selection()
        else:
            if self._canvas._selected_ids == {chosen.id}:
                return
            self._canvas._select_single(chosen)
        self._canvas.update()

    def reveal_track(self, track_id: str) -> bool:
        """Scroll a playlist track's note into view. Stays put when it is already visible."""
        if not self._keep_mark_armed:
            self._mark_armed = False
        cue = self._cue_for_track(str(track_id or "").strip())
        if cue is None:
            return False
        point = self._cue_point(cue)
        if point is None:
            return False
        self._canvas._select_single(cue)
        self._canvas.update()
        if not self._point_in_view(point):
            self._scroll_to_point(point, cue.page)
        return True

    def _cue_for_track(self, track_id: str) -> ScriptCue | None:
        wanted = str(track_id or "").strip()
        if not wanted:
            return None
        matches = [cue for cue in self._cues if cue.track_id == wanted]
        if not matches:
            return None
        placed = [
            (cue, point)
            for cue in matches
            if (point := self._cue_point(cue)) is not None
        ]
        if not placed:
            return matches[0]
        visible = [(cue, point) for cue, point in placed if self._point_in_view(point)]
        cue, _point = min(visible or placed, key=lambda item: self._distance_from_view_center(item[1]))
        return cue

    def _cue_point(self, cue: ScriptCue) -> QPointF | None:
        rect = self._canvas.page_rect(cue.page)
        if rect.width() <= 1 or rect.height() <= 1:
            return None
        return QPointF(
            rect.left() + cue.x * rect.width(),
            rect.top() + cue.y * rect.height(),
        )

    def _point_in_view(self, point: QPointF) -> bool:
        vx = self._scroll.horizontalScrollBar().value()
        vy = self._scroll.verticalScrollBar().value()
        vw = self._scroll.viewport().width()
        vh = self._scroll.viewport().height()
        if vw < 40 or vh < 40:
            return False
        margin = 28
        return (
            vx + margin <= point.x() <= vx + vw - margin
            and vy + margin <= point.y() <= vy + vh - margin
        )

    def _distance_from_view_center(self, point: QPointF) -> float:
        vx = self._scroll.horizontalScrollBar().value()
        vy = self._scroll.verticalScrollBar().value()
        cx = vx + self._scroll.viewport().width() / 2
        cy = vy + self._scroll.viewport().height() / 2
        return abs(point.x() - cx) + abs(point.y() - cy)

    def _scroll_to_point(self, point: QPointF, page: int) -> None:
        self._page = max(0, int(page))
        self._lock_scroll += 1
        token = self._lock_scroll

        def apply(final: bool = False, token: int = token) -> None:
            vbar = self._scroll.verticalScrollBar()
            hbar = self._scroll.horizontalScrollBar()
            view_w = self._scroll.viewport().width()
            view_h = self._scroll.viewport().height()
            vbar.setValue(
                max(vbar.minimum(), min(vbar.maximum(), int(point.y() - view_h / 2)))
            )
            hbar.setValue(
                max(hbar.minimum(), min(hbar.maximum(), int(point.x() - view_w / 2)))
            )
            if final and token == self._lock_scroll:
                self._lock_scroll = 0
                shown = self._page_in_view()
                if shown is not None:
                    self._page = shown
                self._sync_nav()
                self._schedule_render()

        apply()
        QTimer.singleShot(0, lambda: apply(True))

    def _scroll_ratios(self) -> tuple[float, float]:
        def ratio(bar) -> float:
            span = bar.maximum() - bar.minimum()
            if span <= 0:
                return 0.0
            return (bar.value() - bar.minimum()) / span

        return (
            ratio(self._scroll.horizontalScrollBar()),
            ratio(self._scroll.verticalScrollBar()),
        )

    def _keep_scroll(self, token: int, ratios: tuple[float, float]) -> None:
        if token != self._scroll_keep:
            return
        self._apply_scroll_ratios(ratios)

    def _apply_scroll_ratios(self, ratios: tuple[float, float]) -> None:
        for bar, value in (
            (self._scroll.horizontalScrollBar(), ratios[0]),
            (self._scroll.verticalScrollBar(), ratios[1]),
        ):
            span = bar.maximum() - bar.minimum()
            if span <= 0:
                continue
            bar.setValue(int(round(bar.minimum() + value * span)))

    def _fit_width(self) -> None:
        self._fit = True
        self._zoom = 1.0
        self._sync_zoom_label()
        self._relayout()

    def _bump_zoom(self, factor: float) -> None:
        if self._page_count <= 0:
            return
        if self._fit:
            self._fit = False
            self._zoom = 1.0
        self._zoom = min(4.0, max(0.4, self._zoom * factor))
        self._sync_zoom_label()
        self._relayout(keep_scroll=True)

    def _on_zoom_steps(self, direction: int) -> None:
        self._bump_zoom(1.15 if direction > 0 else 1 / 1.15)

    def _sync_zoom_label(self) -> None:
        self._zoom_label.setText(f"{int(round(self._zoom * 100))}%")

    def _relayout(self, *, keep_scroll: bool = True) -> None:
        if self._in_relayout:
            return
        self._in_relayout = True
        try:
            ratios = self._scroll_ratios() if keep_scroll else None
            viewport_w = self._scroll.viewport().width()
            viewport_h = self._scroll.viewport().height()
            if viewport_w < 80:
                viewport_w = max(80, self.width() - 16)
            if viewport_h < 80:
                viewport_h = max(80, self.height() - 72)
            avail_w = max(80.0, float(viewport_w - _MARGIN * 2))
            page_w = avail_w if self._fit else max(80.0, avail_w * self._zoom)
            rects: list[QRectF] = []
            y = float(_MARGIN)
            for width_pt, height_pt in self._page_sizes:
                page_h = page_w * (height_pt / max(width_pt, 1.0))
                rects.append(QRectF(0.0, y, page_w, page_h))
                y += page_h + _PAGE_GAP
            content_h = (y - _PAGE_GAP + _MARGIN) if rects else float(viewport_h)
            host_w = max(viewport_w, int(page_w) + _MARGIN * 2) if rects else viewport_w
            host_h = max(viewport_h, int(content_h))
            origin_x = max(float(_MARGIN), (host_w - page_w) / 2) if rects else float(_MARGIN)
            extra = max(0.0, host_h - content_h)
            placed = [
                QRectF(origin_x, rect.y() + extra / 2, rect.width(), rect.height())
                for rect in rects
            ]
            signature = (
                host_w,
                host_h,
                tuple((int(rect.x()), int(rect.y()), int(rect.width()), int(rect.height())) for rect in placed),
            )
            if signature == self._layout_sig:
                return
            self._layout_sig = signature
            self._rendered.clear()
            self._canvas.clear_images()
            self._canvas.set_document_layout(placed, host_w, host_h)
            if ratios is not None:
                self._scroll_keep += 1
                token = self._scroll_keep
                self._apply_scroll_ratios(ratios)
                QTimer.singleShot(0, lambda kept=ratios, token=token: self._keep_scroll(token, kept))
            self._schedule_render()
        finally:
            self._in_relayout = False

    def _schedule_render(self) -> None:
        self._render_timer.start(16)

    def _pages_near_view(self, extra: int = 1) -> list[int]:
        rects = self._canvas.page_rects()
        if not rects:
            return []
        top = self._scroll.verticalScrollBar().value()
        height = max(1, self._scroll.viewport().height())
        pad = height * max(0, extra)
        top -= pad
        bottom = top + height + pad * 2
        return [
            index
            for index, rect in enumerate(rects)
            if rect.bottom() >= top and rect.top() <= bottom
        ]

    def _render_visible(self) -> None:
        if self._doc.status() != QPdfDocument.Status.Ready or self._page_count <= 0:
            return
        needed = self._pages_near_view(extra=1)
        dpr = max(1.0, float(self._canvas.devicePixelRatioF()))
        for page in needed:
            rect = self._canvas.page_rect(page)
            if rect.width() < 2 or rect.height() < 2:
                continue
            width = max(1, int(rect.width() * dpr))
            height = max(1, int(rect.height() * dpr))
            longest = max(width, height)
            ratio = dpr
            if longest > _RENDER_CAP:
                scale = _RENDER_CAP / longest
                width = max(1, int(width * scale))
                height = max(1, int(height * scale))
                ratio = 1.0
            if self._rendered.get(page) == (width, height):
                continue
            image = self._doc.render(page, QSize(width, height))
            if image.isNull():
                continue
            image.setDevicePixelRatio(ratio)
            self._rendered[page] = (width, height)
            self._canvas.set_page_image(page, image)
            self._render_timer.start(0)
            return
        keep = set(self._pages_near_view(extra=2))
        for page in list(self._rendered):
            if page not in keep:
                self._rendered.pop(page, None)
                self._canvas.drop_image(page)

    def _clear_page(self) -> None:
        note_count = sum(1 for cue in self._cues if cue.page == self._page)
        ink_count = sum(1 for stroke in self._strokes if stroke.page == self._page)
        if note_count <= 0 and ink_count <= 0:
            return
        parts: list[str] = []
        if note_count:
            noun = "note" if note_count == 1 else "notes"
            parts.append(f"{note_count} {noun}")
        if ink_count:
            noun = "drawing" if ink_count == 1 else "drawings"
            parts.append(f"{ink_count} {noun}")
        answer = QMessageBox.question(
            self,
            "Clear page",
            f"Remove {' and '.join(parts)} on this page?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._canvas.remove_page(self._page)

    def _on_canvas_edited(self) -> None:
        self._sync_nav()
        self._emit()

    def _refresh_cue_labels(self) -> None:
        if self._track_info is None:
            return
        for cue in self._cues:
            info = self._track_info(cue.track_id)
            if not isinstance(info, dict):
                continue
            label = str(info.get("label") or "").strip()
            if label:
                cue.label = label[:200]
            color = str(info.get("color") or "").strip()
            if color.startswith("#"):
                cue.color = color
            if "playlist" in info:
                try:
                    cue.playlist = max(0, int(info["playlist"]))
                except (TypeError, ValueError):
                    pass

    def _sync_nav(self) -> None:
        count = self._page_count
        has_pages = count > 0
        self._zoom_in_btn.setEnabled(has_pages)
        self._zoom_out_btn.setEnabled(has_pages)
        self._fit_btn.setEnabled(has_pages)
        current = (self._page + 1) if has_pages else 0
        self._page_label.setText(f"{current} / {count}")
        if self._document_mode:
            self._clear_btn.setEnabled(bool(self._pdf_path))
            if not self._pdf_path:
                hint = "Select a PDF from the playlist, or drop one here for preview."
            elif has_pages:
                hint = "Document preview. Scroll the pages · Ctrl+scroll to zoom."
            else:
                hint = "Could not show this PDF."
            self._hint.setText(hint)
            self._update_file_label()
            self._sync_zoom_label()
            return
        on_page = sum(1 for cue in self._cues if cue.page == self._page)
        ink_on_page = sum(1 for stroke in self._strokes if stroke.page == self._page)
        self._clear_btn.setEnabled(on_page > 0 or ink_on_page > 0)
        tool = self._canvas.tool()
        if tool == "marquee":
            hint = "Box to select; drag a selected mark to move all. Shift+box adds."
        elif tool == "pen":
            hint = "Draw freehand notes or strike-throughs. Right-click cancels."
        elif tool == "highlight":
            hint = "Highlight text or passages. Switch to Select to move marks."
        elif tool == "eraser":
            hint = "Drag over drawings to erase them."
        elif not self._pdf_path:
            hint = "Scroll through the pages. Click a line to load that track."
        elif on_page == 1 and ink_on_page:
            hint = f"1 note and {ink_on_page} drawing(s) on this page."
        elif on_page == 1:
            hint = "1 note on the page in view. Click it to load the track in preview."
        elif on_page and ink_on_page:
            hint = f"{on_page} notes and {ink_on_page} drawing(s) on this page."
        elif on_page:
            hint = f"{on_page} notes on the page in view. Click a line to load that track."
        elif ink_on_page:
            hint = f"{ink_on_page} drawing(s) on this page. Use Eraser to remove them."
        else:
            hint = "Drop a playlist track on the page, or use Pen / Hi for notes."
        self._hint.setText(hint)
        self._update_file_label()
        self._sync_zoom_label()

    def _update_file_label(self) -> None:
        if self._pdf_path:
            name = Path(self._pdf_path).name
            self._file_label.setText(name)
            self._file_label.setToolTip(self._pdf_path)
            title = (
                f"Document — {name}"
                if self._document_mode
                else f"PDF — {name}"
            )
        else:
            self._file_label.setText("No PDF")
            self._file_label.setToolTip("")
            title = "Document" if self._document_mode else "PDF"
        self.chromeChanged.emit(title)

    def _emit(self) -> None:
        if self._loading or self._document_mode:
            return
        self.sheetChanged.emit(self.state())


class PdfScriptWindow(QMainWindow):
    """Optional floating copy of the concert script."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("scriptWindow")
        self.resize(860, 960)
        self.setMinimumSize(640, 520)
        self.view = PdfScriptView(self)
        self.setCentralWidget(self.view)
        self.view.chromeChanged.connect(self.setWindowTitle)
        self.setWindowTitle("PDF — Concert script")
        self._decks: PdfDeckOverlay | None = None

    def attach_decks(self, player) -> None:
        if self._decks is not None:
            return
        self._decks = PdfDeckOverlay(player, self.view)
        self.view.attach_deck_overlay(self._decks)
        if self.isVisible():
            self._decks.set_active(True)

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        if self._decks is not None:
            self._decks.set_active(True)
            self.view._place_deck_overlay()

    def hideEvent(self, event: QHideEvent) -> None:
        if self._decks is not None:
            self._decks.set_active(False)
        super().hideEvent(event)

    def changeEvent(self, event) -> None:
        super().changeEvent(event)
        if event.type() != QEvent.Type.WindowStateChange:
            return
        player = self.parent()
        notify = getattr(player, "_on_playback_occlusion", None)
        if callable(notify):
            notify()

    def set_services(self, **kwargs) -> None:
        self.view.set_services(**kwargs)

    def set_state(self, state: dict | None) -> None:
        self.view.set_state(state)

    def state(self) -> dict | None:
        return self.view.state()

    def refresh_marks(self) -> None:
        self.view.refresh_marks()

    def open_pdf_path(self, path: str) -> None:
        self.view.open_pdf_path(path)
