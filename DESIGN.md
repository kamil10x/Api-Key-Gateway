# DESIGN.md: Quota Gateway for the Quotes API

> **Status:** v5, 2026-12-08. Synced to the code through D21 and the 2026-12-08 review fixes (Appendix D). All planned components are built: admin endpoints, key hashing, rotation and revocation, the Redis-only request path, the atomic limiter, the usage pipeline (stream, worker, hourly rollup), `GET /usage`, plan changes, and the Compose stack with three instances behind nginx. G-1, G-2 and G-3 are proven by passing tests (Appendix B). G-4 was measured: it **passes with `appendfsync everysec` and fails by about 1.4 ms with `appendfsync always`** on the reference machine (section 21, decision D-11).
>
> | Document | Content |
> |---|---|
> | [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md) | Silences, contradictions, questions for the client (Q-xx, C-xx) |
> | [DECISIONS.md](DECISIONS.md) | Decision table with alternatives and trade-offs (D-xx) |
> | [DATABASE_DESIGN.md](DATABASE_DESIGN.md) | Schema, constraints, indexes, retention, isolation, ER diagram |
> | [SPIKE_RESULTS.md](SPIKE_RESULTS.md) | Redis Lua limiter experiment, HTTP-level checks, the k6 G-4 measurement |
> | [THREAT_MODEL.md](THREAT_MODEL.md) | Threats T-01 to T-14 and how each is mitigated and checked |
> | [LIMITATIONS.md](LIMITATIONS.md) | What the system does not do, and what each limit costs |
> | [WEEK1_CHECKLIST.md](WEEK1_CHECKLIST.md) | Completion checklist and review preparation |
>
> Evidence files: `docs/evidence/` (G-2, G-3 run output) and `perf/results/` (G-4 reports).
>
> **Honesty rule.** Client requirements (R-xx, G-x, C-x) come from the brief; everything else is our assumption and is marked so. A guarantee is called **proven** only when a passing test exists; Appendix B lists each one. "Measured" means a recorded run whose limits are stated next to it.

---

## 1. Project overview

A small data company sells a read-only quotes API to developers. This project is the service that controls **who** may call it and **how much**.

Operators create organizations and API keys; each organization is on a plan. Developers call `GET /v1/quote` with a key. A plan defines a short-term rate limit and a monthly allowance; going over returns a clear response saying when to retry. Operators rotate and revoke keys (rotation must not break running systems), change plans, and, like customers, see usage over time and what is left this month. The service runs as several instances behind a load balancer.

Four guarantees must be **proven**: (G-1) limits are correct with several instances, (G-2) a stolen database dump reveals no usable keys, (G-3) reported usage matches requests actually served, even across restarts and retries, (G-4) limiter overhead stays under 10 ms p95 at 200 rps.

In one sentence: *an atomic, Redis-based admission step in front of a trivial handler, with Postgres as the durable record and a worker that turns admissions into reports.*

## 2. Goals and non-goals

**Goals:** exact limits across any number of instances (G-1); no usable secret in the database (G-2); usage that never undercounts what was served and overcounts by at most what was in flight at a crash, within the durability window of the Redis fsync policy (G-3, D-11); a measured, explained latency budget (G-4); immediate, bounded-delay revocation; rotation without customer downtime; a design simple enough to explain and modify live.

**Non-goals:** billing, invoicing, overage charging; customer self-signup or any UI; managing quote data (a static dummy list is used); OAuth, JWT, named operator accounts; Redis or Postgres high availability, multi-region; volumetric DDoS protection and TLS design.

## 3. Functional requirements

| ID | Requirement | Source |
|---|---|---|
| FR-01 | Operators create organizations, each on a plan | Brief R-01 |
| FR-02 | Operators create API keys for an organization (fixed admin endpoint) | Brief R-01, C-1 |
| FR-03 | Developers call `GET /v1/quote` with a key; invalid keys are rejected | Brief R-02, C-1 |
| FR-04 | A plan enforces a short-term rate limit and a monthly allowance | Brief R-03 |
| FR-05 | Over-limit requests get a clear response with when to retry | Brief R-04 |
| FR-06 | Operators rotate keys without breaking running systems | Brief R-05 |
| FR-07 | Operators revoke keys | Brief R-05 |
| FR-08 | Customers see usage over time and remaining quota for their organization | Brief R-06, C-1 |
| FR-09 | Operators see usage for any organization | Brief R-06 |
| FR-10 | Operators change an organization's plan | Brief R-07 |
| FR-11 | Several instances run behind a load balancer | Brief R-08 |
| FR-12 | Only `GET /v1/quote` consumes rate limit and quota; `GET /usage` and admin calls do not | **Assumption** (D-03) |
| FR-13 | Every admin action is recorded in an audit log | **Assumption** (D-18) |

## 4. Non-functional requirements

| ID | Requirement | Target | Source |
|---|---|---|---|
| NFR-01 | Limiter overhead | p95 < 10 ms at 200 rps constant, protected route minus unprotected baseline | Brief G-4 |
| NFR-02 | Limit exactness | exactly L admitted when L allowed, any instance count | Brief G-1 |
| NFR-03 | Key secrecy | database dump yields no usable key | Brief G-2 |
| NFR-04 | Usage accuracy | never undercount; overcount <= in-flight at crash; with `appendfsync everysec` a hard crash or power loss can additionally lose up to about 1 s of admissions (D-11) | Brief G-3, stated precisely by us (D-10) |
| NFR-05 | Revocation delay | <= 1 s on all instances | **Assumption** (D-09) |
| NFR-06 | Report freshness | `remaining` real time; series lag < 1 s target, alert at 30 s | **Assumption** (Q-17) |
| NFR-07 | Maintainability | ruff and mypy (strict) clean on every push; no inline suppressions (`# noqa`, `# type: ignore`) in the code or the tests | Brief S-1 |
| NFR-08 | Reproducibility | `docker compose up` starts the system | Brief S-1 |
| NFR-09 | Availability | no SLA stated; behavior under dependency failure defined in section 18 | Brief is silent |

## 5. Assumptions

All are ours and open for confirmation.

| # | Assumption | Decision |
|---|---|---|
| A-01 | Limits are per organization, shared by its keys | D-01 |
| A-02 | A month is the UTC calendar month | D-02 |
| A-03 | Usage counts admitted requests that end 2xx; others are voided | D-03 |
| A-04 | Hard cutoff at quota; no overage; no rollover | D-04 |
| A-05 | Short-term limit is a token bucket | D-05 |
| A-06 | Plan changes apply immediately; no reset or proration | D-13 |
| A-07 | Rotation grace is 24 h by default | D-08 |
| A-08 | Redis down means fail closed | D-12 |
| A-09 | Hourly granularity; raw events 14 days, rollup 13 months | D-15 |
| A-10 | One static admin token | D-18 |
| A-11 | Scale: 1,000 orgs, 10,000 keys, 200 rps peak, 2 to 4 instances | Q-25 |
| A-12 | Instances are reachable only through the load balancer | D-14 |

## 6. Open questions

Full list with defaults: [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md). Those that change the design if answered differently:

| ID | Question | Default applied |
|---|---|---|
| Q-01 | Per-key or per-organization limits? | Per organization |
| Q-03 | What exactly is a "served" request? | Admitted and 2xx |
| Q-05 | Timezone or anchor for "month"? | UTC calendar month |
| Q-08 | Plan change mid-month: reset, prorate, neither? | Neither, immediate |
| Q-11 | Is a lost key recoverable? | No; rotate |
| Q-15 | Acceptable revocation delay? | <= 1 s |
| Q-19 | Bounded difference after a crash acceptable? | Never undercount; overcount <= in-flight (plus the fsync window, D-11) |
| Q-21 | Redis down: fail open or closed? | Closed |
| Q-28 | Instances reachable only through the LB? | Yes |

## 7. Technical decision table

Summary only; reasons, alternatives and trade-offs are in [DECISIONS.md](DECISIONS.md).

| ID | Decision | Selected approach |
|---|---|---|
| D-01 | Limit scope | Per organization |
| D-02 | Monthly window | UTC calendar month |
| D-03 | What counts | Admitted and 2xx; else voided |
| D-04 | Quota exhaustion | Hard cutoff |
| D-05 | Short-term limiter | Token bucket |
| D-06 | Atomicity | Redis, one Lua script |
| D-07 | Key storage | HMAC-SHA256 plus pepper, shown once |
| D-08 | Rotation | Grace window, `active` keys only |
| D-09 | Revocation | Immediate, Redis auth state, no per-instance cache |
| D-10 | Usage pipeline | Event inside admission, stream, worker, Postgres |
| D-11 | Redis durability | AOF `everysec` (revised after the G-4 measurement; `always` is a documented switch), `noeviction`, rebuild after wipe |
| D-12 | Redis down | Fail closed |
| D-13 | Plan change | Immediate, no reset |
| D-14 | Duplicates | LB request-id marker; ignore client keys |
| D-15 | Granularity, retention | Hourly; 14 days raw, 13 months rollup |
| D-16 | `GET /usage` access | Own org by key, or admin plus `org_id` |
| D-17 | Over-limit response | 429, two codes, `Retry-After` |
| D-18 | Admin auth | Static token |
| D-19 | Time source | Redis `TIME`; app clock for month label |
| D-20 | Topology | nginx, N instances, one Redis, one Postgres, worker |
| D-21 | Isolation | `org_id` everywhere, enforced in data access |
| D-22 | Identifiers | UUIDs, random `prefix` |
| D-23 | Quote data | Static list |
| D-24 | Auth header | `Authorization: Bearer` for customers and admin |
| D-25 | Pepper | No versioning; a leak is handled by re-issuing keys (T-12) |
| D-26 | Key state | Derived from `revoked_at` / `expires_at`; no status column |
| D-27 | Request-path auth | Redis only, key entry and org entry read together; Postgres never queried |
| D-28 | G-4 measurement method | k6 inside the Compose network against nginx, constant arrival rate, alternating baseline and protected runs, median of pairs |
| D-29 | Server secrets | `SecretStr`, at least 16 characters or startup fails; equal-cost HMAC for unknown prefixes |

## 8. Rejected alternatives

| Alternative | Rejected because | Decision |
|---|---|---|
| Fixed-window counter | Up to 2x burst at window edges | D-05 |
| Sliding-window log | Memory grows with request rate | D-05 |
| Naive `GET` then `INCR` | Not atomic: admitted 106 to 125 against a limit of 100 in the spike | D-06 |
| `WATCH`/`MULTI` | Retries under contention; the script is simpler and atomic | D-06 |
| Postgres-only counters | Hot-row contention, too slow | D-06 |
| Per-instance in-memory limits | Wrong with several instances | D-06 |
| bcrypt/argon2 for keys | Slow by design, useless for 256-bit secrets, blows the budget | D-07 |
| Reversible encryption of keys | A dump plus the encryption key reveals keys | D-07 |
| JWT as API keys | Cannot be revoked instantly | D-07, D-09 |
| Per-instance key cache | Revocation delay equals the cache TTL | D-09 |
| Emit usage event after serving | A crash in between undercounts | D-10 |
| Synchronous Postgres write per request | Database in the hot path | D-10 |
| Redis `appendfsync always` as the default | Measured: G-4 overhead p95 +11.43 ms (3 pairs), over the 10 ms budget on the reference machine; `everysec` measured +3.91 ms. Kept as a documented switch | D-11 |
| Fail open when Redis is down | Unmetered access; breaks G-1 and G-3 | D-12 |
| Trusting a client `Idempotency-Key` | A client could reuse one key and never consume quota (found in self-review) | D-14 |
| Raw usage kept 90 days | About 1.5 billion rows at the 200 rps peak | D-15 |
| Postgres row-level security | Per-request session state on pooled connections | D-21 |
| Redis Cluster / Sentinel | Beyond project scope; listed as limitation | D-20 |
| Stored `status` column plus `grace_until` | More states that can disagree; grace expiry needs a sweep job | D-26 |
| `hash_version` / pepper versioning | Not a requirement; extra column, config and tests | D-25 |
| Postgres lookup on a Redis miss | An invalid-key flood would reach the database (T-13) | D-27 |

## 9. System architecture

```mermaid
flowchart LR
    C[Developer client] -->|Bearer key| LB[nginx load balancer]
    O[Operator] -->|admin token| LB
    LB -->|adds X-Request-ID| A1[API instance 1]
    LB --> A2[API instance 2]
    LB --> AN[API instance N]
    A1 & A2 & AN -->|auth entry, plan, admit, void| R[(Redis 7, AOF everysec)]
    A1 & A2 & AN -->|admin writes, usage reads| P[(PostgreSQL 15)]
    R -->|usage events stream| W[Usage worker]
    W -->|idempotent insert and hourly rollup| P
```

| Component | Responsibility | State |
|---|---|---|
| nginx | Distribute traffic; assign a unique `X-Request-ID` (overwriting any client value); retry a failed GET on another instance; return 404 for the G-4 baseline route | none |
| API instance (FastAPI) | Authenticate, run the limiter, serve the quote, admin and usage endpoints | none |
| Redis | Auth entries, plan limits, token buckets, monthly counters, request markers, usage stream | derived, rebuildable (D-11) |
| Worker | Stream to Postgres idempotently; hourly rollup; reconcile and sync jobs | none |
| Postgres | Source of truth: plans, orgs, keys, usage, audit | durable |

**Principle:** instances are interchangeable and stateless; all shared state is in Redis or Postgres.

**Repository layout:**

```text
.
├── alembic/
├── app/
│   ├── api/
│   ├── core/
│   ├── data/
│   ├── models/
│   ├── schemas/
│   ├── services/
│   └── worker/
├── docs/
│   └── evidence/          G-2 and G-3 run output
├── nginx/
├── perf/
│   ├── k6_200rps.js
│   └── results/           G-4 reports
├── scripts/               smoke checks and the run_g2/run_g3/run_g4 evidence runners
├── spikes/
├── tests/
│   └── compose/           tests that need the running Compose stack
├── .github/workflows/ci.yml
├── .env.example
├── docker-compose.yml
├── Dockerfile
└── pyproject.toml
```

## 10. Database design

Full detail: [DATABASE_DESIGN.md](DATABASE_DESIGN.md) (ER diagram, DDL sketch, constraints, indexes, retention, isolation).

| Table | Purpose | Key constraints |
|---|---|---|
| `plans` | Rate, burst, monthly quota | unique `name`, positive checks, `burst >= rate` |
| `orgs` | Customer and its plan | unique `name`, FK to plans (RESTRICT), `is_active` |
| `api_keys` | `prefix`, `key_hash`, `label`, `expires_at`, `revoked_at`, `rotated_from_id` | unique `prefix`, unique `key_hash`, unique `rotated_from_id`; no plaintext column; state derived from timestamps |
| `usage_events` | One row per admitted request | primary key `stream_id` (idempotent worker insert) |
| `usage_hourly` | Rollup for reports and counter rebuild | primary key `(org_id, hour)` |
| `audit_log` | Admin actions | append-only grants |

All six tables are built; migrations are under `alembic/versions/`.

## 11. API endpoint sketch

| Endpoint | Auth | Purpose | Built |
|---|---|---|---|
| `GET /v1/quote` | API key | The protected quote (fixed by contract) | D12, limiter D13, Redis auth D18 |
| `GET /v1/quote/baseline` | none | The same handler with no auth or limiter; exists only so G-4 has a baseline. The shipped `nginx/nginx.conf` returns 404 for it, so it is not reachable through the load balancer (see LIMITATIONS.md) | G-4 work |
| `GET /usage` | API key or admin token | Usage and remaining quota (fixed by contract) | D19 |
| `POST /admin/plans` | Admin | Create a plan | D11 |
| `GET /admin/plans` | Admin | List plans | D11 |
| `POST /admin/orgs` | Admin | Create an organization with a plan | D11 |
| `GET /admin/orgs` | Admin | List organizations | D11 |
| `POST /admin/orgs/{org_id}/keys` | Admin | Create a key (the fixed admin endpoint) | D11 |
| `POST /admin/keys/{key_id}/rotate` | Admin | Issue a replacement; old key enters grace | D18 |
| `POST /admin/keys/{key_id}/revoke` | Admin | Revoke immediately | D18 |
| `PUT /admin/orgs/{org_id}/plan` | Admin | Change plan | D19 |
| `GET /healthz` | none | Liveness | skeleton |
| `GET /readyz` | none | Readiness: Redis reachable, epoch present | D17 |

Customer and admin both use `Authorization: Bearer <credential>`; the route decides which kind is checked.

**Create key** returns `201` once, with the only copy of the key:

```json
{ "key_id": "5b1f…", "api_key": "qk_Zk3pQ9_…", "prefix": "…", "org_id": "9c2e…", "label": null, "created_at": "…" }
```

**Successful quote** (`200`) carries `X-Quota-Limit`, `X-Quota-Remaining`, `X-Quota-Reset` for the monthly allowance.

**Rejected, short-term** (`429`, header `Retry-After: 2`):

```json
{ "error": "rate_limited", "message": "Too many requests. Retry in 2 seconds.",
  "retry_after_seconds": 2, "limit": 10, "remaining": 0, "reset_at": "2026-11-20T10:00:02Z" }
```

**Rejected, monthly** (`429`, `Retry-After` = seconds to 00:00 UTC on the first of next month):

```json
{ "error": "quota_exceeded", "message": "Monthly allowance used. Resets at the start of next month (UTC).",
  "retry_after_seconds": 936000, "limit": 100000, "remaining": 0, "reset_at": "2026-12-01T00:00:00Z" }
```

**Usage** `GET /usage?from=2026-11-20T00:00:00Z&to=2026-11-21T00:00:00Z&granularity=hour`:

```json
{ "org_id": "9c2e…", "plan": "pro",
  "period": { "start": "2026-11-01T00:00:00Z", "end": "2026-12-01T00:00:00Z" },
  "quota": 100000, "used": 4210, "remaining": 95790, "granularity": "hour",
  "series": [ { "start": "2026-11-20T09:00:00Z", "count": 312 } ],
  "as_of": "2026-11-20T09:41:07Z" }
```

`used`/`remaining` come from the Redis counter (current); `series` from Postgres may lag, hence `as_of`.

Status codes: `401` malformed, unknown, wrong, revoked or expired key (identical body; an admin token on a customer route is also 401); `403 org_inactive`; `403` for an API key presented on an admin route; `409` rotating a key that is not active; `429` limits; `503` Redis unavailable or not yet rebuilt (with `Retry-After`).

## 12. Authentication flow

```mermaid
sequenceDiagram
    participant C as Client
    participant N as nginx
    participant A as API instance
    participant R as Redis
    participant P as Postgres
    participant W as Worker
    C->>N: GET /v1/quote with Authorization
    N->>A: forward, add X-Request-ID
    A->>R: read key entry by prefix and the org entry
    R-->>A: org_id, key_hash, expires_at, limits (miss means 401)
    A->>A: HMAC with pepper, compare_digest, check expires_at
    A->>R: run admit script
    alt limit hit
        R-->>A: rate_limited or quota_exceeded
        A-->>C: 429 and Retry-After
    else admitted
        R-->>A: ok, remaining, stream_id
        A->>A: run handler
        alt handler returns 2xx
            A-->>C: 200 and X-Quota headers
        else handler fails
            A->>R: run void script
            A-->>C: error response
        end
    end
    R-)W: usage events stream
    W->>P: idempotent insert and hourly rollup
```

1. Parse `qk_<prefix>_<secret>`; a malformed key gets the uniform 401.
2. Look up `key:<prefix>` in Redis. **A miss is a 401**; Postgres is never queried on the request path (D-09, D-27, T-13).
3. Compute `HMAC-SHA256(pepper, secret)`; compare with `hmac.compare_digest`; mismatch is the uniform 401. An unknown prefix burns an equal HMAC (`_dummy_hash`) first, so timing does not reveal whether a prefix exists (D-29).
4. A key whose `expires_at` has passed gets the uniform 401: revocation removes the Redis entry, so a revoked key is a miss. Keys that are `active` or `rotating_out` (`expires_at` still in the future) pass. An organization with `is_active = false` gets `403 org_inactive`.
5. Limits come from the org entry read in the same call as the key entry, then `admit` runs (section 13). Identical on every instance.
6. Admin routes use a separate static bearer token (constant-time compare, an empty token rejects everything); an API key on an admin route gets 403, never access.

> **Implemented (D18).** The request path reads Redis only; a Postgres outage does not affect it. While `meta:epoch` is missing (Redis lost its data and the rebuild is pending) the route returns 503 instead of 401, because a miss proves nothing at that moment.

## 13. Rate-limiting strategy

**Token bucket per organization (D-05).** The bucket holds up to `burst` tokens and refills at `rate_per_sec`; each admitted request takes one. Time comes from Redis `TIME` (D-19), and elapsed time is clamped at zero so a backwards clock step cannot create tokens.

**Illustrative plans (assumed values, not from the brief):**

| Plan | Rate | Burst | Monthly quota |
|---|---|---|---|
| free | 2 / s | 5 | 1,000 |
| pro | 20 / s | 40 | 100,000 |
| business | 100 / s | 200 | 3,000,000 |

**Admission is one Lua script** (D-06), in order: replay check (marker for this request id: `admit` means replay, allow and consume nothing; `void` means fresh attempt); monthly counter check; bucket refill; if tokens < 1 reject `rate_limited` with the wait; otherwise take a token, `INCR` the counter, set the marker, `XADD` the usage event; return `(allowed, reason, remaining, retry_after_ms, stream_id)`. A rejection changes **nothing**. The quota check precedes the bucket check so an exhausted organization is never charged a token.

**Retry-After:** `rate_limited`: `ceil((1 - tokens) / rate)` seconds, minimum 1. `quota_exceeded`: seconds to the next UTC month.

**Evidence** ([SPIKE_RESULTS.md](SPIKE_RESULTS.md)): at the Redis level, exact counts in all scenarios including 4 processes; refill within 1 token of expectation over 3 to 5 s; a naive limiter overshot in every run. Through HTTP (G-1): `tests/compose/test_multi_instance_limits.py` sends 200 concurrent requests at an allowance of 20 through nginx and 3 instances, 20 rounds; every round must give exactly 20 x 200 and 180 x `quota_exceeded`, with all 3 instances serving and `GET /usage` reporting exactly 20. A second test checks the token bucket against `burst + rate x elapsed` and requires every other rejection to be `rate_limited`.

## 14. Monthly quota management

- **Counter:** Redis integer `{org:<id>}:q:<YYYYMM>`; month label from the instance's UTC clock (D-19); TTL = seconds to month end plus 7 days. A new month is a new key, so there is **no reset job**.
- **Check and increment** run in the same script as the bucket, so quota and rate cannot disagree.
- **Void:** a handler failure runs `void`, which decrements once (guarded by an `NX` key) and appends a `void` event, so the counter equals admitted-and-not-voided requests.
- **Plan change:** the next admission reads the new limits; the counter is untouched (D-13). A downgrade below current usage yields `quota_exceeded` until the next month.
- **Reconcile job (worker):** every few minutes compare each active organization's counter with `SUM(usage_hourly)` for the month plus unprocessed stream entries; drift beyond a small tolerance alerts and is corrected. Counter reads are clamped at zero.
- **Rebuild:** after data loss (missing `meta:epoch`) counters are rebuilt from `SUM(usage_hourly)` before the service reports ready (D-11).
- **Month boundary:** a request within the NTP skew of 00:00 UTC on the first can land in the adjacent counter; bounded to milliseconds of traffic.

## 15. API key rotation and revocation

```mermaid
stateDiagram-v2
    [*] --> active : create key
    active --> rotating_out : rotate (old.expires_at = now + grace)
    active --> revoked : revoke (revoked_at = now)
    rotating_out --> expired : expires_at passes
    rotating_out --> revoked : revoke
    expired --> [*]
    revoked --> [*]
```

**States are derived, never stored (D-26).** `active` = `revoked_at IS NULL AND expires_at IS NULL`; `rotating_out` = `revoked_at IS NULL AND expires_at > now`; `expired` = `expires_at <= now`; `revoked` = `revoked_at <= now`. Only `active` and `rotating_out` authenticate (`ApiKey.is_usable` is the single definition).

- **Create:** generate `prefix` and a 256-bit secret; store only the HMAC; write an audit row and the Redis entry **before** the commit, so if Redis is unavailable nothing changed and the call returns 503 (safe to retry); return the full key once.
- **Rotate** (`active` only, else 409): one transaction with a row lock inserts the replacement with `rotated_from_id = old.id` and sets `old.expires_at = now + grace` (default 24 h via `ROTATION_GRACE_SECONDS`, request value clamped to 1 s through 7 days); the old key is then `rotating_out` by derivation. Both Redis entries are written in one `MULTI` before the commit: Redis down means nothing changed (503, retry). Both keys share the organization's limits.
- **Grace expiry:** checked on every request via `expires_at`, so it is exact without a timer.
- **Revoke:** the Postgres transaction sets `revoked_at` and commits, then the Redis entry is deleted in the same request; if the Redis step fails the request returns an error (`redis_update_failed`) and the operator repeats it (idempotent). No per-instance cache, so the next request on any instance is rejected (target <= 1 s).
- **Concurrency:** two simultaneous rotations of one key: the row lock lets one win (201), the other gets 409. A unique index on `rotated_from_id` lets the database reject a second replacement even if the lock is missed.
- **Ordering caveat:** because create and rotate write Redis before the commit, a commit that fails after the Redis write leaves Redis ahead of Postgres until the worker's next sync (LIMITATIONS.md). The plaintext of a new key is never returned in that case.
- **Pepper rotation:** not supported (D-25). See T-12 and section 22.

## 16. Usage tracking and reporting

**Pipeline (D-10):** admit (atomic, durable) -> serve -> stream -> worker -> Postgres.

1. `admit` appends an `admit` event to the stream `usage:events` **inside** the atomic step that increments the counter, so an admitted request always has a recorded event, even if the instance dies immediately.
2. The worker reads through a consumer group and, in **one Postgres transaction**: inserts `ON CONFLICT (stream_id) DO NOTHING RETURNING ...`; increments `usage_hourly` only for rows actually inserted; for `void` events sets `voided_at` on the matching admit row (`WHERE voided_at IS NULL RETURNING ...`) and decrements that hour; commits; then `XACK`s.
3. A crashed worker leaves entries pending; another reclaims them with `XAUTOCLAIM` after an idle timeout (`WORKER_CLAIM_IDLE_MS`). Redelivery is harmless.
4. Retention jobs delete raw events older than 14 days and hourly rows older than 13 months (D-15).

**Precise guarantee (G-3):** at-least-once delivery plus an idempotent write gives an exactly-once effect in Postgres. End to end, usage **never undercounts** requests that returned 2xx and **can overcount by at most the requests in flight** when an instance died. A client retry that is served counts as a separate request (D-14, Q-19); only infrastructure duplicates are removed.

**Durability window (D-11).** The statement above assumes Redis keeps what it acknowledged. With the default `appendfsync everysec`, a hard Redis crash, power loss or VM loss can lose up to about one second of acknowledged admissions: those requests were served but are neither counted nor reported, and quota can be overshot by the same amount. A graceful Redis restart loses nothing. With `appendfsync always` the window is zero at the cost of G-4 (section 21). The G-3 chaos tests restart Redis gracefully and do not exercise this window.

**Reporting:** `GET /usage` returns `used`/`remaining` from the Redis counter and the hour or day series from `usage_hourly` (days summed from hours, UTC). Customers see only the organization of their key; the admin token plus `org_id` sees any (D-16, D-21).

## 17. Multi-instance architecture

- Any number of identical, stateless instances behind nginx; no sticky sessions, local counters, or local caches.
- All limit state lives in Redis and changes through one atomic script (spike: exact across 4 processes; G-1: exact across 3 instances through nginx). Bucket timing uses Redis `TIME`.
- nginx assigns `X-Request-ID` and may retry a failed GET on another instance; the marker in `admit` makes that retry a replay, not a second charge (D-14). The kill-an-instance chaos test exercises exactly this.
- **Trust assumption:** instances must be reachable **only** through nginx, because a client able to choose its own `X-Request-ID` could reuse an id to bypass quota. In Compose the instances publish no ports (A-12).
- Workers scale horizontally through the consumer group.
- **Single points of failure:** one Redis, one Postgres (D-20), stated in section 22.

## 18. Failure modes and recovery

```mermaid
flowchart TD
    S[GET /v1/quote] --> K{Redis reachable and ready?}
    K -- no --> F[503 and Retry-After]
    K -- yes --> L{key entry found and valid?}
    L -- no --> U[uniform 401]
    L -- yes --> M{admit script}
    M -- rate_limited --> R1[429 rate_limited]
    M -- quota_exceeded --> R2[429 quota_exceeded]
    M -- admitted --> H{handler returns 2xx?}
    H -- yes --> OK[200]
    H -- no --> V[void, then error]
```

The "Evidence" column names the G-3 chaos test (`tests/compose/test_g3_chaos.py`) that exercises the row, where one exists.

| Failure | User-visible effect | Behavior and recovery | Evidence | Residual risk |
|---|---|---|---|---|
| Redis down or unreachable | Protected route returns 503 | Fail closed (D-12); short timeouts; resumes when Redis returns | Redis restart test: 3 to 4 x 503 during the outage | Total outage of the protected route; no replica |
| Redis restart, files intact | Brief 503 | AOF restores counters, buckets, stream; shutdown fsyncs the AOF | Restart test: exactly the quota admitted across the restart in 3 runs | With `everysec`, a hard crash or power loss can lose up to about 1 s (D-11) |
| Redis data lost | 503 until rebuilt | Missing `meta:epoch`: rebuild counters from `usage_hourly`, reload keys and plans, then ready | Wipe test: 20 x 503, then exactly quota minus flushed usage admitted | Events not yet flushed (<= worker lag) are lost, so quota can overshoot by that amount |
| Redis memory full | Admission fails, so 503 | `noeviction` rejects writes instead of deleting data; alert at 50% of `maxmemory` | none | Outage until space is freed |
| Postgres down | Admin calls and key creation fail; metered traffic continues | Request path uses Redis only; stream buffers; worker retries and catches up | Postgres-stop test: 25 of 25 admitted requests in Postgres after recovery | Long outage can exhaust Redis memory |
| Worker down or lagging | `series` in `/usage` stale | `as_of` shows it; lag alert; consumer group resumes with no loss | Worker-kill test: 30 of 30 | Reports trail reality |
| Instance crash mid-request | Client may see a connection error | LB retries a GET on another instance; marker prevents double count | Kill-app1 test: exactly quota admitted, no 500 | At most in-flight requests overcounted |
| Duplicate stream delivery | None | Idempotent insert on `stream_id`; rollup only for inserted rows | `test_worker_redelivery_idempotent` (section 20) | None known |
| Redis unavailable during create or rotate | 503, nothing changed | Redis is written before the commit | none | None |
| Redis delete fails after a revoke commit | Admin call returns an error | Operator repeats it (idempotent); the key stays valid until then or the next worker sync | none | Window until the repeat |
| Commit fails after the Redis write (create, rotate) | Admin call returns an error | Redis is ahead of Postgres until the worker's next sync; create is harmless (plaintext never returned); rotate may expire the old key early in Redis | none | Not tested (LIMITATIONS.md) |
| Clock skew between instances | None for limits | Bucket uses Redis `TIME` | none | Month label wrong within milliseconds of the boundary |
| Admin token or pepper leak | See T-11, T-12 | Change `ADMIN_TOKEN`; for the pepper see T-12 | none | Single shared admin token |

## 19. Security considerations

| Topic | Design |
|---|---|
| Key generation | 256 random bits via `secrets.token_urlsafe(32)`; `qk_<prefix>_<secret>` |
| Key storage | `HMAC-SHA256(pepper, secret)` only; pepper in the environment (`KEY_PEPPER`), not in the database; no pepper versioning (D-25); no plaintext column (G-2, T-01) |
| One-time disclosure | The full key appears only in the create and rotate responses |
| Comparison | `hmac.compare_digest`; identical 401 for unknown, wrong, revoked, expired keys; equal-cost HMAC for unknown prefixes (T-03, T-13) |
| Revocation | Immediate, Redis write-through, no per-instance cache (T-02) |
| Request-path isolation | Redis-only lookups; the authentication dependency takes no database session, so an invalid-key flood cannot reach Postgres (T-13) |
| Admin access | Static token, constant-time compare, empty token rejects everything, audited; restrict admin routes to an internal network at the LB (T-11) |
| Tenant isolation | `org_id` on every row; the customer's organization comes from the key, never a parameter (D-21) |
| Server secrets | `KEY_PEPPER` and `ADMIN_TOKEN` are `SecretStr` (never printed by the settings repr); each must be at least 16 characters or the service refuses to start (D-29) |
| Logging | `Authorization` and admin token redacted; no secrets in `audit_log` (T-14); the G-2 test scans all Compose logs for the test key and for the server secrets |
| Config secrets | `.env.example` has placeholders only; real values come from the environment |
| Duplicate trust | `X-Request-ID` trusted only because instances are not directly reachable (A-12) |
| Transport | TLS terminates at the load balancer (out of scope) |

## 20. Testing strategy

**Rule:** a guarantee is claimed only when its test passes. Layers: unit (hashing, retry-after math), SQLite-backed API tests, real-Redis limiter tests, Compose tests through nginx (`tests/compose/`, marker `compose`), chaos (kill an instance, Redis, worker or Postgres under load), performance (k6). The default `pytest` run (184 tests on 2026-12-08) deselects the Compose tests (28); CI runs both in separate jobs.

**Guarantee tests**

| Guarantee | Test | Method / pass criterion | Status |
|---|---|---|---|
| G-1 | `test_quota_is_exact_across_instances` | 3 instances behind nginx; 200 concurrent requests at an allowance of 20; exactly 20 x 200 and 180 x `quota_exceeded`; all instances served; `/usage` shows 20; repeated for 20 rounds | Proven |
| G-1 | `test_rate_limit_is_exact_across_instances` | Burst 30, rate 1: admitted between `burst` and `burst + floor(rate x elapsed) + 1`; every other rejection is `rate_limited` | Proven |
| G-2 | `test_db_dump_no_usable_keys` (compose) | Full `pg_dump`, a dump of the Redis string, hash and stream values, and all Compose logs contain neither the secret nor the key (0 secret matches, 0 key matches); `ADMIN_TOKEN` and `KEY_PEPPER` appear in none of them; the raw `key_hash`, `qk_<prefix>_<key_hash>` and `qk_<prefix>_<prefix>` all get 401 | Proven (`docs/evidence/g2_db_dump_no_usable_keys.txt`) |
| G-2 | `tests/test_keys.py` | The stored column never holds the secret; a different pepper gives a different hash | Proven |
| G-3 | `test_g3_kill_app_instance_under_load` | Kill an instance mid-load; exactly the quota admitted, no 500 | Proven |
| G-3 | `test_g3_redis_restart_under_load` | Restart Redis under load; some 503, never 500; admitted across the restart equals the quota exactly | Proven |
| G-3 | `test_g3_redis_wipe_under_load` | `FLUSHALL` under load; 503 until rebuilt; exactly quota minus flushed usage admitted afterwards | Proven |
| G-3 | `test_g3_worker_kill_and_recovery` | Kill the worker; Postgres usage equals the 200s served (30 and 30) | Proven |
| G-3 | `test_g3_postgres_stop_buffering` | Stop Postgres under load; traffic continues; Postgres usage equals the 200s served after recovery (25 and 25) | Proven |
| G-4 | `perf/k6_200rps.js` via `scripts/run_g4.py` | Constant 200 rps; protected minus baseline p95 < 10 ms; alternating pairs, median | Measured: passes with `everysec`, fails with `always` (section 21) |
| R-05 | `test_rotation_no_downtime_under_load` | Rotate under live traffic; old key only 200 during grace; new key only 200 after cutover | Proven |

The five chaos tests passed three consecutive runs on 2026-12-05 with identical numbers (output in `docs/evidence/g3_chaos.txt`). They ran while Redis used `appendfsync always`; the restart test shuts Redis down gracefully, which fsyncs the AOF, so it is not sensitive to the setting.

**Further tests from the Week 1 contract**

| Threat or requirement | Test | Criterion |
|---|---|---|
| T-02 | `test_revoke_is_immediate_and_idempotent` | Next request on every instance is 401; <= 1 s |
| T-05 | `test_rate_limited_response`, `test_burst_then_429` | Admitted <= burst + rate x duration; Retry-After accurate |
| T-06 | `test_client_idempotency_key_ignored`, `test_same_request_id_counted_once`, `test_lb_retry_counted_once` | Client key ignored; same id counts once; an LB retry counts once |
| T-07 | `test_only_active_keys_rotate`, `test_database_rejects_a_second_replacement` | Two rotates: one 201, one 409 |
| T-09 | `test_redis_down_fails_closed` | All 503, none 200, usage unchanged |
| T-11 | `test_admin_routes_reject_missing_token`, `test_admin_routes_reject_wrong_token`, `test_admin_routes_reject_api_keys_with_403` | Every admin route rejects a missing or wrong token; admin token on `/v1/quote` and API key on `/admin/*` both rejected |
| T-13 | `test_wrong_secret_and_unknown_prefix_look_identical`, `test_bad_credentials_get_the_uniform_401`, `test_quote_path_makes_no_sql_queries` | Identical responses; zero Postgres queries |
| T-14 | `test_admin_actions_are_audited_without_secrets` | No key in audit rows or captured logs |
| G-3 pieces | `test_worker_redelivery_idempotent`, `test_void_is_idempotent_and_retry_is_fresh` | Same batch twice changes nothing; void twice decrements once |
| R-06, R-07 | `test_customers_only_see_their_own_org`, `test_used_quota_carries_over_and_limits_change_at_once`, `test_quota_exceeded_response` | Isolation, immediate plan effect, correct Retry-After |
| T-12 | `test_pepper_version_rotation` | Not applicable (out of scope, D-25) |

`scripts/verify_doc_tests.py` lists every test name in this section and reports any that `pytest --collect-only` cannot find, so the table cannot drift from the suite.

**CI** (`.github/workflows/ci.yml`): job `checks` runs ruff check, ruff format check, mypy and the default pytest run against a Redis service on every push; job `compose` builds the stack, applies migrations, waits for `/readyz` and runs `pytest -m compose`.

## 21. Performance validation

**Target (G-4):** limiter overhead < 10 ms p95 at 200 rps constant. **Definition (C-05):** p95 of `GET /v1/quote` minus p95 of an unprotected baseline route (`GET /v1/quote/baseline`, same handler, no auth or limiter) under identical conditions. The shipped `nginx/nginx.conf` returns 404 for the baseline route; the reported runs were taken with that route reachable, so reproducing them means lifting the block for the duration of a run and restoring it afterwards.

**Method (D-28), `scripts/run_g4.py` and `perf/k6_200rps.js`:** k6 runs in a container on the Compose network and calls nginx (`http://nginx:80`), so Docker Desktop's port forwarding is not in the path; constant arrival rate of 200 rps; 10 s warm-up then 60 s measured; metrics tagged by phase so warm-up is excluded; p50, p95 and p99 exported; error rate, dropped iterations and status codes recorded; baseline and protected runs alternate, 3 pairs, and the **median** overhead is reported. Stack: nginx, 3 API instances, worker, Postgres 15, Redis 7; Windows laptop with Docker Desktop.

**Results (p95 overhead = protected minus baseline):**

| Run | Redis `appendfsync` | Baseline route | p50 overhead | p95 overhead | p99 overhead | Verdict |
|---|---|---|---|---|---|---|
| `before` (2026-12-04) | always | `/healthz` | +78.94 ms | +376.02 ms | not exported | Discarded (harness) |
| `after` (2026-12-04) | always | `/healthz` | +28.63 ms | +379.70 ms | not exported | Discarded (harness) |
| `after_lua` (2026-12-05), 3 pairs | always | `/v1/quote/baseline` | +7.00 ms | +14.78 ms | +26.66 ms | FAIL |
| `final_always` (2026-12-05), 3 pairs | always | `/v1/quote/baseline` | +6.67 ms | +11.43 ms | +20.15 ms | FAIL |
| `after_everysec` (2026-12-05), 1 pair | everysec | `/v1/quote/baseline` | +3.10 ms | +3.91 ms | +7.15 ms | PASS |
| `final_everysec` (2026-12-06), 3 pairs | `everysec` | `/v1/quote/baseline` | +3.34 ms | +3.81 ms | +6.08 ms | PASS |

**Reading it.**
1. The first two runs are not evidence. The load generator reached the stack through Docker Desktop's port forwarding, p99 was not exported, warm-up could not be separated from the measured phase, the baseline was `/healthz` (a different handler), and the rig was saturated (the baseline itself moved from p50 70 ms to 12 ms between runs). They stay in `perf/results/` for history.
2. After the harness was corrected (`after_lua`) the overhead was +14.78 ms p95 with 0 errors and 0 dropped iterations, and the three pairs agreed closely, so the effect was real and stable.
3. The Redis fsync policy explains most of the remaining gap. On the same machine, `always` costs +11.43 ms p95 (pairs: +9.97, +11.44, +11.30 ms; only the first is under 10 ms) and `everysec` costs +3.91 ms in the first single pair and +3.81 ms in the 3-pair confirmation (`final_everysec`). About 7.5 ms of p95 is the fsync that `always` performs on every admit, which on Docker Desktop's virtual disk is slow. This matches the spike (section 6 of SPIKE_RESULTS.md: `admit` p95 2.6 ms with `always` against 0.29 ms without AOF on this machine).
4. Decision D-11 follows: ship `everysec`, keep `always` as a documented switch, and state the durability window (section 16).

**What this does not show.** All numbers come from one Windows/Docker Desktop machine with k6 on the same host; a Linux disk may make `always` affordable, which was not measured. `INFO persistence` showed `aof_delayed_fsync:0`, but that counter only covers the background fsync used by `everysec`, so it says nothing about `always`. The AOF reached about 52 MB without a rewrite; Redis starts an automatic rewrite (a fork) at 64 MB by default, which was not measured under load. Not isolated: nginx upstream keep-alive, the cost of the synchronous database layer on admin routes.

## 22. Known limitations (and readiness for change)

The full list with effects and mitigations is [LIMITATIONS.md](LIMITATIONS.md). The ones that matter most:

| Limitation | Effect |
|---|---|
| Single Redis, single Postgres | Either failing degrades service (Redis: total outage of the protected route) |
| Fail closed on Redis loss | Availability sacrificed for control |
| `appendfsync everysec` (D-11) | A hard crash or power loss can lose up to about 1 s of acknowledged admissions: served but uncounted, quota overshoot by the same amount |
| Overcount on instance crash | Up to the in-flight requests at the crash |
| Loss window after total Redis data loss | Events not yet flushed (<= worker lag) are lost; quota can overshoot by that amount |
| Process-kill and graceful-restart tests cannot show fsync durability | Power-loss behavior of either policy is Redis's documented behavior, not verified here |
| Single static admin token | No per-operator accountability; a leak is full control; `/admin` must be restricted at the network edge |
| No per-IP throttle, no anomaly detection | Floods and stolen-key abuse limited only by plan limits until noticed |
| Month label from the application clock | Milliseconds of misattributed traffic at month boundaries |
| `X-Request-ID` trust | Safe only while instances are unreachable except through nginx |
| `usage_events` unpartitioned | Fine at the assumed average; sustained 200 rps needs daily partitions |
| No pepper rotation | A leaked `KEY_PEPPER` means all keys must be re-issued (T-12, D-25) |
| Revoke window and Redis-ahead-of-Postgres after a failed commit | Short windows repaired by repeating the call or the worker sync; not tested |
| Void only covers a raising handler | A handler that returns a non-2xx response object without raising is not voided |
| A void racing a load-balancer replay | If nginx retries a request on another instance (served as a replay, free) and the first instance later voids, one served request is uncounted: an undercount of one in a rare case |
| `/v1/quote/baseline` exists for G-4 | An unauthenticated route in the code; the shipped nginx configuration returns 404 for it, so it is not reachable through the load balancer; lift the block only for a G-4 run |
| Measurements from one machine | G-4 numbers (and the fsync cost) will differ on other hardware |

**Readiness for the expected mid-month change (C-08).** Plan limits are data; the limiter is generic over a scope key and window; usage is stored hourly.

| Likely change | What it touches |
|---|---|
| Per-key limits instead of per-organization | scope key in the limiter wrapper, a per-key limits source, auth dependency, `test_quota_is_exact_across_instances` |
| New plan tier | a `plans` row (data migration); no code |
| Rolling 30-day window | `admit` script (counter becomes buckets or a sorted set), `Retry-After`, reconcile job |
| Overage allowed | soft-limit flag in `admit`, plan column, usage reporting |

---

## Appendix A. Self-review log (Day 6)

Reviewed as a strict reviewer would. Weaknesses found and what changed:

| # | Weakness | Area | Resolution |
|---|---|---|---|
| 1 | The earlier draft trusted a client `Idempotency-Key` to avoid double counting; a client could send one key forever, use the API free, and bypass the quota | Security, accounting | Marker on a **load-balancer-assigned** request id; client keys ignored (D-14, T-06) |
| 2 | An unknown key fell back to a Postgres lookup, so an invalid-key flood could load the database | Security, scalability | Redis holds every usable key; a miss is a 401 with no database access (D-09, T-13). Implemented in D18 (D-27) |
| 3 | No way to rotate the pepper without invalidating every key | Security | Originally `api_keys.hash_version` (D-07, T-12). Superseded: pepper versioning dropped (D-25) |
| 4 | "Usage matches served" was unprovable: recording after serving leaves a crash window | Accounting | Event written inside admission; guarantee restated precisely (D-10) |
| 5 | A globally unique `request_id` would let reused ids drop usage rows | DB consistency | Row identity is the Redis `stream_id`; `request_id` informational |
| 6 | A Redis restart could silently reset counters; durability settings were unnamed | Reliability | AOF, `noeviction`, epoch rebuild (D-11); spike 4.6 shows why AOF is needed |
| 7 | 90-day raw retention implied about 1.5 billion rows at the 200 rps peak | Scalability | 14 days raw, 13 months rollup; counters rebuilt from the rollup; sizing and partition path (D-15) |
| 8 | Two concurrent rotations of one key could create two replacements | Race condition | Row lock, `active`-only rotation, 409 (D-08); unique `rotated_from_id` (built in D18) |
| 9 | Redis write-through can fail after a Postgres commit, leaving Redis stale | Consistency | Operator retry (idempotent) plus a reconcile job |
| 10 | After a Redis wipe a void of a pre-wipe admission could drive a counter negative | Correctness | Reads clamped at zero; reconcile corrects drift |
| 11 | `X-RateLimit-*` headers were ambiguous between rate and quota | API clarity | Success responses carry `X-Quota-*`; the 429 body describes the limit that triggered |
| 12 | "Redis `TIME` decides the month" over-claimed (Lua cannot format dates) | Correctness | Month label from the app clock, documented as residual risk (D-19) |
| 13 | Three Redis round trips per request may threaten the 10 ms budget | Performance | Listed as the first hypothesis to measure; the real bottleneck turned out to be the fsync policy (section 21) |
| 14 | De-duplication depends on instances being unreachable except through nginx | Security | Assumption A-12, Compose publishes no app ports, listed as a limitation |

## Appendix B. What is and is not proven today

| Claim | State |
|---|---|
| A read-then-write limiter races; the script does not | **Measured** in the spike (10 of 10 naive runs overshot; 0 Lua overshoots) |
| Limits exact across processes at the Redis level | **Measured** in the spike |
| Concurrent duplicate request ids admit once | **Measured** in the spike (200 of 200 rounds) |
| Persistence off loses everything; `always` loses nothing on a process kill | **Measured** in the spike (not power loss) |
| G-1: exact limits across 3 instances through nginx | **Proven:** `test_quota_is_exact_across_instances` (20 rounds) and `test_rate_limit_is_exact_across_instances` |
| G-2: a database dump yields no usable key | **Proven:** compose test over `pg_dump`, the Redis dump and all Compose logs found no secret, no key and no server secret (`ADMIN_TOKEN`, `KEY_PEPPER`), and every replay form got 401 (`docs/evidence/g2_db_dump_no_usable_keys.txt`, passing run of 2026-12-08) |
| G-3: usage matches served across instance kill, Redis restart, Redis wipe, worker kill, Postgres stop | **Proven:** five chaos tests, three consecutive identical runs (`docs/evidence/g3_chaos.txt`); the fsync durability window is not exercised (section 16) |
| G-4: limiter overhead < 10 ms p95 at 200 rps | **Measured:** passes with `everysec` (3 pairs, +3.81 ms p95, `final_everysec`, 2026-12-06), fails with `always` by about 1.4 ms on the reference machine (section 21) |
| Rotation without downtime | **Proven:** `test_rotation_no_downtime_under_load` |
| Compose stack starts with `docker compose up` | **Verified on the student's machine** (Windows, Docker Desktop); CI builds and runs it on every push |
| fsync durability under power loss | **Not verified** (either policy) |

## Appendix C. Final review log (2026-12-05)

Findings from the last review pass and what changed:

| # | Finding | Resolution |
|---|---|---|
| 1 | The first G-2 test inserted its own hash into in-memory SQLite and only proved the model has no plaintext column | Replaced by a Compose test over `pg_dump`, the Redis dump and all logs, plus a replay of the stored values through the real API |
| 2 | The Redis restart test finished its requests before Redis went down, so it never saw an outage | Load now runs for the duration of the restart; 3 to 4 x 503 observed in each of 3 runs |
| 3 | The first k6 runs were unreliable (port forwarding, missing p99, warm-up included, wrong baseline, saturated rig) | Harness rebuilt (D-28); the old reports are kept as history only |
| 4 | `appendfsync always` made G-4 fail by about 1.4 ms | D-11 revised to `everysec`; the durability window is stated in sections 16 and 22 |
| 5 | `KEY_PEPPER` defaulted to an empty string, so a missing pepper failed on the first key operation | `SecretStr` and a 16-character minimum, enforced at startup (D-29) |
| 6 | An unknown key prefix returned before any HMAC, so timing revealed whether a prefix exists | Equal-cost dummy HMAC (D-29) |
| 7 | Create and rotate write Redis before the commit, which section 15 described the other way round | Section 15 corrected; the Redis-ahead-of-Postgres window is listed in LIMITATIONS.md |
| 8 | DECISIONS.md numbered D-24 to D-26 differently from this document and still mentioned `public_id`, `hash_version` and `grace_until` | Numbering aligned; stale text removed |

## Appendix D. Review round after submission (2026-12-08)

Findings from the reviewer's walkthrough preparation and what changed:

| # | Finding | Resolution |
|---|---|---|
| 1 | The brief forbids inline suppressions, but the code had a `# type: ignore` in `config.py`, a `# noqa: S311` in `quotes.py` and `# noqa: E402` comments in `tests/conftest.py` | All removed. The quote handler uses `secrets.choice`; the test environment defaults are still set before the imports in `tests/conftest.py`, which ruff accepts without a comment. ruff check, ruff format and mypy are clean and the default `pytest` run passes (184 tests) |
| 2 | `docs/evidence/g2_db_dump_no_usable_keys.txt` recorded a failed run (`UnboundLocalError` on `logs`) while this document called G-2 proven from it | The G-2 test was run again and passed; the evidence file was replaced with that run (1 passed, 0 secret matches, 0 key matches, all three replay forms 401) |
| 3 | `/v1/quote/baseline` was reachable through the load balancer without authentication | `nginx/nginx.conf` now returns 404 for it; section 21 notes that a G-4 run needs the block lifted |
| 4 | `appendfsync everysec` can lose about 1 s of counted requests on a hard crash | No change in behavior. The window, the measurements that led to it (`always` +11.43 ms p95, `everysec` +3.81 ms) and the alternative are recorded in sections 16, 21 and 22 and in D-11 |