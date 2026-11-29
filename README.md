# Quota Gateway

An access-control service in front of a read-only quotes API. Operators create organizations, plans and API keys; developers call `GET /v1/quote` with a key; each plan enforces a short-term rate limit and a monthly quota, atomically, across several instances.

**Stack:** Python 3.11, FastAPI, SQLAlchemy 2 + Alembic, PostgreSQL 15, Redis 7, nginx, pytest, ruff, mypy (strict).

> **Status (Week 2, day 14).** Working: admin endpoints, key generation and verification, `GET /v1/quote`, the Redis rate limiter and monthly quota. Not built yet: key rotation and revocation, usage recording and `GET /usage`, plan change. See [Status](#status) and [docs/DESIGN.md](docs/DESIGN.md).

## Quick start

Requires Docker with Compose.

```bash
# 1. Configure secrets (the compose defaults are for local development only)
cp .env.example .env
#    edit .env: set KEY_PEPPER and ADMIN_TOKEN to long random values

# 2. Start postgres, redis, two API instances and nginx
docker compose up -d --build

# 3. Create the tables
docker compose exec app1 alembic upgrade head

# 4. Check it end to end
export ADMIN_TOKEN=<the value from .env>
python scripts/smoke.py
```

The service is available at `http://localhost:8080` (nginx). The API instances publish no ports; they are reachable only through nginx.

Stop with `docker compose down`; add `-v` to also delete the Postgres and Redis volumes.

### Configuration

| Variable | Purpose | Default in `docker-compose.yml` |
|---|---|---|
| `KEY_PEPPER` | Secret mixed into the HMAC that hashes API keys | development placeholder |
| `ADMIN_TOKEN` | Bearer token for `/admin` routes | development placeholder |
| `ROTATION_GRACE_SECONDS` | How long a rotated key keeps working | `86400` |
| `POSTGRES_USER`, `POSTGRES_PASSWORD`, `POSTGRES_DB` | Database credentials | `quota`, `quota_dev`, `quota` |

`DATABASE_URL` and `REDIS_URL` are assembled by Compose for the containers. Set them yourself only when running the app outside Docker. Never run a shared or public deployment with the placeholder secrets.

## API

Everything uses `Authorization: Bearer <credential>`. Admin routes take the admin token; `/v1/quote` takes an API key.

### Admin (needs `ADMIN_TOKEN`)

| Endpoint | Purpose |
|---|---|
| `POST /admin/plans` | Create a plan: `name`, `rate_limit_per_second`, `burst`, `monthly_quota` |
| `GET /admin/plans` | List plans |
| `POST /admin/orgs` | Create an organization: `name`, `plan_id` |
| `GET /admin/orgs` | List organizations |
| `POST /admin/orgs/{org_id}/keys` | Create an API key. The full key is returned **once**; only its hash is stored |

```bash
ADMIN="Authorization: Bearer $ADMIN_TOKEN"

curl -s -X POST localhost:8080/admin/plans -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"pro","rate_limit_per_second":20,"burst":40,"monthly_quota":100000}'

curl -s -X POST localhost:8080/admin/orgs -H "$ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"acme","plan_id":"<plan id from above>"}'

curl -s -X POST localhost:8080/admin/orgs/<org id>/keys -H "$ADMIN"
```

On Windows `cmd`, quoting JSON in `curl` is awkward; `scripts/smoke.py` performs the same three calls.

### Quotes

```bash
curl -i localhost:8080/v1/quote -H "Authorization: Bearer <api key>"
```
Example `200` body:

```json
{"text": "Simplicity is prerequisite for reliability.", "author": "Edsger Dijkstra"}
```

| Status | Meaning |
|---|---|
| `200` | Served. Headers `X-Quota-Limit`, `X-Quota-Remaining`, `X-Quota-Reset` describe the monthly allowance |
| `401 invalid_api_key` | Missing, malformed, unknown, revoked or expired key. Every failure returns the same body |
| `403 org_inactive` | The key is valid but its organization is disabled |
| `429 rate_limited` | Short-term limit hit. `Retry-After` says how many seconds to wait |
| `429 quota_exceeded` | Monthly allowance used. `Retry-After` is the time until the next UTC month |
| `503` | Redis is unavailable. The service fails closed rather than serving unmetered traffic |

## How limits work

- **Scope:** per organization; all of an organization's keys share one limit.
- **Short-term limit:** a token bucket per organization (`rate_limit_per_second`, capacity `burst`).
- **Monthly quota:** a counter per organization and UTC calendar month; a new month starts a new counter.
- **Atomicity:** both checks run in one Redis Lua script, so any number of API instances admit exactly the allowed number of requests. A rejected request changes nothing.
- **Redis down:** `503`, never an unmetered `200`.

## Tests and checks

```bash
pip install -e ".[dev]"      # or the dev requirements you use
pytest                       # all tests
pytest -m "not integration"  # unit and in-memory API tests only
ruff check . && ruff format --check . && mypy .
```

Tests marked `integration` need a reachable Redis (they use database 15). Compose-level checks:

```bash
python scripts/smoke.py        # valid key, bad key, no header, then 500 sequential requests with latency
python scripts/smoke_limit.py  # 200 concurrent requests against a quota of 50: expect 50 x 200 and 150 x 429
```

## Status

| Guarantee | State |
|---|---|
| G-1 Limits correct across instances | Partial: `smoke_limit.py` through nginx and 2 instances gave exactly 50 of 200; the repeated multi-instance test is not written yet |
| G-2 A database dump reveals no usable keys | Keys are stored as HMAC-SHA256 digests only; the dump test is planned |
| G-3 Usage matches requests served | Not built yet (usage pipeline starts in week 2, day 15) |
| G-4 Limiter overhead under 10 ms p95 at 200 rps | Not measured yet. A sequential 500-request check shows about +4 ms at p50 and +6 ms at p95 for the limiter |

Details, test plan and evidence: [docs/DESIGN.md](docs/DESIGN.md) (sections 20 and 21, Appendix B).

## Known limitations

- One Redis and one Postgres; either failing degrades the service (Redis down means the protected route is down).
- Request-path authentication still queries Postgres on every request; moving it to Redis is planned.
- A single static admin token, no per-operator accounts.
- No per-IP throttling and no pepper rotation: a leaked `KEY_PEPPER` means keys must be re-issued.
- Verified on one machine (Windows with Docker Desktop).

The full list is in DESIGN section 22 (and `LIMITATIONS.md` once written).

## Repository layout

```text
app/        api, core (keys, limiter, auth), data (db), models, schemas, services, worker
alembic/    database migrations
nginx/      load balancer config
scripts/    smoke tests against a running compose stack
spikes/     throwaway Redis limiter experiments
tests/      unit, API and Redis integration tests
docs/       DESIGN, DECISIONS, DATABASE_DESIGN, THREAT_MODEL, SPIKE_RESULTS, OPEN_QUESTIONS
```

## Documentation

| Document | Content |
|---|---|
| [DESIGN.md](docs/DESIGN.md) | Architecture, flows, test plan |
| [DECISIONS.md](docs/DECISIONS.md) | Each decision with alternatives and trade-offs |
| [DATABASE_DESIGN.md](docs/DATABASE_DESIGN.md) | Schema, constraints, retention |
| [THREAT_MODEL.md](docs/THREAT_MODEL.md) | Threats and how each is mitigated and tested |
| [SPIKE_RESULTS.md](docs/SPIKE_RESULTS.md) | Redis limiter experiments and measurements |
| [OPEN_QUESTIONS.md](docs/OPEN_QUESTIONS.md) | Questions for the client and the defaults used |