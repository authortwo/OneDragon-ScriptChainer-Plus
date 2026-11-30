"""Windows 系统托盘图标：关闭窗口后仍可打开界面 / 停止后台服务 / 退出。

使用 pywin32 直接注册 Shell_NotifyIcon，不引入额外依赖。
托盘消息循环跑在独立线程，避免阻塞 pywebview 的主线程消息循环。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Callable

if sys.platform == 'win32':
    import pythoncom
    import win32api
    import win32con
    import win32event
    import win32gui
else:  # 非 Windows 上保持可导入，运行时自动降级为无托盘
    pythoncom = win32api = win32con = win32event = win32gui = None

_TRAY_MUTEX_NAME = 'Local\\OneDragonScriptChainerTray'
"""同一会话只允许一个托盘图标：GUI 与 daemon 谁先启动谁持有。"""

_GUI_INSTANCE_MUTEX_NAME = 'Local\\OneDragonScriptChainerGuiInstance'
"""同一会话只允许一个界面进程：重复双击只唤醒已有窗口，不再新起托盘。"""

_GUI_EXIT_EVENT_NAME = 'Local\\OneDragonScriptChainerGuiExit'
"""daemon 托盘退出时通知界面进程一并结束。"""

_GUI_OPEN_EVENT_NAME = 'Local\\OneDragonScriptChainerGuiOpen'
"""托盘「打开界面」通知已存在的界面进程重新显示窗口，避免重复启动进程。"""

_GUI_ALIVE_EVENT_NAME = 'Local\\OneDragonScriptChainerGuiAlive'
"""界面进程存活标记；句柄随进程退出自动释放，供 daemon 判断是否要拉起新进程。"""


def acquire_tray_ownership():
    """尝试取得托盘所有权。

    Returns:
        互斥体句柄表示取得；None 表示已有其他进程持有，调用方不应显示托盘。
    """
    if sys.platform != 'win32':
        return None
    try:
        mutex = win32event.CreateMutex(None, False, _TRAY_MUTEX_NAME)
        result = win32event.WaitForSingleObject(mutex, 0)
    except Exception as e:
        print(f'获取托盘所有权失败：{e}', file=sys.stderr)
        return None
    if result in (win32con.WAIT_OBJECT_0, win32con.WAIT_ABANDONED):
        return mutex  # WAIT_ABANDONED 表示原持有者崩溃，所有权已转给本进程
    try:
        win32api.CloseHandle(mutex)
    except Exception:
        pass
    return None


def release_tray_ownership(handle) -> None:
    """释放托盘所有权，供托盘关闭或进程退出时调用。"""
    if handle is None or sys.platform != 'win32':
        return
    try:
        win32event.ReleaseMutex(handle)
    except Exception:
        pass
    try:
        win32api.CloseHandle(handle)
    except Exception:
        pass


def acquire_gui_instance():
    """尝试成为本会话唯一的界面进程。

    Returns:
        互斥体句柄表示取得；None 表示已有界面进程在运行；非 Windows 返回 True
        表示不做单实例限制（仍可正常启动）。
    """
    if sys.platform != 'win32':
        return True
    try:
        mutex = win32event.CreateMutex(None, False, _GUI_INSTANCE_MUTEX_NAME)
        result = win32event.WaitForSingleObject(mutex, 0)
    except Exception as e:
        print(f'获取界面单实例锁失败：{e}', file=sys.stderr)
        return None
    if result in (win32con.WAIT_OBJECT_0, win32con.WAIT_ABANDONED):
        return mutex
    try:
        win32api.CloseHandle(mutex)
    except Exception:
        pass
    return None


def release_gui_instance(handle) -> None:
    """释放界面单实例锁。"""
    if handle is None or sys.platform != 'win32':
        return
    try:
        win32event.ReleaseMutex(handle)
    except Exception:
        pass
    try:
        win32api.CloseHandle(handle)
    except Exception:
        pass


def create_gui_exit_event():
    """创建（或打开）界面退出事件；调用方需先 ResetEvent 再监听。"""
    if sys.platform != 'win32':
        return None
    try:
        return win32event.CreateEvent(None, True, False, _GUI_EXIT_EVENT_NAME)
    except Exception as e:
        print(f'创建界面退出事件失败：{e}', file=sys.stderr)
        return None


def reset_gui_exit_event(handle) -> None:
    """清除残留的退出信号，避免界面刚启动就被上一次事件误关。"""
    if handle is None or sys.platform != 'win32':
        return
    try:
        win32event.ResetEvent(handle)
    except Exception:
        pass


def signal_gui_exit() -> bool:
    """通知界面进程退出；无界面进程在监听时也安全。"""
    handle = create_gui_exit_event()
    if handle is None:
        return False
    try:
        win32event.SetEvent(handle)
        return True
    except Exception as e:
        print(f'通知界面退出失败：{e}', file=sys.stderr)
        return False
    finally:
        try:
            win32api.CloseHandle(handle)
        except Exception:
            pass


def wait_gui_exit(handle, timeout_ms: int = 1000) -> bool:
    """等待退出事件，返回本轮是否收到信号。"""
    if handle is None or sys.platform != 'win32':
        return False
    try:
        return win32event.WaitForSingleObject(handle, timeout_ms) == win32con.WAIT_OBJECT_0
    except Exception:
        return False


def create_gui_open_event():
    """创建（或打开）界面显示请求事件；界面进程启动时应 ResetEvent。"""
    if sys.platform != 'win32':
        return None
    try:
        return win32event.CreateEvent(None, True, False, _GUI_OPEN_EVENT_NAME)
    except Exception as e:
        print(f'创建界面显示事件失败：{e}', file=sys.stderr)
        return None


def reset_gui_open_event(handle) -> None:
    """清除上一次的显示请求，避免界面一启动就被误触发。"""
    if handle is None or sys.platform != 'win32':
        return
    try:
        win32event.ResetEvent(handle)
    except Exception:
        pass


def wait_gui_open(handle, timeout_ms: int = 1000) -> bool:
    """等待托盘发来的显示界面请求。"""
    if handle is None or sys.platform != 'win32':
        return False
    try:
        return win32event.WaitForSingleObject(handle, timeout_ms) == win32con.WAIT_OBJECT_0
    except Exception:
        return False


def signal_gui_open() -> bool:
    """通知界面进程显示窗口；没有界面进程时返回 False。"""
    if sys.platform != 'win32':
        return False
    try:
        handle = win32event.OpenEvent(
            win32con.EVENT_MODIFY_STATE, False, _GUI_OPEN_EVENT_NAME,
        )
    except Exception:
        return False
    try:
        win32event.SetEvent(handle)
        return True
    except Exception as e:
        print(f'通知界面显示失败：{e}', file=sys.stderr)
        return False
    finally:
        try:
            win32api.CloseHandle(handle)
        except Exception:
            pass


def create_gui_alive_event():
    """标记当前进程为界面进程；返回的句柄需由界面进程持有到退出。"""
    if sys.platform != 'win32':
        return None
    try:
        handle = win32event.CreateEvent(None, True, False, _GUI_ALIVE_EVENT_NAME)
        win32event.SetEvent(handle)
        return handle
    except Exception as e:
        print(f'创建界面存活标记失败：{e}', file=sys.stderr)
        return None


def gui_alive() -> bool:
    """是否已有界面进程；只短暂打开句柄，不延长其生命周期。"""
    if sys.platform != 'win32':
        return False
    try:
        handle = win32event.OpenEvent(
            win32con.SYNCHRONIZE, False, _GUI_ALIVE_EVENT_NAME,
        )
    except Exception:
        return False
    try:
        return win32event.WaitForSingleObject(handle, 0) == win32con.WAIT_OBJECT_0
    finally:
        try:
            win32api.CloseHandle(handle)
        except Exception:
            pass


def close_event_handle(handle) -> None:
    """释放本进程持有的命名事件句柄。"""
    if handle is None or sys.platform != 'win32':
        return
    try:
        win32api.CloseHandle(handle)
    except Exception:
        pass


class SystemTray:
    """最小可用的 Windows 托盘图标。"""

    _CLASS_NAME = 'OneDragonScriptChainerTray'
    _WM_TRAY = win32con.WM_USER + 20 if win32con is not None else 0
    _MENU_OPEN = 1001
    _MENU_STOP = 1002
    _MENU_EXIT = 1003

    def __init__(
        self,
        icon_path: str | Path,
        on_open: Callable[[], None],
        on_stop_daemon: Callable[[], tuple[bool, str]],
        on_exit: Callable[[], None],
        tooltip: str = '一条龙 千机链',
        show_stop: bool = True,
    ) -> None:
        self.icon_path = str(icon_path)
        self.on_open = on_open
        self.on_stop_daemon = on_stop_daemon
        self.on_exit = on_exit
        self.tooltip = tooltip
        self.show_stop = show_stop
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._hwnd: int | None = None
        self._ownership = None

    def start(self) -> bool:
        """启动托盘线程。

        Returns:
            True 表示图标已显示；False 表示已有其他进程持有托盘或非 Windows。
        """
        if sys.platform != 'win32':
            return False
        if self._thread is not None:
            if self._thread.is_alive():
                return False
            # 上一次托盘线程已退出（消息循环异常结束），先清掉残留状态再重建，
            # 否则 running 恒为 False、start 又直接返回，会永久失去托盘。
            self._thread = None
            self._thread_id = None
            release_tray_ownership(self._ownership)
            self._ownership = None
        ownership = acquire_tray_ownership()
        if ownership is None:
            return False
        self._ownership = ownership
        self._thread = threading.Thread(target=self._run, name='tray-icon', daemon=True)
        self._thread.start()
        return True

    @property
    def running(self) -> bool:
        """托盘图标当前是否由本进程显示。"""
        return self._thread is not None and self._thread.is_alive()

    def stop(self) -> None:
        """移除图标并结束托盘线程。"""
        if self._thread_id is not None:
            try:
                win32gui.PostThreadMessage(self._thread_id, win32con.WM_QUIT, 0, 0)
            except Exception:
                pass
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3)
        self._thread = None
        self._thread_id = None
        release_tray_ownership(self._ownership)
        self._ownership = None

    def _run(self) -> None:
        pythoncom.CoInitialize()
        created = False
        try:
            instance = win32api.GetModuleHandle(None)
            wnd_class = win32gui.WNDCLASS()
            wnd_class.hInstance = instance
            wnd_class.lpszClassName = self._CLASS_NAME
            wnd_class.lpfnWndProc = {
                self._WM_TRAY: self._on_tray_message,
                win32con.WM_DESTROY: self._on_destroy,
            }
            try:
                win32gui.RegisterClass(wnd_class)
            except win32gui.error:
                pass  # 同进程内重复注册，直接用类名创建窗口

            self._hwnd = win32gui.CreateWindow(
                self._CLASS_NAME, self._CLASS_NAME, 0,
                0, 0, 0, 0, 0, 0, instance, None,
            )
            created = True
            icon = self._load_icon()
            win32gui.Shell_NotifyIcon(win32gui.NIM_ADD, (
                self._hwnd, 0,
                win32gui.NIF_ICON | win32gui.NIF_MESSAGE | win32gui.NIF_TIP,
                self._WM_TRAY, icon, self.tooltip,
            ))
            self._thread_id = win32api.GetCurrentThreadId()
            win32gui.PumpMessages()
        except Exception as e:
            print(f'托盘图标启动失败：{e}', file=sys.stderr)
        finally:
            if created:
                try:
                    win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (
                        self._hwnd, 0, 0, 0, 0, '',
                    ))
                    win32gui.DestroyWindow(self._hwnd)
                except Exception:
                    pass
            pythoncom.CoUninitialize()

    def _load_icon(self) -> int:
        try:
            icon = win32gui.LoadImage(
                0, self.icon_path, win32con.IMAGE_ICON, 0, 0,
                win32con.LR_LOADFROMFILE,
            )
            if icon:
                return icon
        except Exception:
            pass
        return win32gui.LoadIcon(0, win32con.IDI_APPLICATION)

    def _on_destroy(self, hwnd, msg, wparam, lparam) -> int:
        win32gui.PostQuitMessage(0)
        return 0

    def _on_tray_message(self, hwnd, msg, wparam, lparam) -> int:
        if lparam == win32con.WM_LBUTTONDBLCLK:
            self._invoke(self.on_open)
            return 0
        if lparam != win32con.WM_RBUTTONUP:
            return 0

        menu = win32gui.CreatePopupMenu()
        try:
            win32gui.AppendMenu(menu, win32con.MF_STRING, self._MENU_OPEN, '打开界面')
            if self.show_stop:
                win32gui.AppendMenu(menu, win32con.MF_STRING, self._MENU_STOP, '停止常驻调度')
                win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, '')
            win32gui.AppendMenu(menu, win32con.MF_STRING, self._MENU_EXIT, '退出')
            win32gui.SetForegroundWindow(hwnd)
            x, y = win32api.GetCursorPos()
            command = win32gui.TrackPopupMenu(
                menu, win32con.TPM_RETURNCMD, x, y, 0, hwnd, None,
            )
        finally:
            win32gui.DestroyMenu(menu)

        if command == self._MENU_OPEN:
            self._invoke(self.on_open)
        elif command == self._MENU_STOP:
            self._invoke(self.on_stop_daemon)
        elif command == self._MENU_EXIT:
            self._invoke(self.on_exit)
        return 0

    @staticmethod
    def _invoke(callback: Callable[[], None]) -> None:
        try:
            callback()
        except Exception as e:
            print(f'托盘菜单执行失败：{e}', file=sys.stderr)


def tray_icon_path() -> Path:
    """内置图标路径，兼容源码与 PyInstaller one-dir 布局。"""
    meipass = getattr(sys, '_MEIPASS', '')
    base = Path(meipass).resolve() if meipass else Path(__file__).resolve().parents[2]
    candidate = base / 'script_chainer' / 'webui' / 'web' / 'app_icon.ico'
    if candidate.exists():
        return candidate
    return Path(__file__).resolve().parents[3] / 'assets' / 'ui' / 'editor_icon.ico'
