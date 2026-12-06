# G-4 Performance Measurement (final_always)

- **Timestamp:** 2026-12-05T15:59:54+00:00
- **Network:** `api-key-gateway_default` -> `http://nginx:80`
- **Target rate:** 200 rps (warmup `10s`, measure `60s`, 3 alternating pairs)
- **Baseline route:** `/v1/quote/baseline`
- **Protected route:** `/v1/quote`

## Median Summary

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Baseline (median) | 200.0 | 2.68 | 3.50 | 4.25 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Protected (median) | 200.0 | 9.35 | 14.93 | 24.40 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| **Median Overhead (Prot - Base)** | — | **+6.67** | **+11.43** | **+20.15** | — | — | — |

**G-4 Verdict:** `FAIL (>= 10 ms)`

## Individual Pairs

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Pair 1 Baseline | 200.0 | 2.66 | 3.49 | 4.07 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 1 Protected | 200.0 | 8.82 | 13.46 | 22.14 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 2 Baseline | 200.0 | 2.68 | 3.50 | 4.25 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 2 Protected | 200.0 | 9.43 | 14.94 | 29.94 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
| Pair 3 Baseline | 200.0 | 2.89 | 3.63 | 4.28 | 0.00% | 0 | `200:12000 429:0 503:0 oth:0` |
| Pair 3 Protected | 200.0 | 9.35 | 14.93 | 24.40 | 0.00% | 0 | `200:12001 429:0 503:0 oth:0` |
