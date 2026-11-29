# DATABASE_DESIGN.md: Schema, constraints, indexing, retention, isolation

> Status date: 2026-11-29. `plans`, `orgs` and `api_keys` are migrated (Alembic revision `29a8b6998958`); `usage_events`, `usage_hourly` and `audit_log` are still design only (D15 to D16). Postgres 15 is the **source of truth**; Redis holds derived, rebuildable state (section 7). Decision IDs refer to [DECISIONS.md](DECISIONS.md). The authoritative schema is the migration; run `\d plans`, `\d orgs` and `\d api_keys` in `psql` to confirm column types of the migrated tables.

## 1. Relationship diagram

```mermaid
erDiagram
    PLANS ||--o{ ORGS : "plan_id"
    ORGS ||--o{ API_KEYS : "org_id"
    ORGS ||--o{ USAGE_EVENTS : "org_id"
    ORGS ||--o{ USAGE_HOURLY : "org_id"
    ORGS |o--o{ AUDIT_LOG : "org_id (nullable)"
    API_KEYS ||--o{ USAGE_EVENTS : "key_id"
    API_KEYS |o--o| API_KEYS : "rotated_from_id"

    PLANS {
        uuid id PK
        text name UK
        numeric rate_limit_per_second
        int burst
        bigint monthly_quota
        timestamptz created_at
    }
    ORGS {
        uuid id PK
        text name UK
        uuid plan_id FK
        boolean is_active
        timestamptz created_at
    }
    API_KEYS {
        uuid id PK
        uuid org_id FK
        varchar prefix UK
        varchar key_hash UK
        varchar label
        timestamptz created_at
        timestamptz expires_at
        timestamptz revoked_at
        uuid rotated_from_id FK
    }
    USAGE_EVENTS {
        text stream_id PK
        uuid org_id FK
        uuid key_id FK
        text request_id
        timestamptz occurred_at
        timestamptz voided_at
    }
    USAGE_HOURLY {
        uuid org_id PK
        timestamptz hour PK
        bigint count
    }
    AUDIT_LOG {
        bigint id PK
        text actor
        text action
        uuid org_id FK
        uuid target_id
        jsonb payload
        timestamptz at
    }
```

Reading the diagram: a **plan** has many **orgs**; an org owns many **api_keys**, **usage_events**, and **usage_hourly** rows. A replacement key points back to the key it replaced (`rotated_from_id`, rotation). `audit_log` rows optionally reference an org.

## 2. Tables

### 2.1 `plans`  (migrated)
Plan limits are **data, not code**: adding a tier is an `INSERT`.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | `uuid` | PK | |
| `name` | `text` | NOT NULL, **UNIQUE** | e.g. `free`, `pro` |
| `rate_limit_per_second` | `numeric` | NOT NULL, positive | token refill rate |
| `burst` | `integer` | NOT NULL, `>= 1` | bucket capacity |
| `monthly_quota` | `bigint` | NOT NULL, `>= 0` | |
| `created_at` | `timestamptz` | NOT NULL, default `now()` | |

### 2.2 `orgs`  (migrated)

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | `uuid` | PK | |
| `name` | `text` | NOT NULL, **UNIQUE** | |
| `plan_id` | `uuid` | NOT NULL, **FK -> plans(id) ON DELETE RESTRICT** | a plan in use cannot be deleted |
| `is_active` | `boolean` | NOT NULL, default true | inactive org gets `403 org_inactive` |
| `created_at` | `timestamptz` | NOT NULL, default `now()` | |

### 2.3 `api_keys`  (migrated)

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | `uuid` | PK | |
| `org_id` | `uuid` | NOT NULL, **FK -> orgs(id) ON DELETE RESTRICT**, indexed | |
| `prefix` | `varchar(16)` | NOT NULL, **UNIQUE** | random, embedded in the key string; used to find the row |
| `key_hash` | `varchar(64)` | NOT NULL, **UNIQUE** | hex HMAC-SHA256 digest; **there is no plaintext column anywhere** |
| `label` | `varchar(128)` | NULL | operator's note |
| `created_at` | `timestamptz` | NOT NULL, default `now()` | |
| `expires_at` | `timestamptz` | NULL | set on the old key at rotation: `now + ROTATION_GRACE_SECONDS` |
| `revoked_at` | `timestamptz` | NULL | set on revoke |
| `rotated_from_id` | `uuid` | NULL, **FK -> api_keys(id) ON DELETE SET NULL** | on a replacement key, the key it replaced |

**Key state is derived, not stored (D-26):**

| State | Predicate |
|---|---|
| `active` | `revoked_at IS NULL AND expires_at IS NULL` |
| `rotating_out` | `revoked_at IS NULL AND expires_at > now()` |
| `expired` | `expires_at <= now()` |
| `revoked` | `revoked_at <= now()` |

Only `active` and `rotating_out` authenticate (`ApiKey.is_usable`). The 20-active-keys-per-org limit (Q-13) is enforced in the admin transaction under a lock on the org row, not by a constraint.

**Planned in the D18 migration:** a unique index on `rotated_from_id` (NULLs are allowed repeatedly), so the database rejects a second replacement of the same key even if the row lock is missed.

### 2.4 `usage_events`  (planned, D16)
One row per **admitted** request (D-10). The primary key is the Redis stream id, which makes worker redelivery harmless.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `stream_id` | `text` | **PK** | e.g. `1732096800123-0` |
| `org_id` | `uuid` | NOT NULL, FK -> orgs(id) | |
| `key_id` | `uuid` | NOT NULL, FK -> api_keys(id) | |
| `request_id` | `text` | NULL | LB-assigned id; informational, **not unique** |
| `occurred_at` | `timestamptz` | NOT NULL | from Redis `TIME` at admission |
| `voided_at` | `timestamptz` | NULL | set when the request ended non-2xx |

### 2.5 `usage_hourly`  (planned, D16)
Pre-aggregated counts for fast reporting and for rebuilding Redis counters.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `org_id` | `uuid` | FK -> orgs(id) | |
| `hour` | `timestamptz` | NOT NULL, `CHECK (date_trunc('hour', hour) = hour)` | UTC hour start |
| `count` | `bigint` | NOT NULL, `CHECK (count >= 0)` | admitted and not voided |
| | | **PK (`org_id`, `hour`)** | |

### 2.6 `audit_log`  (planned)
Admin actions only (create org, create key, rotate, revoke, plan change). Low volume.

| Column | Type | Constraints | Notes |
|---|---|---|---|
| `id` | `bigint` | PK, `GENERATED ALWAYS AS IDENTITY` | |
| `actor` | `text` | NOT NULL | `admin` (D-18) |
| `action` | `text` | NOT NULL | |
| `org_id` | `uuid` | NULL, FK -> orgs(id) | |
| `target_id` | `uuid` | NULL | key id, plan id, ... |
| `payload` | `jsonb` | NOT NULL, default `'{}'` | **never contains key secrets or hashes** |
| `at` | `timestamptz` | NOT NULL, default `now()` | |

The application role gets `INSERT` and `SELECT` only; no `UPDATE` or `DELETE` (append-only).

## 3. DDL sketch (illustrative; the migration is authoritative)

```sql
CREATE TABLE plans (
  id                    uuid PRIMARY KEY,
  name                  text NOT NULL UNIQUE,
  rate_limit_per_second numeric NOT NULL CHECK (rate_limit_per_second > 0),
  burst                 integer NOT NULL CHECK (burst >= 1),
  monthly_quota         bigint NOT NULL CHECK (monthly_quota >= 0),
  created_at            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE orgs (
  id         uuid PRIMARY KEY,
  name       text NOT NULL UNIQUE,
  plan_id    uuid NOT NULL REFERENCES plans(id) ON DELETE RESTRICT,
  is_active  boolean NOT NULL DEFAULT true,
  created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
  id              uuid PRIMARY KEY,
  org_id          uuid NOT NULL REFERENCES orgs(id) ON DELETE RESTRICT,
  prefix          varchar(16) NOT NULL UNIQUE,
  key_hash        varchar(64) NOT NULL UNIQUE,
  label           varchar(128),
  created_at      timestamptz NOT NULL DEFAULT now(),
  expires_at      timestamptz,
  revoked_at      timestamptz,
  rotated_from_id uuid REFERENCES api_keys(id) ON DELETE SET NULL
);
CREATE INDEX api_keys_org_id_idx ON api_keys (org_id);
-- planned for D18:
-- CREATE UNIQUE INDEX api_keys_rotated_from_uidx ON api_keys (rotated_from_id);

-- planned for D16:
CREATE TABLE usage_events (
  stream_id   text PRIMARY KEY,
  org_id      uuid NOT NULL REFERENCES orgs(id),
  key_id      uuid NOT NULL REFERENCES api_keys(id),
  request_id  text,
  occurred_at timestamptz NOT NULL,
  voided_at   timestamptz
);
CREATE INDEX usage_events_org_time_idx ON usage_events (org_id, occurred_at);
CREATE INDEX usage_events_time_idx     ON usage_events (occurred_at);

CREATE TABLE usage_hourly (
  org_id uuid NOT NULL REFERENCES orgs(id),
  hour   timestamptz NOT NULL CHECK (date_trunc('hour', hour) = hour),
  count  bigint NOT NULL CHECK (count >= 0),
  PRIMARY KEY (org_id, hour)
);

CREATE TABLE audit_log (
  id        bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  actor     text NOT NULL,
  action    text NOT NULL,
  org_id    uuid REFERENCES orgs(id),
  target_id uuid,
  payload   jsonb NOT NULL DEFAULT '{}',
  at        timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX audit_log_org_time_idx ON audit_log (org_id, at);
```

The first three tables were applied with `alembic upgrade head`, `downgrade base` and `upgrade head` without errors (D9). The usage and audit tables have **not** been executed against a database yet.

## 4. Keys and constraints, explained

| Constraint | What it prevents |
|---|---|
| `plans.name` unique | two plans with the same name |
| `orgs.plan_id` FK, RESTRICT | deleting a plan that orgs use |
| `api_keys.prefix` unique | two keys that cannot be told apart at lookup |
| `api_keys.key_hash` unique | two keys sharing one digest |
| `api_keys.org_id` FK, RESTRICT | deleting an org that still has keys |
| `rotated_from_id` FK, SET NULL | a dangling link if an old key row is ever removed |
| `rotated_from_id` unique (planned, D18) | two replacements of one key |
| `usage_events.stream_id` primary key | the same Redis event inserted twice (worker redelivery) |
| `usage_hourly (org_id, hour)` primary key | two rollup rows for one hour; enables upsert |
| `usage_hourly.count >= 0` | rollup going negative after void bugs |
| `audit_log` without UPDATE/DELETE grants | silent editing of history |

## 5. Indexing strategy

| Index | Query it serves |
|---|---|
| `api_keys(prefix)` unique | the auth lookup today (Postgres baseline), uniqueness at key creation, and the full load that fills Redis once auth moves there (D18) |
| `api_keys(key_hash)` unique | uniqueness only; never searched on |
| `api_keys(org_id)` | list or count an org's keys (admin, 20-key limit) |
| `usage_events(stream_id)` PK | worker idempotent insert; void lookup by admit id |
| `usage_events(org_id, occurred_at)` | audit and debugging for one org over time |
| `usage_events(occurred_at)` | retention deletes of old rows in batches |
| `usage_hourly(org_id, hour)` PK | `GET /usage` range scan for one org, already ordered by hour |
| `audit_log(org_id, at)` | operator history per org |

No index on `usage_events.voided_at` or `request_id`: they are never searched on.

## 6. Usage rows and the rollup (how the two stay consistent)

The worker processes a batch in **one transaction** (D-10):

1. `INSERT INTO usage_events ... ON CONFLICT (stream_id) DO NOTHING RETURNING org_id, occurred_at`
2. For each row actually returned, `INSERT INTO usage_hourly ... ON CONFLICT (org_id, hour) DO UPDATE SET count = usage_hourly.count + 1`
3. For each `void` event: `UPDATE usage_events SET voided_at = ... WHERE stream_id = <admit_id> AND voided_at IS NULL RETURNING org_id, occurred_at`, then decrement the matching hour for each row returned.
4. `COMMIT`, then acknowledge the stream entries.

Because the rollup only changes for rows the insert or update actually touched, a redelivered batch changes nothing the second time. If the transaction rolls back, nothing was acknowledged and the batch is retried.

## 7. What lives in Redis instead (derived, rebuildable)

| Key | Content | Rebuilt from |
|---|---|---|
| `key:<prefix>` | org id, `key_hash`, `expires_at`, `revoked_at`; **only usable keys** (`active`, `rotating_out`). Target design (D18); today auth reads Postgres | full load from `api_keys` at rebuild, then write-through on every admin change |
| `org:<id>` | plan limits and `is_active` | full load from `orgs` + `plans`, then write-through on plan change |
| `{org:<id>}:bucket` | token bucket state | not rebuilt; starts full |
| `{org:<id>}:q:<YYYYMM>` | monthly counter | `SUM(usage_hourly.count)` for that month |
| `{org:<id>}:req:<request_id>` | duplicate-request marker, TTL 60 s | not rebuilt |
| `usage:events` | stream of admit and void events | not rebuilt; drained by the worker |

(The spike scripts call the request-id marker `idem`; it is the same marker.)

## 8. Data retention and sizing

| Data | Retention | Mechanism |
|---|---|---|
| `usage_events` | 14 days | scheduled batched `DELETE ... WHERE occurred_at < now() - interval '14 days'` |
| `usage_hourly` | 13 months | scheduled `DELETE` of older hours |
| `audit_log` | kept (low volume) | none |
| revoked and expired keys | kept | needed for history; the secret is never stored anyway |

Sizing, using the stated target (Q-25) and an **assumed** average load. Rows at roughly 100 bytes plus index overhead; these are estimates, not measurements.

| Table | Assumption | Rows | Rough size |
|---|---|---|---|
| `usage_events` | average 20 rps x 14 days | ~24 million | a few GB |
| `usage_events` | worst case 200 rps sustained x 14 days | ~242 million | tens of GB |
| `usage_hourly` | 1,000 orgs x 24 h x ~395 days | ~9.5 million | < 1 GB |

If sustained traffic approaches the worst case, switch `usage_events` to daily range partitions (drop a partition instead of deleting rows; the primary key then includes `occurred_at`). This is deliberately not done in v1 (simplicity); it is listed in DESIGN section 22.

## 9. Org-level data isolation (D-21)

- Every tenant-owned table carries `org_id` (`api_keys`, `usage_events`, `usage_hourly`, `audit_log`).
- All repository functions that read tenant data **require** an `org_id` argument.
- For a customer calling `GET /usage`, `org_id` comes from the authenticated key. There is no customer-supplied `org_id` parameter; only the admin token may pass one.
- A Redis miss on `key:<prefix>` (once auth moves to Redis) means the key does not exist or is unusable, so the request is rejected without querying Postgres.
- Redis keys of one org share the `{org:<id>}` hash tag, and the auth cache entry stores the `org_id` the key belongs to.
- Planned proof: `test_usage_isolation` creates two orgs with usage and asserts neither key can see the other's data, including with a forged `org_id` query parameter.
- Row-level security was considered and rejected (D-21): it needs per-request session variables on pooled connections and is harder to test.

## 10. Migration notes

- **Done:** revision `29a8b6998958` (`create_plans_orgs_api_keys`) creates `plans`, `orgs` and `api_keys` with their indexes. The `alembic/` folder sits at the repo root (container path `/srv/alembic/versions`).
- **D16:** a new revision creates `usage_events`, `usage_hourly` and `audit_log` (audit may land earlier with the admin endpoints).
- **D18:** a revision adds the unique index on `api_keys.rotated_from_id`.
- A seed script inserts example plans (illustrative values in DESIGN section 13).
- The application database role gets `INSERT`/`SELECT` on `audit_log` only; usage tables get `INSERT`/`UPDATE`/`DELETE` for the worker role.