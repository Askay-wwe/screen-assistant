"""Точка входа: приложение, трей и связывание модулей."""
from __future__ import annotations

import logging
import os
import sys
import tempfile
from logging.handlers import RotatingFileHandler
from pathlib import Path

from PIL import Image
from PyQt6.QtCore import QLockFile, QObject, Qt, QTimer
from PyQt6.QtGui import QAction, QColor, QCursor, QGuiApplication, QIcon, QPainter, QPixmap
from PyQt6.QtWidgets import QApplication, QDialog, QMenu, QMessageBox, QSystemTrayIcon

from ai_client import AIWorker, Request, Turn, only_last_image, preload
from capture import Region, encode_image, grab, screen_region
from config import (
    APP_NAME, BASE_DIR, DEFAULT_PRESETS, FIXED_LANGUAGE_PRESETS, KEYLESS_PROVIDERS,
    LANGUAGE_PROMPTS, PROVIDER_SHORT, PROVIDERS, SYSTEM_PROMPT, Settings, get_api_key,
)
from hotkeys import HotkeyManager
from overlay import Overlay
from settings_dialog import SettingsDialog
from snipping import Snipper
from watcher import Watcher

log = logging.getLogger(__name__)

HIDE_DELAY_MS = 180  # столько Windows нужно, чтобы убрать скрытое окно с экрана


def make_icon(watching: bool) -> QIcon:
    pm = QPixmap(64, 64)
    pm.fill(Qt.GlobalColor.transparent)
    p = QPainter(pm)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    p.setPen(Qt.PenStyle.NoPen)
    p.setBrush(QColor("#d64550" if watching else "#2f6fb5"))
    p.drawRoundedRect(4, 4, 56, 56, 14, 14)
    p.setBrush(QColor("white"))
    p.drawEllipse(18, 18, 28, 28)
    p.setBrush(QColor("#181a21"))
    p.drawEllipse(26, 26, 12, 12)
    p.end()
    return QIcon(pm)


class Assistant(QObject):
    def __init__(self, app: QApplication):
        super().__init__()
        self.app = app
        self.settings = Settings.load()
        self.turns: list[Turn] = []
        self.image: tuple[bytes, str] | None = None  # снимок, ещё не отправленный в диалог
        self.worker: AIWorker | None = None
        self._workers: set[AIWorker] = set()  # держим ссылки, пока потоки не закончат
        self.watcher: Watcher | None = None
        self._use_mask = False
        self._snip_for_watch = False
        self._was_visible = False
        self._capturing = False
        self._dialog: SettingsDialog | None = None

        self.overlay = Overlay()
        self.overlay.setWindowOpacity(self.settings.opacity / 100)
        self.overlay.asked.connect(self.ask)
        self.overlay.preset_clicked.connect(self.ask_preset)
        self.overlay.stop_clicked.connect(self.stop_answer)
        self.overlay.snip_clicked.connect(self.snip)
        self.overlay.watch_clicked.connect(self.toggle_watch)
        self.overlay.settings_clicked.connect(self.open_settings)
        self.overlay.provider_picked.connect(self.pick_provider)
        self.overlay.moved.connect(self._update_mask)
        self.overlay.restore_place(self.settings.window)
        self._place_timer = QTimer(self)
        self._place_timer.setSingleShot(True)
        self._place_timer.setInterval(1000)
        self._place_timer.timeout.connect(self._save_place)
        self.overlay.moved.connect(self._place_timer.start)
        self._show_providers()
        self.overlay.input.textChanged.connect(self._update_hold)

        self.snipper = Snipper(self)
        self.snipper.selected.connect(self._on_snip)
        self.snipper.cancelled.connect(self._on_snip_cancelled)

        self.hotkeys = HotkeyManager(self)
        self.hotkeys.triggered.connect(self._on_hotkey)
        self._build_tray()
        app.aboutToQuit.connect(self.shutdown)

    def start(self) -> None:
        self.tray.show()
        self._register_hotkeys()
        preload(self.settings.provider)
        self.overlay.present(activate=False)
        if (self.settings.provider not in KEYLESS_PROVIDERS
                and not get_api_key(self.settings.provider)):
            self.overlay.finish_answer("Нет API-ключа. Нажми «Настройки» и вставь ключ.")

    # --- трей и хоткеи ---
    def _build_tray(self) -> None:
        self.tray = QSystemTrayIcon(make_icon(False), self)
        self.tray.setToolTip("Ассистент экрана")
        self.menu = QMenu()

        def add(text: str, slot) -> QAction:
            action = self.menu.addAction(text)
            action.triggered.connect(lambda _=False: slot())
            return action

        add("Выделить область", self.snip)
        add("Спросить про текущий кадр", self.ask_now)
        self.menu.addSeparator()
        add("Следить за областью…", lambda: self.snip(for_watch=True))
        add("Следить за всем экраном", self.watch_screen)
        self.act_stop = add("Остановить слежение", self.stop_watch)
        self.act_stop.setVisible(False)
        self.menu.addSeparator()
        add("Показать / скрыть окно", self.toggle_overlay)
        add("Настройки", self.open_settings)
        add("Выход", self.app.quit)
        self.tray.setContextMenu(self.menu)
        self.tray.activated.connect(
            lambda r: self.toggle_overlay()
            if r == QSystemTrayIcon.ActivationReason.Trigger else None)

    def _register_hotkeys(self) -> None:
        failed = self.hotkeys.start(self.settings.hotkeys)
        if failed:
            self.tray.showMessage("Хоткеи заняты", f"Не удалось назначить: {', '.join(failed)}. "
                                  "Поменяй их в настройках.")

    def _on_hotkey(self, action: str) -> None:
        {"snip": self.snip, "ask_now": self.ask_now, "toggle": self.toggle_overlay,
         "next_ai": self.next_provider, "copy": self.overlay.copy_answer,
         "settings": self.open_settings}[action]()

    def toggle_overlay(self) -> None:
        if self._capturing:
            return
        if self.overlay.isVisible():
            self.overlay.hide()
        else:
            self.overlay.present(activate=True)

    # --- выделение области ---
    def _hide_then(self, action) -> None:
        """Скрыть окно, дождаться, пока оно исчезнет с экрана, и выполнить действие."""
        self._capturing = True
        self._update_hold()
        self._was_visible = self.overlay.isVisible()
        self.overlay.hide()

        def run():
            try:
                action()
            except Exception:
                log.exception("Захват экрана не удался")
                self._capturing = False
                self._update_hold()
                self.overlay.present(activate=False)
                self.overlay.set_status("Не удалось снять экран. Подробности в app.log.")

        QTimer.singleShot(HIDE_DELAY_MS if self._was_visible else 0, run)

    def snip(self, for_watch: bool = False) -> None:
        if self._capturing or self._dialog:
            return
        self._snip_for_watch = for_watch
        hint = "Выдели область для слежения" if for_watch else "Выдели область"
        self._hide_then(lambda: self.snipper.start(f"{hint}  ·  Esc: отмена"))

    def _on_snip(self, image: Image.Image, region: Region) -> None:
        self._capturing = False
        if self._snip_for_watch:
            self.start_watch(region)
        else:
            self._new_dialog(image)
            self.overlay.present(activate=True)
        self._update_hold()

    def _on_snip_cancelled(self) -> None:
        self._capturing = False
        self._update_hold()
        if self._was_visible:
            self.overlay.present(activate=False)

    def ask_now(self) -> None:
        """Снять текущий кадр и сразу спросить, не дожидаясь изменений."""
        if self._capturing or self._dialog:
            return
        region = self.watcher.region if self.watcher else self._current_screen()
        question = self.overlay.input.text().strip()

        def shoot():
            image = grab(region)
            self._capturing = False
            self.overlay.input.clear()
            self._new_dialog(image)
            self.overlay.present(activate=False)
            self.ask(question)

        self._hide_then(shoot)

    @staticmethod
    def _current_screen() -> Region:
        screen = QGuiApplication.screenAt(QCursor.pos()) or QGuiApplication.primaryScreen()
        return screen_region(screen)

    # --- слежение ---
    def toggle_watch(self) -> None:
        if self.watcher:
            self.stop_watch()
        else:
            self.overlay.set_watching(False)  # кнопка загорится, когда область выбрана
            self.snip(for_watch=True)

    def watch_screen(self) -> None:
        self.start_watch(self._current_screen())

    def start_watch(self, region: Region) -> None:
        self.stop_watch()
        s = self.settings
        self.watcher = Watcher(region, s.watch_interval, s.watch_threshold,
                               s.watch_cooldown, s.watch_hourly_limit, self)
        self.watcher.changed.connect(self._on_frame)
        self.watcher.limit_hit.connect(lambda: self.overlay.set_status(
            "Лимит автозапросов в час исчерпан. Слежу дальше, но не отправляю."))
        self.watcher.failed.connect(self._on_watch_failed)
        self.overlay.present(activate=False)
        # Окно убирается со снимков только на время слежения, чтобы программа
        # не читала собственные ответы. Не вышло: закрашиваем его на кадрах.
        self._use_mask = not self.overlay.set_excluded(True)
        self._update_mask()
        self._update_hold()
        self._show_watching(True)
        self.overlay.set_status(f"Слежу: {region.width} × {region.height} px")
        self.watcher.start()

    def stop_watch(self) -> None:
        if not self.watcher:
            return
        watcher, self.watcher = self.watcher, None
        watcher.blockSignals(True)
        watcher.stop()
        watcher.deleteLater()
        self.overlay.set_excluded(False)
        self._show_watching(False)
        self.overlay.set_status("Слежение остановлено")

    def _show_watching(self, on: bool) -> None:
        self.overlay.set_watching(on)
        self.tray.setIcon(make_icon(on))
        self.tray.setToolTip("Ассистент экрана: идёт слежение" if on else "Ассистент экрана")
        self.act_stop.setVisible(on)

    def _on_frame(self, image: Image.Image) -> None:
        if not self.watcher:
            return
        if self.worker or self._capturing:
            self.watcher.gate.forget()  # кадр не отправлен, пусть придёт снова
            return
        self._new_dialog(image)
        if not self.overlay.isVisible():
            self.overlay.present(activate=False)
        self.ask("")

    def _on_watch_failed(self, text: str) -> None:
        self.stop_watch()
        self.overlay.set_status(f"Слежение остановлено, экран не снимается: {text}")

    def _update_hold(self) -> None:
        """Не заменять диалог, пока идёт ответ, выделение или пользователь печатает."""
        if self.watcher:
            self.watcher.hold = bool(
                self.worker or self._capturing or self.overlay.input.text().strip())

    def _update_mask(self) -> None:
        if not self.watcher or not self._use_mask:
            return
        geo, screen = self.overlay.frameGeometry(), self.overlay.screen()
        mon, sg = screen_region(screen), screen.geometry()
        k = mon.width / sg.width()
        self.watcher.mask = Region(
            mon.left + round((geo.x() - sg.x()) * k), mon.top + round((geo.y() - sg.y()) * k),
            round(geo.width() * k), round(geo.height() * k))

    # --- диалог с ИИ ---
    def _new_dialog(self, image: Image.Image) -> None:
        self._drop_worker()
        self.turns = []
        self.image = encode_image(image, self.settings.max_image_side)
        self.overlay.new_dialog(image)

    def ask(self, question: str) -> None:
        if question:
            self._send(question, question)
        else:
            self.ask_preset(self.settings.default_preset)

    def ask_preset(self, preset: str) -> None:
        if not self.image and not self.turns:
            self.overlay.set_status("Сначала выдели область или напиши вопрос.")
            return
        self._send(self.settings.prompts[preset], DEFAULT_PRESETS[preset][0],
                   fixed_language=preset in FIXED_LANGUAGE_PRESETS)

    def _send(self, prompt: str, shown: str, fixed_language: bool = False) -> None:
        if self.worker:
            return
        s = self.settings
        self.turns.append(Turn("user", prompt, self.image))
        self.image = None
        system = SYSTEM_PROMPT
        if not fixed_language:
            system += " " + LANGUAGE_PROMPTS[s.language]
        request = Request(
            provider=s.provider, model=s.model, api_key=get_api_key(s.provider), system=system,
            turns=only_last_image(self.turns), effort=s.effort,
            base_url=s.openai_base_url if s.provider == "openai" else "")
        self.overlay.begin_answer(shown)
        worker = AIWorker(request)
        self.worker = worker
        self._workers.add(worker)
        worker.chunk.connect(self.overlay.append_chunk)
        worker.failed.connect(self._on_failed)
        worker.done.connect(self._on_done)
        worker.finished.connect(lambda: (worker.wait(), self._workers.discard(worker)))
        self._update_hold()
        worker.start()

    def _on_done(self) -> None:
        if self.overlay.answer:
            self.turns.append(Turn("assistant", self.overlay.answer))
            self._end_answer()
        else:
            self._on_failed("ИИ вернул пустой ответ. Попробуй ещё раз.")

    def _on_failed(self, message: str) -> None:
        self._rollback()
        self._end_answer(message)

    def _rollback(self) -> None:
        """Вернуть снимок, чтобы неудавшийся вопрос можно было задать ещё раз."""
        self.image = self.turns.pop().image

    def stop_answer(self) -> None:
        if not self.worker:
            return
        partial = self.overlay.answer
        self._drop_worker()
        if partial:
            self.turns.append(Turn("assistant", partial))
        else:
            self._rollback()
        self._end_answer()
        self.overlay.set_status("Остановлено")

    def _drop_worker(self) -> None:
        if self.worker:
            # Уже отправленные в очередь куски не должны попасть в новый ответ
            self.worker.cancel()
            for sig in (self.worker.chunk, self.worker.failed, self.worker.done):
                sig.disconnect()
            self.worker = None

    def _end_answer(self, error: str = "") -> None:
        self.worker = None
        self.overlay.finish_answer(error)
        self._update_hold()

    # --- выбор ИИ в окне ---
    def _usable_providers(self) -> list[str]:
        return [p for p in PROVIDERS
                if p == self.settings.provider or p in KEYLESS_PROVIDERS or get_api_key(p)]

    def _show_providers(self) -> None:
        s = self.settings
        self.overlay.set_providers({p: s.models[p] for p in self._usable_providers()}, s.provider)

    def next_provider(self) -> None:
        usable = self._usable_providers()
        self.pick_provider(usable[(usable.index(self.settings.provider) + 1) % len(usable)])
        if not self.overlay.isVisible():
            self.tray.showMessage("Ассистент экрана",
                                  f"Отвечает {PROVIDER_SHORT[self.settings.provider]}")

    def pick_provider(self, provider: str) -> None:
        """Сменить ИИ. Диалог сохраняется, ответ в процессе дописывает прежний."""
        if provider == self.settings.provider:
            return
        self.settings.provider = provider
        preload(provider)
        self._show_providers()
        self._save_quietly()
        if not self.worker:
            self.overlay.set_status(f"Теперь отвечает {PROVIDER_SHORT[provider]}")

    # --- настройки и выход ---
    def _save_quietly(self) -> None:
        try:
            self.settings.save()
        except OSError as e:
            log.warning("config.json не сохранён: %s", e)

    def _save_place(self) -> None:
        place = self.overlay.place()
        if place and place != self.settings.window:
            self.settings.window = place
            self._save_quietly()

    def open_settings(self) -> None:
        if self._dialog or self._capturing:
            return
        # На время ввода нового сочетания старые хоткеи должны быть свободны
        self.hotkeys.stop()
        self._dialog = SettingsDialog(self.settings)
        self._dialog.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)
        accepted = self._dialog.exec() == QDialog.DialogCode.Accepted
        new = self._dialog.result_settings
        self._dialog.deleteLater()
        self._dialog = None
        if accepted:
            self._apply_settings(new)
        self._register_hotkeys()

    def _apply_settings(self, new: Settings) -> None:
        new.window = self.settings.window  # окно могли подвинуть, пока настройки открыты
        self.settings = new
        preload(new.provider)
        self._show_providers()
        self.overlay.setWindowOpacity(new.opacity / 100)
        try:
            new.save()
        except OSError as e:
            QMessageBox.warning(None, "Настройки", f"Не удалось сохранить config.json: {e}")
        if self.watcher:
            self.start_watch(self.watcher.region)
        else:
            self.overlay.set_status("Настройки сохранены")

    def shutdown(self) -> None:
        self._save_place()
        self.stop_watch()
        self._drop_worker()
        self.hotkeys.stop()
        self.tray.hide()
        for w in list(self._workers):
            w.wait(1500)

    def has_running_requests(self) -> bool:
        return any(w.isRunning() for w in self._workers)


def setup_logging() -> None:
    handler = RotatingFileHandler(BASE_DIR / "app.log", maxBytes=500_000, backupCount=1,
                                  encoding="utf-8")
    logging.basicConfig(level=logging.WARNING, handlers=[handler],
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Без этого PyQt6 закрывает программу при любой ошибке в обработчике
    sys.excepthook = lambda *exc: log.critical("Необработанная ошибка", exc_info=exc)


def main() -> int:
    setup_logging()
    app = QApplication(sys.argv)
    app.setApplicationName(APP_NAME)
    app.setWindowIcon(make_icon(False))
    app.setQuitOnLastWindowClosed(False)
    lock = QLockFile(str(Path(tempfile.gettempdir()) / f"{APP_NAME}.lock"))
    lock.setStaleLockTime(0)
    if not lock.tryLock(100):
        QMessageBox.information(None, "Ассистент экрана",
                                "Программа уже запущена, её значок в трее.")
        return 0
    assistant = Assistant(app)
    assistant.start()
    code = app.exec()
    if assistant.has_running_requests():
        # Зависший сетевой запрос не должен мешать выходу
        lock.unlock()
        logging.shutdown()
        os._exit(code)
    return code


if __name__ == "__main__":
    sys.exit(main())
