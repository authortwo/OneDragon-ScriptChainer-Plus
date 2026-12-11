"""阶段 0 只读验证：任务分段、映射与跳过模拟。"""

import json
import re
import tempfile
import unittest
from pathlib import Path

from script_chainer.services.resume_parser import day_of_file, parse_runs
from script_chainer.services.resume_probe import (
    STATUS_FAILED,
    STATUS_SUCCESS,
    STATUS_UNKNOWN,
    TaskTable,
    judge_run,
    load_task_table,
    simulate,
)

FILE = 'better-genshin-impact20261211.log'
NEXT_FILE = 'better-genshin-impact20261212.log'

ERRORS = [re.compile('执行失败[：:]')]


def _records(messages: list[str], file: str = FILE) -> list[dict]:
    return [
        {'file': file, 'time': '04:00:00.000', 'level': 'INF', 'lines': [message], 'fmt': 'bettergi'}
        for message in messages
    ]


def _run(bodies: list[list[str]], total: int, *, close: bool = True, file: str = FILE,
         group: str = ''):
    """拼一次运行：每个任务段一段正文，close=False 时最后一段不收尾。"""
    messages = [
        '参数指定的一条龙配置：linr',
        '启用一条龙配置：linr',
        f'启用任务总数量: {total}',
        f'启用一条龙任务的数量: {total}',
    ]
    if group:
        messages.append(f'配置组 "{group}" 加载完成，共1个脚本，开始执行')
    for body in bodies:
        messages.append('→ "任务启动！"')
        messages.extend(body)
        if close:
            messages.append('→ "任务结束"')
    if close:
        messages += [
            '→ "任务启动！"',
            '一条龙结束汇总："浓缩树脂 3"',
            '一条龙和配置组任务结束',
            '→ "任务结束"',
        ]
    return parse_runs(_records(messages, file))[0]


def _table(names: dict[str, str], enabled: list[str] | None = None) -> TaskTable:
    enabled = list(names) if enabled is None else enabled
    return TaskTable(
        path=Path('linr.json'),
        name='linr',
        order=list(names),
        definitions=names,
        enabled={task_id: task_id in enabled for task_id in names},
    )


class ParseRunsTest(unittest.TestCase):

    def test_splits_segments_and_excludes_summary(self) -> None:
        run = _run([['切换账号完成'], ['邮件："全部领取"']], total=2)
        self.assertEqual(run.config_name, 'linr')
        self.assertEqual(run.enabled_total, 2)
        self.assertTrue(run.all_done)
        self.assertEqual(len(run.segments), 3)
        self.assertEqual(len(run.task_segments()), 2)
        self.assertTrue(run.segments[-1].is_summary)

    def test_group_load_line_attaches_to_next_segment(self) -> None:
        messages = [
            '参数指定的一条龙配置：linr',
            '启用任务总数量: 1',
            '配置组 "切换linr" 加载完成，共1个脚本，开始执行',
            '→ "任务启动！"',
            '切换账号完成',
            '→ "任务结束"',
        ]
        run = parse_runs(_records(messages))[0]
        self.assertEqual(run.segments[0].groups, ['切换linr'])

    def test_unclosed_segment_when_process_is_killed(self) -> None:
        run = _run([['邮件："全部领取"']], total=1, close=False)
        self.assertFalse(run.all_done)
        self.assertFalse(run.segments[0].closed)


class JudgeRunTest(unittest.TestCase):

    def test_maps_segments_to_enabled_order(self) -> None:
        run = _run([['切换账号完成'], ['邮件："全部领取"']], total=2, group='切换linr')
        table = _table({'a': '切换linr', 'b': '领取邮件'})
        verdicts = judge_run(run, table, ERRORS, [])
        self.assertEqual([verdict.task_name for verdict in verdicts], ['切换linr', '领取邮件'])
        self.assertEqual([verdict.status for verdict in verdicts], [STATUS_SUCCESS, STATUS_SUCCESS])
        self.assertEqual([verdict.confidence for verdict in verdicts], ['high', 'high'])

    def test_group_task_without_load_line_stays_order_only(self) -> None:
        run = _run([['切换账号完成'], ['邮件："全部领取"']], total=2)
        table = _table({'a': '切换linr', 'b': '领取邮件'})
        verdicts = judge_run(run, table, ERRORS, [])
        self.assertEqual(verdicts[0].confidence, 'order')

    def test_error_pattern_marks_task_failed(self) -> None:
        run = _run([['切换账号完成'], ['自动地脉花执行失败:连续战斗失败5次，任务终止']], total=2)
        table = _table({'a': '切换linr', 'b': '自动地脉花'})
        verdicts = judge_run(run, table, ERRORS, [])
        self.assertEqual(verdicts[1].status, STATUS_FAILED)
        self.assertIn('自动地脉花执行失败', verdicts[1].error_hits[0])

    def test_ignore_pattern_suppresses_failure(self) -> None:
        run = _run([['切换账号完成'], [
            '开始导航到地脉花奖励，尝试 1/3',
            '自动地脉花执行失败:连续战斗失败5次，任务终止',
        ]], total=2)
        table = _table({'a': '切换linr', 'b': '自动地脉花'})
        verdicts = judge_run(run, table, ERRORS, [re.compile('连续战斗失败')])
        self.assertEqual(verdicts[1].status, STATUS_SUCCESS)

    def test_noop_leyline_segment_is_not_confirmed(self) -> None:
        """真机复现：一朵花没打，只反复报「未找到对应的地脉花策略」，不能算确认成功。"""
        run = _run([['未找到对应的地脉花策略'], ['未找到对应的地脉花策略']], total=1)
        table = _table({'a': '自动地脉花'})
        verdict = judge_run(run, table, ERRORS, [])[0]
        self.assertEqual(verdict.confidence, 'low')
        self.assertEqual(verdict.status, STATUS_UNKNOWN)
        self.assertIn('执行证据', verdict.reason)

    def test_empty_mailbox_counts_as_executed(self) -> None:
        """真机复现：邮箱本来就空，工具打「邮件："没有邮件奖励"」，算做过。"""
        run = _run([['邮件："没有邮件奖励"']], total=1)
        table = _table({'a': '领取邮件'})
        verdict = judge_run(run, table, ERRORS, [])[0]
        self.assertEqual(verdict.confidence, 'high')
        self.assertEqual(verdict.status, STATUS_SUCCESS)

    def test_silent_mail_segment_is_not_confirmed(self) -> None:
        """真机复现：账号刚切完领邮件，5 秒内一行邮件日志都没有，不能算做过。"""
        run = _run([['实时触发器 "自动钓鱼" "停用"']], total=1)
        table = _table({'a': '领取邮件'})
        verdict = judge_run(run, table, ERRORS, [])[0]
        self.assertEqual(verdict.status, STATUS_UNKNOWN)

    def test_resin_nothing_to_craft_counts_as_executed(self) -> None:
        run = _run([['无需合成浓缩树脂']], total=1)
        table = _table({'a': '合成树脂'})
        self.assertEqual(judge_run(run, table, ERRORS, [])[0].status, STATUS_SUCCESS)

    def test_unclosed_segment_is_unknown(self) -> None:
        run = _run([['邮件："全部领取"']], total=1, close=False)
        table = _table({'a': '领取邮件'})
        verdict = judge_run(run, table, ERRORS, [])[0]
        self.assertEqual(verdict.status, STATUS_UNKNOWN)
        self.assertIn('未闭合', verdict.reason)

    def test_enabled_count_mismatch_is_unknown(self) -> None:
        run = _run([['切换账号完成'], ['邮件："全部领取"']], total=2)
        table = _table({'a': '切换linr', 'b': '领取邮件', 'c': '自动地脉花'})
        verdicts = judge_run(run, table, ERRORS, [])
        self.assertEqual([verdict.status for verdict in verdicts], [STATUS_UNKNOWN, STATUS_UNKNOWN])
        self.assertIn('不一致', verdicts[0].reason)

    def test_missing_marker_downgrades_to_unknown(self) -> None:
        run = _run([['前往合成台']], total=1)
        table = _table({'a': '领取邮件'})
        verdict = judge_run(run, table, ERRORS, [])[0]
        self.assertEqual(verdict.confidence, 'low')
        self.assertEqual(verdict.status, STATUS_UNKNOWN)

    def test_extra_segment_beyond_enabled_tasks(self) -> None:
        run = _run([['切换账号完成'], ['邮件："全部领取"']], total=2)
        table = _table({'a': '切换linr'})
        verdicts = judge_run(run, table, ERRORS, [])
        self.assertEqual(verdicts[1].task_id, '')
        self.assertEqual(verdicts[1].status, STATUS_UNKNOWN)


class SimulateTest(unittest.TestCase):

    def test_rerun_reports_wasted_tasks(self) -> None:
        table = _table({'a': '切换linr', 'b': '领取邮件'})
        first = _run([['切换账号完成'], ['邮件："全部领取"']], total=2)
        second = _run([['切换账号完成'], ['邮件："全部领取"']], total=2)
        reports = simulate([first, second], {'linr': table}, ERRORS, [])
        self.assertEqual(reports[0].would_skip, [])
        self.assertEqual(reports[1].would_skip, ['切换linr', '领取邮件'])
        self.assertEqual(reports[1].wasted, ['切换linr', '领取邮件'])

    def test_confirmed_tasks_do_not_cross_days(self) -> None:
        table = _table({'a': '切换linr', 'b': '领取邮件'})
        first = _run([['切换账号完成'], ['邮件："全部领取"']], total=2)
        second = _run([['切换账号完成'], ['邮件："全部领取"']], total=2, file=NEXT_FILE)
        reports = simulate([first, second], {'linr': table}, ERRORS, [])
        self.assertEqual(reports[1].would_skip, [])

    def test_failed_task_is_not_confirmed(self) -> None:
        table = _table({'a': '领取邮件', 'b': '自动地脉花'})
        first = _run([['邮件："全部领取"'], ['自动地脉花执行失败:任务终止']], total=2)
        second = _run([['邮件："全部领取"'], ['未找到对应的地脉花策略']], total=2)
        reports = simulate([first, second], {'linr': table}, ERRORS, [])
        self.assertEqual(reports[1].would_skip, ['领取邮件'])


class TaskTableTest(unittest.TestCase):

    def test_load_task_table_reads_order_definitions_enabled(self) -> None:
        payload = {
            'Name': 'linr',
            'TaskOrder': ['a', 'b'],
            'TaskDefinitions': {'a': '领取邮件', 'b': '自动地脉花'},
            'TaskEnabledList': {'a': True, 'b': False},
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'linr.json'
            path.write_bytes(b'\xef\xbb\xbf' + json.dumps(payload, ensure_ascii=False).encode('utf-8'))
            table = load_task_table(path)
        self.assertEqual(table.name, 'linr')
        self.assertEqual(table.enabled_ids(), ['a'])
        self.assertEqual(table.name_of('b'), '自动地脉花')


class DayOfFileTest(unittest.TestCase):

    def test_extracts_date_from_log_names(self) -> None:
        self.assertEqual(day_of_file('better-genshin-impact20261211.log'), '20261211')
        self.assertEqual(day_of_file('script_chainer_runner.log.2026-12-10'), '20261210')
        self.assertEqual(day_of_file('maafw.log'), '')


if __name__ == '__main__':
    unittest.main()
