"""从界面侧查询和停止后台进程（常驻调度、脚本链运行器）。"""
from __future__ import annotations

import os

import psutil

from script_chainer.services.single_instance import SingleInstanceLock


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


def stop_daemon() -> tuple[bool, str]:
    """停止常驻调度。"""
    pid = daemon_pid()
    if pid is None:
        return False, '常驻调度未运行'
    stopped, message = stop_pid(pid)
    return stopped, f'停止常驻调度：{message}'


def stop_runner() -> tuple[bool, str]:
    """停止由控制台启动的脚本链。"""
    pid = runner_pid()
    if pid is None:
        return False, '没有由控制台启动的运行实例'
    stopped, message = stop_pid(pid)
    return stopped, f'停止脚本链：{message}'
