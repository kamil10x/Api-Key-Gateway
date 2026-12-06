# DECISIONS.md: Technical and business decisions

> Day 2 deliverable, revised 2026-12-05 to match the code through D21. Every decision is **proposed** until the client or mentor confirms it. "Source" says whether it follows from the brief or is our assumption. Question IDs refer to [OPEN_QUESTIONS.md](OPEN_QUESTIONS.md); threat IDs to [THREAT_MODEL.md](THREAT_MODEL.md). Evidence is in [SPIKE_RESULTS.md](SPIKE_RESULTS.md) and `docs/evidence/`; nothing below is claimed as *proven* until the matching test in DESIGN section 20 exists and passes.
>
> **Revision history.** D-11 was revised after the G-4 measurement (`always` to `everysec`). D-24 to D-26 were renumbered to match DESIGN.md. D-07, D-08 and D-22 had text left over from early drafts (`public_id`, `hash_version`, `grace_until`); it is corrected. D-27 to D-29 were added for decisions made while building.

## Summary table

| ID | Decision | Selected approach | Source |
|---|---|---|---|
| D-01 | Scope of limits | Per organization | Assumption (Q-01) |
| D-02 | Monthly window | UTC calendar month | Assumption (Q-05) |
| D-03 | What counts as usage | Admitted and ending 2xx; otherwise voided | Assumption (Q-02, Q-03) |
| D-04 | Quota exhaustion | Hard cutoff, no overage, no rollover | Assumption (Q-06, Q-07) |
| D-05 | Short-term limiter | Token bucket (rate + burst) | Assumption (Q-04) |
| D-06 | Limiter state and atomicity | Redis, one Lua script for the whole decision | Follows R-08, G-1 |
| D-07 | API key format and storage | `qk_<prefix>_<secret>`, HMAC-SHA256 with a pepper, shown once | Follows G-2 |
| D-08 | Rotation | Overlap with a grace window; only `active` keys rotate | Follows R-05 |
| D-09 | Revocation | Immediate; auth state in Redis, no per-instance cache | Follows R-05 |
| D-10 | Usage pipeline | Event written inside admission, then stream, worker, Postgres | Follows G-3 |
| D-11 | Redis durability | AOF `appendfsync everysec` (revised), `noeviction`, rebuild after wipe; `always` is a documented switch | Follows G-3, G-4 |
| D-12 | Redis unavailable | Fail closed (503) | Assumption (Q-21) |
| D-13 | Plan change | Immediate, no reset, no proration | Assumption (Q-08) |
| D-14 | Duplicate requests | De-duplicate on a load-balancer request id; ignore client idempotency keys | Follows G-3 |
| D-15 | Usage granularity and retention | Hourly rollup; raw events 14 days; rollup 13 months | Assumption (Q-16, Q-18) |
| D-16 | `GET /usage` access | Own org via API key, or admin token plus `org_id` | Assumption (Q-20) |
| D-17 | Over-limit response | HTTP 429, two error codes, `Retry-After` | Follows R-04 |
| D-18 | Admin authentication | One static token from the environment | Assumption (Q-14, Q-26) |
| D-19 | Time source | Redis `TIME` for the bucket; instance UTC clock for the month label | Our design |
| D-20 | Topology | nginx, N stateless instances, single Redis, single Postgres, separate worker | Follows R-08 |
| D-21 | Tenant data isolation | `org_id` on every tenant row, enforced in the data-access layer | Our design |
| D-22 | Identifiers | UUID primary keys; random `prefix` for keys | Our design |
| D-23 | Quote data | Static in-code list, no parameters | Assumption (Q-30) |
| D-24 | Authorization header | `Authorization: Bearer` for customers and admin | Our design |
| D-25 | Pepper versioning | None; a leaked pepper means re-issuing keys | Our design |
| D-26 | Key state | Derived from `revoked_at` and `expires_at`; no status column | Our design |
| D-27 | Request-path authentication | Redis only; key entry and org entry read together; Postgres never queried | Follows G-4, T-13 |
| D-28 | G-4 measurement method | k6 inside the Compose network, constant arrival rate, alternating pairs, median | Follows G-4, C-05 |
| D-29 | Server secrets | `SecretStr`, at least 16 characters or startup fails; equal-cost HMAC for unknown prefixes | Follows G-2, T-03 |

---

## D-01 Scope of limits
- **Selected:** limits (rate and monthly) belong to the organization and are shared by all of its keys.
- **Reason:** the plan belongs to the organization (R-01). Per-key limits would let a customer multiply capacity by minting keys.
- **Alternatives:** per key; per key with an org-wide cap on top.
- **Trade-offs:** one noisy key can starve the others in the same org. Mitigation is operational (revoke it). A per-key override is a likely mid-month change, so the limiter takes a *scope key* argument (DESIGN section 22). Max 20 active keys per org (Q-13).

## D-02 Monthly window
- **Selected:** UTC calendar month. Counter key includes `YYYYMM`; there is no reset job.
- **Reason:** predictable for clients, no per-org billing anchor to store, resets by the key simply changing.
- **Alternatives:** per-org billing cycle (anniversary); rolling 30 days.
- **Trade-offs:** all organizations reset at the same instant; customers in other timezones see a "midnight UTC" reset. A rolling window needs a different data structure (sorted set or day buckets) and is listed as a likely change.

## D-03 What counts as usage
- **Selected:** a request is counted when it is **admitted** (passes the limiter) and the handler returns **2xx**. If the handler ends in anything else, a `void` reverses the counter and the usage row. 401, 403, and 429 are never admitted. `GET /usage` and admin calls consume nothing.
- **Reason:** matches "requests actually served" (G-3) while keeping the admission decision atomic with the limit check.
- **Alternatives:** count on arrival (charges failures); count after the response (leaves a crash window that undercounts and cannot be made atomic with the limit).
- **Trade-offs:** a crash between admit and response counts a request that may not have been served (overcount, bounded by in-flight requests). The void adds one extra Redis call on the failure path only. The void covers a handler that raises, not one that returns a non-2xx response object (LIMITATIONS.md).

## D-04 Quota exhaustion
- **Selected:** hard cutoff at quota; no overage; unused quota does not roll over.
- **Reason:** simplest behavior that satisfies "going over returns a clear response". Billing is out of scope.
- **Alternatives:** soft limit with overage tracking; rollover.
- **Trade-offs:** no graceful degradation for customers near the limit. Adding overage later is a plan column plus a flag in the script.

## D-05 Short-term limiter algorithm
- **Selected:** token bucket: `rate_per_sec` refill, `burst` capacity, one token per request.
- **Reason:** allows legitimate bursts, O(1) state per org, gives an exact wait time for `Retry-After`.
- **Alternatives:** fixed window (up to 2x burst at window edges); sliding window log (memory grows with request rate); sliding window counter (approximate).
- **Trade-offs:** two parameters per plan to explain to customers. Float arithmetic in Lua; the spike measured refill accuracy (SPIKE_RESULTS 4.4) and the G-1 rate test checks the ceiling through nginx.

## D-06 Limiter state and atomicity
- **Selected:** all limit state in Redis; the whole decision (replay check, quota check, bucket refill and take, counter increment, event append) runs as **one Lua script**.
- **Reason:** several instances (R-08) need shared state, and a read-then-write sequence loses updates. The spike reproduced this: a naive GET/INCR admitted 106 to 125 requests against a limit of 100 while the script admitted exactly 100 in every run. Through nginx and 3 instances the script also admitted exactly the allowance in 20 of 20 rounds (G-1).
- **Alternatives:** Redis `INCR` + `EXPIRE` (fixed window only); `WATCH/MULTI` optimistic transactions (retries under contention); Postgres counters (hot row, too slow); per-instance in-memory limits (wrong with N instances); distributed lock (slower, failure-prone).
- **Trade-offs:** Lua runs on Redis's single thread, so script cost bounds throughput; the script must stay small. Redis becomes a single point of failure (D-12, D-20). Cluster would need all keys of one org in one slot (hash tag `{org:<id>}`).

## D-07 API key format and storage
- **Selected:** key = `qk_<prefix>_<secret>`; `prefix` is 6 random bytes in hex, stored in clear as the lookup id; `secret = secrets.token_urlsafe(32)` (256 bits); store `HMAC-SHA256(pepper, secret)` as `key_hash`; compare with `hmac.compare_digest`; the pepper is held outside the database; the full key is shown once.
- **Reason:** G-2. A 256-bit random secret cannot be guessed, so a slow hash (bcrypt, argon2) adds cost without security and would consume the latency budget. The pepper means a database dump alone cannot be used to verify guesses. Proven by the G-2 compose test (secret absent from `pg_dump`, the Redis dump and all logs; stored values replayed through the API get 401).
- **Alternatives:** bcrypt/argon2 (tens of ms per request); plain SHA-256 without a pepper (safe for high-entropy secrets but no extra layer); storing keys encrypted (reversible, so a dump plus the encryption key reveals keys); JWT as API keys (hard to revoke).
- **Trade-offs:** losing the pepper invalidates all keys (D-25). The `prefix` is stored in clear to find the entry; it is not a secret. Redis also holds `key_hash`; it is as harmless as the database copy.

## D-08 Rotation
- **Selected:** rotation creates a new `active` key with `rotated_from_id` set and gives the old key `expires_at = now + grace` (default 24 h via `ROTATION_GRACE_SECONDS`; a request may ask for 1 s to 7 days). Both keys work during the window; the old key is `rotating_out` by derivation (D-26). Only `active` keys can be rotated (otherwise 409). The transition runs in one transaction under a row lock, and a unique index on `rotated_from_id` backs the lock.
- **Reason:** R-05, customers need time to deploy the new key.
- **Alternatives:** in-place secret swap (breaks running clients); two permanent key slots per organization.
- **Trade-offs:** during the window a leaked old key stays usable unless revoked explicitly. Proven under live traffic by `test_rotation_no_downtime_under_load`.

## D-09 Revocation
- **Selected:** revoke commits `revoked_at` in Postgres, then deletes the Redis auth entry in the same request; if the Redis step fails the request returns an error and the operator repeats it (the operation is idempotent). There is no per-instance cache, so the next request on any instance sees it. Target <= 1 s. Redis holds **exactly the keys that may authenticate** (`active` and `rotating_out`); a revoked key is removed, and a Redis miss means 401 with no Postgres lookup (so an invalid-key flood cannot reach the database, T-13).
- **Reason:** a stolen key must die quickly (T-02) and the delay must be bounded and testable.
- **Alternatives:** short-TTL in-process cache (delay = TTL on every instance); pub/sub invalidation (lost messages leave stale caches); checking Postgres per request (latency).
- **Trade-offs:** every request reads the key entry from Redis (see D-27 for how this is kept to one read). Redis must always be fully populated, which is why a wipe forces a rebuild before serving (D-11). Between a committed revoke and a failed Redis delete the key still authenticates (LIMITATIONS.md).

## D-10 Usage pipeline
- **Selected:** the `admit` script appends a usage event to a Redis Stream **atomically** with the counter increment. A worker reads the stream through a consumer group, inserts into Postgres with `ON CONFLICT (stream_id) DO NOTHING`, updates the hourly rollup only for rows actually inserted, then acknowledges. Voids are events that reference the admit event.
- **Reason:** G-3. There is no window between "limit consumed" and "event recorded". At-least-once delivery plus an idempotent write gives an exactly-once effect in Postgres. Chaos tests (kill an instance, Redis restart, Redis wipe, kill the worker, stop Postgres) show Postgres usage equal to the 200s served.
- **Alternatives:** write to Postgres synchronously per request (latency, DB in the hot path); emit the event after serving (crash undercounts); batch counters flushed periodically (loses data on crash).
- **Trade-offs:** reports from the series lag by the worker lag. The guarantee is "never undercount; overcount at most in-flight requests", not literal equality (Q-19), and it is subject to the durability window in D-11.

## D-11 Redis durability (revised 2026-12-05)
- **Selected:** `appendonly yes`, `appendfsync everysec`, `maxmemory-policy noeviction`. `appendfsync always` remains available as a one-flag change in `docker-compose.yml`. At startup a missing `meta:epoch` key means Redis lost its data; the service reports not-ready, rebuilds each current-month counter from `SUM(usage_hourly)`, reloads **all** usable keys and plan data from Postgres, sets the epoch, then serves (a single instance does the rebuild under a lock).
- **Reason:** a Redis restart must not lose acknowledged admissions (G-3), so AOF is required; `noeviction` because eviction would silently delete counters and keys. The fsync policy was decided by measurement. Week 1 chose `always` and predicted it might threaten G-4. The k6 runs confirmed it on the reference machine (Windows, Docker Desktop): protected-minus-baseline p95 was **+11.43 ms with `always`** (3 pairs, over the 10 ms budget) and **+3.91 ms with `everysec`**. About 7.5 ms of p95 is the fsync that `always` performs on every admit (SPIKE_RESULTS section 8).
- **Alternatives:** `always` (no acknowledged loss on power loss, but fails G-4 here; a faster disk may change that, not measured); RDB snapshots only; Redis as a non-durable cache with a Postgres rebuild only.
- **Trade-offs:** with `everysec`, a hard Redis crash, power loss or VM loss can lose up to about one second of acknowledged admissions. Those requests were served but are neither counted nor reported, and quota can be overshot by the same amount. This is a bounded undercount, and it is stated in DESIGN section 16. A graceful restart fsyncs the AOF on shutdown and loses nothing. The spike's `kill -9` test and the G-3 restart test cannot distinguish the two policies, so the window is Redis's documented behavior, not something this project measured. The AOF also grows until Redis rewrites it (automatic at 64 MB by default, which forks the process and was not measured under load).
- **Revisit when:** the deployment disk makes `always` affordable (re-run `scripts/run_g4.py` and `scripts/run_g3.py`), or the client states that zero loss on a Redis crash is required.

## D-12 Redis unavailable
- **Selected:** fail closed. `GET /v1/quote` returns 503 with `Retry-After`. Admin endpoints keep working for Postgres-only operations; key creation and rotation need Redis and return 503 with nothing changed.
- **Reason:** without Redis neither the limit nor the usage record can be trusted. Serving unmetered traffic breaks G-1 and G-3.
- **Alternatives:** fail open; fail open with a conservative local limit per instance.
- **Trade-offs:** Redis outage means total outage of the protected endpoint. Accepted and documented (Q-21, Q-22). Observed in the Redis restart and wipe chaos tests (503, never 500).

## D-13 Plan change
- **Selected:** immediate; no reset and no proration of current-month usage. A downgrade below current usage leaves the org over quota until the next month. Write-through to Redis and an audit entry.
- **Reason:** least surprising and simplest; every request reads current plan data.
- **Alternatives:** apply at next period; prorate quota; refuse a downgrade that leaves the org over quota.
- **Trade-offs:** a downgrade can cut a customer off instantly. The operator is told in the response (current usage vs new quota).

## D-14 Duplicate requests
- **Selected:** the load balancer assigns a unique `X-Request-ID` to every request (and overwrites any client-sent value). The `admit` script stores a short-lived marker (TTL 60 s, `REQUEST_MARKER_TTL_SECONDS`) per request id; a second admission with the same id is a **replay**: allowed, nothing consumed, no event. If the first attempt was voided, the marker is `void` and the retry is treated as fresh. Client-supplied `Idempotency-Key` headers are **not** used.
- **Reason:** nginx retries a failed upstream attempt on another instance, which can execute one client request twice. A trusted LB-assigned id identifies exactly that case. The kill-an-instance chaos test exercises it: exactly the quota is admitted while an instance dies mid-load.
- **Alternatives:** client `Idempotency-Key` (a client could replay one key forever and use the API without consuming quota; this was in an earlier draft and was rejected in self-review); no de-duplication (infra retries double count); deduplicate in the worker only (does not fix the counter).
- **Trade-offs:** relies on the instances being reachable only through the LB (Q-28). Client retries that are served are separate requests and count. About 200 rps x 60 s = 12,000 marker keys, negligible memory.

## D-15 Usage granularity and retention
- **Selected:** usage is stored per organization per UTC hour in `usage_hourly`. `GET /usage` serves `hour` (default) or `day` (summed). Range capped at 366 days. Raw `usage_events` kept 14 days; `usage_hourly` kept 13 months.
- **Reason:** answers "usage over time" with bounded cost. Raw events are only needed to match voids, audit, and debugging, so they can be short-lived. Rebuilding counters uses the rollup, not the raw table.
- **Alternatives:** per-minute buckets (60x rows); raw events only (reporting scans a huge table); daily only (cannot serve hourly views).
- **Trade-offs:** no per-request history beyond 14 days. Day boundaries are UTC.

## D-16 `GET /usage` access
- **Selected:** with an API key, the response covers that key's organization; with the admin token plus `org_id`, any organization. `used` and `remaining` come from the Redis counter; the series comes from Postgres and carries an `as_of` timestamp.
- **Reason:** one fixed endpoint, two audiences, no way for a customer to name another organization.
- **Alternatives:** customer portal with separate auth; separate admin usage endpoint.
- **Trade-offs:** `used` can be briefly ahead of the series.

## D-17 Over-limit response
- **Selected:** HTTP 429 for both limits. Body has `error` (`rate_limited` or `quota_exceeded`), `message`, `retry_after_seconds`, `limit`, `remaining`, `reset_at`; header `Retry-After`. For `rate_limited` the wait is time to the next token (at least 1 s, rounded up). For `quota_exceeded` it is seconds until 00:00 UTC on the first of next month.
- **Reason:** R-04; one status clients already understand, distinct codes for logic.
- **Alternatives:** 402/403 for quota; 503 for rate limit.
- **Trade-offs:** a very long `Retry-After` is unusual; the body explains it.

## D-18 Admin authentication
- **Selected:** one static admin token from the environment, compared in constant time; an empty token rejects everything; an API key on an admin route gets 403; every admin action is written to `audit_log` with actor "admin".
- **Reason:** enough for the project and the stated scope.
- **Alternatives:** named operator accounts with passwords or SSO; mTLS.
- **Trade-offs:** no per-operator accountability; leak of the token is full control (T-11, limitations).

## D-19 Time source
- **Selected:** token-bucket timing uses Redis `TIME`. The month label in the counter key comes from the instance's UTC clock.
- **Reason:** Redis Lua cannot format dates; instance skew must not affect bucket math.
- **Alternatives:** compute the month label inside Lua with integer calendar arithmetic (keys built inside a script, awkward for Cluster); fetch Redis time first (extra round trip).
- **Trade-offs:** requests within the NTP skew (milliseconds) of 00:00 UTC on the first can land in the adjacent month counter. Accepted, listed as residual risk.

## D-20 Topology
- **Selected:** nginx load balancer, N stateless FastAPI instances (3 in Compose), one Redis, one Postgres, one worker process (more can run; consumer groups allow it).
- **Reason:** the simplest topology that satisfies R-08 and G-1; every instance is interchangeable.
- **Alternatives:** Redis Cluster/Sentinel; per-region deployments; sidecar limiter.
- **Trade-offs:** Redis and Postgres are single points of failure (limitations).

## D-21 Tenant data isolation
- **Selected:** `org_id` on every tenant-owned row; all queries go through data-access functions that require an `org_id`; `GET /usage` derives the organization from the authenticated key, never from a customer-supplied parameter. A test checks that one organization cannot read another's usage.
- **Reason:** simple, testable, no per-request database session state.
- **Alternatives:** Postgres row-level security (needs per-request `SET` on pooled connections, harder to test and slower); schema per tenant (migration overhead).
- **Trade-offs:** isolation depends on code discipline, backed by tests and review.

## D-22 Identifiers
- **Selected:** UUID primary keys for organizations, plans, and keys; keys also have a random `prefix` embedded in the key string; usage events use the Redis stream id as primary key.
- **Reason:** non-guessable ids in URLs; the stream id gives free idempotency in the worker.
- **Alternatives:** serial integers (guessable, easy to enumerate); ULIDs.
- **Trade-offs:** UUIDs are larger indexes. Insignificant at this scale.

## D-23 Quote data
- **Selected:** a small static list of dummy quotes in code; `GET /v1/quote` takes no parameters and returns one quote.
- **Reason:** the brief says any dummy data; the project is about access control.
- **Alternatives:** a quotes table; an external dataset.
- **Trade-offs:** none relevant to the guarantees.

## D-24 Authorization header
- **Selected:** `Authorization: Bearer` for customers and admin; the route decides which credential is checked.
- **Reason:** standard header, correct `WWW-Authenticate` on `401`.
- **Alternatives:** `X-API-Key`.
- **Trade-offs:** logs must redact `Authorization`; the G-2 test scans all Compose logs for the test key.

## D-25 Pepper versioning
- **Selected:** no pepper versioning.
- **Reason:** not a requirement, and it adds a column, configuration and tests. Because every secret is 256 random bits, a leaked pepper plus a dump still cannot yield a key, so the practical impact is small.
- **Alternatives:** a `hash_version` column (an earlier draft of D-07 had this).
- **Trade-offs:** a leaked pepper means re-issuing all keys (T-12).

## D-26 Key state
- **Selected:** key state derived from timestamps (`revoked_at`, `expires_at`); no stored status.
- **Reason:** fewer states that can disagree, and grace expiry is exact with no sweep job.
- **Alternatives:** a `status` column plus `grace_until`.
- **Trade-offs:** queries use a timestamp predicate, and `ApiKey.is_usable` is the single definition.

## D-27 Request-path authentication
- **Selected:** `authenticate_api_key` reads Redis only. The key entry (by `prefix`) and the org entry (plan limits, `is_active`) come back from one combined read (`lookup_key_and_org`); then `admit` is the second and last Redis call. The dependency takes no database session. A miss is a 401. While `meta:epoch` is missing (Redis lost its data) the route returns 503, because a miss then proves nothing. An expired `rotating_out` key is rejected by comparing `expires_at` with the current time on every request.
- **Reason:** T-13 (an invalid-key flood must not reach Postgres), T-08 (a Postgres outage must not stop metered traffic) and G-4 (fewer round trips). The Postgres-stop chaos test shows traffic continuing while Postgres is down.
- **Alternatives:** Postgres lookup on a Redis miss (floods reach the database); a per-instance cache (revocation delay, D-09); separate reads for key and org (one more round trip).
- **Trade-offs:** Redis must always hold every usable key and org entry, which the rebuild (D-11) and the worker sync guarantee. A key entry without an org entry is treated as inconsistent: logged and answered with 503 until the sync repairs it.

## D-28 G-4 measurement method
- **Selected:** `scripts/run_g4.py` runs `perf/k6_200rps.js` in a `grafana/k6` container on the Compose network against `http://nginx:80`. Constant arrival rate of 200 rps, 10 s warm-up then 60 s measured, metrics tagged by phase. The baseline is `GET /v1/quote/baseline` (same handler, no auth or limiter) so the difference isolates the gateway (C-05). Baseline and protected runs alternate for 3 pairs and the **median** overhead is reported, with p50, p95 and p99, error rate, dropped iterations and a status-code breakdown. The verdict is protected p95 minus baseline p95 < 10 ms.
- **Reason:** the first runs came from outside the Compose network, exported no p99, mixed warm-up into the percentiles, used `/healthz` as the baseline and saturated the rig, so they could not support a verdict. Alternating pairs and a median reduce drift between runs.
- **Alternatives:** one run per route (no variance estimate); a sequential-client smoke test (not 200 rps); comparing against `/healthz` (a different handler).
- **Trade-offs:** everything runs on one machine, so absolute numbers (and the fsync cost) do not transfer; the unauthenticated baseline route must be blocked or removed in production (LIMITATIONS.md).

## D-29 Server secrets and timing
- **Selected:** `KEY_PEPPER` and `ADMIN_TOKEN` are `pydantic.SecretStr`, so the settings repr never prints them, and each must be at least 16 characters or the service refuses to start. For an unknown key prefix the service computes an equal-cost HMAC before answering the uniform 401.
- **Reason:** the earlier default of an empty pepper let the service start and then fail on the first key operation; a short admin token is guessable; an early return on an unknown prefix leaked, by timing, whether a prefix exists (T-03).
- **Alternatives:** an empty default (fails late); a longer enforced minimum (the `.env.example` placeholders are already 32 bytes); no timing equalization (a prefix is not a secret, but the equalization is cheap).
- **Trade-offs:** the equalization is by design and was not measured; the minimum length is a floor, not a strength check.