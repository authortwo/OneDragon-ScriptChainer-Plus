"""阶段 0 只读验证：把日志分段映射到工具配置里的任务。

输出「若启用跳过会跳过哪些任务」，用来验证分段与映射是否可靠。
只读：不修改工具配置，不写任何文件。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

from script_chainer.services import log_rules
from script_chainer.services.resume_parser import RunSegment, TaskSegment, parse_runs

STATUS_SUCCESS = 'success'
STATUS_FAILED = 'failed'
STATUS_UNKNOWN = 'unknown'

DEFAULT_MARKERS: dict[str, tuple[str, ...]] = {
    '领取邮件': ('邮件：',),
    '合成树脂': ('合成"浓缩树脂"', '无需合成浓缩树脂'),
    '自动地脉花': ('开始导航到地脉花奖励', '奖励页面已尝试使用树脂'),
    '领取尘歌壶奖励': ('领取好感和宝钱',),
    '领取每日奖励': ('探索派遣', '纪行：'),
}
"""任务名 → 段内的执行证据，与 ``config/rules/*.yml`` 的 ``resume.markers`` 同源。

证据词要同时满足两点：只属于该任务（「浓缩树脂」在地脉花段里也会出现），
且能证明任务真的做了事而不只是进了界面（「前往合成台」不算，「合成"浓缩树脂"」才算）。
反例来自真机：「地脉花」出现在失败行「未找到对应的地脉花策略」里，
用它当特征会把一朵花都没打的空跑段判成确认成功。
"""


@dataclass
class TaskTable:
    """工具配置里的任务表（只读）。"""

    path: Path
    name: str
    order: list[str]
    definitions: dict[str, str]
    enabled: dict[str, bool]

    def enabled_ids(self) -> list[str]:
        return [tid for tid in self.order if self.enabled.get(tid)]

    def name_of(self, task_id: str) -> str:
        return self.definitions.get(task_id, '')


@dataclass
class TaskVerdict:
    """单个任务段的判定结果。"""

    segment_index: int
    task_id: str
    task_name: str
    status: str
    confidence: str
    closed: bool
    error_hits: list[str] = field(default_factory=list)
    reason: str = ''


@dataclass
class RunReport:
    """一次运行的映射结果与跳过模拟。"""

    run: RunSegment
    config_name: str
    declared_total: int | None
    configured_total: int
    verdicts: list[TaskVerdict] = field(default_factory=list)
    would_skip: list[str] = field(default_factory=list)
    wasted: list[str] = field(default_factory=list)
    note: str = ''


def load_task_table(path: Path) -> TaskTable:
    data = json.loads(path.read_text(encoding='utf-8-sig'))
    return TaskTable(
        path=path,
        name=str(data.get('Name') or path.stem),
        order=[str(item) for item in (data.get('TaskOrder') or [])],
        definitions={str(k): str(v) for k, v in (data.get('TaskDefinitions') or {}).items()},
        enabled={str(k): bool(v) for k, v in (data.get('TaskEnabledList') or {}).items()},
    )


def compile_patterns(patterns: list[str]) -> list[re.Pattern[str]]:
    """编译正则列表，无法编译的跳过并提示。"""
    compiled: list[re.Pattern[str]] = []
    for pattern in patterns:
        try:
            compiled.append(re.compile(pattern))
        except re.error:
            print(f'忽略无法编译的规则：{pattern}', file=sys.stderr)
    return compiled


def load_patterns(profile_id: str) -> tuple[list[re.Pattern[str]], list[re.Pattern[str]]]:
    """取规则集里的任务级失败与忽略正则，判定口径与运行时同源。"""
    fail_fast = log_rules.runtime_rules(profile_id)['fail_fast']
    return compile_patterns(fail_fast.get('error_patterns') or []), compile_patterns(
        fail_fast.get('ignore_patterns') or []
    )


def _error_hits(
    segment_lines: list[str],
    errors: list[re.Pattern[str]],
    ignores: list[re.Pattern[str]],
) -> list[str]:
    hits: list[str] = []
    for line in segment_lines:
        if any(pattern.search(line) for pattern in ignores):
            continue
        if any(pattern.search(line) for pattern in errors):
            hits.append(line.strip()[:120])
    return hits


def _confidence(segment: TaskSegment, task_name: str,
                markers: dict[str, tuple[str, ...]]) -> str:
    text = segment.text
    group_hit = task_name in segment.groups or f'配置组 "{task_name}"' in text
    declared = markers.get(task_name)
    if declared:
        hit = any(word in text for word in declared) or group_hit
        return 'high' if hit else 'low'
    if task_name and (task_name in text or group_hit):
        return 'high'
    return 'order'


def judge_run(
    run: RunSegment,
    table: TaskTable,
    errors: list[re.Pattern[str]],
    ignores: list[re.Pattern[str]],
    markers: dict[str, tuple[str, ...]] | None = None,
) -> list[TaskVerdict]:
    """把任务段按启用顺序映射到任务 id，并判定每个任务的状态。

    只有「段闭合 + 段内无失败规则 + 特征校验通过」才算确认成功；
    其余一律 unknown 或 failed，重跑时都不会被跳过。
    """
    markers = DEFAULT_MARKERS if markers is None else markers
    enabled = table.enabled_ids()
    declared_total = run.enabled_total if run.enabled_total is not None else run.one_dragon_total
    mismatch = declared_total is not None and declared_total != len(enabled)

    verdicts: list[TaskVerdict] = []
    for position, segment in enumerate(run.task_segments()):
        if position >= len(enabled):
            verdicts.append(TaskVerdict(
                segment_index=segment.index,
                task_id='',
                task_name='',
                status=STATUS_UNKNOWN,
                confidence='low',
                closed=segment.closed,
                reason='任务段数量超出配置启用任务数',
            ))
            continue

        task_id = enabled[position]
        task_name = table.name_of(task_id)
        hits = _error_hits(segment.lines, errors, ignores)
        confidence = _confidence(segment, task_name, markers)

        if hits:
            status = STATUS_FAILED
            reason = '段内命中任务级失败规则'
        elif not segment.closed:
            status = STATUS_UNKNOWN
            reason = '任务段未闭合（进程被打断）'
        elif confidence == 'low':
            status = STATUS_UNKNOWN
            reason = '段内没有该任务的执行证据（空跑或序号映射错位）'
        elif mismatch:
            status = STATUS_UNKNOWN
            reason = f'日志启用任务数 {declared_total} 与配置 {len(enabled)} 不一致'
        else:
            status = STATUS_SUCCESS
            reason = ''

        verdicts.append(TaskVerdict(
            segment_index=segment.index,
            task_id=task_id,
            task_name=task_name,
            status=status,
            confidence=confidence,
            closed=segment.closed,
            error_hits=hits,
            reason=reason,
        ))
    return verdicts


def simulate(
    runs: list[RunSegment],
    tables: dict[str, TaskTable],
    errors: list[re.Pattern[str]],
    ignores: list[re.Pattern[str]],
    markers: dict[str, tuple[str, ...]] | None = None,
) -> list[RunReport]:
    """按日志顺序累积「确认成功」的任务，模拟每轮重跑本可以跳过什么。

    确认成功的任务按「配置名 + 日期」分桶：日常任务第二天要重做，
    跨天的两次运行不能互相跳过。
    """
    confirmed: dict[tuple[str, str], set[str]] = {}
    reports: list[RunReport] = []

    for run in runs:
        table = tables.get(run.config_name)
        if table is None:
            reports.append(RunReport(
                run=run,
                config_name=run.config_name,
                declared_total=run.enabled_total,
                configured_total=0,
                note=f'找不到配置 {run.config_name}.json，无法映射',
            ))
            continue

        verdicts = judge_run(run, table, errors, ignores, markers)
        done = confirmed.setdefault((run.config_name, run.day), set())
        executed = [verdict for verdict in verdicts if verdict.task_id]

        reports.append(RunReport(
            run=run,
            config_name=run.config_name,
            declared_total=run.enabled_total if run.enabled_total is not None else run.one_dragon_total,
            configured_total=len(table.enabled_ids()),
            verdicts=verdicts,
            would_skip=[table.name_of(tid) for tid in table.enabled_ids() if tid in done],
            wasted=[verdict.task_name for verdict in executed if verdict.task_id in done],
        ))
        for verdict in executed:
            if verdict.status == STATUS_SUCCESS:
                done.add(verdict.task_id)
    return reports


def load_records(paths: list[str]) -> list[dict]:
    """读取多份日志，按文件名排序保证跨文件的时间顺序。"""
    records: list[dict] = []
    for path in paths:
        loaded, _files, _truncated = log_rules.load_records(path, None)
        records.extend(loaded)
    records.sort(key=lambda rec: str(rec.get('file') or ''))
    return records


def format_report(reports: list[RunReport]) -> str:
    lines: list[str] = []
    for order, report in enumerate(reports, start=1):
        run = report.run
        span = f'{run.start_time} → {run.end_time or "未收尾"}'
        lines.append(f'=== 运行 {order}/{len(reports)} · {report.config_name or "未知配置"} '
                     f'· {run.day or "日期未知"} · {run.file} · {span} ===')
        if not run.day:
            lines.append('  日志文件名取不到日期，跨日的成功任务会被算进同一桶')
        if report.note:
            lines.append(f'  {report.note}')
            continue
        lines.append(f'  日志启用任务数 {report.declared_total} / 配置启用任务数 {report.configured_total}'
                     f' / 任务段 {len(run.segments)}（收尾段 {len(run.segments) - len(run.task_segments())}）'
                     f' / 正常收尾 {"是" if run.all_done else "否"}')
        for verdict in report.verdicts:
            detail = verdict.reason or ''
            if verdict.error_hits:
                detail = f'{detail} 命中：{verdict.error_hits[0]}'
            lines.append(
                f'  段{verdict.segment_index:>2} {verdict.task_name or "(未映射)":<10} '
                f'{verdict.status:<8} 置信={verdict.confidence:<5} '
                f'闭合={"是" if verdict.closed else "否"} {detail}'
            )
        lines.append(f'  本轮若启用跳过可省：{"、".join(report.would_skip) or "无"}')
        lines.append(f'  本轮实际重跑了已完成任务：{"、".join(report.wasted) or "无"}')
        if run.summary:
            lines.append(f'  工具汇总：{run.summary}')
        lines.append('')
    return '\n'.join(lines)


def to_json(reports: list[RunReport]) -> str:
    payload = []
    for report in reports:
        run = report.run
        payload.append({
            'file': run.file,
            'day': run.day,
            'config_name': report.config_name,
            'start_time': run.start_time,
            'end_time': run.end_time,
            'all_done': run.all_done,
            'declared_total': report.declared_total,
            'configured_total': report.configured_total,
            'summary': run.summary,
            'note': report.note,
            'would_skip': report.would_skip,
            'wasted': report.wasted,
            'tasks': [
                {
                    'segment': verdict.segment_index,
                    'task_id': verdict.task_id,
                    'task_name': verdict.task_name,
                    'status': verdict.status,
                    'confidence': verdict.confidence,
                    'closed': verdict.closed,
                    'reason': verdict.reason,
                    'error_hits': verdict.error_hits,
                }
                for verdict in report.verdicts
            ],
        })
    return json.dumps(payload, ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description='阶段 0 只读验证：任务分段与跳过模拟')
    parser.add_argument('--log', nargs='+', required=True, help='工具日志文件或目录')
    parser.add_argument('--tool-config-dir', required=True, help='工具配置目录（只读）')
    parser.add_argument('--rules', default='bettergi', help='规则集 id，用于判定任务级失败')
    parser.add_argument('--json', action='store_true', help='输出 JSON')
    args = parser.parse_args(argv)

    try:
        records = load_records(args.log)
    except log_rules.RuleFileError as exc:
        print(f'读取日志失败：{exc}', file=sys.stderr)
        return 2

    runs = parse_runs(records)
    if not runs:
        print('日志里没有识别到任何一条龙运行', file=sys.stderr)
        return 1

    config_dir = Path(args.tool_config_dir)
    tables: dict[str, TaskTable] = {}
    for name in {run.config_name for run in runs if run.config_name}:
        path = config_dir / f'{name}.json'
        if path.is_file():
            tables[name] = load_task_table(path)

    try:
        errors, ignores = load_patterns(args.rules)
    except log_rules.RuleFileError as exc:
        print(f'读取规则集失败：{exc}', file=sys.stderr)
        return 2

    reports = simulate(runs, tables, errors, ignores)
    print(to_json(reports) if args.json else format_report(reports))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
