# LIMITATIONS.md: What the Quota Gateway does not do

> Status 2026-12-05. Each limit states what it costs and what would remove it. Threat and decision IDs refer to [THREAT_MODEL.md](THREAT_MODEL.md) and [DECISIONS.md](DECISIONS.md). A limit is listed here even when a test touches it, if the test does not close it.

## 1. Availability

| Limitation | Effect | What would remove it |
|---|---|---|
| Single Redis (D-20) | If Redis is down, `GET /v1/quote` returns 503 for everyone; there is no replica | Redis Sentinel or a managed replica; a script that works across slots if Cluster is used |
| Single Postgres (D-20) | Admin calls and key creation fail while it is down; metered traffic continues and usage buffers in the Redis stream | A managed Postgres with failover |
| Fail closed on Redis loss (D-12) | Availability is traded for control; there is no degraded mode | A conservative local limit per instance, which would break exactness (G-1) |
| Long Postgres outage | Buffered events fill Redis memory; with `noeviction` Redis then rejects writes and the route returns 503 | Alert at 50% of `maxmemory`; stream length alert; larger instance |
| Redis memory full | Admission fails (503) rather than evicting counters | Same as above |

## 2. Durability and accuracy of usage (G-3)

| Limitation | Effect | What would remove it |
|---|---|---|
| `appendfsync everysec` (D-11) | A hard Redis crash, power loss or VM loss can lose up to about 1 s of acknowledged admissions: served, but neither counted nor reported; quota can overshoot by the same amount. Graceful restarts lose nothing | `appendfsync always` (one flag; measured +11.43 ms p95 against +3.91 ms on the reference machine, so it fails G-4 there), or a faster disk |
| fsync behavior is not verified | The restart tests are graceful and the spike's `kill -9` cannot tell the policies apart; the durability window is Redis's documented behavior | A power-cut or `SIGKILL`-the-VM test, recording counter before and after |
| Total Redis data loss | Events admitted but not yet flushed to Postgres (up to the worker lag) are lost, so quota can overshoot by that amount. The G-3 wipe test waits for the flush first and does not measure this | A shorter worker lag, or replicating the stream |
| Overcount on instance crash | A request admitted just before an instance died may be counted though the client got no answer; bounded by the requests in flight | Not removable without a two-phase protocol |
| Void covers only a raising handler (D-03) | A handler that returns a non-2xx response object without raising is not voided | Void on any non-2xx status in a response hook |
| Void racing a load-balancer replay | If nginx retries a request on another instance (served as a replay, free) and the first instance later voids, one served request is uncounted: an undercount of one, in a rare case | Key the void to the attempt, not the request id |
| Report lag | The hourly series trails by the worker lag; `used` and `remaining` come from the live counter and can be ahead of it (`as_of` shows the series time) | None needed |
| Retention | Raw events 14 days, rollup 13 months (D-15); no per-request history beyond that | Longer retention and daily partitions |
| `usage_events` unpartitioned | Fine at the assumed average; sustained 200 rps needs daily partitions | Partitioning by day |

## 3. Security

| Limitation | Effect | What would remove it |
|---|---|---|
| Single static admin token (D-18) | No per-operator accountability; a leak is full control; recovery is changing `ADMIN_TOKEN` and restarting | Named operator accounts or SSO, mTLS |
| `/admin` is not restricted by the application | It is reachable wherever nginx is exposed | Restrict `/admin` to an internal network at the load balancer (Operational, T-11) |
| No pepper rotation (D-25, T-12) | A leaked `KEY_PEPPER` means every key must be re-issued | A `hash_version` column and a two-pepper verification window |
| Minimum secret length is a floor | `KEY_PEPPER` and `ADMIN_TOKEN` must be at least 16 characters; entropy is not checked | Generate with `secrets.token_hex(32)` (see README) |
| No per-IP throttle, no anomaly detection | Invalid-key floods and stolen-key abuse are limited only by capacity and plan limits | A per-IP limiter at nginx; usage alerts |
| Timing equalization is by design | Unknown prefixes burn an equal HMAC (D-29), but the equality was not measured | A timing test over many samples |
| `X-Request-ID` trust (A-12, T-06) | Duplicate suppression is safe only while instances are reachable only through nginx. If one is exposed, a client could reuse an id to avoid metering | Keep Compose from publishing app ports; verify at deploy time |
| Isolation is enforced in application code (D-21) | A missing `org_id` in a new query would break tenant isolation; tests guard the existing paths | Postgres row-level security |
| Month label from the application clock (D-19) | Requests within the NTP skew of 00:00 UTC on the first can land in the adjacent month | Compute the label inside the script |

## 4. Consistency between Redis and Postgres

| Limitation | Effect | What would remove it |
|---|---|---|
| Revoke commits, then deletes the Redis entry | If the Redis delete fails, the operator gets an error and the key stays valid until the call is repeated or the worker sync runs | Delete from Redis first and roll back on failure, or a short-TTL auth entry |
| Create and rotate write Redis before the commit | If the commit fails after the Redis write, Redis is ahead of Postgres. For create it is harmless (the plaintext is never returned). For rotate, the old key may expire early in Redis while Postgres still says it is active, until the worker's next sync. This path is not tested, and whether the sync also deletes entries that Postgres does not have is not tested either | A test that fails the commit after the Redis write; a sync that removes stray entries |
| Key entry without org entry | Treated as inconsistent: logged, answered with 503 until the worker sync repairs it | None needed |

## 5. Operations

| Limitation | Effect | What would remove it |
|---|---|---|
| AOF growth and rewrite | After the benchmark runs the AOF was about 52 MB with no rewrite. Redis starts an automatic rewrite, which forks, at 64 MB by default; its effect on latency under load was not measured | Tune `auto-aof-rewrite-*`; measure a rewrite under load |
| Instances need a working Redis epoch | After a Redis wipe the service answers 503 until the rebuild finishes (`/readyz` shows it) | None needed |
| Measurements come from one machine | G-4 numbers, and especially the fsync cost, were taken on Windows with Docker Desktop and k6 on the same host. A Linux disk may behave differently | Re-run `scripts/run_g4.py` on the target hardware |
| Compose verified on one machine and in CI | The stack starts with `docker compose up` on the student's Windows setup, and the CI `compose` job builds and tests it on Linux runners | Run on the target environment |

## 6. Test and measurement hooks

These exist only so the guarantees can be demonstrated; remove or block them in a real deployment.

| Hook | Risk | What to do |
|---|---|---|
| `GET /v1/quote/baseline` | An unauthenticated copy of the quote route, used as the G-4 baseline | Block it at nginx or remove it |
| `X-Debug-Instance` request header and the `X-Upstream-Addr` response header (used by the G-1 test) | If nginx returns the upstream address to every client, internal addresses are revealed | Return the header only when the request asks for it, or only on a test network |
| `docker-compose.yml` falls back to development secrets when `.env` is missing | A forgotten `.env` starts the stack with known secrets | Always create `.env` from `.env.example`; remove the fallbacks for production |

## 7. Code quality

The checks `ruff check`, `ruff format --check` and `mypy` (strict) run on every push. A small number of inline suppressions remain, for example `# type: ignore[call-arg]` on `Settings()` in `app/core/config.py` (pydantic-settings reads the environment, which mypy cannot see) and `# noqa: E402` on imports in `tests/conftest.py` (environment variables must be set before the application is imported). List them all with:

```bash
grep -rnE "noqa|type: ignore" app tests alembic
```

## 8. Out of scope (by the brief)

Billing and invoicing, customer self-signup or any UI, OAuth and JWT, volumetric DDoS protection, TLS design, Redis or Postgres high availability and multi-region, managing real quote data.

## 9. Likely changes and what they touch

| Change | What it touches |
|---|---|
| Per-key limits instead of per-organization | the scope key in the limiter wrapper, a per-key limits source, the auth dependency, `test_quota_is_exact_across_instances` |
| New plan tier | a `plans` row (data migration); no code |
| Rolling 30-day window | the `admit` script (counter becomes buckets or a sorted set), `Retry-After`, the reconcile job |
| Overage allowed | a soft-limit flag in `admit`, a plan column, usage reporting |