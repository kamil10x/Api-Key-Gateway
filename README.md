# Quota Gateway

An API-key access-control, rate-limiting, and usage-metering gateway in front of a read-only quotes API. Operators manage plans, organizations, and API keys; developers call `GET /v1/quote` with a Bearer key; each plan enforces a short-term token bucket and a monthly UTC quota atomically across multiple instances.

**Stack:** Python 3.11, FastAPI, SQLAlchemy 2 + Alembic, PostgreSQL 15, Redis 7 (Lua + Streams + AOF), nginx, Docker Compose, pytest, ruff, mypy (strict), k6.

```mermaid
flowchart LR
    C[Developer] -->|Bearer key| N[nginx]
    O[Operator] -->|admin token| N
    N --> A1[app1] & A2[app2] & A3[app3]
    A1 & A2 & A3 -->|auth, limits, admit| R[(Redis)]
    A1 & A2 & A3 -->|admin writes, usage reads| P[(Postgres)]
    R -->|usage stream| W[worker]
    W --> P
```

The request path touches Redis only: one read for the key and its organization, one atomic Lua script to admit or reject. Postgres is the durable record; a worker turns admissions into usage reports. Details: [DESIGN.md](DESIGN.md).

## Quick start

Requires Docker with Compose.

```bash
# 1. Configure secrets (minimum 16 characters each; the service refuses to start otherwise)
cp .env.example .env
python -c "import secrets; print(secrets.token_hex(32))"   # run twice: KEY_PEPPER and ADMIN_TOKEN
#    edit .env: set KEY_PEPPER, ADMIN_TOKEN, and POSTGRES_PASSWORD

# 2. Start postgres, redis, worker, three app instances, and nginx
docker compose up -d --build

# 3. Apply database migrations
docker compose exec app1 alembic upgrade head

# 4. Verify readiness
curl -s http://localhost:8080/readyz
```

If `.env` is missing, Compose falls back to development secrets. Always create `.env` for anything beyond a local try-out.

## Try it

Everything goes through nginx on port 8080. In the commands below, `$ADMIN` is your `ADMIN_TOKEN` (on Windows PowerShell use `curl.exe`).

```bash
ADMIN=<your ADMIN_TOKEN>

# a plan, an organization on it, and a key (the key is shown once)
curl -s -X POST localhost:8080/admin/plans -H "Authorization: Bearer $ADMIN" -H "Content-Type: application/json" \
  -d '{"name":"pro","rate_limit_per_second":20,"burst":40,"monthly_quota":100000}'
curl -s -X POST localhost:8080/admin/orgs -H "Authorization: Bearer $ADMIN" -H "Content-Type: application/json" \
  -d '{"name":"acme","plan_id":"<plan id>"}'
curl -s -X POST localhost:8080/admin/orgs/<org id>/keys -H "Authorization: Bearer $ADMIN" \
  -H "Content-Type: application/json" -d '{"label":"prod"}'

# call the protected API and read usage with the key
KEY=<api_key from the response>
curl -si localhost:8080/v1/quote -H "Authorization: Bearer $KEY"      # 200, X-Quota-* headers
curl -s  localhost:8080/usage    -H "Authorization: Bearer $KEY"      # used, remaining, hourly series

# rotate (old key keeps working for the grace period), revoke, change plan
curl -s -X POST localhost:8080/admin/keys/<key id>/rotate -H "Authorization: Bearer $ADMIN" \
  -H "Content-Type: application/json" -d '{"grace_seconds":3600}'
curl -s -X POST localhost:8080/admin/keys/<key id>/revoke -H "Authorization: Bearer $ADMIN"
curl -s -X PUT  localhost:8080/admin/orgs/<org id>/plan -H "Authorization: Bearer $ADMIN" \
  -H "Content-Type: application/json" -d '{"plan_id":"<other plan id>"}'

# an operator can read any organization's usage
curl -s "localhost:8080/usage?org_id=<org id>" -H "Authorization: Bearer $ADMIN"
```

Over a limit the API answers `429` with `Retry-After` and a body whose `error` is `rate_limited` (wait for a token) or `quota_exceeded` (wait for the next UTC month). If Redis is unavailable it answers `503` (fail closed).

## Configuration

| Variable | Default | Meaning |
|---|---|---|
| `KEY_PEPPER` | none (required, >= 16 chars) | Secret mixed into the HMAC of every API key. Losing or changing it invalidates all keys |
| `ADMIN_TOKEN` | none (required, >= 16 chars) | Static bearer token for `/admin` and for reading any organization's usage |
| `DATABASE_URL` | set by Compose | SQLAlchemy URL of Postgres |
| `REDIS_URL` | set by Compose | Redis URL |
| `ROTATION_GRACE_SECONDS` | 86400 | Default grace period for a rotated key (requests may ask for 1 s to 7 days) |
| `REDIS_TIMEOUT_SECONDS` | 0.25 | Redis socket timeout; a timeout fails closed |
| `REQUEST_MARKER_TTL_SECONDS` | 60 | How long a load-balancer request id is remembered for de-duplication |
| `WORKER_BATCH_SIZE`, `WORKER_BLOCK_MS`, `WORKER_CLAIM_IDLE_MS` | 200, 1000, 30000 | Usage worker batching and reclaim of stalled entries |
| `RECONCILE_INTERVAL_SECONDS`, `RECONCILE_SETTLE_SECONDS` | 300, 2.0 | Counter reconcile job |

**Redis durability** is set by the `redis` command in `docker-compose.yml`: AOF with `appendfsync everysec` and `noeviction` (decision D-11). `appendfsync always` removes the one-second loss window on a hard crash but costs about 7.5 ms of p95 on the reference machine and fails the 10 ms budget there; see [DECISIONS.md](DECISIONS.md) and [LIMITATIONS.md](LIMITATIONS.md) before changing it.

## Guarantees and how they are checked

| Guarantee | Check | Evidence |
|---|---|---|
| G-1 Limits are exact across instances | `tests/compose/test_multi_instance_limits.py`: 3 instances behind nginx, 200 concurrent requests at an allowance of 20, 20 rounds, plus a token-bucket test | the test itself |
| G-2 A database dump reveals no usable key | `tests/compose/test_db_dump_no_usable_keys.py`: `pg_dump`, the Redis dump and all Compose logs contain no secret; stored values replayed through the API get 401 | `docs/evidence/g2_db_dump_no_usable_keys.txt` |
| G-3 Usage matches requests served | `tests/compose/test_g3_chaos.py`: kill an instance, restart Redis, wipe Redis, kill the worker, stop Postgres, all under load | `docs/evidence/g3_chaos.txt` |
| G-4 Limiter overhead < 10 ms p95 at 200 rps | `perf/k6_200rps.js` through `scripts/run_g4.py` | `perf/results/*.md` (passes with `everysec`, fails by about 1.4 ms with `always`; see [DESIGN.md](DESIGN.md) section 21) |

Rotation without downtime is checked by `test_rotation_no_downtime_under_load` in `tests/compose/`. What is and is not proven: [DESIGN.md](DESIGN.md) Appendix B.

## Running the tests

```bash
pip install -e ".[dev]"

# lint, types, and the default suite (unit, SQLite-backed API tests, real-Redis limiter tests)
ruff check . && ruff format --check . && mypy . && pytest -q
```

The default run deselects the Compose tests. The real-Redis tests use database 15 and skip when Redis is not reachable.

```bash
# Compose tests: start the stack first (Quick start), and set ADMIN_TOKEN to the stack's value
export ADMIN_TOKEN=<value from .env>            # Windows cmd: set ADMIN_TOKEN=...
pytest -m compose -q

# evidence runners (they save their output under docs/evidence/)
python scripts/run_g2.py                         # about 4 to 5 minutes (scans pg_dump and all logs)
python scripts/run_g3.py                         # about 30 seconds; restarts and kills containers

# G-4 measurement (k6 runs in a container on the Compose network; writes perf/results/<label>.md)
python scripts/run_g4.py --label final_everysec
```

CI (`.github/workflows/ci.yml`) runs the lint, types and default suite on every push, and builds the stack and runs the Compose tests in a second job.

## Repository layout

```text
app/          FastAPI application: api, core (auth, limiter, keys, config), data, models, schemas, services, worker
alembic/      database migrations
nginx/        load balancer configuration
tests/        unit and integration tests; tests/compose needs the running stack
scripts/      smoke checks and the run_g2 / run_g3 / run_g4 evidence runners
perf/         k6 script and G-4 reports
docs/         evidence output
spikes/       the Week 1 Redis experiment (not part of the application)
```

## Documentation

| Document | Content |
|---|---|
| [DESIGN.md](DESIGN.md) | Architecture, flows, failure modes, testing and performance strategy |
| [DECISIONS.md](DECISIONS.md) | Every decision with alternatives and trade-offs |
| [THREAT_MODEL.md](THREAT_MODEL.md) | Threats T-01 to T-14, mitigations, evidence |
| [DATABASE_DESIGN.md](DATABASE_DESIGN.md) | Schema, constraints, indexes, retention |
| [SPIKE_RESULTS.md](SPIKE_RESULTS.md) | Redis Lua experiment and the G-4 measurement |
| [LIMITATIONS.md](LIMITATIONS.md) | What the system does not do and what each limit costs |
| [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md) | Questions for the client and the defaults applied |