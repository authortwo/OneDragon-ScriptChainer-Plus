"""界面停止脚本链：停止请求文件与跨权限停止链路。"""

import json
import os
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from script_chainer.services import daemon_control
from script_chainer.win_exe import script_runner


class StopProcessTreeTest(unittest.TestCase):

    def test_terminates_children_and_process(self):
        child = unittest.mock.Mock()
        process = unittest.mock.Mock()
        process.children.return_value = [child]
        process.is_running.return_value = False
        with unittest.mock.patch.object(daemon_control.psutil, 'Process', return_value=process), \
                unittest.mock.patch.object(
                    daemon_control.psutil, 'wait_procs', return_value=([child, process], []),
                ):
            stopped, message = daemon_control.stop_process_tree(4321)
        self.assertTrue(stopped)
        self.assertIn('4321', message)
        child.terminate.assert_called_once_with()
        process.terminate.assert_called_once_with()

    def test_missing_process_is_treated_as_stopped(self):
        with unittest.mock.patch.object(
            daemon_control.psutil, 'Process', side_effect=daemon_control.psutil.NoSuchProcess(4321),
        ):
            stopped, _ = daemon_control.stop_process_tree(4321)
        self.assertTrue(stopped)


class RunnerStopRequestTest(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.stop_path = Path(self.tmp.name) / script_runner.STOP_REQUEST_FILE
        patcher = unittest.mock.patch.object(
            script_runner, '_state_file',
            side_effect=lambda name: Path(self.tmp.name) / name,
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_stop_request_exits_runner_and_cleans_up(self):
        self.stop_path.write_text(json.dumps({'pid': os.getpid()}), encoding='utf-8')
        controller = script_runner._RunnerExitController()
        cleanup = unittest.mock.Mock()
        controller._stop_cleanup = cleanup
        with unittest.mock.patch.object(script_runner, 'print_message'):
            with self.assertRaises(SystemExit) as ctx:
                controller.wait(1)
        self.assertEqual(ctx.exception.code, 1)
        cleanup.assert_called_once_with()
        self.assertFalse(self.stop_path.exists())
        self.assertTrue(controller.is_shutdown_requested())

    def test_stop_request_for_other_pid_is_ignored(self):
        self.stop_path.write_text(json.dumps({'pid': os.getpid() + 12345}), encoding='utf-8')
        controller = script_runner._RunnerExitController()
        controller._stop_cleanup = lambda: None
        self.assertFalse(controller.wait(0))
        self.assertTrue(self.stop_path.exists())
        self.assertFalse(controller.is_shutdown_requested())

    def test_stale_stop_request_is_discarded_on_start(self):
        self.stop_path.write_text(json.dumps({'pid': os.getpid() + 12345}), encoding='utf-8')
        script_runner._discard_stale_stop_request()
        self.assertFalse(self.stop_path.exists())

    def test_own_stop_request_survives_start_cleanup(self):
        self.stop_path.write_text(json.dumps({'pid': os.getpid()}), encoding='utf-8')
        script_runner._discard_stale_stop_request()
        self.assertTrue(self.stop_path.exists())


class RequestRunnerStopTest(unittest.TestCase):

    def test_writes_request_and_waits_for_exit(self):
        process = unittest.mock.Mock()
        process.wait.return_value = None
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / daemon_control.STOP_REQUEST_NAME
            with unittest.mock.patch.object(daemon_control, 'stop_request_path', return_value=path), \
                    unittest.mock.patch.object(daemon_control.psutil, 'Process', return_value=process), \
                    unittest.mock.patch.object(daemon_control, 'stop_process_tree') as stop_tree:
                stopped, message = daemon_control.request_runner_stop(4321, timeout=1.0)
            self.assertTrue(stopped)
            self.assertIn('4321', message)
            stop_tree.assert_not_called()
            data = json.loads(path.read_text(encoding='utf-8'))
            self.assertEqual(data['pid'], 4321)
        process.wait.assert_called_once()


if __name__ == '__main__':
    unittest.main()
