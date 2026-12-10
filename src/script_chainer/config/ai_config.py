"""AI 模型配置：接口地址、密钥与调用参数，落在 ``config/ai.yml``。

只走 OpenAI 兼容协议（``POST {base_url}/chat/completions``），因此云端
（DeepSeek / 通义 / Moonshot / OpenAI）与本地离线端点（Ollama、LM Studio、
vLLM、内网网关）用的是同一套配置，不需要按厂商分支。

密钥安全：默认用 Windows DPAPI 加密后落盘（``dpapi:`` 前缀的 base64），
密文绑定「当前用户 + 当前机器」，把 ai.yml 拷到别的电脑或别的账户下解不开。
读取时解密回明文供请求使用，接口只回显掩码，界面上拿不到完整密钥。
非 Windows 环境（开发机 / CI）退化成 ``plain:`` 前缀的 base64 —— 那只是
为了测试不崩，真实部署永远走 DPAPI。
"""

from __future__ import annotations

import base64
import binascii

from one_dragon.base.config.yaml_config import YamlConfig

UPDATE_MODES: tuple[str, ...] = ('incremental', 'rewrite')
"""规则更新策略：

- ``incremental``：增量补充。把现有规则集一并交给模型，只允许它补缺失的失败
  模式，人工调过的阈值不会被冲掉；
- ``rewrite``：整体重写。模型给出完整规则集，界面按 id 与现有规则做差异对比，
  删改都要人工确认。
"""

UPDATE_MODE_LABEL: dict[str, str] = {
    'incremental': '增量补充',
    'rewrite': '整体重写',
}

DEFAULT_UPDATE_MODE = 'incremental'
DEFAULT_BASE_URL = 'https://api.deepseek.com/v1'
DEFAULT_MODEL = 'deepseek-chat'
DEFAULT_TIMEOUT_SECONDS = 300
"""本地推理模型（DeepSeek V4.1 Flash 等）一次分析会产生近 2 万 reasoning
token，120 秒经常不够。云端模型通常十几秒就返回，调大上限不会拖慢它们。"""
DEFAULT_TEMPERATURE = 0.2
DEFAULT_MAX_TOKENS = 4000
DEFAULT_MAX_SAMPLE_CHARS = 24000
"""送给模型的日志摘要上限（字符）。一份 MAA 日志动辄上百万行，
不设上限等于把额度直接烧光。"""

_DECRYPT_PREFIX = 'dpapi:'
_PLAIN_PREFIX = 'plain:'


def encrypt_secret(text: str) -> str:
    """把明文密钥转成可落盘的密文串；空串返回空串。"""
    value = str(text or '')
    if not value:
        return ''
    try:
        import win32crypt  # pywin32，仅 Windows 提供

        blob = win32crypt.CryptProtectData(
            value.encode('utf-8'), 'ScriptChainer-AI-Key', None, None, None, 0,
        )
        return _DECRYPT_PREFIX + base64.b64encode(blob).decode('ascii')
    except Exception:
        # 非 Windows / pywin32 缺失：退化为 base64，保证配置仍可用
        return _PLAIN_PREFIX + base64.b64encode(value.encode('utf-8')).decode('ascii')


def decrypt_secret(blob: str) -> str:
    """把落盘串还原成明文；无法解密时返回空串（视为未配置密钥）。"""
    value = str(blob or '')
    if not value:
        return ''
    if value.startswith(_DECRYPT_PREFIX):
        try:
            import win32crypt

            raw = base64.b64decode(value[len(_DECRYPT_PREFIX):])
            # CryptUnprotectData 返回 (description, plaintext)，顺序与 Protect 相反
            _desc, text = win32crypt.CryptUnprotectData(raw, None, None, None, 0)
            return text.decode('utf-8', errors='ignore')
        except Exception:
            return ''
    if value.startswith(_PLAIN_PREFIX):
        try:
            return base64.b64decode(value[len(_PLAIN_PREFIX):]).decode('utf-8', errors='ignore')
        except (binascii.Error, ValueError):
            return ''
    # 用户手改配置写成明文时也认，下次保存会自动加密
    return value


def mask_secret(text: str) -> str:
    """密钥掩码：保留首 3 位与末 4 位，中间打星。"""
    value = str(text or '')
    if not value:
        return ''
    if len(value) <= 8:
        return '****'
    return f'{value[:3]}****{value[-4:]}'


class AIConfig(YamlConfig):
    """AI 模型设置，落在 `config/ai.yml`。"""

    def __init__(self, is_mock: bool = False):
        YamlConfig.__init__(
            self,
            'ai',
            is_mock=is_mock, sample=False, copy_from_sample=False,
        )

    # ------------------------------------------------------------------
    # 基础字段
    # ------------------------------------------------------------------

    @property
    def enabled(self) -> bool:
        """是否启用 AI 分析。关闭后界面仍可保存配置，但不允许发起分析。"""
        return self.get('enabled', False) is True

    @enabled.setter
    def enabled(self, new_value: bool) -> None:
        self.update('enabled', bool(new_value))

    @property
    def base_url(self) -> str:
        """接口地址，允许带或不带 /v1，也允许直接写到 /chat/completions。"""
        value = str(self.get('base_url', '') or '').strip()
        return value or DEFAULT_BASE_URL

    @base_url.setter
    def base_url(self, new_value: str) -> None:
        self.update('base_url', str(new_value or '').strip())

    @property
    def chat_url(self) -> str:
        """补全成完整的 chat/completions 地址。

        Ollama 的 OpenAI 兼容层在 ``/v1``，vLLM 在 ``/v1``，部分网关直接给
        ``.../chat/completions``。三种写法都认，避免用户被 URL 卡住。
        """
        base = self.base_url.rstrip('/')
        if base.endswith('/chat/completions'):
            return base
        return f'{base}/chat/completions'

    @property
    def model(self) -> str:
        value = str(self.get('model', '') or '').strip()
        return value or DEFAULT_MODEL

    @model.setter
    def model(self, new_value: str) -> None:
        self.update('model', str(new_value or '').strip())

    @property
    def api_key(self) -> str:
        """解密后的明文密钥；调用时使用，不对外返回。"""
        return decrypt_secret(str(self.get('api_key', '') or ''))

    @api_key.setter
    def api_key(self, new_value: str) -> None:
        self.update('api_key', encrypt_secret(new_value))

    def clear_api_key(self) -> None:
        if 'api_key' in self.data:
            self.data.pop('api_key', None)
            self.save()

    @property
    def has_api_key(self) -> bool:
        return bool(self.api_key)

    @property
    def masked_api_key(self) -> str:
        return mask_secret(self.api_key)

    # ------------------------------------------------------------------
    # 调用参数
    # ------------------------------------------------------------------

    @property
    def timeout_seconds(self) -> int:
        return self._int('timeout_seconds', DEFAULT_TIMEOUT_SECONDS, minimum=10)

    @property
    def temperature(self) -> float:
        try:
            value = float(self.get('temperature', DEFAULT_TEMPERATURE))
        except (TypeError, ValueError):
            return DEFAULT_TEMPERATURE
        return min(2.0, max(0.0, value))

    @property
    def max_tokens(self) -> int:
        return self._int('max_tokens', DEFAULT_MAX_TOKENS, minimum=256)

    @property
    def max_sample_chars(self) -> int:
        return self._int('max_sample_chars', DEFAULT_MAX_SAMPLE_CHARS, minimum=2000)

    @property
    def verify_ssl(self) -> bool:
        """自签证书的内网端点需要关掉校验才能连上，默认开启。"""
        return self.get('verify_ssl', True) is not False

    @property
    def update_mode(self) -> str:
        value = str(self.get('update_mode', DEFAULT_UPDATE_MODE) or '').strip().lower()
        return value if value in UPDATE_MODES else DEFAULT_UPDATE_MODE

    @update_mode.setter
    def update_mode(self, new_value: str) -> None:
        value = str(new_value or '').strip().lower()
        self.update('update_mode', value if value in UPDATE_MODES else DEFAULT_UPDATE_MODE)

    @property
    def prompt_extra(self) -> str:
        """附加提示词：用户可写「这台机器的日志里 XX 是正常的」这类领域知识。"""
        return str(self.get('prompt_extra', '') or '').strip()

    def _int(self, key: str, default: int, minimum: int = 0) -> int:
        try:
            value = int(self.get(key, default))
        except (TypeError, ValueError):
            return default
        return max(minimum, value)
