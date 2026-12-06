# THREAT_MODEL.md: Quota Gateway for the Quotes API

> **Status:** v2, 2026-12-05. First written in Week 2 (after D13); updated after D21 so each threat records the mitigation as built and the evidence behind it. Threat IDs T-01 to T-14 are the ones referenced from [DESIGN.md](DESIGN.md) and [DECISIONS.md](DECISIONS.md).
>
> **Honesty rule.** *Implemented* means the code exists. *Proven* means a passing test named in DESIGN section 20 exists. A mitigation that is a deployment responsibility rather than code is marked **Operational**. Likelihood and impact ratings are our own assessment, not measurements.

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

| ID | Threat | Impact | Likelihood | Guarantee | Status (after D21) |
|---|---|---|---|---|---|
| T-01 | Database dump reveals usable keys | High | Low | G-2 | Implemented and proven |
| T-02 | Revoked or expired key keeps working | High | Medium | R-05 | Implemented (Redis-only auth, no cache); short window if the Redis delete fails |
| T-03 | Key guessing or timing attack | High | Low | G-2 | Implemented (equal-cost HMAC for unknown prefixes) |
| T-04 | Cross-tenant data exposure | High | Low | R-06 | Implemented (D19) |
| T-05 | Retry storm or burst exceeds limits | Medium | High | G-1 | Implemented and proven through nginx |
| T-06 | Reused request id or client idempotency key avoids metering | High | Medium | G-3 | Implemented; LB retry exercised by the kill-instance test |
| T-07 | Races across instances (limit overshoot, double rotation) | High | Medium | G-1 | Implemented and proven (limiter); rotation guarded by lock and unique index |
| T-08 | Postgres outage | Medium | Medium | G-3 | Mitigated and proven (Postgres-stop test) |
| T-09 | Redis outage exploited through fail-open | High | Medium | G-1, G-3 | Implemented and proven (503 during restart and wipe) |
| T-10 | Redis restart or wipe resets counters or loses usage | High | Medium | G-3 | Implemented and proven for restart and wipe; fsync window remains (D-11) |
| T-11 | Admin token stolen or admin routes exposed | High | Medium | R-05, R-07 | Implemented; network restriction is Operational |
| T-12 | Pepper leaked | Low | Low | G-2 | Accepted risk (D-25) |
| T-13 | Invalid-key flood or key-existence oracle | Medium | High | NFR-09 | Implemented (Redis-only path, uniform 401) |
| T-14 | Secrets leak through logs, errors or audit rows | High | Medium | G-2 | Implemented; all Compose logs scanned in the G-2 test |

## 5. Threats in detail

### T-01 Database dump reveals usable keys (G-2)
- **Attack:** an insider or leaked backup gives the attacker every row of `api_keys`; they try each stored value as a key.
- **Mitigation:** only an HMAC-SHA256 digest of the secret is stored, keyed with `KEY_PEPPER` from the environment. The secret is 256 random bits, so even with the pepper nobody can derive a key from a digest. The full key is shown once, at creation. There is no plaintext column.
- **Proof:** `test_db_dump_no_usable_keys` (Compose): a full `pg_dump` (15.6 MB, 230 audit rows), the Redis dump (32 KB) and all Compose logs (34 MB) contain neither the secret nor the full key; replaying the raw `key_hash`, `qk_<prefix>_<key_hash>` and `qk_<prefix>_<prefix>` through the real API gives 401 (`docs/evidence/g2_db_dump_no_usable_keys.txt`). Unit tests in `tests/test_keys.py` check that the stored column never holds the secret.
- **Residual:** a dump still reveals which organizations exist and each key's `prefix`, `label` and timestamps.

### T-02 Revoked or expired key keeps working
- **Attack:** a leaked key is revoked, but some instance keeps accepting it.
- **Mitigation:** auth state is in Redis only (D-27). Revoke commits in Postgres and deletes the Redis entry in the same request; there is no per-instance cache, so the next request on any instance fails. An expired `rotating_out` key is rejected by its `expires_at` on every request. If the Redis step of a revoke fails, the call returns an error and the operator repeats it (idempotent); the worker sync also rewrites Redis from Postgres.
- **Proof:** `test_rotation_no_downtime_under_load` (old key works during grace, new key after cutover); `test_revocation_immediate` (next request is 401).
- **Residual:** a window between the Postgres commit and a failed Redis delete (LIMITATIONS.md).

### T-03 Key guessing or timing attack
- **Attack:** brute-force keys, or measure response times to learn whether a prefix exists or how many bytes matched.
- **Mitigation:** 256-bit secrets; lookup by `prefix`, then `hmac.compare_digest`; an unknown prefix burns an equal HMAC (`_dummy_hash`) so timing does not reveal existence; one uniform 401 body for every failure (D-29).
- **Proof:** `test_uniform_401`. Timing equality is by design and was not measured.
- **Residual:** no per-IP throttle on invalid attempts (see T-13).

### T-04 Cross-tenant data exposure
- **Attack:** a customer asks for another organization's usage, for example `GET /usage?org_id=<other>`.
- **Mitigation:** a customer's organization comes from the authenticated key, never from a parameter; only the admin token may pass `org_id`; every repository function that reads tenant data requires an `org_id` argument (D-21).
- **Proof:** `test_usage_isolation`, including a forged `org_id` query parameter.
- **Residual:** isolation is enforced in application code, not by Postgres row-level security (rejected in D-21).

### T-05 Retry storm or burst exceeds limits
- **Attack:** a client hammers the API, or retries immediately after a 429, to exceed its allowance.
- **Mitigation:** token bucket per organization and a monthly counter, both inside one Lua script. A rejection changes nothing, and the quota check comes before the bucket check, so rejected requests never drain tokens or quota. Responses carry `Retry-After`.
- **Proof:** real-Redis tests in `tests/test_limiter_redis.py`; through nginx and 3 instances, `test_quota_is_exact_across_instances` (20 rounds, exactly the allowance) and `test_rate_limit_is_exact_across_instances` (admitted within `burst + rate x elapsed`); `test_rate_limit_retry_storm`.
- **Residual:** rejected requests still cost a Redis read and the admit call; capacity is protected only by plan limits.

### T-06 Reused request id or client idempotency key avoids metering (G-3)
- **Attack:** a client sends the same `X-Request-ID` or `Idempotency-Key` on every request so the service treats each as a replay and never charges quota.
- **Mitigation:** nginx overwrites any client `X-Request-ID`; the replay marker uses only that load-balancer id; a client `Idempotency-Key` is ignored (D-14); instances publish no ports (A-12), so clients cannot choose their own id.
- **Proof:** `test_client_idempotency_key_ignored`, `test_duplicate_request_id_counted_once`, `test_lb_retry_counted_once`. The Redis-level behavior was measured in the spike (200 of 200 rounds), and the kill-instance chaos test shows nginx retries do not double count (exactly the quota admitted).
- **Residual:** if an instance ever becomes directly reachable, this protection fails. Listed as a limitation.

### T-07 Races across instances
- **Attack or fault:** many concurrent requests across instances overshoot a limit; two operators rotate one key at once and create two replacements.
- **Mitigation:** admission is one atomic Lua script, so Redis serializes it. Rotation takes a row lock and checks the key is still active; a unique index on `rotated_from_id` makes the database itself reject a second replacement.
- **Proof:** `test_quota_is_exact_across_instances` (20 rounds, 3 instances, 10x the allowance, exactly the allowance succeeds); `test_concurrent_rotate_one_wins` (one 201, one 409).
- **Residual:** none known for the limiter; the single Redis is a single point of failure (T-09).

### T-08 Postgres outage
- **Attack or fault:** Postgres goes down or stalls.
- **Mitigation:** the request path uses Redis only (D-27), usage events buffer in the Redis stream, and the worker catches up after recovery.
- **Proof:** `test_g3_postgres_stop_buffering`: with Postgres stopped, traffic continued (25 admitted); after recovery Postgres held all 25.
- **Residual:** a long outage can fill Redis memory; with `noeviction` Redis then refuses writes and the route returns 503.

### T-09 Redis outage exploited through fail-open
- **Attack or fault:** Redis is unreachable, and the service lets everyone through unmetered.
- **Mitigation:** fail closed (D-12): the protected route returns 503 with `Retry-After`; short timeouts; normal service resumes when Redis returns.
- **Proof:** `test_redis_down_fails_closed`; the Redis restart test saw 3 to 4 x 503 in each of 3 runs and never a 500; the wipe test saw 20 x 503.
- **Residual:** Redis down means the protected route is down; there is no replica.

### T-10 Redis restart or wipe resets counters or loses usage (G-3)
- **Attack or fault:** a restart or data loss resets monthly counters (free quota) or drops unflushed usage events.
- **Mitigation:** AOF and `noeviction`; a missing `meta:epoch` means data loss, so counters are rebuilt from `usage_hourly` before the service reports ready; a periodic reconcile compares counters with Postgres.
- **Proof:** `test_g3_redis_restart_under_load` (exactly the quota admitted across the restart, 3 runs) and `test_g3_redis_wipe_under_load` (503 until rebuilt, then exactly quota minus flushed usage).
- **Residual:** (1) with `appendfsync everysec` (D-11) a hard crash or power loss can lose about 1 s of acknowledged admissions; (2) after a total wipe, events not yet flushed (up to the worker lag) are lost, so quota can overshoot by that amount; the wipe test waits for the flush first and does not measure this. Neither fsync policy was verified under power loss.

### T-11 Admin token stolen or admin routes exposed
- **Attack:** the static admin token leaks, or `/admin` is reachable from the internet; the attacker creates keys, changes plans, revokes customers.
- **Mitigation:** a separate static bearer token read from the environment (`SecretStr`, at least 16 characters, compared with `hmac.compare_digest`, an empty token rejects everything); an API key on an admin route gets 403; the admin token is not accepted on customer routes; admin actions are written to the audit log; the token never appears in the repository (`.env.example` holds placeholders). **Operational:** restrict `/admin` to an internal network at the load balancer.
- **Proof:** `test_admin_endpoints_require_token` (every admin route rejects a missing or wrong token; cross-credential cases).
- **Residual:** one shared token means no per-operator accountability, and a leak is full control. Recovery is to change `ADMIN_TOKEN` and restart. The application does not itself restrict where admin calls come from.

### T-12 Pepper leaked
- **Attack:** `KEY_PEPPER` is exposed (config leak, CI log).
- **Mitigation:** the pepper lives only in the environment and is a `SecretStr` of at least 16 characters, so the settings repr never prints it and a trivially short value is refused at startup. Because every secret is 256 random bits, a leaked pepper plus a database dump still gives no way to derive a key, so the practical impact is small. There is no pepper versioning (D-25).
- **Response:** changing the pepper invalidates every stored hash, so all keys must be re-issued. Do this only if the leak coincides with a dump, or for hygiene.
- **Proof:** none; pepper rotation is out of scope.
- **Residual:** accepted and listed in LIMITATIONS.md.

### T-13 Invalid-key flood or key-existence oracle
- **Attack:** a flood of random keys loads the database, or response differences reveal which prefixes exist.
- **Mitigation:** one identical 401 body and headers for malformed, unknown, wrong, revoked and expired keys; an equal-cost HMAC for unknown prefixes; a Redis miss is a 401 and the authentication dependency takes no database session, so Postgres is never queried on the request path (D-27).
- **Proof:** `test_uniform_401` and `test_invalid_key_flood_no_db_queries` (zero Postgres queries).
- **Residual:** no per-IP throttle; floods are limited only by capacity, and each costs a Redis read.

### T-14 Secrets leak through logs, errors or audit rows
- **Attack:** a key, token or hash is written to application logs, nginx access logs, error responses, or `audit_log.payload`.
- **Mitigation:** never log the `Authorization` header; error bodies are generic; `audit_log.payload` holds only prefixes, ids and labels, never keys or hashes; settings secrets are `SecretStr`; `.env` is gitignored. Corrupt-entry log lines name only the key prefix.
- **Proof:** the G-2 test scans all Compose logs (application, worker and nginx, 34 MB) for the test secret and key and found none; `test_logs_redact_keys` checks captured application logs.
- **Residual:** the scan covers one test key and the logs of one run; debug logging added later could reintroduce a leak, and the tests guard against that.

## 6. Residual risks we accept

| Risk | Where it is listed |
|---|---|
| Single Redis and single Postgres | LIMITATIONS.md |
| Single static admin token | T-11, LIMITATIONS.md |
| No per-IP throttle or anomaly detection | T-03, T-13 |
| `X-Request-ID` trust depends on nginx being the only entry | T-06, A-12 |
| About 1 s of acknowledged admissions can be lost on a hard crash or power loss (`everysec`) | T-10, D-11 |
| Events unflushed at a total Redis wipe are lost (quota overshoot) | T-10 |
| Revoke window and Redis-ahead-of-Postgres after a failed commit | T-02, LIMITATIONS.md |
| fsync durability on power loss not independently verified | T-10 |
| No pepper rotation | T-12, D-25 |

## 7. Guarantees and the threats that endanger them

| Guarantee | Threats | Main proof |
|---|---|---|
| G-1 Limits correct across instances | T-05, T-06, T-07, T-09 | `test_quota_is_exact_across_instances` |
| G-2 Dump reveals no usable keys | T-01, T-03, T-12, T-14 | `test_db_dump_no_usable_keys` |
| G-3 Usage matches served | T-06, T-08, T-10 | the five `test_g3_*` chaos tests |
| G-4 Limiter overhead < 10 ms p95 | T-05, T-13 (load) | `perf/k6_200rps.js` (passes with `everysec`, DESIGN section 21) |

## 8. Findings from writing this document

| # | Finding | Status |
|---|---|---|
| 1 | Auth read Postgres on every request, so T-08 and T-13 were open until D18 | Resolved in D18 (D-27); proven by the Postgres-stop test |
| 2 | Admin token and customer keys share the `Authorization` header | Resolved: API key on admin gets 403, admin token on a customer route is a 401; cross-credential tests |
| 3 | Concurrent rotation relied on a row lock alone | Resolved: unique index on `rotated_from_id` |
| 4 | `/admin` is reachable wherever nginx is | Open, Operational: restrict at the network edge |
| 5 | No test proved logs are free of secrets | Resolved: the G-2 test scans all Compose logs |
| 6 | An empty pepper let the service start and fail late; an unknown prefix returned early | Resolved (D-29) |
| 7 | `appendfsync always` threatened G-4 | Resolved by measurement and D-11; the durability window is documented |
| 8 | Unflushed events are lost on a total Redis wipe | Accepted, documented in T-10 and LIMITATIONS.md |