"""Наблюдение за областью экрана: отдаёт кадр, только когда он заметно изменился."""
from __future__ import annotations

import logging
import threading
import time
from collections import deque

from mss import MSS
from PIL import Image, ImageDraw
from PyQt6.QtCore import QThread, pyqtSignal

from capture import Region, changed_percent, grab, signature

log = logging.getLogger(__name__)


class ChangeGate:
    """Решает, отправлять ли кадр. Отдельно от потока, чтобы логику можно было проверить."""

    def __init__(self, threshold: float, cooldown: float, hourly_limit: int):
        self.threshold, self.cooldown, self.hourly_limit = threshold, cooldown, hourly_limit
        self._last_sent = None    # подпись последнего отправленного кадра
        self._previous = None     # подпись предыдущего кадра
        self._unstable = 0
        self._sent_at: deque[float] = deque()

    def limit_reached(self, now: float) -> bool:
        while self._sent_at and now - self._sent_at[0] >= 3600:
            self._sent_at.popleft()
        return len(self._sent_at) >= self.hourly_limit

    def check(self, sig, now: float) -> bool:
        previous, self._previous = self._previous, sig
        # Сравниваем с последним отправленным кадром, а не с предыдущим:
        # так медленные изменения накапливаются и не теряются за время cooldown.
        if self._last_sent is not None and changed_percent(self._last_sent, sig) < self.threshold:
            self._unstable = 0
            return False
        # Ждём, пока картинка успокоится (прокрутка, анимация), но не дольше трёх кадров.
        if previous is not None and changed_percent(previous, sig) >= self.threshold:
            self._unstable += 1
            if self._unstable < 3:
                return False
        if self._sent_at and now - self._sent_at[-1] < self.cooldown:
            return False
        return not self.limit_reached(now)

    def mark_sent(self, sig, now: float) -> None:
        self._last_sent = sig
        self._unstable = 0
        self._sent_at.append(now)

    def forget(self) -> None:
        """Кадр в итоге не ушёл к ИИ: считать его неотправленным."""
        self._last_sent = None
        if self._sent_at:
            self._sent_at.pop()


class Watcher(QThread):
    changed = pyqtSignal(object)   # Image
    limit_hit = pyqtSignal()
    failed = pyqtSignal(str)

    def __init__(self, region: Region, interval: float, threshold: float,
                 cooldown: float, hourly_limit: int, parent=None):
        super().__init__(parent)
        self.region, self.interval = region, interval
        self.gate = ChangeGate(threshold, cooldown, hourly_limit)
        self.mask: Region | None = None  # закрасить окно программы, если ОС не умеет его скрыть
        self.hold = False                # идёт ответ, выделение области или ввод вопроса
        self._stop = threading.Event()

    def stop(self) -> None:
        self._stop.set()
        self.wait(5000)

    def run(self) -> None:
        errors, warned = 0, False
        with MSS() as sct:
            while not self._stop.is_set():
                if not self.hold:
                    try:
                        img = grab(self.region, sct)
                        errors = 0
                    except Exception as e:  # например, экран заблокирован
                        errors += 1
                        log.warning("Кадр не снят: %s", e)
                        if errors >= 10:
                            self.failed.emit(str(e))
                            return
                    else:
                        self._apply_mask(img)
                        sig, now = signature(img), time.monotonic()
                        if self.gate.check(sig, now) and not self.hold:
                            self.gate.mark_sent(sig, now)
                            self.changed.emit(img)
                        reached = self.gate.limit_reached(now)
                        if reached and not warned:
                            self.limit_hit.emit()
                        warned = reached
                self._stop.wait(self.interval)

    def _apply_mask(self, img: Image.Image) -> None:
        m = self.mask
        if m is None:
            return
        k = img.width / self.region.width
        x0, y0 = (m.left - self.region.left) * k, (m.top - self.region.top) * k
        x1, y1 = x0 + m.width * k, y0 + m.height * k
        if x1 > 0 and y1 > 0 and x0 < img.width and y0 < img.height:
            ImageDraw.Draw(img).rectangle((x0, y0, x1, y1), fill=(40, 40, 40))
