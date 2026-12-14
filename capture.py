"""Захват экрана, подготовка картинки для ИИ и сравнение кадров."""
from __future__ import annotations

import ctypes
import io
import logging
import sys
from dataclasses import dataclass

import numpy as np
from mss import MSS
from PIL import Image
from PyQt6.QtGui import QImage, QPixmap, QScreen

log = logging.getLogger(__name__)

WDA_NONE = 0x00
WDA_EXCLUDEFROMCAPTURE = 0x11
MAX_IMAGE_BYTES = 3_500_000


@dataclass(frozen=True)
class Region:
    """Прямоугольник в координатах mss (на Windows это физические пиксели)."""
    left: int
    top: int
    width: int
    height: int

    def as_mss(self) -> dict[str, int]:
        return {"left": self.left, "top": self.top, "width": self.width, "height": self.height}


def grab(region: Region, sct: MSS | None = None) -> Image.Image:
    if sct is None:
        with MSS() as own:
            return grab(region, own)
    shot = sct.grab(region.as_mss())
    return Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")


def screen_region(screen: QScreen) -> Region:
    """Монитор mss, соответствующий экрану Qt (Qt считает в логических пикселях)."""
    geo, dpr = screen.geometry(), screen.devicePixelRatio()
    if sys.platform == "darwin":
        dpr = 1.0  # на macOS mss тоже считает в логических точках
    want = (geo.x(), geo.y(), geo.width() * dpr, geo.height() * dpr)
    with MSS() as sct:
        monitors = [Region(m["left"], m["top"], m["width"], m["height"]) for m in sct.monitors[1:]]
    return min(
        monitors,
        key=lambda r: sum(abs(a - b) for a, b in zip((r.left, r.top, r.width, r.height), want)),
    )


def logical_to_region(screen: QScreen, x: float, y: float, w: float, h: float) -> Region:
    """Прямоугольник внутри экрана Qt (локальные логические координаты) -> Region."""
    mon, geo = screen_region(screen), screen.geometry()
    kx, ky = mon.width / geo.width(), mon.height / geo.height()
    x0, y0 = max(0, round(x * kx)), max(0, round(y * ky))
    x1, y1 = min(mon.width, round((x + w) * kx)), min(mon.height, round((y + h) * ky))
    return Region(mon.left + x0, mon.top + y0, max(1, x1 - x0), max(1, y1 - y0))


def to_pixmap(img: Image.Image) -> QPixmap:
    img = img.convert("RGB")
    data = img.tobytes()
    qimg = QImage(data, img.width, img.height, img.width * 3, QImage.Format.Format_RGB888)
    return QPixmap.fromImage(qimg.copy())  # copy: QImage не владеет буфером data


def encode_image(img: Image.Image, max_side: int) -> tuple[bytes, str]:
    """(байты, mime). PNG сохраняет текст чётким; слишком тяжёлые кадры идут в JPEG."""
    img = img.convert("RGB")
    if max(img.size) > max_side:
        k = max_side / max(img.size)
        img = img.resize((max(1, round(img.width * k)), max(1, round(img.height * k))),
                         Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    if buf.tell() <= MAX_IMAGE_BYTES:
        return buf.getvalue(), "image/png"
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=88)
    return buf.getvalue(), "image/jpeg"


_CELL = 8          # сторона ячейки на уменьшенном кадре
_CELL_DELTA = 3.0  # средняя разница яркости (0-255), с которой ячейка считается изменённой


def signature(img: Image.Image) -> np.ndarray:
    """Уменьшенная серая копия кадра для быстрого сравнения."""
    k = min(1.0, 480 / max(img.size))
    size = (max(_CELL, round(img.width * k)), max(_CELL, round(img.height * k)))
    return np.asarray(img.convert("L").resize(size, Image.Resampling.BOX), dtype=np.float32)


def changed_percent(a: np.ndarray, b: np.ndarray) -> float:
    """Какой процент площади кадра изменился.

    Считаем по ячейкам, а не одним MSE на весь кадр: иначе новый текст в небольшой
    части большого экрана теряется в среднем значении.
    """
    if a.shape != b.shape:
        return 100.0
    diff = np.abs(a - b)
    h, w = diff.shape
    rows, cols = -(-h // _CELL), -(-w // _CELL)
    padded = np.zeros((rows * _CELL, cols * _CELL), dtype=np.float32)
    padded[:h, :w] = diff
    cells = padded.reshape(rows, _CELL, cols, _CELL).mean(axis=(1, 3))
    return float((cells > _CELL_DELTA).mean() * 100)


def set_excluded_from_capture(hwnd: int, excluded: bool) -> bool:
    """Убрать окно со снимков экрана. True, если система это поддержала."""
    if sys.platform != "win32":
        return False
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.SetWindowDisplayAffinity.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    user32.SetWindowDisplayAffinity.restype = ctypes.c_int
    ok = bool(user32.SetWindowDisplayAffinity(
        hwnd, WDA_EXCLUDEFROMCAPTURE if excluded else WDA_NONE))
    if not ok:
        log.warning("SetWindowDisplayAffinity: ошибка %s", ctypes.get_last_error())
    return ok
