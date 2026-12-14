"""Глобальные горячие клавиши.

Windows: RegisterHotKey. Он работает по коду клавиши, поэтому не зависит от раскладки,
и сочетание не доходит до активной программы. Остальные ОС: pynput.
"""
from __future__ import annotations

import logging
import sys
import threading

from PyQt6.QtCore import QObject, pyqtSignal

log = logging.getLogger(__name__)

_MODS = {"CTRL": 0x2, "SHIFT": 0x4, "ALT": 0x1, "META": 0x8}
_NAMED_VK = {
    "SPACE": 0x20, "INS": 0x2D, "DEL": 0x2E, "HOME": 0x24, "END": 0x23,
    "PGUP": 0x21, "PGDOWN": 0x22, "LEFT": 0x25, "UP": 0x26, "RIGHT": 0x27, "DOWN": 0x28,
}
_CYRILLIC = dict(zip("ЙЦУКЕНГШЩЗФЫВАПРОЛДЯЧСМИТЬ", "QWERTYUIOPASDFGHJKLZXCVBNM"))


def normalize(text: str) -> str:
    """«ctrl+shift+ы» -> «Ctrl+Shift+S». ValueError, если сочетание не подходит."""
    parts = [p.strip().upper() for p in text.split("+") if p.strip()]
    if not parts:
        raise ValueError("Сочетание не задано")
    *mods, key = parts
    mods = ["META" if m == "WIN" else m for m in mods]
    key = _CYRILLIC.get(key, key)
    if any(m not in _MODS for m in mods):
        raise ValueError(f"Непонятное сочетание: {text}")
    is_f = key[:1] == "F" and key[1:].isdigit() and 1 <= int(key[1:]) <= 24
    is_char = len(key) == 1 and key.isascii() and key.isalnum()
    if not (is_f or is_char or key in _NAMED_VK):
        raise ValueError(f"Эта клавиша не поддерживается: {text}")
    if not is_f and not set(mods) - {"SHIFT"}:
        raise ValueError(f"Добавь Ctrl, Alt или Win: {text}")
    ordered = [m.title() for m in _MODS if m in mods]
    return "+".join([*ordered, key if is_f or is_char else key.title()])


def _to_win(hotkey: str) -> tuple[int, int]:
    *mods, key = normalize(hotkey).upper().split("+")
    flags = sum(_MODS[m] for m in mods)
    if key in _NAMED_VK:
        return flags, _NAMED_VK[key]
    if len(key) > 1:
        return flags, 0x70 + int(key[1:]) - 1
    return flags, ord(key)


def _to_pynput(hotkey: str) -> str:
    names = {"CTRL": "<ctrl>", "SHIFT": "<shift>", "ALT": "<alt>", "META": "<cmd>",
             "INS": "<insert>", "DEL": "<delete>", "PGUP": "<page_up>", "PGDOWN": "<page_down>"}
    return "+".join(
        names.get(p, p.lower() if len(p) == 1 else f"<{p.lower()}>")
        for p in normalize(hotkey).upper().split("+")
    )


class HotkeyManager(QObject):
    triggered = pyqtSignal(str)  # id действия

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._thread: threading.Thread | None = None
        self._thread_id = 0
        self._listener = None

    def start(self, hotkeys: dict[str, str]) -> list[str]:
        """Зарегистрировать сочетания. Возвращает те, что занять не удалось."""
        self.stop()
        hotkeys = {a: combo for a, combo in hotkeys.items() if combo}  # пустые не назначены
        if sys.platform == "win32":
            ready, failed = threading.Event(), []
            self._thread = threading.Thread(
                target=self._win_loop, args=(dict(hotkeys), ready, failed), daemon=True)
            self._thread.start()
            ready.wait(3)
            return failed
        return self._start_pynput(hotkeys)

    def stop(self) -> None:
        if self._thread and self._thread.is_alive() and self._thread_id:
            import ctypes
            ctypes.windll.user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)  # WM_QUIT
            self._thread.join(2)
        self._thread, self._thread_id = None, 0
        if self._listener:
            self._listener.stop()
            self._listener = None

    def _win_loop(self, hotkeys: dict[str, str], ready: threading.Event, failed: list[str]) -> None:
        import ctypes
        from ctypes import wintypes
        user32 = ctypes.WinDLL("user32", use_last_error=True)
        msg = wintypes.MSG()
        # Создаём очередь сообщений потока до того, как кто-то пошлёт WM_QUIT
        user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
        self._thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        ids: dict[int, str] = {}
        for n, (action, combo) in enumerate(hotkeys.items(), start=1):
            try:
                flags, vk = _to_win(combo)
                ok = user32.RegisterHotKey(None, n, flags | 0x4000, vk)  # MOD_NOREPEAT
            except ValueError:
                ok = False
            if ok:
                ids[n] = action
            else:
                failed.append(combo)
        ready.set()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            if msg.message == 0x0312 and msg.wParam in ids:  # WM_HOTKEY
                self.triggered.emit(ids[msg.wParam])
        for n in ids:
            user32.UnregisterHotKey(None, n)

    def _start_pynput(self, hotkeys: dict[str, str]) -> list[str]:
        from pynput import keyboard
        mapping, failed = {}, []
        for action, combo in hotkeys.items():
            try:
                mapping[_to_pynput(combo)] = lambda a=action: self.triggered.emit(a)
            except ValueError:
                failed.append(combo)
        try:
            self._listener = keyboard.GlobalHotKeys(mapping)
            self._listener.start()
        except Exception:
            log.exception("pynput не запустился")
            return list(hotkeys.values())
        return failed
