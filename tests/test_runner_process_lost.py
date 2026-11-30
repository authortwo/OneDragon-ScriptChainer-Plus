"""进程跟丢：回绑实际进程，接不上则判失败而不是记成功。"""

import contextlib
import io
import unittest
import unittest.mock

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import run_verdict
from script_chainer.services.process_manager import ProcessInfo, ProcessManager
from script_chainer.win_exe import script_runner
from script_chainer.win_exe.script_runner import _RunMonitorState, _build_rebind_infos


class BuildRebindInfosTest(unittest.TestCase):

    def test_uses_configured_process_name(self):
        config = ScriptConfig(
            script_path=r'D:\Games\ZenlessZoneZero-OneDragon\OneDragon-Launcher.exe',
            script_process_name=['python.exe', 'pythonw.exe'],
        )
        names = [info.name for info in _build_rebind_infos(config)]
        self.assertEqual(names, ['python.exe', 'pythonw.exe'])

    def test_falls_back_to_launch_file_name(self):
        config = ScriptConfig(script_path=r'D:\Games\BetterGI\BetterGI.exe')
        infos = _build_rebind_infos(config)
        self.assertEqual([info.name for info in infos], ['BetterGI.exe'])

    def test_empty_path_yields_nothing(self):
        self.assertEqual(_build_rebind_infos(ScriptConfig()), [])


def _fake_proc(pid, name, exe):
    proc = unittest.mock.MagicMock()
    proc.pid = pid
    proc.name.return_value = name
    proc.info = {'pid': pid, 'name': name, 'exe': exe}
    proc.exe.return_value = exe
    return proc


class ProcessManagerRebindTest(unittest.TestCase):

    def _rebind(self, pm, targets, procs, root_dir=None):
        with unittest.mock.patch(
            'script_chainer.services.process_manager.psutil.process_iter',
            return_value=procs,
        ), unittest.mock.patch(
            'script_chainer.services.process_manager._protected_pids',
            return_value=set(),
        ):
            return pm.rebind(targets, root_dir=root_dir)

    def test_rebinds_new_process_under_root_dir(self):
        pm = ProcessManager()
        pm._target_pid_snapshot = {111}  # 启动前就存在的同名进程
        old = _fake_proc(111, 'python.exe', r'D:\G\OneDragon\.venv\python.exe')
        new = _fake_proc(222, 'python.exe', r'D:\G\OneDragon\.venv\python.exe')
        found = self._rebind(
            pm, [ProcessInfo(name='python.exe')], [old, new], root_dir=r'D:\G\OneDragon',
        )
        self.assertIs(found, new)
        self.assertIs(pm.target_process, new)

    def test_rejects_process_outside_root_dir(self):
        pm = ProcessManager()
        other = _fake_proc(333, 'python.exe', r'D:\Other\.venv\python.exe')
        found = self._rebind(
            pm, [ProcessInfo(name='python.exe')], [other], root_dir=r'D:\G\OneDragon',
        )
        self.assertIsNone(found)
        self.assertIsNone(pm.target_process)

    def test_skips_snapshot_and_exited_pid(self):
        pm = ProcessManager()
        pm._target_pid_snapshot = {111}
        procs = [
            _fake_proc(111, 'BetterGI.exe', r'D:\G\BetterGI\BetterGI.exe'),
            _fake_proc(444, 'BetterGI.exe', r'D:\G\BetterGI\BetterGI.exe'),
        ]
        found = self._rebind(
            pm, [ProcessInfo(name='BetterGI.exe')], procs, root_dir=r'D:\G\BetterGI',
        )
        self.assertEqual(found.pid, 444)


class _FakeProcessManager:
    """进程跟丢的最小替身：先报「已退出」，回绑后可继续运行。"""

    def __init__(self, rebind_proc=None):
        self._proc = rebind_proc
        self._running = False
        self.target_process = None
        self.rebind_calls = 0

    @property
    def main_name(self):
        return 'python.exe' if self.target_process is not None else 'BetterGI.exe'

    @property
    def main_pid(self):
        return 222 if self.target_process is not None else 111

    def is_running(self):
        return self.target_process is not None

    def rebind(self, targets, root_dir=None, exclude_pids=None):
        self.rebind_calls += 1
        if self._proc is None:
            return None
        self.target_process = self._proc
        return self._proc


class _DelayedRebindProcessManager(_FakeProcessManager):
    """前几次回绑落空，之后才接上——模拟实际进程稍后就绪。"""

    def __init__(self, rebind_proc, fail_times=1):
        super().__init__(rebind_proc)
        self.fail_times = fail_times

    def rebind(self, targets, root_dir=None, exclude_pids=None):
        self.rebind_calls += 1
        if self.rebind_calls <= self.fail_times:
            return None
        self.target_process = self._proc
        return self._proc


class MonitorProcessLostTest(unittest.TestCase):
    def _run(self, config, state, pm, game_exists=False):
        with unittest.mock.patch.object(
            script_runner, 'is_process_existed', return_value=game_exists,
        ), unittest.mock.patch.object(script_runner, 'print_message'), \
                unittest.mock.patch.object(script_runner, '_REBIND_GRACE_SECONDS', 0.0):
            return script_runner._monitor_script_done(config, state, pm)

    def test_fast_exit_without_rebind_is_failure(self):
        """3 秒就退出、又接不上实际进程：不能按 check_done 记成功。"""
        config = ScriptConfig(
            display_name='linr',
            script_path=r'D:\Games\BetterGI\BetterGI.exe',
            check_done='script_closed',
            game_process_name='YuanShen.exe',
        )
        state = _RunMonitorState(script_ever_existed=True)
        outcome = self._run(config, state, _FakeProcessManager(rebind_proc=None))

        self.assertEqual(outcome.verdict, run_verdict.FAIL)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_PROCESS_LOST)
        self.assertIn('进程跟丢', outcome.error_summary)

    def test_rebind_keeps_monitoring_instead_of_finishing(self):
        config = ScriptConfig(
            display_name='zzz',
            script_path=r'D:\Games\ZenlessZoneZero-OneDragon\OneDragon-Launcher.exe',
            check_done='script_closed',
            run_timeout_seconds=1,
        )
        state = _RunMonitorState(
            script_ever_existed=True,
            rebind_infos=[ProcessInfo(name='python.exe')],
        )
        pm = _FakeProcessManager(rebind_proc=_fake_proc(222, 'python.exe', 'x'))
        outcome = self._run(config, state, pm)

        # 回绑成功 → 继续等，最终按总超时收尾，而不是 process_lost
        self.assertEqual(pm.rebind_calls, 1)
        self.assertTrue(state.rebound)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_TIMEOUT)

    def test_done_pattern_wins_over_lost_process(self):
        """已经命中完成标志的，按完成处理，不因进程退出判跟丢。"""
        config = ScriptConfig(
            display_name='bbb',
            script_path=r'D:\Games\Maa_bbb\mab.exe',
            check_done='script_closed',
            done_patterns=['所有任务都已完成'],
        )
        state = _RunMonitorState(
            script_ever_existed=True,
            done_matched='所有任务都已完成',
        )
        outcome = self._run(config, state, _FakeProcessManager(rebind_proc=None))

        self.assertEqual(outcome.verdict, run_verdict.OK)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_DONE_PATTERN)

    def test_grace_period_allows_late_process(self):
        """启动器先退出、实际进程稍后才起来：宽限期内接上就不算跟丢。"""
        config = ScriptConfig(
            display_name='zzz',
            script_path=r'D:\Games\ZenlessZoneZero-OneDragon\OneDragon-Launcher.exe',
            check_done='script_closed',
            run_timeout_seconds=2,
        )
        state = _RunMonitorState(
            script_ever_existed=True,
            rebind_infos=[ProcessInfo(name='python.exe')],
        )
        pm = _DelayedRebindProcessManager(_fake_proc(222, 'python.exe', 'x'), fail_times=1)
        with unittest.mock.patch.object(
            script_runner, 'is_process_existed', return_value=False,
        ), unittest.mock.patch.object(script_runner, 'print_message'), \
                unittest.mock.patch.object(script_runner, '_REBIND_GRACE_SECONDS', 0.5):
            outcome = script_runner._monitor_script_done(config, state, pm)

        self.assertEqual(pm.rebind_calls, 2)
        self.assertTrue(state.rebound)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_TIMEOUT)

    def test_silent_long_run_is_also_lost(self):
        """跑了很久却一行输出都没有：同样是没真正跑起来，不能记成功。"""
        config = ScriptConfig(
            display_name='my',
            script_path=r'D:\Games\BetterGI\BetterGI.exe',
            check_done='script_closed',
        )
        state = _RunMonitorState(
            script_ever_existed=True,
            started_at=0.0,
            output_lines=0,
        )
        outcome = self._run(config, state, _FakeProcessManager(rebind_proc=None))

        self.assertEqual(outcome.verdict, run_verdict.FAIL)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_PROCESS_LOST)

    def test_long_run_exit_is_not_treated_as_lost(self):
        """跑够了时间再退出，按原 semantics 正常收尾。"""
        config = ScriptConfig(
            display_name='linr',
            script_path=r'D:\Games\BetterGI\BetterGI.exe',
            check_done='script_closed',
        )
        state = _RunMonitorState(
            script_ever_existed=True,
            started_at=0.0,   # 远早于当前时间，超出「秒退」范围
            output_lines=100,  # 有大量实质输出，说明确实跑过
        )
        outcome = self._run(config, state, _FakeProcessManager(rebind_proc=None))

        self.assertEqual(outcome.verdict, run_verdict.OK)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_CHECK_DONE)


if __name__ == '__main__':
    unittest.main()
