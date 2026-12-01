"""运行报告来源合并测试。

定时调度只写 last-plan.json，GUI 手动运行只写 last-report.json；
界面必须展示两者中结束时间最新的那份，不能停留在旧的手动运行报告。
"""

import datetime
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from script_chainer.webui import server


def _report(chain: str, ended_at: str, exit_code: int = 0) -> dict:
    return {
        'chain': chain,
        'started_at': ended_at,
        'ended_at': ended_at,
        'exit_code': exit_code,
        'duration_sec': 600.0,
        'summary': {'ok': 4, 'fail': 0, 'total': 4},
        'scripts': [],
    }


class LatestReportTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.state_dir = Path(self._tmp.name)
        self._patcher = mock.patch.object(
            server, '_state_dir', return_value=self.state_dir,
        )
        self._patcher.start()
        self.addCleanup(self._patcher.stop)
        self.addCleanup(self._tmp.cleanup)

    def _write(self, name: str, data: dict) -> None:
        (self.state_dir / name).write_text(
            json.dumps(data, ensure_ascii=False), encoding='utf-8',
        )

    def test_scheduled_plan_wins_over_stale_manual_report(self):
        """复现 bug：手动报告停在三天前，调度报告是今天。"""
        self._write('last-report.json', _report('日常', '2026-11-28T16:18:42'))
        self._write('last-plan.json', {
            'date': '2026-12-01',
            'exit_code': 0,
            'chains': [{'chain': '日常', 'exit_code': 0,
                        'report': _report('日常', '2026-12-01T05:43:58')}],
        })
        payload = server.latest_report()
        self.assertEqual(payload['report']['ended_at'], '2026-12-01T05:43:58')
        self.assertEqual(Path(payload['path']).name, 'last-plan.json')
        self.assertIsNotNone(payload['updated_at'])

    def test_manual_report_wins_when_newer(self):
        """手动运行比调度新时仍展示手动报告。"""
        self._write('last-report.json', _report('周常', '2026-12-01T07:10:00'))
        self._write('last-plan.json', {
            'chains': [{'chain': '日常',
                        'report': _report('日常', '2026-12-01T05:43:58')}],
        })
        payload = server.latest_report()
        self.assertEqual(payload['report']['chain'], '周常')
        self.assertEqual(Path(payload['path']).name, 'last-report.json')

    def test_latest_chain_in_plan_is_chosen(self):
        """计划里多条链时取结束最晚的一条。"""
        self._write('last-plan.json', {
            'chains': [
                {'chain': '周常', 'report': _report('周常', '2026-12-01T04:00:00')},
                {'chain': '日常', 'report': _report('日常', '2026-12-01T05:43:58')},
            ],
        })
        payload = server.latest_report()
        self.assertEqual(payload['report']['chain'], '日常')

    def test_empty_state_returns_none(self):
        payload = server.latest_report()
        self.assertIsNone(payload['report'])
        self.assertIsNone(payload['updated_at'])
        self.assertTrue(payload['path'].endswith('last-report.json'))

    def test_broken_json_is_ignored(self):
        (self.state_dir / 'last-report.json').write_text('{ bad json', encoding='utf-8')
        self._write('last-plan.json', {
            'chains': [{'chain': '日常',
                        'report': _report('日常', '2026-12-01T05:43:58')}],
        })
        payload = server.latest_report()
        self.assertEqual(payload['report']['chain'], '日常')

    def test_report_status_today_uses_plan(self):
        """今日状态兜底也要认调度报告，否则会误判「今天没跑」。"""
        self._write('last-report.json', _report('日常', '2026-11-28T16:18:42'))
        self._write('last-plan.json', {
            'chains': [{'chain': '日常', 'exit_code': 0,
                        'report': _report('日常', '2026-12-01T05:43:58')}],
        })
        today = datetime.date(2026, 12, 1)
        with mock.patch.object(server, 'status_from_exit_code', return_value='completed'):
            status = server._report_status_today(today)  # noqa: SLF001
        self.assertEqual(status, ('completed', '日常'))

    def test_report_status_today_rejects_stale_report(self):
        """两份报告都不是今天时返回 None。"""
        self._write('last-report.json', _report('日常', '2026-11-28T16:18:42'))
        self._write('last-plan.json', {
            'chains': [{'chain': '日常',
                        'report': _report('日常', '2026-11-30T05:11:00')}],
        })
        self.assertIsNone(server._report_status_today(datetime.date(2026, 12, 1)))  # noqa: SLF001


if __name__ == '__main__':
    unittest.main()
