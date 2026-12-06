# G-4 Performance Measurement (after_lua)

- **Timestamp:** 2026-12-05T10:00:05+00:00
- **Network:** `api-key-gateway_default` -> `http://nginx:80`
- **Target rate:** 200 rps (warmup `10s`, measure `60s`, 3 alternating pairs)
- **Baseline route:** `/v1/quote/baseline`
- **Protected route:** `/v1/quote`

## Median Summary

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Baseline (median) | 171.4 | 2.65 | 3.65 | 4.73 | 0.00% | 0 | `200:14002 429:0 503:0 oth:0` |
| Protected (median) | 171.4 | 9.65 | 18.43 | 31.39 | 0.00% | 0 | `200:14002 429:0 503:0 oth:0` |
| **Median Overhead (Prot - Base)** | — | **+7.00** | **+14.78** | **+26.66** | — | — | — |

**G-4 Verdict:** `FAIL (>= 10 ms)`

## Individual Pairs

| Run | RPS | p50 (ms) | p95 (ms) | p99 (ms) | Err % | Dropped | Status Codes |
|---|---:|---:|---:|---:|---:|---:|---|
| Pair 1 Baseline | 171.4 | 2.58 | 3.59 | 4.64 | 0.00% | 0 | `200:14002 429:0 503:0 oth:0` |
| Pair 1 Protected | 171.4 | 9.69 | 19.75 | 31.39 | 0.00% | 0 | `200:14001 429:0 503:0 oth:0` |
| Pair 2 Baseline | 171.4 | 2.65 | 3.65 | 4.73 | 0.00% | 0 | `200:14001 429:0 503:0 oth:0` |
| Pair 2 Protected | 171.4 | 9.51 | 18.43 | 31.70 | 0.00% | 0 | `200:14002 429:0 503:0 oth:0` |
| Pair 3 Baseline | 171.4 | 2.73 | 3.75 | 4.83 | 0.00% | 0 | `200:14002 429:0 503:0 oth:0` |
| Pair 3 Protected | 171.4 | 9.65 | 18.09 | 31.17 | 0.00% | 0 | `200:14002 429:0 503:0 oth:0` |
