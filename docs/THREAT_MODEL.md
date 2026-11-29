# THREAT_MODEL.md: Quota Gateway for the Quotes API

> **Status:** v1, 2026-11-29. Written in Week 2, after D13, so each threat records both the design and what exists in code today. Threat IDs T-01 to T-14 are the ones referenced from [DESIGN.md](DESIGN.md) and [DECISIONS.md](DECISIONS.md).
>
> **Honesty rule.** *Implemented* means the code exists. *Proven* means a passing test named in DESIGN section 20 exists. A mitigation that is only designed is marked **Planned** with the day it is due. Likelihood and impact ratings are our own assessment, not measurements.

---

## 1. Scope and assets

| ID | Asset | Why it matters |
|---|---|---|
| AS-1 | API key secrets | A stolen key lets someone spend a customer's quota |
| AS-2 | Usage and quota accuracy | The product is metered access; wrong counts mean lost revenue or unfair 429s |
| AS-3 | Availability of `GET /v1/quote` | The thing customers pay for |
| AS-4 | Admin control (orgs, plans, keys) | Full control of who can call what |
| AS-5 | Tenant data (usage per organization) | One customer must never see another's data |
| AS-6 | `KEY_PEPPER` and `ADMIN_TOKEN` | Server-side secrets held in the environment |

**Out of scope:** TLS (terminates at the load balancer), volumetric DDoS, compromise of the host or container runtime, supply-chain attacks on dependencies, Redis or Postgres reachable from outside the Compose network.

## 2. Actors

| Actor | Capability |
|---|---|
| Anonymous client | Can send any HTTP request to the load balancer; has no key |
| Legitimate customer (buggy or hostile) | Has a valid key; may retry aggressively, reuse headers, or try to read other tenants |
| Holder of a stolen key | Has a valid key that is not theirs |
| Holder of a database dump or backup | Can read every Postgres table, but not the environment |
| Holder of the admin token | Can call every `/admin` route |
| Attacker inside the Compose network | Can reach instances, Redis or Postgres directly (assumption A-12 says this should be impossible) |

## 3. Trust boundaries

```mermaid
flowchart LR
    Internet((Internet)) -->|Authorization: Bearer| LB[nginx]
    subgraph Trusted network
        LB -->|X-Request-ID set by nginx| A[API instances]
        A --> R[(Redis)]
        A --> P[(Postgres)]
        R --> W[Worker]
        W --> P
    end
    ENV[/Environment: KEY_PEPPER, ADMIN_TOKEN/] -.-> A
```

Three boundaries matter: **Internet to nginx** (everything is untrusted, including `X-Request-ID` and `Idempotency-Key`), **nginx to instances** (the request id is trusted only because instances are unreachable except through nginx), and **environment to database** (the pepper never enters Postgres, so a dump alone is not enough to verify guesses).

## 4. Threat register

| ID | Threat | Impact | Likelihood | Guarantee | Status today (after D13) |
|---|---|---|---|---|---|
| T-01 | Database dump reveals usable keys | High | Low | G-2 | Implemented, partly proven |
| T-02 | Revoked or expired key keeps working | High | Medium | R-05 | Safe by construction today; cache risk arrives in D18 |
| T-03 | Key guessing or timing attack | High | Low | G-2 | Implemented |
| T-04 | Cross-tenant data exposure | High | Low | R-06 | Planned (D19) |
| T-05 | Retry storm or burst exceeds limits | Medium | High | G-1 | Implemented, integration-tested |
| T-06 | Reused request id or client idempotency key avoids metering | High | Medium | G-3 | Planned (D15 to D17) |
| T-07 | Races across instances (limit overshoot, double rotation) | High | Medium | G-1 | Limiter implemented; rotation planned (D18) |
| T-08 | Postgres outage | Medium | Medium | G-3 | Gap today: Postgres is on the request path until D18 |
| T-09 | Redis outage exploited through fail-open | High | Medium | G-1, G-3 | Implemented (fail closed, 503) |
| T-10 | Redis restart or wipe resets counters or loses usage | High | Medium | G-3 | Compose settings in place; rebuild planned (D17) |
| T-11 | Admin token stolen or admin routes exposed | High | Medium | R-05, R-07 | Implemented; network restriction planned |
| T-12 | Pepper leaked | Low | Low | G-2 | Accepted risk (D-25) |
| T-13 | Invalid-key flood or key-existence oracle | Medium | High | NFR-09 | Uniform 401 implemented; Postgres-free path planned (D18) |
| T-14 | Secrets leak through logs, errors or audit rows | High | Medium | G-2 | Planned checks (D14 to D21) |

## 5. Threats in detail

### T-01 Database dump reveals usable keys (G-2)
- **Attack:** an insider or leaked backup gives the attacker every row of `api_keys`; they try each stored value as a key.
- **Mitigation:** only an HMAC-SHA256 digest of the key is stored, keyed with `KEY_PEPPER` from the environment. The secret is 256 random bits, so even with the pepper nobody can derive a key from a digest. The full key is shown once, at creation. There is no plaintext column.
- **Proof:** unit tests in `tests/test_keys.py` (the stored column never holds the secret). `test_db_dump_no_usable_keys` is planned: dump all tables, try every value as a key, expect 401 for all.
- **Residual:** a dump still reveals which organizations exist and each key's `prefix`, `label` and timestamps.

### T-02 Revoked or expired key keeps working
- **Attack:** a leaked key is revoked, but some instance keeps accepting it.
- **Mitigation today:** every request reads `api_keys` from Postgres and checks `revoked_at` and `expires_at`, so revocation is immediate by construction. **Target (D18):** auth moves to Redis; revoke commits in Postgres and removes the Redis entry in the same request; there is no per-instance cache, so the next request on any instance fails. If the Redis step fails the call returns 500 and the operator retries (idempotent). A reconcile job repairs drift.
- **Proof:** `test_revocation_immediate` (next request on every instance is 401, within 1 s) and `test_rotation_no_downtime`. Both planned for D18.
- **Residual:** a short window between the Postgres commit and the Redis delete when the second step fails.

### T-03 Key guessing or timing attack
- **Attack:** brute-force keys, or measure response times to learn whether a prefix exists or how many bytes matched.
- **Mitigation:** 256-bit secrets; lookup by `prefix`, then `hmac.compare_digest`; an unknown prefix burns an equal HMAC (`_dummy_hash`) so timing does not reveal existence; one uniform 401 body for every failure.
- **Proof:** `tests/test_quote.py` (uniform 401). Timing equality is by design, not measured.
- **Residual:** no per-IP throttle on invalid attempts (see T-13).

### T-04 Cross-tenant data exposure
- **Attack:** a customer asks for another organization's usage, for example `GET /usage?org_id=<other>`.
- **Mitigation:** a customer's organization comes from the authenticated key, never from a parameter; only the admin token may pass `org_id`; every repository function that reads tenant data requires an `org_id` argument (D-21).
- **Proof:** `test_usage_isolation`, including a forged `org_id` query parameter. Planned for D19; today the only customer route returns a static quote.
- **Residual:** isolation is enforced in application code, not by Postgres row-level security (rejected in D-21).

### T-05 Retry storm or burst exceeds limits
- **Attack:** a client hammers the API, or retries immediately after a 429, to exceed its allowance.
- **Mitigation:** token bucket per organization and a monthly counter, both inside one Lua script. A rejection changes nothing, and the quota check comes before the bucket check, so rejected requests never drain tokens or quota. Responses carry `Retry-After`.
- **Proof:** real-Redis integration tests in `tests/test_limiter_redis.py`; `scripts/smoke_limit.py` (quota 50, 200 concurrent requests gave 50 x 200 and 150 x 429). `test_rate_limit_retry_storm` planned.
- **Residual:** rejected requests still cost an auth lookup and a Redis call; capacity is protected only by plan limits.

### T-06 Reused request id or client idempotency key avoids metering (G-3)
- **Attack:** a client sends the same `X-Request-ID` or `Idempotency-Key` on every request so the service treats each as a replay and never charges quota.
- **Mitigation:** nginx overwrites any client `X-Request-ID`; the replay marker uses only that load-balancer id; a client `Idempotency-Key` is ignored (D-14); instances publish no ports (A-12), so clients cannot choose their own id.
- **Proof:** `test_client_idempotency_key_ignored`, `test_duplicate_request_id_counted_once`, `test_lb_retry_counted_once`. Planned for D15 to D17; the Redis-level behavior was measured in the spike.
- **Residual:** if an instance ever becomes directly reachable, this protection fails. Listed as a limitation.

### T-07 Races across instances
- **Attack or fault:** many concurrent requests across instances overshoot a limit; two operators rotate one key at once and create two replacements.
- **Mitigation:** admission is one atomic Lua script, so Redis serializes it. Rotation takes a row lock and checks the key is still active; a unique constraint on `rotated_from_id` is planned so the database itself rejects a second replacement.
- **Proof:** `test_multi_instance_limits` (at least 3 instances, 10x the allowance, exactly L succeed, repeated 20 times) is planned; `smoke_limit.py` through nginx and 2 instances passed once. `test_concurrent_rotate_one_wins` planned for D18.
- **Residual:** none known for the limiter; the single Redis is a single point of failure (T-09).

### T-08 Postgres outage
- **Attack or fault:** Postgres goes down or stalls.
- **Mitigation (target):** the request path uses Redis only, usage events buffer in the Redis stream, and the worker catches up after recovery.
- **Today:** `authenticate_api_key` queries Postgres twice per request, so a Postgres outage currently breaks `GET /v1/quote`. This is a known baseline gap and closes in D18.
- **Proof:** `test_postgres_outage_buffering` (warm-key traffic continues, no loss after recovery). Planned.
- **Residual:** a long outage can fill Redis memory; with `noeviction` Redis then refuses writes and the route returns 503.

### T-09 Redis outage exploited through fail-open
- **Attack or fault:** Redis is unreachable, and the service lets everyone through unmetered.
- **Mitigation:** fail closed (D-12): the protected route returns 503 with `Retry-After`; short timeouts; normal service resumes when Redis returns.
- **Proof:** `test_redis_down_fails_closed` (all 503, none 200, usage unchanged). Behavior implemented in D13; confirm a test exists.
- **Residual:** Redis down means the protected route is down; there is no replica.

### T-10 Redis restart or wipe resets counters or loses usage (G-3)
- **Attack or fault:** a restart or data loss resets monthly counters (free quota) or drops unflushed usage events.
- **Mitigation:** AOF `appendfsync always` and `noeviction`; a missing `meta:epoch` means data loss, so counters are rebuilt from `usage_hourly` before the service reports ready; a periodic reconcile compares counters with Postgres.
- **Proof:** `test_redis_restart_no_usage_loss`, `test_redis_wipe_rebuild`. Planned for D17. Compose settings are in place and verified on the student's machine.
- **Residual:** events not yet flushed when disk is lost (up to worker lag); fsync behavior on power loss is Redis's documented behavior, not verified here.

### T-11 Admin token stolen or admin routes exposed
- **Attack:** the static admin token leaks, or `/admin` is reachable from the internet; the attacker creates keys, changes plans, revokes customers.
- **Mitigation:** a separate static bearer token read from the environment; an API key is not accepted on admin routes, and the admin token is not accepted on customer routes; admin actions are written to the audit log; the token never appears in the repository (`.env.example` holds placeholders). **Planned:** restrict `/admin` to an internal network in `nginx.conf`.
- **Proof:** `test_admin_endpoints_require_token` (every admin route rejects a missing or wrong token), in `tests/test_admin.py`. Also confirm `require_admin` uses `hmac.compare_digest`.
- **Residual:** one shared token means no per-operator accountability, and a leak is full control. Recovery is to change `ADMIN_TOKEN` and restart.

### T-12 Pepper leaked
- **Attack:** `KEY_PEPPER` is exposed (config leak, CI log).
- **Mitigation:** the pepper lives only in the environment. Because every secret is 256 random bits, a leaked pepper plus a database dump still gives no way to derive a key, so the practical impact is small. There is no pepper versioning (D-25).
- **Response:** changing the pepper invalidates every stored hash, so all keys must be re-issued. Do this only if the leak coincides with a dump, or for hygiene.
- **Proof:** none; pepper rotation is out of scope.
- **Residual:** accepted and listed in DESIGN section 22.

### T-13 Invalid-key flood or key-existence oracle
- **Attack:** a flood of random keys loads the database, or response differences reveal which prefixes exist.
- **Mitigation:** one identical 401 body and headers for malformed, unknown, wrong, revoked and expired keys; an equal-cost HMAC for unknown prefixes. **Target (D18):** a Redis miss is a 401 and Postgres is never queried on the request path.
- **Today:** every unknown prefix costs one Postgres query. This is the deliberate D12 baseline, and it is why this threat is only partly mitigated.
- **Proof:** `test_uniform_401` and `test_invalid_key_flood_no_db_queries` (zero Postgres queries). The second is planned for D18.
- **Residual:** no per-IP throttle; floods are limited only by capacity.

### T-14 Secrets leak through logs, errors or audit rows
- **Attack:** a key, token or hash is written to application logs, nginx access logs, error responses, or `audit_log.payload`.
- **Mitigation:** never log the `Authorization` header; the nginx access log format must not include `$http_authorization`; error bodies are generic; `audit_log.payload` never contains keys or hashes; `.env` is gitignored.
- **Proof:** `test_logs_redact_keys` (no key in captured logs). Planned. Also check `nginx.conf` by reading it.
- **Residual:** debug logging added later could reintroduce a leak; the test guards against that.

## 6. Residual risks we accept

| Risk | Where it is listed |
|---|---|
| Single Redis and single Postgres | DESIGN section 22 |
| Single static admin token | T-11, DESIGN section 22 |
| No per-IP throttle or anomaly detection | T-03, T-13 |
| `X-Request-ID` trust depends on nginx being the only entry | T-06, A-12 |
| fsync durability on power loss not independently verified | T-10 |
| No pepper rotation | T-12, D-25 |

## 7. Guarantees and the threats that endanger them

| Guarantee | Threats | Main proof |
|---|---|---|
| G-1 Limits correct across instances | T-05, T-06, T-07, T-09 | `test_multi_instance_limits` |
| G-2 Dump reveals no usable keys | T-01, T-03, T-12, T-14 | `test_db_dump_no_usable_keys` |
| G-3 Usage matches served | T-06, T-08, T-10 | `test_usage_matches_served`, restart and rebuild tests |
| G-4 Limiter overhead < 10 ms p95 | T-05, T-13 (load) | `perf/k6_200rps.js` |

## 8. Findings from writing this document

| # | Finding | Action |
|---|---|---|
| 1 | Auth reads Postgres on every request, so T-08 and T-13 are open until D18 | Keep D18 on the plan; do not claim the Redis-only path in demos |
| 2 | Admin token and customer keys share the `Authorization` header | Add cross-credential tests: admin token on `/v1/quote` and API key on `/admin/*` must both fail |
| 3 | Concurrent rotation relies on a row lock alone | Add a unique constraint on `rotated_from_id` in the D18 migration |
| 4 | `/admin` is reachable wherever nginx is | Restrict it to an internal network in `nginx.conf` |
| 5 | No test yet proves logs are free of secrets | Add `test_logs_redact_keys`; review the nginx log format |