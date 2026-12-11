"""失败重跑的任务账本。

只记「确认成功」的任务：状态不确定或失败的任务一律不记，重跑时自然会重新执行。
账本按「链 + 配置名 + 周期键」分桶：

- 同一周期内跨天的两次运行不能互相跳过（日常任务第二天要重做）；
- 两条链用同一个工具配置名时也不互相跳过 —— 它们的用途未必相同，
  一条链确认成功的任务不该让另一条链少跑。

账本是纯数据，不认识任何具体工具：任务 id 是什么由各工具的续跑适配器决定。
"""

from __future__ import annotations

import datetime
import json
import os
import time
from pathlib import Path

from one_dragon.utils import os_utils

KEEP_DAYS = 14
"""账本保留天数：超过的条目在读写时顺手清掉，避免文件无限增长。"""


def period_key(period: str, when: float | None = None) -> str:
    """按周期算出账本桶的键。

    Args:
        period: ``daily`` 按天、``weekly`` 按自然周（ISO 周）。
        when: 时间戳，缺省为当前时间。

    Returns:
        daily 返回 ``YYYYMMDD``，weekly 返回 ``YYYY-Www``。
    """
    moment = datetime.datetime.fromtimestamp(time.time() if when is None else when)
    if str(period).strip() == 'weekly':
        year, week, _weekday = moment.isocalendar()
        return f'{year:04d}-W{week:02d}'
    return moment.strftime('%Y%m%d')


def default_path() -> Path:
    """账本默认落在 ``config/state/resume_ledger.json``。"""
    return Path(os_utils.get_path_under_work_dir('config', 'state')) / 'resume_ledger.json'


class ResumeLedger:
    """记录并查询「已确认成功」的任务。"""

    def __init__(self, path: Path | None = None, keep_days: int = KEEP_DAYS):
        self.path = Path(path) if path is not None else default_path()
        self.keep_days = max(1, int(keep_days))
        self.buckets: dict[str, dict[str, dict]] = {}
        self.load()

    @staticmethod
    def _bucket(scope: str, config_key: str, period: str) -> str:
        """桶键用 ``|`` 拼接；配置名来自工具配置文件名，不可能含 ``|``，不会撞键。"""
        return f'{scope}|{config_key}|{period}'

    def load(self) -> None:
        """读取账本；文件损坏时按空账本处理，绝不让续跑因为一个坏文件整体失效。"""
        self.buckets = {}
        try:
            data = json.loads(self.path.read_text(encoding='utf-8'))
        except (OSError, ValueError):
            return
        buckets = data.get('buckets') if isinstance(data, dict) else None
        if not isinstance(buckets, dict):
            return
        for bucket, entries in buckets.items():
            if not isinstance(entries, dict):
                continue
            cleaned: dict[str, dict] = {}
            for task_id, entry in entries.items():
                if isinstance(entry, dict):
                    cleaned[str(task_id)] = {
                        'name': str(entry.get('name') or ''),
                        'at': float(entry.get('at') or 0),
                    }
            if cleaned:
                self.buckets[str(bucket)] = cleaned
        self.prune()

    def save(self) -> None:
        """写回账本；先写临时文件再替换，避免中途被打断留下半个 JSON。"""
        self.prune()
        payload = {'version': 1, 'buckets': self.buckets}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + '.tmp')
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
        os.replace(tmp, self.path)

    def confirmed_ids(self, scope: str, config_key: str, period: str) -> list[str]:
        """某个链的某个配置在某个周期里已确认成功的任务 id。"""
        return list(self.buckets.get(self._bucket(scope, config_key, period), {}))

    def confirm(self, scope: str, config_key: str, period: str, task_id: str, task_name: str,
                when: float | None = None) -> None:
        """登记一个确认成功的任务（重复登记只是刷新时间）。"""
        if not task_id:
            return
        bucket = self.buckets.setdefault(self._bucket(scope, config_key, period), {})
        bucket[task_id] = {
            'name': task_name,
            'at': time.time() if when is None else when,
        }

    def prune(self, now: float | None = None) -> int:
        """清掉过期条目，返回清理条数。"""
        moment = time.time() if now is None else now
        limit = moment - self.keep_days * 86400
        removed = 0
        for bucket in list(self.buckets):
            entries = self.buckets[bucket]
            for task_id in list(entries):
                if entries[task_id].get('at', 0) < limit:
                    del entries[task_id]
                    removed += 1
            if not entries:
                del self.buckets[bucket]
        return removed
