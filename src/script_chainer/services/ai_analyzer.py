"""AI 日志规则分析：把日志摘要交给大模型，产出可验证的规则草案。

设计上三条硬约束，对应界面上的「人工确认」：

1. **AI 不落盘**。``analyze()`` 只返回草案与校验结果；写文件必须由用户在界面上
   勾选后调用 ``apply_rules()``，写进去的是用户确认过的那份列表，不是模型原话。
2. **草案必须过校验**。正则能编译、level/action 合法、在真实日志上命中数 > 0，
   三条缺一即判 ``rejected``；命中大量落在「现有忽略规则」上的判 ``risky``，
   默认不勾选——模型很容易把正常噪音当成失败。
3. **只发摘要**。日志按记录采样并压缩到 ``max_sample_chars``，密钥、令牌、
   绝对路径、邮箱先脱敏。外发的是「日志长什么样」，不是「谁在哪台机器上跑」。

只走 OpenAI 兼容协议，因此云端与本地离线模型（Ollama / LM Studio / vLLM /
内网网关）共用同一条调用路径，不引 openai SDK —— 包体已经 54MB，能省则省。
"""

from __future__ import annotations

import json
import re
import time

from script_chainer.config.ai_config import AIConfig, UPDATE_MODES
from script_chainer.services import log_rules

MAX_SAMPLES_PER_RULE = 3
_SAMPLE_LINE_LIMIT = 400
_MAX_DRAFT_RULES = 24

# 失败/异常关键词：命中这些的记录一定进样本，否则模型只能看到一堆 INFO
_ERROR_KEYWORD = re.compile(
    r'(?i)(\berror\b|\berr\b|\bfail|\bfatal\b|exception|traceback|timeout|timed out'
    r'|失败|异常|错误|超时|卡死|无响应|未找到|不能|无法)'
)
_FENCE = re.compile(r'```(?:json)?\s*(.*?)```', re.S)
_DRAFT_ID = re.compile(r'[^a-z0-9_.-]+')

# 脱敏：先处理「键=值」形式，再处理独立的路径/邮箱/手机号
_REDACT_RULES = (
    (re.compile(
        r'(?i)\b(api[_-]?key|access[_-]?token|refresh[_-]?token|token|password|passwd'
        r'|secret|authorization|cookie)\b(\s*[:=]\s*)([^\s,;"\']{4,})'
    ), r'\1\2***'),
    (re.compile(r'(?i)\b(bearer\s+)([A-Za-z0-9\-._~+/]{8,}=*)'), r'\1***'),
    (re.compile(r'[A-Za-z]:\\[^\s"\'<>|,;]{3,}'), '<PATH>'),
    (re.compile(r'\b[\w.+-]+@[\w-]+\.[\w.]{2,}\b'), '<EMAIL>'),
    (re.compile(r'(?<!\d)1[3-9]\d{9}(?!\d)'), '<PHONE>'),
)

_SYSTEM_PROMPT = """你是「千机链」的日志规则工程师。千机链串行调度游戏自动化脚本，\
用一组正则规则实时读取脚本日志，据此判断「这一轮是不是失败了」。

你要读日志样本，产出规则。规则字段：

- id：小写英文点分标识（如 entry.login-failed、noise.push-ok），同一规则集内唯一
- name：一句中文，说明这条规则识别的是什么
- level：
  - fatal：整轮已经废了，继续等没有意义（顶层任务失败、框架异常、进程崩溃、必填配置缺失）
  - task：当前这个任务做不下去，但后面的脚本还有救（进不去游戏、战斗连续失败、设备连不上）
  - ignore：登记但放行。框架自己会重试或跳过，或者是已知的正常现象（推送成功、
    体力不足、等待加载的重试、找不到已解锁的副本）
- action：fatal→stop_chain，task→stop_task，ignore→continue
- match：Python 正则，匹配**单条消息正文**（不含时间戳、级别前缀、线程号）
- hint：一到两句话，说清判定理由，并指出依据是样本里的哪类行

硬性要求（不满足的规则会被程序直接丢弃）：
1. 正则必须能被 Python re 编译；不要写 shell 转义，不要用 (?>...) 这类不支持的语法。
2. 只依据样本里真实出现过的文本特征，不要凭空想象失败长什么样。
3. 用「足够独特但不过长」的片段。不要用 .* 一头一尾套整行，那会误伤一切。
4. 不要输出与现有规则重复的 match。
5. 最多 12 条，宁少勿滥。宁可漏一条，也不要给一条会误杀的。

只输出 JSON，不要注释、不要 markdown 代码块：
{"rules": [{"id": "...", "name": "...", "level": "task", "action": "stop_task", \
"match": "...", "hint": "..."}]}"""


class AIAnalysisError(Exception):
    """AI 调用或草案解析失败，消息可直接展示给用户。"""


# ----------------------------------------------------------------------
# 日志采样与脱敏
# ----------------------------------------------------------------------

def redact(text: str) -> str:
    """把日志里的密钥、令牌、绝对路径、邮箱、手机号替换成占位符。"""
    value = str(text or '')
    for pattern, replacement in _REDACT_RULES:
        value = pattern.sub(replacement, value)
    return value


def _detect_format(records: list[dict]) -> str:
    kinds = {rec.get('fmt') for rec in records if rec.get('fmt')}
    if not kinds:
        return 'plain'
    if len(kinds) == 1:
        return kinds.pop()
    return 'mixed'


def sample_log(records: list[dict], max_chars: int) -> tuple[str, dict]:
    """从记录里抽样本喂给模型：头部 + 所有含错误关键词的行 + 尾部。

    只取尾部不够（失败往往发生在几十万行之前），只取头部也不够（真正的崩溃
    在最后）。含错误关键词的行无论在哪都进样本，这是最关键的一条。
    """
    total = len(records)
    if not total:
        raise AIAnalysisError('日志里没有可读取的记录，换一份日志再试')

    hot: list[int] = []
    for index, rec in enumerate(records):
        if _ERROR_KEYWORD.search('\n'.join(rec['lines'])):
            hot.append(index)

    picked: set[int] = set(range(0, min(80, total)))
    picked.update(hot[-200:])
    picked.update(range(max(0, total - 400), total))
    ordered = sorted(picked)

    lines: list[str] = []
    chars = 0
    kept = 0
    for index in ordered:
        rec = records[index]
        text = redact('\n'.join(rec['lines'])).replace('\n', ' ⏎ ')
        if len(text) > _SAMPLE_LINE_LIMIT:
            text = text[:_SAMPLE_LINE_LIMIT] + '…'
        line = f'[{rec["time"] or "--:--:--"}] {rec["level"] or "-"} {text}'.rstrip()
        if chars + len(line) + 1 > max_chars:
            break
        lines.append(line)
        chars += len(line) + 1
        kept += 1

    meta = {
        'records': total,
        'samples': kept,
        'chars': chars,
        'error_lines': len(hot),
        'log_format': _detect_format(records),
        'truncated': kept < len(ordered),
    }
    return '\n'.join(lines), meta


# ----------------------------------------------------------------------
# 构造请求
# ----------------------------------------------------------------------

def build_messages(
    config: AIConfig,
    mode: str,
    profile: dict,
    sample_text: str,
    meta: dict,
) -> list[dict]:
    """按更新策略拼出 system + user 两条消息。"""
    if mode == 'incremental':
        task = (
            '本轮模式：**增量补充**。'
            '下面是现有规则集，请只补充它没有覆盖到的失败模式。'
            '已被现有规则覆盖的行不要再输出；现有规则的正则你可以阅读，但不要改写它们。'
        )
    else:
        task = (
            '本轮模式：**整体重写**。'
            '下面是现有规则集，请输出一份完整的规则表：'
            '仍然正确的保留（沿用原 id），正则或级别不对的改写，'
            '样本里根本不出现的删掉（不要再输出）。'
        )

    existing = [
        {
            'id': rule['id'], 'name': rule['name'], 'level': rule['level'],
            'match': rule['match'], 'hint': rule.get('hint', ''),
        }
        for rule in profile.get('rules') or []
    ]
    payload = {
        'mode': mode,
        'log_format': meta['log_format'],
        'records': meta['records'],
        'error_like_records': meta['error_lines'],
        'sample_note': (
            '下面是日志样本（已脱敏）。方括号里的时间与级别只作上下文，'
            '规则只匹配其后的正文；「⏎」表示原日志里的换行。'
        ),
        'sample': sample_text,
        'existing_rules': existing,
    }
    if config.prompt_extra:
        payload['domain_notes'] = config.prompt_extra

    return [
        {'role': 'system', 'content': f'{_SYSTEM_PROMPT}\n\n{task}'},
        {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
    ]


def _short(text: str, limit: int = 300) -> str:
    value = str(text or '').replace('\n', ' ').strip()
    return value[:limit] + ('…' if len(value) > limit else '')


def call_chat(
    config: AIConfig,
    messages: list[dict],
    *,
    max_tokens: int | None = None,
    timeout: int | None = None,
) -> dict:
    """调一次 /chat/completions，返回内容与用量。

    Authorization 头只在有密钥时才带 —— Ollama 这类本地端点没有密钥，
    硬塞一个空 Bearer 反而会被某些网关拒掉。
    """
    if not config.api_key:
        raise AIAnalysisError('还没有配置 API Key：本地模型可填任意占位符（如 ollama）')

    try:
        import requests  # 延迟导入：不打开 AI 页就不付这份启动开销
    except ImportError as exc:  # pragma: no cover - 依赖缺失属打包问题
        raise AIAnalysisError('缺少 requests 依赖，无法调用 AI 接口') from exc

    headers = {'Content-Type': 'application/json'}
    if config.api_key:
        headers['Authorization'] = f'Bearer {config.api_key}'
    body = {
        'model': config.model,
        'messages': messages,
        'temperature': config.temperature,
        'max_tokens': int(max_tokens or config.max_tokens),
        'stream': False,
    }

    started = time.time()
    try:
        response = requests.post(
            config.chat_url,
            json=body,
            headers=headers,
            timeout=timeout or config.timeout_seconds,
            verify=config.verify_ssl,
        )
    except Exception as exc:
        raise AIAnalysisError(f'连接 {config.chat_url} 失败：{exc}') from exc

    elapsed_ms = int((time.time() - started) * 1000)
    if response.status_code != 200:
        raise AIAnalysisError(
            f'接口返回 HTTP {response.status_code}：{_short(response.text)}'
        )
    try:
        data = response.json()
    except ValueError as exc:
        raise AIAnalysisError(f'接口返回的不是 JSON：{_short(response.text)}') from exc

    choices = data.get('choices') or []
    if not choices:
        raise AIAnalysisError(f'接口没有返回 choices：{_short(json.dumps(data, ensure_ascii=False))}')
    first_choice = choices[0] or {}
    content = (first_choice.get('message') or {}).get('content') or ''
    if not str(content).strip():
        raise AIAnalysisError('模型返回了空内容，检查模型名是否正确')

    usage = data.get('usage') or {}
    finish_reason = str(first_choice.get('finish_reason') or '')
    return {
        'content': str(content),
        'model': str(data.get('model') or config.model),
        'elapsed_ms': elapsed_ms,
        'finish_reason': finish_reason,
        'truncated': finish_reason == 'length',
        'usage': {
            'prompt_tokens': int(usage.get('prompt_tokens') or 0),
            'completion_tokens': int(usage.get('completion_tokens') or 0),
            'total_tokens': int(usage.get('total_tokens') or 0),
        },
    }


def test_connection(config: AIConfig | None = None) -> dict:
    """最小请求验证端点、密钥与模型名是否可用。"""
    config = config or AIConfig()
    result = call_chat(
        config,
        [{'role': 'user', 'content': '这是一次连通性测试，只回复两个字：可用'}],
        max_tokens=32,
        timeout=min(30, config.timeout_seconds),
    )
    return {
        'ok': True,
        'message': f'连接成功，模型 {result["model"]} 用时 {result["elapsed_ms"]} ms',
        'reply': _short(result['content'], 80),
        'model': result['model'],
        'elapsed_ms': result['elapsed_ms'],
    }


# ----------------------------------------------------------------------
# 解析与校验
# ----------------------------------------------------------------------

def _salvage_rules(text: str) -> list[dict]:
    """从被 max_tokens 截断的 JSON 数组里抢救出已经写完整的规则对象。

    推理模型（如 deepseek-v4.1-flash）会先输出上万 token 的思考过程，正文
    很容易在收尾处被截断，整段 ``json.loads`` 会失败。但只要前面几条规则的
    花括号已经闭合，它们就是可用草案，不该因为最后一条没写完就全部丢弃。
    """
    anchor = text.find('"rules"')
    if anchor < 0:
        anchor = text.find("'rules'")
    if anchor < 0:
        return []
    bracket = text.find('[', anchor)
    if bracket < 0:
        return []

    rules: list[dict] = []
    depth = 0
    in_string = False
    escaped = False
    obj_start = -1
    for index in range(bracket + 1, len(text)):
        char = text[index]
        if in_string:
            if escaped:
                escaped = False
            elif char == '\\':
                escaped = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == '{':
            if depth == 0:
                obj_start = index
            depth += 1
        elif char == '}':
            depth -= 1
            if depth == 0 and obj_start >= 0:
                raw = text[obj_start:index + 1]
                try:
                    item = json.loads(raw)
                except ValueError:
                    item = None
                if isinstance(item, dict) and str(item.get('match') or '').strip():
                    rules.append(item)
                obj_start = -1
        elif char == ']' and depth == 0:
            break
    return rules


def _loads_any(text: str):
    candidates = [match.group(1) for match in _FENCE.finditer(text)]
    candidates.append(text)
    start, end = text.find('{'), text.rfind('}')
    if start != -1 and end > start:
        candidates.append(text[start:end + 1])
    for raw in candidates:
        raw = raw.strip()
        if not raw:
            continue
        try:
            return json.loads(raw)
        except ValueError:
            continue
    start, end = text.find('['), text.rfind(']')
    if start != -1 and end > start:
        try:
            return {'rules': json.loads(text[start:end + 1])}
        except ValueError:
            pass
    # 整段解析失败：很可能正文在收尾处被截断，抢救已经写完的规则
    saved = _salvage_rules(text)
    if saved:
        return {'rules': saved}
    raise AIAnalysisError(f'模型输出不是合法 JSON，无法解析规则草案：{_short(text, 200)}')


def parse_draft(text: str) -> list[dict]:
    """把模型输出解析成规则字典列表（只做结构检查，不做语义校验）。"""
    data = _loads_any(text)
    if isinstance(data, list):
        items = data
    elif isinstance(data, dict):
        items = data.get('rules') or data.get('items') or []
    else:
        items = []
    if not isinstance(items, list):
        raise AIAnalysisError('模型输出的 rules 不是数组')
    rules = [item for item in items if isinstance(item, dict) and str(item.get('match') or '').strip()]
    if not rules:
        raise AIAnalysisError('模型没有给出任何可用规则（match 全为空）')
    return rules[:_MAX_DRAFT_RULES]


def _default_action(level: str) -> str:
    if level == 'fatal':
        return 'stop_chain'
    if level == 'warn':
        return 'warn'
    if level == 'ignore':
        return 'continue'
    return 'stop_task'


def _clean_id(raw: object, index: int, used: set[str]) -> str:
    text = _DRAFT_ID.sub('-', str(raw or '').strip().lower()).strip('-')
    if not text:
        text = f'ai-rule-{index}'
    candidate = text
    suffix = 2
    while candidate in used:
        candidate = f'{text}-{suffix}'
        suffix += 1
    used.add(candidate)
    return candidate


def _compile(match: str) -> re.Pattern:
    try:
        return re.compile(match)
    except re.error as exc:
        raise ValueError(f'正则非法（{exc}）') from exc


def evaluate_rule(
    rule: dict,
    records: list[dict],
    ignore_patterns: list[re.Pattern],
) -> dict:
    """在真实日志上跑一遍规则，给出命中数、样例与「误伤比例」。

    误伤比例 = 命中行里同时被现有 ignore 规则命中的占比。模型最常见的错误
    是把高频正常输出（推送成功、等待加载重试）写成 task 级失败，这一项就是
    用来把这类草案拦下来的。
    """
    text_pattern = _compile(rule['match'])
    hits = 0
    overlaps = 0
    samples: list[dict] = []
    for rec in records:
        text = '\n'.join(rec['lines'])
        if not text or not text_pattern.search(text):
            continue
        hits += 1
        if any(pattern.search(text) for pattern in ignore_patterns):
            overlaps += 1
        if len(samples) < MAX_SAMPLES_PER_RULE:
            samples.append({
                'time': rec['time'],
                'level': rec['level'],
                'text': (rec['lines'][0][:160] if rec['lines'] else ''),
            })

    ratio = (overlaps / hits) if hits else 0.0
    return {'hits': hits, 'samples': samples, 'overlap_ratio': ratio}


def _status_for(rule: dict, hits: int, ratio: float) -> tuple[str, str]:
    """判定草案状态：ok 可勾选、risky 有误伤风险、rejected 直接丢弃。"""
    if hits <= 0:
        return 'rejected', '在当前日志上一次都没命中，这条规则无效'
    if ratio >= 0.6:
        percent = int(round(ratio * 100))
        return 'risky', (
            f'命中行里有 {percent}% 已被现有「忽略」规则覆盖，'
            f'很可能把正常输出当成失败（命中 {hits} 次）'
        )
    return 'ok', ''


# ----------------------------------------------------------------------
# 主流程
# ----------------------------------------------------------------------

def analyze(profile_id: str, log_path: str, mode: str | None = None) -> dict:
    """分析日志并产出规则草案（不写任何文件）。"""
    config = AIConfig()
    mode = (mode or config.update_mode).strip().lower()
    if mode not in UPDATE_MODES:
        raise AIAnalysisError(f'未知的更新策略 {mode}')
    if not config.has_api_key:
        raise AIAnalysisError('还没有配置 API Key，请先在本页填写并保存（本地模型可填任意占位符）')

    profile = log_rules.get_profile(profile_id)
    records, files, truncated = log_rules.load_records(log_path, profile.get('probe'))
    sample_text, meta = sample_log(records, config.max_sample_chars)
    meta['files'] = len(files)
    meta['file_names'] = [path.name for path in files[:8]]
    meta['scan_truncated'] = truncated

    messages = build_messages(config, mode, profile, sample_text, meta)
    result = call_chat(config, messages)
    raw_rules = parse_draft(result['content'])

    existing_rules = profile.get('rules') or []
    existing_by_id = {rule['id']: rule for rule in existing_rules}
    ignore_patterns = [
        _compile(rule['match']) for rule in existing_rules if rule['level'] == 'ignore'
    ]

    draft: list[dict] = []
    rejected: list[dict] = []
    used_ids = {rule['id'] for rule in existing_rules if mode == 'incremental'}

    for index, item in enumerate(raw_rules, start=1):
        level = str(item.get('level') or 'task').strip().lower()
        if level not in log_rules.LEVELS:
            rejected.append({
                'id': str(item.get('id') or f'#{index}'),
                'name': str(item.get('name') or ''),
                'match': str(item.get('match') or ''),
                'reason': f'level 只能是 {" / ".join(log_rules.LEVELS)}，模型给了 {level!r}',
            })
            continue
        action = str(item.get('action') or '').strip()
        if action not in log_rules.ACTION_LABEL:
            action = _default_action(level)
        rule_id = _clean_id(item.get('id'), index, used_ids)
        rule = {
            'id': rule_id,
            'name': str(item.get('name') or rule_id).strip(),
            'level': level,
            'action': action,
            'match': str(item.get('match') or '').strip(),
            'hint': str(item.get('hint') or '').strip(),
        }

        try:
            evaluated = evaluate_rule(rule, records, ignore_patterns)
        except ValueError as exc:
            rejected.append({**rule, 'reason': str(exc)})
            continue

        status, reason = _status_for(rule, evaluated['hits'], evaluated['overlap_ratio'])
        entry = {
            **rule,
            'level_label': log_rules.LEVEL_LABEL[level],
            'action_label': log_rules.ACTION_LABEL[action],
            'origin': 'modified' if rule_id in existing_by_id else 'new',
            'hits': evaluated['hits'],
            'samples': evaluated['samples'],
            'overlap_ratio': round(evaluated['overlap_ratio'], 3),
            'status': status,
            'reason': reason,
            'selected_default': status == 'ok',
        }
        # 与现有规则完全一致（同 id 同 match）的不算新提案，直接丢给 rejected 之外的「已存在」
        same = existing_by_id.get(rule_id)
        if same and same.get('match') == rule['match']:
            entry['origin'] = 'unchanged'
            entry['selected_default'] = False
            entry['reason'] = entry['reason'] or '与现有规则相同'
        if status == 'rejected':
            rejected.append({**rule, 'reason': reason})
            continue
        draft.append(entry)

    if mode == 'rewrite':
        produced = {entry['id'] for entry in draft}
        for rule in existing_rules:
            if rule['id'] in produced:
                continue
            try:
                evaluated = evaluate_rule(rule, records, ignore_patterns)
                status, reason = 'ok', ''
            except ValueError:
                evaluated = {'hits': 0, 'samples': [], 'overlap_ratio': 0.0}
                status, reason = 'ok', ''
            draft.append({
                'id': rule['id'], 'name': rule['name'], 'level': rule['level'],
                'level_label': log_rules.LEVEL_LABEL.get(rule['level'], rule['level']),
                'action': rule['action'],
                'action_label': log_rules.ACTION_LABEL.get(rule['action'], rule['action']),
                'match': rule['match'], 'hint': rule.get('hint', ''),
                'origin': 'dropped', 'hits': evaluated['hits'],
                'samples': evaluated['samples'],
                'overlap_ratio': round(evaluated['overlap_ratio'], 3),
                'status': status, 'reason': reason or '模型建议删除（样本里不出现）',
                'selected_default': False,
            })
    else:
        # 增量模式把现有规则也列出来：用户要能看到「改完之后完整是什么样」
        produced = {entry['id'] for entry in draft}
        for rule in existing_rules:
            if rule['id'] in produced:
                continue
            try:
                evaluated = evaluate_rule(rule, records, ignore_patterns)
            except ValueError:
                evaluated = {'hits': 0, 'samples': [], 'overlap_ratio': 0.0}
            draft.append({
                'id': rule['id'], 'name': rule['name'], 'level': rule['level'],
                'level_label': log_rules.LEVEL_LABEL.get(rule['level'], rule['level']),
                'action': rule['action'],
                'action_label': log_rules.ACTION_LABEL.get(rule['action'], rule['action']),
                'match': rule['match'], 'hint': rule.get('hint', ''),
                'origin': 'existing', 'hits': evaluated['hits'],
                'samples': evaluated['samples'],
                'overlap_ratio': round(evaluated['overlap_ratio'], 3),
                'status': 'ok', 'reason': '', 'selected_default': True,
            })

    order = {'modified': 0, 'new': 1, 'unchanged': 2, 'existing': 3, 'dropped': 4}
    draft.sort(key=lambda entry: order.get(entry['origin'], 9))

    counts = {'new': 0, 'modified': 0, 'unchanged': 0, 'existing': 0, 'dropped': 0}
    for entry in draft:
        counts[entry['origin']] = counts.get(entry['origin'], 0) + 1

    # 过程诊断日志：界面「分析日志」区直接展示这些行，用户能看清每一步发生了什么
    analysis_log = [
        {'level': 'info', 'message': f'规则集：{profile["name"]}（{profile["id"]}）'},
        {'level': 'info', 'message': f'更新策略：{"增量补充" if mode == "incremental" else "整体重写"}'},
        {
            'level': 'info',
            'message': (
                f'日志扫描：{meta["files"]} 个文件 / {meta["records"]} 条记录'
                f'（含 {meta["error_lines"]} 条错误倾向记录）'
            ),
        },
        {
            'level': 'info',
            'message': f'样本摘要：{meta["samples"]} 行 / {meta["chars"]} 字符，'
                       f'格式 {meta["log_format"]}'
                       + ('（已截断，可缩小日志范围）' if meta['truncated'] else ''),
        },
        {
            'level': 'info',
            'message': f'调用模型：{result["model"]}，耗时 {result["elapsed_ms"] / 1000:.1f} 秒，'
                       f'token {result["usage"]["prompt_tokens"]}+{result["usage"]["completion_tokens"]}'
                       f'（总计 {result["usage"]["total_tokens"]}）',
        },
    ]
    if result['truncated']:
        analysis_log.append({
            'level': 'warn',
            'message': f'模型输出被截断（finish_reason={result["finish_reason"]}），'
                       f'只抢救回已写完的规则',
        })
    analysis_log.append({
        'level': 'info',
        'message': f'草案校验：模型给出 {len(raw_rules)} 条，可用 {len(draft)} 条，'
                   f'拒绝 {len(rejected)} 条，风险 {sum(1 for e in draft if e["status"] == "risky")} 条',
    })
    for item in rejected:
        analysis_log.append({
            'level': 'warn',
            'message': f'拒绝 {item.get("id", "?")}：{item.get("reason", "")}',
        })
    analysis_log.append({'level': 'ok', 'message': '分析完成，等待人工确认后才会写回规则文件'})

    return {
        'profile_id': profile['id'],
        'profile_name': profile['name'],
        'mode': mode,
        'log_path': str(log_path),
        'log': meta,
        'draft': draft,
        'rejected': rejected,
        'analysis_log': analysis_log,
        'raw_output': result['content'],
        'truncated': result['truncated'],
        'finish_reason': result['finish_reason'],
        'summary': {
            **counts,
            'rejected': len(rejected),
            'risky': sum(1 for entry in draft if entry['status'] == 'risky'),
            'total_after_apply': len(draft) - counts['dropped'],
        },
        'usage': result['usage'],
        'model': result['model'],
        'elapsed_ms': result['elapsed_ms'],
    }


def clean_rules(rules: list[dict], empty_hint: str = '没有勾选任何规则') -> list[dict]:
    """校验并规范化界面回传的规则列表，供试跑与写回共用。"""
    if not isinstance(rules, list) or not rules:
        raise AIAnalysisError(empty_hint)

    cleaned: list[dict] = []
    seen: set[str] = set()
    for index, item in enumerate(rules, start=1):
        if not isinstance(item, dict):
            raise AIAnalysisError(f'第 {index} 条规则格式不对')
        rule_id = str(item.get('id') or '').strip()
        if not rule_id:
            raise AIAnalysisError(f'第 {index} 条规则缺少 id')
        if rule_id in seen:
            raise AIAnalysisError(f'规则 id 重复：{rule_id}')
        seen.add(rule_id)

        level = str(item.get('level') or 'task').strip().lower()
        if level not in log_rules.LEVELS:
            raise AIAnalysisError(f'规则 {rule_id} 的 level 非法：{level}')
        action = str(item.get('action') or '').strip()
        if action not in log_rules.ACTION_LABEL:
            action = _default_action(level)

        match = str(item.get('match') or '').strip()
        if not match:
            raise AIAnalysisError(f'规则 {rule_id} 缺少 match')
        try:
            _compile(match)
        except ValueError as exc:
            raise AIAnalysisError(f'规则 {rule_id} 的{exc}') from exc

        try:
            hits = max(0, int(item.get('hits') or 0))
        except (TypeError, ValueError):
            hits = 0

        cleaned.append({
            'id': rule_id,
            'name': str(item.get('name') or rule_id).strip(),
            'level': level,
            'action': action,
            'match': match,
            'hits': hits,
            'hint': str(item.get('hint') or '').strip(),
        })
    return cleaned


def dry_run(profile_id: str, log_path: str, rules: list[dict]) -> dict:
    """在真实日志上试跑「即将写回的规则集」，不写任何文件。

    与 analyze 阶段的差异：analyze 用「现有规则」的 ignore 判断草案是否误伤；
    试跑用候选规则集自身的 ignore 规则作为误伤基准，模拟写回后的真实运行效果。
    逐条给出命中数、误伤比例、命中样例与试跑判定，并汇总是否建议写回。
    """
    cleaned = clean_rules(rules, '没有勾选任何规则，无法试跑')
    profile = log_rules.get_profile(profile_id)
    records, files, truncated = log_rules.load_records(log_path, profile.get('probe'))

    # 关键：用候选规则集自身的 ignore 规则做误伤基准（写回后真正生效的规则）
    ignore_patterns = [
        _compile(rule['match']) for rule in cleaned if rule['level'] == 'ignore'
    ]

    results: list[dict] = []
    for rule in cleaned:
        try:
            evaluated = evaluate_rule(rule, records, ignore_patterns)
        except ValueError as exc:
            results.append({
                **rule,
                'level_label': log_rules.LEVEL_LABEL.get(rule['level'], rule['level']),
                'action_label': log_rules.ACTION_LABEL.get(rule['action'], rule['action']),
                'hits': 0, 'samples': [], 'overlap_ratio': 0.0,
                'verdict': 'error', 'verdict_label': '规则错误',
                'reason': str(exc),
            })
            continue
        hits = evaluated['hits']
        ratio = round(evaluated['overlap_ratio'], 3)
        if rule['level'] == 'ignore':
            # ignore 规则本身就是「命中即放行」，不计误伤（否则它总会命中自己）
            verdict, verdict_label, reason = 'pass', '正常', ''
        elif hits <= 0:
            verdict, verdict_label = 'miss', '未命中'
            reason = '在当前日志上一次都没命中，写回后这条规则不会触发'
        elif ratio >= 0.6:
            verdict, verdict_label = 'risk', '误伤风险'
            reason = f'命中行里 {int(round(ratio * 100))}% 已被本规则集的 ignore 命中，可能误伤正常输出'
        else:
            verdict, verdict_label = 'pass', '正常'
            reason = ''
        results.append({
            **rule,
            'level_label': log_rules.LEVEL_LABEL.get(rule['level'], rule['level']),
            'action_label': log_rules.ACTION_LABEL.get(rule['action'], rule['action']),
            'hits': hits, 'samples': evaluated['samples'], 'overlap_ratio': ratio,
            'verdict': verdict, 'verdict_label': verdict_label, 'reason': reason,
        })

    order = {'risk': 0, 'error': 1, 'miss': 2, 'pass': 3}
    results.sort(key=lambda entry: order.get(entry['verdict'], 9))

    counts = {'pass': 0, 'risk': 0, 'miss': 0, 'error': 0}
    for entry in results:
        counts[entry['verdict']] = counts.get(entry['verdict'], 0) + 1

    run_log = [
        {'level': 'info', 'message': f'规则集：{profile["name"]}（{profile["id"]}）'},
        {'level': 'info', 'message': f'试跑日志：{len(files)} 个文件 / {len(records)} 条记录'},
        {'level': 'info', 'message': f'候选规则：{len(cleaned)} 条（含 {sum(1 for r in cleaned if r["level"] == "ignore")} 条 ignore 作为误伤基准）'},
        {'level': 'info', 'message': f'试跑结果：正常 {counts["pass"]} / 误伤风险 {counts["risk"]} / 未命中 {counts["miss"]} / 错误 {counts["error"]}'},
    ]
    for entry in results:
        if entry['verdict'] in ('risk', 'miss', 'error'):
            run_log.append({
                'level': 'warn',
                'message': f'{entry["verdict_label"]} {entry["id"]}：{entry["reason"]}',
            })
    if counts['risk'] or counts['error']:
        run_log.append({'level': 'warn', 'message': '存在风险规则，请逐条核对后再决定是否写回'})
    else:
        run_log.append({'level': 'ok', 'message': '试跑通过，人工确认无误后可写回规则文件'})

    return {
        'profile_id': profile['id'],
        'profile_name': profile['name'],
        'log_path': str(log_path),
        'log': {
            'files': len(files), 'records': len(records),
            'truncated': truncated,
            'file_names': [path.name for path in files[:8]],
        },
        'results': results,
        'run_log': run_log,
        'summary': {
            'total': len(results), **counts,
            'safe': counts['risk'] == 0 and counts['error'] == 0,
        },
    }


def apply_rules(profile_id: str, rules: list[dict]) -> dict:
    """把用户确认过的规则列表整体写回规则文件。

    Args:
        rules: 界面勾选后的完整列表（不是增量）。前端负责把「保留的现有规则」
            一并带上，这样写盘结果与界面上看到的完全一致。
    """
    cleaned = clean_rules(rules, '没有勾选任何规则，未做修改')
    return log_rules.replace_rules(profile_id, cleaned)


# ======================================================================
# AI 续跑声明草案（resume 段）—— 与日志规则草案分开的两条链路。
# 同样守三条约束：AI 不落盘、草案必须过校验、只发脱敏摘要。
# 续跑声明的效果要落在「哪些任务能被确认成功」上，所以试跑验证以
# 证据词/任务名在真实日志里的命中为准，而不是看正则是否合法。
# ======================================================================

_RESUME_FIELD_LABELS = {
    'adapter': '适配器',
    'period': '账本周期',
    'never_skip': '永不跳过的任务',
    'tasks': '单任务账本周期',
    'markers': '任务执行证据',
}
_RESUME_FIELDS = tuple(_RESUME_FIELD_LABELS)

# 日志格式 → 通常配套的适配器；只用于风险提示，不强制覆盖用户选择
_FORMAT_ADAPTER = {
    'bettergi': 'bettergi_onedragon',
    'maa': 'maa_direct_run',
    'one_dragon': 'zzz_onedragon',
}

_RESUME_SYSTEM_PROMPT = """你是「千机链」的失败重跑续跑配置工程师。千机链串行调度游戏自动化脚本，\
脚本失败重跑时，续跑机制读取日志判断「哪些任务已经确认成功」，从而跳过它们、只重跑没成功的。

你要读日志样本，产出一份续跑声明草案。只允许输出下面这五个字段：

- adapter：适配器 id，必须从我给出的「可用适配器」里选一个；拿不准就留空字符串。
- period：账本周期，只能是 daily（按天）或 weekly（按自然周）；拿不准用 daily。
- never_skip：永不跳过的任务名数组，支持 * 通配。只放「前提类」任务（切换账号、启动游戏这类一旦跳过后面就跑偏的任务）；没有就给空数组。
- tasks：任务名 → daily/weekly 的映射。只放周常任务（周本、每周秘境这类跨天重跑不该重做的）；没有就给空对象。
- markers：任务名 → 证据词数组。证据词用来确认「这一段确实是这个任务在做」，必须满足：
  1. 在日志样本里真实出现过的原文片段，不要凭空想象；
  2. 只属于这个任务，不和其他任务共用（会误判成功）；
  3. 证明任务做了实事，而不只是进了界面。
  没有可靠证据就给空对象——宁可不配，也不要给会误判成功的词。

硬性要求（不满足的程序会直接丢弃该字段）：
1. 不要输出 config_dir / log_dir / instance / port 这类路径或实例字段，它们由程序用默认值，不要猜。
2. 不要输出 enabled 开关，是否启用由人工决定。
3. tasks 的值只能是 daily 或 weekly；never_skip / markers 必须是数组 / 映射。
4. 任务名、证据词只依据样本里真实出现的文本，不要编造。

只输出 JSON，不要注释、不要 markdown 代码块：
{"resume": {"adapter": "...", "period": "daily", "never_skip": [], "tasks": {}, "markers": {}}, \
"reasons": {"adapter": "一句中文依据", "period": "...", "never_skip": "...", "tasks": "...", "markers": "..."}}"""


def _available_adapters() -> list[dict]:
    """本机已注册的续跑适配器自述；拿不到时返回空列表（不让分析崩掉）。"""
    try:
        from script_chainer.services import resume

        return resume.adapters()
    except Exception:  # pragma: no cover - 适配器缺失属打包问题
        return []


def build_resume_messages(
    config: AIConfig,
    adapters: list[dict],
    sample_text: str,
    meta: dict,
    current: dict,
) -> list[dict]:
    """按续跑声明的口径拼 system + user 两条消息。"""
    available = [
        {'id': item.get('id', ''), 'name': item.get('name', ''), 'desc': item.get('desc', '')}
        for item in adapters
    ]
    current_brief = {
        key: current[key] for key in _RESUME_FIELDS
        if key in current and current[key] not in (None, '', [], {})
    }
    payload = {
        'log_format': meta['log_format'],
        'records': meta['records'],
        'error_like_records': meta['error_lines'],
        'available_adapters': available,
        'current_resume': current_brief,
        'sample_note': (
            '下面是日志样本（已脱敏）。方括号里的时间与级别只作上下文；「⏎」表示原日志里的换行。'
            '现有声明仅供参考：正确且仍适用的保留，样本里找不到依据的不要照抄。'
        ),
        'sample': sample_text,
    }
    if config.prompt_extra:
        payload['domain_notes'] = config.prompt_extra
    return [
        {'role': 'system', 'content': _RESUME_SYSTEM_PROMPT},
        {'role': 'user', 'content': json.dumps(payload, ensure_ascii=False)},
    ]


def parse_resume_draft(text: str) -> tuple[dict, dict]:
    """把模型输出解析成 (resume 字段字典, 理由字典)。容错同规则草案。"""
    candidates = [m.group(1) for m in _FENCE.finditer(text)]
    candidates.append(text)
    payload: dict | None = None
    for raw in candidates:
        raw = raw.strip()
        if not raw:
            continue
        try:
            data = json.loads(raw)
        except ValueError:
            continue
        if isinstance(data, dict):
            payload = data
            break
    if payload is None:
        start, end = text.find('{'), text.rfind('}')
        if start >= 0 and end > start:
            try:
                data = json.loads(text[start:end + 1])
                if isinstance(data, dict):
                    payload = data
            except ValueError:
                pass
    if payload is None:
        raise AIAnalysisError(f'模型输出不是合法 JSON，无法解析续跑声明：{_short(text, 200)}')

    resume = payload.get('resume') or payload.get('declaration') or {}
    if not isinstance(resume, dict):
        raise AIAnalysisError('续跑声明的 resume 不是对象')
    # 兼容模型直接把五个字段铺在顶层的情况
    if not resume:
        resume = {key: payload[key] for key in _RESUME_FIELDS if key in payload}
    reasons = payload.get('reasons')
    if isinstance(reasons, str):
        reasons = {}
    if not isinstance(reasons, dict):
        reasons = {}
    return resume, reasons


def _text_list(value, limit: int = 40) -> tuple[list[str], bool]:
    """把值规整成去空、去重的字符串列表；第二项表示原值类型是否合法。"""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return [], False
    out: list[str] = []
    for item in value:
        text = str(item).strip()
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out, True


def clean_resume_draft(
    resume: dict,
    reasons: dict | None = None,
    log_format: str = 'plain',
    adapters: list[dict] | None = None,
) -> dict:
    """校验并规范化 AI 的续跑声明草案，产出可展示的字段报告（不写文件）。

    返回 ``draft``（可直接交给 ResumeRuleFields 编辑 / 写回）、``fields``
    （逐字段理由与状态）、``rejected``（被丢弃的字段）。
    """
    reasons = reasons if isinstance(reasons, dict) else {}
    adapters = adapters or []
    ids = {str(item.get('id') or '') for item in adapters}
    expected = _FORMAT_ADAPTER.get(str(log_format or ''))

    draft: dict = {}
    fields: list[dict] = []
    rejected: list[dict] = []

    def label(key: str) -> str:
        return _RESUME_FIELD_LABELS.get(key, key)

    def add_field(key: str, value, status: str, reason: str, *, show: bool = True) -> None:
        fields.append({
            'key': key, 'label': label(key), 'value': value,
            'status': status, 'reason': str(reasons.get(key) or reason or '').strip(),
        })
        if show and status in ('ok', 'risky'):
            draft[key] = value

    # adapter：必须用本机认识的平台；模型给错时按日志格式兜底，但标 risky 让人工确认
    raw_adapter = str(resume.get('adapter') or '').strip()
    if raw_adapter in ids:
        add_field('adapter', raw_adapter, 'ok', '本机已注册该适配器')
    else:
        fallback = expected if expected and expected in ids else ''
        if raw_adapter and not fallback:
            msg = f'模型给的适配器 {raw_adapter} 本机不认识，且无法从日志格式推断，请人工选择'
        elif fallback:
            msg = (f'模型给的适配器 {raw_adapter or "(空)"} 本机不可用，'
                   f'已按日志格式推断为 {fallback}，请确认')
        else:
            msg = '没有可用适配器，请人工选择'
        add_field('adapter', fallback, 'risky' if fallback else 'rejected', msg, show=bool(fallback))
        if not fallback:
            rejected.append({'key': 'adapter', 'label': label('adapter'),
                             'value': raw_adapter, 'reason': msg})

    # period：严格二值
    raw_period = str(resume.get('period') or '').strip().lower()
    if raw_period in ('daily', 'weekly'):
        add_field('period', raw_period, 'ok', '周期合法')
    else:
        msg = f'账本周期只能是 daily / weekly，模型给了 {raw_period or "(空)"}；按 daily 处理'
        add_field('period', 'daily', 'risky', msg)
        rejected.append({'key': 'period', 'label': label('period'),
                         'value': resume.get('period'), 'reason': msg})

    # never_skip：字符串数组
    if 'never_skip' in resume:
        items, valid = _text_list(resume.get('never_skip'))
        if valid:
            add_field('never_skip', items, 'ok', '前提任务名单')
        else:
            msg = '永不跳过的任务必须是数组，已忽略该字段'
            add_field('never_skip', [], 'rejected', msg, show=False)
            rejected.append({'key': 'never_skip', 'label': label('never_skip'),
                             'value': resume.get('never_skip'), 'reason': msg})

    # tasks：任务名 → daily/weekly
    if 'tasks' in resume:
        raw_tasks = resume.get('tasks')
        if isinstance(raw_tasks, dict):
            tasks: dict[str, str] = {}
            dropped: list[str] = []
            for name, value in raw_tasks.items():
                task = str(name).strip()
                period = str(value).strip().lower() if isinstance(value, str) else str(value or '').strip().lower()
                if not task:
                    continue
                if period in ('daily', 'weekly'):
                    tasks[task] = period
                else:
                    dropped.append(task)
            msg = '单任务周期合法'
            if dropped:
                msg += f'；已丢弃周期非法的任务：{"、".join(dropped)}'
            add_field('tasks', tasks, 'ok', msg)
        else:
            msg = '单任务账本周期必须是「任务名: daily/weekly」映射，已忽略该字段'
            add_field('tasks', {}, 'rejected', msg, show=False)
            rejected.append({'key': 'tasks', 'label': label('tasks'),
                             'value': raw_tasks, 'reason': msg})

    # markers：任务名 → 证据词数组
    if 'markers' in resume:
        raw_markers = resume.get('markers')
        if isinstance(raw_markers, dict):
            markers: dict[str, list[str]] = {}
            for name, words in raw_markers.items():
                task = str(name).strip()
                items, valid = _text_list(words)
                if task and valid and items:
                    markers[task] = items
            add_field('markers', markers, 'ok', '证据词名单（将在试跑里逐词验证命中）')
        else:
            add_field('markers', {}, 'rejected', '任务执行证据必须是「任务名 = 证据词」映射，已丢弃')

    return {'draft': draft, 'fields': fields, 'rejected': rejected}


def analyze_resume(profile_id: str, log_path: str) -> dict:
    """分析日志产出续跑声明草案（不写任何文件）。"""
    config = AIConfig()
    if not config.has_api_key:
        raise AIAnalysisError('还没有配置 API Key，请先到设置页填写并保存（本地模型可填任意占位符）')

    profile = log_rules.get_profile(profile_id)
    records, files, truncated = log_rules.load_records(log_path, profile.get('probe'))
    sample_text, meta = sample_log(records, config.max_sample_chars)
    meta['files'] = len(files)
    meta['file_names'] = [path.name for path in files[:8]]
    meta['scan_truncated'] = truncated

    adapters = _available_adapters()
    messages = build_resume_messages(config, adapters, sample_text, meta, profile.get('resume') or {})
    result = call_chat(config, messages)
    raw_resume, reasons = parse_resume_draft(result['content'])
    checked = clean_resume_draft(raw_resume, reasons, meta['log_format'], adapters)

    analysis_log = [
        {'level': 'info', 'message': f'规则集：{profile["name"]}（{profile["id"]}）'},
        {'level': 'info', 'message': f'续跑段现状：{"已声明 " + str((profile.get("resume") or {}).get("adapter")) if (profile.get("resume") or {}).get("adapter") else "未声明适配器"}'},
        {
            'level': 'info',
            'message': (f'日志扫描：{meta["files"]} 个文件 / {meta["records"]} 条记录'
                        f'（含 {meta["error_lines"]} 条错误倾向记录，格式 {meta["log_format"]}）'),
        },
        {
            'level': 'info',
            'message': f'样本摘要：{meta["samples"]} 行 / {meta["chars"]} 字符'
                       + ('（已截断，可缩小日志范围）' if meta['truncated'] else ''),
        },
        {'level': 'info', 'message': f'本机适配器：{len(adapters)} 个，已交给模型从中选择'},
        {
            'level': 'info',
            'message': f'调用模型：{result["model"]}，耗时 {result["elapsed_ms"] / 1000:.1f} 秒，'
                       f'token {result["usage"]["prompt_tokens"]}+{result["usage"]["completion_tokens"]}',
        },
    ]
    if result['truncated']:
        analysis_log.append({'level': 'warn', 'message': '模型输出被截断，声明可能不完整，建议调大最大输出 token 后重试'})
    for item in checked['fields']:
        level = 'ok' if item['status'] == 'ok' else 'warn'
        analysis_log.append({
            'level': level,
            'message': f'{item["label"]}（{item["status"]}）：{item["reason"] or "—"}',
        })
    for item in checked['rejected']:
        analysis_log.append({'level': 'warn', 'message': f'拒绝 {item["label"]}：{item["reason"]}'})
    analysis_log.append({'level': 'ok', 'message': '分析完成，等待人工确认；尚未写入规则文件'})

    return {
        'profile_id': profile['id'],
        'profile_name': profile['name'],
        'log_path': str(log_path),
        'log': meta,
        'draft': checked['draft'],
        'fields': checked['fields'],
        'rejected': checked['rejected'],
        'adapters': adapters,
        'analysis_log': analysis_log,
        'raw_output': result['content'],
        'truncated': result['truncated'],
        'usage': result['usage'],
        'model': result['model'],
        'elapsed_ms': result['elapsed_ms'],
    }


def _wildcard_pattern(text: str) -> re.Pattern | None:
    """把 never_skip 的通配名转成「子串命中」正则（* 匹配任意片段）。"""
    parts = [re.escape(part) for part in str(text or '').split('*')]
    if not parts or not any(parts):
        return None
    try:
        return re.compile('.*'.join(parts))
    except re.error:  # pragma: no cover - escape 后几乎不可能失败
        return None


def dry_run_resume(profile_id: str, log_path: str, resume: dict) -> dict:
    """用真实日志验证续跑声明，逐项给出能否生效的判定（不写文件）。

    续跑的效果是「哪些任务被确认成功」，因此判据是证据词/任务名在日志里
    的命中数：证据词 0 命中意味着该任务永远不会被确认成功，等于白配。
    路径、周期这类声明性字段不从日志判对错，只给说明。
    """
    if not isinstance(resume, dict) or not resume:
        raise AIAnalysisError('续跑声明为空，无法试跑')

    profile = log_rules.get_profile(profile_id)
    records, files, truncated = log_rules.load_records(log_path, profile.get('probe'))
    texts = ['\n'.join(rec['lines']) for rec in records if rec.get('lines')]

    adapters = _available_adapters()
    ids = {str(item.get('id') or '') for item in adapters}
    name_of = {str(item.get('id') or ''): str(item.get('name') or item.get('id') or '') for item in adapters}
    fmts = {rec.get('fmt') for rec in records if rec.get('fmt')}
    log_format = next(iter(fmts)) if len(fmts) == 1 else ('mixed' if fmts else 'plain')

    items: list[dict] = []

    def add(field: str, label: str, value, verdict: str, verdict_label: str,
            reason: str, hits: int = 0) -> None:
        items.append({
            'field': field, 'label': label, 'value': value,
            'verdict': verdict, 'verdict_label': verdict_label,
            'reason': str(reason or ''), 'hits': int(hits),
        })

    # 适配器：硬校验（本机是否注册）+ 软提示（与日志格式是否配套）
    adapter = str(resume.get('adapter') or '').strip()
    if not adapter:
        add('adapter', '适配器', adapter, 'error', '错误', '未选择适配器：重跑时不会启用续跑')
    elif adapter not in ids:
        add('adapter', '适配器', adapter, 'error', '错误', f'本机不认识适配器 {adapter}，运行器会按「不启用续跑」整条重跑')
    else:
        add('adapter', '适配器', adapter, 'pass', '正常', f'适配器可用：{name_of.get(adapter, adapter)}')
    expected = _FORMAT_ADAPTER.get(log_format)
    if adapter and expected and adapter != expected:
        add('adapter', '适配器', adapter, 'risk', '风险',
            f'日志格式是 {log_format}，通常与 {expected} 配套；当前声明 {adapter}，请确认是否为这份日志的工具')

    # 证据词：逐词在日志里查命中，0 命中 = 该任务无法被确认成功
    markers = resume.get('markers') if isinstance(resume.get('markers'), dict) else {}
    for name, words in markers.items():
        task = str(name).strip()
        word_list, _ = _text_list(words)
        for word in word_list:
            hits = sum(1 for text in texts if word in text)
            if hits:
                add('markers', task, word, 'pass', '正常', '证据词在日志里出现，可用于确认该任务', hits)
            else:
                add('markers', task, word, 'miss', '未命中',
                    '证据词在日志里一次都没出现：该任务将无法被确认成功，重跑时不会跳过', 0)

    # 永不跳过 / 单任务周期里的任务名：在日志里是否出现过（弱提示）
    never_skip, _ = _text_list(resume.get('never_skip'))
    for task in never_skip:
        pattern = _wildcard_pattern(task)
        hits = sum(1 for text in texts if pattern and pattern.search(text)) if pattern else 0
        if hits:
            add('never_skip', '永不跳过', task, 'pass', '正常', '任务名在日志里出现', hits)
        else:
            add('never_skip', '永不跳过', task, 'miss', '未命中',
                '日志里找不到这个任务名：可能名字不对，或本轮没有跑到该任务', 0)

    tasks = resume.get('tasks') if isinstance(resume.get('tasks'), dict) else {}
    for name, value in tasks.items():
        task = str(name).strip()
        hits = sum(1 for text in texts if task and task in text)
        if hits:
            add('tasks', task, value, 'pass', '正常', f'任务名在日志里出现，按 {value} 记账', hits)
        else:
            add('tasks', task, value, 'miss', '未命中',
                f'日志里找不到这个任务名：本轮没跑到它，无法验证 {value} 周期是否合适', 0)

    # 声明性字段：不从日志判对错，只列说明
    if 'period' in resume:
        add('period', '账本周期', resume.get('period'), 'pass', '声明',
            '账本周期是策略选择，不由日志决定；daily 按天失效，weekly 按自然周失效')

    order = {'error': 0, 'risk': 1, 'miss': 2, 'pass': 3}
    items.sort(key=lambda entry: order.get(entry['verdict'], 9))
    counts = {'pass': 0, 'risk': 0, 'miss': 0, 'error': 0}
    for entry in items:
        counts[entry['verdict']] = counts.get(entry['verdict'], 0) + 1

    run_log = [
        {'level': 'info', 'message': f'规则集：{profile["name"]}（{profile["id"]}）'},
        {'level': 'info', 'message': f'试跑日志：{len(files)} 个文件 / {len(records)} 条记录，格式 {log_format}'},
        {'level': 'info', 'message': f'验证项：{len(items)} 条（正常 {counts["pass"]} / 风险 {counts["risk"]} / 未命中 {counts["miss"]} / 错误 {counts["error"]}）'},
    ]
    for entry in items:
        if entry['verdict'] in ('error', 'risk', 'miss'):
            run_log.append({
                'level': 'warn',
                'message': f'{entry["verdict_label"]} {entry["label"]} {entry["value"]}：{entry["reason"]}',
            })
    if counts['error'] or counts['miss']:
        run_log.append({'level': 'warn', 'message': '存在无法生效的声明，请逐条核对后再决定是否写回'})
    else:
        run_log.append({'level': 'ok', 'message': '试跑通过，人工确认无误后可写回 resume 段'})

    return {
        'profile_id': profile['id'],
        'profile_name': profile['name'],
        'log_path': str(log_path),
        'log': {
            'files': len(files), 'records': len(records),
            'truncated': truncated, 'log_format': log_format,
            'file_names': [path.name for path in files[:8]],
        },
        'items': items,
        'run_log': run_log,
        'summary': {
            'total': len(items), **counts,
            'safe': counts['error'] == 0 and counts['miss'] == 0,
        },
    }
