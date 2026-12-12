"""失败重跑续跑（MAA 适配器）：副本生成、自检、记账与还原。

用例里的日志行都按真机 gui.log / maafw.log 的原样拼出来，
重点覆盖三个实测坑：entry 会重复、maafw.log 中途轮转、工具可能把副本登记进 config_list。
"""

import hashlib
import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import resume, resume_maa, run_verdict
from script_chainer.services.resume_ledger import ResumeLedger, period_key

CHAIN = '日常'
CONFIG_ID = 'c_ccf1bd12e1b2494ba35fde81d1c90e2d'
COPY_ID = 'c_' + hashlib.md5(f'__sc_resume_{CONFIG_ID}'.encode('utf-8')).hexdigest()

ENTRY_START = '登录方式选择接口'
ENTRY_REWARD = '任务奖励领取-任务开始层'
ENTRY_EXPEDITION = '材料远征-开始任务层'
ENTRY_EXIT = '准备退出'

RESUME_SPEC = {
    'enabled': True,
    'adapter': 'maa_direct_run',
    'period': 'daily',
    'never_skip': ['*启动*', '*退出*'],
}


def _tool_config() -> dict:
    return {
        'name': '崩坏三日常',
        'item_id': CONFIG_ID,
        'tasks': [
            {'name': 'PreTask', 'item_id': 'PreTask', 'is_checked': True, 'task_option': {}},
            {'name': 'Controller', 'item_id': 'Controller', 'is_checked': True, 'task_option': {}},
            {'name': 'Resource', 'item_id': 'Resource', 'is_checked': True, 'task_option': {}},
            {'name': '崩坏三 启动！', 'item_id': 't_start', 'is_checked': True, 'task_option': {}},
            {'name': '日常奖励领取-第一次', 'item_id': 't_reward1', 'is_checked': True, 'task_option': {}},
            {'name': '材料远征', 'item_id': 't_expedition', 'is_checked': True, 'task_option': {}},
            {'name': '日常奖励领取-第二次', 'item_id': 't_reward2', 'is_checked': True, 'task_option': {}},
            {'name': '退出/关闭游戏', 'item_id': 't_exit', 'is_checked': True, 'task_option': {}},
            {'name': 'Post-Action', 'item_id': 'Post-Action', 'is_checked': True, 'task_option': {}},
        ],
        'know_task': [],
        'global_options': {},
        'bundle': 'default',
    }


def _stamp(offset: float = 0.0, sep: str = ',') -> str:
    moment = datetime.now() + timedelta(seconds=1 + offset)
    return moment.strftime('%Y-%m-%d %H:%M:%S') + sep + f'{moment.microsecond // 1000:03d}'


def _gui_run(config_id: str, offset: float = 0.0) -> str:
    return (f'[{_stamp(offset)}][INFO][app_command_dispatcher.py][L115][submit] | '
            f'IPC received request_id=abc command=run config_id={config_id}\n')


def _gui_task_start(name: str, entry: str, offset: float = 0.0) -> str:
    return (f'[{_stamp(offset)}][INFO][task_flow.py][L2556][run_task] | '
            f"任务 '{name}' 的执行信息: {{'entry': '{entry}', 'pipeline_override': {{}}}}\n")


def _gui_task_failed(name: str, offset: float = 0.0) -> str:
    return (f'[{_stamp(offset)}][ERROR][task_flow.py][L2601][run_task] | '
            f"任务 '{name}' 执行失败\n")


def _gui_all_done(offset: float = 0.0) -> str:
    return (f'[{_stamp(offset)}][INFO][logoutput_widget.py][L416][_render_runtime_log_entry] | '
            f'[INFO] 所有任务都已完成\n')


def _gui_post_action(offset: float = 0.0) -> str:
    return (f'[{_stamp(offset)}][DEBUG][task_flow.py][L4354][_handle_post_action] | '
            f'完成后操作: 无动作\n')


def _gui_ipc_failed(command: str, config_id: str, offset: float = 0.0) -> str:
    return (f'[{_stamp(offset)}][ERROR][app_command_dispatcher.py][L200][_worker] | '
            f'IPC failed request_id=abc command={command} config_id={config_id}\n')


def _gui_raw(text: str, offset: float = 0.0) -> str:
    return f'[{_stamp(offset)}][ERROR][task_flow.py][L1][run] | {text}\n'


def _fw(kind: str, entry: str, task_id: int, ret: str | None = None, offset: float = 0.0) -> str:
    detail = json.dumps(
        {'entry': entry, 'hash': 'f714b2efde14c4ae', 'task_id': task_id,
         'uuid': '00000000000B05EE'},
        ensure_ascii=False, separators=(',', ':'),
    )
    tail = f' [ret={ret}]' if ret is not None else ''
    return (f'[{_stamp(offset, ".")}][INF][Px3868][Tx26364][Tasker.cpp][L343]'
            f'[MaaNS::Tasker::run_task] task {kind}: [cb_detail={detail}]{tail}\n')


class MaaResumeTestBase(unittest.TestCase):

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.tool = self.root / 'tool'
        self.configs_dir = self.tool / 'config' / 'configs'
        self.configs_dir.mkdir(parents=True)
        self.debug_dir = self.tool / 'debug'
        self.debug_dir.mkdir()
        self.source = self.configs_dir / f'{CONFIG_ID}.json'
        self.source.write_text(
            json.dumps(_tool_config(), ensure_ascii=False, indent=4), encoding='utf-8'
        )
        self.source_bytes = self.source.read_bytes()
        self.multi_config = self.tool / 'config' / 'multi_config.json'
        self.multi_config.write_text(
            json.dumps({'curr_config_id': CONFIG_ID, 'config_list': [CONFIG_ID]},
                       ensure_ascii=False, indent=4),
            encoding='utf-8',
        )
        self.gui_log = self.debug_dir / 'gui.log'
        self.maafw_log = self.debug_dir / 'maafw.log'

        self.ledger = ResumeLedger(self.root / 'ledger.json')
        self.period = period_key('daily')

    def _script(self, arguments: str | None = None, spec: dict | None = None) -> ScriptConfig:
        return ScriptConfig(
            script_path=str(self.tool / 'mab.exe'),
            script_arguments=arguments if arguments is not None
            else f'--config-id {CONFIG_ID} --direct-run',
            resume=dict(spec or RESUME_SPEC),
        )

    def _session(self, arguments: str | None = None, chain: str = CHAIN,
                 spec: dict | None = None):
        session = resume.build_session(self._script(arguments, spec), chain, ledger=self.ledger)
        self.assertIsNotNone(session, 'maa_direct_run 适配器应当已注册')
        return session

    def _copy(self) -> dict:
        return json.loads((self.configs_dir / f'{COPY_ID}.json').read_text(encoding='utf-8'))

    def _checked(self, data: dict) -> list[str]:
        return [item['name'] for item in data['tasks'] if item.get('is_checked')]

    def _confirm(self, *item_ids: str, chain: str = CHAIN) -> None:
        for item_id in item_ids:
            self.ledger.confirm(chain, CONFIG_ID, self.period, item_id, item_id)
        self.ledger.save()

    def _append(self, path: Path, *chunks: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, 'a', encoding='utf-8') as handle:
            for chunk in chunks:
                handle.write(chunk)


class PrepareTest(MaaResumeTestBase):

    def test_copy_disables_confirmed_tasks_and_keeps_source(self):
        self._confirm('t_expedition')
        session = self._session()
        result = session.prepare()

        self.assertEqual(result.error, '')
        self.assertFalse(result.nothing_to_run)
        self.assertEqual(result.skipped, ['材料远征'])

        copy = self._copy()
        self.assertEqual(copy['item_id'], COPY_ID)
        self.assertEqual(copy['name'], '__sc_resume_崩坏三日常')
        checked = self._checked(copy)
        self.assertNotIn('材料远征', checked)
        self.assertIn('日常奖励领取-第一次', checked)
        # 框架任务永远不动：禁掉它们整轮都跑不起来
        self.assertIn('PreTask', checked)
        self.assertIn('Controller', checked)
        self.assertIn('Resource', checked)
        self.assertIn('Post-Action', checked)
        # 原配置一个字节都不能改
        self.assertEqual(self.source.read_bytes(), self.source_bytes)
        # 副本不登记进 config_list
        multi = json.loads(self.multi_config.read_text(encoding='utf-8'))
        self.assertNotIn(COPY_ID, multi['config_list'])

    def test_arguments_point_at_copy(self):
        session = self._session()
        result = session.prepare()
        self.assertEqual(result.arguments, f'--config-id {COPY_ID} --direct-run')

    def test_inline_config_id_arguments(self):
        session = self._session(arguments=f'--direct-run --config-id={CONFIG_ID}')
        result = session.prepare()
        self.assertEqual(result.arguments, f'--direct-run --config-id={COPY_ID}')

    def test_missing_config_id_is_error(self):
        for arguments in ('', '--direct-run', '--config-id'):
            with self.subTest(arguments=arguments):
                result = self._session(arguments=arguments).prepare()
                self.assertTrue(result.error)
                self.assertFalse((self.configs_dir / f'{COPY_ID}.json').exists())

    def test_all_confirmed_means_nothing_to_run(self):
        self._confirm('t_start', 't_reward1', 't_expedition', 't_reward2', 't_exit')
        session = self._session(spec={**RESUME_SPEC, 'never_skip': []})
        result = session.prepare()
        self.assertTrue(result.nothing_to_run)
        self.assertEqual(len(result.skipped), 5)
        self.assertFalse((self.configs_dir / f'{COPY_ID}.json').exists())

    def test_never_skip_tasks_still_run(self):
        self._confirm('t_start', 't_expedition', 't_exit')
        session = self._session()
        result = session.prepare()
        self.assertFalse(result.nothing_to_run)
        self.assertEqual(result.skipped, ['材料远征'])
        checked = self._checked(self._copy())
        self.assertIn('崩坏三 启动！', checked)
        self.assertIn('退出/关闭游戏', checked)
        self.assertNotIn('材料远征', checked)

    def test_weekly_task_uses_its_own_bucket(self):
        spec = {**RESUME_SPEC, 'never_skip': [], 'tasks': {'材料远征': 'weekly'}}
        self.ledger.confirm(CHAIN, CONFIG_ID, period_key('weekly'), 't_expedition', '材料远征')
        self.ledger.save()
        result = self._session(spec=spec).prepare()
        self.assertEqual(result.skipped, ['材料远征'])

    def test_stale_copy_is_swept(self):
        stale = self.configs_dir / 'c_stale.json'
        stale.write_text(json.dumps({'name': '__sc_resume_旧的', 'tasks': []},
                                    ensure_ascii=False), encoding='utf-8')
        old = datetime.now().timestamp() - 24 * 3600
        os.utime(stale, (old, old))
        result = self._session().prepare()
        self.assertFalse(stale.exists())
        self.assertTrue(any('c_stale.json' in note for note in result.notes))

    def test_missing_source_config_is_error(self):
        result = self._session(arguments=f'--config-id c_not_there --direct-run').prepare()
        self.assertIn('找不到工具配置', result.error)


class CheckTest(MaaResumeTestBase):

    def test_running_another_config_is_config_error(self):
        session = self._session()
        session.prepare()
        self._append(self.gui_log, _gui_run(CONFIG_ID))
        outcome = session.check()
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome.verdict, run_verdict.CONFIG_ERROR)
        self.assertIn(COPY_ID, outcome.error_summary)

    def test_run_request_rejected_is_config_error(self):
        session = self._session()
        session.prepare()
        self._append(self.gui_log, _gui_ipc_failed('run', COPY_ID))
        outcome = session.check()
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome.verdict, run_verdict.CONFIG_ERROR)

    def test_switch_config_failure_is_expected(self):
        session = self._session()
        session.prepare()
        self._append(
            self.gui_log,
            _gui_ipc_failed('switch_config', COPY_ID),
            _gui_run(COPY_ID),
            _gui_task_start('崩坏三 启动！', ENTRY_START, 1),
        )
        self.assertIsNone(session.check())

    def test_task_outside_copy_is_config_error(self):
        session = self._session()
        session.prepare()
        self._append(
            self.gui_log,
            _gui_run(COPY_ID),
            _gui_task_start('周常记忆战场', '记忆战场-开始任务层', 1),
        )
        outcome = session.check()
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome.verdict, run_verdict.CONFIG_ERROR)
        self.assertIn('周常记忆战场', outcome.error_summary)

    def test_all_done_ends_with_ok(self):
        session = self._session()
        session.prepare()
        self._append(
            self.gui_log,
            _gui_run(COPY_ID),
            _gui_task_start('崩坏三 启动！', ENTRY_START, 1),
            _gui_all_done(5),
        )
        self.assertIsNone(session.check(), '还没看到完成后操作，不该立刻结束')
        self._append(self.gui_log, _gui_post_action(6))
        outcome = session.check()
        self.assertIsNotNone(outcome)
        self.assertEqual(outcome.verdict, run_verdict.OK)
        self.assertEqual(outcome.warnings, [])

    def test_failed_task_ends_with_fail(self):
        session = self._session()
        session.prepare()
        self._append(
            self.gui_log,
            _gui_run(COPY_ID),
            _gui_task_start('日常奖励领取-第一次', ENTRY_REWARD, 1),
            _gui_task_failed('日常奖励领取-第一次', 2),
            _gui_all_done(5),
            _gui_post_action(6),
        )
        outcome = session.check()
        self.assertEqual(outcome.verdict, run_verdict.FAIL)
        self.assertIn('日常奖励领取-第一次', outcome.error_summary)

    def test_failed_task_can_be_downgraded(self):
        session = self._session(spec={**RESUME_SPEC, 'fail_on_task_error': False})
        session.prepare()
        self._append(
            self.gui_log,
            _gui_run(COPY_ID),
            _gui_task_start('日常奖励领取-第一次', ENTRY_REWARD, 1),
            _gui_task_failed('日常奖励领取-第一次', 2),
            _gui_all_done(5),
            _gui_post_action(6),
        )
        outcome = session.check()
        self.assertEqual(outcome.verdict, run_verdict.OK)
        self.assertTrue(outcome.warnings)

    def test_flow_error_ends_immediately_with_fail(self):
        session = self._session()
        session.prepare()
        self._append(self.gui_log, _gui_run(COPY_ID), _gui_raw('任务流程执行异常', 1))
        outcome = session.check()
        self.assertEqual(outcome.verdict, run_verdict.FAIL)

    def test_end_on_finish_disabled_keeps_waiting(self):
        session = self._session(spec={**RESUME_SPEC, 'end_on_finish': False})
        session.prepare()
        self._append(self.gui_log, _gui_run(COPY_ID), _gui_all_done(5), _gui_post_action(6))
        self.assertIsNone(session.check())


class FinishTest(MaaResumeTestBase):

    def _full_run(self, *, reward1_ret: str = 'true', rotate: bool = False):
        """跑一整轮：两次「日常奖励领取」共用同一个 entry，材料远征失败。"""
        self._append(
            self.gui_log,
            _gui_run(COPY_ID),
            _gui_task_start('崩坏三 启动！', ENTRY_START, 1),
            _gui_task_start('日常奖励领取-第一次', ENTRY_REWARD, 2),
            _gui_task_failed('日常奖励领取-第一次', 3),
            _gui_task_start('材料远征', ENTRY_EXPEDITION, 4),
            _gui_task_start('日常奖励领取-第二次', ENTRY_REWARD, 5),
            _gui_task_start('退出/关闭游戏', ENTRY_EXIT, 6),
            _gui_all_done(7),
            _gui_post_action(8),
        )
        early = [
            _fw('start', ENTRY_START, 200000001, offset=1),
            _fw('end', ENTRY_START, 200000001, ret='true', offset=2),
            _fw('start', ENTRY_REWARD, 200000002, offset=2),
            _fw('end', ENTRY_REWARD, 200000002, ret=reward1_ret, offset=3),
        ]
        late = [
            _fw('start', ENTRY_EXPEDITION, 200000003, offset=4),
            _fw('end', ENTRY_EXPEDITION, 200000003, ret='false', offset=5),
            _fw('start', ENTRY_REWARD, 200000004, offset=5),
            _fw('end', ENTRY_REWARD, 200000004, ret='true', offset=6),
            _fw('start', ENTRY_EXIT, 200000005, offset=6),
            _fw('end', ENTRY_EXIT, 200000005, ret='true', offset=7),
        ]
        if rotate:
            # 真机会在一轮运行中途把 maafw.log 轮转成 bak
            self._append(self.maafw_log, *early)
            self.maafw_log.rename(self.debug_dir / 'maafw.bak.2026.12.12-05.35.28.415.log')
            self._append(self.maafw_log, *late)
        else:
            self._append(self.maafw_log, *early, *late)

    def _confirmed_names(self, chain: str = CHAIN) -> list[str]:
        return sorted(self.ledger.confirmed_ids(chain, CONFIG_ID, self.period))

    def test_confirms_only_successful_tasks(self):
        session = self._session()
        session.prepare()
        self._full_run()
        notes = session.finish()

        self.assertEqual(self._confirmed_names(), ['t_exit', 't_reward2', 't_start'])
        self.assertTrue(any('日常奖励领取-第二次' in note for note in notes))
        self.assertTrue(any('材料远征' in note for note in notes))
        self.assertFalse((self.configs_dir / f'{COPY_ID}.json').exists(), '副本应当被删掉')
        self.assertEqual(self.source.read_bytes(), self.source_bytes)

    def test_duplicate_entry_is_paired_in_order(self):
        """第一次 ret=false、第二次 ret=true：按顺序配对，第二次才算确认成功。"""
        session = self._session()
        session.prepare()
        self._full_run(reward1_ret='false')
        session.finish()
        self.assertNotIn('t_reward1', self._confirmed_names())
        self.assertIn('t_reward2', self._confirmed_names())

    def test_rotated_maafw_log_is_read(self):
        session = self._session()
        session.prepare()
        self._full_run(rotate=True)
        session.finish()
        self.assertEqual(self._confirmed_names(), ['t_exit', 't_reward2', 't_start'])

    def test_missing_task_end_is_not_confirmed(self):
        session = self._session()
        session.prepare()
        self._append(
            self.gui_log,
            _gui_run(COPY_ID),
            _gui_task_start('崩坏三 启动！', ENTRY_START, 1),
            _gui_task_start('材料远征', ENTRY_EXPEDITION, 2),
        )
        self._append(self.maafw_log, _fw('start', ENTRY_START, 1, offset=1),
                     _fw('end', ENTRY_START, 1, ret='true', offset=2),
                     _fw('start', ENTRY_EXPEDITION, 2, offset=2))
        notes = session.finish()
        self.assertEqual(self._confirmed_names(), ['t_start'])
        self.assertTrue(any('材料远征' in note for note in notes))

    def test_guard_blocks_recording(self):
        session = self._session()
        session.prepare()
        self._append(self.gui_log, _gui_run(CONFIG_ID))
        session.check()
        notes = session.finish()
        self.assertEqual(self._confirmed_names(), [])
        self.assertTrue(any('不记账' in note for note in notes))
        self.assertFalse((self.configs_dir / f'{COPY_ID}.json').exists())

    def test_copy_registration_is_repaired(self):
        session = self._session()
        session.prepare()
        self._full_run()
        # 工具自己把副本写进了 multi_config.json
        self.multi_config.write_text(
            json.dumps({'curr_config_id': COPY_ID,
                        'config_list': [CONFIG_ID, COPY_ID],
                        'bundle': 'default'},
                       ensure_ascii=False, indent=4),
            encoding='utf-8',
        )
        notes = session.finish()
        multi = json.loads(self.multi_config.read_text(encoding='utf-8'))
        self.assertNotIn(COPY_ID, multi['config_list'])
        self.assertEqual(multi['curr_config_id'], CONFIG_ID)
        self.assertEqual(multi['bundle'], 'default', '只摘副本，其它改动要保留')
        self.assertTrue(any('multi_config.json' in note for note in notes))

    def test_other_chain_is_not_skipped(self):
        self._confirm('t_expedition', chain='周常')
        result = self._session(chain=CHAIN).prepare()
        self.assertEqual(result.skipped, [])
        self.assertIn('材料远征', self._checked(self._copy()))

    def test_finish_is_idempotent(self):
        session = self._session()
        session.prepare()
        self._full_run()
        session.finish()
        self.assertEqual(session.finish(), [])

    def test_finish_without_prepare_is_safe(self):
        session = self._session()
        self.assertEqual(session.finish(), [])


class AdapterRegistrationTest(unittest.TestCase):

    def test_adapter_is_registered(self):
        script = ScriptConfig(script_path='mab.exe', script_arguments='--config-id x',
                              resume={'enabled': True, 'adapter': resume_maa.ADAPTER})
        self.assertIsInstance(resume.build_session(script, '链'), resume_maa.MaaResumeSession)


if __name__ == '__main__':
    unittest.main()
