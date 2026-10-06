from functools import lru_cache

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    app_name: str = "Zizzet AI Lead Recovery Engine"
    database_url: str = "postgresql+psycopg://postgres:postgres@localhost:5432/leadrecovery"

    llm_provider: str = "mock"  # mock | openai_compat
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_model: str = ""
    llm_timeout_seconds: float = 20
    llm_sync_max_retries: int = 1
    prompt_version: str = "lead_analysis_v1"

    queue_max_attempts: int = 5
    queue_backoff_base_seconds: float = 2
    queue_backoff_cap_seconds: float = 300
    job_visibility_timeout_seconds: int = 300
    worker_poll_seconds: float = 1
    run_embedded_worker: bool = False

    priority_high_min: int = 70
    priority_medium_min: int = 40
    inactive_after_days: int = 7

    log_level: str = "INFO"
    # "tenant_name:api_key,tenant_name:api_key" — seeded at startup, only hashes stored.
    demo_tenants: str = ""

    @field_validator("database_url")
    @classmethod
    def use_psycopg_driver(cls, v: str) -> str:
        # Hosting providers hand out postgres:// URLs; SQLAlchemy needs the psycopg driver.
        for prefix in ("postgres://", "postgresql://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix) :]
        return v


@lru_cache
def get_settings() -> Settings:
    return Settings()
