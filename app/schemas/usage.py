import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field


class SeriesPointRead(BaseModel):
    start: datetime
    count: int


class PeriodRead(BaseModel):
    start: datetime
    end: datetime


class UsageRead(BaseModel):
    org_id: uuid.UUID
    plan_id: uuid.UUID
    plan: str | None = Field(description="Plan name; null if Postgres is unreachable")
    period: PeriodRead
    quota: int
    used: int = Field(description="Live: the Redis counter the limiter enforces")
    remaining: int
    granularity: Literal["hour", "day"]
    series: list[SeriesPointRead] | None = Field(
        description="From usage_hourly; lags by the worker flush; null if Postgres is unreachable"
    )
    as_of: datetime
