"""Usage worker: moves admit/void events from the Redis stream into Postgres (D-10).

One batch is one Postgres transaction. Entries are acknowledged and deleted from the
stream only after the commit, so a crash at any point means redelivery, never loss.
"""

from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import redis
from sqlalchemy import delete, select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.exc import (
    DataError,
    IntegrityError,
    InterfaceError,
    OperationalError,
)
from sqlalchemy.orm import Session

from app.core.limiter import STREAM_KEY
from app.data.redis_client import RedisClient
from app.models.base import Base
from app.models.usage import UsageEvent, UsageHourly, UsageVoidPending

log = logging.getLogger(__name__)

GROUP = "usage-workers"
DEAD_STREAM = "usage:dead"


class PoisonEntryError(ValueError):
    """A stream entry that can never be applied (malformed fields)."""


class RollupMismatchError(Exception):
    """A void needs to decrement an hourly row that does not exist."""


_TRANSIENT = (OperationalError, InterfaceError)  # Postgres unreachable: retry, never ack
_REJECTED = (IntegrityError, DataError, RollupMismatchError)  # data cannot be applied


@dataclass(frozen=True)
class AdmitEvent:
    stream_id: str
    org_id: uuid.UUID
    key_id: uuid.UUID
    request_id: str
    occurred_at: datetime


@dataclass(frozen=True)
class VoidEvent:
    stream_id: str
    admit_id: str
    voided_at: datetime


Event = AdmitEvent | VoidEvent
Entry = tuple[str, Mapping[str, str]]


def ms_to_dt(ms: int) -> datetime:
    return datetime.fromtimestamp(ms // 1000, UTC).replace(microsecond=(ms % 1000) * 1000)


def hour_of(dt: datetime) -> datetime:
    return dt.replace(minute=0, second=0, microsecond=0)


def as_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def parse_entry(stream_id: str, fields: Mapping[str, str]) -> Event:
    try:
        kind = fields["kind"]
        if kind == "admit":
            return AdmitEvent(
                stream_id=stream_id,
                org_id=uuid.UUID(fields["org_id"]),
                key_id=uuid.UUID(fields["key_id"]),
                request_id=fields["request_id"],
                occurred_at=ms_to_dt(int(fields["ts_ms"])),
            )
        if kind == "void":
            return VoidEvent(
                stream_id=stream_id,
                admit_id=fields["admit_id"],
                voided_at=ms_to_dt(int(stream_id.split("-")[0])),
            )
    except (KeyError, ValueError, OverflowError, OSError) as exc:
        raise PoisonEntryError(f"{type(exc).__name__}: {exc}") from exc
    raise PoisonEntryError(f"unknown kind {fields.get('kind')!r}")


def _insert(session: Session, model: type[Base]) -> Any:
    """Dialect-specific INSERT (ON CONFLICT): Postgres in production, SQLite in unit tests."""
    if session.get_bind().dialect.name == "sqlite":
        return sqlite.insert(model)
    return postgresql.insert(model)


def apply_batch(session: Session, events: Sequence[Event]) -> None:
    """Apply events in the caller's transaction. Safe to run twice on the same events."""
    admits = [e for e in events if isinstance(e, AdmitEvent)]
    voids = [e for e in events if isinstance(e, VoidEvent)]
    deltas: defaultdict[tuple[uuid.UUID, datetime], int] = defaultdict(int)

    if admits:
        stmt = (
            _insert(session, UsageEvent)
            .values(
                [
                    {
                        "stream_id": a.stream_id,
                        "org_id": a.org_id,
                        "key_id": a.key_id,
                        "request_id": a.request_id,
                        "occurred_at": a.occurred_at,
                    }
                    for a in admits
                ]
            )
            .on_conflict_do_nothing(index_elements=["stream_id"])
            .returning(UsageEvent.stream_id)
        )
        inserted = set(session.execute(stmt).scalars())
        new = [a for a in admits if a.stream_id in inserted]
        pending = _take_void_markers(session, [a.stream_id for a in new])
        for a in new:
            voided_at = pending.get(a.stream_id)
            if voided_at is None:
                deltas[(a.org_id, hour_of(a.occurred_at))] += 1
            else:  # its void was applied before it: store it voided, count nothing
                session.execute(
                    update(UsageEvent)
                    .where(UsageEvent.stream_id == a.stream_id)
                    .values(voided_at=voided_at)
                    .execution_options(synchronize_session=False)
                )

    for v in voids:
        row = session.execute(
            update(UsageEvent)
            .where(UsageEvent.stream_id == v.admit_id, UsageEvent.voided_at.is_(None))
            .values(voided_at=v.voided_at)
            .returning(UsageEvent.org_id, UsageEvent.occurred_at)
            .execution_options(synchronize_session=False)
        ).first()
        if row is not None:
            deltas[(row.org_id, hour_of(as_utc(row.occurred_at)))] -= 1
            continue
        exists = session.execute(
            select(UsageEvent.stream_id).where(UsageEvent.stream_id == v.admit_id)
        ).first()
        if exists is None:  # admit not here yet: leave a marker for it
            session.execute(
                _insert(session, UsageVoidPending)
                .values(admit_id=v.admit_id, voided_at=v.voided_at)
                .on_conflict_do_nothing(index_elements=["admit_id"])
            )
        # else: already voided (redelivery), nothing to do

    # Sorted so concurrent workers lock rows in the same order (no deadlocks).
    for (org_id, hour), delta in sorted(deltas.items(), key=lambda kv: (str(kv[0][0]), kv[0][1])):
        if delta == 0:
            continue
        if delta > 0:
            up = _insert(session, UsageHourly).values(org_id=org_id, hour=hour, count=delta)
            session.execute(
                up.on_conflict_do_update(
                    index_elements=["org_id", "hour"],
                    set_={"count": UsageHourly.count + up.excluded.count},
                )
            )
        else:
            # Never INSERT a negative count: CHECK (count >= 0) fires before ON CONFLICT.
            hourly_row = session.execute(
                update(UsageHourly)
                .where(UsageHourly.org_id == org_id, UsageHourly.hour == hour)
                .values(count=UsageHourly.count + delta)
                .returning(UsageHourly.org_id)
                .execution_options(synchronize_session=False)
            ).first()
            if hourly_row is None:
                raise RollupMismatchError(f"no hourly row for {org_id} {hour.isoformat()}")


def _take_void_markers(session: Session, admit_ids: list[str]) -> dict[str, datetime]:
    if not admit_ids:
        return {}
    rows = session.execute(
        delete(UsageVoidPending)
        .where(UsageVoidPending.admit_id.in_(admit_ids))
        .returning(UsageVoidPending.admit_id, UsageVoidPending.voided_at)
        .execution_options(synchronize_session=False)
    )
    return {r.admit_id: as_utc(r.voided_at) for r in rows}


class UsageWorker:
    def __init__(
        self,
        client: RedisClient,
        session_factory: Callable[[], Session],
        *,
        consumer: str | None = None,
        batch_size: int = 200,
        block_ms: int = 1000,
        claim_idle_ms: int = 30_000,
        stream: str = STREAM_KEY,
        group: str = GROUP,
        dead_stream: str = DEAD_STREAM,
        backoff_s: float = 2.0,
    ) -> None:
        self._r = client
        self._sf = session_factory
        self._consumer = consumer or f"{socket.gethostname()}-{os.getpid()}"
        self._batch = batch_size
        self._block_ms = block_ms
        self._claim_idle_ms = claim_idle_ms
        self._stream = stream
        self._group = group
        self._dead = dead_stream
        self._backoff_s = backoff_s

    def ensure_group(self) -> None:
        try:
            # id="0": entries added before the group existed are consumed too.
            self._r.xgroup_create(self._stream, self._group, id="0", mkstream=True)
        except redis.ResponseError as exc:
            if "BUSYGROUP" not in str(exc):
                raise

    def run_once(self) -> int:
        """One reclaim pass plus one read. Returns how many entries were handled."""
        handled = 0
        for entries in (self._reclaim(), self._read_new()):
            if entries:
                self._handle(entries)
                handled += len(entries)
        return handled

    def run_forever(
        self,
        should_stop: Callable[[], bool],
        on_tick: Callable[[], None] | None = None,
    ) -> None:
        need_group = True
        while not should_stop():
            try:
                if need_group:
                    self.ensure_group()
                    need_group = False
                if on_tick is not None:
                    on_tick()  # epoch check and periodic reconcile
                handled = self.run_once()
            except (*_TRANSIENT, redis.RedisError) as exc:
                log.warning("usage worker backing off: %s", type(exc).__name__)
                need_group = True
                time.sleep(self._backoff_s)
                continue
            if handled:
                log.info("usage batch applied: %d entries", handled)

    def _reclaim(self) -> list[Entry]:
        """Take over entries another (crashed) consumer left unacknowledged."""
        res = self._r.xautoclaim(
            self._stream,
            self._group,
            self._consumer,
            min_idle_time=self._claim_idle_ms,
            start_id="0-0",
            count=self._batch,
        )
        entries: list[Entry] = []
        gone: list[str] = list(res[2]) if len(res) > 2 else []
        for sid, fields in res[1]:
            if fields:
                entries.append((sid, fields))
            else:
                gone.append(sid)
        if gone:  # trimmed or deleted while pending
            self._r.xack(self._stream, self._group, *gone)
        return entries

    def _read_new(self) -> list[Entry]:
        resp: Any = self._r.xreadgroup(
            self._group,
            self._consumer,
            {self._stream: ">"},
            count=self._batch,
            block=self._block_ms or None,  # block=0 would mean "forever"
        )
        if not resp:
            return []
        entries: list[Entry] = resp[0][1]
        return entries

    def _commit(self, events: Sequence[Event]) -> None:
        with self._sf() as session, session.begin():
            apply_batch(session, events)

    def _handle(self, entries: Sequence[Entry]) -> None:
        fields_by_id = dict(entries)
        events: list[Event] = []
        for sid, fields in entries:
            try:
                events.append(parse_entry(sid, fields))
            except PoisonEntryError as exc:
                self._dead_letter(sid, fields, str(exc))

        if events:
            try:
                self._commit(events)
            except _REJECTED:
                # One bad row must not block the rest: retry entry by entry.
                log.warning("batch rejected by Postgres; retrying entry by entry")
                for event in events:
                    try:
                        self._commit([event])
                    except _REJECTED as exc:
                        self._dead_letter(
                            event.stream_id, fields_by_id[event.stream_id], type(exc).__name__
                        )
            # _TRANSIENT errors propagate: nothing is acknowledged, the batch is redelivered.

        ids = [sid for sid, _ in entries]
        pipe = self._r.pipeline(transaction=True)
        pipe.xack(self._stream, self._group, *ids)
        pipe.xdel(self._stream, *ids)  # trim only what is committed (or dead-lettered)
        pipe.execute()

    def _dead_letter(self, stream_id: str, fields: Mapping[str, str], reason: str) -> None:
        log.error("dead-lettering %s: %s", stream_id, reason)
        payload: dict[Any, Any] = {**fields, "orig_id": stream_id, "reason": reason[:200]}
        self._r.xadd(self._dead, payload, maxlen=10_000, approximate=True)
