"""让原生窗口标题栏跟随应用内的日/夜主题。

pywebview 在 Windows 上使用系统原生标题栏，网页里的 CSS 变量管不到它；
这里通过 DWM 的 DWMWA_USE_IMMERSIVE_DARK_MODE 属性切换标题栏配色。
"""
from __future__ import annotations

import os
import sys
import threading
import time

WINDOW_TITLE = 'OneDragon ScriptChainer Plus'
_TRAY_WINDOW_CLASS = 'OneDragonScriptChainerTray'
_EXPLORER_WINDOW_CLASS = 'CabinetWClass'
"""文件资源管理器窗口类：标题可能是「<目录名> - 文件资源管理器」，不能误伤。"""

_THEME_LOCK = threading.Lock()
_CURRENT_THEME = 'dark'
_RETRY_THREAD: threading.Thread | None = None
_RETRY_SECONDS = 8.0

DWMWA_USE_IMMERSIVE_DARK_MODE = 20
"""Windows 10 1809+ 的属性号。"""
DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY = 19
"""旧版 Windows 10 的属性号。"""


def find_webview_window(title: str = WINDOW_TITLE):
    """查找本进程 pywebview 的可见原生窗口；找不到返回 None。

    文件资源管理器打开安装目录时，标题会是「OneDragon ScriptChainer Plus - 文件资源管理器」。
    仅按标题前缀匹配会误伤它，导致系统文件夹颜色被一起改掉，因此这里同时校验进程 ID 与窗口类。
    """
    if sys.platform != 'win32':
        return None
    import win32gui
    import win32process

    current_pid = os.getpid()
    found = []

    def visit(hwnd, _):
        if not win32gui.IsWindowVisible(hwnd):
            return
        text = win32gui.GetWindowText(hwnd)
        if text != title and not text.startswith(title + ' '):
            return
        cls = win32gui.GetClassName(hwnd)
        if cls in (_TRAY_WINDOW_CLASS, _EXPLORER_WINDOW_CLASS):
            return
        try:
            _, pid = win32process.GetWindowThreadProcessId(hwnd)
        except Exception:
            return
        if pid != current_pid:
            return
        found.append(hwnd)

    win32gui.EnumWindows(visit, None)
    return found[0] if found else None


def set_dark_mode(hwnd: int, dark: bool) -> bool:
    """调用 DWM 设置标题栏深色/浅色；返回是否成功。"""
    import ctypes
    from ctypes import wintypes

    dwm = ctypes.windll.dwmapi
    dwm.DwmSetWindowAttribute.argtypes = [
        wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    dwm.DwmSetWindowAttribute.restype = ctypes.c_long
    value = ctypes.c_int(1 if dark else 0)
    for attr in (DWMWA_USE_IMMERSIVE_DARK_MODE, DWMWA_USE_IMMERSIVE_DARK_MODE_LEGACY):
        result = dwm.DwmSetWindowAttribute(
            wintypes.HWND(hwnd), attr, ctypes.byref(value), ctypes.sizeof(value),
        )
        if result == 0:
            return True
    return False


def _apply_once(theme: str, title: str) -> bool:
    """立即尝试设置一次；窗口尚未出现时返回 False。"""
    hwnd = find_webview_window(title)
    if hwnd is None:
        return False
    try:
        return set_dark_mode(hwnd, theme != 'light')
    except Exception as e:
        print(f'设置标题栏主题失败: {e}', file=sys.stderr)
        return False


def _retry_apply(title: str) -> None:
    """首屏主题请求可能早于窗口创建，短时重试直到窗口可用。"""
    global _RETRY_THREAD
    deadline = time.monotonic() + _RETRY_SECONDS
    while time.monotonic() < deadline:
        with _THEME_LOCK:
            theme = _CURRENT_THEME
        if _apply_once(theme, title):
            return
        time.sleep(0.1)
    with _THEME_LOCK:
        _RETRY_THREAD = None


def apply_titlebar_theme(
    theme: str, title: str = WINDOW_TITLE, retry: bool = True,
) -> bool:
    """把标题栏设为深色（dark）或浅色（light）。

    Args:
        theme: 'light' 为浅色，其余按深色处理。
        title: 目标窗口标题。
        retry: 窗口尚未出现时是否后台短时重试；测试可传 False。

    Returns:
        True 表示本次已应用；窗口未就绪、非 Windows 或 API 失败时返回 False。
    """
    global _CURRENT_THEME, _RETRY_THREAD
    if sys.platform != 'win32':
        return False
    normalized = 'light' if theme == 'light' else 'dark'
    with _THEME_LOCK:
        _CURRENT_THEME = normalized
    if _apply_once(normalized, title):
        return True
    if not retry:
        return False
    with _THEME_LOCK:
        if _RETRY_THREAD is None or not _RETRY_THREAD.is_alive():
            _RETRY_THREAD = threading.Thread(
                target=_retry_apply, args=(title,), name='titlebar-theme-retry', daemon=True,
            )
            _RETRY_THREAD.start()
    return False
