# G-4 Performance Measurement (final_everysec)

- **Timestamp:** 2026-12-06T03:34:01+00:00
- **Network:** `api-key-gateway_default` -> `http://nginx:80`
- **Target rate:** 200 rps (warmup `10s`, measure `60s`, 3 alternating pairs)
- **Baseline route:** `/v1/quote/baseline`
- **Protected route:** `/v1/quote`

## Median Summary

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Baseline (median) | 200.0 | 2.53 | 3.44 | 4.27 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Protected (median) | 200.0 | 5.87 | 7.25 | 10.36 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| **Median Overhead (Prot - Base)** | — | **+3.34** | **+3.81** | **+6.08** | — | — | — |

**G-4 Verdict:** `PASS (< 10 ms)`

## Individual Pairs

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Pair 1 Baseline | 200.0 | 2.53 | 3.44 | 4.38 | 0.00% | 0 | `200:12000 429:0 503:0 oth:0` |
| Pair 1 Protected | 200.0 | 5.88 | 7.25 | 10.48 | 0.00% | 0 | `200:12000 429:0 503:0 oth:0` |
| Pair 2 Baseline | 200.0 | 2.51 | 3.39 | 4.27 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 2 Protected | 200.0 | 5.78 | 7.22 | 9.79 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 3 Baseline | 200.0 | 2.58 | 3.46 | 4.18 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 3 Protected | 200.0 | 5.87 | 7.31 | 10.36 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
