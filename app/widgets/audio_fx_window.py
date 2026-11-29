"""Separate floating windows for the track equalizer and the audio mixer."""

from __future__ import annotations

from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QHideEvent, QShowEvent
from PyQt6.QtWidgets import QMainWindow, QWidget


class FloatPanelWindow(QMainWindow):
    """One tool panel in its own window. Closing hides it."""

    visibilityChanged = pyqtSignal()
    closedByUser = pyqtSignal()

    def __init__(self, content: QWidget, title: str, parent=None):
        super().__init__(parent)
        self.setObjectName("floatPanelWindow")
        self.setWindowTitle(title)
        self.setWindowFlag(Qt.WindowType.Window, True)
        self.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, False)
        self.setMinimumSize(640, 480)
        self.resize(880, 640)
        self.setCentralWidget(content)
        self.hide()

    def present(self) -> None:
        self.show()
        self.raise_()
        self.activateWindow()

    def showEvent(self, event: QShowEvent) -> None:
        super().showEvent(event)
        self.visibilityChanged.emit()

    def hideEvent(self, event: QHideEvent) -> None:
        super().hideEvent(event)
        self.visibilityChanged.emit()

    def closeEvent(self, event: QCloseEvent) -> None:
        event.accept()
        QTimer.singleShot(0, self.closedByUser.emit)
