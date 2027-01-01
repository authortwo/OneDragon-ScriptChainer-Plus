"""从界面侧查询和停止后台进程（常驻调度、脚本链运行器）。"""
from __future__ import annotations

import json
import os
import time
from contextlib import suppress
from pathlib import Path

import psutil

from one_dragon.utils import os_utils
from script_chainer.services.single_instance import SingleInstanceLock

STOP_REQUEST_NAME = 'runner_stop.json'
"""界面「停止」写给脚本链运行器的停止请求文件，位于 `config/state` 下。

低权限界面无法直接结束提权运行的 runner，改为写请求文件由 runner 轮询后自行退出。
"""


def stop_request_path() -> Path:
    return Path(os_utils.get_path_under_work_dir('config', 'state')) / STOP_REQUEST_NAME


def write_stop_request(pid: int) -> bool:
    """原子写入指向指定 runner PID 的停止请求文件。"""
    path = stop_request_path()
    tmp = path.with_suffix(path.suffix + '.tmp')
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp.write_text(
            json.dumps({'pid': pid, 'requested_at': time.time()}, ensure_ascii=False),
            encoding='utf-8',
        )
        os.replace(tmp, path)
        return True
    except OSError:
        with suppress(OSError):
            tmp.unlink()
        return False


def holder_pid(name: str = 'chain_scheduler') -> int | None:
    """返回锁文件记录的活跃持有者 PID，自己不算。"""
    pid = SingleInstanceLock(name).holder_pid
    if pid is None or pid == os.getpid():
        return None
    return pid if psutil.pid_exists(pid) else None


def daemon_pid() -> int | None:
    """常驻调度进程 PID，未运行时返回 None。"""
    return holder_pid('chain_scheduler')


def runner_pid() -> int | None:
    """由控制台启动的脚本链进程 PID，未运行时返回 None。"""
    return holder_pid('chain_runner')


def stop_pid(pid: int | None) -> tuple[bool, str]:
    """请求结束指定进程；先温和终止，超时再强杀。"""
    if pid is None:
        return False, '进程未运行'
    try:
        process = psutil.Process(pid)
        process.terminate()
        try:
            process.wait(timeout=5)
        except psutil.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)
        return True, f'已结束进程 {pid}'
    except psutil.NoSuchProcess:
        return True, f'进程 {pid} 已退出'
    except (psutil.AccessDenied, psutil.Error, OSError) as e:
        return False, f'结束进程 {pid} 失败: {e}'


def stop_process_tree(pid: int | None) -> tuple[bool, str]:
    """结束指定进程及其子进程树；先温和终止，超时再强杀。"""
    if pid is None:
        return False, '进程未运行'
    try:
        process = psutil.Process(pid)
        children = process.children(recursive=True)
    except psutil.NoSuchProcess:
        return True, f'进程 {pid} 已退出'
    except (psutil.AccessDenied, psutil.Error, OSError) as e:
        return False, f'结束进程 {pid} 失败: {e}'

    targets = [*children, process]
    for target in targets:
        with suppress(psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error):
            target.terminate()
    if targets:
        with suppress(psutil.Error):
            _, alive = psutil.wait_procs(targets, timeout=5)
            for target in alive:
                with suppress(psutil.NoSuchProcess, psutil.AccessDenied, psutil.Error):
                    target.kill()
            if alive:
                with suppress(psutil.Error):
                    psutil.wait_procs(alive, timeout=5)

    try:
        still_running = process.is_running()
    except (psutil.NoSuchProcess, psutil.Error):
        still_running = False
    if still_running:
        return False, f'结束进程 {pid} 失败'
    return True, f'已结束进程 {pid}'


def request_runner_stop(pid: int | None, timeout: float = 8.0) -> tuple[bool, str]:
    """停止脚本链运行器。

    先写停止请求文件让 runner 自行退出（跨权限可用，且能带走当前脚本进程树），
    超时未退出（旧版 runner 未轮询或已卡死）再尝试直接结束其进程树。
    """
    if pid is None:
        return False, '脚本链未运行'
    try:
        process = psutil.Process(pid)
    except psutil.NoSuchProcess:
        return True, f'进程 {pid} 已退出'
    except (psutil.AccessDenied, psutil.Error, OSError) as e:
        return False, f'结束进程 {pid} 失败: {e}'

    if write_stop_request(pid):
        try:
            process.wait(timeout=timeout)
            return True, f'已结束进程 {pid}'
        except psutil.TimeoutExpired:
            pass
        except psutil.NoSuchProcess:
            return True, f'进程 {pid} 已退出'
        except (psutil.AccessDenied, psutil.Error, OSError):
            pass

    return stop_process_tree(pid)


def stop_daemon() -> tuple[bool, str]:
    """停止常驻调度。"""
    pid = daemon_pid()
    if pid is None:
        return False, '常驻调度未运行'
    stopped, message = stop_pid(pid)
    return stopped, f'停止常驻调度：{message}'


def stop_runner() -> tuple[bool, str]:
    """停止正在运行的脚本链（含提权运行的 runner）。"""
    pid = runner_pid()
    if pid is None:
        return False, '没有由控制台启动的运行实例'
    stopped, message = request_runner_stop(pid)
    return stopped, f'停止脚本链：{message}'
