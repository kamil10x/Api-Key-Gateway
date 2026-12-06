from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings

MIN_SECRET_LENGTH = 16


class Settings(BaseSettings):
    database_url: str
    redis_url: str
    key_pepper: SecretStr
    admin_token: SecretStr
    rotation_grace_seconds: int = 86400
    redis_timeout_seconds: float = 0.25
    request_marker_ttl_seconds: int = 60
    worker_batch_size: int = 200
    worker_block_ms: int = 1000
    worker_claim_idle_ms: int = 30_000
    reconcile_interval_seconds: int = 300
    reconcile_settle_seconds: float = 2.0

    @field_validator("key_pepper", "admin_token")
    @classmethod
    def _validate_secret_length(cls, v: SecretStr) -> SecretStr:
        if len(v.get_secret_value().strip()) < MIN_SECRET_LENGTH:
            raise ValueError(f"Secret must be at least {MIN_SECRET_LENGTH} characters")
        return v


settings = Settings()  # type: ignore[call-arg]
