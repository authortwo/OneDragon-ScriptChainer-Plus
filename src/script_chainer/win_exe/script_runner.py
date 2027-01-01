import argparse
import atexit
import datetime
import glob
import json
import os
import re
import shlex
import signal
import sys
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import TextIO

from colorama import Fore, Style, init

from one_dragon.utils import cmd_utils, os_utils
from one_dragon.base.config.config_item import get_config_item_from_enum
from script_chainer.config.run_config import RunConfig
from script_chainer.config.script_config import (
    CheckDoneMethods,
    ComputerOperation,
    ScriptChainConfig,
    ScriptConfig,
    ScriptType,
)
from script_chainer.context.script_chainer_context import ScriptChainerContext
from script_chainer.services import resume, run_verdict
from script_chainer.services.chain_schedule import list_available_chains
from script_chainer.services.single_instance import SingleInstanceLock
from script_chainer.services.keep_awake import KeepAwake
from script_chainer.services.log_notifier import LogNotifier
from script_chainer.services.run_reporter import RunReporter
from script_chainer.services.script_rules import (
    LogRuleMonitor,
    parse_fail_fast,
    parse_loop,
    parse_stall,
)
from script_chainer.services.process_manager import (
    LauncherExitError,
    ProcessInfo,
    ProcessManager,
    build_process_infos,
    find_process_by_infos,
    is_process_existed,
    kill_processes_under_dir,
)
from script_chainer.utils.console_close_utils import force_exit_on_console_close
from script_chainer.utils.privacy_screen import DEFAULT_CLOSE_KEY, PrivacyScreen
from script_chainer.utils.process_name_utils import (
    normalize_process_names,
    process_name_equals,
)
from script_chainer.utils.runtime_group_utils import (
    build_runtime_selection,
    resolve_runtime_groups,
)
from script_chainer.utils.wait_utils import wait_with_cancel
from script_chainer.services.win_desktop import current_user_sid, detect_lock
from script_chainer.win_exe.runner_logging import (
    configure_runner_runtime_logging,
    log,
)

EXIT_OK = 0
EXIT_SCRIPT_FAILED = 1
EXIT_CONFIG_ERROR = 2
EXIT_DEADLINE = 3
EXIT_LOCKED = 4
EXIT_ALREADY_RUNNING = 5
"""已有运行实例且按策略未等待，本次未启动。"""

_ERROR_LINE_PATTERN = re.compile(
    r'\[(?:ERROR|ERR|FTL|FATAL|CRITICAL)\]|Traceback \(most recent call last\)|'
    r'执行失败|加载失败|DLL load failed',
    re.IGNORECASE,
)
"""识别脚本输出中疑似错误行的粗粒度正则，用于填充报告的错误摘要。"""

_REBIND_FAST_EXIT_SECONDS = 30.0
"""启动后多少秒内退出算「秒退」。游戏脚本跑完一个任务不可能这么快。"""

_REBIND_MIN_OUTPUT_LINES = 3
"""少于多少行实质输出算「没真正跑起来」。

启动器把任务转交给别的进程后自己退出时，我们收不到目标进程的 stdout，
日志里通常只有一两行标题，这正是跟丢的典型特征。
"""

_REBIND_MAX_ROUNDS = 5
"""同一次运行里最多回绑几次，避免启动器反复重生导致无限接管。"""

_REBIND_GRACE_SECONDS = 15.0
"""发现进程消失后，给「实际进程稍后起来」留的宽限时间。

启动器常常是「先退出、子进程随后才就绪」，立刻判跟丢会误伤正常场景。
"""

# 当前活跃的 ProcessManager，用于信号处理时清理
_active_pm: ProcessManager | None = None


class _NoLogTimeoutError(Exception):
    """脚本长时间无日志输出时抛出，触发外层重试。"""


class _RuleViolationError(Exception):
    """命中任务级错误或打转规则且已过宽限期时抛出，触发重跑。"""

    def __init__(self, reason: str, summary: str):
        self.reason = reason
        self.summary = summary
        super().__init__(summary)


class _DeadlineReachedError(Exception):
    """到达全局截止时间时抛出，用于终止当前脚本并停止后续脚本。"""


@dataclass
class _RunMonitorState:
    """单次脚本运行监控过程中的瞬态状态。"""

    script_ever_existed: bool = False
    game_ever_existed: bool = False
    last_log_time: float | None = None
    first_error: str = ''
    done_matched: str = ''
    """命中的完成标志原文（脚本输出里匹配 done_patterns 的那一行）。"""
    warnings: list[str] = field(default_factory=list)
    """按 ``fail_fast.action=report`` 只登记、未终止的命中。"""
    started_at: float = field(default_factory=time.time)
    """本次脚本启动时刻，用于识别「启动后秒退」的进程跟丢。"""
    rebind_infos: list[ProcessInfo] = field(default_factory=list)
    """进程跟丢时的回绑候选条件。"""
    rebind_count: int = 0
    """已回绑次数。"""
    rebound: bool = False
    """是否接管过非本进程启动的目标进程；接管后拿不到 stdout，静默超时失效。"""
    lost_at: float | None = None
    """首次发现「脚本进程消失且接不上实际进程」的时刻，用于卡住宽限期。"""
    output_lines: int = 0
    """脚本输出的非空行数，用于区分「真跑过」和「启动器刚起来就退出」。"""
    probe_signatures: dict = field(default_factory=dict)
    """活跃度探针上一次的 (mtime, size) 签名，键为解析后的路径。"""
    probe_refresh_time: float | None = None
    """最近一次观察到任一探针文件更新的时刻。"""
    probe_granted: int = 0
    """已因探针活跃而宽限静默超时的次数（仅用于展示）。"""
    probe_progress_patterns: list = field(default_factory=list)
    """编译后的探针推进标志正则，首次使用时懒加载。"""
    probe_progress_seen_time: float | None = None
    """最近一次在探针日志里观察到推进标志的时刻。"""
    probe_silence_started: float | None = None
    """当前 stdout 静默区间（含多次宽限）的起点，用于绝对上限判定。"""
    probe_loop_node_pattern = None
    """编译后的原地循环节点名正则（带捕获组），懒加载。"""
    probe_loop_events: list = field(default_factory=list)
    """原地循环滑动窗口内的 (时间, 节点名) 事件。"""


class _TeeWriter:
    """包装 stdout，将每行输出同时写入 LogNotifier。"""

    def __init__(self, original: TextIO, notifier: LogNotifier) -> None:
        self._original = original
        self._notifier = notifier

    def write(self, s: str) -> int:
        result = self._original.write(s)
        stripped = s.strip()
        if stripped:
            self._notifier.add(stripped)
        return result

    def flush(self) -> None:
        self._original.flush()

    def __getattr__(self, name: str):
        return getattr(self._original, name)


def _get_target_process_infos(script_path: str, configured_process_name: list[str]) -> list[ProcessInfo]:
    """获取需要追踪的目标进程列表。

    若某个候选名称与启动文件同名，则它属于直接启动进程，
    不应再作为 launcher 的追踪目标。
    """
    launcher_name = PurePath(script_path).name
    return [
        info
        for info in build_process_infos(configured_process_name)
        if info.name is not None and not process_name_equals(info.name, launcher_name)
    ]


def _format_process_hint(field_label: str, process_names: str | list[str] | None) -> str:
    display = ' / '.join(normalize_process_names(process_names)) or '(空)'
    return f'如长时间未检测到进程，请检查“{field_label}”填写是否正确：{display}'


def _build_rebind_infos(script_config: ScriptConfig) -> list[ProcessInfo]:
    """构造「进程跟丢后回绑」的候选条件。

    优先用配置里的「启动后实际运行的程序」；没配时退化为启动文件本身
    的可执行名——部分启动器会以同名的新进程接手任务（单实例转发）。
    回绑时还会按脚本所在目录过滤，避免绑到同机的其它同名进程。
    """
    infos = _get_target_process_infos(script_config.script_path, script_config.script_process_name)
    if infos:
        return infos
    name = PurePath(script_config.script_path).name
    return [ProcessInfo(name=name)] if name else []


def _try_rebind(
    script_config: ScriptConfig,
    pm: ProcessManager,
    state: _RunMonitorState,
) -> bool:
    """尝试把监控对象切换到实际仍在运行的进程。

    Returns:
        是否成功接管。接管后应重新判断运行状态，不能直接按「脚本被关闭」收尾。
    """
    if state.rebind_count >= _REBIND_MAX_ROUNDS or not state.rebind_infos:
        return False

    proc = pm.rebind(
        state.rebind_infos,
        root_dir=str(PurePath(script_config.script_path).parent) or None,
    )
    if proc is None:
        return False

    state.rebind_count += 1
    state.rebound = True
    state.script_ever_existed = True
    print_message(
        f'脚本进程已退出，接管实际运行的进程 {pm.main_name or "?"} (pid={pm.main_pid}) '
        f'{script_config.script_display_name}',
        level='PASS',
    )
    return True


STOP_REQUEST_FILE = 'runner_stop.json'
"""界面「停止」写入的停止请求文件（位于 config/state），由 runner 在等待间隙轮询。

低权限界面无法直接结束提权运行的 runner，改为写请求文件由 runner 自行退出。
"""

_STOP_CHECK_INTERVAL_SECONDS = 0.5


def _read_stop_request() -> dict | None:
    try:
        data = json.loads(_state_file(STOP_REQUEST_FILE).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _discard_stale_stop_request() -> None:
    """启动时清掉指向其他（已退出）runner 的旧停止请求。"""
    data = _read_stop_request()
    if data is None or data.get('pid') == os.getpid():
        return
    with suppress(OSError):
        _state_file(STOP_REQUEST_FILE).unlink()


def _consume_stop_request() -> bool:
    """检查是否有发给本进程的停止请求；命中后删除请求文件并返回 True。"""
    data = _read_stop_request()
    if data is None:
        return False
    try:
        target = int(data.get('pid') or 0)
    except (TypeError, ValueError):
        target = 0
    if target != os.getpid():
        return False
    with suppress(OSError):
        _state_file(STOP_REQUEST_FILE).unlink()
    return True


class _RunnerExitController:
    """管理 runner 的退出状态、普通信号处理与界面停止请求。"""

    def __init__(self) -> None:
        self._shutdown_event = threading.Event()
        self._stop_cleanup: Callable[[], None] | None = None
        self._next_stop_check = 0.0

    def wait(self, seconds: float) -> bool:
        if (
            self._stop_cleanup is not None
            and not self._shutdown_event.is_set()
            and self._poll_stop_request()
        ):
            cleanup = self._stop_cleanup
            if cleanup is not None:
                print_message('收到停止请求，结束当前脚本链')
                self.exit(cleanup)
            self._shutdown_event.set()
        return wait_with_cancel(self._shutdown_event, seconds)

    def reset(self) -> None:
        self._shutdown_event.clear()
        self._next_stop_check = 0.0

    def is_shutdown_requested(self) -> bool:
        return self._shutdown_event.is_set()

    def exit(self, cleanup: Callable[[], None], force: bool = False) -> None:
        self._shutdown_event.set()
        cleanup()
        if force:
            os._exit(1)
        sys.exit(1)

    def install_handlers(self, cleanup: Callable[[], None]) -> None:
        self._stop_cleanup = cleanup

        def _on_exit_signal(signum, frame):
            self.exit(cleanup)

        signal.signal(signal.SIGINT, _on_exit_signal)
        signal.signal(signal.SIGTERM, _on_exit_signal)
        if sys.platform == 'win32':
            signal.signal(signal.SIGBREAK, _on_exit_signal)

    def _poll_stop_request(self) -> bool:
        """低频检查停止请求文件，避免每次打印日志都读盘。"""
        now = time.monotonic()
        if now < self._next_stop_check:
            return False
        self._next_stop_check = now + _STOP_CHECK_INTERVAL_SECONDS
        return _consume_stop_request()


_exit_controller = _RunnerExitController()


def parse_args():
    parser = argparse.ArgumentParser()
    parser.add_argument('--chain', type=str, default=None, help='脚本链名称，默认 01')
    parser.add_argument('-s', '--shutdown', type=int, nargs='?', const=60, help='运行后关机延迟秒数，默认60秒')
    parser.add_argument('--debug-index', type=int, default=None, help='仅调试指定下标脚本，并按挂靠关系一并编排（禁用项仍会跳过）')
    parser.add_argument('--deadline-at', type=float, default=None, help='全局截止时间戳（秒），由常驻调度传入')
    parser.add_argument('--report-json', type=str, default=None, help='运行报告 JSON 输出路径')
    parser.add_argument('--report-text', type=str, default=None, help='运行报告文本输出路径')
    parser.add_argument('--replay', type=str, default=None, help='离线回放历史日志，用同一套规则重新判定')
    parser.add_argument('--wait', action='store_true', help='已有运行实例在运行时，等待其退出后接管')
    parser.add_argument('--fail-fast', action='store_true', help='已有运行实例在运行时立即退出并打印持有者 PID')

    return parser.parse_args()


def run_replay(log_path: str, chain: str = '', script_index: int | None = None) -> int:
    """离线回放历史日志（F-16），输出判定、错误首条与打转统计。

    Returns:
        0 表示未命中任何规则；1 表示判定为失败；2 表示日志或配置读取失败。
    """
    from script_chainer.services.log_replay import replay_log

    configure_runner_runtime_logging()
    try:
        result = replay_log(log_path, chain=chain, script_index=script_index)
    except FileNotFoundError as e:
        print_message(str(e), level='ERROR')
        return EXIT_CONFIG_ERROR

    for line in result.describe().splitlines():
        print(line)
    return EXIT_OK if result.ok else EXIT_SCRIPT_FAILED


def print_message(message: str, level="INFO"):
    # 打印消息，带有时间戳和日志级别
    _exit_controller.wait(0.1)
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S,%f")[:-3]
    colors = {"INFO": Fore.CYAN, "ERROR": Fore.YELLOW + Style.BRIGHT, "PASS": Fore.GREEN,
              "WARN": Fore.MAGENTA}
    color = colors.get(level, Fore.WHITE)
    print(f"{timestamp} | {color}{level}{Style.RESET_ALL} | {message}")
    log.info(message)


def _push_chain_notification(
    ctx: ScriptChainerContext | None,
    chain_name: str,
    action: str,
    script_config: ScriptConfig,
) -> None:
    """按脚本配置推送脚本链通知。"""
    if ctx is None:
        return
    ctx.push_service.push_async(
        title=ctx.notify_config.title,
        content=f'脚本链 {chain_name} {action}: {script_config.script_display_name}',
    )


def _push_chain_report(ctx: ScriptChainerContext | None, report: dict) -> None:
    """把链级汇总报告推送出去，外部不必再解析日志。"""
    if ctx is None or not report:
        return
    from script_chainer.services.run_reporter import build_chain_text

    try:
        ctx.push_service.push_async(
            title=f'{ctx.notify_config.title} - 脚本链 {report.get("chain", "")}',
            content=build_chain_text(report).strip(),
        )
    except Exception:
        log.error('推送运行报告失败', exc_info=True)


def _push_script_failed(
    ctx: ScriptChainerContext | None,
    chain_name: str,
    script_config: ScriptConfig,
    outcome: run_verdict.ScriptOutcome,
    will_retry: bool,
) -> None:
    """脚本判失败时立即推送一条（F-17），不必等整轮结束。

    Args:
        will_retry: 是否还会进入重跑，用于提示「等待重跑」而不是「已失败」。
    """
    if ctx is None:
        return

    lines = [
        f'脚本链 {chain_name} 的脚本 {script_config.script_display_name} '
        f'{run_verdict.label(outcome.verdict)}',
    ]
    if outcome.end_reason:
        lines.append(f'结束原因: {outcome.end_reason}')
    if outcome.error_summary:
        lines.append(f'错误摘要: {outcome.error_summary}')
    lines.append('将按配置重跑' if will_retry else '不再重跑')

    try:
        ctx.push_service.push_async(
            title=f'{ctx.notify_config.title} - 脚本失败',
            content='\n'.join(lines),
        )
    except Exception:
        log.error('推送脚本失败通知失败', exc_info=True)


_ANSI_ESCAPE_PATTERN = re.compile(
    r'\x1b\[[0-9;?]*[ -/]*[@-~]'
    r'|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)'
    r'|\x1b[@-Z\\-_]'
)


def _strip_ansi(text: str) -> str:
    """去掉 ANSI 转义序列。

    脚本（尤其按库自动配色的）会往 stdout 写 ESC 序列，
    原样落盘会让日志文件出现不可见字符、也会干扰日志规则的正则匹配。
    控制台仍然打印原文以保留颜色。
    """
    if '\x1b' not in text:
        return text
    return _ANSI_ESCAPE_PATTERN.sub('', text)


def _compile_done_patterns(patterns: list[str] | None) -> list[re.Pattern[str]]:
    """编译完成标志正则，非法表达式跳过并记一条警告。"""
    compiled: list[re.Pattern[str]] = []
    for raw in patterns or []:
        try:
            compiled.append(re.compile(raw))
        except re.error as e:
            log.warning('完成标志正则无效，已忽略: %s (%s)', raw, e)
    return compiled


def _make_stdout_callback(
    display_name: str,
    log_notifier: LogNotifier | None = None,
    state: _RunMonitorState | None = None,
    rules: LogRuleMonitor | None = None,
    done_patterns: list[str] | None = None,
) -> Callable[[str], None]:
    """创建 stdout 回调，为每行输出添加前缀。

    Args:
        display_name: 显示名称。
        log_notifier: 可选的日志通知器，用于定时推送日志。
        state: 可选的运行监控状态，用于记录最后一次收到日志的时间戳与首条错误。
        rules: 可选的日志规则监控器，用于任务级错误与打转判定。
        done_patterns: 可选的完成标志正则，命中即记录完成标记供监控循环判定。
    """
    prefix = f'{Style.DIM}[{display_name}]{Style.RESET_ALL}'
    done_regexes = _compile_done_patterns(done_patterns)

    def _on_stdout(line: str) -> None:
        text = _strip_ansi(line)
        print(f'{prefix} {line}', flush=True)
        log.info('[脚本] %s', text)
        if log_notifier is not None:
            log_notifier.add(text)
        if state is not None:
            # 空行不算「有输出」，否则脚本狂打空行就能把静默超时拖死
            if text.strip():
                state.last_log_time = time.time()
                state.output_lines += 1
                # 真实 stdout 恢复：结束当前静默区间，供绝对上限重新计时
                state.probe_silence_started = None
            if not state.first_error and _looks_like_error_line(text):
                state.first_error = text.strip()[:300]
            if not state.done_matched:
                for regex in done_regexes:
                    if regex.search(text):
                        state.done_matched = text.strip()[:200]
                        break
        if rules is not None:
            rules.feed(text)

    return _on_stdout


def _resolve_probe_paths(script_config: ScriptConfig) -> list[str]:
    """解析活跃度探针路径：相对路径按脚本所在目录，支持通配符。

    - 绝对路径原样使用
    - 相对路径相对脚本文件所在目录解析（如 ``debug/maafw.log``）
    - 返回的是 glob 模式字符串，具体匹配交给 :func:`glob.glob`
    """
    script_path = script_config.script_path or ''
    base_dir = str(Path(script_path).parent) if script_path else ''
    patterns: list[str] = []
    for raw in script_config.activity_probe_paths:
        path = Path(raw)
        if path.is_absolute():
            patterns.append(raw)
        elif base_dir:
            patterns.append(str(Path(base_dir) / raw))
        else:
            patterns.append(raw)
    return patterns


def _get_progress_patterns(script_config: ScriptConfig, state: _RunMonitorState) -> list:
    """懒加载并缓存探针推进标志的正则列表（非法表达式忽略）。"""
    if not script_config.activity_probe_progress_patterns:
        return []
    if not state.probe_progress_patterns:
        compiled: list = []
        for raw in script_config.activity_probe_progress_patterns:
            try:
                compiled.append(re.compile(raw))
            except re.error as e:
                log.warning('探针推进标志正则无效，已忽略: %s (%s)', raw, e)
        state.probe_progress_patterns = compiled
    return state.probe_progress_patterns


def _get_loop_node_pattern(script_config: ScriptConfig, state: _RunMonitorState):
    """懒加载并编译原地循环的节点名正则（要求至少一个捕获组）。"""
    raw = script_config.activity_probe_loop_node_pattern
    if not raw:
        return None
    if state.probe_loop_node_pattern is not None:
        return state.probe_loop_node_pattern
    try:
        compiled = re.compile(raw)
    except re.error as e:
        log.warning('原地循环节点名正则无效，已忽略: %s (%s)', raw, e)
        compiled = False
    state.probe_loop_node_pattern = compiled
    return compiled if compiled else None


def _scan_probe_progress(
    script_config: ScriptConfig,
    state: _RunMonitorState,
    path: str,
    previous_size: int,
    current_size: int,
    now: float,
) -> None:
    """读取探针文件新增字节，若出现推进标志则记录时间。

    只读取 [previous_size, current_size) 区间，避免反复扫描整个大日志；
    文件被截断/轮转导致 current_size < previous_size 时从头读。读取失败时
    静默跳过，不影响活跃度判据的其它分支。

    若配置了节点名正则，同时把命中推进标志的 (时间, 节点名) 写入滑动窗口，
    供原地循环检测使用。节点名从匹配行的捕获组中提取。
    """
    patterns = _get_progress_patterns(script_config, state)
    if not patterns or current_size <= 0:
        return
    start = min(previous_size, current_size) if current_size >= previous_size else 0
    if start >= current_size:
        return
    try:
        with open(path, 'rb') as handle:
            handle.seek(start)
            chunk = handle.read(current_size - start)
    except OSError:
        return
    text = chunk.decode('utf-8', errors='ignore')

    node_pattern = _get_loop_node_pattern(script_config, state)
    matched_line = False
    for line in text.splitlines():
        if not any(regex.search(line) for regex in patterns):
            continue
        matched_line = True
        if node_pattern is None:
            continue
        m = node_pattern.search(line)
        if m is None:
            continue
        node = (m.group(1) if m.groups() else m.group(0)).strip()
        if not node:
            continue
        state.probe_loop_events.append((now, node))

    if matched_line:
        state.probe_progress_seen_time = now


def refresh_probe_signatures(script_config: ScriptConfig, state: _RunMonitorState, now: float) -> None:
    """采样一次探针文件：记录 (mtime, size) 变化，并按需扫描推进标志。

    供监控循环每秒调用。未配置推进标志时只读元数据，开销可忽略；配置后
    仅读取探针文件自上次采样以来的新增字节。
    """
    patterns = _resolve_probe_paths(script_config)
    if not patterns:
        return

    signatures = state.probe_signatures
    for pattern in patterns:
        try:
            matched = glob.glob(pattern)
        except (OSError, ValueError):
            continue
        for path in matched:
            try:
                st = os.stat(path)
            except OSError:
                continue
            signature = (st.st_mtime, st.st_size)
            previous = signatures.get(path)
            signatures[path] = signature
            if previous is not None and previous != signature:
                state.probe_refresh_time = now
            if script_config.activity_probe_progress_patterns:
                _scan_probe_progress(
                    script_config, state, path,
                    previous[1] if previous else 0,
                    st.st_size, now,
                )


def probe_indicates_alive(
    script_config: ScriptConfig,
    state: _RunMonitorState,
    now: float,
) -> bool:
    """判断辅助探针能否证明脚本「仍在活跃干活」（而非仅仅在刷日志）。

    基础条件：配置了探针、且最近一次文件更新发生在 stdout 静默开始之后、
    且更新足够新鲜。若配置了推进标志，还要求近期在探针日志里真正看到过
    推进标志 —— 这样「识别失败循环刷日志」不会被误当成正常干活。

    未配置或从未观察到更新时返回 False，保持原有静默超时行为不变。
    """
    if not script_config.activity_probe_paths:
        return False
    refreshed = state.probe_refresh_time
    last_log = state.last_log_time
    if refreshed is None or last_log is None:
        return False
    # 探针更新必须发生在 stdout 静默之后，才算「stdout 断了但脚本还在干活」
    if not (refreshed > last_log and now - refreshed <= script_config.no_log_timeout_seconds):
        return False
    # 配置推进标志后，必须近期真正看到过推进才算活跃
    if script_config.activity_probe_progress_patterns:
        seen = state.probe_progress_seen_time
        if seen is None or now - seen > script_config.no_log_timeout_seconds:
            return False
    return True


def probe_loop_detected(
    script_config: ScriptConfig,
    state: _RunMonitorState,
    now: float,
) -> str:
    """检测辅助日志是否陷入「假活跃」的原地循环。

    正常运行时，探针推进标志会覆盖多个不同节点（长时间任务每分钟几十种）；
    若某段窗口内命中数足够多、却几乎只在一个节点上反复成功，说明脚本卡在
    原地循环刷日志（如反复点击同一个按钮），并没有真正推进任务。

    Returns:
        循环节点的名称（判为假活跃）；未检测到时返回空字符串。
    """
    pattern = script_config.activity_probe_loop_node_pattern
    if not pattern:
        return ''
    if not script_config.activity_probe_progress_patterns:
        return ''

    window = script_config.activity_probe_loop_window_seconds
    events = state.probe_loop_events
    # 只保留窗口内的事件
    cutoff = now - window
    while events and events[0][0] < cutoff:
        events.pop(0)
    if len(events) < script_config.activity_probe_loop_min_hits:
        return ''

    nodes = {node for _, node in events}
    if len(nodes) > script_config.activity_probe_loop_max_distinct_nodes:
        return ''
    # 命中数足够多且节点高度集中，判为原地循环；返回出现次数最多的节点名
    counts: dict[str, int] = {}
    for _, node in events:
        counts[node] = counts.get(node, 0) + 1
    return max(counts, key=counts.get)


def _looks_like_error_line(line: str) -> bool:
    """粗略判断一行脚本输出是否为错误行，用于报告中的错误摘要。

    精细化的规则匹配留给脚本级 error_patterns 配置。
    """
    text = line.strip()
    if not text:
        return False
    return bool(_ERROR_LINE_PATTERN.search(text))


def _launch_script(
    script_config: ScriptConfig,
    target_process_infos: list[ProcessInfo] | None = None,
    log_notifier: LogNotifier | None = None,
    state: _RunMonitorState | None = None,
    rules: LogRuleMonitor | None = None,
    arguments_override: str | None = None,
) -> ProcessManager:
    """启动脚本子进程并返回 ProcessManager。

    使用 ProcessManager 封装子进程的启动，支持:
        - CREATION_FLAGS 隐藏控制台窗口。
        - 目标进程追踪（当 script_process_name 与启动器不同时）。
        - stdout 捕获并转发到控制台/日志。

    Args:
        script_config: 脚本配置。
        log_notifier: 可选的日志通知器，用于定时推送日志。
        state: 可选的运行监控状态，用于记录最后一次收到日志的时间戳。
        rules: 可选的日志规则监控器，用于任务级错误与打转判定。
        arguments_override: 覆盖脚本配置里的启动参数（续跑时指向临时配置副本）。

    Returns:
        已初始化的 ProcessManager。
    """
    script_path = script_config.script_path

    # 解析启动参数
    args_list = None
    arguments = (
        arguments_override if arguments_override is not None
        else script_config.script_arguments
    )
    if arguments and arguments.strip():
        args_list = shlex.split(arguments, posix=False)

    pm = ProcessManager()
    try:
        display_name = script_config.game_display_name or script_config.script_display_name or PurePath(script_path).name
        success = pm.open_process(
            program=script_path,
            args=args_list,
            target_process=target_process_infos,
            search_timeout=30,
            stdout_callback=_make_stdout_callback(
                display_name, log_notifier, state, rules, script_config.done_patterns,
            ),
            snapshot_targets=state.rebind_infos if state is not None else None,
        )
    except LauncherExitError as e:
        log.error('启动器异常退出: %s', e, exc_info=True)
        print_message(f'启动器异常退出 {script_path} (rc={e.returncode})', level='ERROR')
        return pm
    except Exception:
        log.error('启动子进程失败: %s', script_path, exc_info=True)
        print_message(f'脚本进程启动失败 {script_path}', level='ERROR')
        return pm

    if success:
        print_message(f'脚本进程启动成功 {script_path}', level='PASS')
    else:
        print_message(f'脚本进程启动失败 {script_path}', level='ERROR')

    return pm


def _wait_for_subprocess_ready(
    pm: ProcessManager,
    script_path: str,
    state: _RunMonitorState,
    timeout: float = 20,
    expect_target: bool = False,
    missing_process_hint: str | None = None,
) -> bool:
    """等待子进程就绪，确保进程已经成功启动并运行了一段时间。

    Args:
        pm: ProcessManager 实例。
        script_path: 脚本路径（用于日志）。
        timeout: 等待超时时间（秒）。
        expect_target: 是否期望追踪到目标进程（launcher 场景）。
        missing_process_hint: 未找到目标进程时的提示语。

    Returns:
        子进程是否就绪。
    """
    start_time = time.time()

    while True:
        now = time.time()

        if pm.process is None and pm.target_process is None:
            # 进程完全不存在
            if now - start_time > timeout:
                break
            if _exit_controller.wait(1):
                break
            continue

        if pm.is_running():
            state.script_ever_existed = True
            print_message(f'创建脚本子进程 {script_path}')
            return True
        else:
            # 进程已退出
            if pm.process is not None:
                rc = pm.process.poll()
                if rc == 0:
                    if expect_target and pm.target_process is None:
                        # launcher 退出但目标进程未就绪，继续等待
                        print_message(f'启动器已退出 (rc=0)，等待目标进程 {script_path}')
                    else:
                        state.script_ever_existed = True
                        print_message(f'启动器已退出 (rc=0) {script_path}')
                        return True
                else:
                    print_message(f'子进程异常退出 (rc={rc}) {script_path}', level='ERROR')

        if now - start_time > timeout:
            break

        if _exit_controller.wait(1):
            break

    if expect_target and missing_process_hint:
        print_message(missing_process_hint, level='ERROR')

    return False


def _monitor_script_done(
    script_config: ScriptConfig,
    state: _RunMonitorState,
    pm: ProcessManager,
    deadline_at: float | None = None,
    rules: LogRuleMonitor | None = None,
    session: resume.ResumeSession | None = None,
) -> run_verdict.ScriptOutcome:
    """监控脚本运行状态，等待完成条件满足。

    Args:
        script_config: 脚本配置。
        state: 运行监控状态（跨 _wait_for_subprocess_ready 持久化的进程存在标志）。
        pm: 当前脚本对应的进程管理器。
        deadline_at: 全局截止时间戳（秒），到达后返回截止结果并停止后续脚本。
        rules: 可选的日志规则监控器，命中并过宽限期后抛出 _RuleViolationError。
        session: 可选的续跑会话，每轮自检补丁是否真的生效。

    Returns:
        运行结果（分类 + 结束原因）。
    """
    start_time = time.time()
    last_status: str = ''
    game_hint_printed = False
    script_hint_printed = False

    no_log_timeout = script_config.no_log_timeout_seconds

    while True:
        is_done: bool = False
        status: str = ''

        # 每秒采样一次辅助日志探针（未配置时为空操作）
        refresh_probe_signatures(script_config, state, time.time())

        # 续跑自检：副本没被工具认出来、或启用的任务数对不上，立刻终止，
        # 否则工具会回落执行真实配置，把已经跑过的任务再做一遍
        if session is not None:
            guard = session.check()
            if guard is not None:
                print_message(
                    f'续跑自检失败，终止运行 {script_config.script_display_name}：'
                    f'{guard.error_summary}',
                    level='ERROR',
                )
                return guard

        # 检查游戏进程状态
        game_current_existed = is_process_existed(script_config.game_process_name)
        game_closed = state.game_ever_existed and not game_current_existed
        state.game_ever_existed = state.game_ever_existed or game_current_existed

        if script_config.game_display_name:
            if not state.game_ever_existed:
                status = f'等待打开 {script_config.game_display_name}'
            elif game_current_existed:
                status = f'正在运行 {script_config.game_display_name}'
            else:
                status = f'运行结束 {script_config.game_display_name}'
        else:
            status = f'等待 {script_config.check_done_display_name}'

        # 仅在状态变化时打印
        if status != last_status:
            print_message(status, level='PASS' if state.game_ever_existed else 'INFO')
            if not state.game_ever_existed and not game_hint_printed and script_config.game_process_name:
                print_message(
                    _format_process_hint('游戏进程名称', script_config.game_process_name),
                    level='INFO',
                )
                game_hint_printed = True
            last_status = status

        # 检查脚本进程状态
        script_current_existed = pm.is_running()
        script_closed = state.script_ever_existed and not script_current_existed
        state.script_ever_existed = state.script_ever_existed or script_current_existed
        if (
            script_config.launcher_mode
            and
            not state.script_ever_existed
            and not script_hint_printed
            and script_config.script_process_name
            and script_config.check_done in (
                CheckDoneMethods.GAME_OR_SCRIPT_CLOSED.value.value,
                CheckDoneMethods.SCRIPT_CLOSED.value.value,
            )
        ):
            print_message(
                _format_process_hint('启动后实际运行的程序', script_config.script_process_name),
                level='INFO',
            )
            script_hint_printed = True

        # 进程跟丢回绑：启动器把任务转交给别的进程（如 venv 里的 python）
        # 后自己退出时，直接跟踪的 Popen 消失并不代表任务结束。先尝试接管
        # 实际进程继续监控，接不上再按「启动后秒退」判失败，绝不记成功。
        now = time.time()
        process_lost = False
        if script_closed and not state.done_matched and not state.rebound:
            # 已经接管过实际进程的，它的退出就是正常结束，不再判跟丢
            elapsed = now - state.started_at
            suspicious = (
                elapsed <= _REBIND_FAST_EXIT_SECONDS
                or state.output_lines < _REBIND_MIN_OUTPUT_LINES
            )
            if suspicious:
                if _try_rebind(script_config, pm, state):
                    script_closed = False
                    state.last_log_time = now
                    state.lost_at = None
                else:
                    process_lost = True
                    if state.lost_at is None:
                        state.lost_at = now

        # 判断完成条件
        # process_lost 期间脚本进程的消失还不算数：可能只是启动器退出了，
        # 实际任务进程还在起来，等接上或过了宽限期再定论。
        if script_config.check_done == CheckDoneMethods.GAME_OR_SCRIPT_CLOSED.value.value:
            if game_closed or (script_closed and not process_lost):
                is_done = True
                print_message(f'游戏或脚本被关闭 {script_config.game_display_name}', level='PASS')
        elif script_config.check_done == CheckDoneMethods.GAME_CLOSED.value.value:
            if game_closed:
                is_done = True
                print_message(f'游戏被关闭 {script_config.game_display_name}', level='PASS')
        elif script_config.check_done == CheckDoneMethods.SCRIPT_CLOSED.value.value:
            if script_closed and not process_lost:
                is_done = True
                print_message(f'脚本被关闭 {script_config.script_display_name}', level='PASS')
        else:
            print_message(f'未知的检查结束方式 {script_config.check_done}', level='ERROR')
            return run_verdict.ScriptOutcome(
                run_verdict.CONFIG_ERROR,
                end_reason=run_verdict.END_REASON_CONFIG_ERROR,
                error_summary=f'未知的检查结束方式 {script_config.check_done}',
            )

        # 总运行超时检查
        if now - start_time > script_config.run_timeout_seconds:
            print_message(f'脚本运行超时 {script_config.script_display_name}', level='ERROR')
            return run_verdict.ScriptOutcome(
                run_verdict.FAIL,
                end_reason=run_verdict.END_REASON_TIMEOUT,
                error_summary=state.first_error or '脚本运行超时',
            )

        # 跟丢且接不上实际进程：启动后短时间内退出说明任务根本没跑起来，
        # 不能按 check_done 记成功（原来的「3 秒退出判 OK」就是这么来的）
        if process_lost and not state.done_matched and not game_closed:
            elapsed = now - state.started_at
            lost_for = now - (state.lost_at if state.lost_at is not None else now)
            if lost_for >= _REBIND_GRACE_SECONDS:
                summary = (
                    f'脚本进程运行 {elapsed:.0f} 秒后退出（仅 {state.output_lines} 行输出），'
                    f'且 {lost_for:.0f} 秒内未找到可接管的实际运行进程（进程跟丢）；'
                    f'请检查启动参数或「启动后实际运行的程序」配置'
                )
                print_message(
                    f'进程跟丢 {script_config.script_display_name}：{summary}', level='ERROR',
                )
                return run_verdict.ScriptOutcome(
                    run_verdict.FAIL,
                    end_reason=run_verdict.END_REASON_PROCESS_LOST,
                    error_summary=summary,
                )
            # 宽限期内：实际进程可能还在启动中，别急着按「脚本被关闭」收尾
            is_done = False

        if is_done or state.done_matched:
            end_reason = run_verdict.END_REASON_CHECK_DONE
            if state.done_matched:
                # 任务已跑完但进程不退（Maa 系工具常见），按完成标志收尾，别等静默超时
                print_message(
                    f'命中完成标志，判定任务完成 {script_config.script_display_name}：'
                    f'{state.done_matched}',
                    level='PASS',
                )
                end_reason = run_verdict.END_REASON_DONE_PATTERN
            if state.warnings:
                print_message(
                    f'本轮共登记 {len(state.warnings)} 条任务级错误，未终止：'
                    f'{state.warnings[0][:160]}',
                    level='WARN',
                )
            return run_verdict.ScriptOutcome(
                run_verdict.OK,
                end_reason=end_reason,
                warnings=list(state.warnings),
            )

        # 全局截止时间检查：到点后终止当前脚本，不再启动后续脚本
        if deadline_at is not None and now >= deadline_at:
            print_message(
                f'到达全局截止时间，终止当前脚本 {script_config.script_display_name}',
                level='ERROR',
            )
            raise _DeadlineReachedError()

        # 假活跃检测：探针日志虽在刷新，但窗口内几乎只在同一个节点反复成功，
        # 属于原地循环刷日志（并未真正推进），应尽早判失败而不是耗尽全局时间。
        loop_node = probe_loop_detected(script_config, state, now)
        if loop_node:
            window = script_config.activity_probe_loop_window_seconds
            summary = (
                f'探针日志原地循环：{window} 秒内仅在节点「{loop_node}」'
                f'反复推进 {len(state.probe_loop_events)} 次，判定脚本假活跃'
            )
            print_message(
                f'脚本命中规则 probe_loop，判定为失败 '
                f'{script_config.script_display_name}：{summary}',
                level='ERROR',
            )
            raise _RuleViolationError('probe_loop', summary)

        # 静默超时检查（无日志输出超时，触发重启）
        # 回绑后目标进程不是本进程启动的，stdout 管道没有接上，收不到任何
        # 输出 —— 此时静默判据会一直成立，只能退化为按进程存活 + 总超时兜底。
        if (
            no_log_timeout > 0
            and not state.rebound
            and state.last_log_time is not None
            and now - state.last_log_time > no_log_timeout
        ):
            # stdout 静默不等于脚本卡死：MaaFramework 系把日志写在自己的文件里，
            # stdout 可能长时间无输出。若辅助探针仍在更新（配置了推进标志时还要求
            # 近期真正看到推进），说明脚本在干活，重置计时继续运行；
            # 但设绝对静默上限，避免「识别失败循环刷日志」这类真卡死被无限放过。
            if probe_indicates_alive(script_config, state, now):
                if state.probe_silence_started is None:
                    state.probe_silence_started = state.last_log_time
                max_silence = script_config.activity_probe_max_silence_seconds
                if now - state.probe_silence_started > max_silence:
                    print_message(
                        f'脚本 stdout 静默已超绝对上限 {max_silence} 秒，判定为未响应 '
                        f'{script_config.script_display_name}',
                        level='ERROR',
                    )
                    raise _NoLogTimeoutError()
                state.probe_granted += 1
                state.last_log_time = now
                elapsed = now - state.probe_silence_started
                print_message(
                    f'脚本 stdout 静默但辅助日志持续推进，宽限继续运行 '
                    f'(累计 {int(elapsed)}/{max_silence} 秒) {script_config.script_display_name}',
                    level='WARN',
                )
            else:
                print_message(
                    f'脚本超过 {no_log_timeout} 秒无日志输出，判定为未响应 {script_config.script_display_name}',
                    level='ERROR',
                )
                raise _NoLogTimeoutError()

        # 任务级错误 / 打转检查（已过宽限期才终止）
        if rules is not None:
            violation = rules.check(now)
            if violation is not None:
                print_message(
                    f'脚本命中规则 {violation.reason}，判定为失败 {script_config.script_display_name}：'
                    f'{violation.summary}',
                    level='ERROR',
                )
                raise _RuleViolationError(violation.reason, violation.summary)
            # report 动作下的登记项：打一条 WARN 后继续跑，结束时汇总进报告
            for notice in rules.drain_notices():
                print_message(
                    f'{notice.text}，按配置继续运行 {script_config.script_display_name}',
                    level='WARN',
                )
                state.warnings.append(notice.summary)

        if _exit_controller.wait(1):
            # 已请求退出（控制台关闭 / Ctrl+C），由信号处理流程善后
            return run_verdict.ScriptOutcome(
                run_verdict.FAIL,
                end_reason=run_verdict.END_REASON_CANCELLED,
                error_summary='收到退出请求，脚本被中断',
            )


def _cleanup_processes(script_config: ScriptConfig, pm: ProcessManager, force_script: bool = False) -> None:
    """清理脚本和游戏进程。

    优先通过 ProcessManager.kill() 精确终止已追踪的进程及其子进程树（基于 PID）；
    若脚本启用了 kill_process_tree，再按「可执行文件位于脚本目录下」兜底清理，
    覆盖「启动器已退出但 venv python 仍死循环」的孤儿进程，同时不会误伤同机
    其它目录的 python。

    Args:
        script_config: 脚本配置。
        pm: ProcessManager 实例。
        force_script: 是否忽略用户配置，强制终止当前被管理的脚本进程。
    """
    if force_script or script_config.kill_script_after_done:
        # 进程可能已经退出，psutil 拿不到名字时回退到配置里的进程名，避免日志出现 None
        process_name = (
            pm.main_name
            or script_config.script_process_display_name
            or script_config.launch_program_name
            or '脚本进程'
        )
        print_message(f'尝试关闭脚本进程 {process_name} (pid={pm.main_pid})')
        try:
            pm.kill()
        except Exception:
            log.error('通过 ProcessManager 关闭脚本进程失败', exc_info=True)

        if script_config.kill_process_tree:
            _cleanup_orphan_processes(script_config)

    if script_config.kill_game_after_done:
        game_name = script_config.game_process_name
        if game_name:
            print_message(f'尝试关闭游戏进程 {game_name}')
            try:
                proc = find_process_by_infos(build_process_infos(game_name))
                if proc is not None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except Exception:
                        with suppress(Exception):
                            proc.kill()
            except Exception:
                log.error('关闭游戏进程失败', exc_info=True)


def _cleanup_orphan_processes(script_config: ScriptConfig) -> None:
    """按脚本目录兜底清理残留的 python 进程。"""
    script_path = script_config.script_path
    if not script_path:
        return
    script_dir = str(Path(script_path).parent)
    if not Path(script_dir).is_dir():
        return
    try:
        killed = kill_processes_under_dir(script_dir)
    except Exception:
        log.error('按目录清理残留进程失败', exc_info=True)
        return
    if killed:
        print_message(
            f'按目录兜底清理 {script_dir} 下的残留进程: {", ".join(str(pid) for pid in killed)}'
        )


def _run_script_once(
    script_config: ScriptConfig,
    log_notifier: LogNotifier | None = None,
    deadline_at: float | None = None,
    chain_name: str = '',
) -> run_verdict.ScriptOutcome:
    """运行单个脚本的一次完整生命周期。

    流程:
        1. 校验配置。
        2. 启动子进程（使用 ProcessManager）。
        3. 等待子进程就绪。
        4. 监控运行状态。
        5. 清理进程。

    静默超时逻辑:
        脚本在 no_log_timeout_seconds（默认 300 秒，不允许关闭）内没有任何日志输出时，
        认为游戏/脚本未响应，会终止当前进程并向调用方抛出 _NoLogTimeoutError，
        由链编排层决定是否重试和发送通知。

    Args:
        script_config: 脚本配置。
        log_notifier: 可选的日志通知器，用于定时推送日志。
        deadline_at: 全局截止时间戳（秒），到达后终止当前脚本并抛出 _DeadlineReachedError。
        chain_name: 所属脚本链名，续跑账本按链隔离。

    Returns:
        运行结果（分类 + 结束原因 + 错误摘要）。
    """
    global _active_pm

    invalid_message = script_config.invalid_message
    if invalid_message is not None:
        print_message(f'脚本配置不合法 跳过运行 {invalid_message}')
        return run_verdict.ScriptOutcome(
            run_verdict.CONFIG_ERROR,
            end_reason=run_verdict.END_REASON_CONFIG_ERROR,
            error_summary=invalid_message,
        )

    script_path = script_config.script_path
    no_log_timeout = script_config.no_log_timeout_seconds
    target_process_infos = None
    if script_config.launcher_mode:
        target_process_infos = _get_target_process_infos(
            script_path,
            script_config.script_process_name,
        ) or None

    # 0. 续跑准备：生成临时配置副本、跳过已确认成功的任务
    session = resume.build_session(
        script_config,
        chain_name,
        on_warning=lambda text: print_message(text, level='WARN'),
    )
    arguments_override: str | None = None
    if session is not None:
        try:
            prepared = session.prepare()
        except Exception as e:
            log.error('续跑准备异常', exc_info=True)
            for note in session.finish():
                print_message(note, level='WARN')
            return run_verdict.ScriptOutcome(
                run_verdict.CONFIG_ERROR,
                end_reason=run_verdict.END_REASON_CONFIG_ERROR,
                error_summary=f'续跑准备异常 {e}',
            )
        for note in prepared.notes:
            print_message(note, level='INFO')
        if prepared.error:
            print_message(f'续跑准备失败：{prepared.error}', level='ERROR')
            for note in session.finish():
                print_message(note, level='WARN')
            return run_verdict.ScriptOutcome(
                run_verdict.CONFIG_ERROR,
                end_reason=run_verdict.END_REASON_CONFIG_ERROR,
                error_summary=prepared.error,
            )
        if prepared.nothing_to_run:
            for note in session.finish():
                print_message(note, level='INFO')
            return run_verdict.ScriptOutcome(
                run_verdict.OK,
                end_reason=run_verdict.END_REASON_CHECK_DONE,
                warnings=list(prepared.notes),
            )
        arguments_override = prepared.arguments

    # 1. 启动脚本子进程
    state = _RunMonitorState(rebind_infos=_build_rebind_infos(script_config))
    rules = LogRuleMonitor(
        parse_fail_fast(script_config.fail_fast),
        parse_stall(script_config.stall),
        parse_loop(script_config.loop),
    )
    pm = _launch_script(
        script_config, target_process_infos, log_notifier, state, rules,
        arguments_override=arguments_override,
    )
    _active_pm = pm
    try:
        # 2. 等待子进程就绪
        # 仅在启动器模式下，且存在与启动文件不同名的候选进程时，才期望追踪目标进程
        expect_target = bool(target_process_infos)
        if not _wait_for_subprocess_ready(
            pm,
            script_path,
            state,
            expect_target=expect_target,
            missing_process_hint=_format_process_hint('启动后实际运行的程序', script_config.script_process_name),
        ):
            print_message(f'子进程创建失败 {script_path}', level='ERROR')
            pm.kill()
            return run_verdict.ScriptOutcome(
                run_verdict.ENV_ERROR,
                end_reason=run_verdict.END_REASON_ENV_ERROR,
                error_summary=f'子进程创建失败 {script_path}',
            )

        print_message(f'脚本子进程创建成功 {script_path}', level='PASS')
        if no_log_timeout > 0:
            state.last_log_time = time.time()

        # 3. 监控脚本运行状态
        try:
            outcome = _monitor_script_done(
                script_config, state, pm, deadline_at=deadline_at, rules=rules, session=session,
            )
        except (_NoLogTimeoutError, _DeadlineReachedError):
            _cleanup_processes(script_config, pm, force_script=True)
            raise
        except _RuleViolationError as e:
            _cleanup_processes(script_config, pm, force_script=True)
            return run_verdict.ScriptOutcome(
                run_verdict.FAIL,
                end_reason=e.reason,
                error_summary=e.summary,
            )

        # 4. 清理进程（正常退出路径）
        _cleanup_processes(script_config, pm)
        if not outcome.error_summary:
            outcome.error_summary = state.first_error
        if not outcome.warnings and state.warnings:
            outcome.warnings = list(state.warnings)
        return outcome
    finally:
        _active_pm = None
        # 进程清理完再收尾：工具实例可能还在落盘，早于它还原配置会被它改回去
        if session is not None:
            for note in session.finish():
                print_message(note, level='INFO')


def _run_external_script_with_retries(
    script_config: ScriptConfig,
    log_notifier: LogNotifier | None = None,
    ctx: ScriptChainerContext | None = None,
    chain_name: str = '',
    deadline_at: float | None = None,
) -> run_verdict.ScriptOutcome:
    """运行外部脚本，并在静默超时时按配置重试。

    只有「无日志超时」会重试；配置错误与环境故障重试也无法恢复，直接返回分类。

    Returns:
        运行结果（分类 + 结束原因 + 错误摘要 + 重试轮次）。
    """
    max_retries = (
        script_config.no_log_max_retries
        if script_config.no_log_timeout_seconds > 0
        else 0
    )
    retry_notes: list[str] = []
    for retry_count in range(max_retries + 1):
        if retry_count > 0:
            if log_notifier is not None:
                log_notifier.flush()
            print_message(
                f'重试运行脚本 ({retry_count}/{max_retries}) '
                f'{script_config.script_display_name}',
                level='INFO',
            )
            if script_config.notify_start:
                _push_chain_notification(
                    ctx,
                    chain_name,
                    f'无日志超时重试 ({retry_count}/{max_retries})',
                    script_config,
                )
        try:
            outcome = _run_script_once(
                script_config, log_notifier, deadline_at=deadline_at, chain_name=chain_name,
            )
        except _NoLogTimeoutError:
            retry_notes.append(
                f'第 {retry_count + 1} 次未响应（{script_config.no_log_timeout_seconds} 秒无输出）'
            )
            if retry_count < max_retries:
                continue
            print_message(
                f'已达最大重试次数 ({max_retries})，放弃重启 '
                f'{script_config.script_display_name}',
                level='ERROR',
            )
            return run_verdict.ScriptOutcome(
                run_verdict.FAIL,
                end_reason=run_verdict.END_REASON_NO_LOG,
                error_summary=f'超过 {script_config.no_log_timeout_seconds} 秒无日志输出',
                retry_round=retry_count,
                warnings=retry_notes,
            )
        outcome.retry_round = retry_count
        if retry_notes:
            # 中途卡死重试过、最终跑完的，也要在报告里留痕，否则只看报告会以为一次跑完
            outcome.warnings = [*retry_notes, *outcome.warnings]
        return outcome


def _run_script_in_group(
    script_config: ScriptConfig,
    log_notifier: LogNotifier | None = None,
    ctx: ScriptChainerContext | None = None,
    chain_name: str = '',
    privacy_screen: PrivacyScreen | None = None,
    deadline_at: float | None = None,
) -> run_verdict.ScriptOutcome:
    """运行运行组中的单个脚本。

    Returns:
        运行结果（分类 + 结束原因 + 错误摘要）。
    """
    try:
        if script_config.script_type == ScriptType.PYTHON:
            return _run_python_script(script_config, log_notifier)
        elif script_config.script_type == ScriptType.COMPUTER_OP:
            return _run_computer_op(script_config, privacy_screen)
        else:
            return _run_external_script_with_retries(
                script_config, log_notifier, ctx, chain_name, deadline_at=deadline_at,
            )
    except _DeadlineReachedError:
        raise
    except Exception as e:
        log.error('脚本执行异常', exc_info=True)
        return run_verdict.ScriptOutcome(
            run_verdict.FAIL,
            end_reason=run_verdict.END_REASON_CRASH,
            error_summary=f'脚本执行异常 {e}',
        )


def _run_computer_op(
    script_config: ScriptConfig,
    privacy_screen: PrivacyScreen | None,
) -> run_verdict.ScriptOutcome:
    """执行电脑操作类型的脚本项（如打开/关闭隐私屏）。

    Args:
        script_config: 脚本配置（script_type == 'computer_op'）。
        privacy_screen: 本次链运行的隐私屏实例，为 None 时跳过。

    Returns:
        运行结果（分类 + 结束原因 + 错误摘要）。
    """
    op_config = get_config_item_from_enum(ComputerOperation, script_config.computer_operation)
    if op_config is None:
        print_message(f'电脑操作未选择 跳过 {script_config.script_display_name}', 'ERROR')
        return run_verdict.ScriptOutcome(
            run_verdict.CONFIG_ERROR,
            end_reason=run_verdict.END_REASON_CONFIG_ERROR,
            error_summary='未选择电脑操作',
        )
    if privacy_screen is None:
        print_message(f'隐私屏不可用 跳过电脑操作 {op_config.label}', 'ERROR')
        return run_verdict.ScriptOutcome(
            run_verdict.ENV_ERROR,
            end_reason=run_verdict.END_REASON_ENV_ERROR,
            error_summary='隐私屏不可用',
        )

    print_message(f'执行电脑操作 {op_config.label}...')
    if script_config.computer_operation == ComputerOperation.OPEN_PRIVACY_SCREEN.value.value:
        if privacy_screen.start():
            print_message(f'电脑操作执行完成 {op_config.label}', level='PASS')
            return run_verdict.ScriptOutcome(run_verdict.OK, end_reason=run_verdict.END_REASON_CHECK_DONE)
        print_message(f'电脑操作执行失败 {op_config.label}', 'ERROR')
        return run_verdict.ScriptOutcome(
            run_verdict.FAIL,
            end_reason=run_verdict.END_REASON_CRASH,
            error_summary=f'电脑操作执行失败 {op_config.label}',
        )

    privacy_screen.stop()
    print_message(f'电脑操作执行完成 {op_config.label}', level='PASS')
    return run_verdict.ScriptOutcome(run_verdict.OK, end_reason=run_verdict.END_REASON_CHECK_DONE)


def _run_python_script(
    script_config: ScriptConfig,
    log_notifier: LogNotifier | None = None,
) -> run_verdict.ScriptOutcome:
    """执行 Python 类型的脚本。

    读取 .py 文件并用 exec() 在当前进程中执行。

    Args:
        script_config: 脚本配置（script_type == 'python'）。
        log_notifier: 可选的日志通知器，用于定时推送日志。

    Returns:
        运行结果（分类 + 结束原因 + 错误摘要）。
    """
    script_file = Path(script_config.script_path)
    display_name = script_config.script_display_name

    invalid_msg = script_config.invalid_message
    if invalid_msg is not None:
        print_message(f'Python 脚本配置不合法 跳过运行 {invalid_msg}')
        return run_verdict.ScriptOutcome(
            run_verdict.CONFIG_ERROR,
            end_reason=run_verdict.END_REASON_CONFIG_ERROR,
            error_summary=invalid_msg,
        )

    try:
        code = script_file.read_text(encoding='utf-8')
    except Exception as e:
        print_message(f'读取 Python 脚本失败 {display_name}: {e}', level='ERROR')
        log.error('读取 Python 脚本失败', exc_info=True)
        return run_verdict.ScriptOutcome(
            run_verdict.CONFIG_ERROR,
            end_reason=run_verdict.END_REASON_CONFIG_ERROR,
            error_summary=f'读取 Python 脚本失败: {e}',
        )

    if not code or not code.strip():
        print_message(f'Python 脚本为空 跳过 {display_name}')
        return run_verdict.ScriptOutcome(run_verdict.OK, end_reason=run_verdict.END_REASON_CHECK_DONE)

    print_message(f'执行 Python 脚本 {display_name}...')
    old_argv = sys.argv[:]
    old_sys_path = sys.path[:]
    old_stdout = sys.stdout
    old_cwd = os.getcwd()
    script_file_abs = script_file.resolve()
    script_path = str(script_file_abs)
    script_dir = script_file_abs.parent
    outcome = run_verdict.ScriptOutcome(
        run_verdict.FAIL,
        end_reason=run_verdict.END_REASON_CRASH,
        error_summary='Python 脚本未执行完成',
    )
    try:
        sys.argv = [script_path]
        sys.path.insert(0, str(script_dir))
        os.chdir(script_dir)

        if log_notifier is not None:
            sys.stdout = _TeeWriter(old_stdout, log_notifier)

        exec_globals = {
            '__name__': '__main__',
            '__file__': script_path,
            '__package__': None,
            '__spec__': None,
            '__builtins__': __builtins__,
        }
        # 只有当前进程内 exec 用户 Python 脚本时，控制台关闭才需要额外强退兜底。
        # Ctrl+C / Ctrl+Break 仍走 install_handlers() 注册的普通 signal 软退出链。
        with force_exit_on_console_close(
            lambda: _exit_controller.exit(_cleanup_active_pm, force=True)
        ):
            exec(compile(code, script_path, 'exec'), exec_globals)
            if _exit_controller.is_shutdown_requested():
                raise SystemExit(1)
        print_message(f'Python 脚本执行完成 {display_name}', level='PASS')
        outcome = run_verdict.ScriptOutcome(run_verdict.OK, end_reason=run_verdict.END_REASON_CHECK_DONE)
    except SystemExit as e:
        if _exit_controller.is_shutdown_requested():
            raise
        if e.code in (0, None):
            print_message(f'Python 脚本执行完成 {display_name}', level='PASS')
            outcome = run_verdict.ScriptOutcome(run_verdict.OK, end_reason=run_verdict.END_REASON_CHECK_DONE)
        else:
            print_message(f'Python 脚本执行失败 {display_name}: exit={e.code}', level='ERROR')
            log.error('Python 脚本通过 SystemExit 退出: %s', e.code)
            outcome = run_verdict.ScriptOutcome(
                run_verdict.FAIL,
                end_reason=run_verdict.END_REASON_CRASH,
                error_summary=f'Python 脚本 exit={e.code}',
            )
    except Exception as e:
        print_message(f'Python 脚本执行失败 {display_name}: {e}', level='ERROR')
        log.error('Python 脚本执行失败', exc_info=True)
        outcome = run_verdict.ScriptOutcome(
            run_verdict.FAIL,
            end_reason=run_verdict.END_REASON_CRASH,
            error_summary=f'{type(e).__name__}: {e}',
        )
    finally:
        sys.stdout = old_stdout
        sys.argv = old_argv
        sys.path[:] = old_sys_path
        with suppress(Exception):
            os.chdir(old_cwd)
    return outcome


def _cleanup_active_pm():
    """清理当前活跃的 ProcessManager 子进程。"""
    global _active_pm
    if _active_pm is not None:
        with suppress(Exception):
            _active_pm.kill()
        _active_pm = None


def _state_file(name: str) -> Path:
    """`config/state` 下的状态文件路径。"""
    state_dir = Path(os_utils.get_path_under_work_dir('config', 'state'))
    return state_dir / name


def _guard_lock_screen(on_locked: str) -> int | None:
    """启动脚本前自检锁屏。

    锁屏时键鼠事件会被送到 Winlogon 安全桌面，脚本表现为「一直点不动」，
    因此在产生任何脚本失败日志之前直接阻断。

    Args:
        on_locked: abort（默认跳过）、reboot（当天重启一次）、wait（等待解锁）。

    Returns:
        None 表示可以继续运行；否则为需要返回的退出码。
    """
    state = detect_lock()
    if not state.locked:
        print_message(f'锁屏自检通过：{state.evidence}')
        return None

    print_message(f'检测到屏幕已锁定，不启动脚本：{state.evidence}', level='ERROR')

    if on_locked == 'wait':
        while state.locked:
            print_message('等待屏幕解锁（on_locked: wait）...')
            if _exit_controller.wait(30):
                return EXIT_LOCKED
            state = detect_lock(observe_seconds=0)
        print_message(f'屏幕已解锁，继续运行：{state.evidence}')
        return None

    if on_locked == 'reboot':
        marker = _state_file(f'reboot-{datetime.date.today().isoformat()}.txt')
        if marker.exists():
            print_message('今日已因锁屏重启过一次，本次跳过以避免重启循环', level='ERROR')
            return EXIT_LOCKED
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.write_text(
                f'{datetime.datetime.now():%Y-%m-%d %H:%M:%S} {state.evidence}\n',
                encoding='utf-8',
            )
        except OSError:
            log.error('写入重启标记失败', exc_info=True)
        print_message(
            '按 on_locked: reboot 计划在 60 秒后重启系统（请确保已配置自动登录）',
            level='ERROR',
        )
        os.system('shutdown /r /t 60')
        return EXIT_LOCKED

    print_message('按 on_locked: abort 跳过本次运行', level='ERROR')
    return EXIT_LOCKED


def _guard_run_as_sid(run_config: RunConfig | None) -> int | None:
    """校验当前运行账户是否符合 `run_as_sid` 配置（F-14）。

    Returns:
        None 表示可以继续运行；否则为需要返回的退出码（配置错误 2）。
    """
    if run_config is None:
        return None

    expected = run_config.run_as_sid
    if not expected:
        return None

    current = current_user_sid()
    if current is None:
        print_message('无法读取当前账户 SID，跳过 run_as_sid 校验', level='WARN')
        return None
    if current.lower() == expected.lower():
        print_message(f'运行账户校验通过：{current}')
        return None

    message = f'运行账户不匹配：期望 {expected}，实际 {current}'
    if run_config.run_as_sid_action == 'warn':
        print_message(f'{message}（run_as_sid_action: warn，继续运行）', level='WARN')
        return None

    print_message(f'{message}（run_as_sid_action: abort，中止运行）', level='ERROR')
    return EXIT_CONFIG_ERROR


_LEADING_TIMESTAMP_PATTERN = re.compile(r'^\s*(?:\[[^\]]*\]\s*)+')


def _failure_fingerprint(verdict: str, end_reason: str, error_summary: str) -> tuple[str, str, str]:
    """把一次失败归一化成可比较的指纹。

    去掉行首时间戳、把所有数字抹成 #，这样「同一处失败」在不同轮次的
    时间戳/计数差异不会影响判定。
    """
    text = _LEADING_TIMESTAMP_PATTERN.sub('', (error_summary or '').strip())
    text = re.sub(r'\d+', '#', text)
    text = re.sub(r'\s+', ' ', text).strip()
    return verdict, end_reason, text[:200]


def _filter_repeated_failures(
    candidates: list[ScriptConfig],
    fingerprints: dict[int, list[tuple[str, str, str]]],
) -> tuple[list[ScriptConfig], list[ScriptConfig]]:
    """把「连续两轮同一错误」的脚本挑出来，返回 (可重跑, 被跳过)。"""
    repeated: list[ScriptConfig] = []
    runnable: list[ScriptConfig] = []
    for script in candidates:
        history = fingerprints.get(script.idx, [])
        if len(history) >= 2 and history[-1] == history[-2]:
            repeated.append(script)
        else:
            runnable.append(script)
    return runnable, repeated


def _retry_candidates(
    reporter: RunReporter,
    script_by_idx: dict[int, ScriptConfig],
    run_config: RunConfig | None,
    deadline_hit: bool,
) -> list[ScriptConfig]:
    """按 retry 配置挑选本轮需要重跑的脚本。

    只重跑失败的脚本；配置错误与环境故障默认不重跑（重跑也无法恢复）。
    因截止时间未执行的脚本不再重跑。
    """
    if run_config is None or deadline_hit:
        return []
    if run_config.retry_max_rounds <= 0:
        return []

    if not run_config.retry_only_failed:
        return [script_by_idx[idx] for idx in sorted(script_by_idx)]

    result: list[ScriptConfig] = []
    for record in reporter.failed_records():
        if record.verdict == run_verdict.FAIL:
            pass
        elif record.verdict == run_verdict.CONFIG_ERROR and not run_config.retry_skip_on_config_error:
            pass
        elif record.verdict == run_verdict.ENV_ERROR and not run_config.retry_skip_on_crash:
            pass
        else:
            continue
        script_config = script_by_idx.get(record.index)
        if script_config is not None:
            result.append(script_config)
    return result


def _will_retry(
    run_config: RunConfig | None,
    outcome: run_verdict.ScriptOutcome,
) -> bool:
    """判断该结果是否会进入脚本级重跑，用于失败通知文案。"""
    if run_config is None or run_config.retry_max_rounds <= 0:
        return False
    if outcome.verdict == run_verdict.FAIL:
        return True
    if outcome.verdict == run_verdict.CONFIG_ERROR:
        return not run_config.retry_skip_on_config_error
    if outcome.verdict == run_verdict.ENV_ERROR:
        return not run_config.retry_skip_on_crash
    return False


def _retry_script_inline(
    script_config: ScriptConfig,
    reporter: RunReporter,
    ctx: ScriptChainerContext | None,
    chain_name: str,
    privacy_screen: PrivacyScreen,
    deadline_at: float | None,
    run_config: RunConfig | None,
    first_outcome: run_verdict.ScriptOutcome,
) -> bool:
    """脚本失败后立刻在原地重跑，不等整条链跑完。

    重跑紧跟在失败之后，中间不会有别的脚本插进来改账号、改状态，
    续跑跳过「切换账号」这类任务才是安全的（链末才重跑时，中间可能已经切过号）。

    Returns:
        是否因到达全局截止时间而中止（True 时后续脚本不再执行）。
    """
    if run_config is None or not run_config.retry_only_failed:
        return False  # 整链重跑模式仍然留给链末处理
    if run_config.retry_max_rounds <= 0 or not _will_retry(run_config, first_outcome):
        return False

    history = [
        _failure_fingerprint(first_outcome.verdict, first_outcome.end_reason, first_outcome.error_summary)
    ]
    max_rounds = run_config.retry_max_rounds
    delay = run_config.retry_delay_seconds

    for round_no in range(1, max_rounds + 1):
        if deadline_at is not None and time.time() >= deadline_at:
            return True
        if run_config.retry_skip_same_error and len(history) >= 2 and history[-1] == history[-2]:
            print_message(
                f'同一错误已连续出现，跳过重跑：{script_config.script_display_name}'
                f'（如需强行重跑，把 config/run.yml 的 retry.skip_same_error 设为 false）',
                level='WARN',
            )
            return False

        print_message(
            f'第 {round_no}/{max_rounds} 轮重跑失败脚本：{script_config.script_display_name}',
            level='INFO',
        )
        if delay > 0:
            print_message(f'{delay} 秒后开始重跑')
            if _exit_controller.wait(delay):
                return False

        reporter.script_started(
            script_config.idx,
            script_config.script_display_name,
            script_config.script_path,
        )
        try:
            outcome = _run_script_in_group(
                script_config, None, ctx, chain_name,
                privacy_screen=privacy_screen,
                deadline_at=deadline_at,
            )
        except _DeadlineReachedError:
            reporter.script_retried(
                script_config.idx,
                run_verdict.ScriptOutcome(
                    run_verdict.FAIL,
                    end_reason=run_verdict.END_REASON_DEADLINE,
                    error_summary='到达全局截止时间，重跑被终止',
                    retry_round=round_no,
                ),
            )
            return True

        outcome.retry_round = round_no
        reporter.script_retried(script_config.idx, outcome)
        if run_verdict.is_ok(outcome.verdict):
            return False

        history.append(_failure_fingerprint(outcome.verdict, outcome.end_reason, outcome.error_summary))
        retryable = _will_retry(run_config, outcome)
        _push_script_failed(
            ctx, chain_name, script_config, outcome,
            will_retry=retryable and round_no < max_rounds,
        )
        if not retryable:
            return False

    return False


def _retry_failed_scripts(
    reporter: RunReporter,
    script_by_idx: dict[int, ScriptConfig],
    ctx: ScriptChainerContext | None,
    chain_name: str,
    privacy_screen: PrivacyScreen,
    deadline_at: float | None,
    run_config: RunConfig | None,
    deadline_hit: bool,
) -> tuple[bool, bool]:
    """按配置对失败的脚本做脚本级重跑（不是整链重跑）。

    Returns:
        (是否有脚本最终仍失败, 是否因到达截止时间中止)
    """
    candidates = _retry_candidates(reporter, script_by_idx, run_config, deadline_hit)
    if not candidates or run_config is None:
        return _has_failed_records(reporter), False

    max_rounds = run_config.retry_max_rounds
    delay = run_config.retry_delay_seconds
    deadline_reached = False

    # 失败指纹历史：用于「同一错误连续出现就不再重跑」的短路判断
    fingerprints: dict[int, list[tuple[str, str, str]]] = {}
    for record in reporter.records:
        if record.verdict == run_verdict.MISSING:
            continue
        fingerprints.setdefault(record.index, []).append(
            _failure_fingerprint(record.verdict, record.end_reason, record.error_summary)
        )

    for round_no in range(1, max_rounds + 1):
        if deadline_at is not None and time.time() >= deadline_at:
            deadline_reached = True
            break
        if not candidates:
            break

        if run_config.retry_skip_same_error:
            candidates, repeated = _filter_repeated_failures(candidates, fingerprints)
            if repeated:
                print_message(
                    f'同一错误已连续出现，跳过重跑：'
                    f'{"、".join(script.script_display_name for script in repeated)}'
                    f'（如需强行重跑，把 config/run.yml 的 retry.skip_same_error 设为 false）',
                    level='WARN',
                )
            if not candidates:
                break

        names = '、'.join(script.script_display_name for script in candidates)
        print_message(f'第 {round_no}/{max_rounds} 轮重跑失败脚本：{names}', level='INFO')
        if delay > 0:
            print_message(f'{delay} 秒后开始重跑')
            if _exit_controller.wait(delay):
                break

        for script_config in candidates:
            if deadline_at is not None and time.time() >= deadline_at:
                deadline_reached = True
                break

            reporter.script_started(
                script_config.idx,
                script_config.script_display_name,
                script_config.script_path,
            )
            try:
                outcome = _run_script_in_group(
                    script_config, None, ctx, chain_name,
                    privacy_screen=privacy_screen,
                    deadline_at=deadline_at,
                )
            except _DeadlineReachedError:
                reporter.script_retried(
                    script_config.idx,
                    run_verdict.ScriptOutcome(
                        run_verdict.FAIL,
                        end_reason=run_verdict.END_REASON_DEADLINE,
                        error_summary='到达全局截止时间，重跑被终止',
                        retry_round=round_no,
                    ),
                )
                deadline_reached = True
                break
            outcome.retry_round = round_no
            reporter.script_retried(script_config.idx, outcome)
            fingerprints.setdefault(script_config.idx, []).append(
                _failure_fingerprint(outcome.verdict, outcome.end_reason, outcome.error_summary)
            )
            if not run_verdict.is_ok(outcome.verdict):
                _push_script_failed(
                    ctx, chain_name, script_config, outcome,
                    will_retry=_will_retry(run_config, outcome) and round_no < max_rounds,
                )

        if deadline_reached:
            break
        candidates = _retry_candidates(reporter, script_by_idx, run_config, deadline_reached)

    return _has_failed_records(reporter), deadline_reached


def _has_failed_records(reporter: RunReporter) -> bool:
    """是否仍有失败脚本（未执行的 missing 不计入，由截止/中断单独表达）。"""
    return any(
        not run_verdict.is_ok(record.verdict) and record.verdict != run_verdict.MISSING
        for record in reporter.records
    )


def _get_privacy_screen_close_key() -> str:
    """读取隐私屏开关热键的主键，读取失败时用默认值，避免影响脚本链。"""
    try:
        return RunConfig().privacy_screen_close_key
    except Exception:
        log.error('读取运行配置失败 隐私屏热键主键使用默认 %s', DEFAULT_CLOSE_KEY, exc_info=True)
        return DEFAULT_CLOSE_KEY


def run_chain(
    chain_name: str = '01',
    shutdown_delay: int = 0,
    debug_index: int | None = None,
    deadline_at: float | None = None,
    report_json: str | None = None,
    report_text: str | None = None,
    wait: bool = False,
    fail_fast: bool = False,
) -> int:
    """运行指定的脚本链。

    Args:
        chain_name: 脚本链名称。
        shutdown_delay: 运行后关机延迟秒数，0 表示不关机。
        debug_index: 调试脚本下标，None 表示运行整个脚本链，非负整数表示仅调试该下标脚本，
            并按编排/挂靠关系一并纳入与其关联的脚本。
        deadline_at: 全局截止时间戳（秒），由常驻调度传入；None 时按 deadline_minutes 自行计算。
        report_json: 汇总报告输出路径，None 时写入 `config/state/last-report.json`。
        report_text: 文本报告输出路径，None 时写入 `config/state/last-report.txt`。
        wait: 已有运行实例在运行时，等待其退出后接管。
        fail_fast: 已有运行实例在运行时立即退出（退出码 5），不等待。

    Returns:
        0 表示全部脚本成功；1 表示存在失败脚本；2 表示配置错误；
        3 表示到达全局截止时间；4 表示锁屏阻断；5 表示已有运行实例。
    """
    _exit_controller.reset()
    configure_runner_runtime_logging()

    # 注册普通信号处理，控制台关闭强退仅在 Python exec 窗口内临时启用
    _exit_controller.install_handlers(_cleanup_active_pm)
    atexit.register(_cleanup_active_pm)

    init(autoreset=True)

    # 单实例互斥：同一时间只允许一个 Runner 操作桌面与游戏
    lock = SingleInstanceLock('chain_runner')
    if not lock.acquire(wait_seconds=None if wait else 0):
        holder = lock.describe_holder()
        if fail_fast:
            print_message(f'已存在运行实例（{holder}），按 --fail-fast 立即退出', 'ERROR')
        else:
            print_message(f'已存在运行实例（{holder}），本次不启动', 'ERROR')
            print_message('可加 --wait 等待其结束')
        return EXIT_ALREADY_RUNNING

    _discard_stale_stop_request()

    try:
        return _run_chain_locked(
            chain_name=chain_name,
            shutdown_delay=shutdown_delay,
            debug_index=debug_index,
            deadline_at=deadline_at,
            report_json=report_json,
            report_text=report_text,
        )
    finally:
        lock.release()


def _run_chain_locked(
    chain_name: str,
    shutdown_delay: int = 0,
    debug_index: int | None = None,
    deadline_at: float | None = None,
    report_json: str | None = None,
    report_text: str | None = None,
) -> int:
    """已持有单实例锁后执行脚本链。"""
    run_config: RunConfig | None
    try:
        run_config = RunConfig()
    except Exception:
        run_config = None
        log.error('读取运行配置失败，锁屏与截止时间使用默认行为', exc_info=True)

    # 锁屏自检必须在启动任何脚本之前完成，避免整轮脚本因键鼠失效而报废
    lock_exit = _guard_lock_screen(run_config.on_locked if run_config is not None else 'abort')
    if lock_exit is not None:
        print_message('5秒后关闭本窗口')
        _exit_controller.wait(5)
        return lock_exit

    account_exit = _guard_run_as_sid(run_config)
    if account_exit is not None:
        print_message('5秒后关闭本窗口')
        _exit_controller.wait(5)
        return account_exit

    keep_awake = KeepAwake()
    if run_config is not None and run_config.keep_awake:
        if keep_awake.start():
            print_message('已开启运行期保持唤醒（不自动睡眠、不熄屏）')
        else:
            print_message('保持唤醒设置失败，继续运行', level='WARN')

    if deadline_at is None and run_config is not None and run_config.deadline_minutes > 0:
        deadline_at = time.time() + run_config.deadline_minutes * 60
    if deadline_at is not None:
        print_message(
            f'全局截止时间：{datetime.datetime.fromtimestamp(deadline_at):%Y-%m-%d %H:%M:%S}'
        )

    chain_config: ScriptChainConfig = ScriptChainConfig(chain_name)

    # 创建上下文实例
    ctx = None
    try:
        ctx = ScriptChainerContext()
        ctx.init()
    except Exception as e:
        log.error(f'初始化上下文实例失败: {e}')

    privacy_screen = PrivacyScreen(close_key=_get_privacy_screen_close_key())
    reporter = RunReporter(chain_name=chain_name, report_path=report_json, report_text_path=report_text)

    exit_code = 0
    try:
        if not chain_config.is_file_exists:
            print_message(f'脚本链配置不存在 {chain_name}', "ERROR")
            available = list_available_chains()
            if available:
                print_message(f'脚本链 {chain_name} 未找到，可用：{", ".join(available)}', "ERROR")
                print_message('如刚重命名过，请同步修改 --chain 与 config/run.yml 中 schedule 的引用', "INFO")
            else:
                print_message(
                    f'config/script_chain 下没有任何脚本链配置，请先新建 {chain_name}.yml', "ERROR",
                )
            exit_code = EXIT_CONFIG_ERROR
            reporter.chain_started()
            report = reporter.chain_finished(exit_code)
            _push_chain_report(ctx, report)
        else:
            for warning in chain_config.config_warnings():
                print_message(warning, 'WARN')
            attach_targets = chain_config.compute_attach_targets()
            try:
                selection = build_runtime_selection(
                    chain_config.script_list,
                    attach_targets,
                    debug_index=debug_index,
                )
            except ValueError as e:
                print_message(str(e), 'ERROR')
                reporter.chain_started()
                report = reporter.chain_finished(EXIT_CONFIG_ERROR)
                _push_chain_report(ctx, report)
                return EXIT_CONFIG_ERROR

            if selection.debug_target is not None:
                print_message(f'调试运行脚本链 {chain_name}: {selection.debug_target.script_display_name}')

            runtime_groups, skipped_messages = resolve_runtime_groups(selection)

            for message in skipped_messages:
                print_message(message)

            deadline_hit = False
            reporter.chain_started()

            try:
                for group_idx, group in enumerate(runtime_groups):
                    if deadline_at is not None and time.time() >= deadline_at:
                        deadline_hit = True
                        break

                    log_notifier: LogNotifier | None = None
                    if ctx is not None and group.host.notify_log_interval > 0:
                        log_notifier = LogNotifier(
                            ctx=ctx,
                            title=f'{ctx.notify_config.title} - {group.host.script_display_name} 日志',
                            interval=group.host.notify_log_interval,
                        )
                        log_notifier.start()

                    try:
                        if group.host.notify_start:
                            _push_chain_notification(
                                ctx,
                                chain_name,
                                '调试开始' if debug_index is not None else '开始运行',
                                group.host,
                            )

                        for script_config in group.scripts:
                            if deadline_at is not None and time.time() >= deadline_at:
                                deadline_hit = True
                                break

                            reporter.script_started(
                                script_config.idx,
                                script_config.script_display_name,
                                script_config.script_path,
                            )
                            try:
                                outcome = _run_script_in_group(
                                    script_config, log_notifier, ctx, chain_name,
                                    privacy_screen=privacy_screen,
                                    deadline_at=deadline_at,
                                )
                            except _DeadlineReachedError:
                                reporter.script_finished(
                                    script_config.idx,
                                    run_verdict.ScriptOutcome(
                                        run_verdict.FAIL,
                                        end_reason=run_verdict.END_REASON_DEADLINE,
                                        error_summary='到达全局截止时间，脚本被终止',
                                    ),
                                )
                                deadline_hit = True
                                break
                            reporter.script_finished(script_config.idx, outcome)
                            if not run_verdict.is_ok(outcome.verdict):
                                # 失败即时通知：不必等整轮结束
                                _push_script_failed(
                                    ctx, chain_name, script_config, outcome,
                                    will_retry=_will_retry(run_config, outcome),
                                )
                            if (
                                outcome.verdict == run_verdict.CONFIG_ERROR
                                and exit_code in (EXIT_OK, EXIT_SCRIPT_FAILED)
                            ):
                                exit_code = EXIT_CONFIG_ERROR
                            elif not run_verdict.is_ok(outcome.verdict) and exit_code == EXIT_OK:
                                exit_code = EXIT_SCRIPT_FAILED

                            # 失败脚本立刻在原地重跑：此时账号、队伍等现场还没被别的脚本改动，
                            # 续跑跳过已确认任务（含切换账号）才是安全的
                            if not run_verdict.is_ok(outcome.verdict) and _retry_script_inline(
                                script_config, reporter, ctx, chain_name, privacy_screen,
                                deadline_at, run_config, outcome,
                            ):
                                deadline_hit = True
                                break

                        if group.host.notify_done:
                            _push_chain_notification(
                                ctx,
                                chain_name,
                                '调试结束' if debug_index is not None else '运行结束',
                                group.host,
                            )
                    finally:
                        if log_notifier is not None:
                            log_notifier.stop()

                    if deadline_hit:
                        break

                    if group_idx < len(runtime_groups) - 1:
                        print_message('10秒后开始下一个脚本')
                        if _exit_controller.wait(10):
                            break
            except _DeadlineReachedError:
                deadline_hit = True

            # 未执行的脚本统一记为 missing，报告中能看出「哪个下标没跑」
            all_scripts = [s for g in runtime_groups for s in g.scripts]
            finished = reporter.finished_indices()
            skip_reason = '到达全局截止时间，未执行' if deadline_hit else '运行被中断，未执行'
            for script_config in all_scripts:
                if script_config.idx not in finished:
                    reporter.record_missing(
                        script_config.idx,
                        script_config.script_display_name,
                        script_config.script_path,
                        skip_reason,
                    )

            if deadline_hit:
                exit_code = EXIT_DEADLINE
                print_message('到达全局截止时间，已停止执行后续脚本', level='ERROR')
            else:
                print_message('已完成调试脚本' if debug_index is not None else '已完成全部脚本')

            script_by_idx = {script.idx: script for script in all_scripts}
            retry_deadline = False
            if run_config is not None and not run_config.retry_only_failed:
                # 脚本级重跑已经紧跟在每个失败脚本之后完成，链末只保留「整链重跑」这一种模式
                _, retry_deadline = _retry_failed_scripts(
                    reporter, script_by_idx, ctx, chain_name, privacy_screen,
                    deadline_at, run_config, deadline_hit,
                )
            if retry_deadline:
                deadline_hit = True
                exit_code = EXIT_DEADLINE
                print_message('重跑过程中到达全局截止时间，已停止', level='ERROR')
            elif _has_failed_records(reporter):
                if exit_code == EXIT_OK:
                    exit_code = EXIT_SCRIPT_FAILED
            elif exit_code == EXIT_SCRIPT_FAILED:
                # 重跑后已无失败脚本，恢复为全部成功
                exit_code = EXIT_OK

            report = reporter.chain_finished(exit_code, deadline_hit=deadline_hit)
            summary = reporter.describe()
            if summary:
                print_message(summary, level='ERROR' if exit_code != EXIT_OK else 'PASS')
            _push_chain_report(ctx, report)
            privacy_screen.stop()

        # 成败都关机：唯一闸门是延迟秒数，退出码只写进日志供事后核对
        if shutdown_delay > 0:
            cmd_utils.shutdown_sys(shutdown_delay)
            print_message(
                f'{shutdown_delay} 秒后关机（本轮退出码 {exit_code}）',
                level='ERROR' if exit_code != EXIT_OK else 'PASS',
            )

        print_message('5秒后关闭本窗口')
        _exit_controller.wait(5)
        return exit_code
    finally:
        privacy_screen.stop()
        keep_awake.stop()
        # 清理资源
        if ctx is not None:
            try:
                ctx.after_app_shutdown()
            except Exception as e:
                log.error(f'清理资源失败: {e}')


def run():
    """独立运行入口"""
    args = parse_args()
    if args.replay is not None:
        sys.exit(run_replay(args.replay, chain=args.chain or '', script_index=args.debug_index))
    exit_code = run_chain(
        chain_name=args.chain or '01',
        shutdown_delay=args.shutdown if args.shutdown else 0,
        debug_index=args.debug_index,
        deadline_at=args.deadline_at,
        report_json=args.report_json,
        report_text=args.report_text,
        wait=args.wait,
        fail_fast=args.fail_fast,
    )
    sys.exit(exit_code)


if __name__ == '__main__':
    run()
