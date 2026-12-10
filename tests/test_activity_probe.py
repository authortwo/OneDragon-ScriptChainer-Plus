"""stdout 静默时的辅助日志活跃度探针。"""

import os
import tempfile
import time
import unittest
import unittest.mock

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import run_verdict
from script_chainer.win_exe import script_runner
from script_chainer.win_exe.script_runner import (
    _NoLogTimeoutError,
    _RuleViolationError,
    _RunMonitorState,
    _resolve_probe_paths,
    probe_indicates_alive,
    probe_loop_detected,
    refresh_probe_signatures,
)


def _config(**kwargs):
    return ScriptConfig(
        display_name='bbb',
        check_done='game_or_script_closed',
        game_process_name='BH3.exe',
        run_timeout_seconds=10000,
        **kwargs,
    )


class ProbeConfigTest(unittest.TestCase):

    def test_multiline_paths_normalized(self):
        config = ScriptConfig(activity_probe_paths='  debug/maafw.log \n\n D:\\tmp\\x.log ')
        self.assertEqual(config.activity_probe_paths, ['debug/maafw.log', 'D:\\tmp\\x.log'])

    def test_to_dict_skips_empty(self):
        self.assertNotIn('activity_probe_paths', ScriptConfig().to_dict())
        self.assertEqual(
            ScriptConfig(activity_probe_paths=['a.log']).to_dict()['activity_probe_paths'],
            ['a.log'],
        )

    def test_grace_times_min_zero(self):
        self.assertEqual(ScriptConfig(activity_probe_grace_times=-1).activity_probe_grace_times, 0)
        self.assertEqual(ScriptConfig(activity_probe_grace_times='bad').activity_probe_grace_times, 3)

    def test_max_silence_min_and_progress_normalized(self):
        cfg = ScriptConfig(no_log_timeout_seconds=60, activity_probe_max_silence_seconds=30)
        self.assertEqual(cfg.activity_probe_max_silence_seconds, 60)  # 不低于静默阈值
        cfg2 = ScriptConfig(activity_probe_progress_patterns='  Node.Action.Succeeded \n\n Action.Succeed ')
        self.assertEqual(cfg2.activity_probe_progress_patterns, ['Node.Action.Succeeded', 'Action.Succeed'])

    def test_to_dict_new_fields(self):
        self.assertNotIn('activity_probe_progress_patterns', ScriptConfig().to_dict())
        self.assertNotIn('activity_probe_grace_times', ScriptConfig().to_dict())
        d = ScriptConfig(activity_probe_progress_patterns=['Node.Action.Succeeded']).to_dict()
        self.assertEqual(d['activity_probe_progress_patterns'], ['Node.Action.Succeeded'])
        self.assertEqual(d['activity_probe_max_silence_seconds'], 1800)

    def test_resolve_relative_to_script_dir(self):
        config = ScriptConfig(
            script_path='D:\\Games\\Tools\\Maa_bbb\\mab.exe',
            activity_probe_paths=['debug/maafw.log', 'D:\\abs\\x.log'],
        )
        resolved = _resolve_probe_paths(config)
        self.assertEqual(len(resolved), 2)
        self.assertTrue(resolved[0].startswith('D:\\Games\\Tools\\Maa_bbb'))
        self.assertEqual(resolved[1], 'D:\\abs\\x.log')


class ProbeSignalTest(unittest.TestCase):

    def test_no_probe_config_never_alive(self):
        state = _RunMonitorState(last_log_time=100.0, probe_refresh_time=200.0)
        self.assertFalse(probe_indicates_alive(ScriptConfig(), state, 250.0))

    def test_refresh_before_last_log_not_alive(self):
        config = ScriptConfig(activity_probe_paths=['x.log'])
        state = _RunMonitorState(last_log_time=200.0, probe_refresh_time=150.0)
        self.assertFalse(probe_indicates_alive(config, state, 250.0))

    def test_stale_refresh_not_alive(self):
        config = ScriptConfig(activity_probe_paths=['x.log'], no_log_timeout_seconds=60)
        state = _RunMonitorState(last_log_time=100.0, probe_refresh_time=110.0)
        # 距上次探针更新已 100 秒，超过 no_log_timeout
        self.assertFalse(probe_indicates_alive(config, state, 210.0))

    def test_recent_refresh_after_silence_is_alive(self):
        config = ScriptConfig(activity_probe_paths=['x.log'], no_log_timeout_seconds=300)
        state = _RunMonitorState(last_log_time=100.0, probe_refresh_time=350.0)
        self.assertTrue(probe_indicates_alive(config, state, 410.0))

    def test_progress_required_when_configured(self):
        """配置推进标志后，仅文件增长但无推进标志不算活跃。"""
        config = ScriptConfig(
            activity_probe_paths=['x.log'],
            activity_probe_progress_patterns=['Node.Action.Succeeded'],
            no_log_timeout_seconds=300,
        )
        state = _RunMonitorState(
            last_log_time=100.0, probe_refresh_time=350.0,
            probe_progress_seen_time=None,
        )
        self.assertFalse(probe_indicates_alive(config, state, 410.0))

    def test_progress_seen_recent_is_alive(self):
        config = ScriptConfig(
            activity_probe_paths=['x.log'],
            activity_probe_progress_patterns=['Node.Action.Succeeded'],
            no_log_timeout_seconds=300,
        )
        state = _RunMonitorState(
            last_log_time=100.0, probe_refresh_time=350.0,
            probe_progress_seen_time=400.0,
        )
        self.assertTrue(probe_indicates_alive(config, state, 410.0))

    def test_progress_seen_stale_not_alive(self):
        config = ScriptConfig(
            activity_probe_paths=['x.log'],
            activity_probe_progress_patterns=['Node.Action.Succeeded'],
            no_log_timeout_seconds=300,
        )
        state = _RunMonitorState(
            last_log_time=100.0, probe_refresh_time=750.0,
            probe_progress_seen_time=200.0,  # 距 now 已 510 秒，超过 300
        )
        self.assertFalse(probe_indicates_alive(config, state, 760.0))

    def test_refresh_detects_progress_in_new_bytes(self):
        """增量读取探针新增内容，出现推进标志时记录时间。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'maafw.log')
            config = ScriptConfig(
                script_path=os.path.join(tmp, 'mab.exe'),
                activity_probe_paths=['maafw.log'],
                activity_probe_progress_patterns=['Node.Action.Succeeded'],
            )
            state = _RunMonitorState()
            with open(path, 'w', encoding='utf-8') as f:
                f.write('Node.Recognition.Failed\n')
            refresh_probe_signatures(config, state, 100.0)
            self.assertIsNone(state.probe_progress_seen_time)

            with open(path, 'a', encoding='utf-8') as f:
                f.write('msg=Node.Action.Succeeded [handle=true]\n')
            refresh_probe_signatures(config, state, 101.0)
            self.assertEqual(state.probe_progress_seen_time, 101.0)

    def test_refresh_detects_file_growth(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'maafw.log')
            config = ScriptConfig(
                script_path=os.path.join(tmp, 'mab.exe'),
                activity_probe_paths=['maafw.log'],
            )
            state = _RunMonitorState()

            with open(path, 'w', encoding='utf-8') as f:
                f.write('first line\n')
            refresh_probe_signatures(config, state, 100.0)
            self.assertIsNone(state.probe_refresh_time)

            with open(path, 'a', encoding='utf-8') as f:
                f.write('second line\n')
            refresh_probe_signatures(config, state, 101.0)
            self.assertEqual(state.probe_refresh_time, 101.0)


class MonitorGraceTest(unittest.TestCase):
    """静默超时前先查探针，活跃则持续宽限，超绝对上限仍判超时。"""

    def test_probe_alive_grants_without_raising(self):
        """探针活跃时：不应抛静默超时，且 last_log_time 被重置。"""
        config = _config(
            activity_probe_paths=['x.log'],
            no_log_timeout_seconds=60,
            activity_probe_max_silence_seconds=1800,
        )
        # 静默已 301 秒，但探针在 990 秒刚更新过 → 应宽限
        state = _RunMonitorState(
            script_ever_existed=True, game_ever_existed=True,
            last_log_time=699.0, probe_refresh_time=990.0,
        )
        outcome = self._run_once_grant(config, state)
        # 宽限后不判静默超时，随后因总超时极短返回 TIMEOUT，而不是 NoLog 异常
        self.assertEqual(outcome.end_reason, run_verdict.END_REASON_TIMEOUT)
        self.assertEqual(state.probe_granted, 1)
        self.assertGreater(state.last_log_time, 699.0)

    def test_grace_times_no_longer_caps(self):
        """旧的宽限次数不再构成上限：probe_granted 远超 grace_times 仍继续宽限。"""
        config = _config(
            activity_probe_paths=['x.log'],
            activity_probe_grace_times=1,  # 旧上限设得很小
            no_log_timeout_seconds=60,
            activity_probe_max_silence_seconds=1800,
        )
        state = _RunMonitorState(
            script_ever_existed=True, game_ever_existed=True,
            last_log_time=599.0, probe_refresh_time=990.0,
            probe_granted=10,  # 已宽限 10 次，远超旧的 1 次上限
            probe_silence_started=500.0,  # 累计静默 500 秒，未超 1800
        )
        outcome = self._run_once_grant(config, state)
        self.assertNotEqual(outcome.end_reason, 'no_log_timeout')

    def test_absolute_silence_cap_raises_no_log(self):
        """累计静默超过绝对上限时判未响应（防真卡死刷日志被无限放过）。"""
        config = _config(
            activity_probe_paths=['x.log'],
            no_log_timeout_seconds=60,
            activity_probe_max_silence_seconds=1800,
        )
        state = _RunMonitorState(
            script_ever_existed=True, game_ever_existed=True,
            last_log_time=699.0, probe_refresh_time=990.0,
            probe_silence_started=500.0,  # now(1000) - 500 = 500 秒 < 1800，先宽限
        )
        # 起点设成 -900，使 now - start = 1900 > 1800 直接触发上限
        state.probe_silence_started = -900.0
        with self.assertRaises(_NoLogTimeoutError):
            self._run_once_grant(config, state)

    def test_no_config_raises_no_log(self):
        config = _config(no_log_timeout_seconds=60)
        state = _RunMonitorState(
            script_ever_existed=True, game_ever_existed=True,
            last_log_time=599.0,
        )
        with self.assertRaises(_NoLogTimeoutError):
            self._run_once_grant(config, state)

    @staticmethod
    def _run_once_grant(config, state):
        """让监控循环真正执行有限次迭代：第 1 次 now 触发静默检查，之后推进到总超时。"""
        times = iter([1000.0, 1000.0, 1000.0, 1000.0, 1000.0] + [20000.0] * 20)
        with unittest.mock.patch.object(script_runner, 'is_process_existed', return_value=True), \
                unittest.mock.patch.object(script_runner, 'print_message'), \
                unittest.mock.patch.object(script_runner, 'refresh_probe_signatures'), \
                unittest.mock.patch.object(script_runner.time, 'time', side_effect=lambda: next(times, 20000.0)):
            return script_runner._monitor_script_done(config, state, _FakeProcessManager())


class ProbeLoopTest(unittest.TestCase):
    """假活跃：探针日志在同一节点反复刷推进标志。"""

    @staticmethod
    def _loop_config(**kwargs):
        return ScriptConfig(
            display_name='bbb',
            check_done='game_or_script_closed',
            game_process_name='BH3.exe',
            activity_probe_paths=['maafw.log'],
            activity_probe_progress_patterns=['Node.Action.Succeeded'],
            activity_probe_loop_node_pattern=r'"name":"([^"]+)"',
            activity_probe_loop_window_seconds=120,
            activity_probe_loop_max_distinct_nodes=2,
            activity_probe_loop_min_hits=30,
            no_log_timeout_seconds=60,
            **kwargs,
        )

    def test_node_pattern_config_normalized(self):
        cfg = ScriptConfig(activity_probe_loop_node_pattern='  "name":"([^"]+)"  ',
                           activity_probe_loop_window_seconds=0,
                           activity_probe_loop_max_distinct_nodes=-1,
                           activity_probe_loop_min_hits='bad')
        self.assertEqual(cfg.activity_probe_loop_node_pattern, '"name":"([^"]+)"')
        self.assertEqual(cfg.activity_probe_loop_window_seconds, 120)
        self.assertEqual(cfg.activity_probe_loop_max_distinct_nodes, 2)
        self.assertEqual(cfg.activity_probe_loop_min_hits, 30)

    def test_to_dict_loop_fields(self):
        self.assertNotIn('activity_probe_loop_node_pattern', ScriptConfig().to_dict())
        d = self._loop_config().to_dict()
        self.assertEqual(d['activity_probe_loop_node_pattern'], '"name":"([^"]+)"')
        self.assertEqual(d['activity_probe_loop_window_seconds'], 120)
        self.assertEqual(d['activity_probe_loop_max_distinct_nodes'], 2)
        self.assertEqual(d['activity_probe_loop_min_hits'], 30)

    def test_no_pattern_disables_detection(self):
        cfg = ScriptConfig(
            activity_probe_paths=['x.log'],
            activity_probe_progress_patterns=['Node.Action.Succeeded'],
        )
        state = _RunMonitorState(
            probe_loop_events=[(t, '同一节点') for t in range(100, 200)],
        )
        self.assertEqual(probe_loop_detected(cfg, state, 200.0), '')

    def test_single_node_many_hits_detected(self):
        cfg = self._loop_config()
        state = _RunMonitorState(
            probe_loop_events=[(100.0 + i * 0.5, '家园远征-点击取出体力') for i in range(60)],
        )
        self.assertEqual(probe_loop_detected(cfg, state, 200.0), '家园远征-点击取出体力')

    def test_many_nodes_not_detected(self):
        """正常任务：窗口内命中多但节点多样，不判循环。"""
        cfg = self._loop_config()
        state = _RunMonitorState(
            probe_loop_events=[
                (100.0 + i * 0.5, f'节点{i % 20}') for i in range(60)
            ],
        )
        self.assertEqual(probe_loop_detected(cfg, state, 200.0), '')

    def test_window_expires_old_events(self):
        cfg = self._loop_config()
        cfg.activity_probe_loop_window_seconds = 60
        state = _RunMonitorState(
            probe_loop_events=[(10.0 + i, '旧节点') for i in range(40)],
        )
        # now=200，窗口 60 秒 → 旧事件全部过期，窗口内为空
        self.assertEqual(probe_loop_detected(cfg, state, 200.0), '')
        self.assertEqual(state.probe_loop_events, [])

    def test_below_min_hits_not_detected(self):
        cfg = self._loop_config()
        cfg.activity_probe_loop_min_hits = 30
        state = _RunMonitorState(
            probe_loop_events=[(190.0 + i, '同一节点') for i in range(10)],
        )
        self.assertEqual(probe_loop_detected(cfg, state, 200.0), '')

    def test_scan_collects_node_names_from_new_bytes(self):
        """增量扫描时提取推进标志行的节点名，写入滑动窗口。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, 'maafw.log')
            cfg = self._loop_config()
            cfg.script_path = os.path.join(tmp, 'mab.exe')
            state = _RunMonitorState()
            with open(path, 'w', encoding='utf-8') as f:
                f.write('[msg=Node.Recognition.Failed] [details={"name":"其他"}]\n')
            refresh_probe_signatures(cfg, state, 100.0)
            self.assertEqual(state.probe_loop_events, [])

            with open(path, 'a', encoding='utf-8') as f:
                for _ in range(35):
                    f.write(
                        '[msg=Node.Action.Succeeded] '
                        '[details={"name":"家园远征-点击取出体力"}]\n'
                    )
            refresh_probe_signatures(cfg, state, 101.0)
            self.assertEqual(len(state.probe_loop_events), 35)
            self.assertEqual(
                probe_loop_detected(cfg, state, 101.0), '家园远征-点击取出体力'
            )

    def test_monitor_raises_on_fake_activity(self):
        """监控循环发现假活跃时抛规则异常，尽早失败而不是耗尽截止时间。"""
        cfg = self._loop_config()
        state = _RunMonitorState(
            script_ever_existed=True, game_ever_existed=True,
            last_log_time=699.0, probe_refresh_time=990.0,
            probe_loop_events=[(980.0 + i * 0.3, '家园远征-点击取出体力') for i in range(60)],
        )
        times = iter([1000.0] * 10 + [20000.0] * 20)
        with unittest.mock.patch.object(script_runner, 'is_process_existed', return_value=True), \
                unittest.mock.patch.object(script_runner, 'print_message'), \
                unittest.mock.patch.object(script_runner, 'refresh_probe_signatures'), \
                unittest.mock.patch.object(script_runner.time, 'time', side_effect=lambda: next(times, 20000.0)):
            with self.assertRaises(_RuleViolationError) as ctx:
                script_runner._monitor_script_done(cfg, state, _FakeProcessManager())
        self.assertEqual(ctx.exception.reason, 'probe_loop')
        self.assertIn('家园远征-点击取出体力', ctx.exception.summary)


class _FakeProcessManager:
    def is_running(self) -> bool:
        return True


if __name__ == '__main__':
    unittest.main()
