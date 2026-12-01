import logging
import signal
import threading

import redis

from app.core.config import settings
from app.data.db import SessionLocal
from app.data.redis_client import RedisClient
from app.worker.usage import UsageWorker


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    client: RedisClient = redis.Redis.from_url(
        settings.redis_url,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=settings.worker_block_ms / 1000 + 5,
    )
    stop = threading.Event()

    def _stop(*_: object) -> None:
        stop.set()

    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)

    UsageWorker(
        client,
        SessionLocal,
        batch_size=settings.worker_batch_size,
        block_ms=settings.worker_block_ms,
        claim_idle_ms=settings.worker_claim_idle_ms,
    ).run_forever(stop.is_set)


if __name__ == "__main__":
    main()