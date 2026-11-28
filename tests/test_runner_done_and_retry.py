"""完成标志、静默计时、失败指纹与同因短路。"""

import contextlib
import io
import time
import unittest
import unittest.mock

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import run_verdict
from script_chainer.win_exe import script_runner
from script_chainer.win_exe.script_runner import (
    _RunMonitorState,
    _failure_fingerprint,
    _filter_repeated_failures,
    _make_stdout_callback,
    _strip_ansi,
)


class DonePatternsConfigTest(unittest.TestCase):

    def test_multiline_string_normalized(self):
        config = ScriptConfig(done_patterns='  所有任务都已完成 \n\n  task end \n')
        self.assertEqual(config.done_patterns, ['所有任务都已完成', 'task end'])

    def test_empty_patterns_dropped(self):
        config = ScriptConfig(done_patterns=['x', '   ', None])
        self.assertEqual(config.done_patterns, ['x'])

    def test_to_dict_skips_empty(self):
        self.assertNotIn('done_patterns', ScriptConfig().to_dict())
        self.assertEqual(
            ScriptConfig(done_patterns=['ok']).to_dict()['done_patterns'],
            ['ok'],
        )


class AnsiStripTest(unittest.TestCase):

    def test_strip_csi_color(self):
        self.assertEqual(_strip_ansi('\x1b[38;2;232;232;232m已到达\x1b[0m'), '已到达')

    def test_plain_text_untouched(self):
        self.assertEqual(_strip_ansi('[15:00:00 INF] ok'), '[15:00:00 INF] ok')


class StdoutCallbackTest(unittest.TestCase):

    @staticmethod
    def _feed(callback, line):
        """回调会往控制台打印一行，测试里静音掉。"""
        with contextlib.redirect_stdout(io.StringIO()):
            callback(line)

    def test_done_pattern_sets_marker(self):
        state = _RunMonitorState()
        callback = _make_stdout_callback(
            'bbb', state=state, done_patterns=['所有任务都已完成'],
        )
        self._feed(callback, '[15:58:25][信息]所有任务都已完成')
        self.assertEqual(state.done_matched, '[15:58:25][信息]所有任务都已完成')

    def test_first_match_wins(self):
        state = _RunMonitorState()
        callback = _make_stdout_callback('bbb', state=state, done_patterns=['完成'])
        self._feed(callback, '第一次完成')
        self._feed(callback, '第二次完成')
        self.assertEqual(state.done_matched, '第一次完成')

    def test_blank_line_does_not_refresh_last_log(self):
        state = _RunMonitorState()
        callback = _make_stdout_callback('bbb', state=state)
        self._feed(callback, '   ')
        self.assertIsNone(state.last_log_time)

        self._feed(callback, '有内容')
        first = state.last_log_time
        self.assertIsNotNone(first)
        time.sleep(0.01)
        self._feed(callback, '')
        self.assertEqual(state.last_log_time, first)

    def test_invalid_pattern_ignored(self):
        state = _RunMonitorState()
        callback = _make_stdout_callback('bbb', state=state, done_patterns=['['])
        self._feed(callback, '随便一行')
        self.assertEqual(state.done_matched, '')


class FailureFingerprintTest(unittest.TestCase):

    def test_timestamp_and_digits_removed(self):
        left = _failure_fingerprint(
            'fail', 'task_error',
            '[15:46:03 ERR] 自动地脉花执行失败:开启地脉花失败，已达最大重试次数',
        )
        right = _failure_fingerprint(
            'fail', 'task_error',
            '[16:17:55 ERR] 自动地脉花执行失败:开启地脉花失败，已达最大重试次数',
        )
        self.assertEqual(left, right)

    def test_different_message_differs(self):
        left = _failure_fingerprint('fail', 'task_error', '开启地脉花失败')
        right = _failure_fingerprint('fail', 'task_error', '切换区域[璃月]失败')
        self.assertNotEqual(left, right)


class RepeatedFailureTest(unittest.TestCase):
    def test_skip_only_when_last_two_identical(self):
        first = ScriptConfig(display_name='my')
        second = ScriptConfig(display_name='bbb')
        first.idx, second.idx = 0, 2

        fingerprints = {
            0: [('fail', 'task_error', 'a'), ('fail', 'task_error', 'a')],
            2: [('fail', 'task_error', 'a'), ('fail', 'task_error', 'b')],
        }
        runnable, repeated = _filter_repeated_failures([first, second], fingerprints)
        self.assertEqual([item.display_name for item in runnable], ['bbb'])
        self.assertEqual([item.display_name for item in repeated], ['my'])

    def test_single_attempt_not_skipped(self):
        script = ScriptConfig(display_name='my')
        script.idx = 0
        runnable, repeated = _filter_repeated_failures(
            [script], {0: [('fail', 'task_error', 'a')]},
        )
        self.assertEqual(runnable, [script])
        self.assertEqual(repeated, [])


class _FakeProcessManager:
    """进程仍然活着的最小替身，用于测完成判定分支。"""

    def is_running(self) -> bool:
        return True


class MonitorDonePatternTest(unittest.TestCase):

    def test_done_marker_reports_ok_with_done_pattern(self):
        config = ScriptConfig(
            display_name='bbb',
            check_done='game_or_script_closed',
            game_process_name='BH3.exe',
            done_patterns=['所有任务都已完成'],
        )
        state = _RunMonitorState(
            script_ever_existed=True,
            game_ever_existed=True,
            done_matched='[15:58:25][信息]所有任务都已完成',
        )
        with unittest.mock.patch.object(script_runner, 'is_process_existed', return_value=True), \
                unittest.mock.patch.object(script_runner, 'print_message'):
            outcome = script_runner._monitor_script_done(config, state, _FakeProcessManager())

        self.assertEqual(outcome.verdict, run_verdict.OK)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_DONE_PATTERN)

    def test_without_marker_stays_running(self):
        config = ScriptConfig(
            display_name='bbb',
            check_done='game_or_script_closed',
            game_process_name='BH3.exe',
            run_timeout_seconds=1,
        )
        state = _RunMonitorState(script_ever_existed=True, game_ever_existed=True)
        with unittest.mock.patch.object(script_runner, 'is_process_existed', return_value=True), \
                unittest.mock.patch.object(script_runner, 'print_message'):
            outcome = script_runner._monitor_script_done(config, state, _FakeProcessManager())

        # 进程没关、也没有完成标志 → 走到运行超时
        self.assertEqual(outcome.verdict, run_verdict.FAIL)
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_TIMEOUT)


if __name__ == '__main__':
    unittest.main()
