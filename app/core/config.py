from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    database_url: str
    redis_url: str
    key_pepper: str = ""
    admin_token: str
    rotation_grace_seconds: int = 86400
    redis_timeout_seconds: float = 0.25
    request_marker_ttl_seconds: int = 60
    worker_batch_size: int = 200
    worker_block_ms: int = 1000
    worker_claim_idle_ms: int = 30_000
    reconcile_interval_seconds: int = 300
    reconcile_settle_seconds: float = 2.0


settings = Settings()  # type: ignore[call-arg]
