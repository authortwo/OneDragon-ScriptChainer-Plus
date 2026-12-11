"""调度层的运行策略热加载与「失败的当日不再反复拉起」。"""

import datetime
import os
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path

from script_chainer.services import daemon_control
from script_chainer.services.run_state import (
    STATUS_FAILED,
    STATUS_INTERRUPTED,
    DailyRunState,
    status_from_exit_code,
)
from script_chainer.utils.runner_utils import build_gui_argv
from script_chainer.win_exe.scheduler_daemon import _config_signature, _policy_summary, _sleep


class _FakeConfig:
    def __init__(self, path: Path):
        self.file_path = path


class DailyStateTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state = DailyRunState(Path(self.tmp.name) / 'daily_run.yml')
        self.today = datetime.date.today()

    def test_failed_run_is_terminal_for_once_per_day(self):
        self.assertEqual(status_from_exit_code(1), STATUS_FAILED)
        self.state.mark_finished(self.today, ['日常'], 1)
        self.assertEqual(self.state.status(self.today), STATUS_FAILED)
        should_start, reason = self.state.should_start(self.today, True)
        self.assertFalse(should_start)
        self.assertIn('失败', reason)
        # 关闭「每日一次」时仍允许再次执行
        self.assertTrue(self.state.should_start(self.today, False)[0])

    def test_real_interruption_can_still_be_retried(self):
        self.state.mark_finished(self.today, ['日常'], 99)
        self.assertEqual(self.state.status(self.today), STATUS_INTERRUPTED)
        self.assertTrue(self.state.should_start(self.today, True)[0])


class DaemonControlTest(unittest.TestCase):

    def test_stop_daemon_when_not_running(self):
        with unittest.mock.patch.object(daemon_control, 'daemon_pid', return_value=None):
            stopped, message = daemon_control.stop_daemon()
        self.assertFalse(stopped)
        self.assertIn('未运行', message)

    def test_stop_pid_terminates(self):
        process = unittest.mock.Mock()
        process.wait.return_value = 0
        with unittest.mock.patch.object(daemon_control.psutil, 'Process', return_value=process):
            stopped, message = daemon_control.stop_pid(1234)
        self.assertTrue(stopped)
        process.terminate.assert_called_once_with()
        self.assertIn('1234', message)


class PolicyHotReloadTest(unittest.TestCase):

    def test_signature_changes_with_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'run.yml'
            path.write_text('once_per_day: true\n', encoding='utf-8')
            config = _FakeConfig(path)
            first = _config_signature(config)
            path.write_text('once_per_day: true\nscheduler_poll_seconds: 60\n', encoding='utf-8')
            self.assertNotEqual(first, _config_signature(config))

    def test_summary_without_window(self):
        class Config:
            deadline_minutes = 0
            scheduler_poll_seconds = 30
            once_per_day = True
            on_locked = 'abort'

        self.assertIn('不限时间', _policy_summary(Config(), None))


class TrayDaemonTest(unittest.TestCase):

    def test_sleep_can_be_interrupted_by_tray_exit(self):
        event = threading.Event()
        event.set()
        started = time.monotonic()
        _sleep(60, event)
        self.assertLess(time.monotonic() - started, 1.0)

    def test_sleep_still_honors_timeout_without_event(self):
        started = time.monotonic()
        _sleep(0.05)
        self.assertGreaterEqual(time.monotonic() - started, 0.04)

    def test_open_interface_command_is_gui_mode(self):
        argv, _ = build_gui_argv()
        self.assertTrue(argv)
        self.assertNotIn('--daemon', argv)
        self.assertNotIn('--onedragon', argv)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows only')
    def test_gui_exit_signal_roundtrip(self):
        from script_chainer.win_exe.tray_icon import (
            create_gui_exit_event, reset_gui_exit_event, signal_gui_exit, wait_gui_exit,
        )

        handle = create_gui_exit_event()
        self.assertIsNotNone(handle)
        try:
            reset_gui_exit_event(handle)
            self.assertFalse(wait_gui_exit(handle, 10))
            self.assertTrue(signal_gui_exit())
            self.assertTrue(wait_gui_exit(handle, 1000))
        finally:
            reset_gui_exit_event(handle)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows only')
    def test_gui_instance_is_exclusive(self):
        """界面单实例锁：已持有时其他线程（模拟其他进程）拿不到。"""
        from script_chainer.win_exe.tray_icon import (
            acquire_gui_instance, release_gui_instance,
        )

        first = acquire_gui_instance()
        self.assertIsNotNone(first)
        obtained = []

        def worker():
            obtained.append(acquire_gui_instance())

        try:
            thread = threading.Thread(target=worker)
            thread.start()
            thread.join(timeout=5)
            self.assertEqual(obtained, [None])
        finally:
            release_gui_instance(first)

        # 释放后应能重新取得，保证退出后重启不受影响。
        again = acquire_gui_instance()
        self.assertIsNotNone(again)
        release_gui_instance(again)

    def test_tray_can_restart_after_thread_exits(self):
        """托盘线程异常退出后，start 应能重建而不是永久返回 False。"""
        from script_chainer.win_exe import tray_icon

        tray = tray_icon.SystemTray('unused.ico', lambda: None, lambda: (True, ''), lambda: None)
        fake_thread = unittest.mock.Mock()
        fake_thread.is_alive.return_value = False
        tray._thread = fake_thread
        tray._ownership = object()

        with unittest.mock.patch.object(tray_icon, 'sys') as fake_sys, \
             unittest.mock.patch.object(tray_icon, 'acquire_tray_ownership', return_value=object()) as acquire, \
             unittest.mock.patch.object(tray_icon, 'release_tray_ownership') as release, \
             unittest.mock.patch.object(tray_icon.threading, 'Thread') as thread_cls:
            fake_sys.platform = 'win32'
            thread_cls.return_value = unittest.mock.Mock()
            self.assertTrue(tray.start())

        release.assert_called_once()
        acquire.assert_called_once()
        self.assertIsNotNone(tray._ownership)

    @unittest.skipUnless(sys.platform == 'win32', 'Windows only')
    def test_gui_open_and_alive_signal_roundtrip(self):
        from script_chainer.win_exe.tray_icon import (
            close_event_handle, create_gui_alive_event, create_gui_open_event,
            gui_alive, reset_gui_open_event, signal_gui_open, wait_gui_open,
        )

        open_handle = create_gui_open_event()
        alive_handle = create_gui_alive_event()
        self.assertIsNotNone(open_handle)
        self.assertIsNotNone(alive_handle)
        try:
            reset_gui_open_event(open_handle)
            self.assertFalse(wait_gui_open(open_handle, 10))
            self.assertTrue(gui_alive())
            self.assertTrue(signal_gui_open())
            self.assertTrue(wait_gui_open(open_handle, 1000))
        finally:
            reset_gui_open_event(open_handle)
            close_event_handle(open_handle)
            close_event_handle(alive_handle)


class DaemonElevationTest(unittest.TestCase):
    """无人值守：默认全程不提权，仅显式开启 elevate_scripts 才提权。"""

    @staticmethod
    def _launcher_args(**overrides):
        args = unittest.mock.Mock()
        args.version = False
        args.autostart = None
        args.register_runner_task = None
        args.elevated_runner = False
        args.replay = None
        args.onedragon = False
        args.shutdown = 0
        args.daemon = False
        args.plan = False
        args.run_now = False
        args.wait = False
        args.fail_fast = False
        args.no_elevate = False
        args.chain = '日常'
        args.debug_index = None
        args.deadline_at = None
        args.report_json = None
        args.report_text = None
        args.apply_update = None
        for key, value in overrides.items():
            setattr(args, key, value)
        return args

    @staticmethod
    def _launcher():
        from script_chainer.win_exe.launcher import ScriptChainerLauncher
        return ScriptChainerLauncher.__new__(ScriptChainerLauncher)

    def test_daemon_mode_does_not_elevate(self):
        from script_chainer.win_exe import launcher as launcher_mod

        instance = self._launcher()
        with unittest.mock.patch.object(launcher_mod.pyuac, 'isUserAdmin', return_value=False), \
             unittest.mock.patch.object(instance, 'elevate') as elevate, \
             unittest.mock.patch.object(instance, '_detach_console') as detach_console, \
             unittest.mock.patch(
                 'script_chainer.win_exe.scheduler_daemon.run_daemon', return_value=0,
             ) as run_daemon:
            with self.assertRaises(SystemExit):
                instance.main(self._launcher_args(daemon=True))
        elevate.assert_not_called()
        detach_console.assert_called_once_with()
        run_daemon.assert_called_once_with(wait=False, fail_fast=False)

    def _run_onedragon(self, elevate_scripts: bool):
        from script_chainer.win_exe import launcher as launcher_mod

        fake_config = unittest.mock.Mock()
        fake_config.elevate_scripts = elevate_scripts
        instance = self._launcher()
        with unittest.mock.patch.object(launcher_mod.pyuac, 'isUserAdmin', return_value=False), \
             unittest.mock.patch(
                 'script_chainer.config.run_config.RunConfig', return_value=fake_config,
             ), \
             unittest.mock.patch.object(instance, 'elevate', side_effect=SystemExit(0)) as elevate, \
             unittest.mock.patch.object(
                 instance, 'run_onedragon_mode', side_effect=SystemExit(7),
             ) as run_mode:
            with self.assertRaises(SystemExit):
                instance.main(self._launcher_args(onedragon=True))
        return elevate, run_mode

    def test_onedragon_does_not_elevate_by_default(self):
        elevate, run_mode = self._run_onedragon(elevate_scripts=False)
        elevate.assert_not_called()
        run_mode.assert_called_once()

    def test_onedragon_elevates_when_configured(self):
        elevate, run_mode = self._run_onedragon(elevate_scripts=True)
        elevate.assert_called_once_with(wait=True)
        run_mode.assert_not_called()


class DaemonLogTest(unittest.TestCase):

    def test_log_line_persists_to_state_dir(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        with tempfile.TemporaryDirectory() as tmp:
            with unittest.mock.patch.object(daemon, '_state_dir', return_value=Path(tmp)):
                daemon.log_line('落盘测试', 'PASS')
            text = (Path(tmp) / daemon.DAEMON_LOG_NAME).read_text(encoding='utf-8')
            self.assertIn('落盘测试', text)
            self.assertIn('PASS', text)

    def test_log_line_rotates_oversized_file(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / daemon.DAEMON_LOG_NAME
            path.write_text('x' * (daemon._DAEMON_LOG_MAX_BYTES + 16), encoding='utf-8')
            with unittest.mock.patch.object(daemon, '_state_dir', return_value=Path(tmp)):
                daemon.log_line('轮转之后')
            rotated = path.with_name(path.name + '.1')
            self.assertTrue(rotated.exists())
            self.assertIn('轮转之后', path.read_text(encoding='utf-8'))

    def test_elevate_scripts_defaults_off(self):
        from script_chainer.config.run_config import RunConfig

        config = RunConfig(is_mock=True)
        self.assertFalse(config.elevate_scripts)

    def test_stale_lock_is_detected(self):
        from script_chainer.services.single_instance import SingleInstanceLock

        with tempfile.TemporaryDirectory() as tmp:
            lock = SingleInstanceLock('probe')
            lock.path = Path(tmp) / 'probe.lock'
            self.assertFalse(lock.is_stale())
            lock.path.write_text(f'pid: {os.getpid()}\n', encoding='utf-8')
            self.assertFalse(lock.is_stale())
            lock.path.write_text('pid: 99999999\n', encoding='utf-8')
            self.assertTrue(lock.is_stale())


if __name__ == '__main__':
    unittest.main()
