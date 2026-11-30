"""通过计划任务以最高权限运行脚本链。

常驻调度（daemon）必须保持标准权限：开机自启由注册表 Run 项拉起，若以管理员
权限运行，托盘图标会落在高完整性进程里，无法稳定显示在资源管理器的通知区。
但 MAA 的 Win32 控制器等脚本要求高完整性级别，否则报「此控制器需要管理员权限运行」。

折中方案是把脚本链交给一个预先注册的「以最高权限运行」计划任务：

1. 注册任务时需要一次 UAC（任务以 HighestAvailable 运行），此后
   `IRegisteredTask.Run()` 触发不再弹窗；
2. daemon 把本次要执行的 runner 命令写入 `config/state/runner_request.json`；
3. 计划任务拉起 `exe --elevated-runner`，它读取请求、执行 runner、把退出码
   写入 `config/state/runner_result.json`；
4. daemon 轮询结果文件，拿到与本次 run_id 匹配的退出码。

这样 daemon 与托盘保持标准权限，脚本链又能拿到管理员权限，全程无需人工确认。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Callable

from one_dragon.utils import os_utils
from script_chainer.utils.runner_utils import build_launcher_argv

TASK_NAME = 'OneDragon-ScriptChainer-Runner'
"""计划任务名称。注册一次后长期复用。"""

TASK_DESCRIPTION = 'OneDragon ScriptChainer：以最高权限运行脚本链（由常驻调度触发）'

REQUEST_NAME = 'runner_request.json'
"""本次运行请求，位于 `config/state` 下，由 daemon 写入。"""

RESULT_NAME = 'runner_result.json'
"""任务回写的执行结果，位于 `config/state` 下。"""

EXIT_RUN_FAILED = 1
"""计划任务未能启动或未回写结果时的退出码，与脚本链失败保持一致。"""

ELEVATED_RUNNER_FLAG = '--elevated-runner'
ELEVATED_REGISTER_FLAG = '--register-runner-task'

# Task Scheduler COM 常量
_TASK_LOGON_INTERACTIVE_TOKEN = 3
_TASK_RUNLEVEL_HIGHEST = 1
_TASK_CREATE_OR_UPDATE = 6
_TASK_INSTANCES_QUEUE = 1
_TASK_STATE_RUNNING = 4
_TASK_STATE_READY = 3

_RESULT_POLL_SECONDS = 1.0
"""轮询结果文件的间隔。"""

_TASK_STATE_CHECK_SECONDS = 5.0
"""查询任务状态的间隔，用于识别「任务没起来」或「起来后没回写结果」。"""

_START_GRACE_SECONDS = 20.0
"""触发后允许任务处于 Ready 的最长时间，超时视为未启动。"""

_FINISH_GRACE_SECONDS = 15.0
"""任务结束但结果文件缺失时的容忍时间，超时视为结果丢失。"""

LogFunc = Callable[[str, str], None] | None


# --------------------------------------------------------------------------- #
# 路径
# --------------------------------------------------------------------------- #
def _state_dir() -> Path:
    path = Path(os_utils.get_path_under_work_dir('config', 'state'))
    path.mkdir(parents=True, exist_ok=True)
    return path


def request_path() -> Path:
    return _state_dir() / REQUEST_NAME


def result_path() -> Path:
    return _state_dir() / RESULT_NAME


# --------------------------------------------------------------------------- #
# JSON 读写：先写临时文件再替换，避免 daemon 读到半个文件
# --------------------------------------------------------------------------- #
def _write_json(path: Path, payload: dict) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(payload, f, ensure_ascii=False)
    os.replace(tmp, path)


def _read_json(path: Path) -> dict | None:
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _log(message: str, level: str = 'INFO', log: LogFunc = None) -> None:
    if log is not None:
        log(message, level)


# --------------------------------------------------------------------------- #
# 计划任务定义
# --------------------------------------------------------------------------- #
def build_task_action() -> tuple[str, str, str | None]:
    """计划任务要执行的动作。

    Returns:
        (程序路径, 命令行参数, 工作目录)
    """
    argv, work_dir = build_launcher_argv(ELEVATED_RUNNER_FLAG)
    program = argv[0]
    arguments = ' '.join(_quote_arg(item) for item in argv[1:])
    return program, arguments, work_dir


def _quote_arg(value: str) -> str:
    """按 Windows 命令行规则加引号。"""
    if value and not any(ch in value for ch in ' \t"'):
        return value
    escaped = value.replace('"', '\\"')
    return f'"{escaped}"'


def _current_user_sid() -> str:
    """当前登录用户的 SID。用 SID 而不是账户名，避免改名后任务失效。"""
    import win32api
    import win32security

    token = win32security.OpenProcessToken(
        win32api.GetCurrentProcess(), win32security.TOKEN_QUERY,
    )
    try:
        sid, _ = win32security.GetTokenInformation(token, win32security.TokenUser)
        return win32security.ConvertSidToStringSid(sid)
    finally:
        try:
            token.Close()
        except Exception:
            pass


def _com_error_text(error: Exception) -> str:
    """把 COM 异常转成可读文本，常见的失败给出中文提示。"""
    args = getattr(error, 'args', ())
    code: int | None = None
    # pywintypes.com_error: (hresult, text, excepinfo, argerr)，真正的错误码在 excepinfo[5]
    if len(args) >= 3 and isinstance(args[2], tuple) and len(args[2]) > 5:
        inner = args[2][5]
        if isinstance(inner, int):
            code = inner
    if code is None and args and isinstance(args[0], int):
        code = args[0]
    if code is None:
        return str(error)

    code &= 0xFFFFFFFF
    hint = {
        0x80070005: '需要管理员权限',
        0x8007000D: '任务数据无效',
        0x80041315: '任务计划程序服务未运行',
        0x8004131F: '同名任务已存在',
    }.get(code)
    text = f'0x{code:08X}'
    return f'{hint}（{text}）' if hint else text


def _task_folder():
    """连接到任务计划程序服务，返回 (service, root folder)。"""
    import win32com.client

    service = win32com.client.Dispatch('Schedule.Service')
    service.Connect()
    return service, service.GetFolder('\\')


def task_state() -> int | None:
    """任务当前状态；任务不存在或查询失败返回 None。"""
    if sys.platform != 'win32':
        return None
    try:
        _, root = _task_folder()
        return int(root.GetTask(TASK_NAME).State)
    except Exception:
        return None


def task_registered() -> bool:
    """计划任务是否已注册。"""
    if sys.platform != 'win32':
        return False
    try:
        _, root = _task_folder()
        root.GetTask(TASK_NAME)
        return True
    except Exception:
        return False


def task_run_level() -> int | None:
    """任务的运行级别；1 表示最高权限。用于确认注册结果。"""
    if sys.platform != 'win32':
        return None
    try:
        _, root = _task_folder()
        return int(root.GetTask(TASK_NAME).Definition.Principal.RunLevel)
    except Exception:
        return None


def register_task() -> str | None:
    """注册（或更新）提权计划任务。需要管理员权限。

    Returns:
        None 表示成功；否则返回错误说明。
    """
    if sys.platform != 'win32':
        return '仅 Windows 支持计划任务提权'
    try:
        service, root = _task_folder()
        definition = service.NewTask(0)
        definition.RegistrationInfo.Description = TASK_DESCRIPTION

        sid = _current_user_sid()
        definition.Principal.UserId = sid
        # 必须是「仅在用户登录时运行」，否则拿不到交互桌面，无法操作游戏窗口
        definition.Principal.LogonType = _TASK_LOGON_INTERACTIVE_TOKEN
        definition.Principal.RunLevel = _TASK_RUNLEVEL_HIGHEST

        settings = definition.Settings
        settings.ExecutionTimeLimit = 'PT0S'  # 不限时长，脚本链可能跑几小时
        settings.DisallowStartIfOnBatteries = False
        settings.StopIfGoingOnBatteries = False
        settings.StartWhenAvailable = False
        settings.AllowHardTerminate = True
        settings.MultipleInstances = _TASK_INSTANCES_QUEUE
        settings.IdleSettings.StopOnIdleEnd = False
        settings.IdleSettings.RestartOnIdle = False
        # 隐藏任务窗口：控制台程序由计划任务拉起时不弹黑框
        settings.Hidden = True

        program, arguments, work_dir = build_task_action()
        action = definition.Actions.Create(0)
        action.Path = program
        action.Arguments = arguments
        if work_dir:
            action.WorkingDirectory = work_dir

        root.RegisterTaskDefinition(
            TASK_NAME,
            definition,
            _TASK_CREATE_OR_UPDATE,
            sid,
            None,
            _TASK_LOGON_INTERACTIVE_TOKEN,
        )
    except Exception as e:
        return f'注册计划任务失败：{_com_error_text(e)}'
    return None


def unregister_task() -> str | None:
    """删除计划任务，不存在时忽略。"""
    if sys.platform != 'win32':
        return None
    if not task_registered():
        return None
    try:
        _, root = _task_folder()
        root.DeleteTask(TASK_NAME, 0)
    except Exception as e:
        return f'删除计划任务失败：{_com_error_text(e)}'
    return None


def _start_task(log: LogFunc = None) -> bool:
    """触发计划任务，立即返回。"""
    try:
        _, root = _task_folder()
        root.GetTask(TASK_NAME).Run('')
        return True
    except Exception as e:
        _log(f'触发计划任务失败：{_com_error_text(e)}', 'ERROR', log)
        return False


def _wait_result(run_id: str, log: LogFunc = None) -> dict:
    """等待与 run_id 匹配的结果。

    Returns:
        结果字典；异常情况返回带 `error` 与失败退出码的字典，保证调用方不会重复执行。
    """
    begin = time.time()
    started = False
    finished_at: float | None = None
    last_check = 0.0

    while True:
        data = _read_json(result_path())
        if data is not None and data.get('run_id') == run_id:
            return data

        now = time.time()
        if now - last_check >= _TASK_STATE_CHECK_SECONDS:
            last_check = now
            state = task_state()
            if state == _TASK_STATE_RUNNING:
                started = True
                finished_at = None
            elif state == _TASK_STATE_READY:
                if not started:
                    if now - begin > _START_GRACE_SECONDS:
                        _log('计划任务未启动（可能缺少管理员授权或任务被禁用）', 'ERROR', log)
                        return {'run_id': run_id, 'exit_code': EXIT_RUN_FAILED,
                                'error': 'task not started'}
                elif finished_at is None:
                    finished_at = now
                elif now - finished_at > _FINISH_GRACE_SECONDS:
                    _log('计划任务已结束但未回写结果', 'ERROR', log)
                    return {'run_id': run_id, 'exit_code': EXIT_RUN_FAILED,
                            'error': 'result missing'}
        time.sleep(_RESULT_POLL_SECONDS)


def run_via_task(argv: list[str], cwd: str | None = None, log: LogFunc = None) -> int | None:
    """把 runner 命令交给计划任务执行，并等待退出码。

    Args:
        argv: runner 启动命令（含可执行文件）。
        cwd: runner 工作目录。
        log: 日志回调 (message, level)。

    Returns:
        退出码；None 表示无法通过计划任务执行，调用方应回退为直接启动。
    """
    if sys.platform != 'win32' or not task_registered():
        return None

    run_id = uuid.uuid4().hex
    try:
        _write_json(request_path(), {
            'run_id': run_id,
            'argv': list(argv),
            'cwd': cwd,
            'created_at': time.time(),
        })
    except OSError as e:
        _log(f'写入计划任务请求失败：{e}', 'ERROR', log)
        return None

    # 旧的 result 即使存在也带不同的 run_id，会被忽略；这里顺手清掉避免误判
    try:
        result_path().unlink()
    except OSError:
        pass

    if not _start_task(log):
        return None

    data = _wait_result(run_id, log)
    code = data.get('exit_code')
    return int(code) if isinstance(code, int) else EXIT_RUN_FAILED


def ensure_task_registered(log: LogFunc = None) -> str | None:
    """确保提权计划任务已注册。

    未注册时拉起 launcher 的注册子命令，由它申请一次管理员权限完成注册。
    用户在 UAC 弹窗点「否」时不会抛异常，只返回提示文本。

    Returns:
        None 表示任务已就绪；否则返回错误说明。
    """
    if sys.platform != 'win32':
        return '仅 Windows 支持计划任务提权'
    if task_registered():
        return None

    argv, work_dir = build_launcher_argv(ELEVATED_REGISTER_FLAG, 'on')
    flags = getattr(subprocess, 'CREATE_NO_WINDOW', 0)
    try:
        completed = subprocess.run(
            argv, cwd=work_dir, check=False, creationflags=flags, timeout=180,
        )
    except subprocess.TimeoutExpired:
        return '注册计划任务超时：请确认 UAC 弹窗后重试'
    except OSError as e:
        return f'注册计划任务失败：{e}'

    if completed.returncode != 0 or not task_registered():
        return '注册计划任务未完成（可能取消了 UAC 授权），脚本链将以普通权限运行'
    return None


def probe_elevated(log: LogFunc = None) -> bool | None:
    """空跑一次计划任务，确认它可用并且确实拿到了管理员权限。

    Returns:
        True/False 表示是否提权成功；None 表示无法判定（任务不存在或未启动）。
    """
    if sys.platform != 'win32' or not task_registered():
        return None

    run_id = uuid.uuid4().hex
    try:
        _write_json(request_path(), {'run_id': run_id, 'probe': True})
    except OSError as e:
        _log(f'写入计划任务请求失败：{e}', 'ERROR', log)
        return None
    # 结果文件可能不存在，删除失败属正常情况
    try:
        result_path().unlink()
    except OSError:
        pass

    if not _start_task(log):
        return None

    data = _wait_result(run_id, log)
    admin = data.get('admin')
    if isinstance(admin, bool):
        return admin
    return None


# --------------------------------------------------------------------------- #
# 计划任务内执行：由 `--elevated-runner` 调用
# --------------------------------------------------------------------------- #
def execute_pending_request() -> int:
    """读取请求并执行 runner，结果写回 `runner_result.json`。

    Returns:
        本次 runner 的退出码（探针模式返回 0）。
    """
    request = _read_json(request_path()) or {}
    run_id = str(request.get('run_id') or '')

    if request.get('probe'):
        admin = False
        try:
            import pyuac
            admin = bool(pyuac.isUserAdmin())
        except Exception:
            admin = False
        _safe_write_result({'run_id': run_id, 'exit_code': 0, 'admin': admin})
        return 0

    argv = request.get('argv')
    if not isinstance(argv, list) or not argv:
        _safe_write_result({
            'run_id': run_id, 'exit_code': EXIT_RUN_FAILED, 'error': '请求缺少运行命令',
        })
        return EXIT_RUN_FAILED

    cwd = request.get('cwd') or None
    command = [str(item) for item in argv]
    # 计划任务没有控制台，子进程用 CREATE_NO_WINDOW 启动并把输出重定向到文件，
    # 既不会弹黑框，也保留 runner 的控制台输出便于排查。
    output = None
    try:
        output = open(_state_dir() / 'runner_elevated.log', 'ab')
        completed = subprocess.run(
            command,
            cwd=cwd,
            check=False,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0),
            stdout=output,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
        )
        code = int(completed.returncode)
    except Exception as e:
        _safe_write_result({'run_id': run_id, 'exit_code': EXIT_RUN_FAILED, 'error': str(e)})
        return EXIT_RUN_FAILED
    finally:
        if output is not None:
            try:
                output.close()
            except OSError:
                pass

    _safe_write_result({'run_id': run_id, 'exit_code': code})
    return code


def _safe_write_result(payload: dict) -> None:
    try:
        _write_json(result_path(), payload)
    except OSError:
        pass
