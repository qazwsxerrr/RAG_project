"""src/rag_kb/core/config.py —— 全局配置中心：把 .env 收敛成强类型 Settings 并提供单例。

用 pydantic-settings 读取 .env 与环境变量，并据此拼出 database_url、pg_conninfo 两条连接串，
再通过带缓存的 get_settings() 向全项目提供唯一的配置入口。位于 core 基础层，不依赖项目内其他模块。
"""

import os
import json
from functools import lru_cache
from pathlib import Path
from typing import List, Optional
from urllib.parse import quote
from pydantic import BaseModel, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

# 寻找 .env 文件路径（优先环境变量 RAG_ENV_FILE，其次当前包根目录与工作区根目录）
CURRENT_DIR = Path(__file__).resolve().parent
PACKAGE_ROOT = CURRENT_DIR.parent.parent.parent  # backend
WORKSPACE_ROOT = PACKAGE_ROOT.parent              # RAG_project

_explicit_env = os.environ.get("RAG_ENV_FILE", "").strip()
if _explicit_env:
    ENV_PATH = Path(_explicit_env).expanduser()
else:
    ENV_PATH = PACKAGE_ROOT / ".env"
    if not ENV_PATH.exists():
        ENV_PATH = WORKSPACE_ROOT / ".env"

# 确保国内云端服务不被代理误拦截
DOMESTIC_DOMAINS = [
    "myqcloud.com",
    "aliyuncs.com",
    "mineru.net",
    "openxlab.org.cn",
    "shlab.tech",
    "siliconflow.cn",
    "siliconflow.com",
    "localhost",
    "127.0.0.1"
]
for env_var in ["NO_PROXY", "no_proxy"]:
    current = os.environ.get(env_var, "")
    current_list = [d.strip() for d in current.split(",") if d.strip()]
    for dom in DOMESTIC_DOMAINS:
        if dom not in current_list:
            current_list.append(dom)
    os.environ[env_var] = ",".join(current_list)

class Settings(BaseSettings):
    # ==================== 应用基础配置 ====================
    APP_NAME: str = "rag-kb"
    APP_ENV: str = "development"
    DEBUG: bool = True
    HOST: str = "0.0.0.0"
    PORT: int = 8001
    API_V1_PREFIX: str = "/api/v1"
    
    # 跨服务 JWT 鉴权配置 (Phase-6: RS256 + 强校验，严禁本地对称签名密钥)
    JWT_ALGORITHM: str = "RS256"
    JWT_PUBLIC_KEY: Optional[str] = None
    JWT_PUBLIC_KEY_PATH: Optional[str] = None
    JWT_JWKS_URL: Optional[str] = "http://127.0.0.1:8080/.well-known/jwks.json"
    JWT_ISSUER: str = "rag-admin"
    JWT_AUDIENCE: str = "rag-engine"
    STREAM_TICKET_TTL_SECONDS: int = 60
    STREAM_TICKET_SLIDING_TTL_SECONDS: int = 60
    STREAM_TICKET_MAX_LIFETIME_SECONDS: int = 3600
    AUTH_REVOCATION_TTL_SECONDS: int = 86400
    DATA_PARSED_DIR: str = str(WORKSPACE_ROOT / "data" / "parsed")
    DEFAULT_TENANT_ID: str = "default_tenant"

    # 模型密钥鉴权中心凭据托管 (Phase-6 §7: 内部租约换端点)
    AUTH_CENTER_BASE_URL: str = "http://127.0.0.1:8080"
    MODEL_KEY_SERVICE_ID: str = "rag-engine"
    MODEL_KEY_SERVICE_SECRET: str = "rag-engine-service-secret"

    CORS_ORIGINS: List[str] = [
        "http://localhost:5173",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "https://rag.sakivo.com"
    ]

    # ==================== 数据库配置 ====================
    # 严格直连真实 PostgreSQL 16 + pgvector，严禁本地 SQLite
    POSTGRES_USER: str = "postgres"
    POSTGRES_PASSWORD: str = "postgres_password"
    POSTGRES_HOST: str = "127.0.0.1"
    POSTGRES_PORT: int = 5432
    POSTGRES_DB: str = "rag_enterprise"
    DATABASE_URL: Optional[str] = None
    DB_POOL_SIZE: int = 20
    DB_MAX_OVERFLOW: int = 30
    DB_POOL_TIMEOUT: int = 30

    # ==================== Phase-8: Redis 高并发限流与异步削峰队列配置 ====================
    REDIS_URL: str = "redis://127.0.0.1:6379/0"
    INGEST_STREAM_KEY: str = "rag:stream:doc_ingest"
    INGEST_CONSUMER_GROUP: str = "rag_ingest_workers"
    INGEST_WORKER_CONCURRENCY: int = 3
    INGEST_MAX_AUTO_RETRIES: int = 1
    INGEST_PEL_IDLE_MS: int = 1_500_000
    MAX_UPLOAD_SIZE_MB: int = 100
    UPLOAD_DEDUP_LOCK_TTL_SECONDS: int = 15
    RATE_LIMIT_RETRIEVAL_PER_MINUTE: int = 30
    RATE_LIMIT_UPLOAD_PER_MINUTE: int = 20
    RATE_LIMIT_WINDOW_SECONDS: int = 60
    MAX_CONCURRENT_CHAT_STREAMS_PER_USER: int = 3
    ACTIVE_CHAT_STREAM_TTL_SECONDS: int = 180
    PIPELINE_MEMORY_HISTORY_LIMIT: int = 200
    PDF_RENDER_CONCURRENCY: int = 4

    # ==================== Phase-9: FastMCP 公共能力网关与 Agent 白名单配置 ====================
    RATE_LIMIT_MCP_PER_MINUTE: int = 60
    MCP_MAX_TOKENS_LIMIT: int = 4096
    MCP_AGENT_TOOL_POLICIES_JSON: Optional[str] = None

    def _build_postgres_url(self, scheme: str) -> str:
        user = quote(str(self.POSTGRES_USER), safe="")
        password = quote(str(self.POSTGRES_PASSWORD), safe="")
        db = quote(str(self.POSTGRES_DB), safe="")
        return f"{scheme}://{user}:{password}@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{db}"

    @property
    def async_database_url(self) -> str:
        """SQLAlchemy 异步连接串 (postgresql+asyncpg)"""
        raw = (self.DATABASE_URL or "").strip()
        if raw:
            if raw.startswith("postgresql+asyncpg://"):
                return raw
            if raw.startswith("postgresql://"):
                return "postgresql+asyncpg://" + raw[len("postgresql://"):]
            if raw.startswith("postgres://"):
                return "postgresql+asyncpg://" + raw[len("postgres://"):]
            return raw
        return self._build_postgres_url("postgresql+asyncpg")

    @property
    def pg_conninfo(self) -> str:
        """标准 libpq / LangGraph PostgresSaver 连接串 (postgresql://)"""
        raw = (self.DATABASE_URL or "").strip()
        if raw:
            if raw.startswith("postgresql+asyncpg://"):
                return "postgresql://" + raw[len("postgresql+asyncpg://"):]
            if raw.startswith("postgres://"):
                return "postgresql://" + raw[len("postgres://"):]
            return raw
        return self._build_postgres_url("postgresql")

    # ==================== 腾讯云 COS 配置 ====================
    # 严格接入真实腾讯云 COS 云端存储，私有读，严禁本地静态回退
    COS_SECRET_ID: str = ""
    COS_SECRET_KEY: str = ""
    COS_REGION: str = "ap-shanghai"
    COS_BUCKET: str = ""
    COS_KEY_PREFIX: str = "rag_storage"
    COS_SIGNED_URL_EXPIRES: int = 7200

    # ==================== MinerU 云端解析 API ====================
    MINERU_API_KEY: str = ""
    MINERU_API_URL: str = "https://mineru.net/api/v4"
    MINERU_MODEL_VERSION: str = "vlm"
    MINERU_TIMEOUT_SECONDS: int = 1200
    MINERU_POLL_INTERVAL: int = 5
    MINERU_PARSER_MODE: str = "auto"
    MINERU_AGENT_BASE_URL: str = "https://mineru.net/api/v1/agent"

    # ==================== 通用 LLM & VLM 配置 (OpenAI 协议，API Key 统一由 Java 鉴权中心托管) ====================
    BASE_URL: str = "http://47.115.228.28:23000/v1"
    MODEL_NAME: str = "Qwen3.8-27B"
    LLM_PROVIDER: Optional[str] = None
    LLM_API_BACKEND: str = "chat_completions"
    VLM_REASONING_EFFORT: Optional[str] = "low"
    VLM_MAX_OUTPUT_TOKENS: int = 128000

    @property
    def active_llm_api_backend(self) -> str:
        backend = (self.LLM_API_BACKEND or "chat_completions").strip().lower()
        if backend in ("responses", "response"):
            return "responses"
        return "chat_completions"

    @property
    def active_base_url(self) -> str:
        return (self.BASE_URL or "http://47.115.228.28:23000/v1").strip()

    @property
    def active_model_name(self) -> str:
        return self.MODEL_NAME.strip() or "Qwen3.8-27B"

    # ==================== 向量模型配置 (Dense & Sparse，API Key 统一由 Java 鉴权中心托管) ====================
    EMBEDDING_BASE_URL: str = "https://api.siliconflow.cn/v1"
    EMBEDDING_MODEL: str = "BAAI/bge-m3"
    EMBEDDING_DIM: int = 1024

    # ==================== 检索与重排配置 (API Key 统一由 Java 鉴权中心托管) ====================
    RERANK_ENABLED: bool = True
    RERANK_BASE_URL: str = "https://api.siliconflow.cn/v1"
    RERANK_MODEL: str = "BAAI/bge-reranker-v2-m3"
    RERANK_TOP_N: int = 20

    RETRIEVAL_RECALL_TOP_N: int = 20
    HYDE_TOP_N: int = 15
    HYDE_TIMEOUT_SECONDS: float = 90.0
    FUSE_TOP_N: int = 29
    RRF_K: int = 60
    FINAL_TOP_K: int = 5
    MMR_LAMBDA: float = 0.7
    CHAT_HISTORY_TURNS: int = 5

    # ==================== Phase-7: 多模型热切换与智能监控预警配置 ====================
    LLM_FALLBACKS_JSON: Optional[str] = None
    VLM_FALLBACKS_JSON: Optional[str] = None
    ALERT_WEBHOOK_URL: Optional[str] = None
    ALERT_ERROR_THRESHOLD: float = 5.0
    CIRCUIT_BREAKER_COOLDOWN_SECONDS: int = 300
    SLIDING_WINDOW_SIZE: int = 100
    SLIDING_WINDOW_SECONDS: int = 300
    CIRCUIT_BREAKER_MIN_CALLS: int = 5
    CIRCUIT_BREAKER_CONSECUTIVE_FAILURES: int = 3
    LLM_TTFT_TIMEOUT_SECONDS: float = 12.0
    LLM_NON_STREAM_TIMEOUT_SECONDS: float = 25.0

    @property
    def resilient_llm_config(self) -> "ResilientLLMConfig":
        return load_resilient_llm_config(self)

    model_config = SettingsConfigDict(
        env_file=str(ENV_PATH) if ENV_PATH.exists() else None,
        env_file_encoding="utf-8",
        extra="ignore"
    )

@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """获取强类型 Settings 单例"""
    return Settings()

settings: Settings = get_settings()

# ==================== Phase-7 模型节点配置与候选链数据模型 ====================

def derive_provider_from_url(base_url: str, explicit_provider: Optional[str] = None) -> str:
    """根据 base_url 与显式声明推导供应商厂商唯一标识 (Fail-Fast 规范)"""
    if explicit_provider and explicit_provider.strip():
        return explicit_provider.strip().lower()
    url_lower = (base_url or "").lower().strip()
    if "47.115.228.28" in url_lower or "qwen" in url_lower:
        return "qwen"
    if "siliconflow" in url_lower:
        return "siliconflow"
    if "deepseek" in url_lower:
        return "deepseek"
    if "dashscope" in url_lower or "aliyun" in url_lower:
        return "dashscope"
    if "bigmodel" in url_lower or "zhipu" in url_lower:
        return "zhipu"
    if "openai" in url_lower:
        return "openai"
    if "volces" in url_lower or "volcengine" in url_lower:
        return "volces"
    raise ValueError(f"【供应商推导失败】未知服务域名 '{base_url}'，必须显式在配置中指定 'provider'！")

class ModelNodeConfig(BaseModel):
    """单模型服务节点配置模型"""
    name: str                           # 节点唯一标识，如 "primary-default", "fallback-qwen"
    model: str                          # 实际模型名称
    base_url: str                       # 供应商接口 Base URL
    api_key: str = ""                   # API 密钥 (对外输出与日志中自动脱敏，支持运行时凭据注入)
    provider: Optional[str] = None      # 供应商标识，如 "qwen", "siliconflow", "deepseek", "dashscope", "zhipu", "openai"
    backend: str = "responses"          # "responses" 或 "chat_completions"
    weight: int = 100                   # 优先级权重 (越大优先级越高)
    is_active: bool = True              # 是否启用 (False 则路由时剔除)
    supports_vision: bool = False       # 是否支持多模态图像输入 (供 VLM 故障转移精确筛选)

    def masked_api_key(self) -> str:
        """敏感密钥脱敏展示"""
        if not self.api_key or len(self.api_key) <= 8:
            return f"[{self.provider or 'managed'}]-lease-active"
        return f"{self.api_key[:4]}****{self.api_key[-4:]}"

class ResilientLLMConfig(BaseModel):
    """具备弹性候选池与监控预警的 LLM 集群配置"""
    primary: ModelNodeConfig
    fallbacks: List[ModelNodeConfig] = Field(default_factory=list)
    alert_webhook_url: Optional[str] = None          # 告警 Webhook 地址
    error_threshold_percentage: float = 5.0          # 报警错误率阈值 (5%)
    sliding_window_size: int = 100                  # SLA 统计滑动窗口大小
    sliding_window_seconds: int = 300               # SLA 滑动时间窗口秒数 (默认 5 分钟)
    circuit_breaker_min_calls: int = 5              # 触发熔断的最小调用样本数
    circuit_breaker_consecutive_failures: int = 3   # 突发连续失败快速熔断阈值
    circuit_breaker_cooldown_seconds: int = 300     # 熔断冷却时间 (默认 5 分钟)
    ttft_timeout_seconds: float = 12.0              # 流式首字超时时间
    non_stream_timeout_seconds: float = 25.0        # 非流式超时时间

def _parse_fallback_nodes_json(raw_json: Optional[str], env_name: str, default_vision: bool = False) -> List[ModelNodeConfig]:
    """解析环境变量中的 JSON 候选池节点列表（格式非法直接 Fail-Fast 报错）"""
    if not raw_json or not raw_json.strip():
        return []
    try:
        items = json.loads(raw_json)
        if not isinstance(items, list):
            raise ValueError(f"{env_name} 必须是 JSON 数组")
        nodes: List[ModelNodeConfig] = []
        for item in items:
            node_dict = dict(item)
            if "provider" not in node_dict or not node_dict["provider"]:
                node_dict["provider"] = derive_provider_from_url(str(node_dict.get("base_url", "")))
            if default_vision and "supports_vision" not in node_dict:
                node_dict["supports_vision"] = True
            nodes.append(ModelNodeConfig(**node_dict))
        return nodes
    except Exception as e:
        raise ValueError(f"【配置解析失败】解析 {env_name} 异常: {e}") from e


def load_resilient_llm_config(cfg: Settings) -> ResilientLLMConfig:
    """从当前 settings 与环境变量动态组装高可用模型链 (Phase-6 §7.5: 节点仅声明 provider，运行时通过租约注入凭据)"""
    primary_provider = derive_provider_from_url(cfg.active_base_url, explicit_provider=cfg.LLM_PROVIDER)
    primary = ModelNodeConfig(
        name="primary-default",
        model=cfg.active_model_name,
        base_url=cfg.active_base_url,
        api_key="",
        provider=primary_provider,
        backend=cfg.active_llm_api_backend,
        weight=100,
        is_active=True,
        supports_vision=True
    )

    fallbacks: List[ModelNodeConfig] = _parse_fallback_nodes_json(cfg.LLM_FALLBACKS_JSON, "LLM_FALLBACKS_JSON")
    vlm_extra_fallbacks = _parse_fallback_nodes_json(cfg.VLM_FALLBACKS_JSON, "VLM_FALLBACKS_JSON", default_vision=True)

    # 若未配置独立 LLM_FALLBACKS_JSON，装配默认 SiliconFlow 高可用文本与视觉备选池
    if not fallbacks:
        sf_base_url = (cfg.RERANK_BASE_URL or cfg.EMBEDDING_BASE_URL or "https://api.siliconflow.cn/v1").strip()
        sf_provider = derive_provider_from_url(sf_base_url)
        fallbacks.extend([
            ModelNodeConfig(
                name="fallback-siliconflow-deepseek",
                model="deepseek-ai/DeepSeek-V3",
                base_url=sf_base_url,
                provider=sf_provider,
                backend="chat_completions",
                weight=90,
                is_active=True,
                supports_vision=False
            ),
            ModelNodeConfig(
                name="fallback-siliconflow-qwen",
                model="Qwen/Qwen2.5-72B-Instruct",
                base_url=sf_base_url,
                provider=sf_provider,
                backend="chat_completions",
                weight=80,
                is_active=True,
                supports_vision=False
            ),
            ModelNodeConfig(
                name="fallback-siliconflow-qwen3-vl-32b",
                model="Qwen/Qwen3-VL-32B-Instruct",
                base_url=sf_base_url,
                provider=sf_provider,
                backend="chat_completions",
                weight=75,
                is_active=True,
                supports_vision=True
            ),
            ModelNodeConfig(
                name="fallback-siliconflow-qwen3-vl-8b",
                model="Qwen/Qwen3-VL-8B-Instruct",
                base_url=sf_base_url,
                provider=sf_provider,
                backend="chat_completions",
                weight=70,
                is_active=True,
                supports_vision=True
            ),
        ])

    # 合并独立配置的 VLM_FALLBACKS_JSON 视觉备选节点（按节点 name 去重覆盖）
    if vlm_extra_fallbacks:
        existing_names = {n.name for n in fallbacks}
        for v_node in vlm_extra_fallbacks:
            if v_node.name in existing_names:
                fallbacks = [v_node if n.name == v_node.name else n for n in fallbacks]
            else:
                fallbacks.append(v_node)
                existing_names.add(v_node.name)

    # Phase-6 §9 风险缓解：启动断言备用模型池与主模型节点均具备合法 provider 声明
    for node in [primary] + fallbacks:
        if not node.provider or not node.provider.strip():
            raise RuntimeError(f"【配置断言失败】模型节点 [{node.name}] 未声明合法的 provider，拒绝装配！")

    return ResilientLLMConfig(
        primary=primary,
        fallbacks=fallbacks,
        alert_webhook_url=cfg.ALERT_WEBHOOK_URL,
        error_threshold_percentage=cfg.ALERT_ERROR_THRESHOLD,
        sliding_window_size=cfg.SLIDING_WINDOW_SIZE,
        sliding_window_seconds=cfg.SLIDING_WINDOW_SECONDS,
        circuit_breaker_min_calls=cfg.CIRCUIT_BREAKER_MIN_CALLS,
        circuit_breaker_consecutive_failures=cfg.CIRCUIT_BREAKER_CONSECUTIVE_FAILURES,
        circuit_breaker_cooldown_seconds=cfg.CIRCUIT_BREAKER_COOLDOWN_SECONDS,
        ttft_timeout_seconds=cfg.LLM_TTFT_TIMEOUT_SECONDS,
        non_stream_timeout_seconds=cfg.LLM_NON_STREAM_TIMEOUT_SECONDS
    )

