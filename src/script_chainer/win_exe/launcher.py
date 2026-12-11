import argparse
import ctypes
import os
import sys

import pyuac

from one_dragon.launcher.exe_launcher import ExeLauncher
from one_dragon.utils import os_utils
from one_dragon.version import __version__

EXIT_ELEVATION_FAILED = 6
"""提权失败：用户取消 UAC 确认或系统拒绝，管理员进程未启动。"""


class ScriptChainerLauncher(ExeLauncher):
    """
    千机链统一启动器
    合并 GUI 编辑器和脚本运行器为一个入口:
    - 无参数: 启动 GUI 配置编辑器
    - --onedragon: 运行脚本链
    - --chain: 指定脚本链名称（仅 --onedragon 模式）
    - --daemon: 内置常驻调度，按周计划在时间窗内每天触发
    - --plan: 按今日周计划执行一次
    - --autostart on|off: 开启/关闭随系统登录自启常驻调度
    - --register-runner-task on|off: 注册/删除「以最高权限运行脚本链」计划任务
    - --elevated-runner: 内部参数，由上述计划任务调用，执行 daemon 写入的请求
    - --replay <日志>: 离线回放历史日志，用同一套规则重新判定
    """

    def __init__(self):
        ExeLauncher.__init__(
            self,
            description="一条龙 千机链",
            version=__version__,
        )

    def add_custom_arguments(self, parser: argparse.ArgumentParser) -> None:
        """添加自定义参数"""
        ExeLauncher.add_custom_arguments(self, parser)
        parser.add_argument(
            "--chain",
            type=str,
            default="01",
            help="脚本链名称（仅 --onedragon 模式使用，默认: 01）",
        )
        parser.add_argument(
            "--debug-index",
            type=int,
            default=None,
            help="仅调试指定下标脚本，并按挂靠关系一并编排（禁用项仍会跳过）",
        )
        parser.add_argument(
            "--daemon",
            action="store_true",
            help="内置常驻调度：按 config/run.yml 的周计划与时间窗每天自动运行",
        )
        parser.add_argument(
            "--plan",
            action="store_true",
            help="按今日周计划执行一次后退出（适合手动补跑或外部触发）",
        )
        parser.add_argument(
            "--run-now",
            action="store_true",
            help="立即按今日周计划补跑一次：忽略时间窗与每日一次，不关机（等价外挂 Run-Now.bat）",
        )
        parser.add_argument(
            "--wait",
            action="store_true",
            help="已有运行实例在运行时，等待其退出后接管",
        )
        parser.add_argument(
            "--fail-fast",
            action="store_true",
            help="已有运行实例在运行时立即退出，并打印持有者 PID（退出码 5）",
        )
        parser.add_argument(
            "--autostart",
            choices=("on", "off"),
            default=None,
            help="开启/关闭随系统登录自动启动常驻调度，并写入 config/run.yml",
        )
        parser.add_argument(
            "--register-runner-task",
            choices=("on", "off"),
            default=None,
            help="注册/删除「以最高权限运行脚本链」计划任务（注册需要一次管理员授权）",
        )
        parser.add_argument(
            "--elevated-runner",
            action="store_true",
            help="内部参数：由计划任务调用，执行常驻调度写入的脚本链请求",
        )
        parser.add_argument(
            "--no-elevate",
            action="store_true",
            help="内部参数：已由常驻调度决定运行级别，不再自行申请管理员权限",
        )
        parser.add_argument(
            "--deadline-at",
            type=float,
            default=None,
            help="全局截止时间戳（秒），由常驻调度传入",
        )
        parser.add_argument(
            "--report-json",
            type=str,
            default=None,
            help="运行报告 JSON 输出路径",
        )
        parser.add_argument(
            "--report-text",
            type=str,
            default=None,
            help="运行报告文本输出路径",
        )
        parser.add_argument(
            "--replay",
            type=str,
            default=None,
            help="离线回放历史日志，用同一套规则重新判定（配合 --chain / --debug-index）",
        )
        parser.add_argument(
            "--apply-update",
            type=str,
            default=None,
            help="内部参数：执行自动更新替换任务（job.json 路径）",
        )

    @staticmethod
    def _detach_console() -> None:
        """彻底脱离控制台，避免 GUI / 常驻调度在任务栏留下终端窗口。

        Windows 11 默认用 Windows Terminal 承载控制台，只隐藏 conhost 窗口时，
        终端宿主仍会留在任务栏；关闭它会让整个进程退出。FreeConsole 会直接
        断开控制台连接，使空的终端标签自动关闭。输出改写到 devnull，避免
        后续 print 因句柄失效报错。
        """
        if sys.platform != 'win32':
            return
        try:
            devnull = open(os.devnull, 'w', encoding='utf-8')
            sys.stdout = devnull
            sys.stderr = devnull
            sys.__stdout__ = devnull
            sys.__stderr__ = devnull
            ctypes.windll.kernel32.FreeConsole()
        except Exception as e:
            print(f'脱离控制台失败：{e}', file=sys.stderr)

    @staticmethod
    def _elevated_command() -> list[str]:
        """构造提权后重新执行的命令行。

        提权由 ShellExecuteEx 拉起，新进程不继承 PYTHONPATH 与工作目录，
        因此源码模式改用 `-c` 引导：显式把 src 加入 `sys.path` 并还原参数，
        避免提权后因找不到模块而直接退出。
        """
        if getattr(sys, 'frozen', False):
            return [sys.executable, *sys.argv[1:]]

        src_dir = os_utils.get_path_under_work_dir('src')
        bootstrap = (
            'import sys;'
            f'sys.path.insert(0, {src_dir!r});'
            f'sys.argv = {list(sys.argv)!r};'
            'from script_chainer.win_exe.launcher import main;'
            'main()'
        )
        return [sys.executable, '-c', bootstrap]

    def elevate(self, wait: bool) -> None:
        """以管理员权限重新执行当前命令行。

        Args:
            wait: 是否等待提权后的进程结束并沿用其退出码；一次性任务必须等待，
                否则父进程会在结果未知时就报成功。
        """
        try:
            exit_code = pyuac.runAsAdmin(self._elevated_command(), wait=wait)
        except Exception as e:
            print(f'错误：申请管理员权限失败（UAC 确认可能被取消）：{e}')
            sys.exit(EXIT_ELEVATION_FAILED)

        if not wait:
            sys.exit(0)
        sys.exit(exit_code if exit_code is not None else EXIT_ELEVATION_FAILED)

    def run_gui_mode(self) -> None:
        """启动新版 Web GUI（FastAPI + React + pywebview）。"""
        self._detach_console()

        from script_chainer.webui.app import run_webui
        sys.exit(run_webui())

    def run_onedragon_mode(self, launch_args) -> None:
        """运行脚本链"""
        from script_chainer.win_exe.script_runner import run_chain

        # 从 launch_args 和 self.args 中提取参数
        chain_name = self.args.chain if self.args else "01"
        shutdown_delay = self.args.shutdown if self.args and self.args.shutdown else 0
        debug_index = self.args.debug_index if self.args else None

        exit_code = run_chain(
            chain_name=chain_name,
            shutdown_delay=shutdown_delay,
            debug_index=debug_index,
            deadline_at=self.args.deadline_at if self.args else None,
            report_json=self.args.report_json if self.args else None,
            report_text=self.args.report_text if self.args else None,
            wait=self.args.wait if self.args else False,
            fail_fast=self.args.fail_fast if self.args else False,
        )
        sys.exit(exit_code)

    def run_replay_mode(self) -> None:
        """离线回放历史日志，不进入 GUI。"""
        from script_chainer.win_exe.script_runner import run_replay

        sys.exit(run_replay(
            self.args.replay,
            chain=self.args.chain or '',
            script_index=self.args.debug_index,
        ))

    def apply_autostart_setting(self, value: str) -> None:
        """按命令行参数开启/关闭开机自启，并同步回配置。"""
        from script_chainer.config.run_config import RunConfig
        from script_chainer.services.autostart import sync_autostart

        enabled = value == "on"
        run_config = RunConfig()
        run_config.autostart_enabled = enabled

        error = sync_autostart(enabled)
        if error is not None:
            print(f"错误：{error}")
            sys.exit(1)

        state_text = "开启" if enabled else "关闭"
        print(f"开机自启已{state_text}（config/run.yml: autostart_enabled: {enabled}）")
        if enabled:
            print("提示：常驻调度以当前用户权限运行，开机自启无需 UAC 确认")
        sys.exit(0)

    def apply_runner_task_setting(self, value: str) -> None:
        """注册/删除「以最高权限运行脚本链」的计划任务。

        注册 HighestAvailable 任务需要管理员权限，所以首次会弹一次 UAC；
        之后由常驻调度触发时不再弹窗，脚本链始终以管理员权限运行。
        """
        from script_chainer.services.elevated_runner import (
            register_task,
            task_registered,
            unregister_task,
        )

        if sys.platform != 'win32':
            print("错误：计划任务提权仅支持 Windows")
            sys.exit(1)

        if value == 'off':
            error = unregister_task()
            if error is not None:
                print(f"错误：{error}")
                sys.exit(1)
            print("已删除计划任务，脚本链将以普通权限运行")
            sys.exit(0)

        if task_registered():
            print("计划任务已存在，无需重复注册")
            sys.exit(0)

        if not pyuac.isUserAdmin():
            # 提权后重新执行本命令，子进程会走到下面的注册分支
            self.elevate(wait=True)

        error = register_task()
        if error is not None:
            print(f"错误：{error}")
            sys.exit(1)
        print("已注册计划任务：脚本链将以管理员权限运行，后续触发不再弹 UAC")
        sys.exit(0)

    def main(self, args) -> None:
        """执行主要逻辑，常驻调度与计划模式不进入 GUI 分支。"""
        apply_update = getattr(args, 'apply_update', None)
        if isinstance(apply_update, str) and apply_update:
            from script_chainer.services.update_installer import main as apply_update_main

            self._detach_console()
            sys.exit(apply_update_main(['--apply-update', apply_update]))

        if args.version:
            self.show_version()

        if args.autostart is not None:
            self.apply_autostart_setting(args.autostart)

        if args.register_runner_task is not None:
            self.apply_runner_task_setting(args.register_runner_task)

        if args.elevated_runner:
            # 计划任务拉起本进程执行脚本链：先脱离控制台，避免任务窗口闪现
            self._detach_console()
            from script_chainer.services.elevated_runner import execute_pending_request
            sys.exit(execute_pending_request())

        if args.replay is not None:
            self.run_replay_mode()

        if not args.onedragon and args.shutdown:
            print("错误：参数 --shutdown 只能在指定 --onedragon 时使用")
            sys.exit(1)

        # 无人值守优先：GUI、常驻调度、脚本链默认都在当前用户权限下运行，
        # 开机自启全程不弹 UAC。仅当 run.yml 显式开启 elevate_scripts 时，
        # 脚本链子进程才申请管理员权限（用于游戏被手动设为管理员运行的场景）。
        elevate_scripts = False
        if args.onedragon:
            from script_chainer.config.run_config import RunConfig
            elevate_scripts = RunConfig().elevate_scripts

        if args.onedragon and elevate_scripts and not args.no_elevate \
                and not pyuac.isUserAdmin():
            # UAC 被取消时 ShellExecuteEx 会同步抛错，统一转为退出码 6，
            # 避免父进程在什么都没启动的情况下报成功。
            # one_shot 必须等待，子进程的真实退出码才能传回常驻调度。
            self.elevate(wait=True)

        if args.daemon or args.plan or args.run_now:
            from script_chainer.win_exe.scheduler_daemon import run_daemon, run_plan_cli

            if args.daemon:
                # 常驻调度由开机自启拉起时自带控制台；先隐藏，否则关闭控制台会
                # 直接终止 daemon，连带托盘一起消失。
                self._detach_console()
                sys.exit(run_daemon(wait=args.wait, fail_fast=args.fail_fast))
            sys.exit(run_plan_cli(
                ignore_window=args.run_now,
                ignore_once_per_day=args.run_now,
            ))

        if args.onedragon:
            launch_args = self.build_launch_args(args)
            self.run_onedragon_mode(launch_args)
        else:
            self.run_gui_mode()


def main():
    launcher = ScriptChainerLauncher()
    launcher.run()


if __name__ == "__main__":
    main()
