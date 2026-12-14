from os import getenv
from pathlib import Path
from typing import Literal

from pydantic import AliasChoices, Field, HttpUrl, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="TRIP_", env_file=".env", env_ignore_empty=True, extra="ignore"
    )

    map_provider: Literal["demo", "amap"] = "demo"
    llm_provider: Literal["qwen", "deepseek", "modelscope"] = "qwen"
    qwen_api_key: SecretStr | None = Field(
        default=None,
        validation_alias=AliasChoices("TRIP_QWEN_API_KEY", "DASHSCOPE_API_KEY", "qwen_api_key"),
    )
    qwen_base_url: HttpUrl = HttpUrl("https://dashscope.aliyuncs.com/compatible-mode/v1")
    qwen_model: str = "qwen-plus"
    qwen_trust_env: bool = True
    modelscope_api_key: SecretStr | None = None
    modelscope_model: str = "Qwen/Qwen3.5-35B-A3B"
    deepseek_api_key: SecretStr | None = None
    deepseek_model: str = "deepseek-flash"
    amap_api_key: SecretStr | None = None
    amap_js_key: SecretStr | None = None
    amap_js_security_code: SecretStr | None = None
    database_url: str = "sqlite:///./trip_assistant.db"
    api_url: str = "http://127.0.0.1:8000"
    state_dir: Path = Path(".travel-agent")
    postgres_dsn: SecretStr | None = None
    embedding_url: HttpUrl | None = None
    reranker_url: HttpUrl | None = None
    prompt_version: Literal["v1", "v2"] = "v2"
    agent_strategy: Literal["single", "supervisor"] = "single"
    context_strategy: Literal["dynamic", "full"] = "dynamic"
    replan_strategy: Literal["local", "full"] = "local"
    retrieval_strategy: Literal["hybrid", "vector"] = "hybrid"
    parallel_tools: bool = True
    cache_ttl: float = Field(60, ge=0)
    model_calls: int = Field(5, ge=1)
    repair_limit: int = Field(2, ge=0, le=4)
    allowed_tools: list[str] | None = None
    token_budget: int | None = Field(default=None, ge=128)
    langfuse_url: HttpUrl | None = None
    langfuse_public_key: SecretStr | None = None
    langfuse_secret_key: SecretStr | None = None
    workspace_enabled: bool = True
    log_file: Path = Path("logs/api.log")

    @model_validator(mode="after")
    def validate_provider(self):
        if self.map_provider == "amap" and not self.amap_api_key:
            raise ValueError("选择 amap 时需要配置 TRIP_AMAP_API_KEY")
        if not self.database_url.startswith(("sqlite://", "sqlite+pysqlite://")):
            raise ValueError("项目使用 SQLite，请设置 SQLite 数据库地址")
        return self


def runtime_settings() -> Settings:
    if getenv("TRIP_LAUNCH_DEMO") == "1":
        return Settings(_env_file=None)
    return Settings()
