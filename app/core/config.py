"""全局配置。所有配置均可通过 .env 或环境变量覆盖。"""
from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]
DATA_DIR = BASE_DIR / "data"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ---------- 应用 ----------
    app_name: str = "AISQL 端云一体数据查询智能体"
    app_version: str = "0.1.0"
    debug: bool = False
    log_level: str = "INFO"
    api_prefix: str = "/api"
    cors_origins: str = "*"
    max_question_chars: int = 2000
    history_turns: int = 6

    # ---------- DeepSeek ----------
    deepseek_api_key: str = ""
    deepseek_base_url: str = "https://api.deepseek.com"
    deepseek_model: str = "deepseek-chat"
    llm_offline: bool = False
    llm_mock: bool = False
    llm_temperature: float = 0.0
    llm_timeout_seconds: float = 90.0
    llm_max_retries: int = 2
    llm_max_steps: int = 6
    llm_max_concurrency: int = 8
    llm_max_tokens: int = 2048
    agent_mode: str = "agent"  # agent | pipeline

    # ---------- 数据库 ----------
    business_db_url: str = f"sqlite:///{DATA_DIR / 'business.db'}"
    app_db_url: str = f"sqlite:///{DATA_DIR / 'app.db'}"
    db_pool_size: int = 5
    db_max_overflow: int = 10
    sql_timeout_seconds: int = 10
    sql_max_rows: int = 500
    sql_slow_threshold_ms: int = 1000

    # ---------- 向量库 / Embedding ----------
    vector_backend: str = "auto"  # auto | chroma | sqlite
    chroma_dir: Path = DATA_DIR / "chroma"
    embedding_provider: str = "hash"  # hash | st | chroma
    embedding_model: str = "BAAI/bge-small-zh-v1.5"
    embedding_dim: int = 512
    embedding_batch_size: int = 32
    hf_endpoint: str = ""

    # ---------- 语义缓存 ----------
    cache_enabled: bool = True
    cache_ttl_seconds: int = 3600
    cache_similarity_threshold: float = 0.90
    # 轻量 hash 向量的余弦分布偏低，单独使用更低的阈值（仍有问题签名兜底）
    cache_similarity_threshold_hash: float = 0.52
    cache_dir: Path = DATA_DIR / "cache"
    cache_max_entries: int = 5000
    cache_max_rows: int = 200

    # ---------- RAG ----------
    rag_dir: Path = DATA_DIR / "knowledge"
    rag_chunk_size: int = 500
    rag_chunk_overlap: int = 80
    rag_top_k: int = 4
    rag_min_score: float = 0.10

    # ---------- 意图 / 检索 ----------
    schema_top_k: int = 5
    intent_rule_fast_path: float = 0.85

    # ---------- SQL 模板 ----------
    template_first: bool = True
    template_file: Path = DATA_DIR / "templates" / "library.json"
    template_selector_mode: str = "llm"  # llm | off
    template_confidence_threshold: float = 0.5

    # ---------- 认证与写操作 ----------
    auth_enabled: bool = True
    auth_require_read: bool = False
    auth_token_ttl_hours: int = 12
    bootstrap_admin_username: str = "admin"
    bootstrap_admin_password: str = ""
    write_enabled: bool = True
    write_proposal_ttl_seconds: int = 900
    write_lock_timeout_seconds: float = 30.0
    write_max_waiting: int = 32

    # ---------- 并发与限流 ----------
    rate_limit_rpm: int = 30
    rate_limit_burst: int = 10
    max_queue_size: int = 64
    queue_timeout_seconds: float = 30.0

    # ---------- 其它 ----------
    enable_llm_sql_analysis: bool = False
    admin_token: str = ""

    # ---------- 校验 ----------
    @field_validator("chroma_dir", "cache_dir", "rag_dir", "template_file", mode="after")
    @classmethod
    def _resolve_path(cls, value: Path) -> Path:
        return value if value.is_absolute() else (BASE_DIR / value).resolve()

    @field_validator("business_db_url", "app_db_url", mode="after")
    @classmethod
    def _resolve_sqlite_url(cls, value: str) -> str:
        # 把 sqlite:///./data/x.db 变成绝对路径，避免受启动目录影响
        prefix = "sqlite:///"
        if value.startswith(prefix) and not value.startswith("sqlite:////"):
            rel = value[len(prefix):]
            if rel in (":memory:", "") or rel.startswith("file:"):
                return value
            return f"{prefix}{(BASE_DIR / rel).resolve()}"
        return value

    # ---------- 派生属性 ----------
    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def llm_ready(self) -> bool:
        return self.runtime_llm_mode != "offline"

    @property
    def runtime_llm_mode(self) -> str:
        if self.llm_offline:
            return "offline"
        if self.llm_mock:
            return "mock"
        return "deepseek" if self.deepseek_api_key.strip() else "offline"

    @property
    def is_sqlite(self) -> bool:
        return self.business_db_url.startswith("sqlite")

    def ensure_dirs(self) -> None:
        for path in (DATA_DIR, self.chroma_dir, self.cache_dir, self.rag_dir,
                     Path(self.template_file).parent):
            Path(path).mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()


def reset_settings_cache() -> None:
    """仅用于测试在修改环境变量后重新加载配置。"""
    get_settings.cache_clear()
