"""MAA(MaaFramework) 直跑的失败重跑续跑适配器（临时配置副本）。

流程：

1. 启动前：把 ``config/configs/<原 id>.json`` 复制成一份**未登记**的副本，
   把账本里已确认成功的任务 ``is_checked`` 置 false，然后用副本 id 启动工具。
2. 运行中：自检 ``debug/gui.log`` —— 工具启动的配置不是副本、运行请求被拒、
   或跑出了副本里没启用的任务，立刻终止并判配置错误；MAA 跑完不会自动退出，
   看到整轮结束信号就主动结束本次运行。
3. 结束后：按 gui.log 的任务开始/失败行与 ``debug/maafw.log`` 的
   ``task end ... [ret=true]`` 判定哪些任务确认成功并记账，再删掉副本、
   把工具可能登记进 ``multi_config.json`` 的副本 id 清掉。

实测前提（2026-12-11 真机验证，Maa_bbb / MFW-PyQt6 v4.10.4）：

- ``--config-id <id> --direct-run`` 按 id 定位配置，**不回落**：id 不存在时
  gui.log 出现 ``IPC failed ... command=run config_id=<id>`` 与
  ``ConfigLoadError: 无法读取配置文件``，什么都不跑。
- 副本**不需要**登记进 ``multi_config.json`` 的 ``config_list`` 就能跑；
  一旦登记，``switch_config`` 会重写 ``multi_config.json``（curr_config_id 变成副本），
  所以本适配器绝不登记副本，只在结束时清理工具自己登记进去的情况。
- 任务名 → entry 不用猜：gui.log 的 ``任务 '<任务名>' 的执行信息: {'entry': '<entry>', ...}``
  直接给出。成功没有专门的 gui 行，靠 maafw.log 的
  ``task end: [cb_detail={"entry":...}] [ret=true]`` 判定。
- **entry 会重复**：同一个 entry 可能被多个任务用（实测「任务奖励领取-任务开始层」
  被「日常奖励领取-第一次/第二次」共用），必须按顺序配对，不能只按 entry 取最后一条。
- maafw.log **会在一轮运行中途轮转**成 ``maafw.bak.<时间戳>.log``，
  判定时要把本次运行期间新出现的轮转文件一起读进来。
- 框架任务（PreTask / Controller / Resource / Post-Action）不会打任务开始行，
  永远不会被确认成功，也就永远不会被禁用；它们不参与「是否还有事可做」的判断。
- MAA 跑完不会自动退出（GUI 常驻），所以由 ``check()`` 看到整轮结束信号后
  主动结束本次运行；控制器需要管理员权限，这属于运行环境问题，适配器不处理。
- MFW 每次启动都会重写自己的 ``config/config.json``，本适配器不碰它，无需还原。

规则集里这样声明（脚本配置会拿到同一段）::

    resume:
      enabled: true
      adapter: maa_direct_run
      period: daily
      never_skip: ['*启动*', '*退出*']   # 启动/退出游戏是后面任务的前提，别跳过
      tasks:
        周常记忆战场: {period: weekly}
      # 以下都是相对工具目录（脚本所在目录）的路径，缺省即这些
      configs_dir: config/configs
      multi_config: config/multi_config.json
      gui_log: debug/gui.log
      maafw_log: debug/maafw.log
      framework_tasks: [PreTask, Controller, Resource, Post-Action]
      end_on_finish: true          # MAA 不会自己退出，看到整轮结束就结束本次运行
      fail_on_task_error: true     # 有任务失败时本次运行判失败
      end_grace_seconds: 30        # 一直等不到「完成后操作」时的兜底等待

脚本启动参数必须带 ``--config-id <原配置 id>``（``--config-id=<id>`` 也认），
适配器只把 id 换成副本 id，其余参数原样保留；找不到 ``--config-id`` 时按配置错误处理。
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import logging
import re
import shlex
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import resume, run_verdict
from script_chainer.services.resume_ledger import ResumeLedger, period_key

log = logging.getLogger(__name__)

ADAPTER = 'maa_direct_run'
COPY_NAME_PREFIX = '__sc_resume_'
COPY_ID_PREFIX = 'c_'
DEFAULT_FRAMEWORK_TASKS = ('PreTask', 'Controller', 'Resource', 'Post-Action')
"""框架任务：不打任务开始行，永远不确认成功，禁用它们只会让整轮跑不起来。"""
STALE_COPY_HOURS = 6
"""超过这个时长的残留副本视为上次中断留下的垃圾，启动前顺手清掉。"""
TOLERANCE = timedelta(seconds=5)
"""gui.log 与 maafw.log 的时间戳来自同一台机器，配对时留一点余量。"""

# ---- gui.log（MFW 侧） ----
_GUI_STAMP = re.compile(r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[,.](\d{3})\]')
_RUN_COMMAND = re.compile(r'command=run config_id=(\S+)')
_IPC_FAILED = re.compile(r'IPC failed')
_TASK_START = re.compile(r"任务 '(.*?)' 的执行信息: \{'entry': '([^']*)'")
_TASK_FAILED = re.compile(r"任务 '(.*?)' 执行失败")
_ALL_DONE = re.compile(r'所有任务都已完成')
_POST_ACTION = re.compile(r'完成后操作')
_RUNTIME_FAILED = re.compile(r'Runtime (\S+) failed')
_FLOW_ERROR = re.compile(r'任务流程执行异常')

# ---- maafw.log（MaaFramework 侧） ----
_FW_STAMP = re.compile(r'^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[,.](\d{3})\]')
_FW_TASK = re.compile(r'task (start|end): \[cb_detail=(\{.*?\})\]')
_FW_RET = re.compile(r'\[ret=(true|false)\]')
_FW_ENTRY = re.compile(r'"entry"\s*:\s*"([^"]*)"')
_FW_TASK_ID = re.compile(r'"task_id"\s*:\s*(\d+)')


@dataclass
class _Task:
    """副本配置里的一个任务条目。"""

    name: str
    item_id: str
    checked: bool
    used: bool = False


@dataclass
class _StartedTask:
    """gui.log 里的一次任务开始。"""

    name: str
    entry: str
    at: datetime | None
    failed: bool = False


@dataclass
class _FwRun:
    """maafw.log 里的一次 task start/end。"""

    task_id: str
    entry: str
    start: datetime | None = None
    end: datetime | None = None
    ret: bool | None = None
    used: bool = False
    """已经配给某个任务开始行；entry 会重复，配过的不能再配给后面的任务。"""


@dataclass
class _FwEvent:
    kind: str
    entry: str
    task_id: str
    at: datetime | None
    ret: bool | None = None


def _stamp(match: re.Match[str] | None) -> datetime | None:
    """把日志行首的时间戳解析成 datetime，取不到返回 None。"""
    if match is None:
        return None
    try:
        return datetime.strptime(f'{match.group(1)}.{match.group(2)}', '%Y-%m-%d %H:%M:%S.%f')
    except ValueError:
        return None


def _read_tail(path: Path, offset: int) -> tuple[list[str], int]:
    """从 offset 起读新增的完整行，返回 (行列表, 新 offset)。

    只消费到最后一个换行符为止：写了一半的行留到下次读，避免把一条日志劈成两半。
    文件比 offset 还小说明被轮转或清空过，只能从头再读。
    """
    if not path.is_file():
        return [], offset
    size = path.stat().st_size
    if size < offset:
        offset = 0
    if size == offset:
        return [], offset
    with open(path, 'rb') as handle:
        handle.seek(offset)
        chunk = handle.read()
    cut = chunk.rfind(b'\n')
    if cut < 0:
        return [], offset
    consumed = chunk[:cut + 1]
    return consumed.decode('utf-8', errors='replace').splitlines(), offset + len(consumed)


def _fw_detail(raw: str) -> tuple[str, str]:
    """从 cb_detail 里取 (entry, task_id)，解析不了就退回正则。"""
    try:
        data = json.loads(raw)
    except ValueError:
        data = None
    if isinstance(data, dict):
        return str(data.get('entry') or ''), str(data.get('task_id') or '')
    entry = _FW_ENTRY.search(raw)
    task_id = _FW_TASK_ID.search(raw)
    return (entry.group(1) if entry else ''), (task_id.group(1) if task_id else '')


def _config_error(summary: str) -> run_verdict.ScriptOutcome:
    return run_verdict.ScriptOutcome(
        run_verdict.CONFIG_ERROR,
        end_reason=run_verdict.END_REASON_CONFIG_ERROR,
        error_summary=summary,
    )


class MaaResumeSession(resume.ResumeSession):
    """一次 MAA 直跑的续跑会话。"""

    def __init__(self, script_config: ScriptConfig, spec: dict, ledger: ResumeLedger,
                 chain_name: str = ''):
        self.script_config = script_config
        self.spec = spec
        self.ledger = ledger
        self.scope = str(chain_name or '')

        tool_dir = Path(script_config.script_path).parent if script_config.script_path else Path('.')
        self.configs_dir = tool_dir / str(spec.get('configs_dir') or 'config/configs')
        self.multi_config_path = tool_dir / str(spec.get('multi_config') or 'config/multi_config.json')
        self.gui_log_path = tool_dir / str(spec.get('gui_log') or 'debug/gui.log')
        self.maafw_log_path = tool_dir / str(spec.get('maafw_log') or 'debug/maafw.log')

        self.default_period = str(spec.get('period') or 'daily')
        self.task_periods: dict[str, str] = {
            str(name): str(value)
            for name, value in (spec.get('tasks') or {}).items()
        }
        self.never_skip: tuple[str, ...] = tuple(
            str(item).strip() for item in (spec.get('never_skip') or []) if str(item).strip()
        )
        framework = spec.get('framework_tasks')
        self.framework_tasks: tuple[str, ...] = (
            tuple(str(item).strip() for item in framework if str(item).strip())
            if isinstance(framework, (list, tuple)) and framework
            else DEFAULT_FRAMEWORK_TASKS
        )
        self.end_on_finish = spec.get('end_on_finish', True) is not False
        self.fail_on_task_error = spec.get('fail_on_task_error', True) is not False
        self.end_grace_seconds = max(0, int(spec.get('end_grace_seconds') or 30))

        self.original_id = ''
        self.original_name = ''
        self.copy_id = ''
        self.copy_name = ''
        self._tokens: list[str] = []
        self._id_token_index = -1
        self._id_inline = False
        self._tasks: list[_Task] = []
        self._enabled_tasks: list[_Task] = []
        self._enabled_names: set[str] = set()
        self._copy_path: Path | None = None
        self._prepared_at: datetime | None = None

        self._gui_scan = 0
        self._maafw_offset = 0
        self._bak_snapshot: set[str] = set()

        self._started: list[_StartedTask] = []
        self._run_seen = False
        self._run_at: datetime | None = None
        self._all_done_at: float | None = None
        self._post_action_seen = False
        self._flow_error = False
        self._runtime_failed = False
        self._runtime_failed_text = ''
        self._guard = ''
        self._finished = False

    # ------------------------------------------------------------------
    # 启动前
    # ------------------------------------------------------------------

    def prepare(self) -> resume.ResumePreparation:
        if not self._parse_arguments():
            return resume.ResumePreparation(
                error=(
                    '续跑声明与启动参数不匹配：需要形如 '
                    '"--config-id <配置 id> --direct-run" 的启动参数，当前为 '
                    f'{self.script_config.script_arguments!r}'
                )
            )

        notes: list[str] = self._sweep_stale_copies()

        source = self.configs_dir / f'{self.original_id}.json'
        if not source.is_file():
            return resume.ResumePreparation(error=f'找不到工具配置 {source}')
        try:
            data = json.loads(source.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError) as exc:
            return resume.ResumePreparation(error=f'读取工具配置失败 {source}：{exc}')
        if not isinstance(data, dict) or not isinstance(data.get('tasks'), list):
            return resume.ResumePreparation(error=f'工具配置 {source} 里没有 tasks 列表')
        self.original_name = str(data.get('name') or self.original_id)

        self._tasks = [
            _Task(
                name=str(item.get('name') or ''),
                item_id=str(item.get('item_id') or item.get('name') or ''),
                checked=bool(item.get('is_checked')),
            )
            for item in data['tasks']
            if isinstance(item, dict)
        ]
        enabled = [task for task in self._tasks if task.checked and not self._is_framework(task)]
        confirmed = [task for task in enabled if self._is_confirmed(task)]
        # 不可跳过的任务即使确认成功也照常执行：启动游戏、退出游戏这类任务
        # 是后面任务的前提，跳过它们整轮都会跑不成。
        forced_ids = {task.item_id for task in confirmed if self._is_never_skip(task.name)}
        forced = [task for task in confirmed if task.item_id in forced_ids]
        confirmed_ids = {task.item_id for task in confirmed if task.item_id not in forced_ids}
        confirmed = [task for task in confirmed if task.item_id in confirmed_ids]
        skipped = [task.name for task in confirmed]
        remaining = [task for task in enabled if task.item_id not in confirmed_ids]

        if not remaining:
            return resume.ResumePreparation(
                nothing_to_run=True,
                skipped=skipped,
                notes=notes + [
                    f'MAA 配置「{self.original_name}」的 {len(enabled)} 个任务'
                    f'在本周期均已确认成功，跳过启动工具'
                ],
            )

        copy_data = dict(data)
        copy_data['item_id'] = self.copy_id
        self.copy_name = f'{COPY_NAME_PREFIX}{self.original_name}'
        copy_data['name'] = self.copy_name
        copy_tasks = []
        for item in data['tasks']:
            if not isinstance(item, dict):
                copy_tasks.append(item)
                continue
            entry = dict(item)
            if str(entry.get('item_id') or entry.get('name') or '') in confirmed_ids:
                entry['is_checked'] = False
            copy_tasks.append(entry)
        copy_data['tasks'] = copy_tasks

        self._copy_path = self.configs_dir / f'{self.copy_id}.json'
        try:
            self._copy_path.write_text(
                json.dumps(copy_data, ensure_ascii=False, indent=4), encoding='utf-8'
            )
        except OSError as exc:
            self._copy_path = None
            return resume.ResumePreparation(error=f'写入续跑副本失败：{exc}')

        self._enabled_tasks = remaining
        self._enabled_names = {task.name for task in remaining}
        self._prepared_at = datetime.now()
        self._snapshot_logs()

        owner = f'链「{self.scope}」的' if self.scope else ''
        notes.append(
            f'续跑：{owner}MAA 配置「{self.original_name}」已确认成功 '
            f'{len(confirmed)} 个任务，本次跳过：{"、".join(skipped) or "无"}'
        )
        if forced:
            notes.append(f'不可跳过的任务照常执行：{"、".join(task.name for task in forced)}')
        notes.append(f'本次用未登记的副本 {self.copy_id} 启动，启用任务 {len(remaining)} 个')
        return resume.ResumePreparation(
            arguments=self._arguments_with_copy(),
            skipped=skipped,
            notes=notes,
        )

    def _parse_arguments(self) -> bool:
        """从启动参数里取出原配置 id，形态不对就放弃续跑。"""
        raw = (self.script_config.script_arguments or '').strip()
        if not raw:
            return False
        try:
            tokens = shlex.split(raw, posix=False)
        except ValueError:
            return False
        for index, token in enumerate(tokens):
            clean = token.strip('"\'')
            if clean == '--config-id':
                if index + 1 >= len(tokens):
                    return False
                value = tokens[index + 1].strip('"\'')
                self._id_token_index = index + 1
                self._id_inline = False
            elif clean.startswith('--config-id='):
                value = clean.split('=', 1)[1].strip('"\'')
                self._id_token_index = index
                self._id_inline = True
            else:
                continue
            if not value:
                return False
            self._tokens = tokens
            self.original_id = value
            self.copy_id = COPY_ID_PREFIX + hashlib.md5(
                f'{COPY_NAME_PREFIX}{value}'.encode('utf-8')
            ).hexdigest()
            self.copy_name = f'{COPY_NAME_PREFIX}{self.original_name or value}'
            return True
        return False

    def _arguments_with_copy(self) -> str:
        tokens = list(self._tokens)
        if self._id_inline:
            tokens[self._id_token_index] = f'--config-id={self.copy_id}'
        else:
            tokens[self._id_token_index] = self.copy_id
        return ' '.join(tokens)

    def _is_framework(self, task: _Task) -> bool:
        return task.name in self.framework_tasks or task.item_id in self.framework_tasks

    def _is_never_skip(self, task_name: str) -> bool:
        """任务名是否命中 ``resume.never_skip``（支持 ``*`` 通配）。"""
        name = str(task_name or '')
        return any(fnmatch.fnmatch(name, pattern) for pattern in self.never_skip)

    def _period_key(self, task_name: str) -> str:
        return period_key(self.task_periods.get(task_name, self.default_period))

    def _is_confirmed(self, task: _Task) -> bool:
        return task.item_id in self.ledger.confirmed_ids(
            self.scope, self.original_id, self._period_key(task.name)
        )

    def _snapshot_logs(self) -> None:
        """记下日志起点：之后的增量才属于本次运行。"""
        self._gui_scan = self.gui_log_path.stat().st_size if self.gui_log_path.is_file() else 0
        self._maafw_offset = (
            self.maafw_log_path.stat().st_size if self.maafw_log_path.is_file() else 0
        )
        self._bak_snapshot = {path.name for path in self._bak_files()}

    def _bak_files(self) -> list[Path]:
        parent = self.maafw_log_path.parent
        if not parent.is_dir():
            return []
        return sorted(parent.glob(f'{self.maafw_log_path.stem}.bak.*'))

    def _sweep_stale_copies(self) -> list[str]:
        """清掉上次被强杀留下的副本。

        只删带续跑标记、且已经放置很久的：正在跑的副本不能碰。
        """
        notes: list[str] = []
        if not self.configs_dir.is_dir():
            return notes
        limit = time.time() - STALE_COPY_HOURS * 3600
        for path in sorted(self.configs_dir.glob('*.json')):
            if path.stem == self.copy_id:
                continue  # 本次要用的副本，下面会直接覆盖
            try:
                if path.stat().st_mtime > limit:
                    continue
                data = json.loads(path.read_text(encoding='utf-8-sig'))
            except (OSError, ValueError):
                continue
            if not str((data or {}).get('name') or '').startswith(COPY_NAME_PREFIX):
                continue
            try:
                path.unlink()
            except OSError:
                log.warning('清理残留续跑副本 %s 失败', path, exc_info=True)
                continue
            notes.append(f'已清理上次中断留下的续跑副本 {path.name}')
        return notes

    # ------------------------------------------------------------------
    # 运行中自检
    # ------------------------------------------------------------------

    def check(self) -> run_verdict.ScriptOutcome | None:
        if self._copy_path is None:
            return None

        self._pump_gui()

        if self._guard:
            return _config_error(self._guard)

        if not self.end_on_finish:
            return None

        if self._flow_error or self._runtime_failed:
            return self._end_outcome()
        if self._all_done_at is not None and (
            self._post_action_seen or time.time() - self._all_done_at >= self.end_grace_seconds
        ):
            return self._end_outcome()
        return None

    def _set_guard(self, message: str) -> None:
        if not self._guard:
            self._guard = message

    def _pump_gui(self) -> None:
        """读 gui.log 的新增行并更新本次运行的事件状态。"""
        lines, self._gui_scan = _read_tail(self.gui_log_path, self._gui_scan)
        floor = self._prepared_at - TOLERANCE if self._prepared_at is not None else None
        for raw in lines:
            at = _stamp(_GUI_STAMP.match(raw))
            # gui.log 按天轮转：一旦被轮转就得从头再读，这里用启动时间把旧内容挡掉
            if floor is not None and at is not None and at < floor:
                continue

            if _IPC_FAILED.search(raw):
                # 副本没登记进 config_list，switch_config 失败是预期内的；
                # 只有「运行请求」被拒才说明副本跑不起来。
                if 'command=run' in raw:
                    self._set_guard(
                        f'工具没有接受续跑副本 {self.copy_id} 的运行请求（IPC failed），'
                        f'为避免跑掉真实配置已终止本次运行'
                    )
                continue

            found = _RUN_COMMAND.search(raw)
            if found:
                if found.group(1) != self.copy_id:
                    self._set_guard(
                        f'工具启动的配置是 {found.group(1)} 而不是续跑副本 {self.copy_id}，'
                        f'已终止本次运行'
                    )
                else:
                    self._run_seen = True
                    self._run_at = at or self._run_at
                continue

            found = _TASK_START.search(raw)
            if found:
                name = found.group(1)
                self._started.append(_StartedTask(name=name, entry=found.group(2), at=at))
                if name not in self._enabled_names:
                    self._set_guard(
                        f'工具跑起了续跑副本里没有启用的任务「{name}」，'
                        f'说明跑的并不是副本，已终止本次运行'
                    )
                continue

            found = _TASK_FAILED.search(raw)
            if found:
                for task in reversed(self._started):
                    if task.name == found.group(1) and not task.failed:
                        task.failed = True
                        break
                continue

            if _ALL_DONE.search(raw):
                if self._all_done_at is None:
                    self._all_done_at = time.time()
                continue

            if _POST_ACTION.search(raw):
                self._post_action_seen = True
                continue

            found = _RUNTIME_FAILED.search(raw)
            if found:
                if found.group(1) != self.copy_id:
                    self._set_guard(
                        f'工具运行的是配置 {found.group(1)} 而不是续跑副本 {self.copy_id}，'
                        f'已终止本次运行'
                    )
                self._runtime_failed = True
                self._runtime_failed_text = raw.strip()[-120:]
                continue

            if _FLOW_ERROR.search(raw):
                self._flow_error = True

    def _end_outcome(self) -> run_verdict.ScriptOutcome:
        """整轮结束时的结果：MAA 不会自己退出，由这里结束本次运行。"""
        failed = [task.name for task in self._started if task.failed]
        if self._flow_error or self._runtime_failed:
            return run_verdict.ScriptOutcome(
                run_verdict.FAIL,
                end_reason=run_verdict.END_REASON_DONE_PATTERN,
                error_summary=self._runtime_failed_text or 'MAA 任务流程执行异常',
            )
        if failed and self.fail_on_task_error:
            return run_verdict.ScriptOutcome(
                run_verdict.FAIL,
                end_reason=run_verdict.END_REASON_DONE_PATTERN,
                error_summary=f'MAA 有任务执行失败：{"、".join(failed)}',
            )
        warnings = [f'MAA 有任务执行失败但按声明不判失败：{"、".join(failed)}'] if failed else []
        return run_verdict.ScriptOutcome(
            run_verdict.OK,
            end_reason=run_verdict.END_REASON_DONE_PATTERN,
            warnings=warnings,
        )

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
            log.error('MAA 续跑记账失败', exc_info=True)
            notes.append('续跑记账失败，本次不跳过任何任务')
        try:
            notes.extend(self._cleanup())
        except Exception:
            log.error('MAA 续跑清理副本失败', exc_info=True)
            notes.append(f'续跑清理副本失败，请检查 {self.configs_dir} 里带 {COPY_NAME_PREFIX} 的配置')
        return notes

    def _record(self) -> list[str]:
        if self._copy_path is None:
            return []

        self._pump_gui()
        if self._guard:
            return ['本次运行没有通过续跑自检，不记账']
        if not self._started:
            return ['工具日志里没有本次运行的任务记录，本次不记账']

        runs = self._read_maafw_runs()
        confirmed: list[str] = []
        unconfirmed: list[str] = []
        for started in self._started:
            # 先配对再判结果：失败的任务也要占掉属于它的那条 task end，
            # 否则后面共用同一个 entry 的任务会配到前一条记录上。
            task = self._match_task(started.name)
            run = self._match_run(started, runs)
            if task is None:
                unconfirmed.append(f'{started.name}（副本里找不到同名任务或重名，无法确定是哪一个）')
                continue
            if started.failed:
                unconfirmed.append(f'{task.name}（工具报告执行失败）')
                continue
            if run is None:
                unconfirmed.append(f'{task.name}（没找到对应的 task end，任务可能没跑完）')
                continue
            if run.ret is not True:
                unconfirmed.append(f'{task.name}（task end 返回 ret={run.ret}）')
                continue
            self.ledger.confirm(
                self.scope, self.original_id, self._period_key(task.name),
                task.item_id, task.name,
            )
            confirmed.append(task.name)

        if confirmed:
            self.ledger.save()

        notes = [f'续跑记账：本次确认成功 {"、".join(confirmed) or "无"}']
        if unconfirmed:
            notes.append(f'续跑未确认（下次重跑会重新执行）：{"、".join(unconfirmed)}')
        if not self._run_seen:
            notes.append('gui.log 里没读到本次的运行请求行，判定只依据任务日志')
        return notes

    def _match_task(self, name: str) -> _Task | None:
        """按任务名找副本里启用着的那个任务；重名或找不到都返回 None。"""
        candidates = [task for task in self._enabled_tasks if task.name == name and not task.used]
        if len(candidates) != 1:
            return None
        candidates[0].used = True
        return candidates[0]

    def _match_run(self, started: _StartedTask, runs: list[_FwRun]) -> _FwRun | None:
        """按顺序给任务开始配对 task end。

        entry 会重复（多个任务共用同一个入口），所以只能在「还没用过的」
        后续记录里找第一条 entry 相同、且开始时间不早于它的记录。
        """
        floor = started.at - TOLERANCE if started.at is not None else None
        for run in runs:
            if run.used:
                continue
            if run.entry != started.entry:
                continue
            if floor is not None and run.start is not None and run.start < floor:
                continue
            run.used = True
            return run
        return None

    def _read_maafw_runs(self) -> list[_FwRun]:
        """读本次运行期间产生的 task start/end，并配成一次次运行。"""
        floor = (self._run_at or self._prepared_at or datetime.now()) - TOLERANCE
        events: list[_FwEvent] = []

        for path in self._bak_files():
            if path.name in self._bak_snapshot:
                continue
            events.extend(self._parse_maafw(path, 0))
        events.extend(self._parse_maafw(self.maafw_log_path, self._maafw_offset))

        runs: list[_FwRun] = []
        open_runs: dict[str, _FwRun] = {}
        for event in events:
            if event.at is not None and event.at < floor:
                continue
            if event.kind == 'start':
                run = _FwRun(task_id=event.task_id, entry=event.entry, start=event.at)
                runs.append(run)
                open_runs[event.task_id] = run
                continue
            run = open_runs.pop(event.task_id, None)
            if run is None:
                run = _FwRun(task_id=event.task_id, entry=event.entry)
                runs.append(run)
            run.end = event.at
            run.ret = event.ret
        return runs

    def _parse_maafw(self, path: Path, offset: int) -> list[_FwEvent]:
        lines, _ = _read_tail(path, offset)
        events: list[_FwEvent] = []
        for raw in lines:
            found = _FW_TASK.search(raw)
            if found is None:
                continue
            entry, task_id = _fw_detail(found.group(2))
            ret = _FW_RET.search(raw)
            events.append(_FwEvent(
                kind=found.group(1),
                entry=entry,
                task_id=task_id,
                at=_stamp(_FW_STAMP.match(raw)),
                ret=(ret.group(1) == 'true') if ret else None,
            ))
        return events

    def _cleanup(self) -> list[str]:
        notes: list[str] = []
        if self._copy_path is not None:
            try:
                self._copy_path.unlink(missing_ok=True)
            except OSError:
                log.warning('删除续跑副本 %s 失败', self._copy_path, exc_info=True)
                notes.append(f'删除续跑副本失败，请手动删除 {self._copy_path}')
            self._copy_path = None
        notes.extend(self._repair_multi_config())
        return notes

    def _repair_multi_config(self) -> list[str]:
        """工具若把副本登记进了 multi_config.json，把它摘掉。

        只动副本 id 这一项，不整份回滚 —— 用户自己的改动要保留。
        """
        path = self.multi_config_path
        if not self.copy_id or not path.is_file():
            return []
        try:
            data = json.loads(path.read_text(encoding='utf-8-sig'))
        except (OSError, ValueError):
            return []
        if not isinstance(data, dict):
            return []

        changed = False
        config_list = data.get('config_list')
        if isinstance(config_list, list) and self.copy_id in config_list:
            data['config_list'] = [item for item in config_list if item != self.copy_id]
            changed = True
        if data.get('curr_config_id') == self.copy_id:
            data['curr_config_id'] = self.original_id
            changed = True
        if not changed:
            return []
        try:
            path.write_text(json.dumps(data, ensure_ascii=False, indent=4), encoding='utf-8')
        except OSError as exc:
            return [f'清理 {path.name} 里的续跑副本失败：{exc}，请手动检查']
        return [f'工具把续跑副本登记进了 {path.name}，已移除并把当前配置改回 {self.original_id}']


resume.register(ADAPTER, MaaResumeSession, meta={
    'name': 'MAA · mab.exe 直跑（副本配置 + --config-id）',
    'short': 'MAA 副本',
    'desc': '复制一份 MAA 配置作为临时副本，把启动参数里的 --config-id 换成副本 id 再启动，'
            '按 gui.log 与 maafw.log 逐任务记账，收尾删副本；重跑时跳过本周期已确认成功的任务。'
            '前提：脚本的启动参数必须带 --config-id <原配置 id>，否则适配器判配置错误。',
    'fields': [
        {'key': 'configs_dir', 'label': 'MAA 配置目录', 'default': 'config/configs',
         'hint': '相对工具目录。副本配置写在这里，收尾时删除'},
        {'key': 'multi_config', 'label': '多配置列表文件', 'default': 'config/multi_config.json',
         'hint': '相对工具目录。副本不该登记进去，收尾时若发现会清理并把当前配置改回原 id'},
        {'key': 'gui_log', 'label': '界面日志', 'default': 'debug/gui.log',
         'hint': '相对工具目录。任务开始/失败行来自这里，也是续跑的自检依据'},
        {'key': 'maafw_log', 'label': '框架日志', 'default': 'debug/maafw.log',
         'hint': '相对工具目录。与界面日志按时间戳配对，判断任务是否真的跑完'},
        {'key': 'framework_tasks', 'label': '框架任务名单', 'type': 'list',
         'default': list(DEFAULT_FRAMEWORK_TASKS),
         'hint': '每行一个 entry 名。这些任务不打「任务开始」行，永远不会被确认成功，'
                 '禁用它们整轮都跑不起来。留空即用上面这份内置默认',
         'example': 'PreTask\nController'},
        {'key': 'end_on_finish', 'label': '看到整轮结束就收尾', 'type': 'bool', 'default': True,
         'hint': 'MAA 跑完不会自己退出（GUI 常驻）。关掉的话本次运行只能等超时或人工结束'},
        {'key': 'fail_on_task_error', 'label': '有任务失败就判本次失败', 'type': 'bool', 'default': True,
         'hint': '关掉后即使有任务失败也把本次判成成功，账本会记住这些没做完的任务'},
        {'key': 'end_grace_seconds', 'label': '整轮结束兜底等待', 'type': 'int', 'default': 30,
         'hint': '秒。所有任务都完成后一直等不到「完成后操作」时，等多久就收尾。留空用默认'},
    ],
})
