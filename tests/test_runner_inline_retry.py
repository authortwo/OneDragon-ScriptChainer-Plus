"""失败脚本「紧随其后」原地重跑：轮数、同因短路、截止时间与重跑模式。"""

import types
import unittest
from unittest import mock

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import run_verdict
from script_chainer.win_exe import script_runner
from script_chainer.win_exe.script_runner import _retry_script_inline


class _FakeReporter:
    """只记录调用的最小报告器替身。"""

    def __init__(self) -> None:
        self.started: list[int] = []
        self.retried: list[run_verdict.ScriptOutcome] = []

    def script_started(self, index, display_name, script_path):
        self.started.append(index)

    def script_retried(self, index, outcome):
        self.retried.append(outcome)
        return outcome


def _run_config(**overrides):
    values = {
        'retry_max_rounds': 2,
        'retry_delay_seconds': 0,
        'retry_only_failed': True,
        'retry_skip_on_config_error': True,
        'retry_skip_on_crash': True,
        'retry_skip_same_error': True,
    }
    values.update(overrides)
    return types.SimpleNamespace(**values)


def _script() -> ScriptConfig:
    script = ScriptConfig(display_name='yuanshen_llinr', script_path='D:/BetterGI.exe')
    script.idx = 0
    return script


def _fail(summary: str = '自动地脉花执行失败:截图器未初始化!') -> run_verdict.ScriptOutcome:
    return run_verdict.ScriptOutcome(
        run_verdict.FAIL, end_reason=run_verdict.END_REASON_TIMEOUT, error_summary=summary,
    )


def _run_inline(first_outcome, run_config, side_effect):
    """跑一次原地重跑，返回 (是否撞截止时间, 重跑结果列表, 实际启动次数)。"""
    reporter = _FakeReporter()
    with mock.patch.object(script_runner, '_run_script_in_group', side_effect=side_effect) as runner, \
            mock.patch.object(script_runner, '_push_script_failed'), \
            mock.patch.object(script_runner, 'print_message'):
        deadline = _retry_script_inline(
            _script(), reporter, None, '日常', object(), None, run_config, first_outcome,
        )
    return deadline, reporter.retried, runner.call_count


class InlineRetryTest(unittest.TestCase):

    def test_retries_immediately_and_stops_on_success(self):
        deadline, retried, runs = _run_inline(
            _fail(),
            _run_config(),
            [run_verdict.ScriptOutcome(run_verdict.OK, end_reason=run_verdict.END_REASON_CHECK_DONE)],
        )
        self.assertFalse(deadline)
        self.assertEqual(runs, 1)
        self.assertEqual(len(retried), 1)
        self.assertEqual(retried[0].verdict, run_verdict.OK)
        self.assertEqual(retried[0].retry_round, 1)

    def test_same_error_twice_stops_before_next_round(self):
        deadline, retried, runs = _run_inline(
            _fail('[04:46:03] 自动地脉花执行失败:截图器未初始化!'),
            _run_config(),
            [_fail('[04:52:41] 自动地脉花执行失败:截图器未初始化!')],
        )
        self.assertFalse(deadline)
        self.assertEqual(runs, 1)  # 第二轮被「同一错误」短路掉
        self.assertEqual(len(retried), 1)

    def test_different_errors_use_every_round(self):
        deadline, retried, runs = _run_inline(
            _fail('第一次失败'),
            _run_config(),
            [_fail('第二次失败'), _fail('第三次失败')],
        )
        self.assertFalse(deadline)
        self.assertEqual(runs, 2)
        self.assertEqual([outcome.retry_round for outcome in retried], [1, 2])

    def test_whole_chain_mode_leaves_retry_to_chain_end(self):
        deadline, retried, runs = _run_inline(_fail(), _run_config(retry_only_failed=False), [])
        self.assertFalse(deadline)
        self.assertEqual(runs, 0)
        self.assertEqual(retried, [])

    def test_no_rounds_configured(self):
        deadline, _retried, runs = _run_inline(_fail(), _run_config(retry_max_rounds=0), [])
        self.assertFalse(deadline)
        self.assertEqual(runs, 0)

    def test_config_error_is_not_retried(self):
        first = run_verdict.ScriptOutcome(
            run_verdict.CONFIG_ERROR,
            end_reason=run_verdict.END_REASON_CONFIG_ERROR,
            error_summary='续跑声明与启动参数不匹配',
        )
        deadline, _retried, runs = _run_inline(first, _run_config(), [])
        self.assertFalse(deadline)
        self.assertEqual(runs, 0)

    def test_deadline_during_retry_stops_chain(self):
        deadline, retried, runs = _run_inline(
            _fail(), _run_config(), script_runner._DeadlineReachedError(),
        )
        self.assertTrue(deadline)
        self.assertEqual(runs, 1)
        self.assertEqual(retried[0].end_reason, run_verdict.END_REASON_DEADLINE)


if __name__ == '__main__':
    unittest.main()
