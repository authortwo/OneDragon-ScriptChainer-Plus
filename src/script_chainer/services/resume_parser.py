"""工具日志的任务分段解析（只读）。

把工具日志切成「一次运行 → 若干任务段」，供后续判断哪些任务确认成功。
阶段 0 只读：不读工具配置，不写任何文件。

标志行一律用 ``search`` 匹配，容忍前缀 —— 运行器会把工具输出改写成
``[脚本] [04:25:29 INF] 启用一条龙配置：linr``，解析必须两种排版都能认。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable

_CONFIG_ARG = re.compile(r'参数指定的一条龙配置[：:]\s*(\S+)')
_CONFIG_ENABLED = re.compile(r'启用一条龙配置[：:]\s*(\S+)')
_ENABLED_TOTAL = re.compile(r'启用任务总数量[：:]\s*(\d+)')
_ONE_DRAGON_TOTAL = re.compile(r'启用一条龙任务的数量[：:]\s*(\d+)')
_GROUP_TOTAL = re.compile(r'启用配置组任务的数量[：:]\s*(\d+)')
_PROGRESS = re.compile(r'(一条龙任务执行|配置组任务执行)[：:]\s*(\d+)/(\d+)')
_GROUP_LOAD = re.compile(r'配置组\s*"([^"]+)"\s*加载完成')
_TASK_START = re.compile(r'→\s*"任务启动')
_TASK_END = re.compile(r'→\s*"任务结束')
_SUMMARY = re.compile(r'一条龙结束汇总[：:]\s*(.*)')
_ALL_DONE = re.compile(r'一条龙和配置组任务结束')
_FILE_DATE = re.compile(r'(\d{4})-?(\d{2})-?(\d{2})')


def day_of_file(name: str) -> str:
    """从日志文件名取日期（``YYYYMMDD``），取不到返回空串。

    账本按天失效，跨天的两次运行不能互相跳过；日志正文只有时分秒，
    只能靠文件名判断属于哪一天。
    """
    for found in _FILE_DATE.finditer(name):
        year, month, day = (int(part) for part in found.groups())
        if 2000 <= year <= 2099 and 1 <= month <= 12 and 1 <= day <= 31:
            return f'{year:04d}{month:02d}{day:02d}'
    return ''


@dataclass
class TaskSegment:
    """一次任务启动到任务结束之间的日志段。"""

    index: int
    file: str
    start_time: str
    end_time: str = ''
    closed: bool = False
    is_summary: bool = False
    groups: list[str] = field(default_factory=list)
    """本段启动前加载的配置组，用于校验配置组任务。

    ``配置组 "X" 加载完成`` 打在任务启动之前，不属于任何段的正文，
    不单独记下来就无从判断这一段是不是配置组任务。
    """
    lines: list[str] = field(default_factory=list)

    @property
    def text(self) -> str:
        return '\n'.join(self.lines)


@dataclass
class RunSegment:
    """一次工具运行（一条龙的一次完整调度）。"""

    file: str
    start_time: str
    day: str = ''
    config_name: str = ''
    end_time: str = ''
    enabled_total: int | None = None
    one_dragon_total: int | None = None
    group_total: int | None = None
    progress: list[tuple[str, int, int]] = field(default_factory=list)
    groups: list[str] = field(default_factory=list)
    segments: list[TaskSegment] = field(default_factory=list)
    all_done: bool = False
    summary: str = ''

    def task_segments(self) -> list[TaskSegment]:
        """参与任务映射的段：收尾的汇总段不算任务。"""
        return [seg for seg in self.segments if not seg.is_summary]


def parse_runs(records: Iterable[dict]) -> list[RunSegment]:
    """把日志记录切成运行段。

    记录格式与 :func:`script_chainer.services.log_rules.load_records` 一致：
    ``{'file', 'time', 'level', 'lines', 'fmt'}``。
    """
    runs: list[RunSegment] = []
    run: RunSegment | None = None
    current: TaskSegment | None = None
    pending_groups: list[str] = []

    for rec in records:
        text = '\n'.join(rec.get('lines') or []).strip()
        if not text:
            continue
        file = str(rec.get('file') or '')
        clock = str(rec.get('time') or '')

        arg = _CONFIG_ARG.search(text)
        if arg:
            if run is not None:
                runs.append(run)
            run = RunSegment(file=file, start_time=clock, day=day_of_file(file),
                             config_name=arg.group(1))
            current = None
            pending_groups = []
            continue

        enabled = _CONFIG_ENABLED.search(text)
        if enabled:
            if run is None:
                run = RunSegment(file=file, start_time=clock, day=day_of_file(file))
            if not run.config_name:
                run.config_name = enabled.group(1)
        if run is None:
            continue

        found = _ENABLED_TOTAL.search(text)
        if found:
            run.enabled_total = int(found.group(1))
        found = _ONE_DRAGON_TOTAL.search(text)
        if found:
            run.one_dragon_total = int(found.group(1))
        found = _GROUP_TOTAL.search(text)
        if found:
            run.group_total = int(found.group(1))
        found = _PROGRESS.search(text)
        if found:
            run.progress.append((found.group(1), int(found.group(2)), int(found.group(3))))
        found = _GROUP_LOAD.search(text)
        if found:
            run.groups.append(found.group(1))
            if current is not None:
                current.groups.append(found.group(1))
            else:
                pending_groups.append(found.group(1))
        found = _SUMMARY.search(text)
        if found:
            run.summary = found.group(1).strip()

        if _TASK_START.search(text):
            current = TaskSegment(
                index=len(run.segments) + 1,
                file=file,
                start_time=clock,
                groups=pending_groups,
            )
            pending_groups = []
            run.segments.append(current)
        if current is not None:
            current.lines.append(text)
            if _SUMMARY.search(text) or _ALL_DONE.search(text):
                current.is_summary = True
        if _ALL_DONE.search(text):
            run.all_done = True
            run.end_time = clock
        if _TASK_END.search(text) and current is not None:
            current.closed = True
            current.end_time = clock
            current = None

    if run is not None:
        runs.append(run)
    return runs
