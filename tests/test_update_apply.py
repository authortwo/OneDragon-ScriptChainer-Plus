"""自动更新替换器与退出流程测试。

覆盖两个真实踩过的坑：
- 界面进程不退出时 exe/.runtime 被占用，替换只能回滚，用户看到「更新完没反应」；
- 搬目录非原子，失败后会留下空 .runtime.bak 和没有主程序的安装目录。

替换逻辑现在是程序自带的 ``--apply-update`` 入口（update_installer），不再依赖
外部 PowerShell 脚本——脚本方式在真实安装环境里根本没被执行。
"""

import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from script_chainer.services import update_installer
from script_chainer.webui import server

EXE_NAME = 'OneDragon ScriptChainer Plus.exe'


class InstallerJobTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.work = Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        (self.work / EXE_NAME).write_text('old-exe', encoding='utf-8')
        (self.work / '.runtime').mkdir()
        (self.work / '.runtime' / 'a.pyd').write_text('old', encoding='utf-8')

        self.update_dir = self.work / '.temp' / 'github_update'
        self.stage = self.update_dir / 'stage'
        self.stage.mkdir(parents=True)
        (self.stage / EXE_NAME).write_text('new-exe', encoding='utf-8')
        (self.stage / '.runtime').mkdir()
        (self.stage / '.runtime' / 'a.pyd').write_text('new', encoding='utf-8')

        # 替换流程里有等待与节流 sleep，测试里不需要真等
        patcher = mock.patch.object(update_installer.time, 'sleep', lambda *_: None)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.start_app = mock.patch.object(update_installer, '_start_app', return_value=True)
        self.start_mock = self.start_app.start()
        self.addCleanup(self.start_app.stop)

    def _write_job(self, items: list[Path]) -> Path:
        return update_installer.write_job(
            self.work, self.update_dir, items, str(self.work / EXE_NAME), parent_pid=0,
        )

    def _log(self) -> str:
        log_path = self.work / '.log' / 'apply_update.log'
        return log_path.read_text(encoding='utf-8') if log_path.exists() else ''

    def test_job_file_describes_items(self) -> None:
        job_path = self._write_job([self.stage / EXE_NAME, self.stage / '.runtime'])
        job = json.loads(job_path.read_text(encoding='utf-8'))

        self.assertEqual(job['work_dir'], str(self.work))
        self.assertEqual(job['update_dir'], str(self.update_dir))
        self.assertEqual(job['exe'], str(self.work / EXE_NAME))
        self.assertEqual(job['parent_pid'], 0)

        exe_item = job['items'][0]
        self.assertEqual(exe_item['source'], str(self.stage / EXE_NAME))
        self.assertEqual(exe_item['target'], str(self.work / EXE_NAME))
        self.assertEqual(exe_item['backup'], str(self.work / f'{EXE_NAME}.bak'))

    def test_replaces_files_and_cleans_up(self) -> None:
        job_path = self._write_job([self.stage / EXE_NAME, self.stage / '.runtime'])
        update_installer.run_job(job_path)

        self.assertEqual((self.work / EXE_NAME).read_text(encoding='utf-8'), 'new-exe')
        self.assertEqual((self.work / '.runtime' / 'a.pyd').read_text(encoding='utf-8'), 'new')
        # 成功后不留 .bak、不留更新目录，避免安装目录里只剩备份文件
        self.assertFalse((self.work / f'{EXE_NAME}.bak').exists())
        self.assertFalse((self.work / '.runtime.bak').exists())
        self.assertFalse(self.update_dir.exists())
        self.assertIn('已替换', self._log())

    def test_rolls_back_when_move_fails(self) -> None:
        job_path = self._write_job([self.stage / EXE_NAME, self.stage / '.runtime'])
        real_move = update_installer._move

        def flaky_move(source, target, timeout=update_installer.MOVE_TIMEOUT):
            # 备份（目标 -> .bak）放行；搬新文件时失败，回滚仍然要能走通
            if str(source).startswith(str(self.stage)):
                raise OSError('文件被占用')
            return real_move(source, target, timeout)

        with mock.patch.object(update_installer, '_move', flaky_move):
            update_installer.run_job(job_path)

        # 回滚后仍是旧内容，主程序不能丢
        self.assertEqual((self.work / EXE_NAME).read_text(encoding='utf-8'), 'old-exe')
        self.assertEqual((self.work / '.runtime' / 'a.pyd').read_text(encoding='utf-8'), 'old')
        log_text = self._log()
        self.assertIn('替换失败', log_text)
        self.assertIn('已回滚', log_text)

    def test_rolls_back_when_package_missing(self) -> None:
        job_path = self._write_job([self.stage / EXE_NAME, self.stage / '.runtime'])
        (self.stage / EXE_NAME).unlink()

        update_installer.run_job(job_path)

        self.assertEqual((self.work / EXE_NAME).read_text(encoding='utf-8'), 'old-exe')
        self.assertIn('更新包缺少文件', self._log())

    def test_always_restarts_program(self) -> None:
        job_path = self._write_job([self.stage / EXE_NAME])
        update_installer.run_job(job_path)
        self.start_mock.assert_called_once()

        # 替换失败（缺文件）时也要把程序拉起来，不能让用户对着空目录发呆
        self.start_mock.reset_mock()
        missing_stage = self.update_dir / 'stage2'
        missing_stage.mkdir(parents=True)
        job_path = self._write_job([missing_stage / EXE_NAME])
        update_installer.run_job(job_path)
        self.start_mock.assert_called_once()

    def test_move_never_nests_into_existing_backup(self) -> None:
        source = self.work / 'src_dir'
        source.mkdir()
        (source / 'f.txt').write_text('payload', encoding='utf-8')
        target = self.work / 'dst_dir'
        target.mkdir()

        # 目标已存在时必须直接报错，不能像 shutil.move 那样把源塞进目标里
        with self.assertRaises(RuntimeError):
            update_installer._move(source, target)
        self.assertFalse((target / 'src_dir').exists())
        self.assertTrue((source / 'f.txt').exists())

    def test_move_retries_rename_and_leaves_no_residue(self) -> None:
        source = self.work / 'src_dir'
        source.mkdir()
        (source / 'f.txt').write_text('payload', encoding='utf-8')
        target = self.work / 'dst_dir'

        real_rename = update_installer.os.rename
        calls = {'n': 0}

        def flaky_rename(src, dst):
            # 杀毒扫描期间 rename 会短暂失败，复制兜底要能走通
            calls['n'] += 1
            if calls['n'] == 1:
                raise PermissionError('被占用')
            return real_rename(src, dst)

        with mock.patch.object(update_installer.os, 'rename', flaky_rename):
            update_installer._move(source, target)

        self.assertEqual((target / 'f.txt').read_text(encoding='utf-8'), 'payload')
        self.assertFalse(source.exists())
        self.assertFalse((self.work / 'dst_dir.moving').exists())

    def test_bootstrap_copy_has_exe_and_runtime(self) -> None:
        boot = update_installer.prepare_bootstrap(self.work, str(self.work / EXE_NAME))
        try:
            self.assertTrue((boot / EXE_NAME).exists())
            self.assertEqual((boot / '.runtime' / 'a.pyd').read_text(encoding='utf-8'), 'old')
        finally:
            import shutil as _shutil

            _shutil.rmtree(boot, ignore_errors=True)

    def test_start_installer_runs_from_bootstrap_copy(self) -> None:
        with mock.patch.object(update_installer.subprocess, 'Popen') as popen, \
                mock.patch.object(update_installer, 'prepare_bootstrap') as prepare:
            prepare.return_value = Path(tempfile.gettempdir()) / 'odsc_update_bootstrap_x'
            job_path = update_installer.start_installer(
                self.work, self.update_dir, [self.stage / EXE_NAME], str(self.work / EXE_NAME),
            )

        self.assertTrue(job_path.exists())
        # 替换进程必须从临时副本启动，否则它会锁住安装目录的 .runtime
        launched = popen.call_args[0][0][0]
        self.assertIn('odsc_update_bootstrap_x', launched)
        self.assertTrue(launched.endswith(EXE_NAME))
        self.assertEqual(popen.call_args[1]['cwd'], str(self.work))

    @unittest.skipUnless(sys.platform == 'win32', 'Windows 进程创建标志')
    def test_start_job_uses_detached_flags(self) -> None:
        job_path = self._write_job([self.stage / EXE_NAME])
        with mock.patch.object(update_installer.subprocess, 'Popen') as popen:
            update_installer.start_job(job_path, str(self.work / EXE_NAME))

        args = popen.call_args[0][0]
        self.assertEqual(args[1:], ['--apply-update', str(job_path)])
        flags = popen.call_args[1]['creationflags']
        # DETACHED_PROCESS 下外部脚本不执行，内置入口用 NO_WINDOW + BREAKAWAY
        self.assertTrue(flags & update_installer.subprocess.CREATE_NO_WINDOW)
        self.assertTrue(flags & getattr(update_installer.subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000))
        self.assertEqual(popen.call_args[1]['cwd'], str(self.work))


class UpdateExitTest(unittest.TestCase):
    def test_apply_update_schedules_exit(self) -> None:
        calls: dict = {}

        class _Spec:
            before_download = None
            after_download = staticmethod(lambda ok: calls.setdefault('applied', ok))
            source_order = ['github']
            downloader_factory = staticmethod(lambda: mock.Mock(download=lambda **_: True))

        class _Service:
            def __init__(self, ctx) -> None:
                pass

            def build_download_spec(self, tag: str):
                return _Spec()

        exit_hook = mock.Mock()
        with mock.patch.object(server.os_utils, 'run_in_exe', return_value=True), \
                mock.patch.object(server, '_schedule_exit_after_update') as schedule, \
                mock.patch('script_chainer.context.script_chainer_context.ScriptChainerContext'), \
                mock.patch('script_chainer.services.github_update_service.GithubUpdateService', _Service):
            result = server._apply_update('v9.9.9', exit_hook)

        self.assertTrue(result['applied'])
        self.assertTrue(calls.get('applied'))
        schedule.assert_called_once_with(exit_hook)

    def test_schedule_exit_calls_hook(self) -> None:
        done = threading.Event()
        with mock.patch.object(server.os, '_exit') as fake_exit:
            server._schedule_exit_after_update(done.set, delay=0.01)
            self.assertTrue(done.wait(3))
        self.assertFalse(fake_exit.called)


class UpdateProgressTest(unittest.TestCase):
    def setUp(self) -> None:
        # 每个用例前重置进度状态，避免互相污染
        server._reset_update_progress('v0.0.0')
        self.addCleanup(lambda: server._set_update_progress(active=False, phase='idle'))

    def _progress_endpoint(self):
        app = server.create_app()
        return next(
            route.endpoint for route in app.routes
            if getattr(route, 'path', '') == '/api/update/progress'
        )

    def test_reset_sets_active_and_target(self) -> None:
        snapshot = server._update_progress_snapshot()
        self.assertTrue(snapshot['active'])
        self.assertEqual(snapshot['phase'], 'preparing')
        self.assertEqual(snapshot['target'], 'v0.0.0')
        self.assertEqual(snapshot['percent'], 0)

    def test_callback_maps_progress_fields(self) -> None:
        progress = SimpleNamespace(
            phase='downloading', progress=0.456, downloaded_bytes=45,
            total_bytes=100, bytes_per_second=1024, message='正在下载', source_id='github',
        )
        server._apply_progress_callback(progress)
        snapshot = server._update_progress_snapshot()
        self.assertEqual(snapshot['phase'], 'downloading')
        self.assertEqual(snapshot['percent'], 45.6)
        self.assertEqual(snapshot['downloaded_bytes'], 45)
        self.assertEqual(snapshot['total_bytes'], 100)
        self.assertEqual(snapshot['bytes_per_second'], 1024)
        self.assertEqual(snapshot['source_id'], 'github')

    def test_callback_preserves_source_id_when_absent(self) -> None:
        # HttpDownloadProgress 没有 source_id 字段，不能抛异常
        progress = SimpleNamespace(
            phase='downloading', progress=0.5, downloaded_bytes=1,
            total_bytes=2, bytes_per_second=10, message='x',
        )
        server._apply_progress_callback(progress)
        self.assertEqual(server._update_progress_snapshot()['source_id'], '')

    def test_snapshot_is_copy(self) -> None:
        snapshot = server._update_progress_snapshot()
        snapshot['percent'] = 999
        self.assertNotEqual(server._update_progress_snapshot()['percent'], 999)

    def test_endpoint_returns_snapshot(self) -> None:
        server._set_update_progress(phase='downloading', percent=42)
        payload = self._progress_endpoint()()
        self.assertEqual(payload['phase'], 'downloading')
        self.assertEqual(payload['percent'], 42)

    def test_apply_update_pushes_progress_to_terminal(self) -> None:
        # 下载器在下载过程中回调进度，_apply_update 应把它暴露到状态里
        seen = []

        def fake_download(**kwargs):
            callback = kwargs.get('status_callback')
            callback(SimpleNamespace(
                phase='downloading', progress=0.5, downloaded_bytes=50,
                total_bytes=100, bytes_per_second=2048, message='x', source_id='github',
            ))
            seen.append(server._update_progress_snapshot()['percent'])
            return True

        class _Spec:
            before_download = None
            after_download = staticmethod(lambda ok: None)
            source_order = ['github']
            downloader_factory = staticmethod(lambda: mock.Mock(download=fake_download))

        class _Service:
            def __init__(self, ctx) -> None:
                pass

            def build_download_spec(self, tag: str):
                return _Spec()

        with mock.patch.object(server.os_utils, 'run_in_exe', return_value=True), \
                mock.patch.object(server, '_schedule_exit_after_update'), \
                mock.patch('script_chainer.context.script_chainer_context.ScriptChainerContext'), \
                mock.patch('script_chainer.services.github_update_service.GithubUpdateService', _Service):
            server._apply_update('v9.9.9')

        self.assertEqual(seen, [50.0])
        final = server._update_progress_snapshot()
        self.assertEqual(final['phase'], 'done')
        self.assertEqual(final['percent'], 100)
        self.assertEqual(final['target'], 'v9.9.9')

    def test_apply_update_marks_failed_on_download_error(self) -> None:
        class _Spec:
            before_download = None
            after_download = None
            source_order = ['github']
            downloader_factory = staticmethod(
                lambda: mock.Mock(download=mock.Mock(side_effect=OSError('断网')))
            )

        class _Service:
            def __init__(self, ctx) -> None:
                pass

            def build_download_spec(self, tag: str):
                return _Spec()

        with mock.patch.object(server.os_utils, 'run_in_exe', return_value=True), \
                mock.patch('script_chainer.context.script_chainer_context.ScriptChainerContext'), \
                mock.patch('script_chainer.services.github_update_service.GithubUpdateService', _Service):
            with self.assertRaises(OSError):
                server._apply_update('v9.9.9')

        snapshot = server._update_progress_snapshot()
        self.assertFalse(snapshot['active'])
        self.assertEqual(snapshot['phase'], 'failed')


class DaemonFlagTest(unittest.TestCase):
    def test_flag_removed_and_daemon_relaunched(self) -> None:
        from script_chainer.webui import app as webui_app

        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / '.temp' / 'relaunch_daemon.flag'
            flag.parent.mkdir(parents=True)
            flag.write_text('1', encoding='utf-8')

            with mock.patch.object(webui_app, '_daemon_relaunch_flag', return_value=flag), \
                    mock.patch('script_chainer.services.autostart.launch_daemon_now', return_value=None) as launch:
                webui_app.restore_daemon_after_update()

            launch.assert_called_once()
            self.assertFalse(flag.exists())

    def test_no_flag_means_no_launch(self) -> None:
        from script_chainer.webui import app as webui_app

        with tempfile.TemporaryDirectory() as tmp:
            flag = Path(tmp) / '.temp' / 'relaunch_daemon.flag'
            with mock.patch.object(webui_app, '_daemon_relaunch_flag', return_value=flag), \
                    mock.patch('script_chainer.services.autostart.launch_daemon_now') as launch:
                webui_app.restore_daemon_after_update()
            launch.assert_not_called()


if __name__ == '__main__':
    unittest.main()
