from pydantic_settings import BaseSettings
from functools import lru_cache


class Settings(BaseSettings):
    # LLM
    anthropic_api_key: str

    # LangSmith
    langchain_tracing_v2: str = "true"
    langchain_api_key: str = ""
    langchain_project: str = "nexus"

    # GitHub
    github_token: str
    github_webhook_secret: str

    # Slack
    slack_bot_token: str
    slack_channel_id: str

    # Redis
    redis_url: str = "redis://localhost:6379"

    # App
    app_env: str = "development"
    log_level: str = "INFO"
    max_retries: int = 3
    watchdog_interval_seconds: int = 60
    processing_timeout_seconds: int = 300

    # Redis queue keys
    QUEUE_MAIN: str = "nexus:queue:main"
    QUEUE_PROCESSING: str = "nexus:queue:processing"
    QUEUE_DEAD_LETTER: str = "nexus:queue:dead_letter"

    class Config:
        env_file = ".env"
        extra = "ignore"


@lru_cache()
def get_settings() -> Settings:
    return Settings()
