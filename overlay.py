"""Окно-оверлей: превью снимка, пресеты, потоковый ответ, уточняющие вопросы."""
from __future__ import annotations

from html import escape

import markdown
from PIL import Image
from PyQt6.QtCore import QEvent, QPoint, QRect, Qt, QTimer, QUrl, pyqtSignal
from PyQt6.QtGui import QActionGroup, QDesktopServices, QGuiApplication
from PyQt6.QtWidgets import (
    QFrame, QHBoxLayout, QLabel, QLineEdit, QMenu, QPushButton, QSizeGrip, QTextBrowser,
    QToolButton, QVBoxLayout, QWidget,
)

from capture import set_excluded_from_capture, to_pixmap
from config import DEFAULT_PRESETS, PROVIDER_SHORT
from latex import latex_to_text

STYLE = """
#panel { background: rgba(24, 26, 33, 242); border: 1px solid #3a3f4d; border-radius: 10px; }
QLabel { color: #aeb4c2; font-size: 12px; }
#title { color: #e8eaf0; font-weight: 600; font-size: 13px; }
#preview { background: #12141a; border-radius: 6px; }
QTextBrowser { background: transparent; border: none; color: #e8eaf0; font-size: 14px;
    selection-background-color: #2f6fb5; }
QLineEdit { background: #12141a; color: #e8eaf0; border: 1px solid #3a3f4d;
    border-radius: 6px; padding: 7px 9px; font-size: 13px; }
QLineEdit:focus { border-color: #4ea1ff; }
QPushButton { background: #2b303c; color: #e8eaf0; border: none; border-radius: 6px;
    padding: 6px 6px; font-size: 12px; }
QPushButton:hover { background: #384050; }
QPushButton:disabled { color: #6b7180; }
#send { background: #2f6fb5; padding: 8px 12px; }
#send:hover { background: #3a80cc; }
QToolButton { color: #c3c8d4; background: transparent; border: none; border-radius: 5px;
    font-size: 12px; padding: 4px 7px; }
QToolButton:hover { background: #2b303c; }
QToolButton:checked { background: #7a2f35; color: white; }
#provider { background: #2b303c; color: #e8eaf0; padding: 4px 9px; }
#provider:hover { background: #384050; }
#provider::menu-indicator { image: none; }
QMenu { background: #20242e; color: #e8eaf0; border: 1px solid #3a3f4d; padding: 4px; }
QMenu::item { padding: 6px 14px 6px 8px; border-radius: 4px; }
QMenu::item:selected { background: #2f6fb5; }
QScrollBar:vertical { background: transparent; width: 9px; }
QScrollBar::handle:vertical { background: #454b5a; border-radius: 4px; min-height: 24px; }
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical { height: 0; }
"""
DOC_STYLE = """
a { color: #6cb2ff; }
code { font-family: Consolas, monospace; color: #ffd479; }
pre { font-family: Consolas, monospace; margin: 6px 0; }
.question { color: #8f97a8; }
.error { color: #ff8a8a; }
th, td { padding: 3px 8px; }
"""


def _renderer() -> markdown.Markdown:
    md = markdown.Markdown(
        extensions=["fenced_code", "tables", "sane_lists", "nl2br", "codehilite"],
        extension_configs={"codehilite": {
            "noclasses": True, "pygments_style": "monokai", "guess_lang": False}},
    )
    # Сырой HTML из ответа показываем как текст: на него может влиять содержимое экрана
    md.preprocessors.deregister("html_block")
    md.inlinePatterns.deregister("html")
    return md


_md = _renderer()


def render_markdown(text: str) -> str:
    if text.count("```") % 2:
        text += "\n```"  # блок кода ещё печатается: временно закрываем его
    return _md.reset().convert(latex_to_text(text))


class _AnswerView(QTextBrowser):
    """Не загружает картинки и файлы по ссылкам из ответа."""

    def __init__(self):
        super().__init__()
        self.setOpenLinks(False)
        self.document().setDefaultStyleSheet(DOC_STYLE)
        self.anchorClicked.connect(self._open)

    def loadResource(self, _type, _url):
        return None

    @staticmethod
    def _open(url: QUrl) -> None:
        if url.scheme() in ("http", "https"):
            QDesktopServices.openUrl(url)


class Overlay(QWidget):
    asked = pyqtSignal(str)          # текст вопроса, может быть пустым
    preset_clicked = pyqtSignal(str)
    stop_clicked = pyqtSignal()
    snip_clicked = pyqtSignal()
    watch_clicked = pyqtSignal()
    settings_clicked = pyqtSignal()
    provider_picked = pyqtSignal(str)
    moved = pyqtSignal()

    def __init__(self):
        super().__init__(None, Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowStaysOnTopHint | Qt.WindowType.Tool)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setWindowTitle("Ассистент экрана")
        self.setStyleSheet(STYLE)
        self.resize(460, 560)
        self.setMinimumSize(400, 300)
        self._history = ""       # HTML завершённых реплик
        self._answer = ""        # Markdown текущего ответа
        self._busy = False
        self._excluded = False
        self._drag: QPoint | None = None
        self._placed = False
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(70)
        self._render_timer.timeout.connect(self._render)
        self._build()
        self.set_busy(False)

    # --- построение ---
    def _build(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        panel = QFrame()
        panel.setObjectName("panel")
        outer.addWidget(panel)
        box = QVBoxLayout(panel)
        box.setContentsMargins(12, 8, 12, 10)
        box.setSpacing(8)

        self._header = QWidget()
        head = QHBoxLayout(self._header)
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(2)
        title = QLabel("Ассистент")
        title.setObjectName("title")
        head.addWidget(title)
        head.addStretch()
        self.snip_btn = self._tool("Область", "Выделить область экрана", self.snip_clicked.emit)
        self.watch_btn = self._tool("Следить", "Следить за областью экрана",
                                    self.watch_clicked.emit)
        self.watch_btn.setCheckable(True)
        self.settings_btn = self._tool("Настройки", "Открыть настройки",
                                       self.settings_clicked.emit)
        self.hide_btn = self._tool("✕", "Скрыть в трей", self.hide)
        for b in (self.snip_btn, self.watch_btn, self.settings_btn, self.hide_btn):
            head.addWidget(b)
        self._header.installEventFilter(self)
        self._header.setCursor(Qt.CursorShape.SizeAllCursor)
        box.addWidget(self._header)

        self.preview = QLabel()
        self.preview.setObjectName("preview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.hide()
        box.addWidget(self.preview)

        presets = QHBoxLayout()
        presets.setSpacing(4)
        self.preset_btns: list[QPushButton] = []
        for pid, (label, _) in DEFAULT_PRESETS.items():
            b = QPushButton(label)
            b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            b.clicked.connect(lambda _=False, p=pid: self.preset_clicked.emit(p))
            self.preset_btns.append(b)
            presets.addWidget(b)
        box.addLayout(presets)

        self.view = _AnswerView()
        box.addWidget(self.view, 1)

        row = QHBoxLayout()
        row.setSpacing(6)
        self.input = QLineEdit()
        self.input.setPlaceholderText("Вопрос (Enter: быстрый ответ)")
        self.input.returnPressed.connect(self._send)
        self.send_btn = QPushButton()
        self.send_btn.setObjectName("send")
        self.send_btn.clicked.connect(self._send_or_stop)
        row.addWidget(self.input, 1)
        row.addWidget(self.send_btn)
        box.addLayout(row)

        foot = QHBoxLayout()
        self.provider_btn = self._tool("", "Кто отвечает", lambda: None)
        self.provider_btn.setObjectName("provider")
        self.provider_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        self.provider_menu = QMenu(self)
        self.provider_btn.setMenu(self.provider_menu)
        foot.addWidget(self.provider_btn)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.copy_btn = self._tool("Копировать", "Скопировать последний ответ", self.copy_answer)
        foot.addWidget(self.status, 1)
        foot.addWidget(self.copy_btn)
        foot.addWidget(QSizeGrip(self), 0, Qt.AlignmentFlag.AlignBottom)
        box.addLayout(foot)

    @staticmethod
    def _tool(text: str, tip: str, slot) -> QToolButton:
        b = QToolButton()
        b.setText(text)
        b.setToolTip(tip)
        b.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        b.setCursor(Qt.CursorShape.ArrowCursor)
        b.clicked.connect(lambda _=False: slot())
        return b

    # --- показ и перемещение ---
    def present(self, activate: bool) -> None:
        """Показать окно. activate=False: не забирать фокус у текущей программы."""
        if not self._placed:
            area = QGuiApplication.primaryScreen().availableGeometry()
            self.move(area.right() - self.width() - 24, area.top() + 60)
            self._placed = True
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, not activate)
        self.show()
        if activate:
            self.raise_()
            self.activateWindow()
            self.input.setFocus()

    def restore_place(self, saved: str) -> None:
        """Вернуть окно на прежнее место, если этот монитор ещё подключён."""
        try:
            x, y, w, h = (int(v) for v in saved.split(","))
        except ValueError:
            return
        grip = QRect(x, y, w, 40)  # за эту полосу окно двигают, она должна быть видна
        for screen in QGuiApplication.screens():
            seen = screen.availableGeometry().intersected(grip)
            if seen.width() >= 120 and seen.height() >= 20:
                self.resize(w, h)
                self.move(x, y)
                self._placed = True
                return

    def place(self) -> str:
        return f"{self.x()},{self.y()},{self.width()},{self.height()}" if self._placed else ""

    def set_excluded(self, excluded: bool) -> bool:
        """Убрать окно со снимков экрана на время наблюдения."""
        self._excluded = excluded
        return set_excluded_from_capture(int(self.winId()), excluded)

    def showEvent(self, e):
        super().showEvent(e)
        if self._excluded:  # Qt мог пересоздать системное окно
            set_excluded_from_capture(int(self.winId()), True)

    def eventFilter(self, obj, e):
        if obj is self._header:
            if (e.type() == QEvent.Type.MouseButtonPress
                    and e.button() == Qt.MouseButton.LeftButton):
                self._drag = e.globalPosition().toPoint() - self.pos()
                return True
            if e.type() == QEvent.Type.MouseMove and self._drag is not None:
                self.move(e.globalPosition().toPoint() - self._drag)
                return True
            if e.type() == QEvent.Type.MouseButtonRelease:
                self._drag = None
        return super().eventFilter(obj, e)

    def moveEvent(self, e):
        super().moveEvent(e)
        self.moved.emit()

    def resizeEvent(self, e):
        super().resizeEvent(e)
        self.moved.emit()

    def keyPressEvent(self, e):
        if e.key() == Qt.Key.Key_Escape:
            self.hide()
        else:
            super().keyPressEvent(e)

    # --- содержимое ---
    def new_dialog(self, image: Image.Image) -> None:
        self._render_timer.stop()
        self._history = self._answer = ""
        self.set_busy(False)
        self._render()
        thumb = image.copy()
        ratio = self.devicePixelRatioF()
        thumb.thumbnail((round(400 * ratio), round(110 * ratio)))
        pm = to_pixmap(thumb)
        pm.setDevicePixelRatio(ratio)
        self.preview.setPixmap(pm)
        self.preview.setToolTip(f"{image.width} × {image.height} px")
        self.preview.show()

    def begin_answer(self, question: str) -> None:
        self._commit()
        self._history += f'<p class="question"><b>Ты:</b> {escape(question)}</p>'
        self.set_busy(True)
        self._render()

    def append_chunk(self, text: str) -> None:
        self._answer += text
        if not self._render_timer.isActive():
            self._render_timer.start()

    def finish_answer(self, error: str = "") -> None:
        self._render_timer.stop()
        if error:
            self._commit()
            self._history += f'<p class="error">{escape(error)}</p>'
        self.set_busy(False)
        self._render()

    @property
    def answer(self) -> str:
        return self._answer

    def _commit(self) -> None:
        if self._answer:
            self._history += render_markdown(self._answer)
            self._answer = ""

    def _render(self) -> None:
        bar = self.view.verticalScrollBar()
        at_bottom, old = bar.value() >= bar.maximum() - 8, bar.value()
        html = self._history + (render_markdown(self._answer) if self._answer else "")
        self.view.setHtml(html)
        bar.setValue(bar.maximum() if at_bottom else old)

    def set_busy(self, busy: bool) -> None:
        self._busy = busy
        self.send_btn.setText("Стоп" if busy else "Отправить")
        for b in self.preset_btns:
            b.setEnabled(not busy)
        self.set_status("Думаю…" if busy else "")

    def set_status(self, text: str) -> None:
        self.status.setText(text)

    def set_providers(self, models: dict[str, str], current: str) -> None:
        """models: провайдер -> модель, только те, которыми можно пользоваться."""
        self.provider_btn.setText(f"{PROVIDER_SHORT[current]} ▾")
        self.provider_btn.setToolTip(f"Отвечает {models[current]}. Нажми, чтобы сменить")
        self.provider_menu.clear()
        group = QActionGroup(self.provider_menu)
        for p, model in models.items():
            action = self.provider_menu.addAction(f"{PROVIDER_SHORT[p]}:  {model}")
            action.setCheckable(True)
            action.setChecked(p == current)
            action.triggered.connect(lambda _=False, p=p: self.provider_picked.emit(p))
            group.addAction(action)

    def set_watching(self, on: bool) -> None:
        self.watch_btn.setChecked(on)
        self.watch_btn.setText("Стоп слежения" if on else "Следить")

    def _send(self) -> None:
        if self._busy:
            return
        text = self.input.text().strip()
        self.input.clear()
        self.asked.emit(text)

    def _send_or_stop(self) -> None:
        if self._busy:
            self.stop_clicked.emit()
        else:
            self._send()

    def copy_answer(self) -> None:
        text = self._answer or self.view.toPlainText()
        if text:
            QGuiApplication.clipboard().setText(text)
            self.set_status("Скопировано")
