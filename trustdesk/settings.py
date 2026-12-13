from typing import Literal

from pydantic import Field, HttpUrl, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")
    database_url: str = "postgresql+psycopg://trustdesk:trustdesk@localhost:55433/trustdesk"
    redis_url: str = "redis://localhost:6379/0"
    ai_provider: Literal["auto", "demo", "openrouter"] = "auto"
    openrouter_api_key: SecretStr = SecretStr("")
    openrouter_model: str = "openai/gpt-4.1-mini"
    openrouter_backup_model: str = "anthropic/claude-sonnet-4.6"
    backup_chat_url: HttpUrl | None = None
    backup_chat_key: SecretStr = SecretStr("")
    openrouter_embedding_model: str = "openai/text-embedding-3-small"
    agent_password: str
    manager_password: str
    jwt_secret: str
    local_safety_models: bool = False
    local_reranker: bool = False
    heading_bonus: float = Field(default=0.0002, ge=0, le=0.003)
    rrf_constant: int = Field(default=60, ge=1)
    semantic_weight: float = Field(default=1.0, gt=0, le=5)
    eager_jobs: bool = False
    retrieval_k: int = Field(default=8, ge=1, le=30)
    candidate_limit: int = Field(default=30, ge=8, le=100)
    max_cosine_distance: float = Field(default=0.65, ge=0, le=2)
    min_keyword_rank: float = Field(default=0.01, ge=0)
    context_tokens: int = Field(default=16384, ge=4096)
    backup_context_tokens: int = Field(default=16384, ge=4096)
    provider_timeout: float = Field(default=20, gt=0, le=120)
    max_ai_calls: int = Field(default=7, ge=2)
    circuit_failures: int = Field(default=5, ge=1)
    circuit_seconds: int = Field(default=30, ge=1)
    # Optional named accounts replace shared demo logins when configured.
    accounts: dict[str, dict] = Field(default_factory=dict, repr=False)
    minimize_ticket_storage: bool = False

    @field_validator("accounts")
    @classmethod
    def check_accounts(cls, accounts):
        for username, account in accounts.items():
            customers = account.get("customer_ids", [])
            if (not username or len(username) > 80 or account.get("role") not in {"agent", "manager"}
                    or not str(account.get("password_hash", "")).startswith("$argon2")
                    or not isinstance(customers, list) or not all(isinstance(key, str) for key in customers)):
                raise ValueError("Named accounts require a role, Argon2 hash and optional customer ID list")
        return accounts

    @model_validator(mode="after")
    def validate_gateway(self):
        if self.backup_chat_url and (self.backup_chat_url.scheme != "https" or
                                     not self.backup_chat_key.get_secret_value()):
            raise ValueError("Independent backup requires HTTPS and a dedicated key")
        if self.retrieval_k > self.candidate_limit:
            raise ValueError("RETRIEVAL_K exceeds CANDIDATE_LIMIT")
        return self

    @property
    def active_provider(self) -> str:
        if self.ai_provider != "auto":
            return self.ai_provider
        return "openrouter" if self.openrouter_api_key.get_secret_value() else "demo"


settings = Settings()
