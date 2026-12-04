import redis
from fastapi import FastAPI
from fastapi.responses import JSONResponse

from app.api import quotes, usage
from app.api.admin import router as admin_router
from app.core.errors import register_error_handlers
from app.core.limiter import EPOCH_KEY
from app.data.redis_client import get_redis

app = FastAPI(title="API-key Gateway")

register_error_handlers(app)
app.include_router(admin_router)
app.include_router(quotes.router)
app.include_router(usage.router)


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
def readyz() -> JSONResponse:
    """Ready = Redis reachable and its epoch marker present (counters rebuilt after a wipe)."""
    try:
        ready = bool(get_redis().exists(EPOCH_KEY))
    except redis.RedisError:
        ready = False
    return JSONResponse(
        {"status": "ok" if ready else "not_ready"}, status_code=200 if ready else 503
    )
