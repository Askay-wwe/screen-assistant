"""Выделение области: затемнённый стоп-кадр на каждом мониторе."""
from __future__ import annotations

from PIL import Image
from PyQt6.QtCore import QObject, QPoint, QRect, Qt, pyqtSignal
from PyQt6.QtGui import QColor, QFont, QGuiApplication, QPainter, QPen, QScreen
from PyQt6.QtWidgets import QWidget

from capture import Region, grab, logical_to_region, screen_region, to_pixmap

MIN_SIDE = 8  # меньше: считаем случайным кликом


class _SnipWindow(QWidget):
    selected = pyqtSignal(object, object)  # Image, Region
    cancelled = pyqtSignal()

    def __init__(self, screen: QScreen, hint: str):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self._screen, self._hint = screen, hint
        self._monitor = screen_region(screen)
        self._image = grab(self._monitor)
        self._pixmap = to_pixmap(self._image)
        self._start: QPoint | None = None
        self._end = QPoint()
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.setCursor(Qt.CursorShape.CrossCursor)
        self.setGeometry(screen.geometry())

    def _rect(self) -> QRect:
        if self._start is None:
            return QRect()
        a, b = self._start, self._end
        return QRect(min(a.x(), b.x()), min(a.y(), b.y()),
                     abs(a.x() - b.x()), abs(a.y() - b.y())) & self.rect()

    def _region(self) -> Region:
        r = self._rect()
        return logical_to_region(self._screen, r.x(), r.y(), r.width(), r.height())

    def mousePressEvent(self, e):
        if e.button() == Qt.MouseButton.LeftButton:
            self._start = self._end = e.position().toPoint()
            self.update()
        elif e.button() == Qt.MouseButton.RightButton:
            self.cancelled.emit()

    def mouseMoveEvent(self, e):
        if self._start is not None:
            self._end = e.position().toPoint()
            self.update()

    def mouseReleaseEvent(self, e):
        if e.button() != Qt.MouseButton.LeftButton or self._start is None:
            return
        self._end = e.position().toPoint()
        r = self._rect()
        if r.width() < MIN_SIDE or r.height() < MIN_SIDE:
            self._start = None
            self.update()
            return
        reg, mon = self._region(), self._monitor
        # На Retina снимок крупнее, чем координаты mss, поэтому масштабируем
        k = self._image.width / mon.width
        box = [round(v * k) for v in (reg.left - mon.left, reg.top - mon.top,
                                      reg.left - mon.left + reg.width,
                                      reg.top - mon.top + reg.height)]
        self.selected.emit(self._image.crop(tuple(box)), reg)

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.cancelled.emit()

    def paintEvent(self, _):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        p.drawPixmap(self.rect(), self._pixmap)
        p.fillRect(self.rect(), QColor(0, 0, 0, 120))
        p.setFont(QFont("Segoe UI", 11))
        r = self._rect()
        if r.isEmpty():
            self._label(p, self._hint, QPoint(self.width() // 2, 40), center=True)
            return
        kx = self._pixmap.width() / self.width()
        ky = self._pixmap.height() / self.height()
        p.drawPixmap(r, self._pixmap, QRect(round(r.x() * kx), round(r.y() * ky),
                                            round(r.width() * kx), round(r.height() * ky)))
        p.setPen(QPen(QColor("#4ea1ff"), 2))
        p.drawRect(r)
        reg = self._region()
        y = r.top() - 30 if r.top() > 34 else r.top() + 6
        self._label(p, f"{reg.width} × {reg.height} px", QPoint(r.left(), y))

    @staticmethod
    def _label(p: QPainter, text: str, pos: QPoint, center: bool = False) -> None:
        box = p.fontMetrics().boundingRect(text).adjusted(-8, -4, 8, 4)
        box.moveTo(pos.x() - box.width() // 2 if center else pos.x(), pos.y())
        p.fillRect(box, QColor(20, 22, 28, 230))
        p.setPen(QColor("white"))
        p.drawText(box, Qt.AlignmentFlag.AlignCenter, text)


class Snipper(QObject):
    """Показывает окна выделения на всех мониторах и сообщает один результат."""
    selected = pyqtSignal(object, object)
    cancelled = pyqtSignal()

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._windows: list[_SnipWindow] = []

    @property
    def active(self) -> bool:
        return bool(self._windows)

    def start(self, hint: str) -> None:
        # Сначала снимаем все мониторы, потом показываем: иначе затемнение попадёт в кадр
        self._windows = [_SnipWindow(s, hint) for s in QGuiApplication.screens()]
        for w in self._windows:
            w.selected.connect(self._on_selected)
            w.cancelled.connect(self._on_cancelled)
            w.show()
        under_cursor = QGuiApplication.screenAt(self._cursor_pos())
        target = next((w for w in self._windows if w._screen is under_cursor), self._windows[0])
        target.raise_()
        target.activateWindow()
        target.setFocus()

    @staticmethod
    def _cursor_pos() -> QPoint:
        from PyQt6.QtGui import QCursor
        return QCursor.pos()

    def _close_all(self) -> None:
        windows, self._windows = self._windows, []
        for w in windows:
            w.close()

    def _on_selected(self, image: Image.Image, region: Region) -> None:
        self._close_all()
        self.selected.emit(image, region)

    def _on_cancelled(self) -> None:
        self._close_all()
        self.cancelled.emit()
