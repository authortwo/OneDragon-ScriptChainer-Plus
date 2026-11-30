from __future__ import annotations

import os
import sys
from one_dragon.utils.os_utils import get_path_under_work_dir


def build_launcher_argv(*extra_args: str) -> tuple[list[str], str | None]:
    """构造 launcher 的启动命令，附加参数原样拼接。

    Returns:
        启动命令及其工作目录；工作目录为 None 表示沿用当前目录。
    """
    if getattr(sys, 'frozen', False):
        return [sys.executable, *extra_args], os.path.dirname(sys.executable) or None
    work_dir = get_path_under_work_dir("src")
    return [sys.executable, '-m', 'script_chainer.win_exe.launcher', *extra_args], work_dir


def build_runner_command(
    chain_name: str,
    script_index: int | None = None,
    deadline_at: float | None = None,
    report_json: str | None = None,
    report_text: str | None = None,
    no_elevate: bool = False,
) -> tuple[list[str], str | None]:
    """构造 runner 启动命令。

    Args:
        chain_name: 脚本链名称。
        script_index: 调试脚本下标，None 表示运行整个脚本链。
        deadline_at: 全局截止时间戳（秒），由常驻调度传入，None 表示由 runner 自行计算。
        report_json: 运行报告 JSON 输出路径，None 表示写入默认位置。
        report_text: 运行报告文本输出路径，None 表示写入默认位置。
        no_elevate: 是否禁止 runner 自行提权。常驻调度已经通过计划任务或
            普通权限决定了运行级别，子进程再弹 UAC 会卡住无人值守流程。

    Returns:
        启动命令及其工作目录。
    """
    common_args = ["--onedragon", "--chain", chain_name]
    if script_index is not None:
        common_args.extend(["--debug-index", str(script_index)])
    if deadline_at is not None:
        common_args.extend(["--deadline-at", str(int(deadline_at))])
    if report_json is not None:
        common_args.extend(["--report-json", report_json])
    if report_text is not None:
        common_args.extend(["--report-text", report_text])
    if no_elevate:
        common_args.append("--no-elevate")

    return build_launcher_argv(*common_args)


def build_gui_argv() -> tuple[list[str], str | None]:
    """构造打开界面的启动命令（无参数即进入 GUI 模式）。

    Returns:
        启动命令及其工作目录；托盘的「打开界面」菜单项用它拉起界面进程。
    """
    return build_launcher_argv()
