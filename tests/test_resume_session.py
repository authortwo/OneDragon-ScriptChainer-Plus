"""失败重跑续跑：副本生成、自检、记账与还原。"""

import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import log_rules, resume, resume_bettergi, resume_maa, resume_probe, run_verdict
from script_chainer.services.resume_ledger import ResumeLedger, period_key

MARKERS = {
    '领取邮件': ['邮件'],
    '合成树脂': ['合成台'],
    '自动地脉花': ['地脉花'],
}

CHAIN = '日常'

RESUME_SPEC = {
    'enabled': True,
    'adapter': 'bettergi_onedragon',
    'period': 'daily',
    'config_dir': 'User/OneDragon',
    'user_config': 'User/config.json',
    'log_dir': 'log',
    'markers': MARKERS,
}


def _tool_config(name: str = 'linr') -> dict:
    return {
        'Name': name,
        'NextTaskId': '',
        'TaskOrder': ['a', 'b', 'c'],
        'TaskDefinitions': {'a': '领取邮件', 'b': '合成树脂', 'c': '自动地脉花'},
        'TaskEnabledList': {'a': True, 'b': True, 'c': True},
        'AutoBossCompletedRunCount': 2,
        'PartyName': '默认队伍',
    }


def _run_messages(copy_name: str, total: int, bodies: list[list[str]], close: bool = True) -> list[str]:
    messages = [
        f'参数指定的一条龙配置：{copy_name}',
        f'启用一条龙配置：{copy_name}',
        f'启用任务总数量: {total}',
    ]
    for body in bodies:
        messages.append('→ "任务启动！"')
        messages.extend(body)
        if close:
            messages.append('→ "任务结束"')
    if close:
        messages += [
            '→ "任务启动！"',
            '一条龙结束汇总："全部完成"',
            '一条龙和配置组任务结束',
            '→ "任务结束"',
        ]
    return messages


def _write_log(path: Path, messages: list[str], mode: str = 'a') -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, mode, encoding='utf-8') as handle:
        for message in messages:
            handle.write('[21:35:26.441] [INF] [Primary] BetterGenshinImpact.OneDragonFlowViewModel\n')
            handle.write(f'{message}\n')


class ResumeSessionTestBase(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tool = self.root / 'tool'
        self.config_dir = self.tool / 'User' / 'OneDragon'
        self.config_dir.mkdir(parents=True)
        self.user_config = self.tool / 'User' / 'config.json'
        self.user_config.write_text(
            json.dumps({'selectedOneDragonFlowConfigName': 'my'}, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )
        self.source = self.config_dir / 'linr.json'
        self.source.write_text(
            json.dumps(_tool_config(), ensure_ascii=False, indent=2), encoding='utf-8'
        )
        self.source_bytes = self.source.read_bytes()
        self.user_bytes = self.user_config.read_bytes()
        # 会话按当天日期拼日志文件名，测试必须落在同一个文件上
        self.log_path = self.tool / 'log' / f'better-genshin-impact{time.strftime("%Y%m%d")}.log'

        self.state_dir = self.root / 'state'
        self.state_dir.mkdir()
        patcher = mock.patch.object(resume_bettergi, '_state_dir', return_value=self.state_dir)
        patcher.start()
        self.addCleanup(patcher.stop)

        self.ledger = ResumeLedger(self.root / 'ledger.json')
        self.period = period_key('daily')

    def _script(self, arguments: str = 'startOneDragon linr', spec: dict | None = None) -> ScriptConfig:
        return ScriptConfig(
            script_path=str(self.tool / 'BetterGI.exe'),
            script_arguments=arguments,
            fail_fast={'error_patterns': ['执行失败[：:]'], 'ignore_patterns': []},
            resume=dict(spec or RESUME_SPEC),
        )

    def _session(self, arguments: str = 'startOneDragon linr', chain: str = CHAIN,
                 spec: dict | None = None):
        return resume.build_session(self._script(arguments, spec), chain, ledger=self.ledger)

    def _copy(self) -> dict:
        return json.loads((self.config_dir / '__sc_resume_linr.json').read_text(encoding='utf-8'))

    def _tool_rewrites_copy(self, **changes) -> None:
        """模拟工具运行期改写副本。"""
        data = self._copy()
        data.update(changes)
        (self.config_dir / '__sc_resume_linr.json').write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8'
        )


class PrepareTest(ResumeSessionTestBase):

    def test_creates_copy_and_points_selected(self) -> None:
        session = self._session()
        prepared = session.prepare()

        self.assertEqual(prepared.error, '')
        self.assertFalse(prepared.nothing_to_run)
        self.assertEqual(prepared.arguments, 'startOneDragon __sc_resume_linr')
        self.assertEqual(prepared.skipped, [])

        copy = self._copy()
        self.assertEqual(copy['Name'], '__sc_resume_linr')
        self.assertEqual(copy['NextTaskId'], '')
        self.assertEqual(copy['AutoBossCompletedRunCount'], 2)
        self.assertEqual(copy['TaskEnabledList'], {'a': True, 'b': True, 'c': True})

        user = json.loads(self.user_config.read_text(encoding='utf-8'))
        self.assertEqual(user['selectedOneDragonFlowConfigName'], '__sc_resume_linr')
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assertTrue((self.state_dir / '__sc_resume_linr.user.json').is_file())

    def test_disables_confirmed_tasks(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', self.period, 'a', '领取邮件')
        prepared = self._session().prepare()

        self.assertEqual(prepared.skipped, ['领取邮件'])
        self.assertEqual(self._copy()['TaskEnabledList'], {'a': False, 'b': True, 'c': True})
        self.assertIn('领取邮件', prepared.notes[0])

    def test_nothing_to_run_when_all_confirmed(self) -> None:
        for task_id, name in (('a', '领取邮件'), ('b', '合成树脂'), ('c', '自动地脉花')):
            self.ledger.confirm(CHAIN, 'linr', self.period, task_id, name)

        prepared = self._session().prepare()

        self.assertTrue(prepared.nothing_to_run)
        self.assertEqual(len(prepared.skipped), 3)
        self.assertFalse((self.config_dir / '__sc_resume_linr.json').exists())
        self.assertEqual(self.user_config.read_bytes(), self.user_bytes)

    def test_rejects_arguments_without_config_name(self) -> None:
        prepared = self._session('startOneDragon').prepare()

        self.assertIn('启动参数不匹配', prepared.error)
        self.assertFalse((self.config_dir / '__sc_resume_linr.json').exists())

    def test_rejects_other_commands(self) -> None:
        prepared = self._session('startGroup my').prepare()

        self.assertIn('启动参数不匹配', prepared.error)

    def test_reports_missing_source_config(self) -> None:
        self.source.unlink()
        prepared = self._session().prepare()

        self.assertIn('找不到工具配置', prepared.error)

    def test_other_chain_does_not_skip(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', self.period, 'a', '领取邮件')

        prepared = self._session(chain='周常').prepare()

        self.assertEqual(prepared.skipped, [])
        self.assertEqual(self._copy()['TaskEnabledList'], {'a': True, 'b': True, 'c': True})

    def test_same_chain_still_shares(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', self.period, 'a', '领取邮件')

        prepared = self._session(chain=CHAIN).prepare()

        self.assertEqual(prepared.skipped, ['领取邮件'])

    def test_never_skip_task_still_runs(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', self.period, 'a', '领取邮件')
        self.ledger.confirm(CHAIN, 'linr', self.period, 'b', '合成树脂')

        prepared = self._session(spec=dict(RESUME_SPEC, never_skip=['领取*'])).prepare()

        self.assertEqual(prepared.skipped, ['合成树脂'])
        self.assertEqual(self._copy()['TaskEnabledList'], {'a': True, 'b': False, 'c': True})
        self.assertTrue(any('不可跳过' in note and '领取邮件' in note for note in prepared.notes))

    def test_never_skip_prevents_nothing_to_run(self) -> None:
        for task_id, name in (('a', '领取邮件'), ('b', '合成树脂'), ('c', '自动地脉花')):
            self.ledger.confirm(CHAIN, 'linr', self.period, task_id, name)

        prepared = self._session(spec=dict(RESUME_SPEC, never_skip=['合成树脂'])).prepare()

        self.assertFalse(prepared.nothing_to_run)
        self.assertEqual(prepared.skipped, ['领取邮件', '自动地脉花'])
        self.assertEqual(self._copy()['TaskEnabledList'], {'a': False, 'b': True, 'c': False})

    def test_never_skip_matches_exact_name(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', self.period, 'a', '领取邮件')

        prepared = self._session(spec=dict(RESUME_SPEC, never_skip=['领取邮件'])).prepare()

        self.assertEqual(prepared.skipped, [])
        self.assertEqual(self._copy()['TaskEnabledList'], {'a': True, 'b': True, 'c': True})

    def test_never_skip_does_not_affect_other_tasks(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', self.period, 'b', '合成树脂')

        prepared = self._session(spec=dict(RESUME_SPEC, never_skip=['切换*'])).prepare()

        self.assertEqual(prepared.skipped, ['合成树脂'])
        self.assertEqual(self._copy()['TaskEnabledList'], {'a': True, 'b': False, 'c': True})


class CheckTest(ResumeSessionTestBase):

    def _prepare(self) -> object:
        session = self._session()
        session.prepare()
        return session

    def test_not_found_aborts(self) -> None:
        session = self._prepare()
        _write_log(self.log_path, [
            '参数指定的一条龙配置：__sc_resume_linr',
            '未找到，请检查。',
            '启用一条龙配置：my',
        ])

        guard = session.check()

        self.assertIsNotNone(guard)
        self.assertEqual(guard.verdict, run_verdict.CONFIG_ERROR)
        self.assertIn('未找到', guard.error_summary)

    def test_wrong_config_name_aborts(self) -> None:
        session = self._prepare()
        _write_log(self.log_path, [
            '参数指定的一条龙配置：__sc_resume_linr',
            '启用一条龙配置：my',
        ])

        guard = session.check()

        self.assertIsNotNone(guard)
        self.assertIn('my', guard.error_summary)

    def test_total_mismatch_aborts(self) -> None:
        session = self._prepare()
        _write_log(self.log_path, [
            '参数指定的一条龙配置：__sc_resume_linr',
            '启用一条龙配置：__sc_resume_linr',
            '启用任务总数量: 5',
        ])

        guard = session.check()

        self.assertIsNotNone(guard)
        self.assertIn('5', guard.error_summary)

    def test_matching_log_passes(self) -> None:
        session = self._prepare()
        _write_log(self.log_path, [
            '参数指定的一条龙配置：__sc_resume_linr',
            '启用一条龙配置：__sc_resume_linr',
            '启用任务总数量: 3',
        ])

        self.assertIsNone(session.check())
        self.assertIsNone(session.check())

    def test_no_log_yet_is_not_an_error(self) -> None:
        session = self._prepare()

        self.assertIsNone(session.check())


class FinishTest(ResumeSessionTestBase):

    def _prepare_with_skip(self):
        self.ledger.confirm(CHAIN, 'linr', self.period, 'a', '领取邮件')
        session = self._session()
        session.prepare()
        return session

    def test_records_confirmed_and_restores(self) -> None:
        session = self._prepare_with_skip()
        _write_log(self.log_path, _run_messages('__sc_resume_linr', 2, [
            ['合成台交互', '合成树脂完成'],
            ['地脉花', '战斗完成'],
        ]))

        notes = session.finish()

        self.assertEqual(
            set(self.ledger.confirmed_ids(CHAIN, 'linr', self.period)), {'a', 'b', 'c'}
        )
        self.assertTrue(any('合成树脂' in note and '自动地脉花' in note for note in notes))
        self.assertEqual(self.user_config.read_bytes(), self.user_bytes)
        self.assertFalse((self.config_dir / '__sc_resume_linr.json').exists())
        self.assertFalse((self.state_dir / '__sc_resume_linr.user.json').exists())
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_failed_segment_is_not_confirmed(self) -> None:
        session = self._prepare_with_skip()
        _write_log(self.log_path, _run_messages('__sc_resume_linr', 2, [
            ['合成台交互', '合成树脂完成'],
            ['地脉花', '自动地脉花执行失败:连续战斗失败5次'],
        ]))

        session.finish()

        self.assertEqual(set(self.ledger.confirmed_ids(CHAIN, 'linr', self.period)), {'a', 'b'})

    def test_unclosed_segment_is_not_confirmed(self) -> None:
        session = self._prepare_with_skip()
        _write_log(self.log_path, [
            '参数指定的一条龙配置：__sc_resume_linr',
            '启用一条龙配置：__sc_resume_linr',
            '启用任务总数量: 2',
            '→ "任务启动！"',
            '合成台交互',
            '→ "任务结束"',
            '→ "任务启动！"',
            '地脉花',
            '战斗完成',
        ])

        session.finish()

        self.assertEqual(set(self.ledger.confirmed_ids(CHAIN, 'linr', self.period)), {'a', 'b'})

    def test_unknown_run_does_not_record(self) -> None:
        session = self._prepare_with_skip()
        _write_log(self.log_path, [
            '参数指定的一条龙配置：__sc_resume_linr',
            '未找到，请检查。',
            '启用一条龙配置：my',
        ])

        notes = session.finish()

        self.assertEqual(set(self.ledger.confirmed_ids(CHAIN, 'linr', self.period)), {'a'})
        self.assertTrue(any('不记账' in note for note in notes))
        self.assertEqual(self.user_config.read_bytes(), self.user_bytes)

    def test_finish_is_idempotent(self) -> None:
        session = self._prepare_with_skip()
        _write_log(self.log_path, _run_messages('__sc_resume_linr', 2, [
            ['合成台交互', '合成树脂完成'],
            ['地脉花', '战斗完成'],
        ]))

        session.finish()
        before = dict(self.ledger.buckets)
        session.finish()

        self.assertEqual(self.ledger.buckets, before)

    def test_restores_when_tool_rewrites_user_config(self) -> None:
        session = self._prepare_with_skip()
        self.user_config.write_text(
            json.dumps({'selectedOneDragonFlowConfigName': 'my', 'extra': 1}),
            encoding='utf-8',
        )

        session.finish()

        self.assertEqual(self.user_config.read_bytes(), self.user_bytes)


class RecoverTest(ResumeSessionTestBase):

    def test_restores_leftover_backup_and_copy(self) -> None:
        (self.state_dir / '__sc_resume_linr.user.json').write_bytes(self.user_bytes)
        (self.config_dir / '__sc_resume_linr.json').write_text('{}', encoding='utf-8')
        self.user_config.write_text(
            json.dumps({'selectedOneDragonFlowConfigName': '__sc_resume_linr'}),
            encoding='utf-8',
        )

        prepared = self._session().prepare()

        self.assertEqual(prepared.error, '')
        # 残留副本被清掉后按本次的账本重新生成
        self.assertEqual(self._copy()['Name'], '__sc_resume_linr')
        # 上次中断留下的副本改成归档，工具写在上面的状态不会跟着丢
        self.assertTrue((self.state_dir / '__sc_resume_linr.copy.json').is_file())
        # 旧备份里的原内容先被还原，随后才重新备份
        self.assertEqual(
            (self.state_dir / '__sc_resume_linr.user.json').read_bytes(), self.user_bytes
        )


class TaskPeriodTest(ResumeSessionTestBase):
    """规则集可以用 resume.tasks 让个别任务按周记账。"""

    SPEC = {**RESUME_SPEC, 'tasks': {'合成树脂': 'weekly'}}

    def test_daily_bucket_does_not_skip_weekly_task(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', period_key('daily'), 'b', '合成树脂')

        prepared = self._session(spec=self.SPEC).prepare()

        self.assertEqual(prepared.skipped, [])

    def test_weekly_task_survives_the_day_change(self) -> None:
        now = time.time()
        self.ledger.confirm(CHAIN, 'linr', period_key('weekly', now), 'b', '合成树脂')
        self.ledger.confirm(CHAIN, 'linr', period_key('daily', now - 86400), 'a', '领取邮件')

        prepared = self._session(spec=self.SPEC).prepare()

        self.assertEqual(prepared.skipped, ['合成树脂'])

    def test_confirms_into_each_task_own_bucket(self) -> None:
        session = self._session(spec=self.SPEC)
        session.prepare()
        _write_log(self.log_path, _run_messages('__sc_resume_linr', 3, [
            ['邮件'],
            ['合成台'],
            ['地脉花'],
        ]))

        session.finish()

        self.assertEqual(self.ledger.confirmed_ids(CHAIN, 'linr', period_key('weekly')), ['b'])
        self.assertEqual(
            set(self.ledger.confirmed_ids(CHAIN, 'linr', period_key('daily'))), {'a', 'c'}
        )


class StateMergeTest(ResumeSessionTestBase):
    """结束时把工具写在副本上的运行期状态合并回原配置。"""

    def _verified(self, spec: dict | None = None):
        session = self._session(spec=spec)
        session.prepare()
        _write_log(self.log_path, [
            '参数指定的一条龙配置：__sc_resume_linr',
            '启用一条龙配置：__sc_resume_linr',
            '启用任务总数量: 3',
        ])
        self.assertIsNone(session.check())
        return session

    def _source(self) -> dict:
        return json.loads(self.source.read_text(encoding='utf-8'))

    def test_merges_runtime_state_back(self) -> None:
        session = self._verified()
        self._tool_rewrites_copy(
            AutoBossCompletedRunCount=5,
            TaskEnabledList={'a': False, 'b': False, 'c': False},
            NextTaskId='b',
            Name='__sc_resume_linr',
            BrandNewField=1,
        )

        notes = session.finish()

        source = self._source()
        self.assertEqual(source['AutoBossCompletedRunCount'], 5)
        self.assertEqual(source['TaskEnabledList'], {'a': True, 'b': True, 'c': True})
        self.assertEqual(source['NextTaskId'], '')
        self.assertEqual(source['Name'], 'linr')
        self.assertNotIn('BrandNewField', source)
        self.assertFalse((self.config_dir / '__sc_resume_linr.json').exists())
        self.assertFalse((self.state_dir / '__sc_resume_linr.copy.json').exists())
        self.assertTrue(any('状态回写' in note for note in notes))

    def test_source_untouched_when_nothing_changed(self) -> None:
        session = self._verified()

        session.finish()

        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        self.assertFalse((self.state_dir / '__sc_resume_linr.copy.json').exists())

    def test_archives_when_source_changed_externally(self) -> None:
        session = self._verified()
        self._tool_rewrites_copy(AutoBossCompletedRunCount=5)
        self.source.write_text(
            json.dumps({**_tool_config(), 'PartyName': '用户改过的队伍'}, ensure_ascii=False, indent=2),
            encoding='utf-8',
        )

        notes = session.finish()

        self.assertEqual(self._source()['AutoBossCompletedRunCount'], 2)
        self.assertEqual(self._source()['PartyName'], '用户改过的队伍')
        self.assertTrue((self.state_dir / '__sc_resume_linr.copy.json').is_file())
        self.assertFalse((self.config_dir / '__sc_resume_linr.json').exists())
        self.assertTrue(any('被改动' in note for note in notes))

    def test_archives_when_self_check_did_not_pass(self) -> None:
        session = self._session()
        session.prepare()
        self._tool_rewrites_copy(AutoBossCompletedRunCount=5)

        session.finish()

        self.assertEqual(self._source()['AutoBossCompletedRunCount'], 2)
        self.assertTrue((self.state_dir / '__sc_resume_linr.copy.json').is_file())

    def test_merge_state_disabled_archives(self) -> None:
        session = self._verified({**RESUME_SPEC, 'merge_state': False})
        self._tool_rewrites_copy(AutoBossCompletedRunCount=5)

        session.finish()

        self.assertEqual(self._source()['AutoBossCompletedRunCount'], 2)
        self.assertTrue((self.state_dir / '__sc_resume_linr.copy.json').is_file())

    def test_state_keys_limits_merged_fields(self) -> None:
        session = self._verified({**RESUME_SPEC, 'state_keys': ['AutoBossCompletedRunCount']})
        self._tool_rewrites_copy(AutoBossCompletedRunCount=5, PartyName='工具改的队伍')

        session.finish()

        self.assertEqual(self._source()['AutoBossCompletedRunCount'], 5)
        self.assertEqual(self._source()['PartyName'], '默认队伍')


class DumpLikeTest(unittest.TestCase):

    def test_keeps_bom_crlf_and_indent(self) -> None:
        sample = b'\xef\xbb\xbf' + '{\r\n    "Name": "linr"\r\n}'.encode('utf-8')

        raw = resume_bettergi._dump_like({'Name': 'my', 'Extra': [1, 2]}, sample)

        self.assertTrue(raw.startswith(b'\xef\xbb\xbf'))
        self.assertIn(b'\r\n    "Name": "my"', raw)
        self.assertFalse(raw.endswith(b'\n'))


class LedgerTest(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / 'ledger.json'
        self.ledger = ResumeLedger(self.path)

    def test_period_key_daily_and_weekly(self) -> None:
        when = 1_796_500_000  # 2025-12-04 前后，跨周与跨日都能区分
        self.assertRegex(period_key('daily', when), r'^\d{8}$')
        self.assertRegex(period_key('weekly', when), r'^\d{4}-W\d{2}$')
        self.assertNotEqual(period_key('daily', when), period_key('daily', when + 86400 * 3))

    def test_survives_reload(self) -> None:
        self.ledger.confirm(CHAIN, 'linr', '20261211', 'a', '领取邮件')
        self.ledger.save()

        reloaded = ResumeLedger(self.path)

        self.assertEqual(reloaded.confirmed_ids(CHAIN, 'linr', '20261211'), ['a'])
        self.assertEqual(reloaded.confirmed_ids(CHAIN, 'linr', '20261212'), [])

    def test_chains_do_not_share_buckets(self) -> None:
        self.ledger.confirm('日常', 'linr', '20261211', 'a', '领取邮件')

        self.assertEqual(self.ledger.confirmed_ids('周常', 'linr', '20261211'), [])
        self.assertEqual(self.ledger.confirmed_ids('日常', 'my', '20261211'), [])

    def test_prunes_expired_entries(self) -> None:
        now = time.time()
        self.ledger.confirm(CHAIN, 'linr', '20261211', 'old', '旧任务', when=now - 30 * 86400)
        self.ledger.confirm(CHAIN, 'linr', '20261211', 'new', '新任务', when=now)

        self.ledger.save()
        reloaded = ResumeLedger(self.path)

        self.assertEqual(reloaded.confirmed_ids(CHAIN, 'linr', '20261211'), ['new'])

    def test_broken_file_is_treated_as_empty(self) -> None:
        self.path.write_text('{ 坏文件', encoding='utf-8')

        ledger = ResumeLedger(self.path)

        self.assertEqual(ledger.buckets, {})


class TailReadTest(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / 'run.log'

    def test_reads_only_new_records(self) -> None:
        _write_log(self.path, ['第一条'], mode='w')
        offset = self.path.stat().st_size
        _write_log(self.path, ['第二条'])

        records, size = log_rules.load_records_tail(str(self.path), offset)

        self.assertEqual(size, self.path.stat().st_size)
        self.assertEqual([record['lines'] for record in records], [['第二条']])

    def test_missing_file_returns_nothing(self) -> None:
        records, size = log_rules.load_records_tail(str(self.path), 0)

        self.assertEqual((records, size), ([], 0))

    def test_truncated_file_restarts_from_beginning(self) -> None:
        _write_log(self.path, ['第一条'], mode='w')

        records, _size = log_rules.load_records_tail(str(self.path), 10_000)

        self.assertEqual([record['lines'] for record in records], [['第一条']])


class BuildSessionTest(ResumeSessionTestBase):

    def test_returns_none_without_declaration(self) -> None:
        config = self._script()
        config.resume = {}

        self.assertIsNone(resume.build_session(config, ledger=self.ledger))

    def test_unknown_adapter_warns_and_falls_back(self) -> None:
        config = self._script()
        config.resume = {'enabled': True, 'adapter': 'not_exists'}
        warnings: list[str] = []

        session = resume.build_session(config, ledger=self.ledger, on_warning=warnings.append)

        self.assertIsNone(session)
        self.assertEqual(len(warnings), 1)
        self.assertIn('not_exists', warnings[0])


class MarkerFallbackTest(ResumeSessionTestBase):
    """界面上留空「任务执行证据」= 用内置默认，不是取消证据校验。

    空表会让 judge_run 走「名字没出现也算成功」那一支，空跑段会被记成确认成功，
    续跑就漏跑了 —— 这条底线由这里守。
    """

    def _spec_without_markers(self) -> dict:
        spec = dict(RESUME_SPEC)
        spec.pop('markers', None)
        return spec

    def test_missing_markers_fall_back_to_builtin(self) -> None:
        session = self._session(spec=self._spec_without_markers())

        self.assertEqual(
            session.markers,
            {name: tuple(words) for name, words in resume_probe.DEFAULT_MARKERS.items()},
        )

    def test_blank_markers_fall_back_to_builtin(self) -> None:
        session = self._session(spec={**RESUME_SPEC, 'markers': {'领取邮件': ['  ']}})

        self.assertEqual(
            session.markers,
            {name: tuple(words) for name, words in resume_probe.DEFAULT_MARKERS.items()},
        )

    def test_declared_markers_win(self) -> None:
        session = self._session(spec={**RESUME_SPEC, 'markers': {'领取邮件': ['邮件：']}})

        self.assertEqual(session.markers, {'领取邮件': ('邮件：',)})

    def test_empty_segment_is_not_confirmed_without_declared_markers(self) -> None:
        """副本里空跑的段，即便用户没在规则集里写证据，也不能被记成成功。"""
        self.ledger.confirm(CHAIN, 'linr', self.period, 'a', '领取邮件')
        session = self._session(spec=self._spec_without_markers())
        session.prepare()
        # 合成树脂段没有「合成"浓缩树脂"」，自动地脉花段没有「开始导航到地脉花奖励」
        _write_log(self.log_path, _run_messages('__sc_resume_linr', 2, [
            ['进入合成台'],
            ['传送中'],
        ]))

        session.finish()

        self.assertEqual(set(self.ledger.confirmed_ids(CHAIN, 'linr', self.period)), {'a'})


class AdapterCatalogTest(unittest.TestCase):
    """界面（脚本「高级」页的续跑开关）读的适配器自述。"""

    def test_both_adapters_declare_themselves(self) -> None:
        catalog = {item['id']: item for item in resume.adapters()}

        self.assertIn(resume_bettergi.ADAPTER, catalog)
        self.assertIn(resume_maa.ADAPTER, catalog)
        for item in catalog.values():
            self.assertTrue(item['name'])
            self.assertTrue(item['short'])
            self.assertTrue(item['desc'])
            self.assertTrue(item['fields'])

    def test_maa_fields_match_the_adapter_defaults(self) -> None:
        """自述里的缺省值必须和适配器真用的值一致，否则界面提示会骗人。"""
        catalog = {item['id']: item for item in resume.adapters()}
        fields = {field['key']: field for field in catalog[resume_maa.ADAPTER]['fields']}

        self.assertEqual(fields['configs_dir']['default'], 'config/configs')
        self.assertEqual(fields['multi_config']['default'], 'config/multi_config.json')
        self.assertEqual(fields['gui_log']['default'], 'debug/gui.log')
        self.assertEqual(fields['maafw_log']['default'], 'debug/maafw.log')
        # 细项也搬进了界面，缺省值同样要和 resume_maa 里真用的常量一致
        self.assertEqual(fields['framework_tasks']['type'], 'list')
        self.assertEqual(fields['framework_tasks']['default'], list(resume_maa.DEFAULT_FRAMEWORK_TASKS))
        for key in ('end_on_finish', 'fail_on_task_error'):
            self.assertEqual(fields[key]['type'], 'bool')
            self.assertIs(fields[key]['default'], True)
        self.assertEqual(fields['end_grace_seconds']['type'], 'int')
        self.assertEqual(fields['end_grace_seconds']['default'], 30)

    def test_bettergi_fields_match_the_adapter_defaults(self) -> None:
        catalog = {item['id']: item for item in resume.adapters()}
        fields = {field['key']: field for field in catalog[resume_bettergi.ADAPTER]['fields']}

        self.assertEqual(fields['config_dir']['default'], 'User/OneDragon')
        self.assertEqual(fields['user_config']['default'], 'User/config.json')
        self.assertEqual(fields['log_dir']['default'], 'log')
        self.assertEqual(fields['merge_state']['type'], 'bool')
        self.assertIs(fields['merge_state']['default'], True)
        self.assertEqual(fields['state_keys']['type'], 'list')
        self.assertEqual(fields['state_keys']['default'], [])
        self.assertEqual(fields['markers']['type'], 'pairs')
        # 界面显示的内置默认 = resume_probe 真用的那份，两处不能各写一套
        self.assertEqual(
            fields['markers']['default'],
            {name: list(words) for name, words in resume_probe.DEFAULT_MARKERS.items()},
        )

    def test_field_types_are_renderable(self) -> None:
        """界面只认识自述声明过的控件类型，写错就会退回单行输入框骗人。"""
        for item in resume.adapters():
            for field in item['fields']:
                self.assertIn(field['type'], resume._FIELD_TYPES, f"{item['id']}.{field['key']}")
                self.assertTrue(field['label'], f"{item['id']}.{field['key']} 没写标题")
                self.assertTrue(field['hint'], f"{item['id']}.{field['key']} 没写说明")

    def test_resume_section_fully_covered_by_catalog(self) -> None:
        """规则集 resume 段产出的每一个键，界面这一屏都得能改——
        否则卡片上「这里就是全部内容」的话就是假的。"""
        catalog = {item['id']: item for item in resume.adapters()}
        common = {'enabled', 'adapter', 'period', 'never_skip', 'tasks'}
        for profile_id, adapter in (('bettergi', resume_bettergi.ADAPTER), ('maa', resume_maa.ADAPTER)):
            runtime = log_rules.runtime_rules(profile_id)['resume']
            known = common | {field['key'] for field in catalog[adapter]['fields']}
            self.assertEqual(runtime['adapter'], adapter)
            for key in sorted(runtime):
                self.assertIn(key, known, f'{profile_id} 的 resume.{key} 界面上改不了')

    def test_adapter_without_meta_is_not_listed(self) -> None:
        def factory(*_args):  # noqa: ANN001 - 占位工厂
            return None

        resume.register('temp_no_meta', factory)
        self.addCleanup(resume._ADAPTERS.pop, 'temp_no_meta', None)
        try:
            ids = {item['id'] for item in resume.adapters()}
            self.assertNotIn('temp_no_meta', ids)

            resume.register('temp_with_meta', factory, meta={'name': '临时', 'fields': []})
            self.addCleanup(resume._ADAPTER_META.pop, 'temp_with_meta', None)
            ids = {item['id']: item for item in resume.adapters()}
            self.assertEqual(ids['temp_with_meta']['short'], '临时')
            # 没写 short 就退回 name；没写 name 就退回 id
            self.assertEqual(ids[resume_bettergi.ADAPTER]['short'], 'BetterGI 副本')
        finally:
            resume._ADAPTERS.pop('temp_no_meta', None)


if __name__ == '__main__':
    unittest.main()
