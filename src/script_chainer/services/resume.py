"""失败重跑续跑：通用入口与适配器注册。

脚本配置的 ``resume`` 段声明用哪个适配器（``adapter``）以及工具相关的路径。
这里只管「声明解析 + 适配器查找」，具体工具怎么生成副本、怎么自检、怎么记账
由各自的适配器实现 —— 新增工具只需要再写一个适配器模块并注册进来。

适配器注册时可以带一份自述（``meta``），``adapters()`` 把它交给界面，
脚本「高级」页的续跑开关与细项输入框就是照着这份自述渲染的。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import run_verdict
from script_chainer.services.resume_ledger import ResumeLedger


@dataclass
class ResumePreparation:
    """启动前的准备结果。

    Attributes:
        error: 非空表示准备失败，按配置错误处理（重试也恢复不了）。
        nothing_to_run: 所有任务都已确认成功，不必启动工具。
        arguments: 覆盖脚本启动参数；None 表示沿用脚本配置里的参数。
        skipped: 本次跳过的任务名。
        notes: 给运行器打印的说明。
    """

    error: str = ''
    nothing_to_run: bool = False
    arguments: str | None = None
    skipped: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


class ResumeSession:
    """一次脚本运行的续跑会话。

    生命周期由运行器驱动：``prepare()`` → 启动 → 每秒 ``check()`` → 结束后
    ``finish()``。``finish()`` 必须能在任何路径下安全调用（包括异常与强杀），
    它负责把工具配置还原干净。
    """

    def prepare(self) -> ResumePreparation:
        raise NotImplementedError

    def check(self) -> run_verdict.ScriptOutcome | None:
        """运行中的自检；返回非空结果表示必须立刻终止本次运行。"""
        return None

    def finish(self) -> list[str]:
        """收尾：记账并还原工具配置，返回给运行器打印的说明。"""
        return []


AdapterFactory = Callable[[ScriptConfig, dict, ResumeLedger, str], ResumeSession]
_ADAPTERS: dict[str, AdapterFactory] = {}
_ADAPTER_META: dict[str, dict] = {}


def register(adapter: str, factory: AdapterFactory, meta: dict | None = None) -> None:
    """登记一个适配器；``adapter`` 就是规则集 ``resume.adapter`` 里写的名字。

    Args:
        adapter: 适配器 id，写进规则集与脚本配置的 ``resume.adapter``。
        factory: 会话工厂。
        meta: 给界面用的自述（见 :func:`adapters`）。不传就只登记工厂，
            界面下拉里不会出现这个适配器 —— 新写适配器时应当带上，
            否则用户只能在 yml 里手写 id。
    """
    key = str(adapter).strip()
    _ADAPTERS[key] = factory
    if meta is not None:
        _ADAPTER_META[key] = dict(meta)


_FIELD_TYPES = ('text', 'bool', 'int', 'list', 'map', 'pairs')
"""界面按这个类型渲染字段：
    text  单行文本（相对工具目录的路径）
    bool  开关
    int   整数，留空 = 用内置默认
    list  每行一项的字符串名单
    map   每行「名字: 值」
    pairs 每行「名字 = 词1, 词2」（任务名 → 多个证据词）
"""


def _field(item: dict) -> dict:
    """把自述里的一个字段整理成界面能直接渲染的形状。"""
    kind = str(item.get('type') or 'text').strip()
    if kind not in _FIELD_TYPES:
        kind = 'text'
    default = item.get('default', '')
    if kind == 'bool':
        default = default is not False and str(default) not in ('', '0', 'false', 'False')
    elif kind == 'int':
        try:
            default = int(default)
        except (TypeError, ValueError):
            default = 0
    elif kind == 'list':
        default = [str(x).strip() for x in (default or []) if str(x).strip()] \
            if isinstance(default, (list, tuple)) else []
    elif kind in ('map', 'pairs'):
        default = dict(default) if isinstance(default, dict) else {}
    else:
        default = str(default or '')
    out = {
        'key': str(item.get('key') or '').strip(),
        'label': str(item.get('label') or ''),
        'hint': str(item.get('hint') or ''),
        'type': kind,
        'default': default,
    }
    example = item.get('example')
    if example:
        out['example'] = example
    return out


def adapters() -> list[dict]:
    """列出登记了自述的适配器，供界面渲染开关与细项字段。

    每项：``id`` / ``name`` / ``short`` / ``desc`` / ``fields``（适配器自己的 resume 键），
    ``fields`` 里的元素是 ``key`` / ``label`` / ``hint`` / ``type`` / ``default``
    （见 :data:`_FIELD_TYPES`）。
    没写 ``meta`` 的适配器不列出——界面宁可让用户去改规则集，也不要摆一个下拉
    让用户选一个说不清用途的 id。
    """
    out: list[dict] = []
    for adapter_id in _ADAPTERS:
        meta = _ADAPTER_META.get(adapter_id)
        if not meta:
            continue
        out.append({
            'id': adapter_id,
            'name': str(meta.get('name') or adapter_id),
            'short': str(meta.get('short') or meta.get('name') or adapter_id),
            'desc': str(meta.get('desc') or ''),
            'fields': [
                _field(item)
                for item in (meta.get('fields') or [])
                if isinstance(item, dict) and str(item.get('key') or '').strip()
            ],
        })
    return out


def build_session(
    script_config: ScriptConfig,
    chain_name: str = '',
    ledger: ResumeLedger | None = None,
    on_warning: Callable[[str], None] | None = None,
) -> ResumeSession | None:
    """按脚本配置里的 ``resume`` 段创建会话。

    Args:
        script_config: 脚本配置。
        chain_name: 所属脚本链名。账本按链隔离，两条链用同一个工具配置名时
            不会互相跳过对方已确认成功的任务。
        ledger: 可选的账本实例，缺省用默认路径。
        on_warning: 适配器不可用时的提示回调。

    未启用或适配器未知时返回 None，运行器按原逻辑整条重跑。
    """
    spec = script_config.resume if isinstance(script_config.resume, dict) else {}
    if not spec or spec.get('enabled') is False:
        return None

    adapter = str(spec.get('adapter') or '').strip()
    factory = _ADAPTERS.get(adapter)
    if factory is None:
        if on_warning is not None:
            on_warning(
                f'脚本「{script_config.script_display_name}」声明的续跑适配器 '
                f'{adapter or "(空)"} 不可用，本次按原逻辑整条重跑'
            )
        return None
    return factory(
        script_config,
        spec,
        ledger if ledger is not None else ResumeLedger(),
        str(chain_name or ''),
    )


# 适配器在文件末尾导入并注册：放在这里才能避免与适配器模块互相 import 时拿到半成品
from script_chainer.services import resume_bettergi  # noqa: E402,F401
from script_chainer.services import resume_maa  # noqa: E402,F401
from script_chainer.services import resume_zzz  # noqa: E402,F401
