"""AI 日志规则分析的单元测试。

覆盖三层：密钥加解密与脱敏、样本抽取与草案解析（模型输出不可信，解析必须宽容、
校验必须严格）、以及规则文件写回（只改 rules 段、其余注释与参数逐字保留）。
所有用例都不联网，``call_chat`` 一律打桩。
"""

import json
import os
import re
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from script_chainer.config.ai_config import (  # noqa: E402
    AIConfig,
    decrypt_secret,
    encrypt_secret,
    mask_secret,
)
from script_chainer.services import ai_analyzer, log_rules  # noqa: E402


def _record(text, time='10:00:00', level='INF', fmt='maa'):
    return {'file': 'maafw.log', 'time': time, 'level': level, 'lines': [text], 'fmt': fmt}


class SecretTests(unittest.TestCase):
    def test_roundtrip(self):
        blob = encrypt_secret('sk-abcdef123456')
        self.assertTrue(blob.startswith(('dpapi:', 'plain:')))
        self.assertEqual(decrypt_secret(blob), 'sk-abcdef123456')

    def test_empty(self):
        self.assertEqual(encrypt_secret(''), '')
        self.assertEqual(decrypt_secret(''), '')

    def test_garbage_returns_empty(self):
        self.assertEqual(decrypt_secret('dpapi:not-base64!!'), '')

    def test_plaintext_passthrough(self):
        # 用户手改配置写成明文时也要能用，下次保存会自动加密
        self.assertEqual(decrypt_secret('sk-handwritten'), 'sk-handwritten')

    def test_mask(self):
        self.assertEqual(mask_secret(''), '')
        self.assertEqual(mask_secret('short'), '****')
        self.assertEqual(mask_secret('sk-abcdef123456'), 'sk-****3456')


class ConfigTests(unittest.TestCase):
    def test_chat_url_variants(self):
        config = AIConfig(is_mock=True)
        config.data = {'base_url': 'http://127.0.0.1:8002/v1'}
        self.assertEqual(config.chat_url, 'http://127.0.0.1:8002/v1/chat/completions')
        config.data = {'base_url': 'http://127.0.0.1:8002/v1/'}
        self.assertEqual(config.chat_url, 'http://127.0.0.1:8002/v1/chat/completions')
        config.data = {'base_url': 'http://h/v1/chat/completions'}
        self.assertEqual(config.chat_url, 'http://h/v1/chat/completions')
        # 留空回落到默认云端地址，避免界面一保存就变成空地址
        config.data = {}
        self.assertTrue(config.chat_url.endswith('/chat/completions'))

    def test_update_mode_fallback(self):
        config = AIConfig(is_mock=True)
        config.data = {'update_mode': 'rewrite'}
        self.assertEqual(config.update_mode, 'rewrite')
        config.data = {'update_mode': '乱七八糟'}
        self.assertEqual(config.update_mode, 'incremental')


class RedactTests(unittest.TestCase):
    def test_hides_secret_path_email_phone(self):
        text = (
            'api_key=sk-abcdef123456 请求 D:\\Games\\Secret\\a.py '
            'user@example.com 13812345678 Bearer eyJhbGciOiJIUzI1NiJ9abc'
        )
        out = ai_analyzer.redact(text)
        self.assertNotIn('sk-abcdef123456', out)
        self.assertNotIn('Games', out)
        self.assertNotIn('user@example.com', out)
        self.assertNotIn('13812345678', out)
        self.assertIn('<PATH>', out)

    def test_keeps_normal_message(self):
        text = '指令[ 兑换以太电池 ] 执行失败 返回状态 合成素材不足'
        self.assertEqual(ai_analyzer.redact(text), text)


class SampleTests(unittest.TestCase):
    def test_keeps_error_lines_outside_tail(self):
        records = [_record(f'第 {i} 行正常输出') for i in range(2000)]
        records[10] = _record('战斗失败：连续失败 5 次', level='ERR')
        text, meta = ai_analyzer.sample_log(records, max_chars=40000)
        self.assertIn('连续失败 5 次', text)
        self.assertEqual(meta['error_lines'], 1)
        self.assertEqual(meta['records'], 2000)
        self.assertGreater(meta['samples'], 0)

    def test_respects_char_budget(self):
        records = [_record('x' * 300) for _ in range(500)]
        text, meta = ai_analyzer.sample_log(records, max_chars=2000)
        self.assertLessEqual(len(text), 2000)
        self.assertTrue(meta['truncated'])

    def test_empty_log_raises(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.sample_log([], 4000)


class ParseTests(unittest.TestCase):
    def test_fenced_json(self):
        raw = '```json\n{"rules": [{"id": "a.b", "match": "失败", "level": "task"}]}\n```'
        rules = ai_analyzer.parse_draft(raw)
        self.assertEqual(rules[0]['match'], '失败')

    def test_json_with_chatter(self):
        raw = '好的，分析如下：\n{"rules":[{"id":"x","match":"超时"}]}\n以上。'
        self.assertEqual(ai_analyzer.parse_draft(raw)[0]['id'], 'x')

    def test_bare_array(self):
        raw = '[{"id": "x", "match": "卡死"}]'
        self.assertEqual(ai_analyzer.parse_draft(raw)[0]['match'], '卡死')

    def test_drops_items_without_match(self):
        raw = '{"rules": [{"id": "no-match"}, {"id": "ok", "match": "失败"}]}'
        rules = ai_analyzer.parse_draft(raw)
        self.assertEqual([item['id'] for item in rules], ['ok'])

    def test_garbage_raises(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.parse_draft('模型拒绝回答')
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.parse_draft('{"rules": []}')

    def test_salvage_truncated_json(self):
        """推理模型正文在收尾处被截断时，抢救已经写完的规则。"""
        raw = (
            '{"rules": ['
            '{"id": "a.one", "name": "第一条", "level": "task", "match": "失败一"}, '
            '{"id": "a.two", "name": "第二条", "level": "task", "match": "失败二"}, '
            '{"id": "a.three", "name": "第三条", "match": "卡死'
        )
        rules = ai_analyzer.parse_draft(raw)
        self.assertEqual([item['id'] for item in rules], ['a.one', 'a.two'])

    def test_salvage_ignores_incomplete_match(self):
        """match 还没写完的规则不能抢救，否则会写出半截正则。"""
        raw = '{"rules": [{"id": "ok", "match": "成功"}, {"id": "bad", "mat'
        rules = ai_analyzer.parse_draft(raw)
        self.assertEqual([item['id'] for item in rules], ['ok'])


class EvaluateTests(unittest.TestCase):
    def test_counts_hits_and_overlap(self):
        records = [
            _record('推送成功'),
            _record('推送成功'),
            _record('指令[ 打开并登录游戏 ] 执行失败'),
        ]
        ignore = [re.compile('推送成功')]
        rule = {'id': 'x', 'name': 'x', 'level': 'fatal', 'action': 'stop_chain',
                'match': '执行失败', 'hint': ''}
        result = ai_analyzer.evaluate_rule(rule, records, ignore)
        self.assertEqual(result['hits'], 1)
        self.assertEqual(result['overlap_ratio'], 0.0)

        noisy = dict(rule, match='推送成功')
        result = ai_analyzer.evaluate_rule(noisy, records, ignore)
        self.assertEqual(result['hits'], 2)
        self.assertEqual(result['overlap_ratio'], 1.0)

    def test_status_thresholds(self):
        self.assertEqual(ai_analyzer._status_for({}, 0, 0.0)[0], 'rejected')
        self.assertEqual(ai_analyzer._status_for({}, 5, 0.7)[0], 'risky')
        self.assertEqual(ai_analyzer._status_for({}, 5, 0.1)[0], 'ok')

    def test_invalid_regex_raises(self):
        with self.assertRaises(ValueError):
            ai_analyzer.evaluate_rule(
                {'match': '([', 'level': 'task', 'action': 'stop_task', 'id': 'x'}, [], []
            )


class DryRunTests(unittest.TestCase):
    """试跑用候选规则集自身的 ignore 作为误伤基准，并逐条给出判定。"""

    def _run(self, rules, records):
        with mock.patch.object(log_rules, 'get_profile', return_value={
            'id': 'p', 'name': '测试规则集', 'probe': None,
        }), mock.patch.object(log_rules, 'load_records', return_value=(
            records, [Path('a.log')], False,
        )):
            return ai_analyzer.dry_run('p', 'D:/logs', rules)

    def test_pass_risk_miss_verdicts(self):
        # 候选集里「推送成功」是 ignore，命中它的失败规则应判为误伤风险
        rules = [
            {'id': 'ok', 'name': '真失败', 'level': 'task', 'action': 'stop_task',
             'match': '执行失败', 'hint': ''},
            {'id': 'risky', 'name': '误伤正常输出', 'level': 'task', 'action': 'stop_task',
             'match': '推送成功', 'hint': ''},
            {'id': 'missed', 'name': '从不出现', 'level': 'task', 'action': 'stop_task',
             'match': '绝不出现的文本', 'hint': ''},
            {'id': 'ign', 'name': '忽略推送', 'level': 'ignore', 'action': 'continue',
             'match': '推送成功', 'hint': ''},
        ]
        records = [
            _record('指令执行失败'),
            _record('推送成功'),
            _record('推送成功'),
        ]
        payload = self._run(rules, records)
        by_id = {r['id']: r for r in payload['results']}
        self.assertEqual(by_id['ok']['verdict'], 'pass')
        self.assertEqual(by_id['ok']['hits'], 1)
        self.assertEqual(by_id['risky']['verdict'], 'risk')
        self.assertEqual(by_id['risky']['hits'], 2)
        self.assertEqual(by_id['missed']['verdict'], 'miss')
        self.assertEqual(by_id['ign']['verdict'], 'pass')  # ignore 自身不参与误伤统计
        self.assertFalse(payload['summary']['safe'])
        self.assertEqual(payload['summary']['risk'], 1)

    def test_risk_when_overlap_high(self):
        # ignore 规则与失败规则命中同一批日志 → 该失败规则判为误伤风险
        rules = [
            {'id': 'ign', 'name': '忽略', 'level': 'ignore', 'action': 'continue', 'match': '重试'},
            {'id': 'bad', 'name': '失败', 'level': 'task', 'action': 'stop_task', 'match': '重试'},
        ]
        records = [_record('重试中'), _record('重试中'), _record('重试')]
        payload = self._run(rules, records)
        bad = next(r for r in payload['results'] if r['id'] == 'bad')
        self.assertEqual(bad['verdict'], 'risk')
        self.assertGreaterEqual(bad['overlap_ratio'], 0.6)
        self.assertFalse(payload['summary']['safe'])

    def test_clean_rules_validation(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.clean_rules([])
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.clean_rules([{'id': 'x', 'match': '([', 'level': 'task'}])

    def test_missing_log_path_raises(self):
        with mock.patch.object(log_rules, 'get_profile', return_value={'id': 'p', 'name': 'p'}), \
             mock.patch.object(log_rules, 'load_records', side_effect=log_rules.RuleFileError('无日志')):
            with self.assertRaises(log_rules.RuleFileError):
                ai_analyzer.dry_run('p', 'no-such-path', [
                    {'id': 'x', 'match': 'x', 'level': 'task', 'action': '', 'name': ''},
                ])


class _FakeConfig:
    has_api_key = True
    api_key = 'fake'
    update_mode = 'incremental'
    max_sample_chars = 8000
    prompt_extra = ''
    model = 'fake-model'
    temperature = 0.2
    max_tokens = 1000
    timeout_seconds = 10
    verify_ssl = True
    chat_url = 'http://fake/v1/chat/completions'


_RULES_FILE = """\
# 头部说明：这段注释必须活下来
version: 3
id: demo
name: 演示规则集
description: 用于测试

fail_fast:
  enabled: true
  action: report
  grace_seconds: 45

loop:
  enabled: false

# 规则表
rules:
  # ===== 这一段注释会随 rules 段一起被重建 =====
  - id: old.rule
    name: 旧规则
    level: task
    action: stop_task
    match: 旧失败
    hits: 2
    hint: 旧的说明

# 尾段注释也必须保留
"""


class ApplyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / 'demo.yml').write_text(_RULES_FILE, encoding='utf-8')
        self.patch = mock.patch.object(log_rules, 'rules_dir', return_value=self.dir)
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_replace_keeps_header_and_tail(self):
        profile = ai_analyzer.apply_rules('demo', [{
            'id': 'new.rule', 'name': '新规则', 'level': 'fatal',
            'action': 'stop_chain', 'match': '严重失败', 'hint': '说明', 'hits': 3,
        }])
        text = (self.dir / 'demo.yml').read_text(encoding='utf-8')
        self.assertIn('# 头部说明：这段注释必须活下来', text)
        self.assertIn('fail_fast:', text)
        self.assertIn('# 尾段注释也必须保留', text)
        self.assertNotIn('old.rule', text)
        self.assertIn('new.rule', text)
        self.assertIn('version: 4', text)
        self.assertEqual([rule['id'] for rule in profile['rules']], ['new.rule'])
        # 备份文件留着旧内容
        backups = list(self.dir.glob('demo.yml.bak-*'))
        self.assertEqual(len(backups), 1)
        self.assertIn('old.rule', backups[0].read_text(encoding='utf-8'))

    def test_rejects_bad_regex(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.apply_rules('demo', [{
                'id': 'bad', 'name': 'bad', 'level': 'task',
                'action': 'stop_task', 'match': '([', 'hint': '',
            }])
        # 失败时不能动原文件
        self.assertIn('old.rule', (self.dir / 'demo.yml').read_text(encoding='utf-8'))

    def test_rejects_empty(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.apply_rules('demo', [])

    def test_rejects_unknown_level(self):
        with self.assertRaises(ai_analyzer.AIAnalysisError):
            ai_analyzer.apply_rules('demo', [{
                'id': 'x', 'name': 'x', 'level': 'weird',
                'action': 'stop_task', 'match': 'a', 'hint': '',
            }])

    def test_split_rules_block(self):
        header, tail = log_rules._split_rules_block(_RULES_FILE)
        self.assertTrue(header.rstrip().endswith('# 规则表'))
        self.assertIn('# 尾段注释也必须保留', tail)
        self.assertNotIn('old.rule', tail)


class AnalyzeTests(unittest.TestCase):
    def setUp(self):
        self.profile = {
            'id': 'demo',
            'name': '演示',
            'probe': {},
            'rules': [
                {'id': 'noise.push', 'name': '推送成功', 'level': 'ignore',
                 'action': 'continue', 'level_label': '忽略', 'action_label': '放行',
                 'match': '推送成功', 'hits': 1, 'hint': ''},
                {'id': 'old.rule', 'name': '旧规则', 'level': 'task',
                 'action': 'stop_task', 'level_label': '任务级', 'action_label': '跳过当前任务',
                 'match': '旧失败', 'hits': 0, 'hint': ''},
            ],
        }
        self.records = [
            _record('推送成功'),
            _record('推送成功'),
            _record('指令[ 打开并登录游戏 ] 执行失败'),
            _record('普通输出'),
        ]
        self.patches = [
            mock.patch.object(ai_analyzer, 'AIConfig', lambda: _FakeConfig()),
            mock.patch.object(log_rules, 'get_profile', lambda pid: dict(self.profile)),
            mock.patch.object(
                log_rules, 'load_records',
                lambda path, spec=None: (list(self.records), [Path('maafw.log')], False),
            ),
        ]
        for item in self.patches:
            item.start()

    def tearDown(self):
        for item in self.patches:
            item.stop()

    def _run(self, mode, payload):
        with mock.patch.object(
            ai_analyzer, 'call_chat',
            return_value={
                'content': json.dumps(payload, ensure_ascii=False),
                'model': 'fake', 'elapsed_ms': 12,
                'finish_reason': 'stop', 'truncated': False,
                'usage': {'prompt_tokens': 1, 'completion_tokens': 1, 'total_tokens': 2},
            },
        ):
            return ai_analyzer.analyze('demo', 'D:/logs', mode)

    def test_incremental_adds_new_and_keeps_existing(self):
        result = self._run('incremental', {'rules': [{
            'id': 'entry.login-failed', 'name': '登录失败', 'level': 'task',
            'action': 'stop_task', 'match': '打开并登录游戏 \\] 执行失败', 'hint': '登录链路断了',
        }]})
        origins = {entry['id']: entry['origin'] for entry in result['draft']}
        self.assertEqual(origins['entry.login-failed'], 'new')
        self.assertEqual(origins['noise.push'], 'existing')
        self.assertEqual(result['summary']['new'], 1)
        new_entry = next(item for item in result['draft'] if item['id'] == 'entry.login-failed')
        self.assertEqual(new_entry['hits'], 1)
        self.assertTrue(new_entry['selected_default'])
        # 现有规则默认也勾选，保证「写回 = 界面所见」
        self.assertTrue(all(item['selected_default'] for item in result['draft']))

    def test_zero_hit_rule_rejected(self):
        result = self._run('incremental', {'rules': [{
            'id': 'ghost', 'name': '幽灵', 'level': 'task',
            'action': 'stop_task', 'match': '日志里不存在的一行', 'hint': '',
        }]})
        self.assertEqual(result['summary']['rejected'], 1)
        self.assertFalse(any(entry['id'] == 'ghost' for entry in result['draft']))

    def test_noise_rule_marked_risky(self):
        result = self._run('incremental', {'rules': [{
            'id': 'noise.fail', 'name': '把推送当失败', 'level': 'task',
            'action': 'stop_task', 'match': '推送成功', 'hint': '',
        }]})
        entry = next(item for item in result['draft'] if item['id'] == 'noise.fail')
        self.assertEqual(entry['status'], 'risky')
        self.assertFalse(entry['selected_default'])
        self.assertEqual(result['summary']['risky'], 1)

    def test_rewrite_marks_dropped(self):
        result = self._run('rewrite', {'rules': [{
            'id': 'noise.push', 'name': '推送成功', 'level': 'ignore',
            'action': 'continue', 'match': '推送成功', 'hint': '',
        }]})
        origins = {entry['id']: entry['origin'] for entry in result['draft']}
        self.assertEqual(origins['noise.push'], 'unchanged')
        self.assertEqual(origins['old.rule'], 'dropped')
        dropped = next(item for item in result['draft'] if item['id'] == 'old.rule')
        self.assertFalse(dropped['selected_default'])

    def test_invalid_level_from_model_rejected(self):
        result = self._run('incremental', {'rules': [{
            'id': 'weird', 'name': 'weird', 'level': 'critical',
            'action': 'stop_task', 'match': '执行失败', 'hint': '',
        }]})
        self.assertEqual(result['summary']['rejected'], 1)

    def test_duplicate_ids_are_disambiguated(self):
        result = self._run('incremental', {'rules': [
            {'id': 'dup', 'name': 'a', 'level': 'task', 'action': 'stop_task',
             'match': '执行失败', 'hint': ''},
            {'id': 'dup', 'name': 'b', 'level': 'task', 'action': 'stop_task',
             'match': '推送成功', 'hint': ''},
        ]})
        ids = [entry['id'] for entry in result['draft']]
        self.assertEqual(len(ids), len(set(ids)))


class CallChatTests(unittest.TestCase):
    """call_chat 不应依赖打桩才成立；用假 requests.post 守住返回结构。"""

    def test_finish_reason_and_truncated(self):
        class _Resp:
            status_code = 200
            text = '{}'

            def json(self):
                return {
                    'choices': [{'finish_reason': 'length',
                                 'message': {'content': '{"rules": []}'}}],
                    'usage': {'prompt_tokens': 1, 'completion_tokens': 2, 'total_tokens': 3},
                }

        import types

        cfg = _FakeConfig()
        fake_requests = types.SimpleNamespace(post=mock.Mock(return_value=_Resp()))
        with mock.patch.dict(sys.modules, {'requests': fake_requests}):
            result = ai_analyzer.call_chat(cfg, [{'role': 'user', 'content': 'hi'}])
        self.assertEqual(result['finish_reason'], 'length')
        self.assertTrue(result['truncated'])


if __name__ == '__main__':
    unittest.main()
