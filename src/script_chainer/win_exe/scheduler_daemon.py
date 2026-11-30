from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

from one_dragon.utils import os_utils
from script_chainer.config.run_config import RunConfig
from script_chainer.services.autostart import sync_autostart
from script_chainer.services.chain_schedule import (
    describe_missing_chains,
    describe_schedule,
    resolve_chains_for_date,
    split_missing_chains,
)
from script_chainer.services.elevated_runner import (
    probe_elevated,
    run_via_task,
    task_registered,
)
from script_chainer.services.run_reporter import build_plan_text
from script_chainer.services.run_state import DailyRunState
from script_chainer.services.single_instance import SingleInstanceLock
from script_chainer.utils.runner_utils import build_gui_argv, build_runner_command

EXIT_OK = 0
EXIT_RUN_FAILED = 1
EXIT_CONFIG_ERROR = 2
EXIT_DEADLINE = 3
EXIT_LOCKED = 4
EXIT_ALREADY_RUNNING = 5
"""已存在调度实例且按策略未等待，本次未启动。"""

_WEEKDAY_NAMES = ('周一', '周二', '周三', '周四', '周五', '周六', '周日')

PLAN_REPORT_JSON = 'last-plan.json'
"""周计划汇总报告（JSON），位于 `config/state` 下。"""

PLAN_REPORT_TEXT = 'last-plan.txt'
"""周计划汇总报告（文本），位于 `config/state` 下。"""

DAEMON_LOG_NAME = 'scheduler_daemon.log'
"""常驻调度日志落盘文件，位于 `config/state` 下。常驻进程没有控制台，必须落盘。"""

_DAEMON_LOG_MAX_BYTES = 512 * 1024
"""单个日志文件超过该大小时轮转为 `.log.1`，避免长期运行撑爆磁盘。"""


def _state_dir() -> Path:
    return Path(os_utils.get_path_under_work_dir('config', 'state'))


_elevated_task_ok: bool | None = None
"""提权计划任务自检结果：None 表示未自检，True 可用，False 不可用。"""


def _probe_elevated_runner(run_config: RunConfig) -> None:
    """自检提权计划任务，避免脚本链反复以普通权限跑挂。

    常驻调度保持标准权限，脚本链靠预先注册的计划任务提权。任务未注册、
    被禁用或拿不到管理员权限时这里要尽早告警，否则 MAA 之类的脚本会在
    每次运行时卡到超时才失败。
    """
    global _elevated_task_ok

    if not run_config.elevate_scripts:
        _elevated_task_ok = None
        return

    if not task_registered():
        _elevated_task_ok = False
        log_line(
            '已开启「脚本链以管理员权限运行」，但计划任务未注册：'
            '脚本链将以普通权限运行，需要管理员权限的脚本会失败。'
            '请在运行策略里关闭再打开该开关，并按提示确认一次 UAC',
            level='ERROR',
        )
        return

    log_line('自检提权计划任务…')
    admin = probe_elevated(log=log_line)
    if admin is True:
        _elevated_task_ok = True
        log_line('计划任务自检通过：脚本链将以管理员权限运行', level='PASS')
    elif admin is False:
        _elevated_task_ok = False
        log_line(
            '计划任务自检失败：任务未获得管理员权限，脚本链回退为普通权限运行',
            level='ERROR',
        )
    else:
        _elevated_task_ok = None
        log_line('计划任务自检未返回结果，运行时再尝试通过计划任务执行', level='WARN')


def _now() -> str:
    return datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')


def log_line(message: str, level: str = 'INFO') -> None:
    """输出带时间戳的调度日志，同时落盘到 config/state/scheduler_daemon.log。"""
    line = f'{_now()} | {level:<5} | {message}'
    print(line, flush=True)
    try:
        path = _state_dir() / DAEMON_LOG_NAME
        if path.exists() and path.stat().st_size > _DAEMON_LOG_MAX_BYTES:
            path.replace(path.with_name(path.name + '.1'))
        with open(path, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except OSError:
        pass  # 日志写入失败不能影响调度主循环


def _read_report(path: Path) -> dict | None:
    try:
        with open(path, encoding='utf-8') as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def _config_signature(config: RunConfig) -> tuple[int, int, int]:
    """run.yml 的指纹，用于常驻调度热加载运行策略。"""
    try:
        stat = Path(config.file_path).stat()
    except (OSError, TypeError):
        return (0, 0, 0)
    return (stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)


def _policy_summary(run_config: RunConfig, window) -> str:
    """一行概括当前生效的运行策略。"""
    window_text = window.describe() if window is not None else '不限时间'
    deadline_text = (f'{run_config.deadline_minutes}分钟'
                     if run_config.deadline_minutes > 0 else '不限')
    return (f'时间窗 {window_text}，轮询 {run_config.scheduler_poll_seconds}s，'
            f'每日一次={run_config.once_per_day}，全局截止={deadline_text}，'
            f'锁屏策略={run_config.on_locked}')


def run_chain_process(
    chain_name: str,
    deadline_at: float | None = None,
    report_json: str | None = None,
    run_config: RunConfig | None = None,
) -> int:
    """运行单条脚本链，返回退出码。

    默认以子进程方式直接运行，保证某条链崩溃不会带崩常驻调度。
    开启 `elevate_scripts` 时改由提权计划任务执行：常驻调度保持标准权限，
    脚本链拿到管理员权限（MAA 的 Win32 控制器必需），且不再弹 UAC。

    Args:
        chain_name: 脚本链名称。
        deadline_at: 全局截止时间戳（秒），传给 runner 以约束单条链的运行时长。
        report_json: 该链报告 JSON 输出路径，None 表示由 runner 写默认位置。
        run_config: 运行策略；None 时读取 config/run.yml。
    """
    command, work_dir = build_runner_command(
        chain_name, deadline_at=deadline_at, report_json=report_json, no_elevate=True,
    )
    run_config = run_config or RunConfig()
    log_line(f'启动脚本链 {chain_name}')

    exit_code: int | None = None
    attempted_task = False
    if run_config.elevate_scripts and _elevated_task_ok is not False:
        attempted_task = True
        exit_code = run_via_task(command, cwd=work_dir, log=log_line)
        if exit_code is not None:
            log_line(f'脚本链 {chain_name} 由计划任务以管理员权限运行')

    if exit_code is None:
        if attempted_task:
            log_line(
                f'脚本链 {chain_name} 未能通过计划任务运行，回退为普通权限',
                level='WARN',
            )
        try:
            completed = subprocess.run(command, cwd=work_dir, check=False)
            exit_code = completed.returncode
        except OSError as e:
            log_line(f'脚本链 {chain_name} 启动失败: {e}', level='ERROR')
            return EXIT_RUN_FAILED

    if exit_code == EXIT_OK:
        log_line(f'脚本链 {chain_name} 完成', level='PASS')
    else:
        log_line(f'脚本链 {chain_name} 失败 exit_code={exit_code}', level='ERROR')
    return exit_code


def _write_plan_report(plan: dict) -> None:
    """写出周计划汇总报告（JSON + 文本），供推送模块直接消费。"""
    state_dir = _state_dir()
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        with open(state_dir / PLAN_REPORT_JSON, 'w', encoding='utf-8') as f:
            json.dump(plan, f, ensure_ascii=False, indent=2)
        with open(state_dir / PLAN_REPORT_TEXT, 'w', encoding='utf-8') as f:
            f.write(build_plan_text(plan))
    except OSError:
        log_line('写入周计划报告失败', level='ERROR')


def run_plan_once(
    run_config: RunConfig | None = None,
    date: datetime.date | None = None,
    deadline_at: float | None = None,
) -> int:
    """按周计划把当天的链依次跑一遍。

    Args:
        run_config: 运行配置；None 时读取 config/run.yml。
        date: 计划日期，None 表示今天。
        deadline_at: 全局截止时间戳（秒）；None 时按 deadline_minutes 从当前时刻计算。

    Returns:
        0 表示全部成功；1 存在失败脚本；2 配置错误；
        3 到达全局截止时间；4 锁屏阻断。
    """
    run_config = run_config or RunConfig()
    date = date or datetime.date.today()

    if deadline_at is None and run_config.deadline_minutes > 0:
        deadline_at = time.time() + run_config.deadline_minutes * 60
        log_line(f'全局截止时间：{run_config.deadline_minutes} 分钟后')

    try:
        chains = resolve_chains_for_date(run_config, date)
    except ValueError as e:
        log_line(f'周计划配置不合法: {e}', level='ERROR')
        _write_plan_report({
            'date': date.isoformat(),
            'weekday': _WEEKDAY_NAMES[date.weekday()],
            'exit_code': EXIT_CONFIG_ERROR,
            'deadline_hit': False,
            'chains': [],
            'error': f'周计划配置不合法: {e}',
        })
        return EXIT_CONFIG_ERROR

    if not chains:
        log_line(f'{date.isoformat()} {_WEEKDAY_NAMES[date.weekday()]} 没有配置脚本链，跳过')
        return EXIT_OK

    log_line(describe_schedule(run_config, date))
    missing = split_missing_chains(chains)
    plan_chains: list[dict] = []
    if missing:
        log_line(describe_missing_chains(missing), level='ERROR')
        plan_chains.extend(
            {'chain': name, 'exit_code': EXIT_CONFIG_ERROR, 'note': '脚本链配置不存在'}
            for name in missing
        )
        chains = [name for name in chains if name not in missing]
        if not chains:
            _write_plan_report({
                'date': date.isoformat(),
                'weekday': _WEEKDAY_NAMES[date.weekday()],
                'exit_code': EXIT_CONFIG_ERROR,
                'deadline_hit': False,
                'chains': plan_chains,
            })
            return EXIT_CONFIG_ERROR

    exit_code = EXIT_OK
    deadline_hit = False
    for index, chain_name in enumerate(chains):
        if deadline_at is not None and time.time() >= deadline_at:
            remaining = ', '.join(chains[index:])
            log_line(f'到达全局截止时间，未执行脚本链: {remaining}', level='ERROR')
            plan_chains.extend(
                {'chain': name, 'exit_code': EXIT_DEADLINE, 'note': '到达全局截止时间，未执行'}
                for name in chains[index:]
            )
            exit_code = EXIT_DEADLINE
            deadline_hit = True
            break

        report_path = _state_dir() / f'chain-{chain_name}.json'
        code = run_chain_process(
            chain_name,
            deadline_at=deadline_at,
            report_json=str(report_path),
            run_config=run_config,
        )
        plan_chains.append({
            'chain': chain_name,
            'exit_code': code,
            'report': _read_report(report_path),
        })
        if code == EXIT_LOCKED:
            remaining = ', '.join(chains[index + 1:])
            note = f'脚本链 {chain_name} 因锁屏跳过'
            if remaining:
                note += f'，未执行: {remaining}'
            log_line(note, level='ERROR')
            plan_chains.extend(
                {'chain': name, 'exit_code': EXIT_LOCKED, 'note': '锁屏跳过，未执行'}
                for name in chains[index + 1:]
            )
            log_line(f'本轮结束 exit_code={EXIT_LOCKED}', level='ERROR')
            _write_plan_report({
                'date': date.isoformat(),
                'weekday': _WEEKDAY_NAMES[date.weekday()],
                'exit_code': EXIT_LOCKED,
                'deadline_hit': False,
                'chains': plan_chains,
            })
            return EXIT_LOCKED
        if code == EXIT_DEADLINE:
            remaining = ', '.join(chains[index + 1:])
            note = f'脚本链 {chain_name} 到达全局截止时间收尾'
            if remaining:
                note += f'，未执行: {remaining}'
            log_line(note, level='ERROR')
            plan_chains.extend(
                {'chain': name, 'exit_code': EXIT_DEADLINE, 'note': '到达全局截止时间，未执行'}
                for name in chains[index + 1:]
            )
            exit_code = EXIT_DEADLINE
            deadline_hit = True
            break
        if code != EXIT_OK and exit_code == EXIT_OK:
            exit_code = code

    _write_plan_report({
        'date': date.isoformat(),
        'weekday': _WEEKDAY_NAMES[date.weekday()],
        'exit_code': exit_code,
        'deadline_hit': deadline_hit,
        'chains': plan_chains,
    })
    log_line(f'本轮结束 exit_code={exit_code}', level='PASS' if exit_code == EXIT_OK else 'ERROR')
    return exit_code


def _round_deadline(
    run_config: RunConfig,
    window,
    now: datetime.datetime,
) -> float | None:
    """本轮截止时间戳：取全局截止与时间窗结束中较早的一个。

    Returns:
        None 表示既不限全局时长也不限时间窗。
    """
    candidates: list[float] = []
    if run_config.deadline_minutes > 0:
        candidates.append(time.time() + run_config.deadline_minutes * 60)
    if window is not None:
        candidates.append(window.next_end(now).timestamp())
    if not candidates:
        return None

    deadline_at = min(candidates)
    log_line(
        '本轮截止时间：'
        + datetime.datetime.fromtimestamp(deadline_at).strftime('%Y-%m-%d %H:%M:%S')
    )
    return deadline_at


def _acquire_lock(
    lock: SingleInstanceLock,
    wait: bool,
    fail_fast: bool,
    purpose: str,
) -> int | None:
    """获取单实例锁。

    Args:
        wait: 已有实例在运行时是否等待其退出后接管。
        fail_fast: 不等待，立即退出并返回 EXIT_ALREADY_RUNNING。
        purpose: 日志里的用途说明。

    Returns:
        None 表示已拿到锁；否则为应立即返回的退出码。
    """
    if lock.acquire(wait_seconds=None if wait else 0):
        return None

    holder = lock.describe_holder()
    if fail_fast:
        log_line(f'已存在{purpose}（{holder}），按 --fail-fast 立即退出', level='ERROR')
        return EXIT_ALREADY_RUNNING

    log_line(f'已存在{purpose}（{holder}），本次不启动')
    return EXIT_OK


def run_plan_cli(
    run_config: RunConfig | None = None,
    ignore_window: bool = False,
    ignore_once_per_day: bool = False,
) -> int:
    """`--plan` 入口：按今日周计划执行一次，尊重时间窗与每日一次。

    时间窗外或今日已完成时直接退出（退出码 0 并输出一行说明）。
    实际互斥由每条链的 Runner 单实例锁保证。

    Args:
        run_config: 运行配置，缺省时读取 config/run.yml。
        ignore_window: 忽略时间窗限制，等价于外挂的 Run-Now（立即补跑）。
        ignore_once_per_day: 忽略每日一次限制，即使今天已完成也重新执行。
    """
    run_config = run_config or RunConfig()

    issues = run_config.validate()
    if issues:
        for issue in issues:
            log_line(issue, level='ERROR')
        return EXIT_CONFIG_ERROR

    if ignore_window and ignore_once_per_day:
        log_line('立即运行：忽略时间窗与每日一次限制')
    elif ignore_window:
        log_line('立即运行：忽略时间窗限制')
    elif ignore_once_per_day:
        log_line('立即运行：忽略每日一次限制')

    try:
        window = run_config.run_window
    except ValueError as e:
        log_line(f'时间窗配置不合法: {e}', level='ERROR')
        return EXIT_CONFIG_ERROR

    now = datetime.datetime.now()
    today = now.date()
    if window is not None and not ignore_window and not window.contains(now):
        log_line(f'当前不在时间窗 {window.describe()} 内，跳过本次执行')
        return EXIT_OK

    state = DailyRunState()
    once_per_day = run_config.once_per_day and not ignore_once_per_day
    should_start, reason = state.should_start(today, once_per_day)
    if not should_start:
        log_line(f'{today.isoformat()} {reason}，跳过本次执行')
        return EXIT_OK

    try:
        chains = resolve_chains_for_date(run_config, today)
    except ValueError as e:
        log_line(f'周计划配置不合法: {e}', level='ERROR')
        return EXIT_CONFIG_ERROR
    if not chains:
        log_line(f'{today.isoformat()} 没有配置脚本链，跳过本次执行')
        return EXIT_OK

    state.mark_running(today, chains)
    started_at = _now()
    exit_code = EXIT_CONFIG_ERROR
    try:
        exit_code = run_plan_once(
            run_config, today,
            deadline_at=_round_deadline(
                run_config, None if ignore_window else window, now,
            ),
        )
    except Exception as e:  # 单次执行异常不应吞掉退出码
        log_line(f'本轮执行异常: {e}', level='ERROR')
    finally:
        state.mark_finished(today, chains, exit_code, started_at=started_at)
    return exit_code


def _shutdown_if_configured(run_config: RunConfig, exit_code: int) -> bool:
    """计划跑完后按配置关机，但只在本轮全部成功时才真正关机。

    关机意味着人会离开电脑，链路里任何一步失败都必须留下来给人看，
    所以失败时只记一条日志，不关机。

    Args:
        run_config: 运行配置，``shutdown_after_run`` 大于 0 表示启用了关机。
        exit_code: 本轮 ``run_plan_once`` 的退出码，``EXIT_OK`` 才算全部成功。

    Returns:
        True 表示已安排关机，调用方应结束常驻循环；False 表示未关机
        （未配置关机，或本轮没有全部成功）。
    """
    seconds = run_config.shutdown_after_run
    if seconds <= 0:
        return False
    if exit_code != EXIT_OK:
        log_line(
            f'本轮未全部成功（退出码 {exit_code}），按配置不关机，'
            f'以便查看失败详情；确认无遗留问题后再手动关机',
            level='WARN',
        )
        return False
    from one_dragon.utils import cmd_utils
    log_line(f'本轮全部成功，按配置在 {seconds} 秒后关机，可用 shutdown /a 取消')
    cmd_utils.shutdown_sys(seconds)
    return True


def _start_tray(stop_event: threading.Event):
    """在 daemon 进程内挂托盘图标；已有界面托盘时先让位，之后可自动接管。

    Returns:
        SystemTray 实例；创建失败时返回 None（托盘功能降级，不影响调度）。
    """
    try:
        from script_chainer.services.daemon_control import stop_runner
        from script_chainer.win_exe.tray_icon import (
            SystemTray, gui_alive, signal_gui_exit, signal_gui_open, tray_icon_path,
        )

        def open_interface() -> None:
            # 已存在界面进程时直接让它显示窗口，避免每次点击都新开一个进程。
            if gui_alive() and signal_gui_open():
                return
            argv, work_dir = build_gui_argv()
            flags = 0
            if sys.platform == 'win32':
                flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
            try:
                subprocess.Popen(argv, cwd=work_dir, creationflags=flags, close_fds=True)
            except OSError as e:
                log_line(f'打开界面失败: {e}', level='ERROR')

        def exit_from_tray() -> None:
            stop_runner()
            signal_gui_exit()
            log_line('托盘退出：常驻调度即将结束')
            stop_event.set()

        tray = SystemTray(
            tray_icon_path(),
            on_open=open_interface,
            on_stop_daemon=lambda: (True, '常驻调度托盘没有此菜单'),
            on_exit=exit_from_tray,
            tooltip='一条龙 千机链 - 常驻调度',
            show_stop=False,
        )
        tray.start()

        def take_over_when_free() -> None:
            # 界面进程先持有托盘时让位；对方退出后由 daemon 接管，避免出现无托盘空窗。
            while not stop_event.is_set():
                if tray.running or tray.start():
                    return
                stop_event.wait(2)

        threading.Thread(target=take_over_when_free, name='tray-takeover', daemon=True).start()
        return tray
    except Exception as e:
        log_line(f'托盘图标启动失败: {e}', level='WARN')
        return None


def run_daemon(wait: bool = False, fail_fast: bool = False) -> int:
    """常驻调度主循环：在时间窗内按周计划每天触发一次。

    常驻进程自身持有托盘图标，即使从未打开界面也能通过托盘退出服务。

    Args:
        wait: 已有实例在运行时是否等待其退出后接管。
        fail_fast: 已有实例在运行时立即退出，返回 EXIT_ALREADY_RUNNING。
    """
    run_config = RunConfig()

    if not run_config.scheduler_enabled:
        log_line('内置常驻调度未启用（scheduler_enabled: false），退出')
        return EXIT_OK

    issues = run_config.validate()
    if issues:
        for issue in issues:
            log_line(issue, level='ERROR')
        return EXIT_CONFIG_ERROR

    sync_error = sync_autostart(run_config.autostart_enabled)
    if sync_error is not None:
        log_line(sync_error, level='WARN')
    elif run_config.autostart_enabled:
        log_line('已确保开机自启项存在（autostart_enabled: true）')

    try:
        window = run_config.run_window
    except ValueError as e:
        log_line(f'时间窗配置不合法: {e}', level='ERROR')
        return EXIT_CONFIG_ERROR

    log_line(f'常驻调度进程启动 pid={os.getpid()}')
    lock = SingleInstanceLock()
    if lock.is_stale():
        log_line(f'发现僵尸锁（{lock.describe_holder()}），启动时将自动清理', level='WARN')
    lock_exit = _acquire_lock(lock, wait, fail_fast, '调度实例')
    if lock_exit is not None:
        return lock_exit

    state = DailyRunState()
    poll_seconds = run_config.scheduler_poll_seconds
    window_text = window.describe() if window is not None else '不限时间'
    last_signature = _config_signature(run_config)
    stop_event = threading.Event()
    tray = _start_tray(stop_event)

    log_line(f'常驻调度已启动：{_policy_summary(run_config, window)}')
    _probe_elevated_runner(run_config)

    last_note = ''
    try:
        while True:
            if stop_event.is_set():
                log_line('收到托盘退出指令，常驻调度结束')
                return EXIT_OK
            # 运行策略在页面保存后立即生效，不必重启常驻调度进程。
            signature = _config_signature(run_config)
            if signature != last_signature:
                last_signature = signature
                refreshed = RunConfig()
                issues = refreshed.validate()
                if issues:
                    for issue in issues:
                        log_line(issue, level='ERROR')
                else:
                    if not refreshed.scheduler_enabled:
                        log_line('运行策略已关闭常驻调度，调度进程退出')
                        return EXIT_OK
                    elevate_changed = refreshed.elevate_scripts != run_config.elevate_scripts
                    run_config = refreshed
                    try:
                        window = refreshed.run_window
                    except ValueError as e:
                        log_line(f'时间窗配置不合法: {e}', level='ERROR')
                        window = None
                    poll_seconds = refreshed.scheduler_poll_seconds
                    window_text = window.describe() if window is not None else '不限时间'
                    log_line(f'运行策略已热更新：{_policy_summary(run_config, window)}')
                    last_note = ''
                    if elevate_changed:
                        _probe_elevated_runner(run_config)

            now = datetime.datetime.now()
            today = now.date()

            if window is not None and not window.contains(now):
                note = f'当前不在时间窗 {window_text} 内，等待中'
                if note != last_note:
                    log_line(note)
                    last_note = note
                _sleep(poll_seconds, stop_event)
                continue

            should_start, reason = state.should_start(today, run_config.once_per_day)
            if not should_start:
                note = f'{today.isoformat()} {reason}，等待明日'
                if note != last_note:
                    log_line(note)
                    last_note = note
                _sleep(poll_seconds, stop_event)
                continue

            chains = resolve_chains_for_date(run_config, today)
            if not chains:
                note = (f'{today.isoformat()} 没有配置脚本链，'
                        f'请在 config/run.yml 的 schedule 中配置后再试')
                if note != last_note:
                    log_line(note, level='ERROR')
                    last_note = note
                _sleep(poll_seconds, stop_event)
                continue

            log_line(f'{today.isoformat()} {reason}，开始执行')
            last_note = ''
            state.mark_running(today, chains)
            started_at = _now()
            exit_code = EXIT_CONFIG_ERROR
            try:
                exit_code = run_plan_once(
                    run_config, today,
                    deadline_at=_round_deadline(run_config, window, now),
                )
            except Exception as e:  # 单轮异常不终止常驻进程
                log_line(f'本轮执行异常: {e}', level='ERROR')
            finally:
                state.mark_finished(today, chains, exit_code, started_at=started_at)

            if _shutdown_if_configured(run_config, exit_code):
                log_line('已安排关机，常驻调度退出')
                return exit_code

            if window is not None and not window.contains(datetime.datetime.now()):
                log_line(f'时间窗 {window_text} 已结束，本轮结束')

            _sleep(poll_seconds, stop_event)
    except KeyboardInterrupt:
        log_line('收到中断信号，常驻调度退出')
        return EXIT_OK
    finally:
        log_line(f'常驻调度进程退出 pid={os.getpid()}')
        try:
            if tray is not None:
                tray.stop()
        finally:
            lock.release()


def _sleep(seconds: int, stop_event: threading.Event | None = None) -> None:
    """可被 Ctrl+C 或托盘退出指令打断的休眠。"""
    deadline = time.time() + max(1, seconds)
    while time.time() < deadline:
        if stop_event is not None and stop_event.is_set():
            return
        time.sleep(min(1.0, max(0.05, deadline - time.time())))
