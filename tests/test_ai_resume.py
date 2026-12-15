"""AI 续跑声明草案的单元测试。

覆盖四层：模型输出解析（容错）、草案校验（严格、不落盘）、按日志试跑验证
（证据词/任务名命中）、以及 analyze_resume 全链路打桩。所有用例都不联网，
call_chat 与适配器自述一律打桩。
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from script_chainer.services import ai_analyzer  # noqa: E402


def _record(text, time='10:00:00', level='INF', fmt='bettergi'):
    return {'file': 'app.log', 'time': time, 'level': level, 'lines': [text], 'fmt': fmt}


ADAPTERS = [
    {'id': 'bettergi_onedragon', 'name': 'BetterGI 副本', 'desc': '', 'fields': []},
    {'id': 'zzz_onedragon', 'name': '绝区零', 'desc': '', 'fields': []},
]


class ParseDraftTests(unittest.TestCase):
    def test_parse_resume_and_reasons(self):
        raw = (
            '```json\n{"resume": {"adapter": "bettergi_onedragon", "period": "weekly", '
            '"never_skip": ["切换账号"], "tasks": {"周本": "weekly"}, '
            '"markers": {"领取邮件": ["邮件奖励"]}}, '
            '"reasons": {"adapter": "日志是 BetterGI 排版"}}\n```'
        )
        resume, reasons = ai_analyzer.parse_resume_draft(raw)
        self.assertEqual(resume['adapter'], 'bettergi_onedragon')
        self.assertEqual(resume['period'], 'weekly')
        self.assertEqual(resume['never_skip'], ['切换账号'])
        self.assertEqual(resume['markers']['领取邮件'], ['邮件奖励'])
        self.assertEqual(reasons['adapter'], '日志是 BetterGI 排版')

    def test_flat_fields_compatible(self):
        # 模型偶尔把五个字段铺在顶层而不是塞进 resume
        resume, _ = ai_analyzer.parse_resume_draft(
            '{"adapter": "zzz_onedragon", "period": "daily"}'
        )
        self.assertEqual(resume['adapter'], 'zzz_onedragon')
        self.assertEqual(resume['period'], 'daily')

    def test_bad_json_raises(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.parse_resume_draft('模型拒绝回答')


class CleanDraftTests(unittest.TestCase):
    def test_valid_draft_keeps_all_fields(self):
        resume = {
            'adapter': 'bettergi_onedragon', 'period': 'weekly',
            'never_skip': ['切换*'], 'tasks': {'周本': 'weekly'},
            'markers': {'领取邮件': ['邮件：']},
        }
        out = ai_analyzer.clean_resume_draft(resume, {}, 'bettergi', ADAPTERS)
        self.assertEqual(out['draft']['adapter'], 'bettergi_onedragon')
        self.assertEqual(out['draft']['period'], 'weekly')
        self.assertEqual(out['draft']['never_skip'], ['切换*'])
        self.assertEqual(out['draft']['tasks'], {'周本': 'weekly'})
        self.assertEqual(out['draft']['markers'], {'领取邮件': ['邮件：']})
        self.assertFalse(out['rejected'])
        self.assertTrue(all(f['status'] == 'ok' for f in out['fields']))

    def test_unknown_adapter_falls_back_by_log_format(self):
        resume = {'adapter': 'no_such_adapter', 'period': 'daily'}
        out = ai_analyzer.clean_resume_draft(resume, {}, 'bettergi', ADAPTERS)
        self.assertEqual(out['draft']['adapter'], 'bettergi_onedragon')
        field = next(f for f in out['fields'] if f['key'] == 'adapter')
        self.assertEqual(field['status'], 'risky')

    def test_unknown_adapter_no_fallback_rejected(self):
        out = ai_analyzer.clean_resume_draft({'adapter': 'bad'}, {}, 'plain', ADAPTERS)
        self.assertNotIn('adapter', out['draft'])
        self.assertTrue(any(r['key'] == 'adapter' for r in out['rejected']))

    def test_illegal_period_defaults_daily_risky(self):
        out = ai_analyzer.clean_resume_draft({'period': 'monthly'}, {}, 'plain', ADAPTERS)
        self.assertEqual(out['draft']['period'], 'daily')
        field = next(f for f in out['fields'] if f['key'] == 'period')
        self.assertEqual(field['status'], 'risky')
        self.assertTrue(any(r['key'] == 'period' for r in out['rejected']))

    def test_bad_types_dropped(self):
        resume = {
            'adapter': 'zzz_onedragon', 'period': 'daily',
            'never_skip': 12345, 'tasks': ['bad'], 'markers': 'not-a-map',
        }
        out = ai_analyzer.clean_resume_draft(resume, {}, 'one_dragon', ADAPTERS)
        self.assertNotIn('never_skip', out['draft'])
        self.assertNotIn('tasks', out['draft'])
        self.assertNotIn('markers', out['draft'])
        # never_skip 与 tasks 进 rejected；markers 只在 fields 里标 rejected（见实现）
        self.assertEqual(len(out['rejected']), 2)
        markers_field = next(f for f in out['fields'] if f['key'] == 'markers')
        self.assertEqual(markers_field['status'], 'rejected')

    def test_single_string_coerced_to_list(self):
        # LLM 常把数组写成单个字符串，规整成单元素列表而不是丢弃
        out = ai_analyzer.clean_resume_draft(
            {'adapter': 'zzz_onedragon', 'period': 'daily', 'never_skip': '切换账号'},
            {}, 'one_dragon', ADAPTERS,
        )
        self.assertEqual(out['draft']['never_skip'], ['切换账号'])

    def test_task_illegal_period_dropped(self):
        resume = {
            'adapter': 'zzz_onedragon', 'period': 'daily',
            'tasks': {'notify': 'weekly', 'bad': 'monthly'},
        }
        out = ai_analyzer.clean_resume_draft(resume, {}, 'one_dragon', ADAPTERS)
        self.assertEqual(out['draft']['tasks'], {'notify': 'weekly'})
        self.assertIn('bad', next(f for f in out['fields'] if f['key'] == 'tasks')['reason'])

    def test_no_path_fields_generated(self):
        # 即便模型塞了路径字段，草案也不该带出去
        resume = {
            'adapter': 'zzz_onedragon', 'period': 'daily',
            'config_dir': 'evil/path', 'instance': '999', 'enabled': False,
        }
        out = ai_analyzer.clean_resume_draft(resume, {}, 'one_dragon', ADAPTERS)
        self.assertNotIn('config_dir', out['draft'])
        self.assertNotIn('instance', out['draft'])
        self.assertNotIn('enabled', out['draft'])


class DryRunResumeTests(unittest.TestCase):
    def _run(self, resume, records, fmt='bettergi'):
        with mock.patch.object(ai_analyzer.log_rules, 'get_profile', return_value={
            'id': 'p', 'name': '测试', 'probe': None,
        }), mock.patch.object(ai_analyzer.log_rules, 'load_records', return_value=(
            records, [Path('app.log')], False,
        )), mock.patch.object(ai_analyzer, '_available_adapters', return_value=ADAPTERS):
            return ai_analyzer.dry_run_resume('p', 'D:/logs', resume)

    def test_markers_hit_and_miss(self):
        resume = {
            'adapter': 'bettergi_onedragon', 'period': 'daily',
            'markers': {'领取邮件': ['邮件奖励', '绝不出现的证据']},
        }
        records = [_record('领取邮件奖励完成'), _record('邮件奖励到账')]
        payload = self._run(resume, records)
        markers = [i for i in payload['items'] if i['field'] == 'markers']
        by_value = {i['value']: i for i in markers}
        self.assertEqual(by_value['邮件奖励']['verdict'], 'pass')
        self.assertEqual(by_value['邮件奖励']['hits'], 2)
        self.assertEqual(by_value['绝不出现的证据']['verdict'], 'miss')
        self.assertFalse(payload['summary']['safe'])

    def test_adapter_unavailable_is_error(self):
        payload = self._run({'adapter': 'unknown_adapter', 'period': 'daily'}, [_record('x')])
        adapter = next(i for i in payload['items'] if i['field'] == 'adapter' and i['verdict'] == 'error')
        self.assertIn('不认识', adapter['reason'])
        self.assertFalse(payload['summary']['safe'])

    def test_adapter_format_mismatch_is_risk(self):
        # bettergi 适配器 + one_dragon 日志 → 风险提示（但 safe 不受影响，风险由人工确认）
        payload = self._run(
            {'adapter': 'bettergi_onedragon', 'period': 'daily'},
            [_record('日志', fmt='one_dragon')], fmt='one_dragon',
        )
        risks = [i for i in payload['items'] if i['verdict'] == 'risk']
        self.assertTrue(any('格式' in i['reason'] for i in risks))
        self.assertTrue(payload['summary']['safe'])

    def test_wildcard_never_skip(self):
        resume = {
            'adapter': 'bettergi_onedragon', 'period': 'daily',
            'never_skip': ['切换*', '不存在的任务'],
        }
        records = [_record('正在切换账号到 my')]
        payload = self._run(resume, records)
        items = [i for i in payload['items'] if i['field'] == 'never_skip']
        by_value = {i['value']: i for i in items}
        self.assertEqual(by_value['切换*']['verdict'], 'pass')
        self.assertEqual(by_value['不存在的任务']['verdict'], 'miss')

    def test_task_name_check(self):
        resume = {
            'adapter': 'zzz_onedragon', 'period': 'daily',
            'tasks': {'notify': 'weekly', 'ghost': 'weekly'},
        }
        records = [_record('运行应用 notify 完成', fmt='one_dragon')]
        payload = self._run(resume, records)
        items = [i for i in payload['items'] if i['field'] == 'tasks']
        by_label = {i['label']: i for i in items}
        self.assertEqual(by_label['notify']['verdict'], 'pass')
        self.assertEqual(by_label['ghost']['verdict'], 'miss')

    def test_all_pass_is_safe(self):
        resume = {
            'adapter': 'bettergi_onedragon', 'period': 'daily',
            'markers': {'领取邮件': ['邮件奖励']},
            'never_skip': ['切换账号'], 'tasks': {'周本': 'weekly'},
        }
        records = [
            _record('领取邮件奖励完成'), _record('切换账号'), _record('周本 开始'),
        ]
        payload = self._run(resume, records)
        self.assertTrue(payload['summary']['safe'])
        self.assertEqual(payload['summary']['error'], 0)
        self.assertEqual(payload['summary']['miss'], 0)

    def test_empty_resume_raises(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.dry_run_resume('p', 'D:/logs', {})


class _FakeResumeConfig:
    has_api_key = True
    api_key = 'fake'
    prompt_extra = ''
    model = 'fake-model'
    temperature = 0.2
    max_tokens = 1000
    timeout_seconds = 10
    verify_ssl = True
    chat_url = 'http://fake/v1/chat/completions'

    @property
    def max_sample_chars(self):
        return 8000


class AnalyzeResumeTests(unittest.TestCase):
    """analyze_resume 全链路打桩：只返回草案，绝不写文件。"""

    def setUp(self):
        self.profile = {
            'id': 'demo', 'name': '演示', 'probe': None,
            'resume': {'adapter': 'bettergi_onedragon', 'period': 'daily'},
        }

    def _analyze(self, model_output):
        chat_result = {
            'content': model_output, 'model': 'fake-model', 'elapsed_ms': 1200,
            'finish_reason': 'stop', 'truncated': False,
            'usage': {'prompt_tokens': 10, 'completion_tokens': 20, 'total_tokens': 30},
        }
        with mock.patch.object(ai_analyzer, 'AIConfig', lambda: _FakeResumeConfig()), \
             mock.patch.object(ai_analyzer.log_rules, 'get_profile', return_value=self.profile), \
             mock.patch.object(ai_analyzer.log_rules, 'load_records', return_value=(
                 [_record('领取邮件奖励'), _record('切换账号')], [Path('app.log')], False,
             )), \
             mock.patch.object(ai_analyzer, '_available_adapters', return_value=ADAPTERS), \
             mock.patch.object(ai_analyzer, 'call_chat', return_value=chat_result) as call, \
             mock.patch.object(ai_analyzer.log_rules, 'replace_resume') as replace:
            payload = ai_analyzer.analyze_resume('demo', 'D:/logs')
        return payload, call, replace

    def test_analyze_returns_draft_and_never_writes(self):
        output = (
            '{"resume": {"adapter": "bettergi_onedragon", "period": "weekly", '
            '"never_skip": ["切换*"], "tasks": {}, "markers": {"领取邮件": ["邮件奖励"]}}, '
            '"reasons": {"period": "周常任务多"}}'
        )
        payload, call, replace = self._analyze(output)
        self.assertEqual(payload['profile_id'], 'demo')
        self.assertEqual(payload['draft']['period'], 'weekly')
        self.assertEqual(payload['draft']['adapter'], 'bettergi_onedragon')
        self.assertTrue(payload['analysis_log'])
        self.assertIn('尚未写入规则文件', payload['analysis_log'][-1]['message'])
        call.assert_called_once()
        replace.assert_not_called()  # AI 不落盘

    def test_analyze_no_api_key_raises(self):
        with mock.patch.object(ai_analyzer, 'AIConfig', lambda: type('C', (), {'has_api_key': False})()):
            with self.assertRaises(ai_analyzer.AIAnalysisError):
                ai_analyzer.analyze_resume('demo', 'D:/logs')

    def test_prompt_includes_sample_and_adapters(self):
        output = '{"resume": {"adapter": "zzz_onedragon", "period": "daily"}, "reasons": {}}'
        payload, call, _ = self._analyze(output)
        messages = call.call_args.args[1]
        user_payload = messages[1]['content']
        self.assertIn('available_adapters', user_payload)
        self.assertIn('bettergi_onedragon', user_payload)
        self.assertIn('current_resume', user_payload)
        self.assertIn('sample', user_payload)


if __name__ == '__main__':
    unittest.main()
