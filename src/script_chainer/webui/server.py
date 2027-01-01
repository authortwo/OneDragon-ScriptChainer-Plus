"""千机链 Web GUI 后端。

只复用配置与状态模块，不加载 PySide6 / cv2 / pynput，
保证桌面壳（pywebview）启动轻量。
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from one_dragon.base.config.notify_config import NotifyConfig
from one_dragon.envs.env_config import EnvConfig
from one_dragon.envs.repo_config import RepoConfig
from one_dragon.utils import os_utils
from one_dragon.version import __version__
from script_chainer.config.ai_config import UPDATE_MODE_LABEL, AIConfig, encrypt_secret
from script_chainer.config.run_config import (
    LOCK_POLICIES,
    SCHEDULE_DEFAULT_KEY,
    WEEKDAY_KEYS,
    RunConfig,
)
from script_chainer.config.script_config import (
    AttachDirection,
    CheckDoneMethods,
    ComputerOperation,
    GameProcessName,
    ScriptChainConfig,
    ScriptConfig,
    ScriptProcessName,
    ScriptType,
)
from script_chainer.services import chain_schedule, log_rules, push_settings, resume
from script_chainer.services import ai_analyzer
from script_chainer.services.autostart import launch_daemon_now, launch_plan_now
from script_chainer.services.elevated_runner import ensure_task_registered, task_registered
from script_chainer.services.script_rules import parse_fail_fast, parse_loop
from script_chainer.services.run_state import (
    STATUS_INTERRUPTED,
    STATUS_LABELS,
    STATUS_NOT_STARTED,
    STATUS_RUNNING,
    DailyRunState,
    status_from_exit_code,
)
from script_chainer.services.single_instance import SingleInstanceLock

WEB_DIR = Path(__file__).resolve().parent / 'web'

WEEKDAY_LABELS: dict[str, str] = {
    'monday': '周一',
    'tuesday': '周二',
    'wednesday': '周三',
    'thursday': '周四',
    'friday': '周五',
    'saturday': '周六',
    'sunday': '周日',
    SCHEDULE_DEFAULT_KEY: '默认',
}

RUN_CONFIG_BOOL_KEYS = (
    'once_per_day',
    'keep_awake',
    'scheduler_enabled',
    'autostart_enabled',
    'elevate_scripts',
)
RUN_CONFIG_INT_KEYS = (
    'deadline_minutes',
    'scheduler_poll_seconds',
    'shutdown_after_run',
)


class ChainPatch(BaseModel):
    """脚本链整体的保存请求。"""

    scripts: list[dict[str, Any]]


class CreateChainRequest(BaseModel):
    """新建脚本链请求。"""

    name: str


class CopyChainRequest(BaseModel):
    """复制脚本链请求，name 留空时自动取「原名 副本」。"""

    name: str | None = None


class RenameChainRequest(BaseModel):
    """重命名脚本链请求。"""

    name: str


class ThemeRequest(BaseModel):
    """界面主题变更请求，用于同步原生窗口标题栏。"""

    theme: str


class LaunchRequest(BaseModel):
    """运行脚本链请求。"""

    debug_index: int | None = None


class RunConfigPatch(BaseModel):
    """run.yml 的部分更新请求。"""

    run_window: dict[str, str] | None = None
    once_per_day: bool | None = None
    deadline_minutes: int | None = None
    scheduler_enabled: bool | None = None
    scheduler_poll_seconds: int | None = None
    shutdown_after_run: int | None = None
    on_locked: str | None = None
    keep_awake: bool | None = None
    elevate_scripts: bool | None = None
    run_as_sid: str | None = None
    run_as_sid_action: str | None = None
    autostart_enabled: bool | None = None
    privacy_screen_close_key: str | None = None
    retry: dict[str, Any] | None = None


class SchedulePatch(BaseModel):
    """周计划保存请求。"""

    schedule: dict[str, list[str]]


class NotifyPatch(BaseModel):
    """推送配置的部分更新。"""

    title: str | None = None
    enable_notify: bool | None = None
    enable_before_notify: bool | None = None


class PushChannelPatch(BaseModel):
    """单个推送渠道的字段保存。"""

    values: dict[str, Any] = {}


class PushPreferencePatch(BaseModel):
    """推送全局偏好（发送图片 / 代理）。"""

    send_image: bool | None = None
    proxy: str | None = None


class PushTestRequest(BaseModel):
    """测试推送请求，channel_id 留空表示发给全部可用渠道。"""

    channel_id: str | None = None
    title: str | None = None


class SettingsPatch(BaseModel):
    """下载源设置的部分更新。"""

    repository_id: str | None = None
    resource_source: str | None = None


class DialogRequest(BaseModel):
    """系统文件 / 目录选择请求。"""

    kind: str = 'file'
    initial: str = ''


class UpdateCheckRequest(BaseModel):
    """检查更新请求。"""

    channel: str = 'stable'


class RuleImportRequest(BaseModel):
    """导入规则文件请求。"""

    path: str
    overwrite: bool = False
    game: str | None = None


class RuleProbeRequest(BaseModel):
    """规则试跑请求。"""

    profile_id: str
    log_path: str


class RuleApplyRequest(BaseModel):
    """把规则集写入某个脚本的配置。"""

    profile_id: str
    chain: str
    index: int = 0


class RuleResumeRequest(BaseModel):
    """增量更新规则集的 resume 声明；值为 null 表示删除该键。"""

    profile_id: str
    changes: dict


class AISettingsPatch(BaseModel):
    """AI 模型设置的部分更新；api_key 只在填写时覆盖，留空表示不改。"""

    enabled: bool | None = None
    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    clear_key: bool = False
    timeout_seconds: int | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    max_sample_chars: int | None = None
    update_mode: str | None = None
    verify_ssl: bool | None = None
    prompt_extra: str | None = None


class AITestRequest(BaseModel):
    """连接测试的临时覆盖项；不传则用已保存的配置，便于「先测后存」。"""

    base_url: str | None = None
    model: str | None = None
    api_key: str | None = None
    timeout_seconds: int | None = None
    verify_ssl: bool | None = None


class AIAnalyzeRequest(BaseModel):
    """分析日志生成规则草案；mode 留空时用设置里的默认策略。"""

    profile_id: str
    log_path: str
    mode: str | None = None


class AIRuleItem(BaseModel):
    """草案里的一条规则，由界面勾选后原样回传。"""

    id: str
    name: str = ''
    level: str = 'task'
    action: str = ''
    match: str
    hint: str = ''
    hits: int = 0


class AIApplyRequest(BaseModel):
    """把用户确认过的完整规则列表写回规则集。"""

    profile_id: str
    rules: list[AIRuleItem]


class AIDryRunRequest(BaseModel):
    """把勾选的规则集在真实日志上试跑，不写任何文件。"""

    profile_id: str
    log_path: str
    rules: list[AIRuleItem]


class AIResumeAnalyzeRequest(BaseModel):
    """分析日志生成续跑声明草案；不写任何文件。"""

    profile_id: str
    log_path: str


class AIResumeDryRunRequest(BaseModel):
    """用真实日志验证人工确认后的续跑声明；不写任何文件。"""

    profile_id: str
    log_path: str
    resume: dict


class _Runtime:
    """由 GUI 拉起的运行子进程。"""

    def __init__(self) -> None:
        self.process: subprocess.Popen | None = None
        self.chain: str = ''
        self.started_at: str = ''


_runtime = _Runtime()
_runtime_lock = threading.Lock()


def _work_dir() -> str:
    return os_utils.get_work_dir()


def _state_dir() -> Path:
    return Path(os_utils.get_path_under_work_dir('config', 'state'))


def _pid_alive(pid: int | None) -> bool:
    """判断 pid 是否仍在运行（用于展示锁持有者）。"""
    if pid is None:
        return False
    try:
        import psutil

        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


# ----------------------------------------------------------------------
# 配置读取
# ----------------------------------------------------------------------

def run_config_payload() -> dict:
    """run.yml 的可编辑视图。"""
    config = RunConfig()
    try:
        window = config.run_window
        window_payload = {
            'start': window.start.strftime('%H:%M') if window else '',
            'end': window.end.strftime('%H:%M') if window else '',
        }
    except ValueError:
        window_payload = {'start': '', 'end': ''}

    return {
        'run_window': window_payload,
        'once_per_day': config.once_per_day,
        'deadline_minutes': config.deadline_minutes,
        'scheduler_enabled': config.scheduler_enabled,
        'scheduler_poll_seconds': config.scheduler_poll_seconds,
        'shutdown_after_run': config.shutdown_after_run,
        'on_locked': config.on_locked,
        'keep_awake': config.keep_awake,
        'elevate_scripts': config.elevate_scripts,
        'runner_task_registered': task_registered(),
        'run_as_sid': config.run_as_sid,
        'run_as_sid_action': config.run_as_sid_action,
        'autostart_enabled': config.autostart_enabled,
        'privacy_screen_close_key': config.privacy_screen_close_key,
        'retry': {
            'max_rounds': config.retry_max_rounds,
            'delay_seconds': config.retry_delay_seconds,
            'only_failed': config.retry_only_failed,
            'skip_on_config_error': config.retry_skip_on_config_error,
            'skip_on_crash': config.retry_skip_on_crash,
        },
        'schedule': config.schedule,
        'issues': config.validate(),
    }


def _report_sort_key(report: dict) -> str:
    """报告排序键：优先用结束时间，其次开始时间。"""
    return str(report.get('ended_at') or report.get('started_at') or '')


def _recent_reports() -> list[tuple[dict, Path]]:
    """收集所有可用的运行报告及其来源文件，按时间从新到旧排序。

    报告有两个来源，必须都看：
    - ``last-report.json``：GUI 手动运行脚本链时写入；
    - ``last-plan.json``：常驻调度跑完整条计划时写入（``chains[*].report``）。
      定时调度走提权计划任务，不会写 ``last-report.json``，只看后者会一直
      显示上一次手动运行的旧报告。
    """
    state_dir = _state_dir()
    reports: list[tuple[dict, Path]] = []

    single = state_dir / 'last-report.json'
    if single.exists():
        try:
            data = json.loads(single.read_text(encoding='utf-8'))
            if isinstance(data, dict) and _report_sort_key(data):
                reports.append((data, single))
        except (OSError, json.JSONDecodeError):
            pass

    plan = state_dir / 'last-plan.json'
    if plan.exists():
        try:
            data = json.loads(plan.read_text(encoding='utf-8'))
            if isinstance(data, dict):
                for chain in data.get('chains') or []:
                    if not isinstance(chain, dict):
                        continue
                    item = chain.get('report')
                    if isinstance(item, dict) and _report_sort_key(item):
                        reports.append((item, plan))
        except (OSError, json.JSONDecodeError):
            pass

    reports.sort(key=lambda pair: _report_sort_key(pair[0]), reverse=True)
    return reports


def _report_status_today(today: datetime.date) -> tuple[str, str] | None:
    """读最近一次运行报告，结束于今天时返回 (状态, 链名)。

    仅用于展示兜底：GUI 手动运行不写 daily_run.yml，脚本运行器结束时
    会写 config/state/last-report.json；定时调度则写 last-plan.json。
    两个来源都看，才能反映「今天确实跑过」。
    """
    candidates = _recent_reports()
    if not candidates:
        return None
    report = candidates[0][0]
    ended_at = _report_sort_key(report)
    if not ended_at.startswith(today.isoformat()):
        return None
    try:
        exit_code = int(report.get('exit_code'))
    except (TypeError, ValueError):
        exit_code = -1
    return status_from_exit_code(exit_code), str(report.get('chain') or '')


def status_payload() -> dict:
    """今日状态与进程占用。

    持久化状态来自 daily_run.yml（只由调度守护写入）；GUI 手动运行不写该文件，
    因此这里在展示层叠加活动进程与当日运行报告，避免「已经执行过仍显示未开始」。
    该叠加不改写 daily_run.yml，不影响 once_per_day 的补跑判断。
    """
    today = datetime.date.today()
    state = DailyRunState()
    record = state.load()
    status = state.status(today)

    runner_pid = SingleInstanceLock('chain_runner').holder_pid
    scheduler_pid = SingleInstanceLock().holder_pid
    runtime = _runtime_payload()
    runner_alive = runner_pid if _pid_alive(runner_pid) else None
    scheduler_alive = scheduler_pid if _pid_alive(scheduler_pid) else None

    note = ''
    if runtime['pid'] or runner_alive:
        status = STATUS_RUNNING
        running_chain = runtime['chain'] or ' → '.join(record.get('chains') or [])
        note = f'运行中 · {running_chain}' if running_chain else '运行中'
    elif status == STATUS_RUNNING:
        # 记录停在运行中但进程已退出：与 should_start 的判定保持一致，视为可补跑
        status = STATUS_INTERRUPTED
        note = '运行实例已退出，可补跑'
    elif status == STATUS_NOT_STARTED:
        report_status = _report_status_today(today)
        if report_status is not None:
            status, report_chain = report_status
            note = f'最近一次运行 · {report_chain}' if report_chain else '最近一次运行'

    return {
        'today': today.isoformat(),
        'weekday': WEEKDAY_KEYS[today.weekday()],
        'weekday_label': WEEKDAY_LABELS[WEEKDAY_KEYS[today.weekday()]],
        'daily_status': status,
        'daily_label': STATUS_LABELS.get(status, ''),
        'daily_note': note,
        'daily_record': {
            'date': record.get('date'),
            'chains': record.get('chains') or [],
            'started_at': record.get('started_at'),
            'finished_at': record.get('finished_at'),
            'exit_code': record.get('exit_code'),
        },
        'runner_pid': runner_alive,
        'scheduler_pid': scheduler_alive,
        'launched': runtime,
    }


def _runtime_payload() -> dict:
    with _runtime_lock:
        process = _runtime.process
        running = process is not None and process.poll() is None
        return {
            'chain': _runtime.chain if running else '',
            'pid': process.pid if running else None,
            'started_at': _runtime.started_at if running else '',
            'exit_code': None if running or process is None else process.returncode,
        }


def _script_rule_summary(script: ScriptConfig) -> dict:
    """脚本当前生效的日志规则摘要。

    口径与运行时一致：任务级错误看 ``parse_fail_fast``（无错误正则即视为未启用），
    打转看显式配置且未关闭，段内轮转必须要 ``runtime: true`` 才真正参与终止。
    """
    fail_fast_raw = script.fail_fast if isinstance(script.fail_fast, dict) else {}
    stall_raw = script.stall if isinstance(script.stall, dict) else {}
    loop_raw = script.loop if isinstance(script.loop, dict) else {}

    fail_fast = parse_fail_fast(fail_fast_raw) if fail_fast_raw else None
    loop = parse_loop(loop_raw) if loop_raw else None

    error_on = bool(fail_fast and fail_fast.enabled)
    stall_on = bool(stall_raw) and stall_raw.get('enabled', True) is not False
    loop_on = bool(loop and loop.enabled)
    # 配了 loop 但没开 runtime 或缺段正则：只用于试跑，运行时不算数
    loop_pending = bool(loop_raw) and not loop_on

    return {
        'error': error_on,
        'error_action': fail_fast.action if error_on else '',
        'stall': stall_on,
        'loop': loop_on,
        'loop_pending': loop_pending,
        'count': sum(1 for flag in (error_on, stall_on, loop_on) if flag),
    }


def _chain_summary(name: str) -> dict:
    config = ScriptChainConfig(name)
    scripts = config.script_list
    return {
        'name': name,
        'script_count': len(scripts),
        'enabled_count': sum(1 for script in scripts if script.enabled),
        'invalid_count': sum(1 for script in scripts if script.invalid_message),
        'rule_covered': sum(1 for script in scripts if _script_rule_summary(script)['count']),
        'games': sorted({script.game_display_name for script in scripts}),
    }


def _chain_payload(name: str) -> dict:
    config = ScriptChainConfig(name)
    run_config = RunConfig()
    scripts: list[dict] = []
    for index, script in enumerate(config.script_list):
        item = script.to_dict()
        item.update({
            'idx': index,
            'script_display_name': script.script_display_name,
            'game_display_name': script.game_display_name,
            'script_process_display_name': script.script_process_display_name,
            'check_done_display_name': script.check_done_display_name,
            'computer_operation_display_name': script.computer_operation_display_name,
            'invalid_message': script.invalid_message,
            'attached_to_prev': config.is_attached_to_prev(index),
        })
        scripts.append(item)

    return {
        'name': name,
        'path': str(config.file_path),
        'scripts': scripts,
        'warnings': config.config_warnings(),
        # 失败重试是整链维度的设置（config/run.yml），界面上和脚本规则一起展示
        'retry': {
            'max_rounds': run_config.retry_max_rounds,
            'delay_seconds': run_config.retry_delay_seconds,
            'only_failed': run_config.retry_only_failed,
        },
    }


def _chain_exists(name: str) -> bool:
    return name in chain_schedule.list_available_chains()


def _invalid_chain_name(name: str) -> bool:
    return not name or any(char in name for char in '\\/:*?"<>|')


def _unique_chain_name(base: str) -> str:
    """在已有脚本链里找一个不冲突的名字：base、base2、base3……"""
    existing = set(chain_schedule.list_available_chains())
    if base not in existing:
        return base
    index = 2
    while f'{base}{index}' in existing:
        index += 1
    return f'{base}{index}'


def _notify_config() -> NotifyConfig:
    return NotifyConfig(None, {})


def _notify_payload() -> dict:
    config = _notify_config()
    return {
        'title': config.title,
        'enable_notify': config.enable_notify,
        'enable_before_notify': config.enable_before_notify,
        'preferences': push_settings.preferences_payload(),
    }


def _settings_payload() -> dict:
    repo_config = RepoConfig()
    env_config = EnvConfig(repo_config)
    return {
        'repository': {
            'primary': repo_config.primary_repository.repository_id,
            'options': [
                {
                    'label': item.label,
                    'value': item.repository_id,
                    'url': item.url,
                    'use_proxy': item.use_proxy,
                }
                for item in repo_config.repositories
            ],
        },
        'resource_source': env_config.resource_source,
        'resource_source_order': env_config.get_resource_source_order(),
        'resource_sources': [
            {'label': item.label, 'value': item.source_id}
            for item in repo_config.resource_sources
        ],
    }


def ai_settings_payload() -> dict:
    """AI 模型设置；密钥只回掩码，明文永不出后端。"""
    config = AIConfig()
    return {
        'enabled': config.enabled,
        'base_url': config.base_url,
        'chat_url': config.chat_url,
        'model': config.model,
        'has_key': config.has_api_key,
        'masked_key': config.masked_api_key,
        'timeout_seconds': config.timeout_seconds,
        'temperature': config.temperature,
        'max_tokens': config.max_tokens,
        'max_sample_chars': config.max_sample_chars,
        'verify_ssl': config.verify_ssl,
        'update_mode': config.update_mode,
        'update_modes': [
            {'value': key, 'label': label} for key, label in UPDATE_MODE_LABEL.items()
        ],
        'prompt_extra': config.prompt_extra,
        'config_path': config.file_path or '',
    }


def _dialog_initial_dir(initial: str) -> str:
    """把待选路径转换为对话框的初始目录。"""
    text = (initial or '').strip().strip('"')
    if not text:
        return ''
    path = text if os.path.isdir(text) else os.path.dirname(text)
    return path if path and os.path.isdir(path) else ''


def pick_local_path(kind: str, initial: str = '') -> str:
    """弹出系统文件 / 目录选择窗口，返回所选路径；取消时返回空字符串。"""
    import tkinter as tk
    from tkinter import filedialog

    root = tk.Tk()
    root.withdraw()
    root.attributes('-topmost', True)
    try:
        if kind == 'dir':
            path = filedialog.askdirectory(
                initialdir=_dialog_initial_dir(initial),
                title='选择目录',
                mustexist=False,
            )
        else:
            path = filedialog.askopenfilename(
                initialdir=_dialog_initial_dir(initial),
                title='选择文件',
                filetypes=[
                    ('可执行文件', '*.exe *.bat *.cmd *.py *.lnk'),
                    ('所有文件', '*.*'),
                ],
            )
    finally:
        root.destroy()
    return path or ''


def _options_payload() -> dict:
    return {
        'script_type': [
            {'label': '外部程序', 'value': ScriptType.EXTERNAL},
            {'label': 'Python 脚本', 'value': ScriptType.PYTHON},
            {'label': '电脑操作', 'value': ScriptType.COMPUTER_OP},
        ],
        'check_done': [
            {'label': item.value.label, 'value': item.value.value, 'desc': item.value.desc}
            for item in CheckDoneMethods
        ],
        'game': [
            {'label': item.value.label, 'value': item.value.value}
            for item in GameProcessName
        ],
        'script_process': [
            {
                'label': item.value.label,
                'value': item.value.value,
            }
            for item in ScriptProcessName
        ],
        'computer_operation': [
            {'label': item.value.label, 'value': item.value.value}
            for item in ComputerOperation
        ],
        'attach_direction': [
            {'label': '不挂靠', 'value': AttachDirection.NONE},
            {'label': '挂靠前一个', 'value': AttachDirection.PRE},
            {'label': '挂靠后一个', 'value': AttachDirection.POST},
        ],
        'lock_policies': [
            {'label': '跳过本次', 'value': 'abort'},
            {'label': '重启一次', 'value': 'reboot'},
            {'label': '等待解锁', 'value': 'wait'},
        ],
        'weekdays': [
            {'label': WEEKDAY_LABELS[key], 'value': key}
            for key in (*WEEKDAY_KEYS, SCHEDULE_DEFAULT_KEY)
        ],
    }


def latest_report() -> dict:
    """最近一次运行报告。

    定时调度只写 ``last-plan.json``，GUI 手动运行只写 ``last-report.json``，
    这里统一取两者中结束时间最新的那份，避免界面一直显示上一次手动运行的旧报告。
    """
    text_path = _state_dir() / 'last-report.txt'
    text = ''
    if text_path.exists():
        try:
            text = text_path.read_text(encoding='utf-8')
        except OSError:
            text = ''

    candidates = _recent_reports()
    if not candidates:
        return {
            'report': None,
            'text': text,
            'path': str(_state_dir() / 'last-report.json'),
            'updated_at': None,
        }

    report, source_path = candidates[0]
    try:
        updated_at = datetime.datetime.fromtimestamp(
            source_path.stat().st_mtime,
        ).strftime('%Y-%m-%d %H:%M:%S')
    except OSError:
        updated_at = None
    return {
        'report': report,
        'text': text,
        'path': str(source_path),
        'updated_at': updated_at,
    }


def tail_logs(lines: int = 200) -> dict:
    """读取 .log 目录下最新日志文件的尾部。"""
    log_dir = Path(os_utils.get_path_under_work_dir('.log'))
    if not log_dir.exists():
        return {'file': '', 'lines': []}
    files = sorted(
        (path for path in log_dir.glob('*.log') if path.is_file()),
        key=lambda path: path.stat().st_mtime,
        reverse=True,
    )
    if not files:
        return {'file': '', 'lines': []}

    target = files[0]
    try:
        with open(target, 'r', encoding='utf-8', errors='replace') as file:
            content = file.readlines()
    except OSError:
        return {'file': str(target), 'lines': []}
    return {
        'file': str(target),
        'lines': [line.rstrip('\n') for line in content[-max(1, lines):]],
    }


# ----------------------------------------------------------------------
# 运行控制
# ----------------------------------------------------------------------

def _launcher_argv(*extra: str) -> list[str]:
    if getattr(sys, 'frozen', False):
        return [sys.executable, *extra]
    return [sys.executable, '-m', 'script_chainer.win_exe.launcher', *extra]


def _launch(argv: list[str]) -> subprocess.Popen:
    src_dir = str(Path(__file__).resolve().parents[2])
    env = os.environ.copy()
    env['PYTHONPATH'] = src_dir + os.pathsep + env.get('PYTHONPATH', '')
    creation_flags = 0
    if sys.platform == 'win32':
        creation_flags = subprocess.CREATE_NEW_PROCESS_GROUP
    return subprocess.Popen(
        argv,
        cwd=_work_dir(),
        env=env,
        creationflags=creation_flags,
    )


def _launch_chain(name: str, debug_index: int | None) -> dict:
    with _runtime_lock:
        process = _runtime.process
        if process is not None and process.poll() is None:
            raise HTTPException(
                status_code=409,
                detail=f'已有脚本链 {_runtime.chain} 在运行 (pid={process.pid})',
            )

        argv = _launcher_argv('--onedragon', '--chain', name)
        if debug_index is not None:
            argv += ['--debug-index', str(debug_index)]
        process = _launch(argv)
        _runtime.process = process
        _runtime.chain = name
        _runtime.started_at = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        return {'pid': process.pid, 'chain': name}


def _stop_launched() -> dict:
    """停止当前运行的脚本链。

    开启提权运行时，界面拉起的子进程只是等待中的包装进程，真正执行脚本链的是
    它通过 UAC 拉起的提权 runner（由单实例锁记录 PID）。低权限界面无法直接结束
    提权进程，因此先写停止请求让 runner 自行退出，超时再尝试结束进程树。
    """
    from script_chainer.services.daemon_control import request_runner_stop, stop_process_tree

    with _runtime_lock:
        process = _runtime.process
        launched_pid = process.pid if process is not None and process.poll() is None else None
        _runtime.process = None
        _runtime.chain = ''
        _runtime.started_at = ''

    holder = SingleInstanceLock('chain_runner').holder_pid
    runner_pid = holder if holder and holder != os.getpid() and _pid_alive(holder) else None

    stopped_any = False
    problems: list[str] = []
    if runner_pid is not None:
        ok, message = request_runner_stop(runner_pid)
        if ok:
            stopped_any = True
        else:
            problems.append(message)

    if launched_pid is not None and launched_pid != runner_pid:
        ok, message = stop_process_tree(launched_pid)
        if ok:
            stopped_any = True
        else:
            problems.append(message)

    if stopped_any:
        return {'stopped': True, 'message': '已停止脚本链运行实例'}
    if problems:
        return {'stopped': False, 'message': '停止脚本链失败：' + '；'.join(problems)}
    return {'stopped': False, 'message': '没有由控制台启动的运行实例'}


# ----------------------------------------------------------------------
# 更新下载进度
# ----------------------------------------------------------------------

# 下载在 /api/update/apply 请求线程内同步进行，进度查询走另一线程，加锁保护。
_UPDATE_PROGRESS_LOCK = threading.Lock()
_UPDATE_PROGRESS: dict[str, Any] = {
    'active': False,
    'phase': 'idle',
    'percent': 0,
    'downloaded_bytes': 0,
    'total_bytes': 0,
    'bytes_per_second': 0,
    'message': '',
    'source_id': '',
    'target': '',
}


def _reset_update_progress(target: str = '') -> None:
    """开始一次更新：重置进度状态。"""
    with _UPDATE_PROGRESS_LOCK:
        _UPDATE_PROGRESS.update({
            'active': True,
            'phase': 'preparing',
            'percent': 0,
            'downloaded_bytes': 0,
            'total_bytes': 0,
            'bytes_per_second': 0,
            'message': '正在准备更新…',
            'source_id': '',
            'target': target,
        })


def _set_update_progress(**changes: Any) -> None:
    """局部更新进度字段。"""
    with _UPDATE_PROGRESS_LOCK:
        _UPDATE_PROGRESS.update(changes)


def _update_progress_snapshot() -> dict[str, Any]:
    """返回进度快照（副本，避免调用方改到共享状态）。"""
    with _UPDATE_PROGRESS_LOCK:
        return dict(_UPDATE_PROGRESS)


def _apply_progress_callback(progress) -> None:
    """把下载器的结构化进度映射到界面展示字段。"""
    _set_update_progress(
        phase=progress.phase,
        percent=round(max(0.0, min(1.0, progress.progress)) * 100, 1),
        downloaded_bytes=progress.downloaded_bytes,
        total_bytes=progress.total_bytes,
        bytes_per_second=progress.bytes_per_second,
        message=progress.message or '',
        source_id=getattr(progress, 'source_id', '') or '',
    )


# ----------------------------------------------------------------------
# 应用
# ----------------------------------------------------------------------

def _check_update(channel: str) -> dict:
    """检查最新版本，失败时把错误写进返回值。"""
    from script_chainer.services.github_update_service import GithubUpdateService

    repo_config = RepoConfig()
    service = GithubUpdateService(SimpleNamespace(
        env_config=EnvConfig(repo_config),
        repo_config=repo_config,
    ))
    result = {
        'current_version': __version__,
        'channel': channel,
        'stable': '',
        'beta': '',
        'target': '',
        'can_update': False,
        'message': '',
    }
    try:
        stable, beta = service.get_latest_tags()
    except Exception as e:
        result['message'] = f'检查更新失败：{e}'
        return result

    result['stable'] = stable
    result['beta'] = beta
    target = beta if channel == 'beta' else stable
    result['target'] = target

    if not target:
        result['message'] = '该通道暂无可用版本'
        return result
    if not os_utils.run_in_exe():
        result['message'] = f'当前版本 {__version__}，最新 {target}；非发布版无法自动更新'
        return result
    if target == __version__:
        result['message'] = f'已是最新版本 {__version__}'
        return result

    result['can_update'] = True
    result['message'] = f'可更新：{__version__} → {target}'
    return result


def _schedule_exit_after_update(on_exit=None, delay: float = 1.5) -> None:
    """在响应返回后退出当前进程，让替换脚本能拿到文件锁。

    替换脚本会等本进程退出后才覆盖 exe 与 .runtime；如果界面进程不退，
    文件被占用，脚本只能回滚，用户会看到「更新完没反应」。
    """

    def worker() -> None:
        import time as _time

        _time.sleep(delay)
        try:
            if on_exit is not None:
                on_exit()
        except Exception:
            pass
        # 兜底：回调没把进程关干净（窗口未关 / 托盘未退）时强制结束，
        # 否则 exe 与 .runtime 一直被占用，替换脚本只能回滚。
        _time.sleep(8)
        os._exit(0)

    threading.Thread(target=worker, name='update-exit', daemon=True).start()


def _apply_update(target_tag: str, on_exit=None) -> dict:
    """下载更新包并启动替换脚本，随后退出当前进程。"""
    if not os_utils.run_in_exe():
        raise HTTPException(status_code=400, detail='当前不是发布版，无法自动更新')

    from one_dragon.base.config.notify_config import NotifyConfig as _NotifyConfig

    from script_chainer.context.script_chainer_context import ScriptChainerContext
    from script_chainer.services.github_update_service import GithubUpdateService

    ctx = ScriptChainerContext()
    ctx.notify_config = _NotifyConfig(None, {})
    service = GithubUpdateService(ctx)
    spec = service.build_download_spec(target_tag)

    if spec.before_download is not None:
        spec.before_download()

    _reset_update_progress(target_tag)
    downloader = spec.downloader_factory()
    try:
        success = downloader.download(
            source_order=spec.source_order,
            proxy_url=ctx.env_config.personal_proxy if ctx.env_config.is_personal_proxy else None,
            ghproxy_url=ctx.env_config.gh_proxy_url if ctx.env_config.is_gh_proxy else None,
            skip_if_existed=False,
            status_callback=_apply_progress_callback,
        )
    except Exception:
        _set_update_progress(active=False, phase='failed', message='更新包下载失败')
        raise
    if not success:
        _set_update_progress(active=False, phase='failed', message='更新包下载失败')
        raise HTTPException(status_code=500, detail='更新包下载失败，请检查网络或换一个下载源')

    _set_update_progress(phase='installing', percent=100, message='更新包已下载，正在安装…')

    if spec.after_download is not None:
        spec.after_download(True)

    _set_update_progress(phase='done', percent=100, message='安装已就绪，程序即将重启…')
    _schedule_exit_after_update(on_exit)

    return {
        'applied': True,
        'target': target_tag,
        'message': '更新包已就绪，程序将退出并自动重启完成替换，请稍候',
    }


def create_app(on_theme_change=None, on_exit=None) -> FastAPI:
    """构造 FastAPI 应用。

    Args:
        on_theme_change: 主题切换回调，接收 'dark' / 'light'，用于同步原生标题栏。
        on_exit: 退出界面进程的回调，自动更新替换文件前调用。
    """
    app = FastAPI(title='OneDragon ScriptChainer Plus', version=__version__, docs_url=None, redoc_url=None)

    @app.post('/api/theme')
    def set_theme(body: ThemeRequest) -> dict:
        theme = 'light' if body.theme == 'light' else 'dark'
        if on_theme_change is not None:
            try:
                on_theme_change(theme)
            except Exception as e:
                print(f'同步标题栏主题失败: {e}', file=sys.stderr)
        return {'theme': theme}

    @app.get('/api/bootstrap')
    def bootstrap() -> dict:
        today = datetime.date.today()
        run_config = RunConfig()
        return {
            'version': __version__,
            'status': status_payload(),
            'run_config': run_config_payload(),
            'today_plan': chain_schedule.resolve_chains_for_date(run_config, today),
            'chains': [_chain_summary(name) for name in chain_schedule.list_available_chains()],
            'report': latest_report(),
            'notify': _notify_payload(),
            'settings': _settings_payload(),
            'options': _options_payload(),
            'logs': tail_logs(80),
        }

    @app.get('/api/status')
    def status() -> dict:
        return status_payload()

    @app.get('/api/chains')
    def list_chains() -> list[dict]:
        return [_chain_summary(name) for name in chain_schedule.list_available_chains()]

    @app.get('/api/chains/{name}')
    def get_chain(name: str) -> dict:
        if not _chain_exists(name):
            raise HTTPException(status_code=404, detail=f'脚本链 {name} 不存在')
        return _chain_payload(name)

    @app.post('/api/chains')
    def create_chain(body: CreateChainRequest) -> dict:
        name = body.name.strip()
        if _invalid_chain_name(name):
            raise HTTPException(status_code=400, detail='脚本链名称不能为空或包含路径字符')
        if _chain_exists(name):
            raise HTTPException(status_code=409, detail=f'脚本链 {name} 已存在')
        config = ScriptChainConfig(name)
        config.script_list = []
        config.save()
        return _chain_payload(name)

    @app.post('/api/chains/{name}/copy')
    def copy_chain(name: str, body: CopyChainRequest | None = None) -> dict:
        if not _chain_exists(name):
            raise HTTPException(status_code=404, detail=f'脚本链 {name} 不存在')

        requested = (body.name or '').strip() if body else ''
        if requested:
            if _invalid_chain_name(requested):
                raise HTTPException(status_code=400, detail='脚本链名称不能为空或包含路径字符')
            if _chain_exists(requested):
                raise HTTPException(status_code=409, detail=f'脚本链 {requested} 已存在')
            target = requested
        else:
            target = _unique_chain_name(f'{name} 副本')

        source = ScriptChainConfig(name)
        allowed = ScriptChainConfig._script_config_fields
        config = ScriptChainConfig(target)
        config.script_list = [
            ScriptConfig(**{
                key: value for key, value in script.to_dict().items() if key in allowed
            })
            for script in source.script_list
        ]
        config.init_idx()
        config.save()
        return _chain_payload(target)

    @app.post('/api/chains/{name}/rename')
    def rename_chain(name: str, body: RenameChainRequest) -> dict:
        if not _chain_exists(name):
            raise HTTPException(status_code=404, detail=f'脚本链 {name} 不存在')
        new_name = (body.name or '').strip()
        if _invalid_chain_name(new_name):
            raise HTTPException(status_code=400, detail='脚本链名称不能为空或包含路径字符')
        if new_name == name:
            raise HTTPException(status_code=400, detail='新名称与原名称相同')
        if _chain_exists(new_name):
            raise HTTPException(status_code=409, detail=f'脚本链 {new_name} 已存在')

        config = ScriptChainConfig(name)
        old_path = Path(config.file_path)
        new_path = old_path.with_name(f'{new_name}.yml')
        # 再按文件存在性挡一次：名称比较若因编码差异失效，也绝不能覆盖已有链
        if new_path.exists():
            raise HTTPException(status_code=409, detail=f'脚本链 {new_name} 已存在')
        try:
            old_path.rename(new_path)
        except OSError as e:
            raise HTTPException(status_code=500, detail=f'重命名失败: {e}') from e

        # 文件名即链名，改完还要同步周计划里的引用，否则计划会指向不存在的链
        updated_refs = 0
        try:
            run_config = RunConfig()
            next_schedule: dict[str, list[str]] = {}
            for key, chains in run_config.schedule.items():
                renamed = [new_name if item == name else item for item in chains]
                if renamed != chains:
                    updated_refs += 1
                next_schedule[key] = renamed
            if updated_refs:
                run_config.update('schedule', next_schedule)
        except Exception as e:
            raise HTTPException(
                status_code=500,
                detail=f'链已改名为 {new_name}，但周计划引用同步失败: {e}；请手动修改 config/run.yml',
            ) from e

        return {
            **_chain_payload(new_name),
            'renamed_from': name,
            'updated_references': updated_refs,
        }

    @app.put('/api/chains/{name}')
    def save_chain(name: str, body: ChainPatch) -> dict:
        if not _chain_exists(name):
            raise HTTPException(status_code=404, detail=f'脚本链 {name} 不存在')
        config = ScriptChainConfig(name)
        allowed = ScriptChainConfig._script_config_fields
        scripts: list[ScriptConfig] = []
        for raw in body.scripts:
            if not isinstance(raw, dict):
                raise HTTPException(status_code=400, detail='scripts 中每一项都必须是对象')
            try:
                scripts.append(ScriptConfig(**{
                    key: value for key, value in raw.items() if key in allowed
                }))
            except TypeError as e:
                raise HTTPException(status_code=400, detail=f'脚本配置字段不合法: {e}') from e
        config.script_list = scripts
        config.init_idx()
        config.save()
        return _chain_payload(name)

    @app.delete('/api/chains/{name}')
    def delete_chain(name: str) -> dict:
        if not _chain_exists(name):
            raise HTTPException(status_code=404, detail=f'脚本链 {name} 不存在')
        references = chain_schedule.find_chain_references(name)
        if references:
            raise HTTPException(
                status_code=409,
                detail=f'脚本链 {name} 仍被引用：{", ".join(references)}，请先修改周计划',
            )
        config = ScriptChainConfig(name)
        try:
            Path(config.file_path).unlink()
        except OSError as e:
            raise HTTPException(status_code=500, detail=f'删除失败: {e}') from e
        return {'deleted': name}

    @app.post('/api/chains/{name}/run')
    def run_chain(name: str, body: LaunchRequest | None = None) -> dict:
        if not _chain_exists(name):
            raise HTTPException(status_code=404, detail=f'脚本链 {name} 不存在')
        debug_index = body.debug_index if body else None
        return _launch_chain(name, debug_index)

    @app.post('/api/run/stop')
    def stop_run() -> dict:
        return _stop_launched()

    @app.get('/api/run-config')
    def get_run_config() -> dict:
        return run_config_payload()

    @app.put('/api/run-config')
    def update_run_config(body: RunConfigPatch) -> dict:
        config = RunConfig()
        fields = body.model_dump(exclude_unset=True)
        try:
            window = fields.pop('run_window', None)
            if window is not None:
                config.update_run_window(window.get('start', ''), window.get('end', ''))

            retry = fields.pop('retry', None)
            if retry is not None:
                current = config.get('retry', {})
                current = current if isinstance(current, dict) else {}
                config.update('retry', {**current, **retry})

            schedule = fields.pop('schedule', None)
            if schedule is not None:
                _save_schedule(config, schedule)

            for key, value in fields.items():
                config.update(key, value)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

        warning = None
        if config.elevate_scripts:
            # 首次开启需要一次 UAC 注册提权计划任务，之后由常驻调度静默触发
            warning = ensure_task_registered()

        payload = run_config_payload()
        if warning:
            payload['warning'] = warning
        return payload

    @app.put('/api/run-config/schedule')
    def update_schedule(body: SchedulePatch) -> dict:
        config = RunConfig()
        try:
            _save_schedule(config, body.schedule)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e
        return run_config_payload()

    @app.post('/api/plan/run')
    def run_plan() -> dict:
        error = launch_plan_now()
        if error is not None:
            raise HTTPException(status_code=500, detail=error)
        return {'started': True}

    @app.post('/api/scheduler/start')
    def start_scheduler() -> dict:
        error = launch_daemon_now()
        if error is not None:
            raise HTTPException(status_code=500, detail=error)
        return {'started': True}

    @app.get('/api/report')
    def get_report() -> dict:
        return latest_report()

    @app.get('/api/logs')
    def get_logs(lines: int = 200) -> dict:
        return tail_logs(lines)

    @app.get('/api/notify')
    def get_notify() -> dict:
        return _notify_payload()

    @app.put('/api/notify')
    def update_notify(body: NotifyPatch) -> dict:
        config = _notify_config()
        fields = body.model_dump(exclude_unset=True)
        if 'title' in fields and fields['title']:
            config.title = fields['title']
        if 'enable_notify' in fields and fields['enable_notify'] is not None:
            config.enable_notify = fields['enable_notify']
        if 'enable_before_notify' in fields and fields['enable_before_notify'] is not None:
            config.enable_before_notify = fields['enable_before_notify']
        return _notify_payload()

    # 推送渠道：首次访问才加载 PushService（cv2 等重依赖），避免拖慢桌面壳启动
    @app.get('/api/push/channels')
    def get_push_channels(wait: float = 25.0) -> dict:
        return push_settings.catalog_payload(max(0.0, min(wait, 30.0)))

    @app.put('/api/push/channels/{channel_id}')
    def update_push_channel(channel_id: str, body: PushChannelPatch) -> dict:
        try:
            return push_settings.save_channel(channel_id, body.values)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=f'推送渠道 {channel_id} 不存在') from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.put('/api/push/preferences')
    def update_push_preferences(body: PushPreferencePatch) -> dict:
        try:
            preferences = push_settings.save_preferences(body.send_image, body.proxy)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {'preferences': preferences}

    @app.post('/api/push/test')
    def test_push(body: PushTestRequest | None = None) -> dict:
        channel_id = (body.channel_id if body else '') or ''
        title = (body.title if body else '') or ''
        try:
            return push_settings.test_channel(channel_id or None, title)
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

    @app.get('/api/settings')
    def get_settings() -> dict:
        return _settings_payload()

    @app.put('/api/settings')
    def update_settings(body: SettingsPatch) -> dict:
        repo_config = RepoConfig()
        env_config = EnvConfig(repo_config)

        if body.repository_id is not None:
            repository_ids = {item.repository_id for item in repo_config.repositories}
            if body.repository_id not in repository_ids:
                raise HTTPException(
                    status_code=400,
                    detail=f'未知代码源 {body.repository_id}，可用：{", ".join(sorted(repository_ids))}',
                )
            data = repo_config.data
            repositories = data.setdefault('repositories', {})
            repositories['primary'] = body.repository_id
            repo_config.save()

        if body.resource_source is not None:
            options = {item.source_id for item in repo_config.resource_sources}
            options.add(RepoConfig.AUTO_RESOURCE_SOURCE_VALUE)
            if body.resource_source not in options:
                raise HTTPException(
                    status_code=400,
                    detail=f'未知资源源 {body.resource_source}，可用：{", ".join(sorted(options))}',
                )
            env_config.resource_source = body.resource_source

        return _settings_payload()

    @app.get('/api/options')
    def options() -> dict:
        return _options_payload()

    @app.get('/api/update/progress')
    def update_progress() -> dict:
        return _update_progress_snapshot()

    @app.post('/api/update/check')
    def check_update(body: UpdateCheckRequest | None = None) -> dict:
        channel = (body.channel if body else 'stable') or 'stable'
        if channel not in ('stable', 'beta'):
            raise HTTPException(status_code=400, detail=f'未知通道 {channel}')
        return _check_update(channel)

    @app.post('/api/update/apply')
    def apply_update(body: UpdateCheckRequest | None = None) -> dict:
        channel = (body.channel if body else 'stable') or 'stable'
        info = _check_update(channel)
        if not info['can_update']:
            raise HTTPException(status_code=400, detail=info['message'])
        return _apply_update(info['target'], on_exit)

    # ------------------------------------------------------------------
    # 日志规则集
    # ------------------------------------------------------------------

    @app.get('/api/rules')
    def list_rule_profiles() -> dict:
        return {
            'dir': str(log_rules.rules_dir()),
            'profiles': log_rules.list_profiles(),
        }

    @app.get('/api/rules/{profile_id}')
    def get_rule_profile(profile_id: str) -> dict:
        try:
            return log_rules.get_profile(profile_id)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post('/api/rules/import')
    def import_rule_profile(body: RuleImportRequest) -> dict:
        try:
            profile = log_rules.import_profile(body.path, body.overwrite, body.game)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {'profile': profile, 'profiles': log_rules.list_profiles()}

    @app.post('/api/rules/probe')
    def probe_rule_profile(body: RuleProbeRequest) -> dict:
        try:
            return log_rules.probe(body.profile_id, body.log_path)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post('/api/rules/apply')
    def apply_rule_profile(body: RuleApplyRequest) -> dict:
        """把规则集转成 fail_fast / stall / loop 写进指定脚本。"""
        if not _chain_exists(body.chain):
            raise HTTPException(status_code=404, detail=f'脚本链 {body.chain} 不存在')
        try:
            rules = log_rules.runtime_rules(body.profile_id)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        config = ScriptChainConfig(body.chain)
        scripts = config.script_list
        if not scripts:
            raise HTTPException(status_code=400, detail='该脚本链还没有脚本，无法应用规则')
        if not 0 <= body.index < len(scripts):
            raise HTTPException(status_code=400, detail=f'脚本下标越界：{body.index}')

        target = scripts[body.index]
        target.fail_fast = rules['fail_fast']
        target.stall = rules['stall']
        target.loop = rules['loop']
        # 规则集没声明续跑时保留脚本上已有的设置，避免「应用规则」把续跑关掉
        if rules.get('resume'):
            target.resume = rules['resume']
        config.script_list = scripts
        config.init_idx()
        config.save()
        return {
            'applied': {
                'chain': body.chain,
                'index': body.index,
                'script': target.script_display_name,
                'error_patterns': len(rules['fail_fast']['error_patterns']),
                'warn_patterns': len(rules['fail_fast'].get('warn_patterns') or []),
                'ignore_patterns': len(rules['fail_fast']['ignore_patterns']),
                'fail_fast_action': rules['fail_fast'].get('action', 'report'),
                'loop_enabled': bool(rules['loop'].get('enabled')),
                'loop_runtime': bool(rules['loop'].get('runtime')),
                'resume_enabled': bool(target.resume.get('enabled')),
                'resume_adapter': str(target.resume.get('adapter') or ''),
            },
            'chain': _chain_payload(body.chain),
        }

    # ------------------------------------------------------------------
    # 规则集 resume 声明：与 /api/ai/apply 分开，两条写回路径互不覆盖。
    # 路径独立而不是 /api/rules/resume，避开上面 /api/rules/{profile_id} 的动态匹配。
    # ------------------------------------------------------------------

    @app.get('/api/resume-rules')
    def get_resume_rules(profile_id: str) -> dict:
        try:
            profile = log_rules.get_profile(profile_id)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return {
            'profile_id': profile['id'],
            'name': profile['name'],
            'version': profile['version'],
            'resume': profile.get('resume') or {},
        }

    @app.post('/api/resume-rules')
    def save_resume_rules(body: RuleResumeRequest) -> dict:
        try:
            profile = log_rules.replace_resume(body.profile_id, body.changes)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {'profile': profile, 'profiles': log_rules.list_profiles()}

    # ------------------------------------------------------------------
    # 失败重跑续跑：适配器自述（脚本「高级」页的续跑开关按它渲染）
    # ------------------------------------------------------------------

    @app.get('/api/resume/adapters')
    def list_resume_adapters() -> dict:
        return {'adapters': resume.adapters()}

    # ------------------------------------------------------------------
    # AI 模型与日志分析
    # ------------------------------------------------------------------

    @app.get('/api/ai/settings')
    def get_ai_settings() -> dict:
        return ai_settings_payload()

    @app.put('/api/ai/settings')
    def update_ai_settings(body: AISettingsPatch) -> dict:
        config = AIConfig()
        data = config.data if isinstance(config.data, dict) else {}
        config.data = data

        if body.enabled is not None:
            data['enabled'] = bool(body.enabled)
        if body.base_url is not None:
            data['base_url'] = body.base_url.strip()
        if body.model is not None:
            data['model'] = body.model.strip()
        if body.clear_key:
            data.pop('api_key', None)
        elif body.api_key is not None and body.api_key.strip():
            data['api_key'] = encrypt_secret(body.api_key.strip())
        if body.timeout_seconds is not None:
            data['timeout_seconds'] = max(10, int(body.timeout_seconds))
        if body.temperature is not None:
            data['temperature'] = min(2.0, max(0.0, float(body.temperature)))
        if body.max_tokens is not None:
            data['max_tokens'] = max(256, int(body.max_tokens))
        if body.max_sample_chars is not None:
            data['max_sample_chars'] = max(2000, int(body.max_sample_chars))
        if body.update_mode is not None:
            mode = body.update_mode.strip().lower()
            if mode not in UPDATE_MODE_LABEL:
                raise HTTPException(status_code=400, detail=f'未知的更新策略 {mode}')
            data['update_mode'] = mode
        if body.verify_ssl is not None:
            data['verify_ssl'] = bool(body.verify_ssl)
        if body.prompt_extra is not None:
            data['prompt_extra'] = body.prompt_extra.strip()

        config.save()
        return ai_settings_payload()

    @app.post('/api/ai/test')
    def test_ai(body: AITestRequest | None = None) -> dict:
        """用已保存的配置发一次最小请求；body 可临时覆盖，便于先测后存。"""
        config = AIConfig()
        if body is not None:
            data = config.data if isinstance(config.data, dict) else {}
            config.data = data
            if body.base_url and body.base_url.strip():
                data['base_url'] = body.base_url.strip()
            if body.model and body.model.strip():
                data['model'] = body.model.strip()
            if body.api_key and body.api_key.strip():
                data['api_key'] = encrypt_secret(body.api_key.strip())
            if body.timeout_seconds:
                data['timeout_seconds'] = max(10, int(body.timeout_seconds))
            if body.verify_ssl is not None:
                data['verify_ssl'] = bool(body.verify_ssl)
        try:
            return ai_analyzer.test_connection(config)
        except ai_analyzer.AIAnalysisError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post('/api/ai/analyze')
    def analyze_logs(body: AIAnalyzeRequest) -> dict:
        """分析日志产出规则草案。不写任何文件，写入必须再走 /api/ai/apply。"""
        if not AIConfig().enabled:
            raise HTTPException(status_code=400, detail='AI 分析未启用，请先在设置里打开开关')
        try:
            return ai_analyzer.analyze(body.profile_id, body.log_path, body.mode)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ai_analyzer.AIAnalysisError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post('/api/ai/dryrun')
    def dryrun_ai_rules(body: AIDryRunRequest) -> dict:
        """把勾选的规则集在真实日志上试跑，产出命中/误伤报告，不写任何文件。"""
        try:
            return ai_analyzer.dry_run(
                body.profile_id, body.log_path,
                [item.model_dump() for item in body.rules],
            )
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ai_analyzer.AIAnalysisError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post('/api/ai/apply')
    def apply_ai_rules(body: AIApplyRequest) -> dict:
        """把用户确认过的规则列表写回规则集（只改 rules 段，其余保留）。"""
        try:
            profile = ai_analyzer.apply_rules(
                body.profile_id,
                [item.model_dump() for item in body.rules],
            )
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ai_analyzer.AIAnalysisError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {'profile': profile, 'profiles': log_rules.list_profiles()}

    # ------------------------------------------------------------------
    # AI 续跑声明草案：与规则草案两条独立链路，写回仍走 /api/resume-rules。
    # ------------------------------------------------------------------

    @app.post('/api/ai/resume-analyze')
    def analyze_ai_resume(body: AIResumeAnalyzeRequest) -> dict:
        """分析日志产出续跑声明草案。不写任何文件，写入需人工确认后走 /api/resume-rules。"""
        if not AIConfig().enabled:
            raise HTTPException(status_code=400, detail='AI 分析未启用，请先在设置里打开开关')
        try:
            return ai_analyzer.analyze_resume(body.profile_id, body.log_path)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ai_analyzer.AIAnalysisError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post('/api/ai/resume-dryrun')
    def dryrun_ai_resume(body: AIResumeDryRunRequest) -> dict:
        """用真实日志验证续跑声明能否生效（证据词命中、适配器可用）。不写任何文件。"""
        try:
            return ai_analyzer.dry_run_resume(body.profile_id, body.log_path, body.resume)
        except log_rules.RuleFileError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ai_analyzer.AIAnalysisError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post('/api/dialog/pick')
    def pick_dialog(body: DialogRequest) -> dict:
        kind = 'dir' if body.kind == 'dir' else 'file'
        return {'path': pick_local_path(kind, body.initial)}

    @app.get('/')
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / 'index.html')

    app.mount('/static', _FreshStaticFiles(directory=WEB_DIR), name='static')
    return app


class _FreshStaticFiles(StaticFiles):
    """静态资源只走协商缓存。

    桌面壳每次升级都会替换 app.js / styles.css，浏览器按启发式缓存会继续用旧文件，
    表现为「改了界面但看不到」。强制 no-cache 后每次用 ETag 校验，本地开销可以忽略。
    """

    def file_response(self, *args: Any, **kwargs: Any):
        response = super().file_response(*args, **kwargs)
        response.headers['Cache-Control'] = 'no-cache'
        return response


def _save_schedule(config: RunConfig, schedule: dict[str, list[str]]) -> None:
    """校验并保存周计划。"""
    normalized: dict[str, list[str]] = {}
    for key, chains in schedule.items():
        key_text = str(key).strip().lower()
        if key_text not in (*WEEKDAY_KEYS, SCHEDULE_DEFAULT_KEY):
            raise ValueError(
                f'schedule 不支持键 {key!r}，可用：'
                f'{", ".join((*WEEKDAY_KEYS, SCHEDULE_DEFAULT_KEY))}'
            )
        normalized[key_text] = [str(name).strip() for name in chains if str(name).strip()]

    missing = sorted({
        name for chains in normalized.values() for name in chains
        if not _chain_exists(name)
    })
    if missing:
        available = chain_schedule.list_available_chains()
        hint = f'可用脚本链：{", ".join(available)}' if available else '当前没有任何脚本链'
        raise ValueError(f'周计划引用了不存在的脚本链：{", ".join(missing)}。{hint}')

    config.update('schedule', normalized)


app = create_app()
