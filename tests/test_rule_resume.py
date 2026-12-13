"""规则集 resume 段写回测试。

覆盖写回路径的两个硬性要求：
- resume 在 rules 之前/之后都能安全切段，不碰其它段与注释；
- 增量提交只改指定键，注释原样保留，未提交的字段不丢。
"""

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'src'))

from fastapi import HTTPException  # noqa: E402

from script_chainer.services import log_rules  # noqa: E402
from script_chainer.webui.server import RuleResumeRequest, create_app  # noqa: E402


_RULE = """  - id: r1
    name: 规则
    level: task
    action: stop_task
    match: 失败
"""

_BEFORE = """version: 3
id: demo
name: 演示
games: ['Game.exe']
# resume 在 rules 之前（bettergi / maa 的布局）
resume:
  enabled: true
  adapter: zzz_onedragon
  # 这条注释记录设计原因，写回后必须活下来
  period: daily
  config_dir: config
  never_skip: ['a']
  # tasks 注释掉的例子也要保留
  # tasks:
  #   b: weekly

# 规则表注释
rules:
""" + _RULE + """# 尾部注释
"""

_AFTER = """version: 3
id: demo
name: 演示
games: ['Game.exe']
# 规则表注释
rules:
""" + _RULE + """# resume 在 rules 之后（zzz 的布局）
resume:
  enabled: true
  adapter: zzz_onedragon
  # 段内注释
  period: daily
  never_skip: ['x']
# 尾部注释
"""

_NO_RESUME = """version: 3
id: demo
name: 演示
games: ['Game.exe']
# 规则表注释
rules:
""" + _RULE + """# 尾部注释
"""


class SplitBlockTest(unittest.TestCase):
    def test_splits_resume_before_rules(self) -> None:
        header, body, tail = log_rules._split_top_level_block(_BEFORE, 'resume')
        self.assertIn('# resume 在 rules 之前', header)
        self.assertIn('  adapter: zzz_onedragon', body)
        self.assertIn('  # tasks:', body)
        self.assertIn('rules:', tail)
        self.assertIn('# 尾部注释', tail)

    def test_splits_resume_after_rules(self) -> None:
        header, body, tail = log_rules._split_top_level_block(_AFTER, 'resume')
        self.assertIn('rules:', header)
        self.assertIn('  never_skip:', body)
        self.assertIn('# 尾部注释', tail)

    def test_missing_block_raises(self) -> None:
        with self.assertRaises(log_rules.RuleFileError):
            log_rules._split_top_level_block(_NO_RESUME, 'resume')

    def test_rules_split_still_works(self) -> None:
        header, tail = log_rules._split_rules_block(_BEFORE)
        self.assertIn('resume:', header)
        self.assertIn('# 尾部注释', tail)


class ReplaceResumeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.patch = mock.patch.object(log_rules, 'rules_dir', return_value=self.dir)
        self.patch.start()
        self.addCleanup(self.patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def _write(self, text: str) -> Path:
        path = self.dir / 'demo.yml'
        path.write_text(text, encoding='utf-8')
        return path

    def test_incremental_update_keeps_comments_and_other_fields(self) -> None:
        path = self._write(_BEFORE)
        profile = log_rules.replace_resume('demo', {'period': 'weekly'})
        text = path.read_text(encoding='utf-8')
        # 只改了提交的键
        self.assertIn('  period: weekly', text)
        self.assertNotIn('  period: daily', text)
        # 注释与未提交的字段原样保留
        self.assertIn('# 这条注释记录设计原因', text)
        self.assertIn('  # tasks:', text)
        self.assertIn('  adapter: zzz_onedragon', text)
        self.assertIn("  never_skip: ['a']", text)
        # 其它段不碰
        self.assertIn('rules:', text)
        self.assertIn('  - id: r1', text)
        self.assertIn('# 尾部注释', text)
        self.assertEqual(profile['resume']['period'], 'weekly')
        self.assertEqual(profile['version'], 4)

    def test_update_after_rules_layout(self) -> None:
        path = self._write(_AFTER)
        log_rules.replace_resume('demo', {'enabled': False})
        text = path.read_text(encoding='utf-8')
        self.assertIn('  enabled: false', text)
        self.assertIn('  # 段内注释', text)
        self.assertIn('  - id: r1', text)
        self.assertIn('# 尾部注释', text)
        # 规则集依然可读，且 resume 关闭时不生成运行时声明
        self.assertFalse(log_rules.runtime_rules('demo')['resume'])

    def test_delete_key_with_none(self) -> None:
        path = self._write(_BEFORE)
        profile = log_rules.replace_resume('demo', {'never_skip': None})
        text = path.read_text(encoding='utf-8')
        self.assertNotIn('never_skip', text)
        self.assertNotIn('never_skip', profile['resume'])
        self.assertIn('  adapter: zzz_onedragon', text)

    def test_add_new_key_and_insert_missing_section(self) -> None:
        path = self._write(_NO_RESUME)
        profile = log_rules.replace_resume('demo', {
            'adapter': 'zzz_onedragon', 'refresh_offset': 4,
        })
        text = path.read_text(encoding='utf-8')
        self.assertIn('resume:', text)
        self.assertIn('  adapter: zzz_onedragon', text)
        self.assertIn('  refresh_offset: 4', text)
        # 插在 rules 前面，不破坏原有注释
        self.assertLess(text.index('resume:'), text.index('rules:'))
        self.assertIn('# 尾部注释', text)
        self.assertEqual(profile['resume']['refresh_offset'], 4)

    def test_invalid_period_does_not_touch_file(self) -> None:
        path = self._write(_BEFORE)
        with self.assertRaises(log_rules.RuleFileError):
            log_rules.replace_resume('demo', {'period': 'monthly'})
        self.assertEqual(path.read_text(encoding='utf-8'), _BEFORE)

    def test_empty_changes_does_not_touch_file(self) -> None:
        path = self._write(_BEFORE)
        with self.assertRaises(log_rules.RuleFileError):
            log_rules.replace_resume('demo', {})
        self.assertEqual(path.read_text(encoding='utf-8'), _BEFORE)

    def test_backup_keeps_old_content(self) -> None:
        path = self._write(_BEFORE)
        log_rules.replace_resume('demo', {'period': 'weekly'})
        backups = list(self.dir.glob('demo.yml.bak-*'))
        self.assertEqual(len(backups), 1)
        self.assertIn('  period: daily', backups[0].read_text(encoding='utf-8'))

    def test_runtime_rules_reflect_written_declaration(self) -> None:
        self._write(_BEFORE)
        log_rules.replace_resume('demo', {
            'never_skip': ['切换*'], 'tasks': {'notify': 'weekly'},
        })
        params = log_rules.runtime_rules('demo')['resume']
        self.assertEqual(params['never_skip'], ['切换*'])
        self.assertEqual(params['tasks'], {'notify': 'weekly'})
        self.assertEqual(params['adapter'], 'zzz_onedragon')


class ResumeRulesApiTest(unittest.TestCase):
    """接口与 rules/AI 写回路径独立，且用增量 changes。"""

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / 'demo.yml').write_text(_BEFORE, encoding='utf-8')
        patch = mock.patch.object(log_rules, 'rules_dir', return_value=self.dir)
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)
        self.app = create_app()

    def _endpoint(self, path: str, method: str = 'GET'):
        return next(
            route.endpoint for route in self.app.routes
            if getattr(route, 'path', '') == path
            and method in getattr(route, 'methods', set())
            and hasattr(route, 'endpoint')
        )

    def test_get_returns_declaration(self) -> None:
        data = self._endpoint('/api/resume-rules')(profile_id='demo')
        self.assertEqual(data['profile_id'], 'demo')
        self.assertEqual(data['version'], 3)
        self.assertEqual(data['resume']['adapter'], 'zzz_onedragon')

    def test_post_updates_only_submitted_keys(self) -> None:
        result = self._endpoint('/api/resume-rules', 'POST')(
            RuleResumeRequest(profile_id='demo', changes={'period': 'weekly'}),
        )
        self.assertEqual(result['profile']['resume']['period'], 'weekly')
        self.assertEqual(result['profile']['resume']['adapter'], 'zzz_onedragon')
        text = (self.dir / 'demo.yml').read_text(encoding='utf-8')
        self.assertIn('# 这条注释记录设计原因', text)
        # 规则集列表也刷新，界面下拉能立刻看到新版本
        self.assertEqual(
            next(p for p in result['profiles'] if p['id'] == 'demo')['version'], 4,
        )

    def test_post_rejects_bad_declaration(self) -> None:
        with self.assertRaises(HTTPException) as caught:
            self._endpoint('/api/resume-rules', 'POST')(
                RuleResumeRequest(profile_id='demo', changes={'period': 'monthly'}),
            )
        self.assertEqual(caught.exception.status_code, 400)
        self.assertIn('period', (self.dir / 'demo.yml').read_text(encoding='utf-8'))

    def test_get_unknown_profile_is_404(self) -> None:
        with self.assertRaises(HTTPException) as caught:
            self._endpoint('/api/resume-rules')(profile_id='missing')
        self.assertEqual(caught.exception.status_code, 404)


if __name__ == '__main__':
    unittest.main()
