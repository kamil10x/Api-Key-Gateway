import logging
import signal
import threading
import time

import redis

from app.core.config import settings
from app.data.db import SessionLocal
from app.data.redis_client import RedisClient
from app.worker.reconcile import Reconciler
from app.worker.usage import UsageWorker

log = logging.getLogger("app.worker")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    # Own client: the app's 0.25 s socket timeout would break a blocking XREADGROUP.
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

    reconciler = Reconciler(client, SessionLocal, settle_s=settings.reconcile_settle_seconds)
    next_reconcile = time.monotonic() + settings.reconcile_interval_seconds

    def tick() -> None:
        nonlocal next_reconcile
        rebuilt = reconciler.ensure_epoch()
        if rebuilt is not None:
            log.warning("redis epoch was missing: rebuilt %d counters from postgres", rebuilt)
        if time.monotonic() >= next_reconcile:
            reconciler.reconcile_once()
            next_reconcile = time.monotonic() + settings.reconcile_interval_seconds

    UsageWorker(
        client,
        SessionLocal,
        batch_size=settings.worker_batch_size,
        block_ms=settings.worker_block_ms,
        claim_idle_ms=settings.worker_claim_idle_ms,
    ).run_forever(stop.is_set, on_tick=tick)


if __name__ == "__main__":
    main()
