"""绝区零一条龙续跑适配器：只读判定、实例解析、记账与自检。

ZZZ 与 BetterGI/MAA 的本质区别是本文件的测试重点：
- 工具原生按游戏日跳过成功应用，适配器不复制、不改写工具任何文件；
- 启动参数是 -i 实例号，没有可换的配置文件名；
- dt 按 UTC+4 游戏日算，不是本机自然日。
"""

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import log_rules, resume, resume_zzz, run_verdict
from script_chainer.services.resume_ledger import ResumeLedger, period_key

CHAIN = '日常'
TODAY = resume_zzz._game_date(resume_zzz.DEFAULT_REFRESH_OFFSET)

RESUME_SPEC = {
    'enabled': True,
    'adapter': 'zzz_onedragon',
    'period': 'daily',
    'config_dir': 'config',
    'log_dir': '.log',
    'group_id': 'one_dragon',
    'refresh_offset': 4,
}


def _group_yaml(apps: list[tuple[str, bool]]) -> str:
    lines = ['app_list:']
    for app_id, enabled in apps:
        lines += [f'- app_id: {app_id}', f'  enabled: {"true" if enabled else "false"}']
    return '\n'.join(lines) + '\n'


class ZzzSessionTestBase(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tool = self.root / 'tool'
        self.tool.mkdir()
        # 实例 01：启用 a / b / c，关掉 d
        self.group = self.tool / 'config' / '01' / 'one_dragon' / '_group.yml'
        self.group.parent.mkdir(parents=True)
        self.group.write_text(
            _group_yaml([('a', True), ('b', True), ('c', True), ('d', False)]),
            encoding='utf-8',
        )
        self.records = self.tool / 'config' / '01' / 'app_run_record'
        self.records.mkdir(parents=True)
        self.log = self.tool / '.log' / 'log.txt'
        self.log.parent.mkdir(parents=True)
        self.log.write_text('', encoding='utf-8')

        self.ledger = ResumeLedger(self.root / 'ledger.json')

    def _script(self, arguments: str = '-o -i 1', spec: dict | None = None) -> ScriptConfig:
        return ScriptConfig(
            script_path=str(self.tool / 'OneDragon-Launcher.exe'),
            script_arguments=arguments,
            fail_fast={'error_patterns': [], 'ignore_patterns': []},
            resume=dict(spec or RESUME_SPEC),
        )

    def _session(self, arguments: str = '-o -i 1', chain: str = CHAIN,
                 spec: dict | None = None) -> resume.ResumeSession:
        return resume.build_session(self._script(arguments, spec), chain, ledger=self.ledger)

    def _set_record(self, app_id: str, status: int, dt: str | None = None) -> None:
        self.records.joinpath(f'{app_id}.yml').write_text(
            f'run_status: {status}\ndt: {dt if dt is not None else TODAY}\n'
            f'run_time: 12-13 05:00\n',
            encoding='utf-8',
        )

    def _confirm(self, *app_ids: str, chain: str = CHAIN) -> None:
        for app_id in app_ids:
            self.ledger.confirm(chain, '1', period_key('daily'), app_id, app_id)
        self.ledger.save()

    def _append_log(self, *lines: str) -> None:
        with self.log.open('a', encoding='utf-8') as handle:
            for line in lines:
                handle.write(f'[05:00:00.000] [operation.py 451] [INFO]: {line}\n')


class ParseArgumentsTest(ZzzSessionTestBase):
    """实例号解析：ZZZ 靠 -i，不靠配置文件名。"""

    def test_parses_short_i(self) -> None:
        session = self._session('-o -i 1')
        session.prepare()
        self.assertEqual(session.instance, '1')  # type: ignore[attr-defined]

    def test_parses_long_instance(self) -> None:
        session = self._session('-o --instance 1')
        session.prepare()
        self.assertEqual(session.instance, '1')  # type: ignore[attr-defined]

    def test_parses_inline_instance(self) -> None:
        session = self._session('-o --instance=1')
        session.prepare()
        self.assertEqual(session.instance, '1')  # type: ignore[attr-defined]

    def test_instance_declaration_overrides_arguments(self) -> None:
        spec = dict(RESUME_SPEC, instance='2')
        session = self._session('-o -i 1', spec=spec)
        session.prepare()
        # 声明 2 但目录只有 01 → 准备失败，说明声明真的覆盖了参数
        prepared = session.prepare()
        self.assertIn('找不到', prepared.error)
        self.assertIn('02', prepared.error)

    def test_missing_instance_is_config_error(self) -> None:
        session = self._session('-o')
        prepared = session.prepare()
        self.assertIn('续跑声明与启动参数不匹配', prepared.error)

    def test_two_instances_uses_first(self) -> None:
        session = self._session('-o -i 1,2')
        session.prepare()
        self.assertEqual(session.instance, '1')  # type: ignore[attr-defined]


class PrepareTest(ZzzSessionTestBase):

    def test_all_confirmed_skips_tool(self) -> None:
        for app in ('a', 'b', 'c'):
            self._set_record(app, resume_zzz.STATUS_SUCCESS)
        self._confirm('a', 'b', 'c')
        prepared = self._session().prepare()
        self.assertTrue(prepared.nothing_to_run)
        self.assertEqual(len(prepared.skipped), 3)

    def test_partial_confirmed_still_runs(self) -> None:
        for app in ('a', 'b', 'c'):
            self._set_record(app, resume_zzz.STATUS_SUCCESS)
        self._confirm('a')
        prepared = self._session().prepare()
        self.assertFalse(prepared.nothing_to_run)
        self.assertEqual(prepared.skipped, ['a'])
        # 零侵入：不覆盖启动参数
        self.assertIsNone(prepared.arguments)

    def test_record_not_success_is_not_skipped(self) -> None:
        self._set_record('a', resume_zzz.STATUS_FAIL)
        self._set_record('b', resume_zzz.STATUS_SUCCESS)
        self._set_record('c', resume_zzz.STATUS_SUCCESS)
        self._confirm('a', 'b', 'c')
        prepared = self._session().prepare()
        self.assertFalse(prepared.nothing_to_run)
        self.assertNotIn('a', prepared.skipped)

    def test_stale_date_is_not_skipped(self) -> None:
        """dt 不是本游戏日 —— 即使账本确认也不跳过。"""
        for app in ('a', 'b', 'c'):
            self._set_record(app, resume_zzz.STATUS_SUCCESS, dt='20200101')
        self._confirm('a', 'b', 'c')
        prepared = self._session().prepare()
        self.assertFalse(prepared.nothing_to_run)
        self.assertEqual(prepared.skipped, [])

    def test_ledger_not_confirmed_is_not_skipped(self) -> None:
        """工具说成功但账本没记过 —— 首轮不跳过，先跑完再记账。"""
        for app in ('a', 'b', 'c'):
            self._set_record(app, resume_zzz.STATUS_SUCCESS)
        prepared = self._session().prepare()
        self.assertFalse(prepared.nothing_to_run)
        self.assertEqual(prepared.skipped, [])

    def test_never_skip_prevents_nothing_to_run(self) -> None:
        """永不跳过的应用即使确认成功，也不允许整条跳过工具。"""
        for app in ('a', 'b', 'c'):
            self._set_record(app, resume_zzz.STATUS_SUCCESS)
        self._confirm('a', 'b', 'c')
        spec = dict(RESUME_SPEC, never_skip=['a'])
        prepared = self._session(spec=spec).prepare()
        self.assertFalse(prepared.nothing_to_run)
        self.assertNotIn('a', prepared.skipped)
        self.assertTrue(any('永不跳过' in note for note in prepared.notes))

    def test_other_chain_does_not_skip(self) -> None:
        for app in ('a', 'b', 'c'):
            self._set_record(app, resume_zzz.STATUS_SUCCESS)
        self._confirm('a', 'b', 'c', chain='别的链')
        prepared = self._session(chain=CHAIN).prepare()
        self.assertFalse(prepared.nothing_to_run)
        self.assertEqual(prepared.skipped, [])

    def test_weekly_task_survives_day_change(self) -> None:
        """周常应用用 independent 周期键，daily 桶里的确认不让它跳过。"""
        for app in ('a', 'b', 'c'):
            self._set_record(app, resume_zzz.STATUS_SUCCESS)
        self._confirm('a', 'b', 'c')
        spec = dict(RESUME_SPEC, tasks={'a': 'weekly'})
        prepared = self._session(spec=spec).prepare()
        self.assertFalse(prepared.nothing_to_run)
        self.assertNotIn('a', prepared.skipped)

    def test_missing_instance_dir_is_config_error(self) -> None:
        session = self._session('-o -i 9')
        prepared = session.prepare()
        self.assertIn('找不到 ZZZ 实例配置目录', prepared.error)

    def test_no_enabled_app_is_config_error(self) -> None:
        self.group.write_text(_group_yaml([('a', False)]), encoding='utf-8')
        prepared = self._session().prepare()
        self.assertIn('没有启用任何应用', prepared.error)


class CheckTest(ZzzSessionTestBase):

    def test_matching_instance_passes(self) -> None:
        session = self._session()
        session.prepare()
        self._append_log('指定运行实例: [1]')
        self.assertIsNone(session.check())

    def test_wrong_instance_aborts(self) -> None:
        session = self._session()
        session.prepare()
        self._append_log('指定运行实例: [2]')
        outcome = session.check()
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome.verdict, run_verdict.CONFIG_ERROR)  # type: ignore[union-attr]
        self.assertIn('与续跑期望', outcome.error_summary)  # type: ignore[union-attr]

    def test_no_log_yet_is_not_an_error(self) -> None:
        session = self._session()
        session.prepare()
        self.assertIsNone(session.check())

    def test_check_is_idempotent(self) -> None:
        session = self._session()
        session.prepare()
        self._append_log('指定运行实例: [2]')
        self.assertIsNotNone(session.check())
        self.assertIsNone(session.check())


class FinishTest(ZzzSessionTestBase):

    def test_records_success_and_ignores_failure(self) -> None:
        self._set_record('a', resume_zzz.STATUS_SUCCESS)
        self._set_record('b', resume_zzz.STATUS_FAIL)
        self._set_record('c', resume_zzz.STATUS_WAIT)
        session = self._session()
        session.prepare()
        notes = session.finish()
        self.assertTrue(any('确认成功 a' in note for note in notes))
        self.assertIn('a', self.ledger.confirmed_ids(CHAIN, '1', period_key('daily')))
        self.assertNotIn('b', self.ledger.confirmed_ids(CHAIN, '1', period_key('daily')))

    def test_finish_is_idempotent(self) -> None:
        self._set_record('a', resume_zzz.STATUS_SUCCESS)
        session = self._session()
        session.prepare()
        first = session.finish()
        self.assertEqual(session.finish(), [])
        self.assertTrue(first)

    def test_stale_date_not_recorded(self) -> None:
        self._set_record('a', resume_zzz.STATUS_SUCCESS, dt='20200101')
        session = self._session()
        session.prepare()
        session.finish()
        self.assertNotIn('a', self.ledger.confirmed_ids(CHAIN, '1', period_key('daily')))

    def test_log_evidence_is_adjunct_only(self) -> None:
        """日志里没有边界行也照记 —— 工具运行记录才是权威。"""
        self._set_record('a', resume_zzz.STATUS_SUCCESS)
        session = self._session()
        session.prepare()
        session.finish()
        self.assertIn('a', self.ledger.confirmed_ids(CHAIN, '1', period_key('daily')))

    def test_done_names_in_notes(self) -> None:
        self._set_record('a', resume_zzz.STATUS_SUCCESS)
        session = self._session()
        session.prepare()
        self._append_log('节点 执行应用 -> 执行应用 返回状态 应用已完成 情报板')
        notes = session.finish()
        self.assertTrue(any('情报板' in note for note in notes))


class GameDateTest(unittest.TestCase):

    def test_uses_refresh_offset_not_local_day(self) -> None:
        # 北京时间 2026-12-13 03:30 = UTC 2026-12-12 19:30 = UTC+4 2026-12-12 23:30
        moment = __import__('datetime').datetime(2026, 12, 12, 19, 30,
                                                 tzinfo=__import__('datetime').timezone.utc)
        self.assertEqual(resume_zzz._game_date(4, moment), '20261212')
        self.assertEqual(resume_zzz._game_date(0, moment), '20261212')

    def test_matches_tool_dt_format(self) -> None:
        self.assertRegex(resume_zzz._game_date(), r'^\d{8}$')


class AdapterCatalogTest(unittest.TestCase):

    def test_zzz_declares_itself(self) -> None:
        catalog = {item['id']: item for item in resume.adapters()}
        self.assertIn(resume_zzz.ADAPTER, catalog)
        item = catalog[resume_zzz.ADAPTER]
        self.assertTrue(item['name'])
        self.assertTrue(item['desc'])
        self.assertTrue(item['fields'])

    def test_zzz_fields_match_defaults(self) -> None:
        catalog = {item['id']: item for item in resume.adapters()}
        fields = {field['key']: field for field in catalog[resume_zzz.ADAPTER]['fields']}
        self.assertEqual(fields['config_dir']['default'], resume_zzz.DEFAULT_CONFIG_DIR)
        self.assertEqual(fields['log_dir']['default'], resume_zzz.DEFAULT_LOG_DIR)
        self.assertEqual(fields['group_id']['default'], resume_zzz.DEFAULT_GROUP_ID)
        self.assertEqual(fields['refresh_offset']['type'], 'int')
        self.assertEqual(fields['refresh_offset']['default'], resume_zzz.DEFAULT_REFRESH_OFFSET)

    def test_rule_set_fully_covered_by_catalog(self) -> None:
        catalog = {item['id']: item for item in resume.adapters()}
        common = {'enabled', 'adapter', 'period', 'never_skip', 'tasks'}
        runtime = log_rules.runtime_rules('zzz_onedragon')['resume']
        known = common | {field['key'] for field in catalog[resume_zzz.ADAPTER]['fields']}
        self.assertEqual(runtime['adapter'], resume_zzz.ADAPTER)
        for key in sorted(runtime):
            self.assertIn(key, known, f'zzz_onedragon 的 resume.{key} 界面上改不了')


if __name__ == '__main__':
    unittest.main()
