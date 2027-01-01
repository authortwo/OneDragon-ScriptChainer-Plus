"""日志规则集：校验、运行时转换与试跑判定。"""

import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from script_chainer.services import log_rules
from script_chainer.services.script_rules import LogRuleMonitor, LoopRule, parse_loop


def _record(clock: str, level: str, message: str) -> str:
    """拼一条 BetterGI 格式的日志记录（头部 + 空行 + 消息）。"""
    return f'[{clock}] [{level}] [Primary:S1:P1:T1] Test.Logger\n{message}\n\n'


def _maa(clock: str, level: str, message: str) -> str:
    """拼一条 MaaFW 格式的日志记录（头与消息同一行）。"""
    return (f'[2026-11-26 {clock}][{level}][Px1][Tx2][Fake.cpp][L10]'
            f'[MaaNS::Fake::run] {message}\n')


def _maa_task(entry: str, nodes: list[str], ret: str = 'true') -> str:
    """拼一个 MAA 任务段：task start → 若干节点 → task end。"""
    lines = [_maa('05:00:00.000', 'INF', f'task start: [cb_detail={{"entry":"{entry}","task_id":1}}]')]
    for index, node in enumerate(nodes):
        minute, second = divmod(index + 1, 60)
        lines.append(_maa(f'05:{minute:02d}:{second:02d}.000', 'INF',
                          f'!!!OnEventNotify!!! [handle=true] [msg=Node.PipelineNode.Starting] '
                          f'[details={{"focus":null,"name":"{node}","task_id":1}}]'))
    lines.append(_maa('05:10:00.000', 'INF',
                      f'task end: [cb_detail={{"entry":"{entry}","task_id":1}}] [ret={ret}]'))
    return ''.join(lines)


def _od(clock: str, level: str, message: str, source: str = 'operation.py') -> str:
    """拼一条一条龙（one_dragon）格式的日志记录：来源文件名与行号在第二格。"""
    return f'[{clock}] [{source} 451] [{level}]: {message}\n'


def _gui(clock: str, level: str, message: str, source: str = 'task_flow.py',
         line: int = 1211, func: str = 'run_tasks_flow') -> str:
    """拼一条 MFW 界面日志（运行器实际看到的 stdout 排版）。"""
    return f'[2026-12-12 {clock}][{level}][{source}][L{line}][{func}] | {message}\n'


APP_BOUND = '指令[ 执行应用组 one_dragon ] 节点 执行应用 -> 执行应用 返回状态 {}'

# 测试专用的 MaaFW 框架日志规则集（不是内置规则集，不会出现在界面下拉里）。
# 口径与旧的框架日志诊断规则集一致：段 = task start → task end，步进 = 节点名，
# 推进量 = 段内不同节点数；stall 按框架日志的行频校准，并整级排除 DBG/TRC。
_MAAFW_PROFILE = r'''
version: 1
id: maafw_fixture
name: MaaFW 框架日志（测试用）
description: 框架日志排版的解析、任务段切分与级别过滤口径

probe:
  include: ['maafw*.log']
  max_files: 6

fail_fast:
  enabled: true
  action: report
  grace_seconds: 60

stall:
  enabled: true
  window_minutes: 3
  min_repeats: 900
  ignore_levels: ['DBG', 'TRC']
  grace_seconds: 60

loop:
  enabled: true
  segment_start: 'task start:'
  segment_end: 'task end:'
  step_pattern: '\[msg=Node\.PipelineNode\.Starting\] \[details=\{.*?"name":"([^"]+)"'
  progress_pattern: ''
  min_iterations: 200
  max_progress: 8
  same_state_repeats: 90
  runtime: true
  grace_seconds: 60

rules:
  - id: env.device-lost
    name: 截图失联（游戏窗口丢失）
    level: fatal
    action: stop_chain
    match: '(?:controller screencap failed|failed to screencap|GetDC failed)'

  - id: task.end-failed
    name: 任务返回失败
    level: task
    action: stop_task
    match: 'task end:.*\[ret=false\]'

  - id: task.node-timeout
    name: 节点识别超时
    level: task
    action: stop_task
    match: 'Task timeout \[pretask\.name='

  - id: task.invalid-node
    name: 节点跳转失败
    level: task
    action: stop_task
    match: 'invalid node id, handle error'

  - id: task.node-failed
    name: 节点执行失败
    level: task
    action: stop_task
    match: '\[msg=Node\.PipelineNode\.Failed\]'

  - id: task.on-error-snapshot
    name: 自动保存错误截图
    level: task
    action: stop_task
    match: 'save on error to'

  - id: noise.ocr-cache
    name: OCR 批缓存为空
    level: ignore
    action: continue
    match: 'cache is empty'

  - id: noise.timing-tick
    name: 耗时记录行
    level: ignore
    action: continue
    match: '\d+ms\s*$'

  - id: noise.io-dump
    name: 输入/识别转储行
    level: ignore
    action: continue
    match: '(?:\[key=\d+\]|\[config_\.mode=|\[results=\[\{|\[rois=|\[prefetch_batch_ocr)'

  - id: noise.ocr-size
    name: OCR 结果尺寸不匹配
    level: ignore
    action: continue
    match: 'Wrong ocr_result size'

  - id: noise.empty-image
    name: 空图像跳过 ROI 校正
    level: ignore
    action: continue
    match: 'image is empty'

  - id: noise.manual-stop
    name: 手动停止任务
    level: ignore
    action: continue
    match: 'need_to_stop \[node\.name='

  - id: noise.gpu-adapter
    name: 虚拟/基础显卡被跳过
    level: ignore
    action: continue
    match: '(?:virtual adapters|software adapter|adapter has less than \d+GB video memory)'

  - id: noise.non-json-entry
    name: 资源目录含非 JSON 文件
    level: ignore
    action: continue
    match: 'entry is not \*\.json or \*\.jsonc, skip'

  - id: info.missing-node
    name: 节点定义缺失
    level: ignore
    action: continue
    match: 'task not found \[node_name='

  - id: info.empty-rect
    name: 自定义动作目标区域为空
    level: ignore
    action: continue
    match: 'custom action target rect is empty'
'''


class ProfileLoadTest(unittest.TestCase):
    """内置规则集能被正确加载。"""

    def test_bettergi_profile(self):
        profile = log_rules.get_profile('bettergi')
        self.assertEqual(profile['id'], 'bettergi')
        self.assertEqual(profile['total'], 27)
        self.assertEqual(profile['levels'], {'fatal': 5, 'task': 12, 'warn': 2, 'ignore': 8})
        self.assertEqual(profile['stall']['min_repeats'], 18)
        self.assertEqual(profile['loop']['min_iterations'], 8)

    def test_list_profiles_contains_bettergi(self):
        ids = [item['id'] for item in log_rules.list_profiles()]
        self.assertIn('bettergi', ids)

    def test_profiles_declare_games(self):
        """每个内置规则集都应声明支持的游戏，供界面按游戏过滤。"""
        self.assertEqual(log_rules.get_profile('bettergi')['games'], ['YuanShen.exe'])
        self.assertEqual(log_rules.get_profile('maa')['games'], ['BH3.exe'])
        self.assertEqual(log_rules.get_profile('zzz_onedragon')['games'], ['ZenlessZoneZero.exe'])

    def test_game_label(self):
        self.assertEqual(log_rules.game_label('YuanShen.exe'), '原神')
        self.assertEqual(log_rules.game_label('custom.exe'), 'custom.exe')

    def test_import_rejects_other_game(self):
        """导入时按当前所选游戏校验，别的游戏的规则集直接拒绝。"""
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / 'other_game.yml'
            src.write_text(
                'id: __test_other_game__\n'
                'name: 其它游戏规则\n'
                "games: ['BH3.exe']\n"
                'rules:\n'
                '  - id: r1\n'
                '    match: ERROR\n'
                '    level: task\n',
                encoding='utf-8',
            )
            with self.assertRaises(log_rules.RuleFileError):
                log_rules.import_profile(str(src), game='YuanShen.exe')

    def test_missing_profile_raises(self):
        with self.assertRaises(log_rules.RuleFileError):
            log_rules.get_profile('__not_exists__')


class RuntimeRulesTest(unittest.TestCase):
    """规则集 → fail_fast / stall 的转换。"""

    def test_patterns_follow_levels(self):
        rules = log_rules.runtime_rules('bettergi')
        # 17 条 fatal+task 进 error_patterns，2 条 warn 进 warn_patterns，8 条 ignore 进 ignore_patterns
        self.assertEqual(len(rules['fail_fast']['error_patterns']), 17)
        self.assertEqual(len(rules['fail_fast']['warn_patterns']), 2)
        self.assertEqual(len(rules['fail_fast']['ignore_patterns']), 8)
        self.assertTrue(rules['fail_fast']['enabled'])
        self.assertEqual(rules['fail_fast']['grace_seconds'], 45)

        joined = ' '.join(rules['fail_fast']['error_patterns'])
        self.assertIn('模拟键鼠消息发送失败', joined)
        self.assertIn('经过 \\d+ 次尝试仍无法识别当前状态', joined)
        # 圣遗物已分解完的正常回显不再判失败，也不触发重跑
        self.assertNotIn('未找到圣遗物分解按钮', joined)
        # 脚本异常（如地图中心识别失败）已降级为仅警告：不判失败、不触发重跑
        self.assertNotIn('执行脚本时发生异常', joined)
        self.assertIn('执行脚本时发生异常', rules['fail_fast']['warn_patterns'])
        # 切换区域失败可自愈（BetterGI 会自动重试），也已降级为仅警告
        self.assertNotIn('切换区域\\[[^\\]]+\\]失败', joined)
        self.assertIn('切换区域\\[[^\\]]+\\]失败', rules['fail_fast']['warn_patterns'])
        ignored = ' '.join(rules['fail_fast']['ignore_patterns'])
        self.assertIn('未找到圣遗物分解按钮', ignored)

    def test_stall_ignores_noise(self):
        """失焦暂停这类每秒刷一行的日志必须被 stall 过滤掉。"""
        stall = log_rules.runtime_rules('bettergi')['stall']
        pattern = stall['ignore_pattern']
        self.assertTrue(pattern)
        self.assertTrue(re.search(pattern, '当前获取焦点的窗口为: BetterGI，不是原神，暂停'))
        self.assertTrue(re.search(pattern, '"桑多涅" 战技cd未更新'))
        # 真正的打转行不该被过滤
        self.assertFalse(re.search(pattern, '第 3 次尝试未识别到当前状态，1秒后重试...'))


class ValidationTest(unittest.TestCase):
    """非法规则文件要给出明确错误，而不是静默丢弃。"""

    def _validate(self, rules):
        return log_rules._validate({'rules': rules}, Path('demo.yml'))

    def test_missing_match(self):
        with self.assertRaises(log_rules.RuleFileError):
            self._validate([{'id': 'a', 'level': 'fatal'}])

    def test_bad_regex(self):
        with self.assertRaises(log_rules.RuleFileError):
            self._validate([{'id': 'a', 'level': 'fatal', 'match': '([unclosed'}])

    def test_bad_level(self):
        with self.assertRaises(log_rules.RuleFileError):
            self._validate([{'id': 'a', 'level': 'boom', 'match': 'x'}])

    def test_duplicate_id(self):
        with self.assertRaises(log_rules.RuleFileError):
            self._validate([
                {'id': 'a', 'level': 'task', 'match': 'x'},
                {'id': 'a', 'level': 'task', 'match': 'y'},
            ])

    def test_empty_rules(self):
        with self.assertRaises(log_rules.RuleFileError):
            self._validate([])


class ProbeMaaTest(unittest.TestCase):
    """MaaFW 框架排版：记录头解析、任务失败命中、同节点连续打转。

    内置规则集只留运行时口径的 ``maa``（按 stdout 流校准）；框架日志
    （``maafw.log``）的解析、任务段切分与 ``ignore_levels`` 口径改由这份测试专用
    规则集锁住 —— 删掉旧的框架日志规则集之后，这段覆盖不能跟着消失。
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / 'maafw_fixture.yml').write_text(_MAAFW_PROFILE, encoding='utf-8')
        self.patch = mock.patch.object(log_rules, 'rules_dir', return_value=self.dir)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def test_maafw_profile(self):
        profile = log_rules.get_profile('maafw_fixture')
        self.assertEqual(profile['total'], 16)
        self.assertEqual(profile['levels'], {'fatal': 1, 'task': 5, 'warn': 0, 'ignore': 10})
        self.assertEqual(profile['probe']['include'], ['maafw*.log'])
        self.assertEqual(profile['loop']['segment_start'], 'task start:')
        # 显式留空的 progress_pattern = 用不同节点数当推进量
        self.assertEqual(profile['loop']['progress_pattern'], '')
        # 框架日志行频极高：stall 阈值按那条流校准，DBG/TRC 整级排除
        self.assertEqual(profile['stall']['ignore_levels'], ['DBG', 'TRC'])

    def test_parse_maa_records(self):
        text = (_maa('05:00:01.000', 'INF', 'hello')
                + _maa('05:00:02.000', 'ERR', 'controller screencap failed'))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'maafw.log').write_text(text, encoding='utf-8')
            result = log_rules.probe('maafw_fixture', tmp)

        self.assertEqual(result['log_format'], 'maa')
        self.assertEqual(result['records'], 2)
        self.assertEqual(result['level_counts'], {'INF': 1, 'ERR': 1})
        # 头部七个方括号不进消息，规则的 match 才对得上运行时正文
        sample = next(item for item in result['rules'] if item['id'] == 'env.device-lost')['samples'][0]
        self.assertEqual(sample['text'], 'controller screencap failed')
        self.assertEqual(sample['level'], 'ERR')

    def test_detects_task_failure(self):
        text = _maa_task('任务奖励领取-任务开始层', ['点击领取', '领取失败'], ret='false')
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'maafw.log').write_text(text, encoding='utf-8')
            result = log_rules.probe('maafw_fixture', tmp)

        hits = {item['id']: item['hits'] for item in result['rules']}
        self.assertEqual(hits['task.end-failed'], 1)
        self.assertEqual(result['hit_rules']['task'], 1)

    def test_detects_same_node_loop(self):
        # 同一节点连续 120 次（阈值 90）+ 段内只出现 2 个不同节点
        nodes = ['家园远征-体力不足提示'] * 120 + ['家园远征-开始任务层'] * 5
        text = _maa_task('家园远征-开始任务层', nodes, ret='true')
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'maafw.log').write_text(text, encoding='utf-8')
            result = log_rules.probe('maafw_fixture', tmp)

        loop = result['loop']
        self.assertEqual(loop['segments'], 1)
        self.assertTrue(loop['triggered'])
        self.assertEqual(loop['progress_mode'], 'distinct')
        self.assertEqual(loop['max_run']['state'], '家园远征-体力不足提示')
        self.assertEqual(loop['max_run']['count'], 120)
        self.assertEqual(loop['same_state'][0]['count'], 120)

    def test_short_task_not_flagged(self):
        nodes = ['领取奖励', '返回主菜单', '开启下一层'] * 4
        text = _maa_task('每日活跃-任务开始层', nodes, ret='true')
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'maafw.log').write_text(text, encoding='utf-8')
            result = log_rules.probe('maafw_fixture', tmp)

        self.assertFalse(result['loop']['triggered'])

    def test_include_filter_and_level_ignore(self):
        """目录里混着 GUI 日志时只读 maafw*；DBG 行不计入打转统计。"""
        maa = _maa_task('日常活跃-任务开始层', ['领取奖励'], ret='true')
        # 60 条同样的 DBG 行：被打转窗口计数，但 ignore_levels 里排除了 DBG
        noisy = ''.join(_maa(f'05:00:{index:02d}.000', 'DBG', 'cache is empty') for index in range(60))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'maafw.log').write_text(maa + noisy, encoding='utf-8')
            Path(tmp, 'gui.log').write_text('[2026-11-26 05:23:41,330][INFO][main.py][L1][x] | 无关日志\n',
                                            encoding='utf-8')
            result = log_rules.probe('maafw_fixture', tmp)

        self.assertEqual(result['files'], 1)
        self.assertEqual(result['records'], 63)
        self.assertFalse(result['stall']['triggered'])


class ProbeMaaGuiTest(unittest.TestCase):
    """MFW 界面日志排版（mab.exe 的 stdout / debug/gui.log）与 maa 规则集。"""

    def test_runtime_profile(self):
        profile = log_rules.get_profile('maa')
        self.assertEqual(profile['id'], 'maa')
        self.assertEqual(profile['levels'], {'fatal': 8, 'task': 2, 'warn': 0, 'ignore': 11})
        self.assertEqual(profile['probe']['include'], ['gui.log*'])
        self.assertEqual(profile['fail_fast']['action'], 'report')
        # 节点级事件只写进 maafw.log、不进 stdout，loop 只能关掉
        self.assertFalse(profile['loop']['enabled'])

    def test_runtime_rules_carry_resume(self):
        runtime = log_rules.runtime_rules('maa')
        resume = runtime['resume']
        self.assertEqual(resume['adapter'], 'maa_direct_run')
        self.assertEqual(resume['configs_dir'], 'config/configs')
        self.assertEqual(resume['gui_log'], 'debug/gui.log')
        self.assertIn('PreTask', resume['framework_tasks'])
        self.assertEqual(resume['never_skip'], ['*启动*', '*退出*'])
        self.assertTrue(resume['end_on_finish'])
        self.assertTrue(runtime['fail_fast']['enabled'])
        # 噪音靠 ignore 规则排掉，这条流没有三字母级别标记，ignore_levels 必须是空的
        self.assertTrue(runtime['stall']['ignore_pattern'])
        self.assertEqual(runtime['stall']['ignore_levels'], [])

    def test_parse_gui_records_keep_whole_line(self):
        text = (_gui('05:30:20,088', 'INFO',
                     "任务 '日常奖励领取-第一次' 的执行信息: {'entry': '任务奖励领取-任务开始层'}")
                + _gui('05:32:04,084', 'ERROR', "任务 '日常奖励领取-第一次' 执行失败")
                + 'Traceback (most recent call last):\n')
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'gui.log').write_text(text, encoding='utf-8')
            result = log_rules.probe('maa', tmp)

        self.assertEqual(result['log_format'], 'maa')
        self.assertEqual(result['records'], 2)
        self.assertEqual(result['level_counts'], {'INFO': 1, 'ERROR': 1})
        hits = {item['id']: item['hits'] for item in result['rules']}
        self.assertEqual(hits['task.failed'], 1)
        # 样例保留整行原文：运行时喂给 LogRuleMonitor 的就是这一行
        sample = next(item for item in result['rules'] if item['id'] == 'task.failed')['samples'][0]
        self.assertIn('[ERROR][task_flow.py][L1211][run_tasks_flow]', sample['text'])
        self.assertEqual(sample['level'], 'ERROR')

    def test_stall_counts_gui_lines_and_skips_noise(self):
        noisy = ''.join(
            _gui(f'05:00:{index:02d},000', 'DEBUG',
                 '[LogImage] Got frame: 1280x720, ndim=3, dtype=uint8',
                 source='logoutput_widget.py', line=804, func='_try_capture_cached_image_bytes')
            for index in range(60))
        repeated = ''.join(_gui(f'05:01:{index:02d},000', 'INFO', '同一行卡住不动')
                           for index in range(45))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'gui.log').write_text(noisy + repeated, encoding='utf-8')
            result = log_rules.probe('maa', tmp)

        # 60 条截图帧被 ignore 规则排掉，只剩那 45 行重复（阈值 40）
        self.assertTrue(result['stall']['triggered'])
        self.assertGreaterEqual(result['stall']['max_repeats'], 40)
        self.assertIn('同一行卡住不动', result['stall']['key'])

    def test_array_dump_rows_do_not_trip_stall(self):
        """截图数组续行归一化后全是同一行，必须被 ignore 规则排掉。"""
        rows = ''.join(f'  [{180 + index % 20} 133  74]\n' for index in range(80))
        text = (_gui('05:00:01,000', 'DEBUG', 'Setting Future result: [[[189 133  74]')
                + rows)
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'gui.log').write_text(text, encoding='utf-8')
            result = log_rules.probe('maa', tmp)

        self.assertFalse(result['stall']['triggered'])


class ProbeOneDragonTest(unittest.TestCase):
    """一条龙排版：记录头解析、应用段切分、子指令重试放行。"""

    def test_zzz_profile(self):
        profile = log_rules.get_profile('zzz_onedragon')
        self.assertEqual(profile['levels'], {'fatal': 5, 'task': 2, 'warn': 0, 'ignore': 12})
        self.assertEqual(profile['probe']['include'], ['log.txt*'])
        # 应用边界行切段，段名给人看，正则是给机器看的
        self.assertIn('执行应用 -> 执行应用', profile['loop']['segment_start'])
        self.assertEqual(profile['loop']['segment_label'], '「应用切换行」')
        self.assertEqual(profile['loop']['progress_pattern'], '')

    def test_parse_one_dragon_records(self):
        text = (_od('05:12:43.151', 'INFO', '已保存账号补丁已生效', 'saved_account_patch.py')
                + _od('05:17:22.676', 'ERROR',
                      '指令[ 等待大世界画面 ] 执行失败 返回状态 未到达大世界'))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'log.txt').write_text(text, encoding='utf-8')
            result = log_rules.probe('zzz_onedragon', tmp)

        self.assertEqual(result['log_format'], 'one_dragon')
        self.assertEqual(result['records'], 2)
        self.assertEqual(result['level_counts'], {'INFO': 1, 'ERROR': 1})
        # 来源文件名和行号不进消息，否则规则的 match 对不上
        sample = next(item for item in result['rules']
                      if item['id'] == 'task.wait-world-noise')['samples'][0]
        self.assertEqual(sample['text'], '指令[ 等待大世界画面 ] 执行失败 返回状态 未到达大世界')
        self.assertEqual(sample['level'], 'ERROR')

    def test_app_failure_is_registered_not_fatal(self):
        """应用级失败只登记（ignore），终止条件只留整轮中止。"""
        text = (_od('05:20:26.673', 'ERROR', '指令[ 兑换以太电池 ] 执行失败 返回状态 合成素材不足')
                + _od('05:17:22.676', 'ERROR',
                      '指令[ 等待大世界画面 ] 执行失败 返回状态 未到达大世界'))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'log.txt').write_text(text, encoding='utf-8')
            result = log_rules.probe('zzz_onedragon', tmp)

        hits = {item['id']: item for item in result['rules']}
        self.assertEqual(hits['task.no-material']['hits'], 1)
        self.assertEqual(hits['task.no-material']['level'], 'ignore')
        self.assertEqual(hits['task.wait-world-noise']['hits'], 1)
        # 两条都不该进终止规则
        self.assertEqual(result['hit_rules']['fatal'], 0)
        self.assertEqual(result['hit_rules']['task'], 0)

    def test_runtime_lets_sub_command_failure_pass(self):
        """运行时：子指令重试放行，整轮中止才终止。"""
        from script_chainer.services.script_rules import LogRuleMonitor

        runtime = log_rules.runtime_rules('zzz_onedragon')
        fail_fast = runtime['fail_fast']
        self.assertTrue(fail_fast['enabled'])

        from script_chainer.services.script_rules import parse_fail_fast
        monitor = LogRuleMonitor(
            fail_fast=parse_fail_fast({
                'enabled': True,
                'action': 'stop_task',
                'grace_seconds': 5,
                'error_patterns': fail_fast['error_patterns'],
                'ignore_patterns': fail_fast['ignore_patterns'],
            }),
        )
        # 21 次正常的加载等待子指令失败 —— 全部放行
        for index in range(21):
            monitor.feed('[05:17:22.676] [operation.py 702] [ERROR]: '
                         '指令[ 等待大世界画面 ] 执行失败 返回状态 未到达大世界', now=1000 + index)
        self.assertIsNone(monitor.check(now=1100))

        monitor.feed('[05:30:00.000] [operation.py 702] [ERROR]: 指令[ 一条龙 ] 执行失败 返回状态 异常',
                     now=2000)
        violation = monitor.check(now=2010)
        self.assertIsNotNone(violation)
        self.assertEqual(violation.reason, 'task_error')

    def test_app_segment_loop(self):
        """同一个应用在少数几步之间来回刷 = 卡死。"""
        lines = [_od('05:00:00.000', 'INFO', APP_BOUND.format('下一个'))]
        for index in range(60):
            lines.append(_od(f'05:00:{index:02d}.000', 'INFO',
                             '指令[ 情报板 ] 节点 加载自动战斗指令 -> 等待战斗画面加载 返回状态 未找到 按键-交互'))
        lines.append(_od('05:09:00.000', 'INFO', APP_BOUND.format('全部结束')))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'log.txt').write_text(''.join(lines), encoding='utf-8')
            result = log_rules.probe('zzz_onedragon', tmp)

        loop = result['loop']
        self.assertEqual(loop['segments'], 1)
        self.assertTrue(loop['triggered'])
        self.assertEqual(loop['max_run']['state'], '加载自动战斗指令 -> 等待战斗画面加载')
        self.assertEqual(loop['max_run']['count'], 60)
        self.assertFalse(result['stall']['triggered'])

    def test_normal_app_not_flagged(self):
        """正常应用：步进不少但流转也多，连续重复短。"""
        steps = ['检测游戏窗口 -> 初始化加载', '初始化加载 -> 寻找委托', '寻找委托 -> 接取委托',
                 '接取委托 -> 下一步', '下一步 -> 选择预备编队', '选择预备编队 -> 点击出战']
        lines = [_od('05:00:00.000', 'INFO', APP_BOUND.format('下一个'))]
        for round_index in range(5):
            for index, step in enumerate(steps):
                lines.append(_od(f'05:0{round_index}:{index:02d}.000', 'INFO',
                                 f'指令[ 情报板 ] 节点 {step} 返回状态 成功'))
        lines.append(_od('05:09:00.000', 'INFO', APP_BOUND.format('全部结束')))
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'log.txt').write_text(''.join(lines), encoding='utf-8')
            result = log_rules.probe('zzz_onedragon', tmp)

        loop = result['loop']
        self.assertEqual(loop['iterations'], 30)
        self.assertFalse(loop['triggered'])

    def test_segment_closed_by_next_boundary(self):
        """相邻段由下一条边界行隐式收尾，只有最后一段才算未完成。"""
        lines = [
            _od('05:00:00.000', 'INFO', APP_BOUND.format('下一个')),
            _od('05:00:01.000', 'INFO', '指令[ 邮件 ] 节点 检测游戏窗口 返回状态 成功'),
            _od('05:00:05.000', 'INFO', APP_BOUND.format('下一个')),
            _od('05:00:06.000', 'INFO', '指令[ 咖啡店 ] 节点 检测游戏窗口 返回状态 成功'),
            _od('05:00:09.000', 'INFO', APP_BOUND.format('全部结束')),
        ]
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'log.txt').write_text(''.join(lines), encoding='utf-8')
            result = log_rules.probe('zzz_onedragon', tmp)

        loop = result['loop']
        self.assertEqual(loop['segments'], 2)
        self.assertEqual(loop['incomplete'], 0)
        # 第一段的结束时间落在下一条边界行上，而不是空着
        self.assertEqual(loop['worst']['to'], '05:00:05.000')


class StallLevelFilterTest(unittest.TestCase):
    """运行时按级别排除噪音：DBG/TRC 不计入重复统计。"""

    def test_runtime_ignores_levels(self):
        from script_chainer.services.script_rules import LogRuleMonitor, parse_stall

        rule = parse_stall({'window_minutes': 3, 'min_repeats': 3, 'ignore_levels': ['DBG', 'TRC']})
        self.assertEqual(rule.ignore_levels, frozenset({'DBG', 'TRC'}))

        monitor = LogRuleMonitor(stall=rule)
        for index in range(10):
            monitor.feed(f'[2026-11-26 05:00:0{index}.000][DBG][Px1][Tx2][f.cpp][L1][fn] sleep', now=1000 + index)
        self.assertIsNone(monitor.check(now=1100))

        for index in range(10):
            monitor.feed(f'[2026-11-26 05:10:0{index}.000][INF][Px1][Tx2][f.cpp][L1][fn] sleep', now=2000 + index)
        violation = monitor.check(now=2200)
        self.assertIsNotNone(violation)
        self.assertEqual(violation.reason, 'stall')


class LoopMonitorTest(unittest.TestCase):
    """运行时段状态机：与试跑同口径，命中后走宽限期再终止。"""

    def _monitor(self, **kwargs) -> LogRuleMonitor:
        config = dict(
            enabled=True,
            segment_start=re.compile('task start:'),
            segment_end=re.compile('task end:'),
            step_pattern=re.compile(r'name":"([^"]+)"'),
            min_iterations=20,
            max_progress=2,
            same_state_repeats=999,
            grace_seconds=10,
        )
        config.update(kwargs)
        return LogRuleMonitor(loop=LoopRule(**config))

    @staticmethod
    def _step(state: str) -> str:
        return f'[msg=Node.PipelineNode.Starting] [details={{"name":"{state}","task_id":1}}]'

    def test_triggers_without_segment_end(self):
        """段永远不结束也能判：进展量不会倒退，不必等结束行。"""
        monitor = self._monitor()
        monitor.feed('task start: [entry=家园远征]', now=0)
        for index in range(20):
            monitor.feed(self._step(f'节点{index % 2}'), now=index + 1)

        self.assertIsNone(monitor.check(now=25))
        violation = monitor.check(now=31)
        self.assertIsNotNone(violation)
        self.assertEqual(violation.reason, 'loop')
        self.assertIn('20 次步进只有 2 步推进', violation.summary)

    def test_segment_end_cancels_pending(self):
        """命中后段正常结束，说明自己走出来了，不该杀。"""
        monitor = self._monitor()
        monitor.feed('task start:', now=0)
        for index in range(20):
            monitor.feed(self._step(f'节点{index % 2}'), now=index + 1)
        self.assertIsNotNone(monitor.check(now=31))

        monitor.feed('task end: [ret=true]', now=32)
        self.assertIsNone(monitor.check(now=99))

    def test_progress_event_cancels_pending(self):
        """pattern 口径下出现足够推进就撤销判定。"""
        monitor = self._monitor(progress_pattern=re.compile('状态转换成功'))
        monitor.feed('task start:', now=0)
        for index in range(20):
            monitor.feed(self._step('同一节点'), now=index + 1)

        for index in range(3):
            monitor.feed('状态转换成功', now=25 + index)
        self.assertIsNone(monitor.check(now=99))

    def test_normal_segment_not_triggered(self):
        """20 步走过 6 个不同节点，是正常推进。"""
        monitor = self._monitor()
        monitor.feed('task start:', now=0)
        for index in range(20):
            monitor.feed(self._step(f'节点{index % 6}'), now=index + 1)
        self.assertIsNone(monitor.check(now=99))

    def test_same_state_streak_triggers_first(self):
        """连续停在同一节点，不用等迭代数达标。"""
        monitor = self._monitor(min_iterations=500, same_state_repeats=12)
        monitor.feed('task start:', now=0)
        for index in range(12):
            monitor.feed(self._step('体力不足提示'), now=index + 1)

        violation = monitor.check(now=30)
        self.assertIsNotNone(violation)
        self.assertIn('连续 12 次停在「体力不足提示」', violation.summary)

    def test_parse_loop_requires_runtime_flag(self):
        raw = {
            'enabled': True,
            'segment_start': 'task start:',
            'step_pattern': r'name":"([^"]+)"',
        }
        self.assertFalse(parse_loop(raw).enabled)
        raw['runtime'] = True
        self.assertTrue(parse_loop(raw).enabled)

    def test_parse_loop_requires_step_pattern(self):
        raw = {'runtime': True, 'segment_start': 'task start:', 'min_iterations': 30}
        rule = parse_loop(raw)
        self.assertFalse(rule.enabled)
        self.assertEqual(rule.min_iterations, 30)


class ProbeTest(unittest.TestCase):
    """试跑：命中统计、打转与状态机轮转判定。"""

    def test_probe_detects_error_and_stall(self):
        lines = [_record('00:00:01.000', 'ERR', '识别状态时出错：模拟键鼠消息发送失败！常见原因：1.你未以管理员权限运行程序')]
        # 连续 20 秒每秒重试同一行 → 触发 stall（阈值 18）
        for second in range(2, 22):
            lines.append(_record(f'00:00:{second:02d}.000', 'WRN',
                                 f'第 {second} 次尝试未识别到当前状态，1秒后重试...'))

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'demo.log').write_text(''.join(lines), encoding='utf-8')
            result = log_rules.probe('bettergi', tmp)

        self.assertEqual(result['files'], 1)
        self.assertEqual(result['records'], 21)

        hits = {item['id']: item['hits'] for item in result['rules']}
        self.assertEqual(hits['env.input-blocked'], 1)
        # 「第 N 次」被数字归一化后应算成同一行
        self.assertTrue(result['stall']['triggered'])
        self.assertGreaterEqual(result['stall']['max_repeats'], 18)

        # 错误规则的样例要带时间，方便回日志定位
        sample = next(item for item in result['rules'] if item['id'] == 'env.input-blocked')['samples'][0]
        self.assertEqual(sample['time'], '00:00:01.000')
        self.assertEqual(sample['level'], 'ERR')

        # 试跑口径：任务级错误会登记，但默认不终止
        self.assertTrue(result['fail_fast']['triggered'])
        self.assertEqual(result['fail_fast']['action'], 'report')
        self.assertGreaterEqual(result['fail_fast']['rules'], 1)

    def test_probe_detects_state_loop(self):
        body = [_record('00:00:01.000', 'INF', '========== 状态机启动，目标状态："MainWorld" ==========')]
        for index in range(10):
            body.append(_record(f'00:00:{index + 2:02d}.000', 'DBG',
                                f'状态机迭代 {index}，当前状态：DomainEntrance'))
        body.append(_record('00:00:20.000', 'INF', '========== 状态机完成，到达目标状态：MainWorld =========='))

        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, 'loop.log').write_text(''.join(body), encoding='utf-8')
            result = log_rules.probe('bettergi', tmp)

        loop = result['loop']
        self.assertEqual(loop['segments'], 1)
        self.assertEqual(loop['iterations'], 10)
        # 10 次迭代 0 次转换 → 判为原地轮转
        self.assertTrue(loop['triggered'])
        self.assertEqual(loop['same_state'][0]['state'], 'DomainEntrance')
        self.assertEqual(loop['same_state'][0]['count'], 10)

    def test_probe_rejects_empty_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(log_rules.RuleFileError):
                log_rules.probe('bettergi', tmp)


class FailFastActionTest(unittest.TestCase):
    """任务级错误的动作：默认只登记，显式 stop_task 才终止。"""

    LINE = "[2026-01-01 00:00:01.000] [task_flow.py 88] [ERROR]: 任务 '清体力' 执行失败"

    def _rules(self, **kwargs):
        from script_chainer.services.script_rules import parse_fail_fast

        return parse_fail_fast({
            'enabled': True,
            'grace_seconds': 0,
            'error_patterns': [r"任务 '[^']{1,40}' 执行失败"],
            **kwargs,
        })

    def test_default_is_report(self):
        rule = self._rules()
        self.assertEqual(rule.action, 'report')
        self.assertFalse(rule.stops)

    def test_legacy_stop_flag(self):
        self.assertEqual(self._rules(stop=True).action, 'stop_task')
        self.assertEqual(self._rules(action='stop_task').action, 'stop_task')
        # 非法动作回落默认值，不能悄悄变成终止
        self.assertEqual(self._rules(action='blow-up').action, 'report')

    def test_report_registers_once(self):
        monitor = LogRuleMonitor(fail_fast=self._rules())
        monitor.feed(self.LINE, now=0.0)
        self.assertIsNone(monitor.check(now=5.0))
        notices = monitor.drain_notices()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].reason, 'task_error')
        self.assertIn('执行失败', notices[0].summary)
        # 下一轮轮询不重复登记
        monitor.check(now=6.0)
        self.assertEqual(monitor.drain_notices(), [])

    def test_grace_holds_before_register(self):
        monitor = LogRuleMonitor(fail_fast=self._rules(grace_seconds=30))
        monitor.feed(self.LINE, now=0.0)
        self.assertIsNone(monitor.check(now=1.0))
        self.assertEqual(monitor.notices, [])

    def test_stop_task_still_terminates(self):
        monitor = LogRuleMonitor(fail_fast=self._rules(action='stop_task'))
        monitor.feed(self.LINE, now=0.0)
        violation = monitor.check(now=5.0)
        self.assertIsNotNone(violation)
        self.assertEqual(violation.reason, 'task_error')


class BuiltinFatalPatternTest(unittest.TestCase):
    """MAA 权限不足 / 任务流异常：配置漏写也要能快速终止。"""

    ADMIN_LINE = ('[2026-11-30 04:28:54,221][ERROR][task_flow.py][L2214][connect_device]'
                  ' | 此控制器需要管理员权限运行')
    FLOW_LINE = 'app.core.runner.task_flow.TaskFlowExecutionError: 此控制器需要管理员权限运行'
    CONNECT_LINE = ('[2026-11-30 04:28:54,853][DEBUG][notice.py][L1062][send_notice]'
                    ' | 发送通知 WHEN_CONNECT_FAILED (3): 设备连接失败')

    def _rules(self, **kwargs):
        from script_chainer.services.script_rules import parse_fail_fast

        return parse_fail_fast({
            'enabled': True,
            'action': 'stop_task',
            'grace_seconds': 0,
            'error_patterns': ['任务超时'],
            **kwargs,
        })

    def _stops(self, line, **kwargs):
        monitor = LogRuleMonitor(fail_fast=self._rules(**kwargs))
        monitor.feed(line, now=0.0)
        return monitor.check(now=1.0) is not None

    def test_admin_permission_error_stops(self):
        self.assertTrue(self._stops(self.ADMIN_LINE))

    def test_task_flow_error_stops(self):
        self.assertTrue(self._stops(self.FLOW_LINE))

    def test_connect_failure_via_user_pattern(self):
        rules = self._rules(error_patterns=['设备连接失败'])
        monitor = LogRuleMonitor(fail_fast=rules)
        monitor.feed(self.CONNECT_LINE, now=0.0)
        self.assertIsNotNone(monitor.check(now=1.0))

    def test_ignore_pattern_can_exempt(self):
        self.assertFalse(self._stops(self.ADMIN_LINE, ignore_patterns=['管理员权限']))

    def test_no_user_patterns_keeps_rule_disabled(self):
        from script_chainer.services.script_rules import parse_fail_fast

        rule = parse_fail_fast({'enabled': True, 'action': 'stop_task'})
        # 内置致命模式不单独把规则打开：用户没配 error_patterns 就是不启用
        self.assertFalse(rule.enabled)

    def test_warn_patterns_alone_enable_rule(self):
        from script_chainer.services.script_rules import parse_fail_fast

        rule = parse_fail_fast({'enabled': True, 'warn_patterns': ['执行脚本时发生异常']})
        self.assertTrue(rule.enabled)
        self.assertEqual(len(rule.warn_patterns), 1)
        # 警告正则不进入 error_patterns（只剩两条内置致命模式）
        self.assertEqual(len(rule.error_patterns), 2)
        self.assertFalse(any(p.search('执行脚本时发生异常') for p in rule.error_patterns))


class WarnPatternTest(unittest.TestCase):
    """warn_patterns：命中只登记警告，不判失败也不触发重跑。"""

    WARN_LINE = '[05:52:33 DBG] 执行脚本时发生异常'
    ERROR_LINE = '[05:52:40 WRN] 未能返回主界面'

    def _rule(self, **kwargs):
        from script_chainer.services.script_rules import parse_fail_fast

        return parse_fail_fast({
            'enabled': True,
            'action': 'stop_task',
            'grace_seconds': 45,
            'error_patterns': ['未能返回主界面'],
            'warn_patterns': ['执行脚本时发生异常'],
            **kwargs,
        })

    def test_warn_line_does_not_fail_even_with_stop_task(self):
        monitor = LogRuleMonitor(fail_fast=self._rule())
        monitor.feed(self.WARN_LINE, now=0.0)
        self.assertIsNone(monitor.check(now=1000.0))
        notices = monitor.drain_notices()
        self.assertEqual(len(notices), 1)
        self.assertEqual(notices[0].reason, 'warning')
        self.assertIn('仅登记，不判失败', notices[0].text)
        # 不进 first_error，避免被当成 error_summary
        self.assertEqual(monitor.first_error, '')

    def test_repeated_warn_registers_once(self):
        monitor = LogRuleMonitor(fail_fast=self._rule())
        monitor.feed(self.WARN_LINE, now=0.0)
        monitor.feed(self.WARN_LINE, now=1.0)
        monitor.feed(self.WARN_LINE, now=2.0)
        self.assertEqual(len(monitor.drain_notices()), 1)
        self.assertEqual(monitor.drain_notices(), [])

    def test_real_error_still_fails(self):
        monitor = LogRuleMonitor(fail_fast=self._rule())
        monitor.feed(self.WARN_LINE, now=0.0)
        monitor.feed(self.ERROR_LINE, now=1.0)
        violation = monitor.check(now=100.0)
        self.assertIsNotNone(violation)
        self.assertEqual(violation.reason, 'task_error')
        self.assertIn('未能返回主界面', violation.summary)

    def test_ignore_wins_over_warn(self):
        rule = self._rule(ignore_patterns=['执行脚本时发生异常'])
        monitor = LogRuleMonitor(fail_fast=rule)
        monitor.feed(self.WARN_LINE, now=0.0)
        self.assertIsNone(monitor.check(now=1000.0))
        self.assertEqual(monitor.drain_notices(), [])


class BettergiCollectNoiseTest(unittest.TestCase):
    """采集路线的高频回显不能被 stall 当成打转。"""

    def test_stall_ignore_covers_collect_echo(self):
        stall = log_rules.runtime_rules('bettergi')['stall']
        pattern = stall['ignore_pattern']
        for line in (
            '[05:36:02 INF] 交互或拾取：妖精绿艾',
            '[05:36:04 INF] 交互或拾取：调查',
            '[05:41:18 INF] 未识别到具体路径，取上次点位',
            '[05:41:18 DBG] 小地图位置定位失败，且当前不是主界面，进入异常处理',
        ):
            self.assertTrue(re.search(pattern, line), line)
        # 真打转行仍要计数
        self.assertFalse(re.search(pattern, '[05:41:18 INF] 第 3 次尝试未识别到当前状态，1秒后重试...'))

    def test_stall_no_longer_fires_on_collect_echo(self):
        from script_chainer.services.script_rules import parse_stall

        stall = log_rules.runtime_rules('bettergi')['stall']
        rule = parse_stall(stall)
        monitor = LogRuleMonitor(stall=rule)
        for i in range(60):
            line = ('交互或拾取：妖精绿艾' if i % 2 else '未识别到具体路径，取上次点位')
            monitor.feed(f'[05:36:{i % 60:02d} INF] {line}', now=1000.0 + i)
        self.assertIsNone(monitor.check(now=1000.0 + 60 + stall['grace_seconds'] + 1))


class BettergiBattleCheckNoiseTest(unittest.TestCase):
    """战斗中的编队界面检查回显不能被 stall 当成打转。"""

    def test_stall_ignore_covers_battle_check_echo(self):
        stall = log_rules.runtime_rules('bettergi')['stall']
        pattern = stall['ignore_pattern']
        for line in (
            '[05:22:42 INF] 打开编队界面检查战斗是否结束',
            '[05:22:42 INF] 派蒙头像可见，提前跳出战斗结束检查',
            '[05:23:03 INF] 识别到战斗结束',
        ):
            self.assertTrue(re.search(pattern, line), line)
        # 真打转行仍要计数
        self.assertFalse(re.search(pattern, '[05:41:18 INF] 未识别到具体路径，第 3 次重试'))

    def test_stall_no_longer_fires_on_battle_check_echo(self):
        from script_chainer.services.script_rules import parse_stall

        stall = log_rules.runtime_rules('bettergi')['stall']
        rule = parse_stall(stall)
        monitor = LogRuleMonitor(stall=rule)
        for i in range(30):
            monitor.feed(f'[05:22:{i % 60:02d} INF] 打开编队界面检查战斗是否结束', now=1000.0 + i * 2)
            monitor.feed(f'[05:22:{i % 60:02d} INF] 派蒙头像可见，提前跳出战斗结束检查',
                         now=1000.0 + i * 2 + 1)
        self.assertIsNone(monitor.check(now=1000.0 + 62 + stall['grace_seconds'] + 1))


class RuleProfileWarnLevelTest(unittest.TestCase):
    """规则集文件里的 warn 级别可被校验并汇总到 warn_patterns。"""

    def test_warn_level_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / '__test_warn_level__.yml'
            src.write_text(
                'id: __test_warn_level__\n'
                'name: 警告级别规则\n'
                "games: ['YuanShen.exe']\n"
                'rules:\n'
                '  - id: exc\n'
                '    match: 执行脚本时发生异常\n'
                '    level: warn\n'
                '  - id: bad\n'
                '    match: 未能返回主界面\n'
                '    level: task\n',
                encoding='utf-8',
            )
            with mock.patch.object(log_rules, 'rules_dir', return_value=Path(tmp)):
                profile = log_rules.get_profile('__test_warn_level__')
                self.assertEqual(profile['levels'], {'fatal': 0, 'task': 1, 'warn': 1, 'ignore': 0})
                exc = next(r for r in profile['rules'] if r['id'] == 'exc')
                self.assertEqual(exc['level'], 'warn')
                self.assertEqual(exc['action'], 'warn')
                self.assertEqual(exc['level_label'], '仅警告')
                runtime = log_rules.runtime_rules('__test_warn_level__')
                self.assertEqual(runtime['fail_fast']['warn_patterns'], ['执行脚本时发生异常'])
                self.assertEqual(runtime['fail_fast']['error_patterns'], ['未能返回主界面'])

    def test_invalid_level_still_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / '__test_bad_level__.yml'
            src.write_text(
                'id: __test_bad_level__\n'
                'name: 非法级别\n'
                'rules:\n'
                '  - id: x\n'
                '    match: x\n'
                '    level: warning\n',
                encoding='utf-8',
            )
            with mock.patch.object(log_rules, 'rules_dir', return_value=Path(tmp)):
                with self.assertRaises(log_rules.RuleFileError):
                    log_rules.get_profile('__test_bad_level__')


if __name__ == '__main__':
    unittest.main()
