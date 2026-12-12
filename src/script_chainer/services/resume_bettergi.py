"""BetterGI 一条龙的失败重跑续跑适配器（临时配置副本）。

流程：

1. 启动前：把原配置复制成 ``__sc_resume_<原名>.json``，把账本里已确认成功的任务
   禁用掉；备份 ``User/config.json`` 后把 ``selectedOneDragonFlowConfigName``
   指向副本；然后用副本名启动工具。
2. 运行中：自检工具日志 —— 出现「未找到，请检查。」、启用的配置名不是副本名、
   或启用任务数与预期不符，立刻终止并判配置错误。
3. 结束后：按本次新增的工具日志判定哪些任务确认成功并记账，再还原
   ``User/config.json``，并把工具写在副本上的运行期状态合并回原配置
   （合并不安全时改为归档副本），最后删除副本。

实测前提（2026-12-11）：

- 工具按「命令行参数 = 文件名 = Name 字段」三者一致定位配置，对不上就报
  「未找到，请检查。」并**回落**执行 ``selectedOneDragonFlowConfigName`` 指向的配置。
  因此副本的 Name 必须改成副本名，selected 也必须指向副本 —— 否则一旦回落就会
  跑掉真实配置，重复执行任务。
- 工具成功启用配置后会把 ``User/config.json`` 的 selected 改写成命令行给的配置名，
  所以必须备份并还原。
- 启用任务数为 0 时工具打印「没有配置,退出执行!」直接结束，不启动游戏。
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shlex
import time
from pathlib import Path

from one_dragon.utils import os_utils
from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import log_rules, resume, run_verdict
from script_chainer.services.resume_ledger import ResumeLedger, period_key
from script_chainer.services.resume_parser import parse_runs
from script_chainer.services.resume_probe import (
    DEFAULT_MARKERS,
    STATUS_SUCCESS,
    TaskTable,
    compile_patterns,
    judge_run,
)

log = logging.getLogger(__name__)

ADAPTER = 'bettergi_onedragon'
COPY_PREFIX = '__sc_resume_'
COMMAND = 'startonedragon'
BACKUP_SUFFIX = '.user.json'
ARCHIVE_SUFFIX = '.copy.json'
RESTORE_ATTEMPTS = 3
MANAGED_KEYS = ('Name', 'TaskEnabledList', 'NextTaskId')
"""续跑自己改写或清空的字段：状态回写时一律不碰，否则原配置会被副本污染。"""

_NOT_FOUND = re.compile(r'未找到，请检查')
_CONFIG_ENABLED = re.compile(r'启用一条龙配置[：:]\s*(\S+)')
_ENABLED_TOTAL = re.compile(r'启用任务总数量[：:]\s*(\d+)')


def _state_dir() -> Path:
    """续跑自己的状态目录：放 User/config.json 的备份与回写不了的副本。"""
    return Path(os_utils.get_path_under_work_dir('config', 'state', 'resume'))


def _table_from_data(data: dict, path: Path) -> TaskTable:
    return TaskTable(
        path=path,
        name=str(data.get('Name') or path.stem),
        order=[str(item) for item in (data.get('TaskOrder') or [])],
        definitions={str(k): str(v) for k, v in (data.get('TaskDefinitions') or {}).items()},
        enabled={str(k): bool(v) for k, v in (data.get('TaskEnabledList') or {}).items()},
    )


def _config_error(summary: str) -> run_verdict.ScriptOutcome:
    return run_verdict.ScriptOutcome(
        run_verdict.CONFIG_ERROR,
        end_reason=run_verdict.END_REASON_CONFIG_ERROR,
        error_summary=summary,
    )


def _detect_indent(text: str) -> int:
    for line in text.splitlines()[1:]:
        stripped = line.lstrip(' ')
        if stripped and stripped != line:
            return len(line) - len(stripped)
    return 2


def _dump_like(data: dict, sample: bytes) -> bytes:
    """按原文件的排版（BOM、换行、缩进、结尾换行）把配置写回去。

    状态回写只该改值，不该让配置文件换一身排版。
    """
    text = sample.decode('utf-8-sig')
    newline = '\r\n' if '\r\n' in text else '\n'
    body = json.dumps(data, ensure_ascii=False, indent=_detect_indent(text))
    if newline != '\n':
        body = body.replace('\n', newline)
    if text.endswith('\n'):
        body += newline
    raw = body.encode('utf-8')
    if sample.startswith(b'\xef\xbb\xbf'):
        raw = b'\xef\xbb\xbf' + raw
    return raw


class BetterGiResumeSession(resume.ResumeSession):
    """一次 BetterGI 一条龙运行的续跑会话。"""

    def __init__(self, script_config: ScriptConfig, spec: dict, ledger: ResumeLedger,
                 chain_name: str = ''):
        self.script_config = script_config
        self.spec = spec
        self.ledger = ledger
        self.scope = str(chain_name or '')

        tool_dir = Path(script_config.script_path).parent if script_config.script_path else Path('.')
        self.config_dir = tool_dir / str(spec.get('config_dir') or 'User/OneDragon')
        self.user_config_path = tool_dir / str(spec.get('user_config') or 'User/config.json')
        self.log_dir = tool_dir / str(spec.get('log_dir') or 'log')
        self.default_period = str(spec.get('period') or 'daily')
        self.task_periods: dict[str, str] = {
            str(name): str(value)
            for name, value in (spec.get('tasks') or {}).items()
        }
        self.merge_state = spec.get('merge_state', True) is not False
        state_keys = [str(item).strip() for item in (spec.get('state_keys') or []) if str(item).strip()]
        self.state_keys = tuple(state_keys) or None
        self.never_skip: tuple[str, ...] = tuple(
            str(item).strip() for item in (spec.get('never_skip') or []) if str(item).strip()
        )
        # 任务名 → 段内执行证据。留空时回落到内置默认（与 config/rules/bettergi.yml 同源）；
        # 不能留成空表 —— 空表等于取消证据校验，空跑段会被判成确认成功。
        declared = {
            str(name): tuple(str(word).strip() for word in (words or []) if str(word).strip())
            for name, words in (spec.get('markers') or {}).items()
        }
        self.markers: dict[str, tuple[str, ...]] = {
            name: words for name, words in declared.items() if words
        } or {str(name): tuple(words) for name, words in DEFAULT_MARKERS.items()}

        fail_fast = script_config.fail_fast if isinstance(script_config.fail_fast, dict) else {}
        self.errors = compile_patterns(fail_fast.get('error_patterns') or [])
        self.ignores = compile_patterns(fail_fast.get('ignore_patterns') or [])

        self.original_name = ''
        self.copy_name = ''
        self.expected_total = 0
        self._tokens: list[str] = []
        self._source_path: Path | None = None
        self._source_bytes: bytes | None = None
        self._copy_path: Path | None = None
        self._copy_table: TaskTable | None = None
        self._user_backup: bytes | None = None
        self._backup_path: Path | None = None
        self._log_path = self.log_dir / f'better-genshin-impact{time.strftime("%Y%m%d")}.log'
        self._offset = 0
        self._scan_offset = 0
        self._enabled_name_ok = False
        self._total_ok = False
        self._verified = False
        self._finished = False

    # ------------------------------------------------------------------
    # 启动前
    # ------------------------------------------------------------------

    def prepare(self) -> resume.ResumePreparation:
        if not self._parse_arguments():
            return resume.ResumePreparation(
                error=(
                    '续跑声明与启动参数不匹配：需要形如 '
                    f'"{COMMAND} <配置名>" 的启动参数，当前为 '
                    f'{self.script_config.script_arguments!r}'
                )
            )

        self._recover()

        source = self.config_dir / f'{self.original_name}.json'
        if not source.is_file():
            return resume.ResumePreparation(error=f'找不到工具配置 {source}')
        try:
            self._source_bytes = source.read_bytes()
            data = json.loads(self._source_bytes.decode('utf-8-sig'))
        except (OSError, ValueError) as exc:
            return resume.ResumePreparation(error=f'读取工具配置失败 {source}：{exc}')
        self._source_path = source

        table = _table_from_data(data, source)
        enabled = table.enabled_ids()
        confirmed = [
            task_id for task_id in enabled
            if task_id in self.ledger.confirmed_ids(
                self.scope, self.original_name, self._period_key(table.name_of(task_id))
            )
        ]
        # 不可跳过的任务即使确认成功也照常执行：切换账号这类任务改的是「当前是哪个账号」，
        # 别的运行随时可能把它改掉，跳过就会把后面的任务跑到别人的账号上。
        forced = {task_id for task_id in confirmed if self._is_never_skip(table.name_of(task_id))}
        forced_names = [table.name_of(task_id) or task_id for task_id in confirmed if task_id in forced]
        confirmed = [task_id for task_id in confirmed if task_id not in forced]
        skipped = [table.name_of(task_id) or task_id for task_id in confirmed]

        if len(confirmed) == len(enabled):
            return resume.ResumePreparation(
                nothing_to_run=True,
                skipped=skipped,
                notes=[
                    f'一条龙「{self.original_name}」的 {len(enabled)} 个任务'
                    f'在本周期均已确认成功，跳过启动工具'
                ],
            )

        if not self.user_config_path.is_file():
            return resume.ResumePreparation(
                error=f'找不到工具全局配置 {self.user_config_path}，无法防止回落执行真实配置'
            )

        copy_data = dict(data)
        copy_data['Name'] = self.copy_name
        enabled_map = {str(k): bool(v) for k, v in (data.get('TaskEnabledList') or {}).items()}
        for task_id in confirmed:
            enabled_map[task_id] = False
        copy_data['TaskEnabledList'] = enabled_map
        # 工具的续跑标记会把执行起点挪到上次中断处，与「按启用列表跑」冲突，清掉更可控
        copy_data['NextTaskId'] = ''

        self._copy_path = self.config_dir / f'{self.copy_name}.json'
        try:
            self._copy_path.write_text(
                json.dumps(copy_data, ensure_ascii=False, indent=2), encoding='utf-8'
            )
            self._backup_user_config()
        except OSError as exc:
            self._discard_copy()
            return resume.ResumePreparation(error=f'写入续跑副本失败：{exc}')

        self._copy_table = _table_from_data(copy_data, self._copy_path)
        self.expected_total = len(enabled) - len(confirmed)
        self._offset = self._log_path.stat().st_size if self._log_path.is_file() else 0
        self._scan_offset = self._offset

        arguments = ' '.join([*self._tokens[:-1], self.copy_name])
        owner = f'链「{self.scope}」的' if self.scope else ''
        notes = [
            f'续跑：{owner}一条龙「{self.original_name}」已确认成功 '
            f'{len(confirmed)} 个任务，本次跳过：{"、".join(skipped) or "无"}'
        ]
        if forced_names:
            notes.append(f'不可跳过的任务照常执行：{"、".join(forced_names)}')
        return resume.ResumePreparation(arguments=arguments, skipped=skipped, notes=notes)

    def _is_never_skip(self, task_name: str) -> bool:
        """任务名是否命中 ``resume.never_skip``（支持 ``*`` 通配，如 ``切换*``）。"""
        name = str(task_name or '')
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.never_skip)

    def _period_key(self, task_name: str) -> str:
        """任务自己的账本周期键：规则集可用 ``resume.tasks`` 让某个任务按周记账。"""
        return period_key(self.task_periods.get(task_name, self.default_period))

    def _parse_arguments(self) -> bool:
        """从启动参数里取出原配置名，参数形态不对就放弃续跑。"""
        raw = (self.script_config.script_arguments or '').strip()
        if not raw:
            return False
        try:
            tokens = shlex.split(raw, posix=False)
        except ValueError:
            return False
        if len(tokens) < 2:
            return False
        if tokens[0].strip('"\'').lower() != COMMAND:
            return False
        name = tokens[-1].strip('"\'')
        if not name:
            return False
        self._tokens = [token.strip('"\'') for token in tokens]
        self.original_name = name
        self.copy_name = f'{COPY_PREFIX}{name}'
        return True

    def _backup_user_config(self) -> None:
        """备份 User/config.json 并把 selected 指向副本。

        备份同时落到磁盘：进程被打断时，下一次启动会先把原件还原回去。
        """
        raw = self.user_config_path.read_bytes()
        self._user_backup = raw
        self._backup_path = _state_dir() / f'{self.copy_name}{BACKUP_SUFFIX}'
        self._backup_path.write_bytes(raw)

        data = json.loads(raw.decode('utf-8-sig'))
        data['selectedOneDragonFlowConfigName'] = self.copy_name
        self.user_config_path.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8'
        )

    def _recover(self) -> None:
        """还原上次被打断留下的现场：User/config.json 备份与残留副本。"""
        state_dir = _state_dir()
        for backup in sorted(state_dir.glob(f'{COPY_PREFIX}*{BACKUP_SUFFIX}')):
            copy_name = backup.name[: -len(BACKUP_SUFFIX)]
            try:
                self.user_config_path.write_bytes(backup.read_bytes())
                log.warning('已还原上次中断留下的 %s', self.user_config_path)
            except OSError:
                log.error('还原 %s 失败', self.user_config_path, exc_info=True)
                continue
            backup.unlink(missing_ok=True)
            self._archive_copy(self.config_dir / f'{copy_name}.json')

    def _discard_copy(self, path: Path | None = None) -> None:
        target = path or self._copy_path
        if target is not None:
            target.unlink(missing_ok=True)
        if path is None:
            self._copy_path = None
            self._copy_table = None

    # ------------------------------------------------------------------
    # 运行中自检
    # ------------------------------------------------------------------

    def check(self) -> run_verdict.ScriptOutcome | None:
        if self._verified or self._copy_path is None:
            return None

        records, size = log_rules.load_records_tail(str(self._log_path), self._scan_offset)
        if size > self._scan_offset:
            self._scan_offset = size

        for record in records:
            text = '\n'.join(record.get('lines') or [])
            if not text:
                continue
            if _NOT_FOUND.search(text):
                return _config_error(
                    f'工具没有识别到续跑副本配置 {self.copy_name}（日志提示「未找到，请检查。」），'
                    f'为避免回落执行真实配置已终止本次运行'
                )
            found = _CONFIG_ENABLED.search(text)
            if found:
                if found.group(1) != self.copy_name:
                    return _config_error(
                        f'工具启用的是配置 {found.group(1)} 而不是续跑副本 {self.copy_name}，'
                        f'已终止本次运行'
                    )
                self._enabled_name_ok = True
            total = _ENABLED_TOTAL.search(text)
            if total:
                if int(total.group(1)) != self.expected_total:
                    return _config_error(
                        f'工具启用任务数 {total.group(1)} 与预期 {self.expected_total} 不一致，'
                        f'续跑补丁没有按预期生效，已终止本次运行'
                    )
                self._total_ok = True

        if self._enabled_name_ok and self._total_ok:
            self._verified = True
        return None

    # ------------------------------------------------------------------
    # 结束后记账与还原
    # ------------------------------------------------------------------

    def finish(self) -> list[str]:
        if self._finished:
            return []
        self._finished = True

        notes: list[str] = []
        try:
            notes.extend(self._record())
        except Exception:
            log.error('续跑记账失败', exc_info=True)
            notes.append('续跑记账失败，本次不跳过任何任务')
        try:
            notes.extend(self._restore())
        except Exception:
            log.error('续跑还原工具配置失败', exc_info=True)
            notes.append(
                f'续跑还原工具配置失败，请检查 {self.user_config_path} 与备份 {self._backup_path}'
            )
        return notes

    def _record(self) -> list[str]:
        if self._copy_table is None:
            return []

        records, _size = log_rules.load_records_tail(str(self._log_path), self._offset)
        texts = ['\n'.join(record.get('lines') or []) for record in records]
        if any(_NOT_FOUND.search(text) for text in texts):
            return ['工具日志提示副本配置未被识别，本次不记账']

        runs = [run for run in parse_runs(records) if run.config_name == self.copy_name]
        if not runs:
            return ['工具日志里没有找到续跑副本的运行记录，本次不记账']

        # 同一天里副本名会重复使用，取最后一条才是本次运行
        verdicts = judge_run(runs[-1], self._copy_table, self.errors, self.ignores, self.markers)
        confirmed: list[str] = []
        unconfirmed: list[str] = []
        for verdict in verdicts:
            if not verdict.task_id:
                continue
            if verdict.status == STATUS_SUCCESS:
                self.ledger.confirm(
                    self.scope, self.original_name, self._period_key(verdict.task_name),
                    verdict.task_id, verdict.task_name
                )
                confirmed.append(verdict.task_name)
            else:
                unconfirmed.append(f'{verdict.task_name}（{verdict.reason}）')
        if confirmed:
            self.ledger.save()

        notes = [f'续跑记账：本次确认成功 {"、".join(confirmed) or "无"}']
        if unconfirmed:
            notes.append(f'续跑未确认（下次重跑会重新执行）：{"、".join(unconfirmed)}')
        return notes

    def _restore(self) -> list[str]:
        notes: list[str] = []
        if self._user_backup is not None:
            restored = self._restore_user_config(self._user_backup)
            if restored:
                if self._backup_path is not None:
                    self._backup_path.unlink(missing_ok=True)
                    self._backup_path = None
            else:
                notes.append(
                    f'还原 {self.user_config_path} 失败，备份已保留在 {self._backup_path}，'
                    f'下次启动时会自动还原'
                )
        notes.extend(self._settle_copy())
        return notes

    def _archive_copy(self, path: Path | None = None) -> Path:
        """把副本挪进状态目录留底。

        状态回写不了时，工具写在副本上的东西不能跟着副本一起丢。
        """
        target = path or self._copy_path
        archive = _state_dir() / f'{target.stem}{ARCHIVE_SUFFIX}'
        try:
            os.replace(target, archive)
        except OSError:
            log.error('归档续跑副本 %s 失败', target, exc_info=True)
        if path is None:
            self._copy_path = None
            self._copy_table = None
        return archive

    def _settle_copy(self) -> list[str]:
        """把工具写在副本上的运行期状态合并回原配置，然后删掉副本。"""
        if self._copy_path is None or not self._copy_path.is_file():
            self._discard_copy()
            return []

        blocker = self._merge_blocker()
        if blocker:
            archive = self._archive_copy()
            return [f'{blocker}，副本已归档到 {archive}，运行期状态未写回原配置']
        try:
            changed = self._merge_state()
        except (OSError, ValueError) as exc:
            archive = self._archive_copy()
            return [f'回写运行期状态失败（{exc}），副本已归档到 {archive}']
        self._discard_copy()
        if changed:
            return [f'续跑状态回写：已把工具运行期状态写回原配置（{"、".join(changed)}）']
        return []

    def _merge_blocker(self) -> str:
        """什么情况下不该把状态写回原配置；返回空串表示可以写。"""
        if not self.merge_state:
            return '续跑声明关闭了状态回写'
        if not self._verified:
            return '本次运行没有通过续跑自检'
        if self._source_path is None or self._source_bytes is None:
            return '没有读到原配置'
        try:
            current = self._source_path.read_bytes()
        except OSError as exc:
            return f'读取原配置失败（{exc}）'
        if current != self._source_bytes:
            return '原配置在运行期间被改动'
        return ''

    def _merge_state(self) -> list[str]:
        """把副本上变化了的状态字段写回原配置，返回写回的字段名。

        只动原配置里已经存在的字段，且绝不碰续跑自己管理的字段 ——
        工具在副本上写的启用表、续跑标记、配置名都属于副本，不属于原配置。
        """
        copy_data = json.loads(self._copy_path.read_text(encoding='utf-8-sig'))
        source_data = json.loads(self._source_bytes.decode('utf-8-sig'))
        changed: list[str] = []
        for key, value in copy_data.items():
            if key in MANAGED_KEYS or key not in source_data:
                continue
            if self.state_keys is not None and key not in self.state_keys:
                continue
            if source_data[key] != value:
                source_data[key] = value
                changed.append(key)
        if not changed:
            return []

        raw = _dump_like(source_data, self._source_bytes)
        tmp = self._source_path.with_suffix(self._source_path.suffix + '.tmp')
        tmp.write_bytes(raw)
        os.replace(tmp, self._source_path)
        self._source_bytes = raw
        return changed

    def _restore_user_config(self, raw: bytes) -> bool:
        """把原内容写回去并校验。

        工具实例可能在我们写完之后才落盘（实测启动进程退出后主实例仍在写配置），
        因此重试几次并逐次校验，确认一致才算还原成功。
        """
        for attempt in range(RESTORE_ATTEMPTS):
            try:
                self.user_config_path.write_bytes(raw)
                if self.user_config_path.read_bytes() == raw:
                    return True
            except OSError:
                log.error('还原 %s 失败', self.user_config_path, exc_info=True)
            if attempt < RESTORE_ATTEMPTS - 1:
                time.sleep(0.5)
        return False


resume.register(ADAPTER, BetterGiResumeSession, meta={
    'name': 'BetterGI · 一条龙（临时副本配置）',
    'short': 'BetterGI 副本',
    'desc': '把当前一条龙配置复制成临时副本并从 user.json 里指向它启动，'
            '按运行日志逐任务记账，收尾还原原配置；重跑时跳过本周期已确认成功的任务。',
    'fields': [
        {'key': 'config_dir', 'label': '一条龙配置目录', 'default': 'User/OneDragon',
         'hint': '相对工具目录。副本配置文件写在这里，收尾时删除'},
        {'key': 'user_config', 'label': 'BetterGI 配置文件', 'default': 'User/config.json',
         'hint': '相对工具目录。启动前把 selected 改成副本名，收尾按备份还原'},
        {'key': 'log_dir', 'label': '运行日志目录', 'default': 'log',
         'hint': '相对工具目录。从这里判断每个任务是否真的跑成功'},
        {'key': 'merge_state', 'label': '状态回写', 'type': 'bool', 'default': True,
         'hint': '运行期写在副本上的计数（AutoBossCompletedRunCount 这类）结束时合并回原配置。'
                 '自检没过或原配置被外部改过时会改成归档副本，不会覆盖你的改动'},
        {'key': 'state_keys', 'label': '只回写这些字段', 'type': 'list', 'default': [],
         'hint': '每行一个字段名。留空表示回写「原配置已有、且不属于续跑自己管理的字段」',
         'example': 'AutoBossCompletedRunCount\nLeyLineRunCount'},
        {'key': 'markers', 'label': '任务执行证据', 'type': 'pairs',
         'default': {name: list(words) for name, words in DEFAULT_MARKERS.items()},
         'hint': '每行「任务名 = 证据词1, 证据词2」。段内出现证据才判这个任务成功，'
                 '没证据一律按未知、重跑时不跳过。留空即用上面这份内置默认',
         'example': '领取邮件 = 邮件：\n合成树脂 = 合成"浓缩树脂", 无需合成浓缩树脂'},
    ],
})
