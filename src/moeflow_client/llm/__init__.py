"""客户端本地 LLM 能力（Ollama / OpenAI 兼容 / Anthropic 原生），配置只存本地。

* `config.py`    —— 老 `config.toml [llm]` 兼容单配置（不写 Key；Key 在 secrets）；
* `providers.py` —— 十家模型商目录（默认 base URL / 参数模板 / 视觉策略 / URL 拼装）；
* `profiles.py`  —— **P0 模型商管理**：多配置 / 别名 / 勾选模型 / 视觉标记 / 迁移；
* `secrets.py`   —— 独立 `secrets.json`（只写不读、可替换 SecretStore、预留 DPAPI）；
* `service.py`   —— 健康探测 / 对话转发（**强制显式 `think`**）/ 测试连接 / 拉模型。

⚠️ 本包不接触线上服务器（`/api` 反代是另一条路），LLM 配置与 Key 永不上传。
"""

from .config import (
    DEFAULT_BASE_URL,
    DEFAULT_MODEL,
    DEFAULT_PROVIDER,
    DEFAULT_TIMEOUT_S,
    LlmConfig,
    LlmConfigError,
    load_llm_config,
    save_llm_config,
)
from .profiles import (
    ModelEntry,
    Profile,
    ProfileCreateRequest,
    ProfileDraftRequest,
    ProfileStore,
    ProfileUpdateRequest,
    resolve_model_entry,
)
from .providers import (
    DEFAULT_PROVIDER as CATALOG_DEFAULT_PROVIDER,
    PROVIDERS,
    ProviderSpec,
    get_provider,
    list_providers,
    resolve_vision,
)
from .secrets import (
    FileSecretStore,
    SecretError,
    SecretStore,
    create_secret_store,
    mask_secret,
)
from .service import (
    ChatMessage,
    LlmChatRequest,
    LlmConfigUpdate,
    LlmHealthRequest,
    LlmService,
    build_anthropic_payload,
    build_ollama_payload,
    build_openai_payload,
    build_profile_payload,
    normalize_llm_response,
    normalize_profile_response,
)

__all__ = [
    "CATALOG_DEFAULT_PROVIDER",
    "ChatMessage",
    "DEFAULT_BASE_URL",
    "DEFAULT_MODEL",
    "DEFAULT_PROVIDER",
    "DEFAULT_TIMEOUT_S",
    "FileSecretStore",
    "LlmChatRequest",
    "LlmConfig",
    "LlmConfigError",
    "LlmConfigUpdate",
    "LlmHealthRequest",
    "LlmService",
    "ModelEntry",
    "PROVIDERS",
    "Profile",
    "ProfileCreateRequest",
    "ProfileDraftRequest",
    "ProfileStore",
    "ProfileUpdateRequest",
    "ProviderSpec",
    "SecretError",
    "SecretStore",
    "build_anthropic_payload",
    "build_ollama_payload",
    "build_openai_payload",
    "build_profile_payload",
    "create_secret_store",
    "get_provider",
    "list_providers",
    "load_llm_config",
    "mask_secret",
    "normalize_llm_response",
    "normalize_profile_response",
    "resolve_model_entry",
    "resolve_vision",
    "save_llm_config",
]