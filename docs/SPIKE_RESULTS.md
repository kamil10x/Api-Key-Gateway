# SPIKE_RESULTS.md: Redis Lua rate limiter proof of concept and performance measurements

> Day 3 deliverable, extended 2026-12-05. Sections 1 to 6 are the throwaway experiment (code in `spikes/`, excluded from lint): **nothing there is part of the application**. Section 7 holds the early HTTP-level checks (D12, D13). Section 8 is the G-4 measurement with k6 against the finished system. Decision IDs refer to [DECISIONS.md](DECISIONS.md).
>
> **Provenance, please read.** The section 4 numbers come from a **reference run executed by the assistant (Claude) in an isolated sandbox on 2026-11-20**, not on the student's machine. Absolute timings will differ elsewhere; the exactness results do not depend on machine speed and should reproduce exactly. The student's own run, done on 2026-11-21 on different hardware and a different Redis version, is recorded in section 6; the exact-count results match, while latencies differ (notably with AOF `always`). Section 8 was run by the student on 2026-12-05.

## 1. Question the spike answers

Can one atomic Redis Lua script make the short-term limit, the monthly quota, duplicate-request handling, and the usage event a single indivisible step, so that limits stay **exact** with many concurrent clients (G-1) and the usage record cannot disagree with the counter (G-3)? And is the cost small enough for the 10 ms budget (G-4)?

## 2. What was built

| File | Purpose |
|---|---|
| `spikes/limiter.lua` | `admit`: replay check, quota check, token-bucket refill and take, counter `INCR`, request marker, `XADD` usage event. Returns `{allowed, reason, remaining, retry_after_ms, stream_id}` |
| `spikes/void.lua` | `void`: reverses one admission (counter `DECR`, marker to `void`, `void` event), guarded so it applies once |
| `spikes/spike.py` | exactness scenarios with threads (burst cap, quota cap, quota before burst, replay, void and retry) |
| `spikes/bench.py` | race demonstration (naive vs Lua), multi-process exactness, latency |
| `spikes/extra.py` | concurrent replay, token refill accuracy |
| `spikes/restart_test.py` | what survives `kill -9` of Redis under three persistence settings |

Design of the script: it reads `TIME` from Redis (not the client clock), checks the monthly counter, refills the bucket from elapsed time, and only if **both** limits pass does it take a token, increment the counter, set the marker, and append the event. A rejection changes nothing. Redis runs a script to completion before any other command, which is what makes the sequence atomic.

## 3. Environment (reference run)

| Item | Value |
|---|---|
| Machine | sandbox container, **1 vCPU**, Linux 6.18 |
| Redis | 7.0.15, local, loopback (no network) |
| Python | 3.12.3 (the project targets 3.11; the spike does not depend on the version) |
| Client | redis-py, threads and `multiprocessing` on the **same** machine as Redis |
| Redis configs | A: `appendonly no`. B: `appendonly yes`, `appendfsync always`, `maxmemory-policy noeviction` |

Because client and server share one core, client-side Python overhead is included in every latency number.

## 4. Methodology and results

### 4.1 Exactness with concurrent threads (`spike.py`)
Each scenario: 50 threads x 100 requests = 5,000 attempts, fresh database.

| Scenario | Setup | Expected | Observed | Counter = stream length? |
|---|---|---|---|---|
| Burst cap | burst 100, near-zero refill, big quota | 100 admitted | **100** | yes (100) |
| Quota cap | big burst, quota 300 | 300 admitted | **300** | yes (300) |
| Quota before burst | burst 500, quota 250 | 250 admitted | **250** | yes (250) |
| Replay (sequential) | same request id x 50 | 1 admitted, 49 replays | **1 / 49** | yes (1) |
| Void and retry | admit, void twice, retry same id | counter back to 0 once; retry admitted fresh | **as expected** | n/a |

### 4.2 The race, and exactness across processes (`bench.py`)
**Race demonstration.** A naive limiter does `GET count`, compare, then `INCR` in three separate calls. Limit 100, 50 threads x 100 attempts, 5 runs each:

| Implementation | Redis config A (no AOF) | Redis config B (AOF always) |
|---|---|---|
| Naive GET/INCR | 106, 114, 111, 111, 107 admitted | 125, 124, 122, 125, 122 admitted |
| Lua script | 100, 100, 100, 100, 100 | 100, 100, 100, 100, 100 |

So the naive approach exceeded the limit by 6 to 25 percent in every run, and the overshoot was larger with the slower AOF configuration (a slower write widens the window between read and write). The script never exceeded the limit.

**Several processes (simulated instances).** 4 OS processes x 10 threads x 100 requests, quota 300, three runs per configuration: **300 admitted, counter 300, stream length 300** in all six runs.

### 4.3 Execution time and the cost of durability (`bench.py`)
5,000 sequential calls from one client, milliseconds, loopback:

| Measure | Config A (no AOF) | Config B (AOF always) |
|---|---|---|
| `PING` p50 / p95 | 0.021 / 0.036 | 0.021 / 0.035 |
| `admit` p50 | 0.056 | 0.229 |
| `admit` p95 | 0.086 | 0.510 |
| `admit` p99 | 0.099 | 0.636 |
| `admit` max | 0.804 | 7.291 |

Reading: the script itself costs tens of microseconds. `appendfsync always` adds a visible cost (p50 about 4x) because every write waits for the sandbox disk. Both are far below 10 ms **for this one call on loopback**. This is not the G-4 measurement: G-4 includes HTTP, auth lookups, and the network, and is measured with k6 against the real application in section 8. The disk here is not representative of production.

### 4.4 Token refill accuracy (`extra.py`)
Hammer a bucket for a fixed time from several threads; admitted should be about `burst + rate x elapsed`.

| Rate | Burst | Elapsed | Expected | Observed |
|---|---|---|---|---|
| 100/s | 10 | 3.00 s | ~310 | **309** |
| 20/s | 5 | 5.00 s | ~105 | **104** |

### 4.5 Concurrent duplicate requests (`extra.py`)
200 rounds; in each, 20 clients released simultaneously by a barrier send the **same** request id. Required: exactly 1 admission, counter 1, stream length 1. **Rounds that violated this: 0 of 200.**

### 4.6 What survives `kill -9` of Redis (`restart_test.py`)
8 threads admit for 2 seconds, the server is killed with SIGKILL, restarted from its directory, and the counter is compared with what clients were told (`acked_ok`). Three runs:

| appendfsync | acked (runs 1 / 2 / 3) | counter after restart | counter - acked |
|---|---|---|---|
| `no` (AOF off) | 33,852 / 27,654 / 26,888 | 0 / 0 / 0 | everything lost |
| `everysec` | 30,095 / 25,962 / 19,831 | equal | 0 / 0 / 0 |
| `always` | 15,401 / 15,312 / 14,547 | 15,401 / 15,316 / 14,554 | 0 / +4 / +7 |

Reading: with persistence off, a Redis crash erases all usage and counters, which is why D-11 requires AOF. With `always`, the restarted counter was **never below** the acknowledged count; it exceeded it by 4 and 7 in two runs, always at most the 8 requests that were in flight (applied and persisted, reply lost). That matches the design statement "never undercount, overcount at most the in-flight requests". The stream length equalled the counter in every run, so counter and event stayed together.

**Important limit of this test:** `kill -9` kills the Redis *process*; the operating system still holds the file data in its page cache, so `everysec` also showed no loss. This experiment therefore **cannot distinguish `everysec` from `always`** and says nothing about power loss. Fsync durability is Redis's documented behavior and was not independently verified here. This limit is why the `everysec` durability window in D-11 is stated, not measured.

## 5. Conclusions and limitations

**What the evidence supports**
1. A read-then-write limiter is racy: it exceeded the limit in all 10 naive runs. (D-06)
2. The single-script limiter admitted exactly the allowed number in every concurrency scenario, including across processes, and the usage event count always equalled the counter. (D-06, D-10)
3. Rejections consumed nothing, the quota check precedes the bucket, and refill matched the expected rate. (D-05)
4. Concurrent duplicates of one request id produced exactly one admission in 200 rounds. (D-14)
5. Without AOF a crash loses everything; with `appendfsync always` nothing acknowledged was lost on a process kill. (D-11)
6. Script cost is small. AOF `always` raises it several-fold: sub-millisecond on the reference machine, but p95 2.6 ms and p99 5.0 ms on the student's machine (section 6). The durability setting is therefore a real latency cost; the k6 measurement in section 8 confirmed it end to end and led to the revision of D-11.

**What the spike does NOT prove**
- G-1 through the real HTTP path, with a load balancer and real instances (now covered by `test_quota_is_exact_across_instances`, see DESIGN section 20).
- G-3 end to end: the worker, Postgres, and the void path under concurrency were not exercised (void was tested for logic, sequentially). Now covered by the chaos tests in DESIGN section 20.
- G-4: only one Redis call on loopback was timed. Now measured in section 8.
- Behavior of Redis under power loss, Redis Cluster, replicas, or clock steps.
- Month-boundary behavior (the month label comes from the application, not the script).
- That 5,000-request bursts represent production traffic; the tests are stress shapes, not a workload model.

**Observed limitations of the approach**
- The script runs on Redis's single thread, so a slow script blocks all other Redis commands; it must stay small. Per-call cost here was tens of microseconds.
- All keys touched by one script must live on one node; in a Cluster they would need a shared hash tag. The usage stream is a separate key, so Cluster is out of scope (D-20).
- The bucket stores a float token count; refill matched expectations within 1 token over 3 to 5 seconds, but long-run drift was not measured.

## 6. Student run (completed 2026-11-21)

How to reproduce.

**Option 1 (recommended, Windows with Docker Desktop):** one command runs everything inside a Linux container, including the `kill -9` test. From the project folder in PowerShell:

```powershell
docker run --rm -v "${PWD}\spikes:/spike" -w /spike python:3.11-slim bash -c "tr -d '\r' < run_all.sh | bash" | Tee-Object spike_output.txt
```

It installs Redis and the Python client inside the throwaway container (needs internet, takes a few minutes the first time), starts two Redis servers (config A without AOF, config B with AOF `always`), and runs all scripts. The output is also saved to `spike_output.txt`. Timings come from the Docker Desktop Linux VM, not from Windows itself; note the CPU count it prints.

**Option 1b (Windows, no extra downloads: Redis in Docker, scripts on Windows Python).** Windows has no Redis server, so start two Redis containers with published ports, then run the scripts from the `spikes` folder. This covers 4.1 to 4.5; the `kill -9` test (4.6) needs Linux, so use Option 1 for it.

```powershell
docker run -d --name redis-a -p 6379:6379 redis:7 redis-server --appendonly no
docker run -d --name redis-b -p 6380:6379 redis:7 redis-server --appendonly yes --appendfsync always --maxmemory-policy noeviction
cd spikes
pip install redis
python spike.py
python bench.py 6379
python bench.py 6380
python extra.py 6379
docker rm -f redis-a redis-b
```

In this mode the client runs on Windows and reaches Redis through Docker's port forwarding, so latencies include that hop and will be higher than in the reference run; write "Windows host to Docker port forward" in the Machine row. The exactness results are unaffected.

**Option 2 (Linux or WSL with Redis 7 installed):**

```bash
redis-server --port 6379 --daemonize yes --save "" --appendonly no
redis-server --port 6380 --daemonize yes --save "" --appendonly yes --appendfsync always --maxmemory-policy noeviction
pip install redis
cd spikes
python spike.py                 # 4.1 (uses port 6379)
python bench.py 6379            # 4.2, 4.3 config A
python bench.py 6380            # 4.2, 4.3 config B
python extra.py 6379            # 4.4, 4.5
python restart_test.py          # 4.6 (starts its own Redis on port 6391)
```

Expect `ALL PASS` from `spike.py`, exactly 100 / 300 admitted in the Lua rows, and `0 of 200` replay violations; those do not depend on machine speed. Latencies and the naive-limiter overshoot will differ from the reference run, which is normal (the overshoot is always above 100 but varies run to run).

| Item | Reference run | Your run (2026-11-21) |
|---|---|---|
| Machine / environment | 1 vCPU sandbox, Redis 7.0.15, Python 3.12.3 | Docker Desktop Linux VM on a Windows laptop, **18 CPUs visible**, Python 3.11.18, **Redis 8.0.2** (Debian package inside the container), Option 1 |
| `spike.py` (4.1) | ALL PASS | **ALL PASS** (100 / 300 / 250 admitted, replay 1 and 49, void-and-retry ok) |
| Naive GET/INCR admitted (limit 100), 5 runs | 106 to 125 | Config A: 115, 112, 116, 117, 113. Config B: 115, 120, 107, 113, 124 |
| Lua admitted (limit 100) | 100 every run | **100 in all 10 runs** |
| Multi-process admitted (quota 300), 3 runs each | 300 every run | **300 in all 6 runs**; counter and stream length 300 each time |
| `admit` p50 / p95, config A (ms) | 0.056 / 0.086 | 0.135 / 0.291 (p99 0.858, max 13.2) |
| `admit` p50 / p95, config B (ms) | 0.229 / 0.510 | **0.888 / 2.603** (p99 5.026, max 37.2) |
| Refill accuracy (4.4) | 309 vs ~310; 104 vs ~105 | 308 vs ~310; 104 vs ~105 |
| Concurrent replay violations (4.5) | 0 of 200 | **0 of 200** |
| `kill -9` (4.6), one run | `always`: counter - acked 0 to +7 over 3 runs | `no`: 7,742 acknowledged, counter 0 (all lost). `everysec`: difference 0. `always`: acknowledged 6,464, counter 6,467, **difference +3** (at most 8 in flight) |

**D12 results**

```text
valid key     -> 200 {'text': 'Premature optimization is the root of all evil.', 'author': 'Donald Knuth'}
bad key       -> 401 {'error': 'invalid_api_key', 'message': 'Missing or invalid API key'}
no header     -> 401 {'error': 'invalid_api_key', 'message': 'Missing or invalid API key'}
baseline (500 sequential): p50=9.7ms p95=11.6ms p99=12.7ms ~103 req/s
```

**What your run shows.**
1. **Exactness reproduced on different hardware and a different Redis version.** Every exact-count result matched the reference run: the Lua script admitted exactly the allowed number in all scenarios, including across processes, while the naive limiter exceeded the limit in all 10 runs. These results do not depend on speed, which is why they transfer.
2. **The durability setting has a visible latency cost on your machine.** With AOF `always` one `admit` call had p50 0.888 ms, p95 2.603 ms, p99 5.026 ms and a worst case of 37 ms, against 0.135 / 0.291 / 0.858 / 13.2 ms without AOF (about 7x at p50 and 9x at p95). The reference sandbox showed only about 4x and stayed sub-millisecond, so **the earlier claim that this cost is negligible does not hold in general**: it depends on the disk. A single call at p95 2.6 ms already uses about a quarter of the 10 ms p95 budget before any HTTP, authentication, or Postgres work. At 200 rps requests arrive about 5 ms apart, so there is little chance for concurrent writes to share one fsync and each request will mostly pay its own.
3. **This was the leading candidate for the G-4 bottleneck, and section 8 confirms it:** on the same machine, `appendfsync always` costs +11.43 ms p95 end to end and `everysec` costs +3.91 ms. D-11 was revised accordingly (ship `everysec`, keep `always` as a switch). The risk of `everysec` is losing up to about a second of acknowledged writes on power or VM loss; the `kill -9` test here shows no loss for a process crash under either setting but cannot distinguish them (see 4.6).
4. **Version mismatch.** The spike ran on Redis 8.0.2, but `docker-compose.yml` runs `redis:7`. The scripts use only long-standing commands, so exactness does not differ; the section 8 measurements ran against the Compose Redis, so the latency numbers there are the ones that count.
5. **Limits of this run.** The `kill -9` test ran once (the reference ran three times). Timing numbers come from a container inside Docker Desktop's VM with 18 visible CPUs, so they are not a measurement of the final deployment.

You should be able to explain, without notes: why the naive version overshoots (three steps with a gap between them), why a Lua script closes the gap (Redis runs it as one uninterruptible command), and why this experiment cannot prove fsync durability.

## 7. HTTP-level measurements (D12 and D13)

These measure the running service through Docker Compose (nginx, 2 API instances, Postgres, Redis with AOF `always`) while the request path still used Postgres for authentication. They are **not** the G-4 measurement; that is section 8.

**Method:** `scripts/smoke.py`, 500 sequential `GET /v1/quote` requests from one client with a valid key, Windows / Docker Desktop.

| Version | p50 | p95 | p99 | Throughput |
|---|---|---|---|---|
| D12 baseline (no limiter), 1 run | 9.7 ms | 11.6 ms | 12.7 ms | ~103 req/s |
| D13 with limiter, run 1 | 13.7 ms | 18.0 ms | 20.9 ms | ~72 req/s |
| D13 with limiter, run 2 (2026-11-29) | 12.5 ms | 17.5 ms | 22.9 ms | ~75 req/s |

**Reading it:** the limiter added about 3 to 4 ms at p50 and about 6 ms at p95 over the baseline across two runs; p99 varied by 2 ms between runs, so the tail was noisy. One sequential client is not 200 rps, two runs are not a real variance estimate, and the request goes through Docker Desktop's VM. Treat it as a sanity check, not evidence.

**Concurrency check (G-1 through HTTP):** `smoke_limit.py` (quota 50, 200 concurrent) gave exactly 50 x `200` and 150 x `429` in three runs. The repeated, 3-instance version is now `test_quota_is_exact_across_instances` (DESIGN section 20).

**Reproduce:** `docker compose up -d`, then `python scripts\smoke.py` and `python scripts\smoke_limit.py`.

## 8. G-4 measurement with k6 (2026-12-05)

**Question.** Is the limiter overhead under 10 ms p95 at 200 rps constant (G-4), measured as the p95 of `GET /v1/quote` minus the p95 of the unprotected baseline route `GET /v1/quote/baseline` (same handler, no auth or limiter; C-05)?

**Setup (D-28).**

| Item | Value |
|---|---|
| Stack | nginx, 3 API instances, worker, Postgres 15, Redis 7 (`docker compose up`) |
| Machine | Windows laptop, Docker Desktop (Linux VM) |
| Load generator | `grafana/k6` container on the Compose network, calling `http://nginx:80` (no host port forwarding in the path) |
| Script | `perf/k6_200rps.js`, driven by `scripts/run_g4.py` |
| Load shape | constant arrival rate, 200 rps; 10 s warm-up, then 60 s measured; metrics tagged by phase |
| Statistic | alternating baseline and protected runs, 3 pairs, **median** of the per-pair differences; p50, p95, p99, error %, dropped iterations and status codes recorded |
| Verdict | protected p95 minus baseline p95 < 10 ms |

**Results.** Overhead = protected minus baseline. Reports are in `perf/results/`.

| Run | Redis `appendfsync` | Baseline route | p50 overhead | p95 overhead | p99 overhead | Verdict |
|---|---|---|---|---|---|---|
| `before` (2026-12-04) | always | `/healthz` | +78.94 ms | +376.02 ms | not exported | Discarded (harness) |
| `after` (2026-12-04) | always | `/healthz` | +28.63 ms | +379.70 ms | not exported | Discarded (harness) |
| `after_lua` (2026-12-05), 3 pairs | always | `/v1/quote/baseline` | +7.00 ms | +14.78 ms | +26.66 ms | FAIL |
| `final_always` (2026-12-05), 3 pairs | always | `/v1/quote/baseline` | +6.67 ms | +11.43 ms | +20.15 ms | FAIL |
| `after_everysec` (2026-12-05), 1 pair | everysec | `/v1/quote/baseline` | +3.10 ms | +3.91 ms | +7.15 ms | PASS |
| `final_everysec` (2026-12-06), 3 pairs | `everysec` | `/v1/quote/baseline` | 3.44 ms | 7.25 ms | +3.34 ms | +3.81 ms | +6.08 ms | 0% / 0 | PASS |
Per-pair p95 overhead: `after_lua` +16.16, +14.78, +14.34 ms; `final_always` +9.97, +11.44, +11.30 ms. Only the first `final_always` pair is under 10 ms.

**Reading it.**
1. **The first two runs are not evidence** and are kept only for history. The load generator reached the stack through Docker Desktop's port forwarding, p99 was not exported (the 0.00 in those reports means "missing"), warm-up could not be separated from the measured phase, the baseline was `/healthz` (a different handler from the protected route), and the rig was saturated: the baseline alone moved from p50 70 ms to 12 ms between two runs at the same load. Their +376 ms and +380 ms say nothing about the gateway.
2. **With the harness corrected, the overhead was +14.78 ms p95** (`after_lua`), with zero errors and zero dropped iterations, and the three pairs agreed within 2 ms. The baseline route itself stayed at p95 3.5 to 3.7 ms, so the rig was no longer the limiting factor. (The `after_lua` report has two reporting bugs, fixed before the later runs: its RPS column divided the 12,000 measured requests by the 70 s total, showing 171.4 instead of 200, and its status-code counts included warm-up.)
3. **The Redis fsync policy explains most of the rest.** On the same machine and harness, only the `appendfsync` flag differs between `final_always` (+11.43 ms) and `after_everysec` (+3.91 ms). About 7.5 ms of p95 is the fsync that `always` performs on every admit, which on Docker Desktop's virtual disk is slow. It matches the spike: `admit` p95 was 2.6 ms with `always` and 0.29 ms without AOF on this machine (section 6), and requests 5 ms apart rarely share an fsync.
4. **Result.** G-4 passes with `everysec` and misses by about 1.4 ms with `always`. D-11 now ships `everysec` and keeps `always` as a one-flag switch; the cost of that choice is the durability window in DESIGN section 16.

**What this does not show.**
- `everysec` has a single measured pair until `final_everysec` is filled in above.
- Everything ran on one Windows/Docker Desktop machine with k6 on the same host. A Linux disk may make `always` affordable; that was not measured. The absolute numbers will differ elsewhere.
- `INFO persistence` showed `aof_delayed_fsync:0`. That counter only covers the background fsync used by `everysec`, so it is not evidence about `always`.
- The AOF had grown to about 52 MB with no rewrite yet (`aof_rewrites:0`). Redis starts an automatic rewrite, which forks, at 64 MB by default. A rewrite during a run would add latency; none was observed, and the effect was not measured under load.
- Not isolated: nginx upstream keep-alive, the thread pool used by synchronous routes, the worker's load on the same host.

**Reproduce.** With the stack running and `ADMIN_TOKEN` set to the value in `.env`:

```bash
python scripts/run_g4.py --label final_everysec     # writes perf/results/final_everysec.md
```

To compare policies, change `--appendfsync` in `docker-compose.yml` (or run `docker compose exec redis redis-cli CONFIG SET appendfsync always`, which does not survive a Redis restart) and run it again with a different `--label`. The G-2 and G-3 evidence runners are `scripts/run_g2.py` and `scripts/run_g3.py`, with output in `docs/evidence/`.