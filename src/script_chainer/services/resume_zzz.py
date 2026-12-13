"""失败重跑续跑：绝区零一条龙（ZenlessZoneZero-OneDragon）适配器。

与 BetterGI / MAA 两家的适配器有本质区别，动手前务必先读这段：

- ZZZ 的启动参数是 ``-o -i <实例号>``（可 ``-i 1,2``），**没有可替换的配置
  文件名**。应用开关在工具的 ``config/<NN>/one_dragon/_group.yml``，而实例号
  必须在 ``one_dragon.yml`` 里注册过。做配置副本要往工具全局配置塞临时实例，
  侵入大且容易污染用户账号 —— 本适配器不这么做。
- 工具**原生就会按游戏日跳过已完成的应用**：``group_application.py`` 里
  ``if run_record.is_done: return 应用已完成 X``。判定数据在
  ``config/<NN>/app_run_record/<app_id>.yml`` 的 ``run_status`` 与 ``dt``。
  因此续跑的「跳过」由工具自己完成，脚本侧只负责记账与周期/永不跳过策略。

职责边界（非常重要，别越界）：
    - **只读**工具目录：读 ``_group.yml``、``app_run_record``、``.log``；
      **不写、不复制、不还原**工具的任何文件。
    - ``prepare`` 解析实例号、定位路径、按账本判断是否可以整条跳过；
      ``check`` 核对工具确实跑在期望实例上；``finish`` 按运行记录 + 日志
      边界行把「确认成功」的应用记入脚本侧账本。
    - 账本只影响**下一次**要不要跳过，且只记「工具报告成功」的任务，
      不确定的一律不记 —— 与另两家适配器「宁可重跑，不可漏跑」一致。

「当前游戏日」不是本机自然日：国服用 UTC+4（``game_refresh_hour_offset=4``），
``app_run_record.dt`` 按这个偏移算。适配器的 ``refresh_offset`` 默认 4，
按 ``dateutil`` 之外的标准库实现，避免引入新依赖。
"""

from __future__ import annotations

import datetime
import fnmatch
import hashlib
import re
import shlex
from pathlib import Path

import yaml

from one_dragon.utils.log_utils import log
from script_chainer.config.script_config import ScriptConfig
from script_chainer.services import log_rules, resume, run_verdict
from script_chainer.services.resume_ledger import ResumeLedger, period_key

ADAPTER = 'zzz_onedragon'

DEFAULT_CONFIG_DIR = 'config'
DEFAULT_LOG_DIR = '.log'
DEFAULT_GROUP_ID = 'one_dragon'
DEFAULT_REFRESH_OFFSET = 4

STATUS_WAIT = 0
STATUS_SUCCESS = 1
STATUS_FAIL = 2
STATUS_RUNNING = 3

# 应用边界行带的是中文 op_name（如「情报板」），app_id 是英文（如 intel_board），
# 两者没有可靠的离线映射 —— 因此日志只作「本轮确实跑过一轮」的旁证，
# 逐应用的成功与否完全以工具自己写的 app_run_record 为准。
_RE_APP_DONE = re.compile(r'应用已完成\s+([^\s]+)')
_RE_ALL_DONE = re.compile(r'返回状态\s+全部结束')
_RE_INSTANCE = re.compile(r'指定运行实例:\s*\[([^\]]+)\]')

_GROUP_APP_ID = re.compile(r'^[A-Za-z0-9_\-]+$')


def _game_date(offset_hours: int = DEFAULT_REFRESH_OFFSET, when: datetime.datetime | None = None) -> str:
    """按游戏刷新时区算出 ``app_run_record.dt`` 使用的日期串（YYYYMMDD）。"""
    zone = datetime.timezone(datetime.timedelta(hours=offset_hours))
    moment = (when or datetime.datetime.now(zone)).astimezone(zone)
    return moment.strftime('%Y%m%d')


def _config_error(summary: str) -> run_verdict.ScriptOutcome:
    return run_verdict.ScriptOutcome(
        run_verdict.CONFIG_ERROR,
        end_reason=run_verdict.END_REASON_CONFIG_ERROR,
        error_summary=summary,
    )


def _safe_yaml(path: Path) -> dict:
    """读工具的配置；损坏时按空字典处理，不让续跑因为一个坏文件整体失败。"""
    try:
        data = yaml.safe_load(path.read_text(encoding='utf-8', errors='replace'))
    except (OSError, yaml.YAMLError):
        return {}
    return data if isinstance(data, dict) else {}


class ZzzResumeSession(resume.ResumeSession):
    """一次绝区零一条龙运行的续跑会话（只读工具目录）。"""

    def __init__(self, script_config: ScriptConfig, spec: dict, ledger: ResumeLedger,
                 chain_name: str = ''):
        self.script_config = script_config
        self.spec = spec
        self.ledger = ledger
        self.scope = str(chain_name or '')

        tool_dir = Path(script_config.script_path).parent if script_config.script_path else Path('.')
        self.config_dir = tool_dir / str(spec.get('config_dir') or DEFAULT_CONFIG_DIR)
        self.log_dir = tool_dir / str(spec.get('log_dir') or DEFAULT_LOG_DIR)
        self.group_id = str(spec.get('group_id') or DEFAULT_GROUP_ID)
        try:
            self.refresh_offset = int(spec.get('refresh_offset', DEFAULT_REFRESH_OFFSET))
        except (TypeError, ValueError):
            self.refresh_offset = DEFAULT_REFRESH_OFFSET
        self.default_period = str(spec.get('period') or 'daily')
        self.task_periods: dict[str, str] = {
            str(name): str(value)
            for name, value in (spec.get('tasks') or {}).items()
        }
        self.never_skip: tuple[str, ...] = tuple(
            str(item).strip() for item in (spec.get('never_skip') or []) if str(item).strip()
        )

        self.instance = str(spec.get('instance') or '').strip()
        self._tokens: list[str] = []
        self.instance_dir: Path | None = None
        self.app_ids: list[str] = []
        self.app_names: dict[str, str] = {}
        self._game_date = ''
        self._offset = 0
        self._instance_ok = False
        self._checked = False
        self._finished = False

    # ------------------------------------------------------------------
    # 启动前
    # ------------------------------------------------------------------

    def prepare(self) -> resume.ResumePreparation:
        if not self._parse_arguments():
            return resume.ResumePreparation(
                error=(
                    '续跑声明与启动参数不匹配：需要形如 "-o -i 1" 的启动参数，'
                    f'或在 resume 里声明 instance；当前为 '
                    f'{self.script_config.script_arguments!r}'
                )
            )

        instance = self.instance.split(',')[0].strip()
        if not instance.isdigit():
            return resume.ResumePreparation(error=f'续跑实例号无效：{self.instance!r}')
        self.instance = instance
        self.instance_dir = self.config_dir / f'{int(instance):02d}'
        if not self.instance_dir.is_dir():
            return resume.ResumePreparation(error=f'找不到 ZZZ 实例配置目录 {self.instance_dir}')

        self._game_date = _game_date(self.refresh_offset)
        self.app_ids, self.app_names = self._read_group()
        if not self.app_ids:
            return resume.ResumePreparation(
                error=f'实例 {self.instance} 的应用组没有启用任何应用：'
                      f'{self.instance_dir / self.group_id / "_group.yml"}'
            )

        # 本次已经由工具判定成功的应用：按账本周期决定要不要跳过。
        confirmed = [
            app_id for app_id in self.app_ids
            if self._is_confirmed(app_id)
        ]
        forced = [
            app_id for app_id in confirmed
            if self._is_never_skip(app_id)
            or self._is_never_skip(self.app_names.get(app_id, ''))
        ]
        confirmed = [app_id for app_id in confirmed if app_id not in forced]
        skipped = [self.app_names.get(app_id) or app_id for app_id in confirmed]

        if len(confirmed) == len(self.app_ids):
            return resume.ResumePreparation(
                nothing_to_run=True,
                skipped=skipped,
                notes=[
                    f'ZZZ 实例 {self.instance} 的 {len(self.app_ids)} 个应用'
                    f'在本周期均已确认成功，跳过启动工具'
                ],
            )

        # 日志偏移只用于本次 check / finish，不写任何工具文件
        log_path = self._log_path()
        self._offset = log_path.stat().st_size if log_path.is_file() else 0
        notes = [
            f'续跑：ZZZ 实例 {self.instance} 已确认成功 {len(confirmed)} 个应用，'
            f'本次跳过：{"、".join(skipped) or "无"}（工具按自身运行记录跳过）'
        ]
        if forced:
            notes.append(
                '永不跳过的应用照常交给工具执行：'
                + '、'.join(self.app_names.get(app_id) or app_id for app_id in forced)
            )
        notes.append('续跑只读工具配置，不复制、不改写工具文件')
        return resume.ResumePreparation(arguments=None, skipped=skipped, notes=notes)

    def _parse_arguments(self) -> bool:
        """从 ``-i`` / ``--instance`` 取实例号；resume.instance 声明优先。"""
        override = str(self.spec.get('instance') or '').strip()
        if override:
            self.instance = override
            return True
        raw = (self.script_config.script_arguments or '').strip()
        if not raw:
            return False
        try:
            tokens = shlex.split(raw, posix=False)
        except ValueError:
            return False
        self._tokens = tokens
        for index, token in enumerate(tokens):
            clean = token.strip('"\'')
            if clean in ('-i', '--instance'):
                if index + 1 >= len(tokens):
                    continue
                value = tokens[index + 1].strip('"\'')
            elif clean.startswith('--instance='):
                value = clean.split('=', 1)[1].strip('"\'')
            elif clean.startswith('-i') and len(clean) > 2:
                value = clean[2:].strip('"\'')
            else:
                continue
            if value:
                self.instance = value
                return True
        return False

    def _log_path(self) -> Path:
        """ZZZ 的日志按天轮转为 ``log.txt.YYYY-MM-DD``，当天文件固定叫 log.txt。"""
        return self.log_dir / 'log.txt'

    def _read_group(self) -> tuple[list[str], dict[str, str]]:
        """只读应用组开关，返回启用中的 app_id 列表与 id → 名称映射。

        名称映射靠 ``app_run_record`` 同名文件之外没有可靠的离线来源，
        因此这里只用 app_id 当显示名；日志里的中文名只做证据，不做账本键。
        """
        group_file = self.instance_dir / self.group_id / '_group.yml'
        data = _safe_yaml(group_file)
        ids: list[str] = []
        names: dict[str, str] = {}
        for item in data.get('app_list') or []:
            if not isinstance(item, dict) or item.get('enabled') is not True:
                continue
            app_id = str(item.get('app_id') or '').strip()
            if not app_id or not _GROUP_APP_ID.match(app_id):
                continue
            ids.append(app_id)
            names[app_id] = app_id
        return ids, names

    def _record_path(self, app_id: str) -> Path:
        return self.instance_dir / 'app_run_record' / f'{app_id}.yml'

    def _read_record(self, app_id: str) -> dict:
        return _safe_yaml(self._record_path(app_id))

    def _is_confirmed(self, app_id: str) -> bool:
        """工具运行记录是否显示本游戏日已完成。

        账本周期只决定是否「跨周期失效」；是否算成功完全看工具自己的记录，
        不在工具记录之外的东西上做成功判定 —— 没有日志证据的空跑不记成功。
        """
        record = self._read_record(app_id)
        if str(record.get('dt') or '') != self._game_date:
            return False
        if int(record.get('run_status') or STATUS_WAIT) != STATUS_SUCCESS:
            return False
        return app_id in self.ledger.confirmed_ids(
            self.scope, self.instance, self._period_key(app_id)
        )

    def _is_never_skip(self, name: str) -> bool:
        value = str(name or '')
        return any(fnmatch.fnmatch(value, pattern) for pattern in self.never_skip)

    def _period_key(self, app_id: str) -> str:
        return period_key(self.task_periods.get(app_id, self.default_period))

    # ------------------------------------------------------------------
    # 运行中自检
    # ------------------------------------------------------------------

    def check(self) -> run_verdict.ScriptOutcome | None:
        if self._checked or self.instance_dir is None:
            return None
        records, size = log_rules.load_records_tail(str(self._log_path()), self._offset)
        if size > self._offset:
            self._offset = size
        for record in records:
            text = '\n'.join(record.get('lines') or [])
            found = _RE_INSTANCE.search(text)
            if not found:
                continue
            running = {part.strip() for part in found.group(1).split(',') if part.strip()}
            expected = set(self.instance.split(','))
            self._instance_ok = bool(running & expected)
            if not self._instance_ok:
                return _config_error(
                    f'工具实际运行实例 {sorted(running)} 与续跑期望 '
                    f'{sorted(expected)} 不一致，已终止本次运行以免记账串号'
                )
            self._checked = True
            break
        return None

    # ------------------------------------------------------------------
    # 结束后记账
    # ------------------------------------------------------------------

    def finish(self) -> list[str]:
        if self._finished:
            return []
        self._finished = True
        if self.instance_dir is None:
            return []

        notes: list[str] = []
        try:
            notes.extend(self._record())
        except Exception:
            log.error('ZZZ 续跑记账失败', exc_info=True)
            notes.append('续跑记账失败，本次不跳过任何应用')
        return notes

    def _record(self) -> list[str]:
        records, _size = log_rules.load_records_tail(str(self._log_path()), self._offset)
        texts = ['\n'.join(record.get('lines') or []) for record in records]
        all_done = any(_RE_ALL_DONE.search(text) for text in texts)
        done_names = [
            match.group(1) for text in texts for match in _RE_APP_DONE.finditer(text)
        ]

        confirmed: list[str] = []
        unconfirmed: list[str] = []
        for app_id in self.app_ids:
            record = self._read_record(app_id)
            status = int(record.get('run_status') or STATUS_WAIT)
            dt = str(record.get('dt') or '')
            # 工具自己写的运行记录就是成功的唯一权威：状态成功 + 日期是本游戏日。
            # 日志边界行只记中文名、无法可靠映射回 app_id，不做逐应用的成败判据。
            if status == STATUS_SUCCESS and dt == self._game_date:
                self.ledger.confirm(
                    self.scope, self.instance, self._period_key(app_id), app_id, app_id,
                )
                confirmed.append(app_id)
            else:
                unconfirmed.append(f'{app_id}（运行记录非当日成功态）')

        if confirmed:
            self.ledger.save()
        notes = [
            f'续跑记账：ZZZ 实例 {self.instance} 本次确认成功 '
            f'{"、".join(confirmed) or "无"}'
        ]
        if unconfirmed:
            notes.append(f'续跑未确认（下次重跑会重新执行）：{"、".join(unconfirmed)}')
        if not all_done:
            notes.append('本次日志没有读到「全部结束」，记账只依据应用运行记录')
        if done_names:
            notes.append(f'工具本次跳过已完成应用：{"、".join(dict.fromkeys(done_names))}')
        return notes


resume.register(ADAPTER, ZzzResumeSession, meta={
    'name': '绝区零一条龙（原生运行记录）',
    'short': '绝区零',
    'desc': '只读工具的应用运行记录与日志记账，跳过由工具自身按游戏日完成；'
            '不复制、不改写工具的任何配置。账本只决定下一次是否整条跳过。',
    'fields': [
        {'key': 'instance', 'label': '实例号', 'default': '',
         'hint': '留空则从启动参数的 -i / --instance 解析；填了以此为准。ZZZ 用实例号而非配置文件名',
         'example': '1'},
        {'key': 'config_dir', 'label': '配置根目录', 'default': DEFAULT_CONFIG_DIR,
         'hint': '相对工具目录。应用开关与运行记录在 <配置根>/<实例号>/ 下'},
        {'key': 'group_id', 'label': '应用组 id', 'default': DEFAULT_GROUP_ID,
         'hint': '对应 <实例号>/<应用组 id>/_group.yml'},
        {'key': 'log_dir', 'label': '日志目录', 'default': DEFAULT_LOG_DIR,
         'hint': '相对工具目录。从这里读「应用已完成」等边界行做执行证据'},
        {'key': 'refresh_offset', 'label': '游戏日时区偏移', 'type': 'int',
         'default': DEFAULT_REFRESH_OFFSET,
         'hint': '国服/亚服为 4（UTC+4），对应 app_run_record 的 dt；美服 -9、欧服 -3'},
    ],
})
