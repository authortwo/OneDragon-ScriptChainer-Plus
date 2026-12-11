"""pywebview 桌面壳：本地起 FastAPI，再用系统 WebView2 打开。"""
from __future__ import annotations

import argparse
import socket
import sys
import threading
import time
import webbrowser
from pathlib import Path


def _find_free_port() -> int:
    """找一个本地空闲端口。"""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def _port_open(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.2)
        return sock.connect_ex(('127.0.0.1', port)) == 0


class _ServerThread(threading.Thread):
    """在后台线程运行 uvicorn。"""

    def __init__(self, app, port: int) -> None:
        super().__init__(daemon=True)
        import uvicorn

        self.server = uvicorn.Server(
            uvicorn.Config(app, host='127.0.0.1', port=port, log_level='warning')
        )

    def run(self) -> None:
        self.server.run()

    def stop(self) -> None:
        self.server.should_exit = True


def _daemon_relaunch_flag() -> Path:
    """自动更新时用来记录「更新前常驻调度是开着的」。"""
    from one_dragon.utils import os_utils

    return Path(os_utils.get_work_dir()) / '.temp' / 'relaunch_daemon.flag'


def restore_daemon_after_update() -> None:
    """更新重启后把原来在跑的常驻调度重新拉起来。

    更新前必须先停掉常驻调度，否则它占着同一个 exe 与 .runtime，替换只能回滚。
    """
    flag = _daemon_relaunch_flag()
    if not flag.exists():
        return
    try:
        flag.unlink()
    except OSError:
        pass
    try:
        from script_chainer.services.autostart import launch_daemon_now

        error = launch_daemon_now()
        if error:
            print(f'恢复常驻调度失败：{error}', file=sys.stderr)
    except Exception as e:
        print(f'恢复常驻调度失败：{e}', file=sys.stderr)


def clean_update_leftovers() -> None:
    """清掉自动更新留在临时目录的程序副本。

    替换进程从临时副本里运行，自己删不掉正在使用的文件，只能等新程序起来
    之后再清；延迟一会儿，避免和正在收尾的替换进程抢文件。
    """
    try:
        time.sleep(15)
    except Exception:
        return
    try:
        from script_chainer.services.update_installer import clean_stale_bootstrap

        clean_stale_bootstrap(max_age=0)
    except Exception as e:
        print(f'清理更新临时文件失败：{e}', file=sys.stderr)


def run_webui(browser: bool = False, debug: bool = False) -> int:
    """启动 Web GUI（单实例）。

    重复双击时只唤醒已有窗口，不再新起进程，避免出现多个托盘图标
    和关窗后无法再召回的僵尸界面进程。

    Args:
        browser: 不打开 pywebview 窗口，改用系统浏览器。
        debug: 打开 pywebview 调试。
    """
    from script_chainer.win_exe.tray_icon import (
        acquire_gui_instance,
        release_gui_instance,
        signal_gui_open,
    )

    instance = acquire_gui_instance()
    if instance is None:
        # 已有界面进程：重试一段时间等它把「显示窗口」事件建好，再唤醒它。
        for _ in range(30):
            if signal_gui_open():
                break
            time.sleep(0.1)
        return 0
    try:
        return _run_webui(browser=browser, debug=debug)
    finally:
        release_gui_instance(instance)


def _run_webui(browser: bool = False, debug: bool = False) -> int:
    """在已取得单实例锁的前提下启动界面。"""
    from script_chainer.webui.server import create_app
    from script_chainer.win_exe.titlebar import apply_titlebar_theme

    port = _find_free_port()
    server = _ServerThread(
        create_app(on_theme_change=apply_titlebar_theme, on_exit=lambda: exit_for_update()),
        port,
    )
    server.start()

    # 自动更新后第一次启动时，新文件可能还在被杀毒扫描，端口会开得慢一些，
    # 这里给到 30 秒，避免刚更新完就因为「服务没起来」直接退出。
    for _ in range(600):
        if _port_open(port):
            break
        time.sleep(0.05)
    else:
        print(f'错误：本地服务未能启动（端口 {port}）', file=sys.stderr)
        server.stop()
        return 1
    url = f'http://127.0.0.1:{port}/'

    threading.Thread(
        target=restore_daemon_after_update, name='restore-daemon', daemon=True,
    ).start()
    threading.Thread(
        target=clean_update_leftovers, name='clean-update-tmp', daemon=True,
    ).start()

    # 窗口关掉后界面进程继续驻留，托盘图标负责重新打开界面与退出后台服务。
    from script_chainer.services.daemon_control import stop_daemon, stop_runner
    from script_chainer.win_exe.tray_icon import (
        SystemTray,
        close_event_handle,
        create_gui_alive_event,
        create_gui_exit_event,
        create_gui_open_event,
        reset_gui_exit_event,
        reset_gui_open_event,
        signal_gui_exit,
        tray_icon_path,
        wait_gui_exit,
        wait_gui_open,
    )

    exit_event = threading.Event()
    window = None
    window_lock = threading.Lock()
    destroy_lock = threading.Lock()
    window_destroyed = threading.Event()

    def show_window() -> bool:
        """复用已有原生窗口显示界面；没有窗口时返回 False。"""
        with window_lock:
            target = window
        if target is None or exit_event.is_set():
            return False
        try:
            target.restore()
            target.show()
            return True
        except Exception as e:
            print(f'重新打开界面失败：{e}', file=sys.stderr)
            return False

    def open_interface() -> None:
        # 优先重新显示软件窗口；只有浏览器兜底模式才打开系统浏览器。
        if show_window():
            return
        webbrowser.open(url)

    def destroy_window() -> None:
        """真正关闭窗口，让 webview 消息循环退出；重复调用安全。"""
        with window_lock:
            target = window
        if target is None or window_destroyed.is_set():
            return
        with destroy_lock:
            if window_destroyed.is_set():
                return
            window_destroyed.set()
        try:
            target.destroy()
        except Exception as e:
            print(f'关闭界面窗口失败：{e}', file=sys.stderr)

    def stop_scheduler() -> None:
        _, message = stop_daemon()
        print(message)

    def exit_from_tray() -> None:
        stop_runner()
        _, message = stop_daemon()
        print(message)
        signal_gui_exit()  # 同步关闭由 daemon 托盘拉起的其他界面进程
        exit_event.set()
        destroy_window()

    def exit_for_update() -> None:
        """自动更新时退出界面进程，释放 exe 与 .runtime 的文件锁。

        替换脚本要等本进程退出后才能覆盖文件；常驻调度与脚本链也会占用
        同一个运行目录，因此一并停掉，避免更新回滚。常驻调度如果本来在跑，
        记一个标记，重启后自动拉起来。
        """
        try:
            from script_chainer.services.daemon_control import daemon_pid

            if daemon_pid() is not None:
                flag = _daemon_relaunch_flag()
                flag.parent.mkdir(parents=True, exist_ok=True)
                flag.write_text('1', encoding='utf-8')
        except Exception as e:
            print(f'记录常驻调度状态失败：{e}', file=sys.stderr)
        for stop in (stop_runner, stop_daemon):
            try:
                _, message = stop()
                print(message)
            except Exception as e:
                print(f'停止后台进程失败：{e}', file=sys.stderr)
        signal_gui_exit()
        exit_event.set()
        destroy_window()

    tray = SystemTray(
        tray_icon_path(),
        on_open=open_interface,
        on_stop_daemon=stop_scheduler,
        on_exit=exit_from_tray,
    )

    # 开机自启的 daemon 可能先持有托盘；让位后在其退出时自动接管，避免关窗后无托盘。
    def ensure_tray() -> None:
        while not exit_event.is_set():
            if tray.running or tray.start():
                return
            exit_event.wait(2)

    threading.Thread(target=ensure_tray, name='tray-takeover', daemon=True).start()

    # daemon 托盘点「退出」时，界面进程一并结束。
    gui_exit_event = create_gui_exit_event()
    reset_gui_exit_event(gui_exit_event)
    gui_open_event = create_gui_open_event()
    reset_gui_open_event(gui_open_event)
    gui_alive_event = create_gui_alive_event()  # 句柄保持到进程退出，供 daemon 判断

    def watch_gui_exit() -> None:
        while not exit_event.is_set():
            if wait_gui_exit(gui_exit_event, 1000):
                exit_event.set()
                destroy_window()
                return

    def watch_gui_open() -> None:
        while not exit_event.is_set():
            if wait_gui_open(gui_open_event, 500):
                reset_gui_open_event(gui_open_event)
                if not show_window():
                    webbrowser.open(url)

    threading.Thread(target=watch_gui_exit, name='gui-exit-watch', daemon=True).start()
    threading.Thread(target=watch_gui_open, name='gui-open-watch', daemon=True).start()

    try:
        if not browser:
            import webview

            window = webview.create_window(
                'OneDragon ScriptChainer Plus',
                url,
                width=1500,
                height=940,
                min_size=(1180, 760),
            )

            def close_to_tray() -> bool:
                # 点窗口 X 只隐藏到托盘；真正退出时由 destroy_window 放行关闭。
                if exit_event.is_set():
                    return True
                window.hide()
                return False

            try:
                window.events.closing += close_to_tray
            except Exception as e:
                print(f'注册关闭到托盘失败：{e}', file=sys.stderr)
            icon_path = Path(__file__).parent / 'web' / 'app_icon.ico'
            if exit_event.is_set():
                destroy_window()
            else:
                webview.start(
                    debug=debug, icon=str(icon_path) if icon_path.exists() else None,
                )
        else:
            webbrowser.open(url)
            exit_event.wait()
    except KeyboardInterrupt:
        pass
    except Exception as e:
        print(f'窗口启动失败，改用系统浏览器：{e}', file=sys.stderr)
        webbrowser.open(url)
        try:
            exit_event.wait()
        except KeyboardInterrupt:
            pass
    finally:
        destroy_window()
        server.stop()
        tray.stop()
        close_event_handle(gui_exit_event)
        close_event_handle(gui_open_event)
        close_event_handle(gui_alive_event)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description='千机链 Web GUI')
    parser.add_argument('--browser', action='store_true', help='用系统浏览器打开，不使用 pywebview')
    parser.add_argument('--debug', action='store_true', help='打开 webview 调试')
    args = parser.parse_args()
    sys.exit(run_webui(browser=args.browser, debug=args.debug))


if __name__ == '__main__':
    main()
