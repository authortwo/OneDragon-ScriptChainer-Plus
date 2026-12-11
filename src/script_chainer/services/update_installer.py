"""自动更新替换器：等界面进程退出后替换 exe / .runtime，再拉起程序。

为什么要单独做成模块、还要先复制到临时目录再执行，踩过两次坑：

1. 脚本式替换（外部 shell）在真实环境里根本没被执行——下载完成后既没有
   替换也没有重启，日志一条都没有；
2. 改成同一个 exe 跑 ``--apply-update`` 后仍然失败：PyInstaller onedir 的
   进程是从安装目录的 ``.runtime`` 加载 DLL 的，运行中无法移动这个目录，
   替换只能回滚，安装目录最后只剩 ``.bak``。

所以现在的流程是：把 exe + ``.runtime`` 复制到临时目录，从那里启动替换进程，
安装目录的文件对它是自由的；替换完再拉起正式程序、清理临时目录与更新目录。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from one_dragon.utils.log_utils import log

WAIT_PARENT_TIMEOUT = 180.0
MOVE_TIMEOUT = 60.0
REMOVE_TIMEOUT = 30.0
START_ATTEMPTS = 3
RUNTIME_DIR_NAME = '.runtime'
BOOTSTRAP_PREFIX = 'odsc_update_bootstrap_'
STALE_BOOTSTRAP_SECONDS = 1800.0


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

        # 源已经完整复制过去了：先原子改名再删，避免就地 rmtree 被锁文件卡住
        # 而删掉一半（真实踩过：.runtime 被删残，程序起不来）
        try:
            stale = source.with_name(f'{source.name}.stale')
            if stale.exists():
                _remove(stale, timeout=5.0)
            os.rename(source, stale)
            _remove(stale, timeout=30.0)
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


def prepare_bootstrap(work_dir: Path, exe_path: str) -> Path:
    """把程序复制到临时目录，返回副本目录。

    安装目录的 ``.runtime`` 被正在运行的进程占用，任何从它加载起来的进程都
    搬不动它；副本从临时目录启动，安装目录的文件才是自由的。实测复制
    exe + .runtime 约 57MB / 3 秒，比更新本身还快。
    """
    exe = Path(exe_path)
    boot = Path(tempfile.gettempdir()) / f'{BOOTSTRAP_PREFIX}{os.getpid()}_{int(time.time())}'
    boot.mkdir(parents=True, exist_ok=True)
    shutil.copy2(exe, boot / exe.name)
    runtime = work_dir / RUNTIME_DIR_NAME
    if runtime.is_dir():
        shutil.copytree(runtime, boot / RUNTIME_DIR_NAME)
    return boot


def clean_stale_bootstrap(keep: Path | None = None, max_age: float = STALE_BOOTSTRAP_SECONDS) -> None:
    """清掉更新遗留的临时副本；删不掉就留着，不影响本次替换。

    替换进程自己删不掉正在使用的副本，所以由重启后的程序（或下次更新）
    来清；旧版本遗留的目录也会一并处理。
    """
    base = Path(tempfile.gettempdir())
    deadline = time.time() - max_age
    try:
        candidates = list(base.glob(f'{BOOTSTRAP_PREFIX}*'))
    except OSError:
        return
    for path in candidates:
        if keep is not None and path == keep:
            continue
        try:
            if path.stat().st_mtime > deadline:
                continue
            shutil.rmtree(path, ignore_errors=True)
        except OSError:
            pass


def _launch(exe_path: Path, job_path: Path, work_dir: Path) -> None:
    """启动替换进程，尽量脱离父进程的控制台与作业对象。"""
    args = [str(exe_path), '--apply-update', str(job_path)]
    if sys.platform == 'win32':
        breakaway = getattr(subprocess, 'CREATE_BREAKAWAY_FROM_JOB', 0x01000000)
        # 先带 breakaway，作业对象不允许时退回只隐藏窗口
        attempts = [subprocess.CREATE_NO_WINDOW | breakaway, subprocess.CREATE_NO_WINDOW]
    else:
        attempts = [0]
    last_error: OSError | None = None
    for flags in attempts:
        try:
            subprocess.Popen(args, cwd=str(work_dir), creationflags=flags, close_fds=True)
            return
        except OSError as e:
            last_error = e
    raise last_error if last_error is not None else OSError('启动替换进程失败')


def start_installer(
    work_dir: Path,
    update_dir: Path,
    items: list[Path],
    exe_path: str,
) -> Path:
    """写任务文件、准备临时副本并启动替换进程，返回任务文件路径。"""
    job_path = write_job(work_dir, update_dir, items, exe_path)
    boot = prepare_bootstrap(work_dir, exe_path)
    _launch(boot / Path(exe_path).name, job_path, work_dir)
    return job_path


def start_job(job_path: Path, exe_path: str) -> None:
    """直接用给定 exe 的 ``--apply-update`` 入口启动替换进程。"""
    _launch(Path(exe_path), job_path, job_path.parent.parent.parent)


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


def _own_bootstrap_dir() -> Path | None:
    """当前进程是不是从临时副本启动的，是则返回该目录。"""
    exe = Path(sys.executable)
    return exe.parent if exe.parent.name.startswith(BOOTSTRAP_PREFIX) else None


def run_job(job_path: str | Path) -> int:
    """执行替换任务，返回进程退出码。"""
    job = json.loads(Path(job_path).read_text(encoding='utf-8'))
    work_dir = Path(job['work_dir'])
    update_dir = Path(job['update_dir'])
    exe_path = job['exe']
    items = job.get('items') or []
    log_path = work_dir / '.log' / 'apply_update.log'
    boot_dir = _own_bootstrap_dir()

    _log_line(log_path, '=== 开始应用更新 ===')
    clean_stale_bootstrap(keep=boot_dir)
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
