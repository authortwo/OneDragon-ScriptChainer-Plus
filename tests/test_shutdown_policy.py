"""关机策略：只有整条计划全部成功才关机。

失败还关机等于把排错现场一起关掉，所以除 ``EXIT_OK`` 外一律保持开机。
"""

import unittest
import unittest.mock

from script_chainer.win_exe import scheduler_daemon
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


class ShutdownOnlyOnSuccessTest(unittest.TestCase):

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

    def test_all_success_shuts_down(self):
        arranged, shutdown, _ = self._run(60, EXIT_OK)
        self.assertTrue(arranged)
        shutdown.assert_called_once_with(60)

    def test_script_failure_keeps_machine_on(self):
        arranged, shutdown, log = self._run(60, EXIT_RUN_FAILED)
        self.assertFalse(arranged)
        shutdown.assert_not_called()
        self.assertIn('不关机', log.call_args.args[0])

    def test_deadline_keeps_machine_on(self):
        arranged, shutdown, _ = self._run(60, EXIT_DEADLINE)
        self.assertFalse(arranged)
        shutdown.assert_not_called()

    def test_locked_keeps_machine_on(self):
        arranged, shutdown, _ = self._run(60, EXIT_LOCKED)
        self.assertFalse(arranged)
        shutdown.assert_not_called()

    def test_config_error_keeps_machine_on(self):
        arranged, shutdown, _ = self._run(60, EXIT_CONFIG_ERROR)
        self.assertFalse(arranged)
        shutdown.assert_not_called()

    def test_already_running_keeps_machine_on(self):
        arranged, shutdown, _ = self._run(60, EXIT_ALREADY_RUNNING)
        self.assertFalse(arranged)
        shutdown.assert_not_called()


if __name__ == '__main__':
    unittest.main()
