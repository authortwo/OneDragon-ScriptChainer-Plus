"""自动更新替换脚本与退出流程测试。

覆盖两个真实踩过的坑：
- 界面进程不退出时 exe/.runtime 被占用，替换脚本只能回滚，用户看到「更新完没反应」；
- 替换脚本用 Move-Item 搬目录，失败后会留下空 .runtime.bak 和没有主程序的安装目录。
"""

import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from script_chainer.services.github_update_service import GithubUpdateService
from script_chainer.webui import server

EXE_NAME = 'OneDragon ScriptChainer Plus.exe'


class ApplyScriptTest(unittest.TestCase):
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

        self.service = GithubUpdateService.__new__(GithubUpdateService)

    def _script(self) -> str:
        items = [self.stage / EXE_NAME, self.stage / '.runtime']
        path = self.service._write_apply_script(self.work, self.update_dir, items)
        return path.read_text(encoding='utf-8-sig')

    def test_script_waits_for_process_and_uses_atomic_move(self) -> None:
        text = self._script()
        self.assertIn('Get-Process -Id $ProcessIdToWait', text)
        self.assertIn('[System.IO.Directory]::Move', text)
        self.assertIn('[System.IO.File]::Move', text)
        # 旧实现用 Move-Item 搬目录，会先建目标目录再逐个搬文件，失败留空目录
        self.assertNotIn('Move-Item -LiteralPath $Target -Destination $Backup', text)

    def test_script_always_restarts_program(self) -> None:
        text = self._script()
        self.assertIn('Start-Process -FilePath $CurrentExe', text)
        # 失败分支也要拉起程序，不能只在成功分支里重启
        self.assertLess(text.index('已回滚'), text.index('Start-Process -FilePath $CurrentExe'))

    def test_script_rolls_back_on_failure(self) -> None:
        text = self._script()
        self.assertIn('替换失败', text)
        self.assertIn('回滚失败', text)

    def test_script_written_with_bom_and_crlf(self) -> None:
        items = [self.stage / EXE_NAME]
        path = self.service._write_apply_script(self.work, self.update_dir, items)
        raw = path.read_bytes()
        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))
        self.assertIn(b'\r\n', raw)
        # 写文件时不能把 \r\n 再翻译成 \r\n\r\n，否则每个空行都会翻倍
        self.assertNotIn(b'\r\n\r\n\r\n', raw)

    def test_script_logs_to_file(self) -> None:
        text = self._script()
        self.assertIn('apply_update.log', text)
        self.assertIn('Add-Content -LiteralPath $LogFile', text)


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
