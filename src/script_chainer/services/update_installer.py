"""自动更新替换器：等界面进程退出后替换 exe / .runtime，再拉起程序。

单独做成一个模块并支持 ``--apply-update <job.json>`` 入口，原因是脚本式替换
（外部 shell）在部分机器上会被安全软件或作业对象拦掉，表现为「下载完成但
程序没有重启」。用同一个 exe 跑替换逻辑，不依赖外部解释器，行为可测试。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

from one_dragon.utils.log_utils import log

WAIT_PARENT_TIMEOUT = 180.0
MOVE_TIMEOUT = 60.0
REMOVE_TIMEOUT = 30.0
START_ATTEMPTS = 3


def _log_line(log_path: Path, message: str) -> None:
    """追加一行替换日志；日志失败不影响替换本身。"""
    try:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime('%Y-%m-%d %H:%M:%S')
        with log_path.open('a', encoding='utf-8') as fp:
            fp.write(f'{stamp} {message}\n')
    except OSError:
        pass


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil

        return psutil.pid_exists(pid)
    except Exception:
        return False


def _wait_parent_exit(pid: int, timeout: float) -> None:
    deadline = time.time() + timeout
    while _pid_alive(pid) and time.time() < deadline:
        time.sleep(0.5)


def _retry(action, timeout: float, interval: float = 0.5):
    """在超时时间内反复重试，直到成功或超时抛出最后一次异常。"""
    deadline = time.time() + timeout
    while True:
        try:
            return action()
        except OSError:
            if time.time() >= deadline:
                raise
            time.sleep(interval)


def _move(source: Path, target: Path, timeout: float = MOVE_TIMEOUT) -> None:
    """把 source 搬到 target，可重试且不会留下半成品。

    直接 ``shutil.move`` 有两个坑：目标目录已存在时它会把源搬进目标里形成
    ``.runtime.bak/.runtime`` 这种嵌套；rename 失败后它改用 copytree，复制到
    一半失败会在目标位置留下残骸，重试时因为「目标已存在」永远失败。真实
    环境里杀毒软件扫描会让 rename 短暂失败，于是安装目录最后只剩 .bak。
    这里先试同盘 rename（原子），失败则复制到 ``*.moving`` 临时名再改名。
    """
    source = Path(source)
    target = Path(target)

    def action() -> None:
        if not source.exists():
            if target.exists():
                return
            raise RuntimeError(f'源文件不存在：{source}')
        if target.exists():
            raise RuntimeError(f'目标已存在，无法替换：{target}')
        try:
            os.rename(source, target)
            return
        except OSError:
            pass

        tmp = target.with_name(f'{target.name}.moving')
        try:
            if tmp.exists():
                _remove(tmp, timeout=10.0)
            if source.is_dir():
                shutil.copytree(source, tmp)
            else:
                shutil.copy2(source, tmp)
            os.rename(tmp, target)
        except OSError:
            try:
                if tmp.exists():
                    _remove(tmp, timeout=5.0)
            except OSError:
                pass
            raise

        # 源已经完整复制过去了，删不掉只影响清理，不能因此判定替换失败
        try:
            _remove(source, timeout=10.0)
        except OSError:
            pass

    _retry(action, timeout)


def _remove(path: Path, timeout: float = REMOVE_TIMEOUT) -> None:
    def action() -> None:
        if path.is_dir():
            shutil.rmtree(path)
        elif path.exists():
            path.unlink()

    _retry(action, timeout)


def write_job(
    work_dir: Path,
    update_dir: Path,
    items: list[Path],
    exe_path: str,
    parent_pid: int | None = None,
) -> Path:
    """写出替换任务文件，供 ``--apply-update`` 读取。"""
    payload = {
        'parent_pid': os.getpid() if parent_pid is None else parent_pid,
        'work_dir': str(work_dir),
        'update_dir': str(update_dir),
        'exe': exe_path,
        'items': [
            {
                'source': str(item),
                'target': str(work_dir / item.name),
                'backup': str(work_dir / f'{item.name}.bak'),
            }
            for item in items
        ],
    }
    job_path = update_dir / 'apply_job.json'
    job_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding='utf-8')
    return job_path


def start_job(job_path: Path, exe_path: str) -> None:
    """用当前 exe 的 ``--apply-update`` 入口启动替换进程。"""
    flags = 0
    if sys.platform == 'win32':
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS
        flags |= getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000)
    try:
        subprocess.Popen(
            [exe_path, '--apply-update', str(job_path)],
            cwd=str(job_path.parent.parent.parent),
            creationflags=flags,
            close_fds=True,
        )
    except OSError:
        # job 不允许 breakaway 时去掉该标志重试
        flags = subprocess.CREATE_NO_WINDOW | subprocess.DETACHED_PROCESS if sys.platform == 'win32' else 0
        subprocess.Popen(
            [exe_path, '--apply-update', str(job_path)],
            cwd=str(job_path.parent.parent.parent),
            creationflags=flags,
            close_fds=True,
        )


def _start_app(exe_path: str, work_dir: Path, log_path: Path) -> bool:
    """启动主程序并确认它活着，失败时重试。"""
    flags = 0
    if sys.platform == 'win32':
        flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
    for attempt in range(1, START_ATTEMPTS + 1):
        try:
            process = subprocess.Popen(
                [exe_path], cwd=str(work_dir), creationflags=flags, close_fds=True,
            )
        except OSError as e:
            _log_line(log_path, f'启动程序失败（第{attempt}次）：{e}')
            time.sleep(2)
            continue
        time.sleep(3)
        if _pid_alive(process.pid):
            _log_line(log_path, f'程序已启动 pid={process.pid}（第{attempt}次）')
            return True
        _log_line(log_path, f'程序启动后退出，准备重试（第{attempt}次）')
        time.sleep(2)
    return False


def run_job(job_path: str | Path) -> int:
    """执行替换任务，返回进程退出码。"""
    job = json.loads(Path(job_path).read_text(encoding='utf-8'))
    work_dir = Path(job['work_dir'])
    update_dir = Path(job['update_dir'])
    exe_path = job['exe']
    items = job.get('items') or []
    log_path = work_dir / '.log' / 'apply_update.log'

    _log_line(log_path, '=== 开始应用更新 ===')
    _wait_parent_exit(int(job.get('parent_pid') or 0), WAIT_PARENT_TIMEOUT)
    _log_line(log_path, '界面进程已退出')
    time.sleep(1.0)

    missing = [item['source'] for item in items if not Path(item['source']).exists()]
    replaced = False
    moved: list[dict] = []
    if missing:
        _log_line(log_path, '更新包缺少文件：' + ', '.join(missing))
    else:
        try:
            for item in items:
                backup = Path(item['backup'])
                if backup.exists():
                    _remove(backup)
                target = Path(item['target'])
                if target.exists():
                    _move(target, backup)
                    moved.append(item)
                    _log_line(log_path, f'已备份 {target}')
            for item in items:
                _move(Path(item['source']), Path(item['target']))
                _log_line(log_path, f"已替换 {item['target']}")
            replaced = True
        except (OSError, RuntimeError) as e:
            _log_line(log_path, f'替换失败：{e}')

    if replaced:
        for item in items:
            backup = Path(item['backup'])
            try:
                if backup.exists():
                    _remove(backup)
            except OSError as e:
                _log_line(log_path, f'清理备份失败：{e}')
    else:
        for item in moved:
            try:
                target = Path(item['target'])
                backup = Path(item['backup'])
                if target.exists():
                    _remove(target)
                if backup.exists():
                    _move(backup, target)
                _log_line(log_path, f"已回滚 {item['target']}")
            except (OSError, RuntimeError) as e:
                _log_line(log_path, f'回滚失败：{e}')
        # 没进 moved 的项，备份位置可能留有复制残渣；原文件还在，直接清掉
        moved_ids = {id(item) for item in moved}
        for item in items:
            if id(item) in moved_ids:
                continue
            backup = Path(item['backup'])
            try:
                if backup.exists():
                    _remove(backup)
                    _log_line(log_path, f"清理残渣 {backup}")
            except OSError as e:
                _log_line(log_path, f'清理残渣失败：{e}')

    for legacy in ('OneDragon ScriptChainer Runner.exe', 'OneDragon ScriptChainer.exe'):
        legacy_path = work_dir / legacy
        try:
            if legacy_path.exists():
                legacy_path.unlink()
        except OSError:
            pass

    if not Path(exe_path).exists():
        for item in items:
            backup = Path(item['backup'])
            if backup.exists() and backup.suffix.lower() == '.exe':
                try:
                    _move(backup, Path(item['target']))
                    _log_line(log_path, '已从备份恢复主程序')
                except (OSError, RuntimeError) as e:
                    _log_line(log_path, f'恢复主程序失败：{e}')

    if replaced:
        try:
            _remove(update_dir)
        except OSError as e:
            _log_line(log_path, f'清理更新目录失败：{e}')

    time.sleep(2)
    if not _start_app(exe_path, work_dir, log_path):
        _log_line(log_path, '多次启动失败，请手动运行程序')
    _log_line(log_path, '=== 结束 ===')
    log.info('自动更新替换完成')
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print('用法：--apply-update <job.json>', file=sys.stderr)
        return 2
    return run_job(argv[1])
