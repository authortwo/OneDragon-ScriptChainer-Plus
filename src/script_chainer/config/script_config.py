from contextlib import suppress
from dataclasses import asdict, dataclass, field, fields
from enum import Enum
from pathlib import Path, PureWindowsPath

from one_dragon.base.config.config_item import ConfigItem, get_config_item_from_enum
from one_dragon.base.config.yaml_config import YamlConfig
from script_chainer.utils.process_name_utils import (
    normalize_process_name,
    normalize_process_names,
    process_name_equals,
)

def _positive_int(value: object, default: int) -> int:
    """将配置值规整为正整数，非法或 <=0 时回落到默认值。"""
    try:
        result = int(value)
    except (TypeError, ValueError):
        return default
    return result if result > 0 else default


DEFAULT_NO_LOG_TIMEOUT_SECONDS = 300
"""无日志输出超时的默认判定时长（秒）。

该保护不允许关闭：配置为 0 或负数时统一回落为本默认值，
避免脚本静默卡死时一直等到 run_timeout_seconds 才结束。
"""


class CheckDoneMethods(Enum):

    GAME_CLOSED = ConfigItem(label='游戏被关闭', value='game_closed', desc='游戏被关闭时 认为任务完成')
    SCRIPT_CLOSED = ConfigItem(label='脚本被关闭', value='script_closed', desc='脚本被关闭时 认为任务完成')
    GAME_OR_SCRIPT_CLOSED = ConfigItem(label='游戏或脚本被关闭', value='game_or_script_closed', desc='游戏或脚本被关闭时 认为任务完成')


class ScriptLaunchMethod(Enum):

    DIRECT = ConfigItem(label='直接启动', value=False, desc='将自动监控脚本路径对应的程序，无需填写脚本进程名称')
    LAUNCHER = ConfigItem(label='启动器启动', value=True, desc='脚本路径是启动器，需要填写启动后实际运行的目标进程')


class ScriptProcessName(Enum):

    ONE_DRAGON_LAUNCHER = ConfigItem(label='一条龙', value=['python.exe', 'pythonw.exe'])
    OK_SCRIPTS = ConfigItem(label='OK', value=['pythonw.exe'])


class ComputerOperation(Enum):

    OPEN_PRIVACY_SCREEN = ConfigItem(label='打开隐私屏', value='open_privacy_screen', desc='打开全屏隐私屏，屏幕变黑且截图录屏拍不到画面')
    CLOSE_PRIVACY_SCREEN = ConfigItem(label='关闭隐私屏', value='close_privacy_screen', desc='关闭已打开的隐私屏，恢复屏幕显示')


class GameProcessName(Enum):

    GENSHIN_IMPACT_CN = ConfigItem(label='原神', value='YuanShen.exe')
    GENSHIN_IMPACT_GLOBAL = ConfigItem(label='原神・国际服', value='GenshinImpact.exe')
    STAR_RAIL_CN = ConfigItem(label='崩坏：星穹铁道', value='StarRail.exe')
    ZZZ_CN = ConfigItem(label='绝区零', value='ZenlessZoneZero.exe')
    HONKAI_IMPACT_CN = ConfigItem(label='崩坏3', value='BH3.exe')
    ENDFIELD = ConfigItem(label='终末地', value='Endfield.exe')
    MUMU = ConfigItem(label='MUMU模拟器', value='MuMuNxDevice.exe')
    WuWa = ConfigItem(label='鸣潮', value='Client-Win64-Shipping.exe')
    NTE = ConfigItem(label='异环', value='HTGame.exe')


class ScriptType:
    EXTERNAL = 'external'
    PYTHON = 'python'
    COMPUTER_OP = 'computer_op'


class AttachDirection:
    NONE = ''
    PRE = 'pre'
    POST = 'post'


def _find_process_config_item(enum_cls: type[Enum], process_names: list[str]) -> ConfigItem | None:
    normalized = normalize_process_names(process_names)
    for enum_item in enum_cls:
        if (
            isinstance(enum_item.value, ConfigItem)
            and normalize_process_names(enum_item.value.value) == normalized
        ):
            return enum_item.value
    return None


def _migrate_legacy_script_process_names(process_names: str | list[str] | None) -> list[str]:
    normalized = normalize_process_names(process_names)
    if not normalized:
        return []

    matched = _find_process_config_item(ScriptProcessName, normalized)
    if matched is not None:
        return normalize_process_names(matched.value)

    normalized_set = {name.lower() for name in normalized}
    if normalized_set.issubset({'python.exe', 'pythonw.exe'}):
        return normalize_process_names(ScriptProcessName.ONE_DRAGON_LAUNCHER.value.value)

    return normalized


def _normalize_game_process_name(process_name: object) -> str:
    if isinstance(process_name, str):
        return normalize_process_name(process_name)
    return ''


def _migrate_legacy_script_config_data(data: dict) -> dict:
    """将旧版脚本配置迁移到当前结构。"""
    normalized = dict(data)
    normalized['script_process_name'] = _migrate_legacy_script_process_names(
        normalized.get('script_process_name')
    )
    normalized['game_process_name'] = _normalize_game_process_name(
        normalized.get('game_process_name', '')
    )
    normalized['launcher_mode'] = _infer_launcher_mode(
        normalized,
        normalized['script_process_name'],
    )
    return normalized


def _migrate_legacy_script_list(raw_script_list: object) -> tuple[list[dict], bool]:
    """迁移脚本列表配置，返回迁移后的数据和是否发生变更。"""
    if not isinstance(raw_script_list, list):
        return [], raw_script_list != []

    migrated: list[dict] = []
    changed = False
    for raw_item in raw_script_list:
        if not isinstance(raw_item, dict):
            changed = True
            continue
        migrated_item = _migrate_legacy_script_config_data(raw_item)
        if migrated_item != raw_item:
            changed = True
        migrated.append(migrated_item)
    return migrated, changed


def _infer_launcher_mode(data: dict, script_process_names: list[str]) -> bool:
    if 'launcher_mode' in data:
        return data.get('launcher_mode') is True

    script_path = str(data.get('script_path') or '').strip()
    if not script_path or not script_process_names:
        return False

    launch_name = PureWindowsPath(script_path).name
    return any(not process_name_equals(name, launch_name) for name in script_process_names)


@dataclass
class ScriptConfig:

    display_name: str = ''
    game_label: str = ''
    script_type: str = ScriptType.EXTERNAL
    script_path: str = ''
    computer_operation: str = ''
    script_process_name: list[str] = field(default_factory=list)
    game_process_name: str = ''
    launcher_mode: bool = False
    run_timeout_seconds: int = 3600
    check_done: str = ''
    done_patterns: list[str] = field(default_factory=list)
    """日志完成标志（正则，逐行匹配脚本输出）。

    命中任意一条即视为任务完成，用于「任务跑完但进程不退出」的脚本
    （如 Maa 系工具跑完停在 GUI），避免被无日志超时误判成未响应。
    留空表示只用 check_done 的进程判据。
    """
    kill_script_after_done: bool = True
    kill_game_after_done: bool = True
    kill_process_tree: bool = True
    script_arguments: str = ''
    notify_start: bool = True
    notify_done: bool = True
    notify_log_interval: int = 0
    enabled: bool = True
    attach_direction: str = AttachDirection.NONE
    no_log_timeout_seconds: int = DEFAULT_NO_LOG_TIMEOUT_SECONDS
    no_log_max_retries: int = 3
    activity_probe_paths: list[str] = field(default_factory=list)
    """辅助活跃度探针文件（相对脚本目录或绝对路径）。

    部分脚本（如 MaaFramework 系）把运行日志写到自己的文件而非 stdout，
    stdout 静默期间仍可能正常工作。配置这些文件的路径后，无日志超时检查会
    额外判断「探针文件是否仍在增长」：仍在增长视为脚本活跃，重置静默计时；
    不再增长才判未响应。支持多行字符串、列表与通配符。
    """
    activity_probe_grace_times: int = 3
    """保留字段，兼容旧配置；新版不再用它做硬上限（见下方 progress / max_silence）。"""
    activity_probe_progress_patterns: list[str] = field(default_factory=list)
    """探针日志里的「推进标志」正则：必须定期出现才算脚本在真正干活。

    仅靠文件增长无法区分「正常长任务静默」与「识别失败循环刷日志」。
    配置推进标志后，只有近期在探针日志里看到这些标志（如 MaaFramework 的
    ``Node.Action.Succeeded``）才认可脚本活跃。留空则退化为只看文件增长。
    """
    activity_probe_max_silence_seconds: int = 1800
    """探针活跃时允许的最长 stdout 静默秒数（绝对上限，默认 30 分钟）。

    防止脚本真卡死（推进标志长期不出现）被无限宽限；超过上限一律判未响应。
    必须大于 no_log_timeout_seconds，否则自动抬到 no_log_timeout_seconds。
    """
    activity_probe_loop_node_pattern: str = ''
    """从推进标志日志行里提取「节点名」的正则，带一个捕获组。

    用于识别「假活跃」：同一节点在窗口内高频重复、且几乎没有其它节点，
    说明脚本在原地循环（如 MaaFramework 反复点击同一个按钮），并非真正推进。
    留空表示不做原地循环检测。例：``"name":"([^"]+)"`` 可提取 MAA 日志节点名。
    """
    activity_probe_loop_window_seconds: int = 120
    """原地循环检测的时间窗口（秒），默认 120 秒。"""
    activity_probe_loop_max_distinct_nodes: int = 2
    """窗口内不同节点数不超过该值且命中足够多时，判为原地循环（默认 2）。"""
    activity_probe_loop_min_hits: int = 30
    """窗口内推进标志命中数至少达到该值才考虑原地循环（默认 30），避免样本过少误判。"""
    fail_fast: dict = field(default_factory=dict)
    stall: dict = field(default_factory=dict)
    loop: dict = field(default_factory=dict)
    resume: dict = field(default_factory=dict)
    """失败重跑续跑声明（由规则集的 ``resume`` 段写入）。

    留空表示不启用：失败后仍按原逻辑整条重跑。
    启用后每次启动前生成临时配置副本，跳过账本里已确认成功的任务。
    """

    # 不参与序列化的元数据
    idx: int = field(default=0, repr=False, compare=False)

    def __post_init__(self) -> None:
        """规整静默超时相关字段。

        无日志超时是「脚本未响应」的唯一兜底，不允许通过 0/负数关闭，
        否则脚本卡死时只能等到 run_timeout_seconds（默认 1 小时）。
        """
        try:
            timeout = int(self.no_log_timeout_seconds)
        except (TypeError, ValueError):
            timeout = DEFAULT_NO_LOG_TIMEOUT_SECONDS
        self.no_log_timeout_seconds = timeout if timeout > 0 else DEFAULT_NO_LOG_TIMEOUT_SECONDS

        try:
            retries = int(self.no_log_max_retries)
        except (TypeError, ValueError):
            retries = 0
        self.no_log_max_retries = max(0, retries)

        try:
            grace = int(self.activity_probe_grace_times)
        except (TypeError, ValueError):
            grace = 3
        self.activity_probe_grace_times = max(0, grace)

        # 完成标志允许写成多行字符串（界面 textarea）或列表，统一成去空白的字符串列表
        if isinstance(self.done_patterns, str):
            raw_patterns: list[str] = self.done_patterns.splitlines()
        elif isinstance(self.done_patterns, (list, tuple)):
            raw_patterns = [str(item) for item in self.done_patterns if item is not None]
        else:
            raw_patterns = []
        self.done_patterns = [item.strip() for item in raw_patterns if item and item.strip()]

        # 活跃度探针路径同样允许多行字符串，逐行去空白
        if isinstance(self.activity_probe_paths, str):
            raw_probes: list[str] = self.activity_probe_paths.splitlines()
        elif isinstance(self.activity_probe_paths, (list, tuple)):
            raw_probes = [str(item) for item in self.activity_probe_paths if item is not None]
        else:
            raw_probes = []
        self.activity_probe_paths = [item.strip() for item in raw_probes if item and item.strip()]

        # 推进标志正则允许多行字符串或列表
        if isinstance(self.activity_probe_progress_patterns, str):
            raw_progress: list[str] = self.activity_probe_progress_patterns.splitlines()
        elif isinstance(self.activity_probe_progress_patterns, (list, tuple)):
            raw_progress = [str(item) for item in self.activity_probe_progress_patterns if item is not None]
        else:
            raw_progress = []
        self.activity_probe_progress_patterns = [
            item.strip() for item in raw_progress if item and item.strip()
        ]

        try:
            max_silence = int(self.activity_probe_max_silence_seconds)
        except (TypeError, ValueError):
            max_silence = 1800
        # 绝对上限必须大于静默判定阈值，否则探针永远来不及介入
        self.activity_probe_max_silence_seconds = max(max_silence, self.no_log_timeout_seconds)

        self.activity_probe_loop_node_pattern = str(
            self.activity_probe_loop_node_pattern or ''
        ).strip()

        self.activity_probe_loop_window_seconds = _positive_int(
            self.activity_probe_loop_window_seconds, 120
        )
        self.activity_probe_loop_max_distinct_nodes = _positive_int(
            self.activity_probe_loop_max_distinct_nodes, 2
        )
        self.activity_probe_loop_min_hits = _positive_int(
            self.activity_probe_loop_min_hits, 30
        )

        # 日志规则按字典保存，允许留空表示使用默认行为
        if not isinstance(self.fail_fast, dict):
            self.fail_fast = {}
        if not isinstance(self.stall, dict):
            self.stall = {}
        if not isinstance(self.loop, dict):
            self.loop = {}
        if not isinstance(self.resume, dict):
            self.resume = {}

    def to_dict(self) -> dict:
        """序列化为字典（排除 idx 与空规则，避免污染配置文件）。"""
        d = asdict(self)
        d.pop('idx', None)
        if not d.get('done_patterns'):
            d.pop('done_patterns', None)
        if not d.get('activity_probe_paths'):
            d.pop('activity_probe_paths', None)
        if not d.get('activity_probe_progress_patterns'):
            d.pop('activity_probe_progress_patterns', None)
        if not d.get('activity_probe_loop_node_pattern'):
            d.pop('activity_probe_loop_node_pattern', None)
        d.pop('activity_probe_grace_times', None)  # 兼容字段，不再写入配置
        if not d.get('fail_fast'):
            d.pop('fail_fast', None)
        if not d.get('stall'):
            d.pop('stall', None)
        if not d.get('loop'):
            d.pop('loop', None)
        if not d.get('resume'):
            d.pop('resume', None)
        return d

    @classmethod
    def create_default(cls) -> 'ScriptConfig':
        """创建默认配置。"""
        return cls(check_done=CheckDoneMethods.GAME_OR_SCRIPT_CLOSED.value.value)

    @classmethod
    def create_python_default(cls) -> 'ScriptConfig':
        """创建 Python 脚本类型的默认配置。"""
        return cls(
            script_type=ScriptType.PYTHON,
            notify_start=False,
            notify_done=False,
        )

    @classmethod
    def create_computer_op_default(cls) -> 'ScriptConfig':
        """创建电脑操作类型的默认配置。"""
        return cls(
            script_type=ScriptType.COMPUTER_OP,
            notify_start=False,
            notify_done=False,
        )

    def copy(self) -> 'ScriptConfig':
        """深拷贝（保留 idx）。"""
        new = ScriptConfig(**self.to_dict())
        new.idx = self.idx
        return new

    @property
    def script_display_name(self) -> str:
        if self.display_name:
            return self.display_name
        if self.script_path:
            return Path(self.script_path).name
        return '(未设置)'

    @property
    def game_display_name(self) -> str:
        if self.game_label:
            return self.game_label
        config = get_config_item_from_enum(
            GameProcessName,
            normalize_process_name(self.game_process_name),
        )
        if config is not None:
            return config.label
        if self.game_process_name:
            return self.game_process_name
        return '自定义游戏'

    @property
    def script_process_display_name(self) -> str:
        config = _find_process_config_item(ScriptProcessName, self.script_process_name)
        if config is not None:
            return config.label
        return ' / '.join(normalize_process_names(self.script_process_name))

    @property
    def launch_program_name(self) -> str:
        if not self.script_path:
            return ''
        return PureWindowsPath(self.script_path).name

    @property
    def launcher_mode_invalid_message(self) -> str | None:
        if not self.launcher_mode:
            return None
        launch_name = self.launch_program_name
        if not launch_name:
            return None
        if any(
            process_name_equals(item, launch_name)
            for item in normalize_process_names(self.script_process_name)
        ):
            return f'启动后实际运行的程序不能包含启动程序本体 {launch_name}'
        return None

    @property
    def check_done_display_name(self) -> str:
        config = get_config_item_from_enum(CheckDoneMethods, self.check_done)
        if config is not None:
            return config.label
        else:
            return ''

    @property
    def computer_operation_display_name(self) -> str:
        config = get_config_item_from_enum(ComputerOperation, self.computer_operation)
        if config is not None:
            return config.label
        return ''

    @property
    def invalid_message(self) -> str | None:
        if self.script_type == ScriptType.COMPUTER_OP:
            if get_config_item_from_enum(ComputerOperation, self.computer_operation) is None:
                return '未选择电脑操作'
            return None

        if self.script_type == ScriptType.PYTHON:
            if not self.script_path:
                return 'Python 脚本路径为空'
            elif not Path(self.script_path).exists():
                return f'Python 脚本不存在 {self.script_path}'
            return None

        if self.script_path is None or len(self.script_path) == 0:
            return '脚本路径为空'
        elif not Path(self.script_path).exists():
            return f'脚本路径不存在 {self.script_path}'
        elif get_config_item_from_enum(CheckDoneMethods, self.check_done) is None:
            return f'检查完成方式非法 {self.check_done}'
        elif (
                (self.check_done == CheckDoneMethods.GAME_OR_SCRIPT_CLOSED.value.value
                 or self.check_done == CheckDoneMethods.GAME_CLOSED.value.value
                 or self.kill_game_after_done)
              and len(normalize_process_name(self.game_process_name)) == 0
        ):
            return '游戏进程名称为空'
        elif (
                self.launcher_mode
                and (self.check_done == CheckDoneMethods.GAME_OR_SCRIPT_CLOSED.value.value
                     or self.check_done == CheckDoneMethods.SCRIPT_CLOSED.value.value
                     or self.kill_script_after_done)
                and len(normalize_process_names(self.script_process_name)) == 0
        ):
            return '启动后实际运行的程序为空'
        elif self.launcher_mode_invalid_message is not None:
            return self.launcher_mode_invalid_message
        elif self.run_timeout_seconds <= 0:
            return '运行超时时间必须大于0'


def _collect_script_warnings(raw_script_list: list[dict]) -> list[str]:
    """扫描脚本级配置里「能跑但很可能不是本意」的写法，给出修复建议（F-19）。"""
    warnings: list[str] = []
    for index, raw in enumerate(raw_script_list):
        if not isinstance(raw, dict):
            continue
        name = str(raw.get('display_name') or f'第 {index + 1} 个脚本')
        if 'no_log_timeout_seconds' in raw:
            try:
                timeout = int(raw.get('no_log_timeout_seconds'))
            except (TypeError, ValueError):
                timeout = 0
            if timeout <= 0:
                warnings.append(
                    f'脚本「{name}」的 no_log_timeout_seconds 为 {raw.get("no_log_timeout_seconds")!r}，'
                    f'已按默认值 {DEFAULT_NO_LOG_TIMEOUT_SECONDS} 秒处理。'
                    '该保护不允许关闭，如需放宽请填写更大的秒数'
                )
        done_patterns = raw.get('done_patterns') or []
        if isinstance(done_patterns, (list, tuple, str)) and done_patterns:
            if raw.get('kill_script_after_done') is False:
                warnings.append(
                    f'脚本「{name}」配了完成标志但没有开启「完成后关闭脚本」，'
                    '命中后脚本进程会继续留在后台，可能和后续脚本抢游戏进程'
                )
    return warnings


class ScriptChainConfig(YamlConfig):

    _script_config_fields = {f.name for f in fields(ScriptConfig)} - {'idx'}

    @classmethod
    def _load_script_config(cls, data: dict) -> ScriptConfig:
        return ScriptConfig(**{
            k: v
            for k, v in data.items()
            if k in cls._script_config_fields
        })

    def __init__(self, module_name: str, is_mock: bool = False):
        YamlConfig.__init__(
            self,
            module_name,
            sub_dir=['script_chain'],
            is_mock=is_mock, sample=False, copy_from_sample=False,
        )

        raw_script_list = self.get('script_list', [])
        migrated_script_list, migrated = _migrate_legacy_script_list(raw_script_list)
        self.script_list = [
            self._load_script_config(i)
            for i in migrated_script_list
        ]
        for config in self.script_list:
            config.script_path = self._to_runtime_script_path(config.script_path)
        self.init_idx()
        self._config_warnings = _collect_script_warnings(migrated_script_list)
        if migrated or migrated_script_list != [i.to_dict() for i in self.script_list]:
            self.save()

    def config_warnings(self) -> list[str]:
        """返回配置层面的提示（不阻断运行），启动时打印修复建议（F-19）。"""
        return list(self._config_warnings)

    def _get_script_chain_dir(self) -> Path:
        return Path(self.file_path).parent

    def _get_python_scripts_dir(self) -> Path:
        d = self._get_script_chain_dir() / 'scripts'
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _to_runtime_script_path(self, path: str) -> str:
        """配置里的相对路径按脚本链目录解析，绝对路径原样使用。"""
        if not path:
            return path
        p = Path(path)
        if p.is_absolute() or self.file_path is None:
            return str(p)
        return str((self._get_script_chain_dir() / p).resolve())

    def _to_storage_script_path(self, path: str) -> str:
        """保存时把脚本链目录内的路径写成相对路径，外部路径保持不变。"""
        if not path or self.file_path is None:
            return path
        try:
            return Path(path).resolve().relative_to(
                self._get_script_chain_dir().resolve()
            ).as_posix()
        except ValueError:
            return path

    def get_python_script_content(self, idx: int) -> str:
        p = Path(self._to_runtime_script_path(self.script_list[idx].script_path)) if self.script_list[idx].script_path else None
        if p and p.exists():
            return p.read_text(encoding='utf-8')
        return ''

    def save_python_script(self, idx: int, code: str) -> str:
        path = self._to_runtime_script_path(self.script_list[idx].script_path)
        if not path:
            num = self._next_python_script_number()
            path = str(self._get_python_scripts_dir() / f'{self.module_name}_{num}.py')
            self.script_list[idx].script_path = path
            self.save()
        Path(path).write_text(code, encoding='utf-8')
        return path

    def _is_managed_script(self, path: str) -> bool:
        """判断脚本文件是否在 scripts/ 管理目录内。"""
        try:
            Path(self._to_runtime_script_path(path)).resolve().relative_to(self._get_python_scripts_dir().resolve())
            return True
        except ValueError:
            return False

    def _next_python_script_number(self) -> int:
        """获取下一个可用的 Python 脚本编号（从目录中已有文件推算）。"""
        existing = set()
        prefix = f'{self.module_name}_'
        scripts_dir = self._get_python_scripts_dir()
        for p in scripts_dir.iterdir():
            if p.is_file() and p.name.startswith(prefix) and p.suffix == '.py':
                with suppress(ValueError):
                    existing.add(int(p.stem[len(prefix):]))
        n = 0
        while n in existing:
            n += 1
        return n

    def add_python_script(self) -> ScriptConfig:
        new_config = ScriptConfig.create_python_default()
        self.script_list.append(new_config)
        self.init_idx()
        num = self._next_python_script_number()
        p = self._get_python_scripts_dir() / f'{self.module_name}_{num}.py'
        new_config.script_path = str(p)
        p.write_text('# Python 脚本\n', encoding='utf-8')
        self.save()
        return new_config

    def add_python_script_from_file(self, file_path: str) -> ScriptConfig:
        """添加一个引用外部文件的 Python 脚本配置。

        Args:
            file_path: 外部 .py 文件的路径。

        Returns:
            新创建的 ScriptConfig。
        """
        new_config = ScriptConfig.create_python_default()
        new_config.script_path = file_path
        self.script_list.append(new_config)
        self.init_idx()
        self.save()
        return new_config

    def init_idx(self) -> None:
        """初始化下标"""
        for i in range(len(self.script_list)):
            self.script_list[i].idx = i

    def save(self):
        self.data = {
            'script_list': [
                {
                    **i.to_dict(),
                    'script_path': self._to_storage_script_path(i.script_path),
                }
                for i in self.script_list
            ]
        }
        YamlConfig.save(self)

    def add_one(self) -> ScriptConfig:
        """新增一个配置并返回。

        Returns:
            新创建的 ScriptConfig。
        """
        new_config = ScriptConfig.create_default()
        self.script_list.append(new_config)
        self.init_idx()
        self.save()
        return new_config

    def add_computer_op(self) -> ScriptConfig:
        """新增一个电脑操作配置并返回。

        Returns:
            新创建的 ScriptConfig。
        """
        new_config = ScriptConfig.create_computer_op_default()
        self.script_list.append(new_config)
        self.init_idx()
        self.save()
        return new_config

    def delete_one(self, index: int) -> None:
        """删除一个配置。

        Args:
            index: 配置下标。
        """
        if index < 0 or index >= len(self.script_list):
            return
        config = self.script_list[index]
        # Python 脚本删除时同时移除对应的 .py 文件（仅限 scripts/ 目录内）
        if config.script_type == ScriptType.PYTHON and config.script_path:
            if self._is_managed_script(config.script_path):
                with suppress(OSError):
                    Path(self._to_runtime_script_path(config.script_path)).unlink()
        del self.script_list[index]
        self.init_idx()
        self.save()

    def duplicate_one(self, index: int) -> ScriptConfig | None:
        """复制一个配置，插入到原配置（及其挂靠脚本）之后。

        内部管理的 Python 脚本会同时复制一份 .py 文件，外部脚本共用同一文件。
        副本不继承挂靠关系。

        Args:
            index: 要复制的配置下标。

        Returns:
            新创建的 ScriptConfig，下标非法时返回 None。
        """
        if index < 0 or index >= len(self.script_list):
            return None
        new_config = self.script_list[index].copy()
        new_config.attach_direction = AttachDirection.NONE

        if (
            new_config.script_type == ScriptType.PYTHON
            and new_config.script_path
            and self._is_managed_script(new_config.script_path)
        ):
            code = self.get_python_script_content(index)
            num = self._next_python_script_number()
            p = self._get_python_scripts_dir() / f'{self.module_name}_{num}.py'
            p.write_text(code, encoding='utf-8')
            new_config.script_path = str(p)

        # 跳过挂靠在原配置上的脚本，避免副本插进挂靠组中间
        pos = index + 1
        while self.is_attached_to_prev(pos):
            pos += 1
        self.script_list.insert(pos, new_config)
        self.init_idx()
        self.save()
        return new_config

    def move_one(self, index: int, new_index: int) -> None:
        """移动一个配置到新位置（用于上移、下移、置顶）。

        Args:
            index: 当前下标。
            new_index: 目标下标。
        """
        n = len(self.script_list)
        if index < 0 or index >= n or new_index < 0 or new_index >= n or index == new_index:
            return
        new_order = list(self.script_list)
        new_order.insert(new_index, new_order.pop(index))
        self.reorder(new_order)

    def reorder(self, new_order: list[ScriptConfig]) -> None:
        """按新顺序重排脚本列表（用于拖拽排序）。

        挂靠目标因重排而改变的 Python 脚本会取消挂靠，防止"漂移"到新邻居。

        Args:
            new_order: 新顺序的脚本列表。
        """
        if len(new_order) != len(self.script_list):
            return
        old_target_of = {
            id(config): target
            for config, target in zip(self.script_list, self.compute_attach_targets(), strict=True)
        }
        self.script_list = list(new_order)
        # 取消挂靠后该脚本会成为新的挂靠目标，可能导致其他脚本的目标连带变化，需反复检查直至稳定
        changed = True
        while changed:
            changed = False
            for config, target in zip(self.script_list, self.compute_attach_targets(), strict=True):
                if (
                    config.script_type == ScriptType.PYTHON
                    and config.attach_direction != AttachDirection.NONE
                    and old_target_of.get(id(config)) is not target
                ):
                    config.attach_direction = AttachDirection.NONE
                    changed = True
        self.init_idx()
        self.save()

    def update_config(self, config: ScriptConfig) -> None:
        """更新一个配置。

        Args:
            config: 要更新的脚本配置。
        """
        if config.idx < 0 or config.idx >= len(self.script_list):
            return

        self.script_list[config.idx] = config
        self.init_idx()
        self.save()

    def is_attached_to_prev(self, idx: int) -> bool:
        """判断第 idx 个脚本是否挂靠到前一个脚本。

        满足以下任一条件即视为挂靠：
        - 当前脚本是 Python 且 attach_direction == POST
        - 前一个脚本是 Python 且 attach_direction == PRE
        """
        if idx <= 0 or idx >= len(self.script_list):
            return False
        cur = self.script_list[idx]
        prev = self.script_list[idx - 1]
        return (
            (cur.script_type == ScriptType.PYTHON
             and cur.attach_direction == AttachDirection.POST)
            or (prev.script_type == ScriptType.PYTHON
                and prev.attach_direction == AttachDirection.PRE)
        )

    def has_next_attached(self, idx: int) -> bool:
        """判断第 idx 个脚本之后是否有挂靠脚本。

        满足以下任一条件即视为有挂靠：
        - 当前脚本是 Python 且 attach_direction == PRE
        - 下一个脚本是 Python 且 attach_direction == POST
        """
        if idx < 0 or idx >= len(self.script_list) - 1:
            return False
        cur = self.script_list[idx]
        nxt = self.script_list[idx + 1]
        return (
            (cur.script_type == ScriptType.PYTHON
             and cur.attach_direction == AttachDirection.PRE)
            or (nxt.script_type == ScriptType.PYTHON
                and nxt.attach_direction == AttachDirection.POST)
        )

    def compute_attach_targets(self) -> list['ScriptConfig | None']:
        """预计算每个脚本的最终挂靠目标（O(n) 总时间）。

        Returns:
            长度等于 script_list 的列表，
            targets[i] 为第 i 个脚本的被挂靠目标，非挂靠脚本为 None。
        """
        n = len(self.script_list)
        targets: list[ScriptConfig | None] = [None] * n

        # POST（后置）：目标在前方，正向扫描时记录最近的非 POST 脚本
        post_target: ScriptConfig | None = None
        for i in range(n):
            sc = self.script_list[i]
            if sc.script_type == ScriptType.PYTHON and sc.attach_direction == AttachDirection.POST:
                targets[i] = post_target
            else:
                post_target = sc

        # PRE（前置）：目标在后方，逆向扫描时记录最近的非 PRE 脚本
        pre_target: ScriptConfig | None = None
        for i in range(n - 1, -1, -1):
            sc = self.script_list[i]
            if sc.script_type == ScriptType.PYTHON and sc.attach_direction == AttachDirection.PRE:
                targets[i] = pre_target
            else:
                pre_target = sc

        return targets
