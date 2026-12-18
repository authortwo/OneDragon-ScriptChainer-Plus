"""关机策略：只要配置了关机延迟就关机，成败一视同仁。

用户明确要求失败也关机；退出码只用于日志说明，不再作为闸门。
"""

import inspect
import unittest
import unittest.mock

from script_chainer.win_exe import scheduler_daemon, script_runner
from script_chainer.win_exe.scheduler_daemon import (
    EXIT_ALREADY_RUNNING,
    EXIT_CONFIG_ERROR,
    EXIT_DEADLINE,
    EXIT_LOCKED,
    EXIT_OK,
    EXIT_RUN_FAILED,
    _shutdown_if_configured,
)


class _FakeRunConfig:
    """只需要关机配置，其余属性用不到。"""

    def __init__(self, seconds: int):
        self.shutdown_after_run = seconds


class ShutdownByDelayTest(unittest.TestCase):

    def _run(self, seconds: int, exit_code: int):
        with unittest.mock.patch(
            'one_dragon.utils.cmd_utils.shutdown_sys',
        ) as shutdown, unittest.mock.patch.object(
            scheduler_daemon, 'log_line',
        ) as log:
            arranged = _shutdown_if_configured(_FakeRunConfig(seconds), exit_code)
        return arranged, shutdown, log

    def test_disabled_never_shuts_down(self):
        arranged, shutdown, _ = self._run(0, EXIT_OK)
        self.assertFalse(arranged)
        shutdown.assert_not_called()

    def test_negative_delay_never_shuts_down(self):
        arranged, shutdown, _ = self._run(-1, EXIT_OK)
        self.assertFalse(arranged)
        shutdown.assert_not_called()

    def test_success_shuts_down(self):
        arranged, shutdown, log = self._run(60, EXIT_OK)
        self.assertTrue(arranged)
        shutdown.assert_called_once_with(60)
        self.assertIn('全部成功', log.call_args.args[0])

    def test_script_failure_also_shuts_down(self):
        arranged, shutdown, log = self._run(60, EXIT_RUN_FAILED)
        self.assertTrue(arranged)
        shutdown.assert_called_once_with(60)
        self.assertIn('有失败项', log.call_args.args[0])

    def test_deadline_also_shuts_down(self):
        arranged, shutdown, _ = self._run(60, EXIT_DEADLINE)
        self.assertTrue(arranged)
        shutdown.assert_called_once_with(60)

    def test_locked_also_shuts_down(self):
        arranged, shutdown, _ = self._run(60, EXIT_LOCKED)
        self.assertTrue(arranged)
        shutdown.assert_called_once_with(60)

    def test_config_error_also_shuts_down(self):
        arranged, shutdown, _ = self._run(60, EXIT_CONFIG_ERROR)
        self.assertTrue(arranged)
        shutdown.assert_called_once_with(60)

    def test_already_running_also_shuts_down(self):
        arranged, shutdown, _ = self._run(60, EXIT_ALREADY_RUNNING)
        self.assertTrue(arranged)
        shutdown.assert_called_once_with(60)

    def test_direct_runner_gate_only_checks_delay(self):
        """直接运行入口同样只看延迟，失败分支不再拦截。"""
        source = inspect.getsource(script_runner)
        marker = 'if shutdown_delay > 0:'
        self.assertIn(marker, source)
        block = source[source.index(marker):]
        block = block[:block.index("print_message('5秒后关闭本窗口'")]
        self.assertIn('cmd_utils.shutdown_sys(shutdown_delay)', block)
        self.assertNotIn('exit_code == EXIT_OK', block)
        self.assertNotIn('保持开机', block)


if __name__ == '__main__':
    unittest.main()
