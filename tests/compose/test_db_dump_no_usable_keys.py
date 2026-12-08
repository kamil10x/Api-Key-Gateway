"""G-2 (T-01, T-14): Real Compose proof that DB dump, Redis, and logs reveal no usable keys."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable

import httpx
import pytest

from tests.compose.conftest import Tenant

pytestmark = pytest.mark.compose

PG_USER = os.environ.get("POSTGRES_USER", "quota")
PG_DB = os.environ.get("POSTGRES_DB", "quota")


def _compose(*args: str) -> str:
    res = subprocess.run(
        ["docker", "compose", *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return res.stdout


def _dump_redis() -> str:
    keys_raw = _compose("exec", "-T", "redis", "redis-cli", "--raw", "KEYS", "*")
    parts: list[str] = [keys_raw]
    for key in [k.strip() for k in keys_raw.splitlines() if k.strip()]:
        ktype = _compose("exec", "-T", "redis", "redis-cli", "--raw", "TYPE", key).strip()
        if ktype == "string":
            parts.append(_compose("exec", "-T", "redis", "redis-cli", "--raw", "GET", key))
        elif ktype == "hash":
            parts.append(_compose("exec", "-T", "redis", "redis-cli", "--raw", "HGETALL", key))
        elif ktype == "stream":
            parts.append(
                _compose("exec", "-T", "redis", "redis-cli", "--raw", "XRANGE", key, "-", "+")
            )
    return "\n".join(parts)


def test_db_dump_no_usable_keys(http: httpx.Client, make_tenant: Callable[..., Tenant]) -> None:
    tenant = make_tenant(quota=100, rate=1000, burst=1000)
    tag, prefix, secret = tenant.api_key.split("_", 2)

    # Exercise the real key so it passes through nginx, app, Redis, and worker.
    ok = http.get("/v1/quote", headers={"Authorization": f"Bearer {tenant.api_key}"})
    assert ok.status_code == 200

    # 1. Full Postgres dump (covers api_keys, audit_log, usage_events, etc.)
    pg_dump = _compose("exec", "-T", "postgres", "pg_dump", "-U", PG_USER, PG_DB)
    assert secret not in pg_dump
    assert tenant.api_key not in pg_dump

    # 2. Redis keys, values, hashes, and usage:events stream
    redis_dump = _dump_redis()
    assert secret not in redis_dump
    assert tenant.api_key not in redis_dump

    # 3. Container logs across all services
    logs = _compose("logs", "--no-color")
    assert secret not in logs
    assert tenant.api_key not in logs

    for env_name in ("ADMIN_TOKEN", "KEY_PEPPER"):
        val = _compose("exec", "-T", "app1", "printenv", env_name).strip()
        assert val, f"{env_name} is empty in app1; cannot verify leak check"
        assert val not in pg_dump, f"{env_name} leaked in pg_dump"
        assert val not in redis_dump, f"{env_name} leaked in Redis"
        assert val not in logs, f"{env_name} leaked in compose logs"

    # 3. Container logs across all services
    logs = _compose("logs", "--no-color")
    assert secret not in logs
    assert tenant.api_key not in logs

    for env_name in ("ADMIN_TOKEN", "KEY_PEPPER"):
        val = _compose("exec", "-T", "app1", "printenv", env_name).strip()
        assert val, f"{env_name} is empty in app1; cannot verify leak check"
        assert val not in pg_dump, f"{env_name} leaked in pg_dump"
        assert val not in redis_dump, f"{env_name} leaked in Redis"
        assert val not in logs, f"{env_name} leaked in compose logs"

    # 4. Replay what an attacker with a DB dump has: qk_<prefix>_<key_hash>
    key_hash = _compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        PG_USER,
        "-d",
        PG_DB,
        "-tAc",
        f"SELECT key_hash FROM api_keys WHERE prefix = '{prefix}'",
    ).strip()
    assert key_hash, "Expected key_hash row in Postgres api_keys"

    for candidate in (
        key_hash,
        f"{tag}_{prefix}_{key_hash}",
        f"{tag}_{prefix}_{prefix}",
    ):
        resp = http.get("/v1/quote", headers={"Authorization": f"Bearer {candidate}"})
        assert resp.status_code == 401, f"Replay candidate unexpectedly returned {resp.status_code}"

    audit_rows = _compose(
        "exec",
        "-T",
        "postgres",
        "psql",
        "-U",
        PG_USER,
        "-d",
        PG_DB,
        "-tAc",
        "SELECT COUNT(*) FROM audit_log",
    ).strip()

    print(
        "\n[G-2 summary]\n"
        f"  pg_dump_bytes={len(pg_dump)} (audit_log_rows={audit_rows})\n"
        f"  redis_dump_bytes={len(redis_dump)}\n"
        f"  compose_logs_bytes={len(logs)}\n"
        "  secret_matches=0, api_key_matches=0\n"
        f"  replay_status=401 (tested raw key_hash, {tag}_{prefix}_<key_hash>, "
        f"{tag}_{prefix}_{prefix})"
    )
