import hashlib
import logging
import os

import win32ui
import win32gui
import win32con
import win32api
from PIL import Image

from src.data.storage import CACHE_DIR, normalize_path


def icon_cache_path(exe_path):
    """Cache file for an exe icon; the hash keeps two 'game.exe' apart."""
    digest = hashlib.sha1(normalize_path(exe_path).encode('utf-8')).hexdigest()[:10]
    return os.path.join(CACHE_DIR, f"{os.path.basename(exe_path)}-{digest}.png")


def extract_icon(exe_path, save_path):
    """
    Extracts the large icon from the specified .exe file and saves it as a PNG.
    """
    icons = []
    screen_dc = None
    mem_dc = None
    bitmap = None
    old_bitmap = None
    try:
        ico_x = win32api.GetSystemMetrics(win32con.SM_CXICON)
        ico_y = win32api.GetSystemMetrics(win32con.SM_CYICON)

        large, small = win32gui.ExtractIconEx(exe_path, 0)
        icons = list(large) + list(small)
        if not large:
            return False

        screen_dc = win32gui.GetDC(0)
        source_dc = win32ui.CreateDCFromHandle(screen_dc)
        bitmap = win32ui.CreateBitmap()
        bitmap.CreateCompatibleBitmap(source_dc, ico_x, ico_y)
        mem_dc = source_dc.CreateCompatibleDC()
        old_bitmap = mem_dc.SelectObject(bitmap)
        mem_dc.DrawIcon((0, 0), large[0])

        info = bitmap.GetInfo()
        img = Image.frombuffer(
            'RGBA',
            (info['bmWidth'], info['bmHeight']),
            bitmap.GetBitmapBits(True), 'raw', 'BGRA', 0, 1
        )
        img.save(save_path)
        return True
    except Exception:
        logging.exception("Error extracting icon from %s", exe_path)
        return False
    finally:
        if mem_dc is not None:
            if old_bitmap is not None:
                mem_dc.SelectObject(old_bitmap)
            mem_dc.DeleteDC()
        if bitmap is not None and bitmap.GetHandle():
            win32gui.DeleteObject(bitmap.GetHandle())
        if screen_dc is not None:
            win32gui.ReleaseDC(0, screen_dc)
        for hicon in icons:
            win32gui.DestroyIcon(hicon)
