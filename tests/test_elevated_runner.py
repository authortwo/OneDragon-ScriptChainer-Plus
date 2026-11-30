"""提权计划任务链路的单元测试。"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
import unittest.mock
from pathlib import Path


class PendingRequestTest(unittest.TestCase):
    """计划任务内执行请求、回写结果。"""

    def setUp(self):
        from script_chainer.services import elevated_runner

        self.mod = elevated_runner
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        patcher = unittest.mock.patch.object(
            elevated_runner, '_state_dir', return_value=self.tmp,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _write_request(self, payload: dict) -> None:
        self.mod.request_path().write_text(
            json.dumps(payload, ensure_ascii=False), encoding='utf-8',
        )

    def _read_result(self) -> dict:
        return json.loads(self.mod.result_path().read_text(encoding='utf-8'))

    def test_executes_command_and_writes_exit_code(self):
        self._write_request({
            'run_id': 'r1',
            'argv': [sys.executable, '-c', 'import sys; sys.exit(3)'],
        })

        self.assertEqual(self.mod.execute_pending_request(), 3)
        result = self._read_result()
        self.assertEqual(result['run_id'], 'r1')
        self.assertEqual(result['exit_code'], 3)

    def test_missing_command_reports_failure(self):
        self._write_request({'run_id': 'r2'})

        self.assertEqual(
            self.mod.execute_pending_request(), self.mod.EXIT_RUN_FAILED,
        )
        result = self._read_result()
        self.assertEqual(result['run_id'], 'r2')
        self.assertEqual(result['exit_code'], self.mod.EXIT_RUN_FAILED)
        self.assertIn('error', result)

    def test_probe_writes_admin_flag(self):
        self._write_request({'run_id': 'r3', 'probe': True})

        self.assertEqual(self.mod.execute_pending_request(), 0)
        result = self._read_result()
        self.assertEqual(result['run_id'], 'r3')
        self.assertIsInstance(result['admin'], bool)


class RunViaTaskTest(unittest.TestCase):
    """daemon 侧触发计划任务并等待结果。"""

    def setUp(self):
        from script_chainer.services import elevated_runner

        self.mod = elevated_runner
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        patcher = unittest.mock.patch.object(
            elevated_runner, '_state_dir', return_value=self.tmp,
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def test_returns_none_when_task_missing(self):
        with unittest.mock.patch.object(self.mod, 'task_registered', return_value=False):
            self.assertIsNone(self.mod.run_via_task(['runner.exe']))

    def test_returns_exit_code_from_result(self):
        def fake_start(log=None):
            request = json.loads(self.mod.request_path().read_text(encoding='utf-8'))
            self.mod.result_path().write_text(
                json.dumps({'run_id': request['run_id'], 'exit_code': 0}),
                encoding='utf-8',
            )
            return True

        with unittest.mock.patch.object(self.mod, 'task_registered', return_value=True), \
             unittest.mock.patch.object(self.mod, '_start_task', side_effect=fake_start):
            self.assertEqual(self.mod.run_via_task(['runner.exe'], cwd=None), 0)

    def test_result_from_previous_run_is_ignored(self):
        self.mod.result_path().write_text(
            json.dumps({'run_id': 'stale', 'exit_code': 0}), encoding='utf-8',
        )

        def fake_start(log=None):
            request = json.loads(self.mod.request_path().read_text(encoding='utf-8'))
            self.mod.result_path().write_text(
                json.dumps({'run_id': request['run_id'], 'exit_code': 5}),
                encoding='utf-8',
            )
            return True

        with unittest.mock.patch.object(self.mod, 'task_registered', return_value=True), \
             unittest.mock.patch.object(self.mod, '_start_task', side_effect=fake_start):
            self.assertEqual(self.mod.run_via_task(['runner.exe'], cwd=None), 5)

    def test_start_failure_returns_none(self):
        with unittest.mock.patch.object(self.mod, 'task_registered', return_value=True), \
             unittest.mock.patch.object(self.mod, '_start_task', return_value=False):
            self.assertIsNone(self.mod.run_via_task(['runner.exe']))


class TaskActionTest(unittest.TestCase):

    def test_action_runs_elevated_runner_flag(self):
        from script_chainer.services import elevated_runner

        program, arguments, _ = elevated_runner.build_task_action()
        self.assertTrue(program)
        self.assertIn(elevated_runner.ELEVATED_RUNNER_FLAG, arguments)

    def test_quote_arg_keeps_plain_values(self):
        from script_chainer.services import elevated_runner

        self.assertEqual(elevated_runner._quote_arg('--daemon'), '--daemon')
        self.assertEqual(
            elevated_runner._quote_arg('C:\\Program Files\\a.exe'),
            '"C:\\Program Files\\a.exe"',
        )


class ChainProcessElevationTest(unittest.TestCase):
    """run_chain_process 在开启开关时优先走计划任务。"""

    def _config(self, elevate: bool):
        config = unittest.mock.Mock()
        config.elevate_scripts = elevate
        return config

    def test_uses_task_when_enabled(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        with unittest.mock.patch.object(daemon, '_elevated_task_ok', True), \
             unittest.mock.patch.object(daemon, 'run_via_task', return_value=0) as run_via_task, \
             unittest.mock.patch.object(daemon.subprocess, 'run') as direct:
            code = daemon.run_chain_process('日常', run_config=self._config(True))

        self.assertEqual(code, 0)
        run_via_task.assert_called_once()
        self.assertEqual(run_via_task.call_args.kwargs.get('cwd') is not None, True)
        direct.assert_not_called()

    def test_falls_back_when_task_unavailable(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        completed = unittest.mock.Mock(returncode=0)
        with unittest.mock.patch.object(daemon, '_elevated_task_ok', None), \
             unittest.mock.patch.object(daemon, 'run_via_task', return_value=None), \
             unittest.mock.patch.object(
                 daemon.subprocess, 'run', return_value=completed,
             ) as direct:
            code = daemon.run_chain_process('日常', run_config=self._config(True))

        self.assertEqual(code, 0)
        direct.assert_called_once()

    def test_skips_task_when_probe_failed(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        completed = unittest.mock.Mock(returncode=0)
        with unittest.mock.patch.object(daemon, '_elevated_task_ok', False), \
             unittest.mock.patch.object(daemon, 'run_via_task') as run_via_task, \
             unittest.mock.patch.object(
                 daemon.subprocess, 'run', return_value=completed,
             ) as direct:
            code = daemon.run_chain_process('日常', run_config=self._config(True))

        self.assertEqual(code, 0)
        run_via_task.assert_not_called()
        direct.assert_called_once()

    def test_plain_run_when_disabled(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        completed = unittest.mock.Mock(returncode=1)
        with unittest.mock.patch.object(daemon, 'run_via_task') as run_via_task, \
             unittest.mock.patch.object(
                 daemon.subprocess, 'run', return_value=completed,
             ) as direct:
            code = daemon.run_chain_process('日常', run_config=self._config(False))

        self.assertEqual(code, 1)
        run_via_task.assert_not_called()
        direct.assert_called_once()


class ProbeTest(unittest.TestCase):

    def test_probe_marks_task_unusable_when_missing(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        config = unittest.mock.Mock()
        config.elevate_scripts = True
        with unittest.mock.patch.object(daemon, 'task_registered', return_value=False), \
             unittest.mock.patch.object(daemon, 'log_line') as log_line:
            daemon._probe_elevated_runner(config)

        self.assertIs(daemon._elevated_task_ok, False)
        levels = [call.kwargs.get('level', 'INFO') for call in log_line.call_args_list]
        self.assertIn('ERROR', levels)

    def test_probe_accepts_elevated_task(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        config = unittest.mock.Mock()
        config.elevate_scripts = True
        with unittest.mock.patch.object(daemon, 'task_registered', return_value=True), \
             unittest.mock.patch.object(daemon, 'probe_elevated', return_value=True), \
             unittest.mock.patch.object(daemon, 'log_line'):
            daemon._probe_elevated_runner(config)

        self.assertIs(daemon._elevated_task_ok, True)

    def test_probe_skipped_when_switch_off(self):
        from script_chainer.win_exe import scheduler_daemon as daemon

        config = unittest.mock.Mock()
        config.elevate_scripts = False
        with unittest.mock.patch.object(daemon, 'probe_elevated') as probe:
            daemon._probe_elevated_runner(config)

        probe.assert_not_called()


if __name__ == '__main__':
    unittest.main()
