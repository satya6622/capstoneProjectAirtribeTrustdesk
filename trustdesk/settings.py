from typing import Literal

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = "postgresql+psycopg://trustdesk:trustdesk@localhost:5432/trustdesk"
    redis_url: str = "redis://localhost:6379/0"
    ai_provider: Literal["auto", "demo", "gemini", "openrouter"] = "auto"
    openrouter_api_key: SecretStr = SecretStr("")
    openrouter_model: str = "openai/gpt-4.1-mini"
    openrouter_embedding_model: str = "openai/text-embedding-3-small"
    gemini_api_key: str = ""
    gemini_model: str = "gemini-2.5-flash"
    embedding_model: str = "gemini-embedding-001"
    agent_password: str
    manager_password: str
    jwt_secret: str
    local_safety_models: bool = False
    local_reranker: bool = False
    eager_jobs: bool = False


    @property
    def active_provider(self) -> str:
        if self.ai_provider != "auto":
            return self.ai_provider
        if self.openrouter_api_key.get_secret_value():
            return "openrouter"
        return "gemini" if self.gemini_api_key else "demo"


settings = Settings()
